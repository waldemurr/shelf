from __future__ import annotations

import uuid
from datetime import datetime

from pgvector.sqlalchemy import VECTOR
from sqlalchemy import (
    BigInteger,
    Boolean,
    Computed,
    DateTime,
    ForeignKey,
    Identity,
    Integer,
    Numeric,
    String,
    Text,
    func,
)
from sqlalchemy.dialects.postgresql import ARRAY, BYTEA, JSONB, UUID
from sqlalchemy.orm import DeclarativeBase, Mapped, mapped_column, relationship
from sqlalchemy.types import UserDefinedType


class TSVector(UserDefinedType):
    """Postgres tsvector — generated column (suppliers.search_text, Q-016);
    the ORM only reads/filters it, writes are the database's job."""

    cache_ok = True

    def get_col_spec(self, **kw) -> str:
        return "TSVECTOR"


class Base(DeclarativeBase):
    pass


def _uuid() -> uuid.UUID:
    return uuid.uuid4()


class Supplier(Base):
    __tablename__ = "suppliers"
    id: Mapped[uuid.UUID] = mapped_column(UUID(as_uuid=True), primary_key=True, default=_uuid)
    name: Mapped[str] = mapped_column(String(255), index=True)
    normalized_name: Mapped[str | None] = mapped_column(String(255), index=True)
    description: Mapped[str | None] = mapped_column(Text)
    website: Mapped[str | None] = mapped_column(String(512))
    source_url: Mapped[str | None] = mapped_column(String(1024))
    source_id: Mapped[str | None] = mapped_column(String(128))
    region: Mapped[str | None] = mapped_column(String(128), index=True)
    city: Mapped[str | None] = mapped_column(String(128))
    operating_regions: Mapped[list[str] | None] = mapped_column(ARRAY(String))
    moq_text: Mapped[str | None] = mapped_column(String(255))
    price_value: Mapped[float | None] = mapped_column(Numeric(14, 2))
    price_currency: Mapped[str | None] = mapped_column(String(8))
    price_unit: Mapped[str | None] = mapped_column(String(64))
    certificates: Mapped[dict | None] = mapped_column(JSONB)
    # raw enrichment bookkeeping: partial flags, second-hop url, extraction notes
    meta: Mapped[dict | None] = mapped_column(JSONB)
    delivery_terms: Mapped[str | None] = mapped_column(Text)
    rating: Mapped[float | None] = mapped_column(Numeric(4, 2))
    data_completeness: Mapped[float | None] = mapped_column(Numeric(4, 2))
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), server_default=func.now())
    updated_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), server_default=func.now(), onupdate=func.now()
    )
    last_seen_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))
    # Q-016 hybrid search: lexical arm = name/description tsvector (russian,
    # generated — see migration), semantic arm = bge-m3 embedding (1024 dims).
    # Both are NULL-safe: rows without embeddings still rank in the lexical arm.
    search_text: Mapped[str | None] = mapped_column(
        TSVector,
        Computed(
            "to_tsvector('russian', coalesce(name, '') || ' ' || coalesce(description, ''))",
            persisted=True,
        ),
    )
    embedding: Mapped[list[float] | None] = mapped_column(VECTOR(1024), nullable=True)

    contacts = relationship(
        "SupplierContact", back_populates="supplier", cascade="all, delete-orphan"
    )
    categories = relationship(
        "SupplierCategory", back_populates="supplier", cascade="all, delete-orphan"
    )
    locations = relationship(
        "SupplierLocation", back_populates="supplier", cascade="all, delete-orphan"
    )


class Category(Base):
    __tablename__ = "categories"
    id: Mapped[uuid.UUID] = mapped_column(UUID(as_uuid=True), primary_key=True, default=_uuid)
    name_ru: Mapped[str] = mapped_column(String(128))
    name_en: Mapped[str] = mapped_column(String(128))
    parent_id: Mapped[uuid.UUID | None] = mapped_column(
        UUID(as_uuid=True), ForeignKey("categories.id")
    )
    synonyms: Mapped[list[str] | None] = mapped_column(ARRAY(String))


class SupplierCategory(Base):
    __tablename__ = "supplier_categories"
    supplier_id: Mapped[uuid.UUID] = mapped_column(
        UUID(as_uuid=True), ForeignKey("suppliers.id"), primary_key=True
    )
    category_id: Mapped[uuid.UUID] = mapped_column(
        UUID(as_uuid=True), ForeignKey("categories.id"), primary_key=True
    )
    supplier = relationship("Supplier", back_populates="categories")


class SupplierLocation(Base):
    """R1: branches/stores/warehouses under ONE supplier card (HQ stays on
    suppliers.region/city for backward compatibility; the primary location is
    mirrored there on write)."""

    __tablename__ = "supplier_locations"
    id: Mapped[uuid.UUID] = mapped_column(UUID(as_uuid=True), primary_key=True, default=_uuid)
    supplier_id: Mapped[uuid.UUID] = mapped_column(
        UUID(as_uuid=True), ForeignKey("suppliers.id"), index=True
    )
    kind: Mapped[str] = mapped_column(String(16), default="branch")  # hq|branch|store|warehouse
    country: Mapped[str | None] = mapped_column(String(64))
    region: Mapped[str | None] = mapped_column(String(128), index=True)
    city: Mapped[str | None] = mapped_column(String(128))
    address: Mapped[str | None] = mapped_column(Text)
    phone: Mapped[str | None] = mapped_column(String(64))
    email: Mapped[str | None] = mapped_column(String(128))
    operating_regions: Mapped[list[str] | None] = mapped_column(ARRAY(String))
    is_primary: Mapped[bool] = mapped_column(Boolean, default=False)
    meta: Mapped[dict | None] = mapped_column(JSONB)
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), server_default=func.now())
    updated_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), server_default=func.now(), onupdate=func.now()
    )
    supplier = relationship("Supplier", back_populates="locations")


class SupplierContact(Base):
    __tablename__ = "supplier_contacts"
    id: Mapped[uuid.UUID] = mapped_column(UUID(as_uuid=True), primary_key=True, default=_uuid)
    supplier_id: Mapped[uuid.UUID] = mapped_column(UUID(as_uuid=True), ForeignKey("suppliers.id"))
    # NULL = supplier-level (shared/HQ); set = attached to a supplier_locations row (R1)
    location_id: Mapped[uuid.UUID | None] = mapped_column(
        UUID(as_uuid=True), ForeignKey("supplier_locations.id")
    )
    type: Mapped[str] = mapped_column(String(32))  # phone | email | telegram | whatsapp
    value: Mapped[str] = mapped_column(String(255))
    person_name: Mapped[str | None] = mapped_column(Text)
    role: Mapped[str | None] = mapped_column(Text)  # продажи | логистика | бухгалтерия | ...
    department: Mapped[str | None] = mapped_column(Text)
    is_primary: Mapped[bool] = mapped_column(Boolean, default=False)
    source_url: Mapped[str | None] = mapped_column(Text)
    is_verified: Mapped[bool] = mapped_column(Boolean, default=False)
    supplier = relationship("Supplier", back_populates="contacts")


class Source(Base):
    __tablename__ = "sources"
    id: Mapped[uuid.UUID] = mapped_column(UUID(as_uuid=True), primary_key=True, default=_uuid)
    name: Mapped[str] = mapped_column(String(255))
    base_url: Mapped[str] = mapped_column(String(1024), unique=True)
    adapter_key: Mapped[str | None] = mapped_column(String(64))
    enabled: Mapped[bool] = mapped_column(Boolean, default=True)
    kind: Mapped[str] = mapped_column(
        String(32), default="directory"
    )  # directory | discovered | manual
    discovered_from_url: Mapped[str | None] = mapped_column(String(1024))
    discovered_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))
    crawl_interval: Mapped[int] = mapped_column(Integer, default=86400)
    last_run: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))


class CrawlJob(Base):
    __tablename__ = "crawl_jobs"
    id: Mapped[uuid.UUID] = mapped_column(UUID(as_uuid=True), primary_key=True, default=_uuid)
    source_id: Mapped[uuid.UUID | None] = mapped_column(
        UUID(as_uuid=True), ForeignKey("sources.id")
    )
    status: Mapped[str] = mapped_column(
        String(32), default="pending"
    )  # pending|running|done|failed
    payload: Mapped[dict | None] = mapped_column(JSONB)
    attempts: Mapped[int] = mapped_column(Integer, default=0)
    error: Mapped[str | None] = mapped_column(Text)
    scheduled_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), server_default=func.now()
    )
    finished_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))


class DiscoveryRun(Base):
    __tablename__ = "discovery_runs"
    id: Mapped[uuid.UUID] = mapped_column(UUID(as_uuid=True), primary_key=True, default=_uuid)
    user_id: Mapped[uuid.UUID | None] = mapped_column(UUID(as_uuid=True), ForeignKey("users.id"))
    query: Mapped[str] = mapped_column(String(512))
    region: Mapped[str | None] = mapped_column(String(128))
    status: Mapped[str] = mapped_column(
        String(32), default="pending"
    )  # pending|running|done|failed
    sources_found: Mapped[int] = mapped_column(Integer, default=0)
    # found vs already known: a re-run of the same query finds 0 *new* sources
    # but N existing ones — surfaced so the UI does not show a false "0/0".
    sources_new: Mapped[int] = mapped_column(Integer, default=0)
    sources_existing: Mapped[int] = mapped_column(Integer, default=0)
    suppliers_found: Mapped[int] = mapped_column(Integer, default=0)
    # per-run observability: rounds, queries, fetch/fallback/junk counters,
    # LLM usage, rejection reasons, enrichment outcomes.
    stats: Mapped[dict] = mapped_column(JSONB, default=dict)
    started_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), server_default=func.now())
    finished_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))


class User(Base):
    __tablename__ = "users"
    id: Mapped[uuid.UUID] = mapped_column(UUID(as_uuid=True), primary_key=True, default=_uuid)
    email: Mapped[str] = mapped_column(String(255), unique=True, index=True)
    password_hash: Mapped[str] = mapped_column(String(255))
    locale: Mapped[str] = mapped_column(String(8), default="ru")
    role: Mapped[str] = mapped_column(String(16), default="buyer")  # buyer | manager
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), server_default=func.now())
    # R16: registration verification (Mailtrap SMTP). Only the SHA-256 hash of
    # the single-use token is stored; the raw token lives in the email link.
    email_verified: Mapped[bool] = mapped_column(
        Boolean, default=False, server_default="false", nullable=False
    )
    email_verification_token: Mapped[str | None] = mapped_column(String(64), nullable=True)
    email_verification_sent_at: Mapped[datetime | None] = mapped_column(
        DateTime(timezone=True), nullable=True
    )
    # R15 (admin panel): lifecycle fields — deactivation instead of hard delete,
    # last-login visibility for the admin table.
    is_active: Mapped[bool] = mapped_column(Boolean, default=True, server_default="true", nullable=False)
    last_login_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True), nullable=True)
    # R15: admin-initiated password reset (same hashed-single-use-token pattern).
    password_reset_token: Mapped[str | None] = mapped_column(String(64), nullable=True)
    password_reset_sent_at: Mapped[datetime | None] = mapped_column(
        DateTime(timezone=True), nullable=True
    )


class RuntimeSetting(Base):
    """R15: admin-editable runtime settings (whitelisted keys only, validated
    server-side). The whitelist in app.core.runtime defines type + range; the
    refresh layer pushes values onto the settings singleton in every process."""

    __tablename__ = "runtime_settings"
    key: Mapped[str] = mapped_column(String(64), primary_key=True)
    value: Mapped[str] = mapped_column(String(256))
    updated_by: Mapped[uuid.UUID | None] = mapped_column(UUID(as_uuid=True))
    updated_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), server_default=func.now())


class RuntimeSettingHistory(Base):
    """R15: audit trail for every settings change (key, old, new, who, when)."""

    __tablename__ = "runtime_settings_history"
    id: Mapped[uuid.UUID] = mapped_column(UUID(as_uuid=True), primary_key=True, default=_uuid)
    key: Mapped[str] = mapped_column(String(64), index=True)
    old_value: Mapped[str | None] = mapped_column(String(256), nullable=True)
    new_value: Mapped[str | None] = mapped_column(String(256), nullable=True)
    changed_by: Mapped[uuid.UUID | None] = mapped_column(UUID(as_uuid=True))
    changed_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), server_default=func.now())


class UserNote(Base):
    __tablename__ = "user_notes"
    id: Mapped[uuid.UUID] = mapped_column(UUID(as_uuid=True), primary_key=True, default=_uuid)
    user_id: Mapped[uuid.UUID] = mapped_column(UUID(as_uuid=True), ForeignKey("users.id"))
    supplier_id: Mapped[uuid.UUID] = mapped_column(UUID(as_uuid=True), ForeignKey("suppliers.id"))
    note: Mapped[str] = mapped_column(Text)
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), server_default=func.now())


class SavedSupplier(Base):
    __tablename__ = "saved_suppliers"
    user_id: Mapped[uuid.UUID] = mapped_column(
        UUID(as_uuid=True), ForeignKey("users.id"), primary_key=True
    )
    supplier_id: Mapped[uuid.UUID] = mapped_column(
        UUID(as_uuid=True), ForeignKey("suppliers.id"), primary_key=True
    )
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), server_default=func.now())


class DiscoveryRequest(Base):
    """R17: a buyer's discovery wish, queued for manager/admin approval.
    Buyers never start runs directly; a manager approving creates the run and
    keeps it attributed to the requester (they can poll its results)."""

    __tablename__ = "discovery_requests"
    id: Mapped[uuid.UUID] = mapped_column(UUID(as_uuid=True), primary_key=True, default=_uuid)
    user_id: Mapped[uuid.UUID] = mapped_column(UUID(as_uuid=True), ForeignKey("users.id"))
    query: Mapped[str] = mapped_column(String(512))
    region: Mapped[str | None] = mapped_column(String(128), nullable=True)
    rationale: Mapped[str | None] = mapped_column(Text, nullable=True)
    status: Mapped[str] = mapped_column(
        String(16), default="pending"
    )  # pending | approved | rejected | started
    review_note: Mapped[str | None] = mapped_column(Text, nullable=True)
    reviewed_by: Mapped[uuid.UUID | None] = mapped_column(UUID(as_uuid=True), ForeignKey("users.id"))
    reviewed_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True), nullable=True)
    run_id: Mapped[uuid.UUID | None] = mapped_column(UUID(as_uuid=True), nullable=True)
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), server_default=func.now())


class SearchEvent(Base):
    __tablename__ = "search_events"
    id: Mapped[uuid.UUID] = mapped_column(UUID(as_uuid=True), primary_key=True, default=_uuid)
    user_id: Mapped[uuid.UUID | None] = mapped_column(UUID(as_uuid=True), ForeignKey("users.id"))
    query: Mapped[str | None] = mapped_column(String(512))
    filters: Mapped[dict | None] = mapped_column(JSONB)
    result_count: Mapped[int] = mapped_column(Integer, default=0)
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), server_default=func.now())


class UserLLMConfig(Base):
    """R4: bring-your-own LLM key. The key is Fernet-encrypted at rest with
    USER_SECRETS_KEY and is never returned by the API (last4 only)."""

    __tablename__ = "user_llm_configs"
    id: Mapped[uuid.UUID] = mapped_column(UUID(as_uuid=True), primary_key=True, default=_uuid)
    user_id: Mapped[uuid.UUID] = mapped_column(
        UUID(as_uuid=True), ForeignKey("users.id"), unique=True, index=True
    )
    provider: Mapped[str] = mapped_column(String(64))  # openai-compatible | openrouter | ...
    base_url: Mapped[str] = mapped_column(String(512))
    model: Mapped[str] = mapped_column(String(128))
    api_key_enc: Mapped[bytes] = mapped_column(BYTEA())
    is_default: Mapped[bool] = mapped_column(Boolean, default=True)
    monthly_token_budget: Mapped[int | None] = mapped_column(BigInteger)
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), server_default=func.now())
    last_used_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))


class SupplierOffer(Base):
    """R3: a manual offer recorded by a manager — prices by volume, capacity,
    freshness. One supplier card per location; location_id NULL = card-level."""

    __tablename__ = "supplier_offers"
    id: Mapped[uuid.UUID] = mapped_column(UUID(as_uuid=True), primary_key=True, default=_uuid)
    supplier_id: Mapped[uuid.UUID] = mapped_column(
        UUID(as_uuid=True), ForeignKey("suppliers.id"), index=True
    )
    location_id: Mapped[uuid.UUID | None] = mapped_column(
        UUID(as_uuid=True), ForeignKey("supplier_locations.id")
    )
    category_id: Mapped[uuid.UUID | None] = mapped_column(
        UUID(as_uuid=True), ForeignKey("categories.id")
    )
    # [{min, max, price, currency, unit}] — price by volume
    price_tiers: Mapped[list | None] = mapped_column(JSONB)
    moq_min: Mapped[float | None] = mapped_column(Numeric(14, 2))
    moq_max: Mapped[float | None] = mapped_column(Numeric(14, 2))
    moq_unit: Mapped[str | None] = mapped_column(String(64))
    capacity_value: Mapped[float | None] = mapped_column(Numeric(14, 2))
    capacity_period: Mapped[str | None] = mapped_column(String(32))  # день|месяц|год
    valid_from: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))
    valid_until: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))
    source: Mapped[str] = mapped_column(String(16), default="manual_call")
    # manual_call | site | extraction
    recorded_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), server_default=func.now()
    )
    recorded_by: Mapped[uuid.UUID | None] = mapped_column(UUID(as_uuid=True), ForeignKey("users.id"))
    confidence: Mapped[float | None] = mapped_column(Numeric(3, 2))
    notes: Mapped[str | None] = mapped_column(Text)
    meta: Mapped[dict | None] = mapped_column(JSONB)
    is_deleted: Mapped[bool] = mapped_column(Boolean, default=False)
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), server_default=func.now())
    updated_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), server_default=func.now(), onupdate=func.now()
    )


class SupplierOfferHistory(Base):
    """R3: append-only audit trail. Every write inserts one row with full
    before/after snapshots; revert = a NEW row restoring the prior snapshot."""

    __tablename__ = "supplier_offer_history"
    id: Mapped[uuid.UUID] = mapped_column(UUID(as_uuid=True), primary_key=True, default=_uuid)
    # monotonic write order: changed_at ties within one transaction are common
    seq: Mapped[int] = mapped_column(BigInteger, Identity(), unique=True)
    offer_id: Mapped[uuid.UUID] = mapped_column(
        UUID(as_uuid=True), ForeignKey("supplier_offers.id"), index=True
    )
    snapshot_before: Mapped[dict | None] = mapped_column(JSONB)
    snapshot_after: Mapped[dict | None] = mapped_column(JSONB)
    action: Mapped[str] = mapped_column(String(16))  # create | update | revert
    reverted_from_history_id: Mapped[uuid.UUID | None] = mapped_column(UUID(as_uuid=True))
    changed_by: Mapped[uuid.UUID | None] = mapped_column(UUID(as_uuid=True), ForeignKey("users.id"))
    changed_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), server_default=func.now())


class AgentFolder(Base):
    """R8: a user's folder grouping agent conversations."""

    __tablename__ = "agent_folders"
    id: Mapped[uuid.UUID] = mapped_column(UUID(as_uuid=True), primary_key=True, default=_uuid)
    user_id: Mapped[uuid.UUID] = mapped_column(UUID(as_uuid=True), ForeignKey("users.id"), index=True)
    name: Mapped[str] = mapped_column(String(128))
    position: Mapped[int] = mapped_column(Integer, default=0)
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), server_default=func.now())
    updated_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), server_default=func.now())


class AgentSession(Base):
    """R8: one conversation with the agent. folder_id NULL = root level.
    Deleting a folder REPERTS its sessions to root (SET NULL) — history is
    never cascade-deleted with a folder."""

    __tablename__ = "agent_sessions"
    id: Mapped[uuid.UUID] = mapped_column(UUID(as_uuid=True), primary_key=True, default=_uuid)
    user_id: Mapped[uuid.UUID] = mapped_column(UUID(as_uuid=True), ForeignKey("users.id"), index=True)
    folder_id: Mapped[uuid.UUID | None] = mapped_column(
        UUID(as_uuid=True), ForeignKey("agent_folders.id", ondelete="SET NULL")
    )
    title: Mapped[str] = mapped_column(String(256), default="")
    position: Mapped[int] = mapped_column(Integer, default=0)
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), server_default=func.now())
    last_message_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), server_default=func.now())


class AgentMessage(Base):
    """R8: one turn in a session. Assistant `content` stores the unified
    contract verbatim (post-to_jsonable); `result_ref` is a compact pointer so
    the UI can re-open results without duplicating them."""

    __tablename__ = "agent_messages"
    id: Mapped[uuid.UUID] = mapped_column(UUID(as_uuid=True), primary_key=True, default=_uuid)
    # monotonic per-database write order: created_at ties within one transaction
    # are the norm (server_default now()), and uuid4 ids do not order rows.
    seq: Mapped[int] = mapped_column(BigInteger, Identity())
    session_id: Mapped[uuid.UUID] = mapped_column(
        UUID(as_uuid=True), ForeignKey("agent_sessions.id", ondelete="CASCADE"), index=True
    )
    role: Mapped[str] = mapped_column(String(16))  # user | assistant
    content: Mapped[dict] = mapped_column(JSONB)
    action: Mapped[str | None] = mapped_column(String(32))
    result_ref: Mapped[dict | None] = mapped_column(JSONB)
    tool_mode: Mapped[str | None] = mapped_column(String(16))
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), server_default=func.now())


class SupplierCardHistory(Base):
    """R9: append-only audit trail for supplier-card edits. Every manager write
    (scalar fields, categories, contacts, locations, merge) inserts one row
    with full before/after card snapshots; revert = a NEW row restoring a prior
    snapshot (history itself is never mutated). seq is a database-global
    Identity — monotonic per supplier follows from that."""

    __tablename__ = "supplier_card_history"
    id: Mapped[uuid.UUID] = mapped_column(UUID(as_uuid=True), primary_key=True, default=_uuid)
    seq: Mapped[int] = mapped_column(BigInteger, Identity())
    # soft reference, no FK: a merge history row must survive the deletion of
    # the merged-away supplier (same pattern as offer history's
    # reverted_from_history_id)
    supplier_id: Mapped[uuid.UUID] = mapped_column(UUID(as_uuid=True), index=True)
    action: Mapped[str] = mapped_column(String(16))  # create | update | revert | merge
    # R13: what wrote the row ("card_edit" | "deep_enrich" | "merge" | "revert")
    # and through which surface ("manager" | "agent" | "system").
    source: Mapped[str] = mapped_column(String(24), default="card_edit", server_default="card_edit")
    initiator: Mapped[str] = mapped_column(String(16), default="manager", server_default="manager")
    snapshot_before: Mapped[dict | None] = mapped_column(JSONB)
    snapshot_after: Mapped[dict | None] = mapped_column(JSONB)
    changed_by: Mapped[uuid.UUID | None] = mapped_column(UUID(as_uuid=True), ForeignKey("users.id"))
    changed_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), server_default=func.now())


class AppCounter(Base):
    """R13: named global counters (deep_enrich_runs, ...) — SQL-observable
    stats for agent-driven work that is not a discovery run."""

    __tablename__ = "app_counters"
    key: Mapped[str] = mapped_column(String(64), primary_key=True)
    value: Mapped[int] = mapped_column(BigInteger, default=0)
    updated_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), server_default=func.now())
