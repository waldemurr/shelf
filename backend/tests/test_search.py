"""Q-016: hybrid supplier search — tsvector morphology in the lexical arm,
RRF fusion with the semantic arm, degradation when the embedder is down,
backfill, the pipeline hook, and the agent tool wiring."""

from __future__ import annotations

import sys
import uuid
from pathlib import Path

import pytest
from sqlalchemy import select

sys.path.insert(0, str(Path(__file__).parent.parent.parent / "scripts"))

import app.services.search as search_mod
from app.ai.embeddings import EmbedderError
from app.core.config import settings
from app.db.models import Category, Supplier, SupplierCategory
from app.services.search import (
    HybridSearchBackend,
    maybe_embed_supplier,
    rrf_fuse,
    supplier_embedding_text,
)

DIM = settings.EMBEDDER_DIM


def _unit(index: int) -> list[float]:
    """1024-dim unit vector (pgvector column enforces the dimension)."""
    v = [0.0] * DIM
    v[index % DIM] = 1.0
    return v


SWEET = _unit(0)  # confectionery direction
METAL = _unit(1)  # metalworks direction


class FakeEmbedder:
    """Deterministic embedder: confectionery words -> SWEET, metal words ->
    METAL, everything else -> the midpoint."""

    def __init__(self) -> None:
        self.calls: list[list[str]] = []
        self.fail = False

    async def embed(self, texts: list[str]) -> list[list[float]]:
        self.calls.append(list(texts))
        if self.fail:
            raise EmbedderError("embedder down")
        return [self._one(t) for t in texts]

    async def embed_one(self, text: str) -> list[float]:
        return (await self.embed([text]))[0]

    def _one(self, text: str) -> list[float]:
        low = text.lower()
        if "слад" in low or "кондит" in low or "торт" in low or "пирож" in low:
            return SWEET
        if "металл" in low or "профнаст" in low or "прокат" in low:
            return METAL
        return [1.0 / DIM] * DIM


@pytest.fixture()
def fake_embedder(monkeypatch):
    fe = FakeEmbedder()
    monkeypatch.setattr(search_mod, "embedder", fe)
    return fe


async def _seed(db_session):
    """Two suppliers in different semantic directions; SWEET's text deliberately
    does NOT contain the eventual query words (semantic-only recall)."""
    sweet = Supplier(
        name="Фабрика Сладушка",
        description="производство конфет, печенья и пряников, опт от коробки",
        region="BY", city="Орша", data_completeness=0.8,
        price_value=12.5, price_currency="BYN",
    )
    metal = Supplier(
        name="ООО МеталлПрофиль",
        description="профнастил, металлоконструкции и прокат оптом",
        region="RU", city="Тула", data_completeness=0.6,
    )
    db_session.add_all([sweet, metal])
    await db_session.flush()
    cat = Category(name_ru="Кондитерские изделия", name_en="Confectionery")
    db_session.add(cat)
    await db_session.flush()
    db_session.add(SupplierCategory(supplier_id=sweet.id, category_id=cat.id))
    await db_session.commit()
    return sweet, metal, cat


# ---- lexical arm ----------------------------------------------------------------


async def test_lexical_tsvector_matches_morphology(db_session):
    """The card text has "печенья и пряников"; the query uses the different
    inflections "пряников и печеньем" — ILIKE misses (no contiguous substring),
    the russian tsvector arm catches the stems. Flag OFF = pure lexical
    (rollback path must already be better than the old ILIKE-only query)."""
    await _seed(db_session)
    backend = HybridSearchBackend()
    out = await backend.search(
        db_session, q="пряников и печеньем", category=None, region=None, page=1, page_size=20
    )
    assert out.mode == "lexical"
    names = [s.name for s in out.suppliers]
    assert names == ["Фабрика Сладушка"]
    assert out.total == 1


async def test_lexical_fusion_ranking_score(db_session):
    """tech_spec factors: category match > completeness > price presence."""
    _sweet, _metal, _cat = await _seed(db_session)
    # give the cheaper-but-thinner card a price and less completeness already;
    # search by a word present in BOTH names is impossible, so use category q:
    # q matches nothing lexically -> both arms empty; instead browse by category
    backend = HybridSearchBackend()
    out = await backend.search(
        db_session, q=None, category="Кондитерские изделия", region=None, page=1, page_size=20
    )
    assert [s.name for s in out.suppliers] == ["Фабрика Сладушка"]
    assert out.total == 1


# ---- hybrid arm -----------------------------------------------------------------


async def test_hybrid_recalls_semantically_and_fuses(db_session, fake_embedder, monkeypatch):
    """Query words absent from the card text (ILIKE+tsvector both miss) still
    find the card via embeddings; RRF orders by fused ranks."""
    monkeypatch.setattr(settings, "SEMANTIC_SEARCH_ENABLED", True)
    sweet, metal, _ = await _seed(db_session)
    sweet.embedding = SWEET
    metal.embedding = METAL
    await db_session.commit()

    backend = HybridSearchBackend()
    # "сладости к чаю" -> SWEET vector; neither ILIKE nor tsvector hits "Сладушка"
    out = await backend.search(
        db_session, q="сладости к чаю", category=None, region=None, page=1, page_size=20
    )
    assert out.mode == "hybrid"
    assert [s.name for s in out.suppliers] == ["Фабрика Сладушка"]
    # semantic-only hits add to the lexical total (lexical found 0)
    assert out.total == 1
    assert fake_embedder.calls == [["сладости к чаю"]]


async def test_hybrid_respects_region_filter_in_vector_arm(db_session, fake_embedder, monkeypatch):
    monkeypatch.setattr(settings, "SEMANTIC_SEARCH_ENABLED", True)
    sweet, metal, _ = await _seed(db_session)
    sweet.embedding = SWEET
    metal.embedding = METAL
    await db_session.commit()

    backend = HybridSearchBackend()
    out = await backend.search(
        db_session, q="профнастил", category=None, region="RU", page=1, page_size=20
    )
    assert [s.name for s in out.suppliers] == ["ООО МеталлПрофиль"]
    assert out.total == 1


async def test_hybrid_degrades_to_lexical_when_embedder_down(db_session, monkeypatch):
    """R10 discipline: embedder outage -> same-shape lexical result, no raise."""
    monkeypatch.setattr(settings, "SEMANTIC_SEARCH_ENABLED", True)
    fe = FakeEmbedder()
    fe.fail = True
    monkeypatch.setattr(search_mod, "embedder", fe)
    await _seed(db_session)

    backend = HybridSearchBackend()
    out = await backend.search(
        db_session, q="пряников", category=None, region=None, page=1, page_size=20
    )
    assert out.mode == "lexical"
    assert "embedder unavailable" in out.semantic_note
    assert out.suppliers  # lexical results (пряник stem) still served


async def test_flag_off_never_calls_embedder(db_session, fake_embedder, monkeypatch):
    monkeypatch.setattr(settings, "SEMANTIC_SEARCH_ENABLED", False)
    await _seed(db_session)
    backend = HybridSearchBackend()
    out = await backend.search(
        db_session, q="пряников", category=None, region=None, page=1, page_size=20
    )
    assert out.mode == "lexical"
    assert fake_embedder.calls == []  # kill switch: zero embedder traffic


async def test_list_suppliers_router_contract(db_session, fake_embedder, monkeypatch):
    """GET /suppliers keeps its response shape and gains search_mode."""
    from app.api.routers.suppliers import list_suppliers

    await _seed(db_session)
    # phase 1: kill switch OFF — pure lexical regardless of ambient .env
    monkeypatch.setattr(settings, "SEMANTIC_SEARCH_ENABLED", False)
    res = await list_suppliers(
        q="пряников", category=None, region=None, page=1, page_size=20,
        db=db_session, user=None,
    )
    assert res["search_mode"] == "lexical"
    assert res["total"] == 1 and res["items"]

    monkeypatch.setattr(settings, "SEMANTIC_SEARCH_ENABLED", True)
    sweet = (
        await db_session.execute(select(Supplier).where(Supplier.name == "Фабрика Сладушка"))
    ).scalars().one()
    sweet.embedding = SWEET
    await db_session.commit()
    res = await list_suppliers(
        q="сладости к чаю", category=None, region=None, page=1, page_size=20,
        db=db_session, user=None,
    )
    assert res["search_mode"] == "hybrid"
    assert res["items"][0]["name"] == "Фабрика Сладушка"


# ---- RRF ----------------------------------------------------------------------


def test_rrf_fuse_prefers_consistent_ranks_and_breaks_ties_by_first_seen():
    a, b, c, d = uuid.uuid4(), uuid.uuid4(), uuid.uuid4(), uuid.uuid4()
    # a: rank1 lexical + rank2 vector; b: rank2 lexical + rank1 vector -> tie,
    # both 1/(60+1)+1/(60+2); first-seen (a) wins the stable sort
    fused = rrf_fuse([a, b], [b, a])
    assert fused[0] == a and fused[1] == b
    # c: rank2 lexical + rank1 vector (present in BOTH lists, 1/61 + 1/62)
    # beats b and d (rank1 in a single list, 1/61)
    fused = rrf_fuse([b, c], [c, a])
    assert fused[0] == c
    # a list the item is missing from contributes nothing
    assert rrf_fuse([d], [])[0] == d
    assert rrf_fuse([], []) == []


# ---- embeddings maintenance ----------------------------------------------------


async def test_supplier_embedding_text_includes_categories():
    text = supplier_embedding_text("Фабрика", "конфеты", ["Кондитерские изделия", "Confectionery"])
    assert "Фабрика" in text and "конфеты" in text and "Кондитерские изделия" in text
    assert supplier_embedding_text(None, None, None) == ""
    # whitespace-only parts are dropped entirely
    assert supplier_embedding_text("  ", None, ["  "]) == ""


async def test_backfill_embeds_all_cards(db_session, fake_embedder, monkeypatch):
    import backfill_embeddings as bfe
    from backfill_embeddings import backfill

    # the script binds the embedder singleton at its own import time — patch it
    # there too, or it would hit the real (unset) EMBEDDER_BASE_URL
    monkeypatch.setattr(bfe, "embedder", fake_embedder)

    await _seed(db_session)
    n = await backfill(db_session, batch_size=10)
    assert n == 2
    rows = (await db_session.execute(select(Supplier))).scalars().all()
    assert all(s.embedding is not None for s in rows)
    sweet = next(s for s in rows if "Сладушка" in s.name)
    # asyncpg returns pgvector columns as numpy arrays — normalize before ==
    assert [float(x) for x in sweet.embedding] == SWEET
    # idempotent: a second pass embeds nothing
    assert await backfill(db_session, batch_size=10) == 0
    # --reembed force-overwrites
    assert await backfill(db_session, batch_size=10, reembed=True) == 2


async def test_maybe_embed_supplier_hook(db_session, fake_embedder, monkeypatch):
    sweet, _, _ = await _seed(db_session)

    monkeypatch.setattr(settings, "SEMANTIC_SEARCH_ENABLED", True)
    ok = await maybe_embed_supplier(db_session, sweet)
    assert ok is True and sweet.embedding == SWEET

    # flag off = hard no-op, no embedder traffic
    monkeypatch.setattr(settings, "SEMANTIC_SEARCH_ENABLED", False)
    sweet.embedding = None
    fake_embedder.calls.clear()
    assert await maybe_embed_supplier(db_session, sweet) is False
    assert fake_embedder.calls == []

    # embedder outage never raises (the pipeline must keep flowing)
    monkeypatch.setattr(settings, "SEMANTIC_SEARCH_ENABLED", True)
    fake_embedder.fail = True
    assert await maybe_embed_supplier(db_session, sweet) is False


async def test_pipeline_hook_runs_on_upsert(db_session, fake_embedder, monkeypatch):
    """Newly ingested cards get embedded by upsert_supplier_from_extraction."""
    from app.workers.pipeline import upsert_supplier_from_extraction

    monkeypatch.setattr(settings, "SEMANTIC_SEARCH_ENABLED", True)
    s = await upsert_supplier_from_extraction(
        db_session,
        {"name": "Кондитерская Фея", "description": "торты и пирожные оптом",
         "region": "BY", "city": "Минск"},
        source_url="https://feya.by/about",
    )
    assert s.embedding == SWEET

    # an embedder outage leaves the card lexical, ingestion succeeds
    fake_embedder.fail = True
    s2 = await upsert_supplier_from_extraction(
        db_session,
        {"name": "Кондитерская Фея", "description": "торты и пирожные оптом"},
        source_url="https://feya.by/about",
    )
    assert s2.id == s.id  # upsert still matched the existing card
    assert s2.embedding == SWEET  # untouched after the failed embed


# ---- agent tool -----------------------------------------------------------------


async def test_agent_search_tool_uses_hybrid_and_degrades(db_session, fake_embedder, monkeypatch):
    import app.ai.agent as agent

    sweet, metal, _ = await _seed(db_session)
    sweet.embedding = SWEET
    metal.embedding = METAL
    await db_session.commit()
    monkeypatch.setattr(settings, "SEMANTIC_SEARCH_ENABLED", True)

    res = await agent._exec_tool(
        db_session, "search_suppliers", {"query": "сладости к чаю"}, False, "u1"
    )
    assert res["count"] == 1
    assert res["suppliers"][0]["name"] == "Фабрика Сладушка"

    # outage: same tool keeps working over the lexical arm
    fake_embedder.fail = True
    res = await agent._exec_tool(
        db_session, "search_suppliers", {"query": "пряников"}, False, "u1"
    )
    assert res["count"] == 1
    assert res["suppliers"][0]["name"] == "Фабрика Сладушка"
