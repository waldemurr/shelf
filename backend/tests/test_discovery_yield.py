"""R11: discovery yield for narrow/local queries — taxonomy, city->region
expansion, relaxed classifier retry, diagnosis stats, seed-site invocation."""

import json

import app.workers.discovery as d
from app.ai.client import JSONResult
from app.core.config import settings
from app.core.geo import expand_city_region
from app.workers.discovery import finalize_stats, new_round_diag, new_run_state


class _FakePage:
    html = "<html>supplier page</html>" * 10


async def _noop_enqueue(topic, payload):
    pass


class _Db:
    async def commit(self):
        pass


# ---- taxonomy -----------------------------------------------------------------


async def test_karamel_maps_to_confectionery(db_session):
    """data/categories.csv now carries карамель/конфеты/сладости synonyms."""
    from app.scripts.seed import load_categories
    from app.workers.pipeline import match_categories

    await load_categories(db_session)
    cats, unmapped = await match_categories(
        db_session, ["карамель", "конфеты", "сладости", "кондитерские изделия"]
    )
    assert unmapped == []
    assert {c.name_en for c in cats} == {"Confectionery"}


# ---- city -> region expansion ---------------------------------------------------


def test_orscha_expands_to_vitebsk_region():
    q, expansion = expand_city_region("карамель Орша")
    assert expansion == {"city": "орша", "region": "Витебская область"}
    assert q == "карамель Орша Витебская область"


def test_expansion_skipped_when_region_present():
    q, expansion = expand_city_region("карамель Орша Витебская область")
    assert expansion is None and q == "карамель Орша Витебская область"


def test_unknown_city_and_empty_query_pass_through():
    assert expand_city_region("карамель")[1] is None
    assert expand_city_region("мука гомель") == (
        "мука гомель Гомельская область",
        {"city": "гомель", "region": "Гомельская область"},
    )
    assert expand_city_region("") == ("", None)


# ---- relaxed classifier retry ----------------------------------------------------


def _strict_reject_then_relaxed_accept(monkeypatch, calls):
    """Classifier: strict pass says no (confidence 0.55 — above the relaxed
    threshold), relaxed pass flips to yes."""

    async def fake_chat_json(task, system, user, schema=None, max_tokens=256):
        calls.append(user)
        if RELAXED_MARKER in user:
            return JSONResult(
                ok=True,
                data={"is_supplier_page": True, "confidence": 0.7, "reason": "supplier"},
                mode="json_object",
            )
        return JSONResult(
            ok=True,
            data={"is_supplier_page": False, "confidence": 0.55, "reason": "thin page"},
            mode="json_object",
        )

    monkeypatch.setattr(d.llm, "chat_json", fake_chat_json)


RELAXED_MARKER = "Re-evaluate leniently"


async def test_relaxed_retry_accepts_after_full_rejection(monkeypatch):
    state = new_run_state("карамель Орша", None)
    enqueued = []

    async def fake_fetch_page(url, run_id, st=None):
        return _FakePage()

    class FakeSrc:
        id = "src-r11"

    async def fake_register(db, base_url="", adapter_key=None, discovered_from=None):
        return FakeSrc()

    async def fake_enqueue(topic, payload):
        enqueued.append((topic, payload))

    calls: list[str] = []
    _strict_reject_then_relaxed_accept(monkeypatch, calls)
    monkeypatch.setattr(d, "_fetch_page", fake_fetch_page)
    monkeypatch.setattr(d, "register_discovered_source", fake_register)
    monkeypatch.setattr(d.queue, "enqueue", fake_enqueue)

    diag = new_round_diag(1, ["карамель Орша"])
    await d._process_candidates(
        _Db(), "run-r11", ["https://karamelskup.by/"], set(), state, diag=diag
    )
    assert state["sources_new"] == 1
    assert state["classifier_relaxed_retry"] is True
    assert state["relaxed_accepted"] == 1
    assert diag["relaxed_retry"] is True and diag["relaxed_accepted"] == 1
    assert diag["classifier_rejected"] == 1
    assert len(calls) == 2  # strict + relaxed classification of the same page
    assert RELAXED_MARKER in calls[1]


async def test_no_relaxed_retry_when_strict_pass_accepted(monkeypatch):
    """Something registered in the batch -> the lenient pass must not run."""
    state = new_run_state("сахар", None)
    calls: list[str] = []

    async def fake_fetch_page(url, run_id, st=None):
        return _FakePage()

    async def fake_chat_json(task, system, user, schema=None, max_tokens=256):
        calls.append(user)
        return JSONResult(
            ok=True,
            data={"is_supplier_page": True, "confidence": 0.9, "reason": "supplier"},
            mode="json_object",
        )

    async def fake_register(db, base_url="", adapter_key=None, discovered_from=None):
        return None  # existing source

    monkeypatch.setattr(d, "_fetch_page", fake_fetch_page)
    monkeypatch.setattr(d.llm, "chat_json", fake_chat_json)
    monkeypatch.setattr(d, "register_discovered_source", fake_register)
    monkeypatch.setattr(d.queue, "enqueue", _noop_enqueue)

    state["sources_existing"] = 0
    await d._process_candidates(_Db(), "run-x", ["https://optfood.ru/"], set(), state)
    assert state["classifier_relaxed_retry"] is False
    assert len(calls) == 1  # only the strict classification


async def test_relaxed_retry_respects_threshold(monkeypatch):
    """Relaxed pass returns confidence below DISCOVER_CLASSIFIER_MIN_CONFIDENCE
    -> still rejected, nothing registered."""
    state = new_run_state("карамель", None)
    monkeypatch.setattr(settings, "DISCOVER_CLASSIFIER_MIN_CONFIDENCE", 0.6)

    async def fake_fetch_page(url, run_id, st=None):
        return _FakePage()

    async def fake_chat_json(task, system, user, schema=None, max_tokens=256):
        if RELAXED_MARKER in user:
            return JSONResult(
                ok=True,
                data={"is_supplier_page": False, "confidence": 0.4, "reason": "still thin"},
                mode="json_object",
            )
        return JSONResult(
            ok=True,
            data={"is_supplier_page": False, "confidence": 0.5, "reason": "thin"},
            mode="json_object",
        )

    async def fake_register(db, base_url="", adapter_key=None, discovered_from=None):
        raise AssertionError("must not register below the threshold")

    monkeypatch.setattr(d, "_fetch_page", fake_fetch_page)
    monkeypatch.setattr(d.llm, "chat_json", fake_chat_json)
    monkeypatch.setattr(d, "register_discovered_source", fake_register)
    monkeypatch.setattr(d.queue, "enqueue", _noop_enqueue)

    diag = new_round_diag(1, ["карамель"])
    await d._process_candidates(
        _Db(), "run-y", ["https://blog-karamel.ru/"], set(), state, diag=diag
    )
    assert state["sources_new"] == 0
    assert state["classifier_relaxed_retry"] is True
    assert diag["relaxed_still_rejected"] == 1


# ---- diagnosis stats -------------------------------------------------------------


def test_finalize_stats_diagnosis_block():
    state = new_run_state("карамель Орша", None)
    diag = new_round_diag(1, ["карамель Орша Витебская область"])
    diag["serp_urls"] = 7
    diag["junk_prefiltered"] = 2
    diag["classifier_rejected"] = 4
    diag["fetch_failed"] = 1
    state["diagnosis_rounds"].append(diag)
    state["classifier_confidences_rejected"].extend([0.05, 0.3, 0.55, 0.9, -1])
    state["region_expanded_from_city"] = {"city": "орша", "region": "Витебская область"}
    stats = finalize_stats(state, 0.0, None)
    json.dumps(stats)  # JSONB-safe
    assert stats["diagnosis"]["rounds"][0]["serp_urls"] == 7
    hist = stats["diagnosis"]["classifier_rejected_confidence_histogram"]
    assert hist["0.0-0.2"] == 1
    assert hist["0.2-0.4"] == 1
    assert hist["0.4-0.6"] == 1
    assert hist["0.8-1.0"] == 1
    assert hist["unknown"] == 1
    assert stats["region_expanded_from_city"]["city"] == "орша"
    # raw accumulators are published only inside the diagnosis block
    assert "classifier_confidences_rejected" not in stats
    assert "diagnosis_rounds" not in stats


# ---- seed sites + city expansion wiring in run_discovery -------------------------


async def test_seed_sites_run_when_rounds_yield_nothing(monkeypatch):
    """SERP empty across rounds -> try_seed_sites IS invoked (R11 §4 contract)."""
    import uuid

    from app.db.models import DiscoveryRun

    seed_called: list = []

    async def fake_try_seed(db, run_id, state, seen, client=None):
        seed_called.append(run_id)
        state["sources_found"] = 0

    async def fake_candidate_urls(query, region):
        return []  # search engines return nothing at all

    async def fake_generate_queries(*a, **k):
        return []

    monkeypatch.setattr(d, "_candidate_urls", fake_candidate_urls)
    monkeypatch.setattr(d, "generate_queries", fake_generate_queries)
    monkeypatch.setattr(d, "try_seed_sites", fake_try_seed)

    run = DiscoveryRun(
        id=uuid.uuid4(), query="карамель Орша", region="BY", status="running"
    )

    class FakeSession:
        async def __aenter__(self):
            return self

        async def __aexit__(self, *a):
            return False

        async def get(self, model, id):
            return run

        async def commit(self):
            pass

    async def fake_resolve(db, user_id, task="discovery"):
        return d.llm, None

    monkeypatch.setattr(d, "SessionLocal", lambda: FakeSession())
    monkeypatch.setattr(d, "resolve_client", fake_resolve)
    monkeypatch.setattr(settings, "DISCOVER_MAX_ROUNDS", 2)

    await d.run_discovery(str(run.id))
    assert seed_called == [str(run.id)]
    # the fake try_seed_sites bypasses the real diag entry; the SERP-empty round
    # itself is still fully recorded for the "why" block
    assert run.stats["diagnosis"]["rounds"][0]["round"] == 1
    assert run.stats["diagnosis"]["rounds"][0]["serp_urls"] == 0
    assert run.stats["region_expanded_from_city"] == {
        "city": "орша",
        "region": "Витебская область",
    }
    assert run.stats["queries_tried"][0] == "карамель Орша Витебская область"
