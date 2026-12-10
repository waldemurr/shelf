"""R18: run cancellation + heartbeat observability.

One primitive, used consistently: a RunContext (contextvar) travels with a
discovery/crawl/enrich job. Every potentially long step calls
`maybe_checkpoint(phase)` which

1. publishes `stats.phase` + `stats.last_heartbeat_at` (atomic jsonb_set, own
   session — the admin sees WHERE a run is), and
2. raises RunCancelled when the run's cancel key exists in Redis
   (`run:cancel:{run_id}`, TTL = the run's max lifetime) or the wall-clock
   deadline is exhausted.

Checkpoint points (the contract from the R18 brief):
- between discovery rounds and before every LLM call in discovery/enrich,
- between crawl pages inside the crawl plan.

Best-effort for in-flight HTTP: a fetch that already started finishes, and the
NEXT checkpoint observes the token — no network connection is killed mid-flight.

The stale-run reaper (scheduler tick) closes the loop: a run whose heartbeat is
older than RUN_STALE_SECONDS goes to failed/stats.error='stale_worker' (Q-018).
"""
from __future__ import annotations

import logging
import time
from contextvars import ContextVar, Token
from dataclasses import dataclass, field
from datetime import UTC, datetime

from sqlalchemy import text

from app.core.config import settings
from app.db.session import SessionLocal
from app.queue.redis_arq import queue

# Patchable for tests (scratch database); prod uses the real session factory.
_session_factory = SessionLocal

logger = logging.getLogger(__name__)

CANCEL_KEY = "run:cancel:{run_id}"

_current: ContextVar["RunContext | None"] = ContextVar("run_context", default=None)


class RunCancelled(Exception):
    """Raised at a checkpoint when the run should stop."""

    def __init__(self, run_id: str, phase: str, reason: str = "cancelled") -> None:
        self.run_id = run_id
        self.phase = phase
        self.reason = reason
        super().__init__(f"run {run_id} cancelled at phase={phase} ({reason})")


def current_run() -> "RunContext | None":
    return _current.get()


def set_run_context(ctx: "RunContext") -> Token:
    return _current.set(ctx)


def reset_run_context(token: Token) -> None:
    _current.reset(token)


@dataclass
class RunContext:
    run_id: str
    phase: str = "collect"
    deadline: float = field(
        default_factory=lambda: time.monotonic() + settings.RUN_MAX_LIFETIME_SECONDS
    )
    # short-lived cache so page-level checkpoints do not hit Redis per page
    _cancel_cached_until: float = 0.0
    _cancel_cached: bool = False

    async def is_cancelled(self) -> bool:
        now = time.monotonic()
        if now < self._cancel_cached_until:
            return self._cancel_cached
        cancelled = False
        try:
            redis = await queue.redis_client()
            cancelled = bool(await redis.exists(CANCEL_KEY.format(run_id=self.run_id)))
        except Exception as e:  # Redis down must not kill the run
            logger.warning("run[%s]: cancel check failed: %s", self.run_id, e)
        self._cancel_cached = cancelled
        self._cancel_cached_until = now + 1.5
        return cancelled

    def deadline_exceeded(self) -> bool:
        return time.monotonic() > self.deadline

    async def heartbeat(self, phase: str | None = None) -> None:
        """stats.phase + stats.last_heartbeat_at via atomic jsonb_set (own
        session, best-effort)."""
        if phase:
            self.phase = phase
        hb = datetime.now(UTC).isoformat()
        try:
            async with _session_factory() as db:
                await db.execute(
                    text(
                        "UPDATE discovery_runs SET stats = "
                        "jsonb_set(jsonb_set(COALESCE(stats, '{}'::jsonb), "
                        ":p1, to_jsonb(CAST(:phase AS text)), true), "
                        ":p2, to_jsonb(CAST(:hb AS text)), true) "
                        "WHERE id = CAST(:id AS uuid)"
                    ),
                    {
                        # jsonb path as text[] params: a ':' inside a quoted
                        # literal is parsed as a bind marker by text()
                        "p1": ["phase"],
                        "phase": self.phase,
                        "p2": ["last_heartbeat_at"],
                        "hb": hb,
                        "id": self.run_id,
                    },
                )
                await db.commit()
        except Exception as e:
            logger.warning("run[%s]: heartbeat failed: %s", self.run_id, e)

    async def checkpoint(self, phase: str | None = None) -> None:
        """Publish progress, then raise when the run must stop."""
        if phase:
            self.phase = phase
        cancelled = await self.is_cancelled()
        await self.heartbeat()
        if cancelled:
            raise RunCancelled(self.run_id, self.phase, "cancel_token")
        if self.deadline_exceeded():
            raise RunCancelled(self.run_id, self.phase, "deadline_exceeded")


async def maybe_checkpoint(phase: str | None = None) -> None:
    """No-op outside a run context (tests, direct service calls)."""
    ctx = current_run()
    if ctx is not None:
        await ctx.checkpoint(phase)


async def request_cancel(run_id: str) -> None:
    """Arm the cancel token; the worker observes it at the next checkpoint.
    TTL = the run's max lifetime (the key outlives any legitimate run)."""
    redis = await queue.redis_client()
    await redis.set(
        CANCEL_KEY.format(run_id=run_id),
        "1",
        ex=settings.RUN_MAX_LIFETIME_SECONDS,
    )
    logger.info("run[%s]: cancel requested (token armed)", run_id)


async def finalize_cancelled(run_id: str, phase: str, reason: str) -> None:
    """status=cancelled + finished_at + stats.cancelled_at_phase. Own session:
    the mid-flight session may be mid-transaction when the token is observed."""
    from app.db.models import DiscoveryRun

    async with _session_factory() as db:
        run = await db.get(DiscoveryRun, run_id)
        if run is None or run.status in ("done", "failed", "cancelled"):
            return
        run.status = "cancelled"
        run.finished_at = datetime.now(UTC)
        run.stats = {
            **(run.stats or {}),
            "cancelled_at_phase": phase,
            "cancelled_reason": reason,
        }
        await db.commit()
    # single log line per cancelled run (the R18 contract)
    logger.info(
        "run[%s]: cancel observed phase=%s reason=%s -> status=cancelled", run_id, phase, reason
    )


async def reap_stale_runs() -> int:
    """Q-018: runs stuck in pending/running with a stale heartbeat (or, if
    they never heartbeated, a stale started_at) are failed by the scheduler.
    Returns the number of rows reaped."""
    stale = settings.RUN_STALE_SECONDS
    async with _session_factory() as db:
        result = await db.execute(
            text(
                "UPDATE discovery_runs SET status = 'failed', finished_at = now(), "
                "stats = jsonb_set(jsonb_set(COALESCE(stats, '{}'::jsonb), "
                "'{error}', '\"stale_worker\"'::jsonb, true), "
                "'{reaped_at}', to_jsonb(now()::text), true) "
                "WHERE status IN ('pending', 'running') AND ("
                "  (stats ? 'last_heartbeat_at' "
                "   AND (stats->>'last_heartbeat_at')::timestamptz "
                "       < now() - make_interval(secs => :stale)) "
                "  OR (NOT COALESCE(stats ? 'last_heartbeat_at', false) "
                "      AND started_at < now() - make_interval(secs => :stale))"
                ") RETURNING id"
            ),
            {"stale": stale},
        )
        rows = result.scalars().all()
        await db.commit()
    if rows:
        logger.warning(
            "reaper: %d stale run(s) -> failed (stale_worker): %s",
            len(rows),
            [str(r) for r in rows],
        )
    return len(rows)
