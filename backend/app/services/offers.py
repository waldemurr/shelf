"""R3: offer service — every write goes through here and appends a history row.

History is append-only: create stores after=snapshot/before=None, update stores
both, revert creates a NEW entry restoring a prior snapshot (history itself is
never mutated). Freshness traffic lights are computed server-side so the UI
cannot drift from the config.
"""
from __future__ import annotations

import uuid
from datetime import UTC, datetime, timedelta
from typing import Any

from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from app.core.config import settings
from app.db.models import SupplierOffer, SupplierOfferHistory

OFFER_FIELDS = (
    "supplier_id", "location_id", "category_id", "price_tiers",
    "moq_min", "moq_max", "moq_unit", "capacity_value", "capacity_period",
    "valid_from", "valid_until", "source", "confidence", "notes", "meta",
)


def offer_snapshot(offer: SupplierOffer) -> dict[str, Any]:
    """JSON-serializable full snapshot of an offer row (for history)."""
    out: dict[str, Any] = {}
    for f in OFFER_FIELDS:
        v = getattr(offer, f)
        if isinstance(v, uuid.UUID):
            v = str(v)
        elif isinstance(v, datetime):
            v = v.isoformat()
        elif v is not None and not isinstance(v, (str, int, float, bool, list, dict)):
            v = float(v)  # Numeric columns
        out[f] = v
    out["recorded_at"] = offer.recorded_at.isoformat() if offer.recorded_at else None
    out["is_deleted"] = offer.is_deleted
    return out


def offer_freshness(offer: SupplierOffer, now: datetime | None = None) -> str:
    """green | yellow | red, computed from recorded_at and valid_until.

    red: expired (valid_until passed) or older than OFFER_FRESHNESS_DAYS_STALE
    yellow: older than OFFER_FRESHNESS_DAYS_WARN, or expiring within the warn
    window, or no dates at all (unverifiable -> caution)
    green: otherwise
    """
    now = now or datetime.now(UTC)
    recorded = offer.recorded_at
    if recorded is not None and recorded.tzinfo is None:
        recorded = recorded.replace(tzinfo=UTC)
    valid_until = offer.valid_until
    if valid_until is not None and valid_until.tzinfo is None:
        valid_until = valid_until.replace(tzinfo=UTC)

    if valid_until is not None and valid_until < now:
        return "red"
    if recorded is not None:
        age_days = (now - recorded).days
        if age_days > settings.OFFER_FRESHNESS_DAYS_STALE:
            return "red"
        if age_days > settings.OFFER_FRESHNESS_DAYS_WARN:
            return "yellow"
    if valid_until is None:
        # nothing proves this offer is current -> caution, not green
        return "yellow" if recorded is None else "green"
    warn_delta = timedelta(days=settings.OFFER_FRESHNESS_DAYS_WARN)
    if valid_until - now < warn_delta:
        return "yellow"
    if recorded is None:
        return "yellow"
    return "green"


async def insert_history(db: AsyncSession, offer_id: uuid.UUID, action: str,
                         before: dict | None, after: dict | None,
                         changed_by: uuid.UUID | None,
                         reverted_from: uuid.UUID | None = None) -> SupplierOfferHistory:
    row = SupplierOfferHistory(
        offer_id=offer_id, action=action, snapshot_before=before,
        snapshot_after=after, changed_by=changed_by, reverted_from_history_id=reverted_from,
    )
    db.add(row)
    await db.flush()
    return row


def apply_fields(offer: SupplierOffer, data: dict[str, Any]) -> None:
    """Whitelisted field assignment; ignores unknown/foreign keys."""
    for f in OFFER_FIELDS:
        if f == "supplier_id":
            continue  # the offer never moves to another supplier
        if f in data:
            setattr(offer, f, data[f])


async def create_offer(db: AsyncSession, data: dict[str, Any],
                       user_id: uuid.UUID | None) -> SupplierOffer:
    offer = SupplierOffer(supplier_id=data["supplier_id"],
                          recorded_by=user_id, source=data.get("source") or "manual_call")
    apply_fields(offer, data)
    db.add(offer)
    await db.flush()
    await insert_history(db, offer.id, "create", None, offer_snapshot(offer), user_id)
    return offer


async def update_offer(db: AsyncSession, offer: SupplierOffer,
                       data: dict[str, Any], user_id: uuid.UUID | None) -> SupplierOffer:
    before = offer_snapshot(offer)
    apply_fields(offer, data)
    await db.flush()
    await insert_history(db, offer.id, "update", before, offer_snapshot(offer), user_id)
    return offer


async def revert_offer(db: AsyncSession, offer: SupplierOffer,
                       user_id: uuid.UUID | None,
                       history_id: uuid.UUID | None = None) -> tuple[SupplierOffer, SupplierOfferHistory]:
    """Restore the snapshot that existed BEFORE a given history entry
    (default: the newest one). Never mutates history — appends a revert row.

    Reverting past the creation entry soft-deletes the offer (is_deleted=true),
    which GET filters out; history rows survive."""
    q = (
        select(SupplierOfferHistory)
        .where(SupplierOfferHistory.offer_id == offer.id)
        .order_by(SupplierOfferHistory.seq.desc())  # seq: monotonic write order
    )
    rows = (await db.execute(q)).scalars().all()
    target = None
    if history_id is not None:
        idx = next((i for i, r in enumerate(rows) if r.id == history_id), None)
        if idx is None:
            raise ValueError("history entry not found for this offer")
        target = rows[idx]  # restore the state BEFORE this entry
    else:
        target = rows[0] if rows else None  # restore state before the newest change
    if target is None:
        raise ValueError("no history to revert")

    restored = dict(target.snapshot_before or {})
    if not restored or restored.get("is_deleted"):
        # reverting past creation -> soft delete
        before = offer_snapshot(offer)
        offer.is_deleted = True
        await db.flush()
        row = await insert_history(db, offer.id, "revert", before,
                                   offer_snapshot(offer), user_id, target.id)
        return offer, row

    before = offer_snapshot(offer)
    apply_fields(offer, restored)
    offer.is_deleted = False
    await db.flush()
    row = await insert_history(db, offer.id, "revert", before,
                               offer_snapshot(offer), user_id, target.id)
    return offer, row


def serialize_offer(offer: SupplierOffer, history_id: uuid.UUID | None = None) -> dict[str, Any]:
    out = offer_snapshot(offer)
    out.update({
        "id": str(offer.id),
        "supplier_id": str(offer.supplier_id),
        "location_id": str(offer.location_id) if offer.location_id else None,
        "category_id": str(offer.category_id) if offer.category_id else None,
        "recorded_by": str(offer.recorded_by) if offer.recorded_by else None,
        "freshness": offer_freshness(offer),
        "history": f"/suppliers/{offer.supplier_id}/offers/{offer.id}/history",
    })
    if history_id is not None:
        out["last_history_id"] = str(history_id)
    out.pop("is_deleted", None)
    return out
