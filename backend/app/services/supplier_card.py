"""R9: supplier card service — every manager write goes through here and
appends a supplier_card_history row (append-only; revert = a new row).

Snapshots cover the whole card: scalar fields + category ids + contacts +
locations, so a revert restores exactly what existed before a given change.
Dedup safety: name/website edits that collide with another supplier return a
409 from the router unless merge=true — a merge reassigns the duplicate's
contacts/locations/offers and writes a merge history row on BOTH cards.
"""

from __future__ import annotations

import logging
import re
import uuid
from collections import Counter
from typing import Any

from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from app.db.models import (
    Supplier,
    SupplierCardHistory,
    SupplierCategory,
    SupplierContact,
    SupplierLocation,
    SupplierOffer,
)

logger = logging.getLogger(__name__)

# R9 log-only edit counters (field -> count); reported on every write.
_CARD_EDITS: Counter[str] = Counter()

CARD_FIELDS = (
    "name",
    "description",
    "website",
    "region",
    "city",
    "operating_regions",
    "moq_text",
    "price_currency",
    "price_unit",
    "delivery_terms",
    "source_url",
)

CONTACT_FIELDS = (
    "location_id",
    "type",
    "value",
    "person_name",
    "role",
    "department",
    "is_primary",
    "source_url",
)

LOCATION_FIELDS = (
    "kind",
    "country",
    "region",
    "city",
    "address",
    "phone",
    "email",
    "operating_regions",
    "is_primary",
)


def normalize_name(name: str) -> str:
    """normalized_name is auto-derived from name, never directly editable."""
    return re.sub(r"\s+", " ", (name or "").lower()).strip()


def _jsonable(v: Any) -> Any:
    if isinstance(v, uuid.UUID):
        return str(v)
    if isinstance(v, str):
        return v
    if v is not None and not isinstance(v, (int, float, bool, list, dict)):
        return float(v)  # Numeric columns
    return v


async def card_snapshot(db: AsyncSession, supplier: Supplier) -> dict[str, Any]:
    """Full JSON snapshot of the card: fields + categories + contacts + locations."""
    fields = {f: _jsonable(getattr(supplier, f)) for f in CARD_FIELDS}
    fields["normalized_name"] = supplier.normalized_name
    cat_ids = (
        (
            await db.execute(
                select(SupplierCategory.category_id).where(
                    SupplierCategory.supplier_id == supplier.id
                )
            )
        )
        .scalars()
        .all()
    )
    contacts = (
        (
            await db.execute(
                select(SupplierContact).where(SupplierContact.supplier_id == supplier.id)
            )
        )
        .scalars()
        .all()
    )
    locations = (
        (
            await db.execute(
                select(SupplierLocation).where(SupplierLocation.supplier_id == supplier.id)
            )
        )
        .scalars()
        .all()
    )
    return {
        "fields": fields,
        "category_ids": [str(c) for c in cat_ids],
        "contacts": [
            {f: _jsonable(getattr(c, f)) for f in ("id", *CONTACT_FIELDS)} for c in contacts
        ],
        "locations": [
            {f: _jsonable(getattr(loc, f)) for f in ("id", *LOCATION_FIELDS)} for loc in locations
        ],
    }


async def insert_history(
    db: AsyncSession,
    supplier_id: uuid.UUID,
    action: str,
    before: dict | None,
    after: dict | None,
    changed_by: uuid.UUID | None,
    source: str = "card_edit",
    initiator: str = "manager",
) -> SupplierCardHistory:
    row = SupplierCardHistory(
        supplier_id=supplier_id,
        action=action,
        # R13: provenance — the deep-enrich tool and future agent surfaces
        # label their rows so the audit trail answers "who wrote this".
        source=source,
        initiator=initiator,
        snapshot_before=before,
        snapshot_after=after,
        changed_by=changed_by,
    )
    db.add(row)
    await db.flush()
    return row


async def find_website_collision(
    db: AsyncSession, supplier: Supplier, website: str | None
) -> Supplier | None:
    """Another supplier with the same non-empty website (dedup guard)."""
    if not website:
        return None
    row = (
        (
            await db.execute(
                select(Supplier).where(
                    Supplier.website == website,
                    Supplier.id != supplier.id,
                )
            )
        )
        .scalars()
        .first()
    )
    return row


async def find_name_collision(
    db: AsyncSession, supplier: Supplier, name: str
) -> Supplier | None:
    """Another supplier whose normalized_name equals the proposed name's."""
    norm = normalize_name(name)
    if not norm:
        return None
    row = (
        (
            await db.execute(
                select(Supplier).where(
                    Supplier.normalized_name == norm,
                    Supplier.id != supplier.id,
                )
            )
        )
        .scalars()
        .first()
    )
    return row


async def apply_card_update(
    db: AsyncSession,
    supplier: Supplier,
    data: dict[str, Any],
    user_id: uuid.UUID | None,
    before: dict[str, Any] | None = None,
) -> SupplierCardHistory:
    """Whitelisted scalar/category update + history row. normalized_name is
    re-derived from name on every write; categories replace the whole set when
    `category_ids` is present. `before` lets callers (nested contact/location
    writes) snapshot BEFORE their own mutation."""
    before = before if before is not None else await card_snapshot(db, supplier)
    for f in CARD_FIELDS:
        if f in data:
            setattr(supplier, f, data[f])
            _CARD_EDITS[f] += 1
    if "name" in data:
        supplier.normalized_name = normalize_name(data["name"])
        _CARD_EDITS["normalized_name(auto)"] += 1
    if "category_ids" in data:
        await _replace_categories(db, supplier, data["category_ids"])
        _CARD_EDITS["categories"] += 1
    logger.info(
        "supplier_card: edit supplier=%s fields=%s supplier_card_edits_total=%s",
        supplier.id,
        sorted(k for k in data if k != "category_ids"),
        dict(_CARD_EDITS),
    )
    await db.flush()
    after = await card_snapshot(db, supplier)
    return await insert_history(db, supplier.id, "update", before, after, user_id)


async def _replace_categories(
    db: AsyncSession, supplier: Supplier, category_ids: list[str]
) -> None:
    from app.db.models import Category

    wanted: set[uuid.UUID] = set()
    for raw in category_ids or []:
        try:
            cid = uuid.UUID(str(raw))
        except ValueError:
            # accept taxonomy names as well as ids (name_en or name_ru)
            cat = (
                (
                    await db.execute(
                        select(Category).where(
                            (Category.name_en == raw) | (Category.name_ru == raw)
                        )
                    )
                )
                .scalars()
                .first()
            )
            if cat is None:
                continue
            cid = cat.id
        wanted.add(cid)
    current_q = await db.execute(
        select(SupplierCategory.category_id).where(SupplierCategory.supplier_id == supplier.id)
    )
    current = {cid for cid in current_q.scalars().all()}
    for cid in wanted - current:
        db.add(SupplierCategory(supplier_id=supplier.id, category_id=cid))
    for cid in current - wanted:
        row = (
            (
                await db.execute(
                    select(SupplierCategory).where(
                        SupplierCategory.supplier_id == supplier.id,
                        SupplierCategory.category_id == cid,
                    )
                )
            )
            .scalars()
            .first()
        )
        if row is not None:
            await db.delete(row)


async def revert_card(
    db: AsyncSession,
    supplier: Supplier,
    history_id: uuid.UUID,
    user_id: uuid.UUID | None,
) -> SupplierCardHistory:
    """Restore the state recorded BEFORE a given history entry; appends a
    revert row (history itself is never mutated). Scalars, categories,
    contacts and locations are all restored."""
    rows = (
        (
            await db.execute(
                select(SupplierCardHistory)
                .where(SupplierCardHistory.supplier_id == supplier.id)
                .order_by(SupplierCardHistory.seq.desc())
            )
        )
        .scalars()
        .all()
    )
    target = next((r for r in rows if r.id == history_id), None)
    if target is None:
        raise ValueError("history entry not found for this supplier")
    snap = target.snapshot_before
    if not snap:
        raise ValueError("history entry has no snapshot to restore")

    before = await card_snapshot(db, supplier)
    fields = snap.get("fields") or {}
    for f in CARD_FIELDS:
        if f in fields:
            setattr(supplier, f, fields[f])
    supplier.normalized_name = fields.get("normalized_name") or supplier.normalized_name
    await db.flush()
    await _replace_categories(db, supplier, snap.get("category_ids") or [])
    await _restore_children(db, supplier, snap)
    after = await card_snapshot(db, supplier)
    return await insert_history(db, supplier.id, "revert", before, after, user_id)


async def _restore_children(db: AsyncSession, supplier: Supplier, snap: dict[str, Any]) -> None:
    """Replace the card's contacts/locations with the snapshotted sets, keeping
    row ids stable where they still exist (offers keep pointing at the same
    locations). Rows absent from the snapshot are deleted (their ids are gone
    from the card state the manager wants back)."""
    wanted_contacts = {c["id"]: c for c in snap.get("contacts") or []}
    current_contacts = (
        (
            await db.execute(
                select(SupplierContact).where(SupplierContact.supplier_id == supplier.id)
            )
        )
        .scalars()
        .all()
    )
    for c in current_contacts:
        if str(c.id) not in wanted_contacts:
            await db.delete(c)
    for cid, data in wanted_contacts.items():
        row = await db.get(SupplierContact, uuid.UUID(cid))
        if row is None or row.supplier_id != supplier.id:
            row = SupplierContact(supplier_id=supplier.id, id=uuid.UUID(cid))
            db.add(row)
        for f in CONTACT_FIELDS:
            if f in data:
                setattr(row, f, _jsonable(data[f]))

    wanted_locations = {loc["id"]: loc for loc in snap.get("locations") or []}
    current_locations = (
        (
            await db.execute(
                select(SupplierLocation).where(SupplierLocation.supplier_id == supplier.id)
            )
        )
        .scalars()
        .all()
    )
    for loc in current_locations:
        if str(loc.id) not in wanted_locations:
            await db.delete(loc)
    for lid, data in wanted_locations.items():
        row = await db.get(SupplierLocation, uuid.UUID(lid))
        if row is None or row.supplier_id != supplier.id:
            row = SupplierLocation(supplier_id=supplier.id, id=uuid.UUID(lid))
            db.add(row)
        for f in LOCATION_FIELDS:
            if f in data:
                setattr(row, f, _jsonable(data[f]))
    await db.flush()


async def merge_cards(
    db: AsyncSession,
    keep: Supplier,
    duplicate: Supplier,
    user_id: uuid.UUID | None,
) -> SupplierCardHistory:
    """Reassign the duplicate's contacts/locations/offers/categories to `keep`,
    write a merge history row on BOTH cards, then delete the duplicate row.
    Used when a name/website edit collides with an existing supplier and the
    manager explicitly confirms merge=true."""
    keep_before = await card_snapshot(db, keep)
    dup_snapshot = await card_snapshot(db, duplicate)

    # contacts: move; a value that already exists on `keep` is dropped (dedup)
    keep_values = {
        (c.type, c.value)
        for c in (
            (
                await db.execute(
                    select(SupplierContact).where(SupplierContact.supplier_id == keep.id)
                )
            )
            .scalars()
            .all()
        )
    }
    dup_contacts = (
        (
            await db.execute(
                select(SupplierContact).where(SupplierContact.supplier_id == duplicate.id)
            )
        )
        .scalars()
        .all()
    )
    for c in dup_contacts:
        if (c.type, c.value) in keep_values:
            await db.delete(c)
        else:
            c.supplier_id = keep.id

    dup_locations = (
        (
            await db.execute(
                select(SupplierLocation).where(SupplierLocation.supplier_id == duplicate.id)
            )
        )
        .scalars()
        .all()
    )
    for loc in dup_locations:
        loc.supplier_id = keep.id

    dup_offers = (
        (
            await db.execute(
                select(SupplierOffer).where(SupplierOffer.supplier_id == duplicate.id)
            )
        )
        .scalars()
        .all()
    )
    for o in dup_offers:
        o.supplier_id = keep.id

    # categories: union
    keep_cats = set(
        (
            await db.execute(
                select(SupplierCategory.category_id).where(SupplierCategory.supplier_id == keep.id)
            )
        )
        .scalars()
        .all()
    )
    dup_cats = (
        (
            await db.execute(
                select(SupplierCategory.category_id).where(
                    SupplierCategory.supplier_id == duplicate.id
                )
            )
        )
        .scalars()
        .all()
    )
    for cid in set(dup_cats) - keep_cats:
        db.add(SupplierCategory(supplier_id=keep.id, category_id=cid))
    for row in (
        (
            await db.execute(
                select(SupplierCategory).where(SupplierCategory.supplier_id == duplicate.id)
            )
        )
        .scalars()
        .all()
    ):
        await db.delete(row)

    # if the duplicate held richer scalars, keep them where `keep` has none
    for f in CARD_FIELDS:
        if getattr(keep, f) in (None, "") and getattr(duplicate, f) not in (None, ""):
            setattr(keep, f, getattr(duplicate, f))
    if keep.region is None and duplicate.region:
        keep.region = duplicate.region
    await db.flush()

    dup_row = await insert_history(
        db,
        duplicate.id,
        "merge",
        dup_snapshot,
        {"merged_into": str(keep.id)},
        user_id,
    )
    await insert_history(
        db, keep.id, "merge", keep_before, await card_snapshot(db, keep), user_id
    )
    await db.delete(duplicate)
    await db.flush()
    return dup_row
