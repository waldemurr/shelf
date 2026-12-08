"""R3: manual offers API. Mutations are manager-only; reads are public
(supplier cards are public data). All mutations return the current offer with
a `history` link; the full change log with attribution is manager-only."""
from __future__ import annotations

from datetime import datetime
from uuid import UUID

from fastapi import APIRouter, Depends, HTTPException, Query
from pydantic import BaseModel
from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from app.api.deps import require_manager
from app.db.models import Supplier, SupplierOffer, SupplierOfferHistory, User
from app.db.session import get_db
from app.services.offers import (
    create_offer,
    revert_offer,
    serialize_offer,
    update_offer,
)

router = APIRouter(prefix="/suppliers/{supplier_id}/offers", tags=["offers"])

ALLOWED_SOURCES = {"manual_call", "site", "extraction"}


class OfferIn(BaseModel):
    location_id: UUID | None = None
    category_id: UUID | None = None
    price_tiers: list[dict] | None = None  # [{min, max, price, currency, unit}]
    moq_min: float | None = None
    moq_max: float | None = None
    moq_unit: str | None = None
    capacity_value: float | None = None
    capacity_period: str | None = None
    valid_from: datetime | None = None
    valid_until: datetime | None = None
    source: str = "manual_call"
    confidence: float | None = None
    notes: str | None = None


async def _supplier_or_404(supplier_id: UUID, db: AsyncSession) -> Supplier:
    s = await db.get(Supplier, supplier_id)
    if not s:
        raise HTTPException(404, "supplier not found")
    return s


async def _offer_or_404(supplier_id: UUID, offer_id: UUID, db: AsyncSession) -> SupplierOffer:
    offer = await db.get(SupplierOffer, offer_id)
    if offer is None or offer.supplier_id != supplier_id:
        raise HTTPException(404, "offer not found")
    return offer


def _payload(body: OfferIn) -> dict:
    data = body.model_dump(mode="json")
    if data.get("source") not in ALLOWED_SOURCES:
        raise HTTPException(422, f"source must be one of {sorted(ALLOWED_SOURCES)}")
    if data.get("price_tiers") is not None:
        for t in data["price_tiers"]:
            if not isinstance(t, dict) or t.get("price") is None:
                raise HTTPException(422, "each price tier needs at least a price")
    return data


@router.get("")
async def list_offers(
    supplier_id: UUID,
    include_deleted: bool = Query(False),
    db: AsyncSession = Depends(get_db),
):
    await _supplier_or_404(supplier_id, db)
    q = (
        select(SupplierOffer)
        .where(SupplierOffer.supplier_id == supplier_id)
        .order_by(SupplierOffer.created_at.desc())
    )
    if not include_deleted:
        q = q.where(SupplierOffer.is_deleted.is_(False))
    rows = (await db.execute(q)).scalars().all()
    return {"total": len(rows), "items": [serialize_offer(o) for o in rows]}


@router.post("", status_code=201)
async def create(
    supplier_id: UUID,
    body: OfferIn,
    db: AsyncSession = Depends(get_db),
    user: User = Depends(require_manager),
):
    await _supplier_or_404(supplier_id, db)
    data = _payload(body)
    data["supplier_id"] = supplier_id
    offer = await create_offer(db, data, user.id)
    await db.commit()
    return serialize_offer(offer)


@router.patch("/{offer_id}")
async def update(
    supplier_id: UUID,
    offer_id: UUID,
    body: OfferIn,
    db: AsyncSession = Depends(get_db),
    user: User = Depends(require_manager),
):
    offer = await _offer_or_404(supplier_id, offer_id, db)
    data = _payload(body)
    data.pop("supplier_id", None)
    offer = await update_offer(db, offer, data, user.id)
    await db.commit()
    return serialize_offer(offer)


@router.post("/{offer_id}/revert")
async def revert(
    supplier_id: UUID,
    offer_id: UUID,
    db: AsyncSession = Depends(get_db),
    user: User = Depends(require_manager),
    history_id: UUID | None = Query(None),
):
    """Restore the offer to the state before a history entry (default: the
    newest). Appends a revert row; never rewrites history."""
    offer = await _offer_or_404(supplier_id, offer_id, db)
    try:
        offer, hist = await revert_offer(db, offer, user.id, history_id)
    except ValueError as e:
        raise HTTPException(422, str(e)) from e
    await db.commit()
    out = serialize_offer(offer)
    out["reverted_from"] = str(hist.reverted_from_history_id)
    return out


@router.get("/{offer_id}/history")
async def history(
    supplier_id: UUID,
    offer_id: UUID,
    db: AsyncSession = Depends(get_db),
    user: User = Depends(require_manager),
):
    offer = await _offer_or_404(supplier_id, offer_id, db)
    rows = (
        (
            await db.execute(
                select(SupplierOfferHistory)
                .where(SupplierOfferHistory.offer_id == offer.id)
                .order_by(SupplierOfferHistory.seq.desc())
            )
        )
        .scalars()
        .all()
    )
    return {
        "total": len(rows),
        "items": [
            {
                "id": str(h.id),
                "action": h.action,
                "changed_by": str(h.changed_by) if h.changed_by else None,
                "changed_at": h.changed_at.isoformat() if h.changed_at else None,
                "reverted_from": str(h.reverted_from_history_id) if h.reverted_from_history_id else None,
                "snapshot_before": h.snapshot_before,
                "snapshot_after": h.snapshot_after,
            }
            for h in rows
        ],
    }
