"""R6A: crawl plan — sitemap discovery, pagination, per-domain politeness and
budgets, batch extraction with per-page fallback."""

from __future__ import annotations

import asyncio
from datetime import UTC, datetime
from types import SimpleNamespace

import pytest
from sqlalchemy import select

from app.core.config import settings
from app.db.models import DiscoveryRun, Supplier
from app.workers import crawl_plan as cp


class FakeHttp:
    """fetch() serves a canned url->(status, html) map and tracks concurrency."""

    def __init__(
        self,
        pages: dict[str, tuple[int, str]],
        delay: float = 0.02,
        slow: dict[str, float] | None = None,
    ):
        self.pages = pages
        self.delay = delay
        self.slow = slow or {}  # url -> extra delay (simulates a hanging page)
        self.calls: list[str] = []
        self.in_flight = 0
        self.max_in_flight = 0

    async def fetch(self, url: str):
        self.calls.append(url)
        self.in_flight += 1
        self.max_in_flight = max(self.max_in_flight, self.in_flight)
        await asyncio.sleep(self.delay + self.slow.get(url, 0.0))
        self.in_flight -= 1
        status, html = self.pages.get(url, (404, ""))
        return SimpleNamespace(status=status, html=html)

    class _Client:  # robots.txt/sitemap path uses _http._client.get
        def __init__(self, outer):
            self.outer = outer

        async def get(self, url, headers=None):
            self.outer.calls.append(url)
            await asyncio.sleep(self.outer.delay)
            status, html = self.outer.pages.get(url, (404, ""))
            return SimpleNamespace(status_code=status, text=html)

    @property
    def _client(self):
        return FakeHttp._Client(self)


class FakeLLM:
    """chat_json returning canned batch results; records call count."""

    def __init__(self, batch=None, single=None, fail_batch=False):
        self.batch = batch or {}
        self.single = single or {}
        self.fail_batch = fail_batch
        self.batch_calls = 0
        self.single_calls = 0

    async def chat_json(self, task, system, user, schema=None, max_tokens=512):
        if "===PAGE" in user:
            self.batch_calls += 1
            if self.fail_batch:
                return SimpleNamespace(ok=False, data=None, mode="json", error="bad json")
            urls = [u for u in self.batch]
            pages = [self.batch[u] for u in urls if f"({u})" in user]
            return SimpleNamespace(ok=True, data={"pages": pages}, mode="json", error=None)
        self.single_calls += 1
        for url, rec in self.single.items():
            if url in user:
                return SimpleNamespace(ok=True, data=rec, mode="json", error=None)
        return SimpleNamespace(ok=False, data=None, mode="json", error="no match")


@pytest.fixture()
def fast_plan(monkeypatch):
    monkeypatch.setattr(settings, "CRAWL_DOMAIN_JITTER_MS", 0)
    monkeypatch.setattr(settings, "CRAWL_MAX_PAGES_PER_DOMAIN", 10)
    monkeypatch.setattr(settings, "CRAWL_PAGE_BUDGET", 50)
    monkeypatch.setattr(settings, "EXTRACTION_BATCH_SIZE", 5)


# ---- sitemap discovery ---------------------------------------------------------


async def test_sitemap_via_robots_and_index(monkeypatch, fast_plan):
    B = "http://x.ru"
    fake = FakeHttp(
        {
            f"{B}/robots.txt": (200, "User-agent: *\nSitemap: http://x.ru/sitemap_index.xml\n"),
            f"{B}/sitemap_index.xml": (
                200,
                "<sitemapindex><sitemap><loc>http://x.ru/sm-pages.xml</loc></sitemap>"
                "<sitemap><loc>http://x.ru/sm-img.xml</loc></sitemap></sitemapindex>",
            ),
            f"{B}/sm-pages.xml": (
                200,
                "<urlset><url><loc>http://x.ru/contacts</loc></url>"
                "<url><loc>http://x.ru/catalog</loc></url></urlset>",
            ),
            f"{B}/sm-img.xml": (
                200,
                "<urlset><url><loc>http://x.ru/img/a.png</loc></url></urlset>",
            ),
        },
        delay=0,
    )
    monkeypatch.setattr(cp, "_http", fake)
    urls = await cp.sitemap_urls(f"{B}/")
    assert f"{B}/contacts" in urls and f"{B}/catalog" in urls
    assert f"{B}/img/a.png" in urls  # filtering happens later, in the planner


def test_plan_candidate_filtering():
    assert cp._plan_candidate_ok("http://x.ru/contacts", "x.ru")
    assert not cp._plan_candidate_ok("https://other.ru/contacts", "x.ru")  # cross-domain
    assert not cp._plan_candidate_ok("http://x.ru/files/price.pdf", "x.ru")  # document
    assert not cp._plan_candidate_ok("ftp://x.ru/a", "x.ru")
    assert cp._score_url("http://x.ru/kontakty") < cp._score_url(
        "http://x.ru/news/2024"
    )  # priority


# ---- pagination -----------------------------------------------------------------


async def test_pagination_extends_published_sequences():
    html = """
    <a href="/catalog?page=2">2</a><a href="/catalog?page=5">5</a>
    <a href="/price/?PAGEN_1=3">3</a>
    """
    urls = await cp.pagination_urls("http://x.ru/", html, lookahead=2)
    assert "http://x.ru/catalog?page=2" in urls
    assert "http://x.ru/catalog?page=6" in urls  # 5 + lookahead 2
    assert "http://x.ru/price/?PAGEN_1=4" in urls  # param name preserved
    assert "http://x.ru/price/?PAGEN_1=5" in urls


# ---- fetch: budgets, concurrency, timeout -----------------------------------------


async def test_fetch_pages_respects_budget_and_concurrency(monkeypatch, fast_plan):
    pages = {f"http://x.ru/p{i}": (200, "x" * 2000) for i in range(12)}
    fake = FakeHttp(pages)
    monkeypatch.setattr(cp, "_http", fake)
    monkeypatch.setattr(settings, "CRAWL_MAX_PAGES_PER_DOMAIN", 5)
    monkeypatch.setattr(settings, "CRAWL_DOMAIN_CONCURRENCY", 2)
    stats: dict = {}
    got = await cp.fetch_pages(list(pages), stats=stats)
    assert len(fake.calls) <= 5  # per-domain budget caps the fetch list
    assert fake.max_in_flight <= 2  # per-domain concurrency
    assert len(got) == 5 and stats["crawl_pages_fetched"] == 5


async def test_fetch_pages_drops_failures_and_timeouts(monkeypatch, fast_plan):
    pages = {
        "http://x.ru/ok": (200, "x" * 2000),
        "http://x.ru/404": (404, ""),
        "http://x.ru/slow": (200, "x" * 2000),
    }
    fake = FakeHttp(pages, slow={"http://x.ru/slow": 0.3})
    monkeypatch.setattr(cp, "_http", fake)
    monkeypatch.setattr(settings, "CRAWL_PAGE_TIMEOUT_SECONDS", 0.05)
    got = await cp.fetch_pages(list(pages))
    assert [u for u, _ in got] == ["http://x.ru/ok"]


# ---- batch extraction --------------------------------------------------------------


async def test_batch_extract_chunks_and_hints(monkeypatch, fast_plan):
    monkeypatch.setattr(settings, "EXTRACTION_BATCH_SIZE", 2)
    pages = [(f"http://x.ru/p{i}", f"<html>{i}</html>") for i in range(5)]
    llm = FakeLLM(
        batch={
            f"http://x.ru/p{i}": {
                "url": f"http://x.ru/p{i}",
                "name": f"ООО {i}",
                "is_supplier_page": True,
                "categories": ["мука"],
            }
            for i in range(5)
        }
    )
    stats: dict = {}
    out = await cp.batch_extract_pages(pages, client=llm, hints=["крупы"], stats=stats)
    assert llm.batch_calls == 3  # 5 pages / batch 2 -> 3 chunks
    assert stats.get("crawl_batch_fallbacks", 0) == 0  # batch answered for every page
    assert len(out) == 5
    assert stats["crawl_batches"] == 3 and stats["crawl_extractions"] == 5
    assert all("крупы" in rec["categories"] for rec in out)
    assert all(rec["source_url"].startswith("http://x.ru/p") for rec in out)


async def test_batch_extract_falls_back_per_page(monkeypatch, fast_plan):
    pages = [("http://x.ru/a", "<html>a</html>"), ("http://x.ru/b", "<html>b</html>")]
    llm = FakeLLM(fail_batch=True)

    async def fake_extract(url, text, client=None):
        recs = {
            "http://x.ru/a": {"name": "ООО А", "is_supplier_page": True, "categories": []},
            "http://x.ru/b": {"is_supplier_page": False},  # non-supplier: dropped
        }
        return recs.get(url)

    monkeypatch.setattr(cp, "_extract", fake_extract)
    stats: dict = {}
    out = await cp.batch_extract_pages(pages, client=llm, stats=stats)
    assert stats["crawl_batch_fallbacks"] == 2  # both pages recovered individually
    assert stats["crawl_extractions"] == 1  # b is not a supplier page
    assert [r["source_url"] for r in out] == ["http://x.ru/a"]


# ---- integration: plan -> upsert -> run stats ----------------------------------------


async def test_run_crawl_plan_upserts_and_updates_run_stats(
    db_session, db_engine, monkeypatch, fast_plan
):
    B = "http://plan.ru"
    run = DiscoveryRun(user_id=None, query="мука", status="running", started_at=datetime.now(UTC))
    db_session.add(run)
    await db_session.commit()

    pages = {
        f"{B}/": (
            200,
            "<html><a href='/contacts'>Контакты</a><a href='/catalog?page=2'>2</a></html>",
        ),
        f"{B}/robots.txt": (200, "Sitemap: http://plan.ru/sitemap.xml\n"),
        f"{B}/sitemap.xml": (
            200,
            f"<urlset><url><loc>{B}/contacts</loc></url><url><loc>{B}/o-kompanii</loc></url></urlset>",
        ),
        f"{B}/contacts": (200, "x" * 2000),
        f"{B}/o-kompanii": (200, "x" * 2000),
        f"{B}/catalog?page=2": (404, ""),
    }
    fake = FakeHttp(pages, delay=0)
    monkeypatch.setattr(cp, "_http", fake)
    llm = FakeLLM(
        batch={
            f"{B}/contacts": {
                "url": f"{B}/contacts",
                "name": "ООО План",
                "city": "Тула",
                "is_supplier_page": True,
                "partial": True,
                "contacts": [{"type": "phone", "value": "+7 999", "role": "продажи"}],
                "categories": ["мука"],
            },
            f"{B}/o-kompanii": {
                "url": f"{B}/o-kompanii",
                "name": "ООО План",
                "city": "Тула",
                "is_supplier_page": True,
                "partial": True,
                "locations": [{"kind": "hq", "city": "Тула"}],
                "categories": ["крупы"],
            },
        }
    )
    # the plan opens its own sessions (like the real worker) — point them at
    # the scratch db engine
    from app.db import session as dbsession_mod

    maker = dbsession_mod.async_sessionmaker(db_engine, expire_on_commit=False)
    monkeypatch.setattr(cp, "SessionLocal", maker)

    delta = await cp.run_crawl_plan(f"{B}/", pages[f"{B}/"][1], run_id=str(run.id), client=llm)
    assert delta["crawl_pages_fetched"] == 2  # catalog?page=2 is a 404 -> dropped
    assert delta["crawl_batches"] == 1 and delta["crawl_extractions"] == 2

    sup = (
        (await db_session.execute(select(Supplier).where(Supplier.name == "ООО План")))
        .scalars()
        .all()
    )
    assert len(sup) == 1  # same-domain pages merge into one supplier card
    assert sup[0].city == "Тула"

    # the stats delta merges into the run (the same call job_crawl makes)
    from app.workers.pipeline import record_enrich_stats

    monkeypatch.setattr(dbsession_mod, "SessionLocal", maker)
    await record_enrich_stats(str(run.id), delta)
    await db_session.refresh(run)
    assert run.stats["crawl_pages_fetched"] == 2


async def test_run_crawl_plan_respects_run_page_budget(
    db_session, db_engine, monkeypatch, fast_plan
):
    monkeypatch.setattr(settings, "CRAWL_PAGE_BUDGET", 1)
    B = "http://budget.ru"
    run = DiscoveryRun(user_id=None, query="сахар", status="running", started_at=datetime.now(UTC))
    run.stats = {"crawl_pages_fetched": 1}  # budget already spent
    db_session.add(run)
    await db_session.commit()

    from app.db import session as dbsession_mod

    maker = dbsession_mod.async_sessionmaker(db_engine, expire_on_commit=False)
    monkeypatch.setattr(cp, "SessionLocal", maker)
    fake = FakeHttp({}, delay=0)
    monkeypatch.setattr(cp, "_http", fake)
    delta = await cp.run_crawl_plan(
        f"{B}/", "<html><a href='/contacts'>c</a></html>", run_id=str(run.id)
    )
    assert delta == {}
    # budget zero: only the cheap sitemap probes ran, never a page fetch
    assert fake.calls == [f"{B}/robots.txt", f"{B}/sitemap.xml"]
