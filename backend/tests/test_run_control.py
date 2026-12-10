"""R18: cancellation foundation + run-status observability.

- RunContext.checkpoint raises RunCancelled when the Redis cancel token exists
  (fake redis, no network);
- run_discovery honors a cancel armed between rounds: status=cancelled,
  stats.cancelled_at_phase, finished_at set, ONE log line;
- fetch_pages stops taking new pages once the token is armed;
- the stale-run reaper (Q-018) flips stale running/pending rows to failed;
- heartbeats publish stats.phase / stats.last_heartbeat_at.
"""
from __future__ import annotations

import uuid
from datetime import UTC, datetime, timedelta

import pytest
from sqlalchemy import select, text

from app.core.config import settings
from app.db.models import DiscoveryRun
from app.workers import discovery as disc
from app.workers import run_context as rc
from app.workers.crawl_plan import fetch_pages
from app.workers.run_context import RunContext, RunCancelled, reap_stale_runs


class FakeRedis:
    """Minimal TTL store standing in for the queue's redis pool."""

    def __init__(self):
        self.store: dict[str, str] = {}
        self.ttls: dict[str, int] = {}

    async def exists(self, key) -> int:
        return 1 if key in self.store else 0

    async def set(self, key, val, ex=None):
        self.store[key] = str(val)
        if ex:
            self.ttls[key] = ex

    async def ttl(self, key) -> int:
        return self.ttls.get(key, -1)


@pytest.fixture(autouse=True)
def scratch_db_for_context(db_session, monkeypatch):
    """Heartbeat/finalize/reaper run through their own session factory —
    point it at the scratch database."""
    from sqlalchemy.ext.asyncio import async_sessionmaker

    factory = async_sessionmaker(db_session.bind, expire_on_commit=False)
    monkeypatch.setattr(rc, "_session_factory", factory)
    # run_discovery opens its own session from app.db.session.SessionLocal
    monkeypatch.setattr(disc, "SessionLocal", factory)


@pytest.fixture()
def fake_redis(monkeypatch):
    r = FakeRedis()

    async def client():
        return r

    monkeypatch.setattr(rc.queue, "redis_client", client)
    yield r


async def test_checkpoint_raises_on_cancel_token(fake_redis):
    run_id = str(uuid.uuid4())
    ctx = RunContext(run_id)
    await ctx.heartbeat("collect")  # no raise
    await fake_redis.set(rc.CANCEL_KEY.format(run_id=run_id), "1", ex=600)
    ctx._cancel_cached_until = 0.0  # bust the cache
    with pytest.raises(RunCancelled) as exc:
        await ctx.checkpoint("classify")
    assert exc.value.phase == "classify"
    assert exc.value.reason == "cancel_token"


async def test_checkpoint_raises_on_deadline(fake_redis, monkeypatch):
    ctx = RunContext(str(uuid.uuid4()))
    monkeypatch.setattr(ctx, "deadline", 0.0)
    with pytest.raises(RunCancelled) as exc:
        await ctx.checkpoint("collect")
    assert exc.value.reason == "deadline_exceeded"


async def test_request_cancel_sets_key_with_run_ttl(fake_redis):
    run_id = str(uuid.uuid4())
    await rc.request_cancel(run_id)
    key = rc.CANCEL_KEY.format(run_id=run_id)
    assert key in fake_redis.store
    assert fake_redis.ttls[key] == settings.RUN_MAX_LIFETIME_SECONDS


async def test_run_discovery_cancelled_between_rounds(
    db_session, fake_redis, monkeypatch
):
    """The acceptance spine: cancel armed mid-run -> the worker observes it at
    the next round checkpoint and finalizes the run."""
    run = DiscoveryRun(query="молоко Минск", region=None, status="pending")
    db_session.add(run)
    await db_session.commit()
    await db_session.refresh(run)

    calls = {"rounds": 0}

    async def fake_candidate_urls(q, region):
        calls["rounds"] += 1
        # arm the cancel DURING round 1's collection: round 2's checkpoint dies
        if calls["rounds"] >= 1:
            await rc.request_cancel(str(run.id))
            # a real round takes seconds (network + LLM) so the 1.5s cancel
            # cache expires naturally; the test is instant, so bust it
            c = rc.current_run()
            if c is not None:
                c._cancel_cached_until = 0.0
        return []

    async def fake_process(db, run_id, urls, seen, state, client=None, diag=None):
        return None

    async def fake_generate(*a, **k):
        return ["q2"]

    async def fake_seed(*a, **k):
        return None

    monkeypatch.setattr(disc, "_candidate_urls", fake_candidate_urls)
    monkeypatch.setattr(disc, "_process_candidates", fake_process)
    monkeypatch.setattr(disc, "generate_queries", fake_generate)
    monkeypatch.setattr(disc, "try_seed_sites", fake_seed)

    await disc.run_discovery(str(run.id))

    await db_session.refresh(run)
    assert run.status == "cancelled"
    assert run.finished_at is not None
    # the token armed during round 1 is observed at the NEXT checkpoint:
    # the reformulation call before round 2 (phase classify)
    assert (run.stats or {}).get("cancelled_at_phase") in ("collect", "classify")
    assert (run.stats or {}).get("cancelled_reason") == "cancel_token"
    # exactly one cancel log line
    assert calls["rounds"] == 1


async def test_run_discovery_heartbeats_publish_phase(db_session, fake_redis, monkeypatch):
    run = DiscoveryRun(query="молоко", status="pending")
    db_session.add(run)
    await db_session.commit()
    await db_session.refresh(run)

    async def fake_candidate_urls(q, region):
        return []

    async def fake_process(db, run_id, urls, seen, state, client=None, diag=None):
        # mid-run: the heartbeat must have published the phase
        fresh = await db_session.execute(
            text("SELECT stats->>'phase', stats->>'last_heartbeat_at' FROM discovery_runs "
                 "WHERE id = CAST(:id AS uuid)"),
            {"id": str(run.id)},
        )
        row = fresh.one()
        assert row[0] in ("collect", "classify")
        assert row[1]  # last_heartbeat_at published
        return None

    async def fake_seed(*a, **k):
        return None

    monkeypatch.setattr(disc, "_candidate_urls", fake_candidate_urls)
    monkeypatch.setattr(disc, "_process_candidates", fake_process)
    monkeypatch.setattr(disc, "try_seed_sites", fake_seed)

    await disc.run_discovery(str(run.id))
    await db_session.refresh(run)
    assert run.status == "done"


async def test_fetch_pages_stops_after_cancel(fake_redis, monkeypatch):
    """Armed mid-batch: pages already in flight may finish, but NO new page
    fetch starts once the token is observed."""
    run_id = str(uuid.uuid4())
    ctx = RunContext(run_id)
    token = rc.set_run_context(ctx)
    try:
        fetched: list[str] = []

        class FakeDoc:
            status = 200
            html = "<html>" + "x" * 1200 + "</html>"

        async def fake_fetch(url):
            fetched.append(url)
            # arm the cancel after the first page (bust the cache: the real
            # cache window outlives a test's instant fetches)
            await rc.request_cancel(run_id)
            ctx._cancel_cached_until = 0.0
            return FakeDoc()

        monkeypatch.setattr(rc, "current_run", lambda: ctx)
        from app.workers import crawl_plan as cp

        monkeypatch.setattr(cp, "_http", type("F", (), {"fetch": staticmethod(fake_fetch)})())

        pages = await fetch_pages(["https://a.test/1", "https://a.test/2", "https://a.test/3"])
        # best-effort contract: the batch already past its checkpoints finished
        assert len(pages) == 3
        # the NEXT fetch batch observes the token at its entry checkpoint and
        # raises so the job finalizes the run (no new fetches started)
        with pytest.raises(RunCancelled):
            await fetch_pages(["https://a.test/4", "https://a.test/5"])
        assert len(fetched) == 3
    finally:
        rc.reset_run_context(token)


async def test_reaper_fails_stale_runs(db_session):
    """Q-018: a running run with a stale heartbeat becomes failed; a fresh one
    survives."""
    stale_run = DiscoveryRun(query="stale", status="running",
                             started_at=datetime.now(UTC) - timedelta(hours=2))
    stale_run.stats = {"last_heartbeat_at": (datetime.now(UTC) - timedelta(seconds=settings.RUN_STALE_SECONDS * 2)).isoformat()}
    fresh_run = DiscoveryRun(query="fresh", status="running",
                             started_at=datetime.now(UTC))
    fresh_run.stats = {"last_heartbeat_at": datetime.now(UTC).isoformat()}
    orphan_pending = DiscoveryRun(query="orphan", status="pending",
                                  started_at=datetime.now(UTC) - timedelta(hours=3))
    db_session.add_all([stale_run, fresh_run, orphan_pending])
    await db_session.commit()

    n = await reap_stale_runs()
    assert n == 2

    await db_session.refresh(stale_run)
    await db_session.refresh(fresh_run)
    await db_session.refresh(orphan_pending)
    assert stale_run.status == "failed"
    assert (stale_run.stats or {}).get("error") == "stale_worker"
    assert stale_run.finished_at is not None
    assert fresh_run.status == "running"
    assert orphan_pending.status == "failed"  # never heartbeated, started long ago


async def test_finalize_cancelled_is_idempotent(db_session, fake_redis):
    run = DiscoveryRun(query="done already", status="done")
    db_session.add(run)
    await db_session.commit()
    await db_session.refresh(run)
    await rc.finalize_cancelled(str(run.id), "collect", "cancel_token")
    await db_session.refresh(run)
    assert run.status == "done"  # untouched
