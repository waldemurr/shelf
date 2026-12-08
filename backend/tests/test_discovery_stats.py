"""§2/§3: found vs existing split + per-run stats accumulation."""

import json

import app.workers.discovery as d
from app.ai.client import JSONResult, LLMUsage, start_usage_tracking, stop_usage_tracking
from app.workers.discovery import finalize_stats, new_run_state

# ---- LLM usage accumulator --------------------------------------------------


async def test_usage_tracking_resets_between_runs():
    start_usage_tracking()
    u1 = stop_usage_tracking()

    start_usage_tracking()
    u2 = stop_usage_tracking()
    assert u1 is not None and u2 is not None
    assert u1 is not u2
    assert u2["calls"] == 0  # counters from run 1 did not leak into run 2
    assert stop_usage_tracking() is None  # not tracking -> None


def test_usage_accumulates(monkeypatch):
    import app.ai.client as c

    usage = start_usage_tracking()
    client = c.LLMClient(base_url="http://localhost:9/v1", api_key="x", model="m")
    client._tally_usage({"usage": {"prompt_tokens": 10, "completion_tokens": 5}})
    client._tally_usage({"usage": {"prompt_tokens": 1, "completion_tokens": 1}})
    client._tally_task("classifier")
    client._tally_task("classifier")
    out = stop_usage_tracking()
    assert out["calls"] == 2
    assert out["tokens_in"] == 11
    assert out["tokens_out"] == 6
    assert out["calls_by_task"] == {"classifier": 2}


# ---- stats blob --------------------------------------------------------------


def test_finalize_stats_required_keys():
    state = new_run_state("мука", "RU")
    state["queries_tried"].append("мука опт")
    state["rejection_reasons"]["junk domain"] += 3
    stats = finalize_stats(
        state, started_ms=0.0, llm_usage=LLMUsage(calls=4, tokens_in=100, tokens_out=50).as_dict()
    )
    stats["rounds"] = 2
    for key in (
        "rounds",
        "queries_tried",
        "urls_fetched",
        "camoufox_fallbacks",
        "junk_prefiltered",
        "llm",
        "rejection_reasons",
        "seed_sites_proposed",
        "seed_sites_verified",
        "duration_ms",
        "suppliers_partial",
        "suppliers_full",
        "second_hop_triggered",
        "second_hop_success",
    ):
        assert key in stats, key
    assert stats["rejection_reasons"] == {"junk domain": 3}
    assert stats["llm"]["calls"] == 4
    json.dumps(stats)  # must be JSON-serializable (JSONB column)


# ---- new vs existing split ---------------------------------------------------


class _FakePage:
    html = "<html>supplier page</html>" * 10


async def test_rerun_counts_existing_not_new(monkeypatch):
    """A re-run of the same query: URL already registered -> sources_existing."""
    state = new_run_state("мука", None)

    async def fake_fetch_page(url, run_id, st=None):
        return _FakePage()

    async def fake_chat_json(task, system, user, schema=None, max_tokens=256):
        return JSONResult(
            ok=True,
            data={"is_supplier_page": True, "confidence": 0.9, "reason": "supplier"},
            mode="json_object",
        )

    async def fake_register(db, base_url="", adapter_key=None, discovered_from=None):
        return None  # duplicate: source already exists from a previous run

    monkeypatch.setattr(d, "_fetch_page", fake_fetch_page)
    monkeypatch.setattr(d.llm, "chat_json", fake_chat_json)
    monkeypatch.setattr(d, "register_discovered_source", fake_register)
    monkeypatch.setattr(d.queue, "enqueue", _noop_enqueue)

    await d._process_candidates(_Db(), "run-1", ["https://optfood.ru/"], set(), state)
    assert state["sources_found"] == 1
    assert state["sources_new"] == 0
    assert state["sources_existing"] == 1


async def test_first_run_counts_new_and_enqueues_crawl(monkeypatch):
    state = new_run_state("сахар", None)
    enqueued = []

    async def fake_fetch_page(url, run_id, st=None):
        return _FakePage()

    async def fake_chat_json(task, system, user, schema=None, max_tokens=256):
        return JSONResult(
            ok=True,
            data={"is_supplier_page": True, "confidence": 0.9, "reason": "supplier"},
            mode="json_object",
        )

    class FakeSrc:
        id = "src-1"

    async def fake_register(db, base_url="", adapter_key=None, discovered_from=None):
        return FakeSrc()

    monkeypatch.setattr(d, "_fetch_page", fake_fetch_page)
    monkeypatch.setattr(d.llm, "chat_json", fake_chat_json)
    monkeypatch.setattr(d, "register_discovered_source", fake_register)

    async def fake_enqueue(topic, payload):
        enqueued.append((topic, payload))

    monkeypatch.setattr(d.queue, "enqueue", fake_enqueue)

    await d._process_candidates(_Db(), "run-2", ["https://newshop.ru/"], set(), state)
    assert state["sources_new"] == 1 and state["sources_existing"] == 0
    assert enqueued and enqueued[0][1]["run_id"] == "run-2"


async def _noop_enqueue(topic, payload):
    pass


class _Db:
    """Commit-only db stub for tests that fake register_discovered_source."""

    async def commit(self):
        pass


# ---- source commit before crawl enqueue (live-run regression) ------------------


async def test_crawl_enqueue_after_source_commit(db_session, db_engine, monkeypatch):
    """Regression (live run 6f1d4bb5): the crawl job can be picked up within
    milliseconds of the enqueue, and crawl_jobs.source_id has an FK to sources.
    If the enqueue fires while the source row is still uncommitted, the job dies
    on ForeignKeyViolation and arq does not retry it — the source is silently
    never crawled by the run. _process_candidates must commit before enqueueing."""
    from types import SimpleNamespace

    from sqlalchemy import select

    from app.db import session as dbsession_mod
    from app.db.models import Source

    seen_by_worker: list[str | None] = []

    async def spy_enqueue(topic, payload):
        # a fresh session = what the crawl worker's own connection would see
        maker = dbsession_mod.async_sessionmaker(db_engine, expire_on_commit=False)
        async with maker() as fresh:
            row = (
                (await fresh.execute(select(Source).where(Source.base_url == payload["url"])))
                .scalars()
                .first()
            )
        seen_by_worker.append(payload["url"] if row else None)

    async def fake_fetch(url, run_id, state=None):
        return SimpleNamespace(html="<html>supplier page</html>" * 10, status=200)

    async def fake_chat_json(task, system, user, schema=None, max_tokens=256):
        return JSONResult(
            ok=True,
            data={"is_supplier_page": True, "confidence": 0.9, "reason": "supplier"},
            mode="json_object",
        )

    monkeypatch.setattr(d, "_fetch_page", fake_fetch)
    monkeypatch.setattr(d.llm, "chat_json", fake_chat_json)
    monkeypatch.setattr(d.queue, "enqueue", spy_enqueue)

    state = d.new_run_state("мука", "RU")
    await d._process_candidates(db_session, "run-3", ["https://commit-check.by/"], set(), state)
    assert state["sources_new"] == 1
    assert seen_by_worker == ["https://commit-check.by/"]  # None -> source was uncommitted
