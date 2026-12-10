"""R9: manager supplier-card editing — partial PATCH with history, revert,
history listing, nested contacts/locations CRUD, dedup-safe merge.

Writes are manager-only (require_manager); reads stay public. Every write
goes through app.services.supplier_card and appends a supplier_card_history
row. A name/website edit that collides with another supplier returns 409 with
the conflicting id unless merge=true.
"""

from __future__ import annotations

import uuid
from typing import Any

from fastapi import APIRouter, Depends, HTTPException
from pydantic import BaseModel, Field
from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from app.api.deps import require_manager
from app.db.models import Supplier, SupplierCardHistory, SupplierContact, SupplierLocation, User
from app.db.session import get_db
from app.services import supplier_card as svc

router = APIRouter(prefix="/suppliers", tags=["supplier-card-admin"])


class CardPatch(BaseModel):
    name: str | None = Field(default=None, min_length=1, max_length=255)
    description: str | None = None
    website: str | None = Field(default=None, max_length=512)
    region: str | None = Field(default=None, max_length=128)
    city: str | None = Field(default=None, max_length=128)
    operating_regions: list[str] | None = None
    moq_text: str | None = Field(default=None, max_length=255)
    delivery_terms: str | None = None
    category_ids: list[str] | None = None
    # dedup escape hatch: confirm that a colliding card IS the same company
    merge: bool = False


class ContactIn(BaseModel):
    type: str = Field(min_length=1, max_length=32)  # phone | email | telegram | ...
    value: str = Field(min_length=1, max_length=255)
    location_id: uuid.UUID | None = None
    person_name: str | None = None
    role: str | None = None
    department: str | None = None
    is_primary: bool = False
    source_url: str | None = None


class ContactPatch(BaseModel):
    type: str | None = Field(default=None, max_length=32)
    value: str | None = Field(default=None, max_length=255)
    location_id: uuid.UUID | None = None
    person_name: str | None = None
    role: str | None = None
    department: str | None = None
    is_primary: bool | None = None
    source_url: str | None = None


class LocationIn(BaseModel):
    kind: str = Field(default="branch", max_length=16)  # hq|branch|store|warehouse
    country: str | None = Field(default=None, max_length=64)
    region: str | None = Field(default=None, max_length=128)
    city: str | None = Field(default=None, max_length=128)
    address: str | None = None
    phone: str | None = Field(default=None, max_length=64)
    email: str | None = Field(default=None, max_length=128)
    operating_regions: list[str] | None = None
    is_primary: bool = False


class LocationPatch(BaseModel):
    kind: str | None = Field(default=None, max_length=16)
    country: str | None = Field(default=None, max_length=64)
    region: str | None = Field(default=None, max_length=128)
    city: str | None = Field(default=None, max_length=128)
    address: str | None = None
    phone: str | None = Field(default=None, max_length=64)
    email: str | None = Field(default=None, max_length=128)
    operating_regions: list[str] | None = None
    is_primary: bool | None = None


class RevertIn(BaseModel):
    history_id: uuid.UUID


def _card_out(s: Supplier) -> dict[str, Any]:
    return {
        "id": str(s.id),
        "name": s.name,
        "normalized_name": s.normalized_name,  # auto-derived, informational
        "description": s.description,
        "website": s.website,
        "region": s.region,
        "city": s.city,
        "operating_regions": s.operating_regions,
        "moq_text": s.moq_text,
        "delivery_terms": s.delivery_terms,
    }


async def _supplier_or_404(db: AsyncSession, supplier_id: uuid.UUID) -> Supplier:
    s = await db.get(Supplier, supplier_id)
    if s is None:
        raise HTTPException(404, "supplier not found")
    return s


def _history_out(r: SupplierCardHistory) -> dict[str, Any]:
    return {
        "id": str(r.id),
        "seq": r.seq,
        "supplier_id": str(r.supplier_id),
        "action": r.action,
        # R13: provenance (card_edit | deep_enrich | ...; manager | agent | system)
        "source": r.source,
        "initiator": r.initiator,
        "changed_by": str(r.changed_by) if r.changed_by else None,
        "changed_at": r.changed_at.isoformat() if r.changed_at else None,
        "snapshot_before": r.snapshot_before,
        "snapshot_after": r.snapshot_after,
    }


# ---- card ------------------------------------------------------------------------


@router.patch("/{supplier_id}")
async def patch_supplier(
    supplier_id: uuid.UUID,
    body: CardPatch,
    db: AsyncSession = Depends(get_db),
    user: User = Depends(require_manager),
) -> dict:
    s = await _supplier_or_404(db, supplier_id)
    # partial semantics: absent field = unchanged; explicit null = clear it
    changed = body.model_dump(exclude_unset=True, exclude={"merge"})
    if "name" in changed and (not isinstance(changed["name"], str) or not changed["name"].strip()):
        raise HTTPException(422, "name cannot be empty")
    if not changed:
        raise HTTPException(422, "no editable fields provided")

    # Dedup safety: editing name/website must not silently merge two companies.
    if body.merge:
        collision = await svc.find_website_collision(db, s, changed.get("website")) or (
            await svc.find_name_collision(db, s, changed["name"])
            if isinstance(changed.get("name"), str)
            else None
        )
        if collision is not None:
            await svc.merge_cards(db, keep=s, duplicate=collision, user_id=user.id)
            await db.commit()
            s = await _supplier_or_404(db, supplier_id)
            return {**_card_out(s), "merged_duplicate_id": str(collision.id)}

    if isinstance(changed.get("name"), str):
        if await svc.find_name_collision(db, s, changed["name"]) is not None:
            raise HTTPException(
                409,
                {
                    "message": "a supplier with this normalized_name already exists",
                    "conflict": "normalized_name",
                },
            )
    if changed.get("website"):
        collision = await svc.find_website_collision(db, s, changed["website"])
        if collision is not None:
            raise HTTPException(
                409,
                {
                    "message": "another supplier already uses this website "
                    "(same company? confirm merge=true)",
                    "conflict": "website",
                    "conflicting_supplier_id": str(collision.id),
                },
            )

    row = await svc.apply_card_update(db, s, changed, user.id)
    await db.commit()
    return {**_card_out(s), "history_id": str(row.id)}


@router.post("/{supplier_id}/revert")
async def revert_supplier(
    supplier_id: uuid.UUID,
    body: RevertIn,
    db: AsyncSession = Depends(get_db),
    user: User = Depends(require_manager),
) -> dict:
    s = await _supplier_or_404(db, supplier_id)
    try:
        await svc.revert_card(db, s, body.history_id, user.id)
    except ValueError as e:
        raise HTTPException(422, str(e)) from e
    await db.commit()
    return _card_out(s)


@router.get("/{supplier_id}/history")
async def supplier_history(
    supplier_id: uuid.UUID, db: AsyncSession = Depends(get_db)
) -> list[dict]:
    # public read (spec: manager-only writes, public reads)
    if await db.get(Supplier, supplier_id) is None:
        raise HTTPException(404, "supplier not found")
    rows = (
        (
            await db.execute(
                select(SupplierCardHistory)
                .where(SupplierCardHistory.supplier_id == supplier_id)
                .order_by(SupplierCardHistory.seq.desc())
            )
        )
        .scalars()
        .all()
    )
    return [_history_out(r) for r in rows]


# ---- contacts (nested) -------------------------------------------------------------


@router.post("/{supplier_id}/contacts")
async def add_contact(
    supplier_id: uuid.UUID,
    body: ContactIn,
    db: AsyncSession = Depends(get_db),
    user: User = Depends(require_manager),
) -> dict:
    s = await _supplier_or_404(db, supplier_id)
    before = await svc.card_snapshot(db, s)
    row = SupplierContact(supplier_id=s.id, **body.model_dump())
    if body.is_primary:
        # one primary at a time
        for c in (
            (
                await db.execute(
                    select(SupplierContact).where(SupplierContact.supplier_id == s.id)
                )
            )
            .scalars()
            .all()
        ):
            c.is_primary = False
    db.add(row)
    await svc.apply_card_update(db, s, {"__touch__": True}, user.id, before=before)
    await db.commit()
    return {"id": str(row.id), **body.model_dump()}


@router.patch("/{supplier_id}/contacts/{contact_id}")
async def patch_contact(
    supplier_id: uuid.UUID,
    contact_id: uuid.UUID,
    body: ContactPatch,
    db: AsyncSession = Depends(get_db),
    user: User = Depends(require_manager),
) -> dict:
    s = await _supplier_or_404(db, supplier_id)
    before = await svc.card_snapshot(db, s)
    row = await db.get(SupplierContact, contact_id)
    if row is None or row.supplier_id != s.id:
        raise HTTPException(404, "contact not found")
    for f, v in body.model_dump(exclude_none=True).items():
        setattr(row, f, v)
    if body.is_primary:
        for c in (
            (
                await db.execute(
                    select(SupplierContact).where(
                        SupplierContact.supplier_id == s.id,
                        SupplierContact.id != row.id,
                    )
                )
            )
            .scalars()
            .all()
        ):
            c.is_primary = False
    await svc.apply_card_update(db, s, {"__touch__": True}, user.id, before=before)
    await db.commit()
    return {"id": str(row.id)}


@router.delete("/{supplier_id}/contacts/{contact_id}")
async def delete_contact(
    supplier_id: uuid.UUID,
    contact_id: uuid.UUID,
    db: AsyncSession = Depends(get_db),
    user: User = Depends(require_manager),
) -> dict:
    s = await _supplier_or_404(db, supplier_id)
    before = await svc.card_snapshot(db, s)
    row = await db.get(SupplierContact, contact_id)
    if row is None or row.supplier_id != s.id:
        raise HTTPException(404, "contact not found")
    await db.delete(row)
    await svc.apply_card_update(db, s, {"__touch__": True}, user.id, before=before)
    await db.commit()
    return {"ok": True}


# ---- locations (nested) ------------------------------------------------------------


@router.post("/{supplier_id}/locations")
async def add_location(
    supplier_id: uuid.UUID,
    body: LocationIn,
    db: AsyncSession = Depends(get_db),
    user: User = Depends(require_manager),
) -> dict:
    s = await _supplier_or_404(db, supplier_id)
    before = await svc.card_snapshot(db, s)
    row = SupplierLocation(supplier_id=s.id, **body.model_dump())
    if body.is_primary:
        await _unprimary_locations(db, s, exclude=None)
        # R1 invariant: the primary location mirrors onto the HQ fields
        s.region, s.city = row.region, row.city
    db.add(row)
    await svc.apply_card_update(db, s, {"__touch__": True}, user.id, before=before)
    await db.commit()
    return {"id": str(row.id)}


@router.patch("/{supplier_id}/locations/{location_id}")
async def patch_location(
    supplier_id: uuid.UUID,
    location_id: uuid.UUID,
    body: LocationPatch,
    db: AsyncSession = Depends(get_db),
    user: User = Depends(require_manager),
) -> dict:
    s = await _supplier_or_404(db, supplier_id)
    before = await svc.card_snapshot(db, s)
    row = await db.get(SupplierLocation, location_id)
    if row is None or row.supplier_id != s.id:
        raise HTTPException(404, "location not found")
    for f, v in body.model_dump(exclude_none=True).items():
        setattr(row, f, v)
    if body.is_primary:
        await _unprimary_locations(db, s, exclude=row.id)
        s.region, s.city = row.region, row.city
    await svc.apply_card_update(db, s, {"__touch__": True}, user.id, before=before)
    await db.commit()
    return {"id": str(row.id)}


@router.delete("/{supplier_id}/locations/{location_id}")
async def delete_location(
    supplier_id: uuid.UUID,
    location_id: uuid.UUID,
    db: AsyncSession = Depends(get_db),
    user: User = Depends(require_manager),
) -> dict:
    s = await _supplier_or_404(db, supplier_id)
    before = await svc.card_snapshot(db, s)
    row = await db.get(SupplierLocation, location_id)
    if row is None or row.supplier_id != s.id:
        raise HTTPException(404, "location not found")
    await db.delete(row)
    await svc.apply_card_update(db, s, {"__touch__": True}, user.id, before=before)
    await db.commit()
    return {"ok": True}


async def _unprimary_locations(db: AsyncSession, s: Supplier, exclude: uuid.UUID | None) -> None:
    q = select(SupplierLocation).where(SupplierLocation.supplier_id == s.id)
    if exclude is not None:
        q = q.where(SupplierLocation.id != exclude)
    for loc in (await db.execute(q)).scalars().all():
        loc.is_primary = False
