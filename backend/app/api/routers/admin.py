from __future__ import annotations

import statistics
from datetime import UTC, datetime
from hashlib import sha256
from secrets import token_urlsafe
from pathlib import Path

from fastapi import APIRouter, Depends, HTTPException, Query, status
from pydantic import BaseModel, EmailStr, Field
from sqlalchemy import func, select
from sqlalchemy.ext.asyncio import AsyncSession

from app.api.deps import get_current_user, require_admin
from app.core.config import settings
from app.core.runtime import (
    RUNTIME_KEYS,
    SettingValidationError,
    read_settings_for_admin,
    refresh_runtime_settings,
    validate_value,
)
from app.db.models import DiscoveryRun, RuntimeSetting, RuntimeSettingHistory, Source, Supplier, User
from app.db.session import get_db
from app.services import email as email_svc
from app.services.backup import DUMP_SUFFIX, list_backups
from app.workers.run_context import request_cancel

router = APIRouter(prefix="/admin", tags=["admin"])




@router.get("/stats")
async def stats(
    db: AsyncSession = Depends(get_db),
    user: User = Depends(get_current_user),
) -> dict:
    suppliers = (await db.execute(select(func.count()).select_from(Supplier))).scalar_one()
    sources = (await db.execute(select(func.count()).select_from(Source))).scalar_one()
    runs = (await db.execute(select(func.count()).select_from(DiscoveryRun))).scalar_one()
    return {"suppliers": suppliers, "sources": sources, "discovery_runs": runs}


@router.get("/discovery/stats")
async def discovery_stats(
    since: datetime | None = Query(default=None),
    db: AsyncSession = Depends(get_db),
    user: User = Depends(get_current_user),
) -> dict:
    """Aggregate per-run discovery stats: trends without hand-written SQL."""
    q = select(DiscoveryRun).where(DiscoveryRun.status == "done")
    if since is not None:
        q = q.where(DiscoveryRun.started_at >= since)
    runs = (await db.execute(q.order_by(DiscoveryRun.started_at.desc()).limit(200))).scalars().all()

    def series(key: str) -> list[float]:
        vals = []
        for r in runs:
            v = (r.stats or {}).get(key)
            if isinstance(v, (int, float)):
                vals.append(float(v))
        return vals

    def agg(vals: list[float]) -> dict | None:
        if not vals:
            return None
        return {
            "n": len(vals),
            "mean": round(statistics.fmean(vals), 2),
            "median": round(statistics.median(vals), 2),
        }

    llm_tokens = [
        float((r.stats or {}).get("llm", {}).get("tokens_in", 0))
        + float((r.stats or {}).get("llm", {}).get("tokens_out", 0))
        for r in runs
    ]
    return {
        "runs": len(runs),
        "sources_new": agg([float(r.sources_new) for r in runs]),
        "sources_existing": agg([float(r.sources_existing) for r in runs]),
        "rounds": agg(series("rounds")),
        "duration_ms": agg(series("duration_ms")),
        "urls_fetched": agg(series("urls_fetched")),
        "camoufox_fallbacks": agg(series("camoufox_fallbacks")),
        "junk_prefiltered": agg(series("junk_prefiltered")),
        "llm_tokens": agg(llm_tokens),
    }


# ---- R15: users -----------------------------------------------------------------


class UserPatchIn(BaseModel):
    role: str | None = Field(default=None, pattern="^(buyer|manager|admin)$")
    is_active: bool | None = None


def _user_out(u: User) -> dict:
    return {
        "id": str(u.id),
        "email": u.email,
        "role": u.role,
        "email_verified": u.email_verified,
        "is_active": u.is_active,
        "created_at": u.created_at.isoformat() if u.created_at else None,
        "last_login_at": u.last_login_at.isoformat() if u.last_login_at else None,
    }


@router.get("/users")
async def list_users(
    db: AsyncSession = Depends(get_db),
    _admin: User = Depends(require_admin),
) -> dict:
    rows = (await db.execute(select(User).order_by(User.created_at))).scalars().all()
    return {"items": [_user_out(u) for u in rows]}


@router.patch("/users/{user_id}")
async def patch_user(
    user_id: str,
    body: UserPatchIn,
    db: AsyncSession = Depends(get_db),
    admin: User = Depends(require_admin),
) -> dict:
    from uuid import UUID as _UUID

    try:
        target = await db.get(User, _UUID(user_id))
    except ValueError:
        target = None
    if target is None:
        raise HTTPException(status.HTTP_404_NOT_FOUND, "user not found")
    # an admin cannot lock themselves out or demote themselves out of admin
    if target.id == admin.id and (body.is_active is False or (body.role and body.role != "admin")):
        raise HTTPException(status.HTTP_422_UNPROCESSABLE_ENTITY, "cannot deactivate or demote yourself")
    changed = []
    if body.role is not None and body.role != target.role:
        target.role = body.role
        changed.append(f"role->{body.role}")
    if body.is_active is not None and body.is_active != target.is_active:
        target.is_active = body.is_active
        changed.append(f"active->{body.is_active}")
    await db.commit()
    if changed:
        from app.core.config import settings as _s  # noqa: F401 (logging only)

        import logging as _l

        _l.getLogger(__name__).info(
            "admin: user %s changed by %s: %s", target.id, admin.id, ", ".join(changed)
        )
    return _user_out(target)


@router.post("/users/{user_id}/reset-password", status_code=status.HTTP_202_ACCEPTED)
async def reset_user_password(
    user_id: str,
    db: AsyncSession = Depends(get_db),
    admin: User = Depends(require_admin),
) -> dict:
    """R15: email a single-use reset link (R16 SMTP infra). SMTP failures are
    logged, never 500 — the admin can re-send."""
    from uuid import UUID as _UUID

    try:
        target = await db.get(User, _UUID(user_id))
    except ValueError:
        target = None
    if target is None:
        raise HTTPException(status.HTTP_404_NOT_FOUND, "user not found")
    token = token_urlsafe(32)
    target.password_reset_token = sha256(token.encode()).hexdigest()
    target.password_reset_sent_at = datetime.now(UTC)
    await db.commit()
    await email_svc.send_password_reset_email(target.email, token)
    return {"sent": True, "email": target.email}


# ---- R15: discovery runs --------------------------------------------------------


def _run_out(r: DiscoveryRun) -> dict:
    stats = r.stats or {}
    llm = stats.get("llm", {}) if isinstance(stats.get("llm"), dict) else {}
    return {
        "id": str(r.id),
        "query": r.query,
        "region": r.region,
        "status": r.status,
        "sources_new": r.sources_new,
        "sources_existing": r.sources_existing,
        "suppliers_found": r.suppliers_found,
        "duration_ms": stats.get("duration_ms"),
        "phase": stats.get("phase"),
        "last_heartbeat_at": stats.get("last_heartbeat_at"),
        "tokens": (llm.get("tokens_in", 0) or 0) + (llm.get("tokens_out", 0) or 0),
        "started_at": r.started_at.isoformat() if r.started_at else None,
        "finished_at": r.finished_at.isoformat() if r.finished_at else None,
        "cancelled_at_phase": stats.get("cancelled_at_phase"),
        "error": stats.get("error"),
    }


@router.get("/discovery-runs")
async def list_runs(
    status_filter: str | None = Query(default=None, alias="status"),
    limit: int = Query(default=50, le=200),
    db: AsyncSession = Depends(get_db),
    _admin: User = Depends(require_admin),
) -> dict:
    q = select(DiscoveryRun).order_by(DiscoveryRun.started_at.desc()).limit(limit)
    if status_filter:
        q = q.where(DiscoveryRun.status == status_filter)
    rows = (await db.execute(q)).scalars().all()
    return {"items": [_run_out(r) for r in rows]}


@router.post("/discovery-runs/{run_id}/rerun", status_code=status.HTTP_202_ACCEPTED)
async def rerun_run(
    run_id: str,
    db: AsyncSession = Depends(get_db),
    admin: User = Depends(require_admin),
) -> dict:
    from uuid import UUID as _UUID

    from app.queue.redis_arq import queue as _queue
    from app.queue.topics import DISCOVER_REQUESTS

    try:
        source = await db.get(DiscoveryRun, _UUID(run_id))
    except ValueError:
        source = None
    if source is None:
        raise HTTPException(status.HTTP_404_NOT_FOUND, "run not found")
    run = DiscoveryRun(
        user_id=admin.id,  # attributed to the admin who re-ran it
        query=source.query,
        region=source.region,
        status="pending",
    )
    db.add(run)
    await db.commit()
    await _queue.enqueue(DISCOVER_REQUESTS, {"run_id": str(run.id)})
    return {"run_id": str(run.id), "status": "pending"}


@router.post("/discovery-runs/{run_id}/cancel", status_code=status.HTTP_202_ACCEPTED)
async def cancel_run(
    run_id: str,
    db: AsyncSession = Depends(get_db),
    _admin: User = Depends(require_admin),
) -> dict:
    """R18 wiring: arm the cancel token; the worker observes it at the next
    checkpoint (between rounds / between crawl pages / before an LLM call)."""
    from uuid import UUID as _UUID

    try:
        run = await db.get(DiscoveryRun, _UUID(run_id))
    except ValueError:
        run = None
    if run is None:
        raise HTTPException(status.HTTP_404_NOT_FOUND, "run not found")
    if run.status in ("done", "failed", "cancelled"):
        raise HTTPException(status.HTTP_409_CONFLICT, f"run already finished ({run.status})")
    await request_cancel(str(run.id))
    return {"run_id": str(run.id), "status": run.status, "cancel_requested": True}


# ---- R15: backups (one line, read-only) ----------------------------------------


@router.get("/backups/last")
async def last_backup(
    _admin: User = Depends(require_admin),
) -> dict:
    files: list[Path] = list_backups()
    if not files:
        return {"backup": None}
    newest = files[-1]  # names are timestamped -> lexicographic sort works
    sidecar = newest.with_suffix("").with_suffix(newest.suffix)  # .dump
    sha_path = Path(str(newest) + ".sha256")
    status_str = "ok" if sha_path.exists() else "no_sha256"
    return {
        "backup": {
            "filename": newest.name,
            "created_at": datetime.fromtimestamp(newest.stat().st_mtime, tz=UTC).isoformat(),
            "size_bytes": newest.stat().st_size,
            "status": status_str,
        }
    }


# ---- R15: runtime settings -------------------------------------------------------


class SettingPatchIn(BaseModel):
    key: str
    value: str | int | float | bool


@router.get("/settings")
async def get_settings(
    db: AsyncSession = Depends(get_db),
    _admin: User = Depends(require_admin),
) -> dict:
    await refresh_runtime_settings(db)
    current = await read_settings_for_admin(db)
    stored = {
        r.key: {"value": r.value, "updated_at": r.updated_at.isoformat() if r.updated_at else None}
        for r in (await db.execute(select(RuntimeSetting))).scalars().all()
    }
    return {
        "settings": [
            {"key": k, "current": v, "stored": stored.get(k, {}).get("value")}
            for k, v in current.items()
        ]
    }


@router.patch("/settings")
async def patch_setting(
    body: SettingPatchIn,
    db: AsyncSession = Depends(get_db),
    admin: User = Depends(require_admin),
) -> dict:
    try:
        stored_str, typed = validate_value(body.key, body.value)
    except SettingValidationError as e:
        raise HTTPException(status.HTTP_422_UNPROCESSABLE_ENTITY, str(e)) from e
    row = await db.get(RuntimeSetting, body.key)
    old = row.value if row else None
    if row is None:
        db.add(RuntimeSetting(key=body.key, value=stored_str, updated_by=admin.id))
    else:
        row.value = stored_str
        row.updated_by = admin.id
        row.updated_at = datetime.now(UTC)
    db.add(RuntimeSettingHistory(
        key=body.key, old_value=old, new_value=stored_str, changed_by=admin.id,
    ))
    await db.commit()
    # live effect in THIS process; workers refresh at job start (<=10s delay)
    setattr(
        __import__("app.core.config", fromlist=["settings"]).settings,
        body.key,
        typed,
    )
    import logging as _l

    _l.getLogger(__name__).info(
        "admin: setting %s changed %s -> %s by %s", body.key, old, stored_str, admin.id
    )
    return {"key": body.key, "value": stored_str}


@router.get("/settings/history")
async def settings_history(
    limit: int = Query(default=50, le=200),
    db: AsyncSession = Depends(get_db),
    _admin: User = Depends(require_admin),
) -> dict:
    rows = (
        await db.execute(
            select(RuntimeSettingHistory)
            .order_by(RuntimeSettingHistory.changed_at.desc())
            .limit(limit)
        )
    ).scalars().all()
    return {
        "items": [
            {
                "key": r.key,
                "old_value": r.old_value,
                "new_value": r.new_value,
                "changed_by": str(r.changed_by) if r.changed_by else None,
                "changed_at": r.changed_at.isoformat() if r.changed_at else None,
            }
            for r in rows
        ]
    }


# ---- R17: discovery requests (buyer queue) ---------------------------------------


@router.get("/discovery-requests")
async def list_discovery_requests(
    status_filter: str | None = Query(default=None, alias="status"),
    db: AsyncSession = Depends(get_db),
    _admin: User = Depends(require_admin),
) -> dict:
    from app.db.models import DiscoveryRequest as _DR

    q = select(_DR).order_by(_DR.created_at.desc()).limit(100)
    if status_filter:
        q = q.where(_DR.status == status_filter)
    rows = (await db.execute(q)).scalars().all()
    requester_ids = {r.user_id for r in rows}
    users = {
        u.id: u.email
        for u in (
            await db.execute(select(User).where(User.id.in_(requester_ids))) if requester_ids else select(User).where(False)
        ).scalars().all()
    }
    return {
        "items": [
            {
                "id": str(r.id),
                "user_id": str(r.user_id),
                "user_email": users.get(r.user_id),
                "query": r.query,
                "region": r.region,
                "rationale": r.rationale,
                "status": r.status,
                "review_note": r.review_note,
                "run_id": str(r.run_id) if r.run_id else None,
                "created_at": r.created_at.isoformat() if r.created_at else None,
            }
            for r in rows
        ]
    }


@router.post("/discovery-requests/{request_id}/approve", status_code=status.HTTP_202_ACCEPTED)
async def approve_discovery_request(
    request_id: str,
    db: AsyncSession = Depends(get_db),
    admin: User = Depends(require_admin),
) -> dict:
    """R17: approval creates the run — attributed to the REQUESTER (they can
    poll its results), reviewed_by records who approved."""
    from uuid import UUID as _UUID

    from app.queue.redis_arq import queue as _queue
    from app.queue.topics import DISCOVER_REQUESTS

    from app.db.models import DiscoveryRequest as _DR

    try:
        req = await db.get(_DR, _UUID(request_id))
    except ValueError:
        req = None
    if req is None:
        raise HTTPException(status.HTTP_404_NOT_FOUND, "request not found")
    if req.status != "pending":
        raise HTTPException(status.HTTP_409_CONFLICT, f"request already {req.status}")
    run = DiscoveryRun(user_id=req.user_id, query=req.query, region=req.region, status="pending")
    db.add(run)
    await db.flush()
    req.status = "started"
    req.run_id = run.id
    req.reviewed_by = admin.id
    req.reviewed_at = datetime.now(UTC)
    await db.commit()
    await _queue.enqueue(DISCOVER_REQUESTS, {"run_id": str(run.id)})
    return {"request_id": str(req.id), "run_id": str(run.id), "status": req.status}


@router.post("/discovery-requests/{request_id}/reject")
async def reject_discovery_request(
    request_id: str,
    body: dict,
    db: AsyncSession = Depends(get_db),
    admin: User = Depends(require_admin),
) -> dict:
    from uuid import UUID as _UUID

    from app.db.models import DiscoveryRequest as _DR

    reason = str(body.get("reason") or "").strip()
    if not reason:
        raise HTTPException(status.HTTP_422_UNPROCESSABLE_ENTITY, "reason required")
    try:
        req = await db.get(_DR, _UUID(request_id))
    except ValueError:
        req = None
    if req is None:
        raise HTTPException(status.HTTP_404_NOT_FOUND, "request not found")
    if req.status != "pending":
        raise HTTPException(status.HTTP_409_CONFLICT, f"request already {req.status}")
    req.status = "rejected"
    req.review_note = reason
    req.reviewed_by = admin.id
    req.reviewed_at = datetime.now(UTC)
    await db.commit()
    return {"request_id": str(req.id), "status": req.status, "review_note": reason}
