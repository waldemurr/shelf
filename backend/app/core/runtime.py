"""R15: runtime settings — admin-editable knobs that take effect LIVE in every
process (api, worker, scheduler).

Storage: runtime_settings rows (whitelisted keys only, validated here) +
runtime_settings_history audit rows. Effect: `refresh_runtime_settings()` reads
the table and setattr()s the values onto the settings SINGLETON, so the same
code paths that read `settings.X` pick the runtime value up without special
casing. Workers and the scheduler refresh at job/tick start; the api refreshes
immediately on PATCH (and lazily on read).

The whitelist is exactly the R15 brief. Types and ranges are enforced here —
a PATCH outside the spec is a 422, never a silently-broken worker.
"""
from __future__ import annotations

import logging
import time

from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from app.core.config import settings
from app.db.models import RuntimeSetting

logger = logging.getLogger(__name__)

# key -> (python type, min, max) | "bool" | "str" — min/max apply to numbers
RUNTIME_KEYS: dict[str, tuple] = {
    # crawl
    "CRAWL_MAX_CONCURRENCY": (int, 1, 64),
    "CRAWL_PER_DOMAIN_RPS": (float, 0.1, 10.0),
    "CRAWL_DOMAIN_CONCURRENCY": (int, 1, 64),
    "CRAWL_MAX_PAGES_PER_DOMAIN": (int, 1, 100),
    "CRAWL_PAGE_BUDGET": (int, 1, 500),
    "CRAWL_PAGE_TIMEOUT_SECONDS": (int, 5, 120),
    "CRAWL_DOMAIN_JITTER_MS": (int, 0, 5000),
    "EXTRACTION_BATCH_SIZE": (int, 1, 20),
    # discovery
    "DISCOVER_MAX_URLS_PER_RUN": (int, 1, 100),
    "DISCOVER_MAX_DEPTH": (int, 0, 3),
    "DISCOVER_SEARCH_PROVIDERS": (str,),
    "DISCOVER_MIN_RESULTS": (int, 0, 50),
    "DISCOVER_CLASSIFIER_MIN_CONFIDENCE": (float, 0.0, 1.0),
    # agent
    "AGENT_FILTERS_CACHE_TTL_SECONDS": (int, 0, 86400),
    "AGENT_DISCOVER_COOLDOWN_SECONDS": (int, 0, 86400),
    "AGENT_LLM_TIMEOUT_SECONDS": (int, 10, 600),
    "AGENT_DEEP_ENRICH_AUTO": (bool,),
    # enrichment
    "ENRICH_SECOND_HOP": (bool,),
    "ENRICH_MIN_FIELDS": (int, 1, 10),
    "ENRICH_SECOND_HOP_PATHS": (str,),
    # offers
    "OFFER_FRESHNESS_DAYS_WARN": (int, 1, 365),
    "OFFER_FRESHNESS_DAYS_STALE": (int, 1, 365),
    # deep enrich (R13) — depth is hard-capped at 2 by clamp_depth anyway
    "DEEP_ENRICH_MAX_DEPTH": (int, 1, 2),
    "DEEP_ENRICH_MAX_PAGES": (int, 1, 30),
    "DEEP_ENRICH_LLM_LINKS": (int, 0, 20),
    "DEEP_ENRICH_COOLDOWN_SECONDS": (int, 0, 86400),
    # backup
    "BACKUP_ENABLED": (bool,),
    "BACKUP_RETENTION_COUNT": (int, 1, 100),
    "BACKUP_CRON_HOUR": (int, 0, 23),
    "BACKUP_CRON_MINUTE": (int, 0, 59),
}

# per-process refresh cache: cheap enough to check on every job start
_refreshed_at: float = 0.0
REFRESH_EVERY_SECONDS = 10


class SettingValidationError(ValueError):
    """A PATCH payload violates the whitelist spec (type/range)."""


def validate_value(key: str, raw) -> tuple[str, object]:
    """Validate `raw` for a whitelisted key; returns (stored_string, typed)."""
    if key not in RUNTIME_KEYS:
        raise SettingValidationError(f"unknown setting: {key}")
    spec = RUNTIME_KEYS[key]
    kind = spec[0]
    try:
        if kind is bool:
            if isinstance(raw, bool):
                typed = raw
            elif isinstance(raw, str):
                low = raw.strip().lower()
                if low in ("true", "1", "yes", "on"):
                    typed = True
                elif low in ("false", "0", "no", "off"):
                    typed = False
                else:
                    raise ValueError(raw)
            else:
                raise ValueError(str(raw))
        elif kind is int:
            typed = int(raw)
            if len(spec) == 3 and not (spec[1] <= typed <= spec[2]):
                raise SettingValidationError(f"{key}: {typed} out of range [{spec[1]}, {spec[2]}]")
        elif kind is float:
            typed = float(raw)
            if len(spec) == 3 and not (spec[1] <= typed <= spec[2]):
                raise SettingValidationError(f"{key}: {typed} out of range [{spec[1]}, {spec[2]}]")
        else:  # str
            typed = str(raw).strip()
            if not typed:
                raise SettingValidationError(f"{key}: empty string")
    except (TypeError, ValueError) as e:
        raise SettingValidationError(
            f"{key}: expected {kind.__name__}"
            + (f" in range [{spec[1]}, {spec[2]}]" if len(spec) == 3 else "")
            + (f": {e}" if isinstance(e, ValueError) and not isinstance(e, SettingValidationError) else "")
        ) from e
    return str(typed).lower() if kind is bool else str(typed), typed


async def refresh_runtime_settings(db: AsyncSession | None = None) -> None:
    """Push stored runtime values onto the settings singleton (this process).

    Called at job/tick start in workers/scheduler and on PATCH/GET in the api.
    A per-process cache keeps the read cheap; a PATCH in another process takes
    effect within REFRESH_EVERY_SECONDS (or immediately via the api's own
    setattr).
    """
    global _refreshed_at
    now = time.monotonic()
    if db is None and now - _refreshed_at < REFRESH_EVERY_SECONDS:
        return

    async def _load(session: AsyncSession) -> dict[str, str]:
        rows = (await session.execute(select(RuntimeSetting))).scalars().all()
        return {r.key: r.value for r in rows}

    try:
        if db is not None:
            stored = await _load(db)
        else:
            from app.db.session import SessionLocal

            async with SessionLocal() as session:
                stored = await _load(session)
    except Exception as e:
        logger.warning("runtime-settings: refresh failed: %s", e)
        return
    for key, value in stored.items():
        try:
            _, typed = validate_value(key, value)
        except SettingValidationError:
            continue  # never let a bad stored row break a worker
        setattr(settings, key, typed)
    _refreshed_at = now


async def read_settings_for_admin(db: AsyncSession) -> dict[str, object]:
    """Current effective values for GET /admin/settings: runtime overrides on
    top of the defaults."""
    await refresh_runtime_settings(db)
    return {key: getattr(settings, key) for key in RUNTIME_KEYS}
