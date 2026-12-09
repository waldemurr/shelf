"""Hybrid supplier search (Q-016) — the SearchBackend seam the README promises.

Two arms, fused with Reciprocal Rank Fusion:
- lexical: ILIKE substrings (brand names, articles) UNION tsvector @@ query
  (russian morphology: "торт" matches "торты") — ordered by the tech_spec
  score f(category_match, data_completeness, price_presence), freshness
  tie-break;
- semantic: bge-m3 embeddings (pgvector, HNSW) ordered by cosine distance.

Degradation contract (R10 discipline): the flag off, an embedder error, or an
unembeddable query all collapse to the pure-lexical arm — the same result
shape, never an exception to the caller. `mode`/`semantic_note` in the outcome
let the API surface what actually ran.
"""

from __future__ import annotations

import logging
from dataclasses import dataclass, field
from typing import Any
from uuid import UUID

from sqlalchemy import bindparam, case, func, or_, select
from sqlalchemy.ext.asyncio import AsyncSession

from app.ai.embeddings import EmbedderError, embedder
from app.core.config import settings
from app.db.models import Category, Supplier, SupplierCategory, SupplierLocation
from app.workers.pipeline import resolve_category_terms

logger = logging.getLogger(__name__)

# RRF constant (standard k=60): dampens rank-1 dominance so both arms matter.
_RRF_K = 60
# vector-arm candidate pool before fusion; fixed — it is a top-K list by
# cosine distance, not a filtered scan.
_VECTOR_POOL = 100
# cosine-DISTANCE ceiling for the semantic arm: cards farther than this are
# unrelated to the query and would pollute the fused page. distance = 1 -
# similarity, and bge-m3 similarities sit in a narrow band (~0.5-0.75 for
# related cards), so 0.75 (= similarity 0.25) is the generous floor.
_SEMANTIC_MAX_DISTANCE = 0.75


@dataclass
class SearchOutcome:
    suppliers: list[Supplier]
    total: int
    mode: str = "lexical"  # hybrid | lexical
    semantic_note: str | None = None  # why the semantic arm did not run
    extra: dict[str, Any] = field(default_factory=dict)


def supplier_embedding_text(
    name: str | None, description: str | None, categories: list[str] | None
) -> str:
    """Card text the embedder sees: name + description + category names, so
    semantic matches hit both product lines and taxonomy words (Q-016)."""
    parts = [p.strip() for p in (name, description, *(categories or [])) if p and p.strip()]
    return "\n".join(parts)


class SearchBackend:
    """Lexical implementation and the seam for alternative backends (the
    README's promised extension point — a Qdrant/OpenSearch backend would
    subclass this and override `search`)."""

    name = "lexical"

    async def _filters(
        self, db: AsyncSession, q: str | None, category: str | None, region: str | None
    ) -> tuple[Any, Any, Any, list[UUID]]:
        """Shared WHERE fragments: (q_where, region_where, rank_matched, cat_ids)."""
        q_where = None
        if q:
            like = f"%{q}%"
            q_where = or_(
                Supplier.name.ilike(like),
                Supplier.description.ilike(like),
                # russian-stemmed full-text match (generated column, Q-016)
                Supplier.search_text.op("@@")(func.plainto_tsquery("russian", q)),
            )
        region_where = None
        if region:
            # R1: HQ region/city OR any branch location
            region_where = or_(
                Supplier.region == region,
                Supplier.city == region,
                Supplier.id.in_(
                    select(SupplierLocation.supplier_id).where(
                        or_(SupplierLocation.region == region, SupplierLocation.city == region)
                    )
                ),
            )
        cat_ids = await resolve_category_terms(db, [category]) if category else []
        rank_matched = None
        if category:
            # R2: names AND synonyms (the same mapping the extractor uses)
            rank_matched = select(SupplierCategory.supplier_id).where(
                SupplierCategory.category_id.in_(cat_ids or [UUID(int=0)])
            )
        return q_where, region_where, rank_matched, cat_ids

    @staticmethod
    def _score(rank_matched: Any) -> Any:
        """tech_spec ranking factors as one SQL expression: category match
        dominates, then completeness, then price presence (Q-016)."""
        score = func.coalesce(Supplier.data_completeness, 0.0)
        score += case((Supplier.price_value.is_not(None), 0.5), else_=0.0)
        if rank_matched is not None:
            score += case((Supplier.id.in_(rank_matched), 2.0), else_=0.0)
        return score

    async def search(
        self,
        db: AsyncSession,
        *,
        q: str | None,
        category: str | None,
        region: str | None,
        page: int,
        page_size: int,
    ) -> SearchOutcome:
        """Pure-lexical search — the pre-Q-016 contract plus tsvector matches."""
        q_where, region_where, rank_matched, cat_ids = await self._filters(
            db, q, category, region
        )
        stmt = select(Supplier)
        if q_where is not None:
            stmt = stmt.where(q_where)
        if region_where is not None:
            stmt = stmt.where(region_where)
        if category and not q:
            # category-only browse stays an explicit filter (R2)
            stmt = stmt.where(
                Supplier.id.in_(
                    select(SupplierCategory.supplier_id).where(
                        SupplierCategory.category_id.in_(cat_ids or [UUID(int=0)])
                    )
                )
            )

        freshness = func.coalesce(Supplier.last_seen_at, Supplier.created_at)
        order = []
        if rank_matched is not None and not q:
            # category-only browse keeps the R2 product rule ordering
            order.append(case((Supplier.id.in_(rank_matched), 0), else_=1))
        if q:
            order.append(self._score(rank_matched).desc())
        order += [Supplier.data_completeness.desc().nullslast(), freshness.desc()]

        total = (await db.execute(select(func.count()).select_from(stmt.subquery()))).scalar_one()
        rows = (
            (
                await db.execute(
                    stmt.order_by(*order).offset((page - 1) * page_size).limit(page_size)
                )
            )
            .scalars()
            .all()
        )
        return SearchOutcome(suppliers=list(rows), total=total, mode=self.name)

    async def _lexical_ids(
        self, db: AsyncSession, q: str, category: str | None, region: str | None, fetch: int
    ) -> tuple[list[UUID], int]:
        """Ranked lexical candidate ids (best-first, capped at `fetch`) + the
        lexical total."""
        q_where, region_where, rank_matched, _ = await self._filters(db, q, category, region)
        stmt = select(Supplier.id)
        if q_where is not None:
            stmt = stmt.where(q_where)
        if region_where is not None:
            stmt = stmt.where(region_where)
        freshness = func.coalesce(Supplier.last_seen_at, Supplier.created_at)
        order = [self._score(rank_matched).desc(), Supplier.data_completeness.desc().nullslast(),
                 freshness.desc()]
        total = (await db.execute(select(func.count()).select_from(stmt.subquery()))).scalar_one()
        ids = (await db.execute(stmt.order_by(*order).limit(fetch))).scalars().all()
        return list(ids), total

    async def _vector_ids(
        self,
        db: AsyncSession,
        qvec: list[float],
        category: str | None,
        region: str | None,
        limit: int,
    ) -> list[UUID]:
        """Cosine-distance nearest neighbors with embeddings + explicit filters
        respected. Raw SQL for the distance (pgvector operator + typed bind)."""
        _, region_where, _, cat_ids = await self._filters(db, None, category, region)
        stmt = select(Supplier.id).where(Supplier.embedding.is_not(None))
        if region_where is not None:
            stmt = stmt.where(region_where)
        if category:
            stmt = stmt.where(
                Supplier.id.in_(
                    select(SupplierCategory.supplier_id).where(
                        SupplierCategory.category_id.in_(cat_ids or [UUID(int=0)])
                    )
                )
            )
        # <=> cosine distance, HNSW-indexed (migration a9c4e7b1d2f8); the bind
        # goes through pgvector's type so asyncpg casts it correctly. The floor
        # keeps unrelated cards (orthogonal vectors) out of the result page —
        # kNN alone would always return its full pool. The threshold is bound
        # separately: a plain `dist < 0.25` literal would be coerced through the
        # VECTOR type processor (op("<=>") keeps the left type) and break.
        dist_where = Supplier.embedding.op("<=>")(
            bindparam("qvec_where", qvec, type_=Supplier.embedding.type)
        )
        dist_order = Supplier.embedding.op("<=>")(
            bindparam("qvec_order", qvec, type_=Supplier.embedding.type)
        )
        stmt = stmt.where(
            dist_where < bindparam("max_dist", _SEMANTIC_MAX_DISTANCE)
        )
        stmt = stmt.order_by(dist_order).limit(limit)
        return list((await db.execute(stmt)).scalars().all())


class HybridSearchBackend(SearchBackend):
    """Lexical UNION semantic, fused with RRF. Any embedder/flag failure
    degrades to the lexical arm — search never 500s on the embedder."""

    name = "hybrid"

    async def search(
        self,
        db: AsyncSession,
        *,
        q: str | None,
        category: str | None,
        region: str | None,
        page: int,
        page_size: int,
    ) -> SearchOutcome:
        if not q or not settings.SEMANTIC_SEARCH_ENABLED:
            out = await super().search(db, q=q, category=category, region=region,
                                       page=page, page_size=page_size)
            out.mode = "lexical"
            return out
        try:
            qvec = await embedder.embed_one(q)
        except EmbedderError as e:
            logger.warning("search: embedder unavailable, lexical-only: %s", e)
            out = await super().search(db, q=q, category=category, region=region,
                                       page=page, page_size=page_size)
            out.mode = "lexical"
            out.semantic_note = f"embedder unavailable: {type(e).__name__}"
            return out

        # lexical arm: enough candidates to fill the requested page with fusion
        fetch = min(max(page * page_size, 200), 500)
        lex_ids, total = await self._lexical_ids(db, q, category, region, fetch)
        try:
            vec_ids = await self._vector_ids(db, qvec, category, region, _VECTOR_POOL)
        except EmbedderError as e:  # transport errors surface here, not in embed
            logger.warning("search: vector arm failed, lexical-only: %s", e)
            vec_ids = []
        fused = rrf_fuse(lex_ids, vec_ids)
        # rows only semantic found are extra vs the lexical count
        union_total = total + len(set(vec_ids) - set(lex_ids))
        page_ids = fused[(page - 1) * page_size : (page - 1) * page_size + page_size]
        return SearchOutcome(
            suppliers=await _hydrate(db, page_ids),
            total=union_total,
            mode=self.name,
            extra={"vector_candidates": len(vec_ids)},
        )


def rrf_fuse(*ranked_lists: list[UUID], k: int = _RRF_K) -> list[UUID]:
    """Reciprocal Rank Fusion over best-first id lists; first-seen order
    breaks score ties (stable sort)."""
    scores: dict[UUID, float] = {}
    for lst in ranked_lists:
        for rank, sid in enumerate(lst):
            scores[sid] = scores.get(sid, 0.0) + 1.0 / (k + rank + 1)
    return sorted(scores, key=lambda s: -scores[s])


async def _hydrate(db: AsyncSession, ids: list[UUID]) -> list[Supplier]:
    if not ids:
        return []
    rows = (await db.execute(select(Supplier).where(Supplier.id.in_(ids)))).scalars().all()
    by_id = {s.id: s for s in rows}
    return [by_id[i] for i in ids if i in by_id]


backend = HybridSearchBackend()


async def search_suppliers(
    db: AsyncSession, q: str, limit: int = 5, *, category: str | None = None
) -> list[Supplier]:
    """Agent-tool entry (search_suppliers, Q-016): hybrid candidates with the
    same degradation contract; count = len(rows) as before the change."""
    out = await backend.search(db, q=q, category=category, region=None, page=1, page_size=limit)
    return out.suppliers


# ---- embedding maintenance ---------------------------------------------------


async def maybe_embed_supplier(db: AsyncSession, supplier: Supplier) -> bool:
    """Embed one card in-session (pipeline hook, Q-016): text = name +
    description + category names; embedding written via the ORM so it commits
    with the caller's transaction.

    NEVER raises: the flag off returns False immediately; an embedder failure
    is logged and the row simply has no embedding (lexical arm still matches).
    """
    if not settings.SEMANTIC_SEARCH_ENABLED:
        return False
    try:
        cats = (
            (
                await db.execute(
                    select(Category.name_ru, Category.name_en)
                    .join(SupplierCategory, SupplierCategory.category_id == Category.id)
                    .where(SupplierCategory.supplier_id == supplier.id)
                )
            )
            .all()
        )
        names = [n for pair in cats for n in pair if n]
        text = supplier_embedding_text(supplier.name, supplier.description, names)
        if not text:
            return False
        supplier.embedding = await embedder.embed_one(text)
        return True
    except EmbedderError as e:
        logger.warning(
            "pipeline: embedding failed for supplier %s (card stays lexical): %s",
            supplier.id, e,
        )
        return False
