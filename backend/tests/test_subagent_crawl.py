"""R6B: subagent crawler — planner loop, budgets, browser fallback, feature
flag dispatch, stats contract."""

from __future__ import annotations

from types import SimpleNamespace

import pytest

from app.core.config import settings
from app.workers import subagent as sa
from app.workers import tasks as wt

ENTRY = "https://hard-shop.by/"

# each body must exceed SUBAGENT_BROWSER_MIN_CHARS after cleaning, or the
# subagent treats the page as JS-thin and drops it
_PAGE_BODY = {
    "kontakt": (
        "contacts page: phone numbers and branch addresses, Minsk office, "
        "sales department, logistics department, email addresses, working "
        "hours and the full branch list of the wholesale supplier "
    ) * 6,
    "katalog": (
        "catalog listing flour sugar cereals pasta wholesale product lines "
        "with categories and short product descriptions for buyers "
    ) * 6,
    "opt": (
        "wholesale price list page with moq and delivery terms for buyers, "
        "indicative prices in BYN per ton, packaging options and discount "
        "tiers for regular customers "
    ) * 6,
    "o-kompanii": (
        "about the company: wholesale food producer founded in 1998, history, "
        "certificates, production capacity, quality controls and exports "
    ) * 6,
    "news": (
        "news archive page of the company, exhibition visits, press releases "
        "and seasonal announcements, not very useful for supplier data "
    ) * 6,
}


def _page(slug: str) -> str:
    return f"<html><body>{_PAGE_BODY[slug]}</body></html>"


# entry page carries the links the pool is seeded from
ENTRY_HTML = (
    "<html><body>hard shop main page, wholesale groceries"
    + "".join(f'<a href="/{s}/">{s}</a>' for s in _PAGE_BODY)
    + "</body></html>"
)

PAGES = {ENTRY: ENTRY_HTML} | {
    f"https://hard-shop.by/{s}/": _page(s) for s in _PAGE_BODY
}


class FakeHttp:
    """Canned url->(status, html) map, plus a .client for the sitemap path."""

    def __init__(self, pages: dict[str, tuple[int, str]]):
        self.pages = pages
        self.calls: list[str] = []

    async def fetch(self, url: str):
        self.calls.append(url)
        val = self.pages.get(url, (404, ""))
        status, html = val if isinstance(val, tuple) else (200, val)
        return SimpleNamespace(status=status, html=html)

    class _Client:
        def __init__(self, outer):
            self.outer = outer

        async def get(self, url, headers=None):
            self.outer.calls.append(url)
            val = self.outer.pages.get(url, (404, ""))
            status, text = val if isinstance(val, tuple) else (200, val)
            return SimpleNamespace(status_code=status, text=text)

    @property
    def _client(self):
        return FakeHttp._Client(self)


class FakePlannerLLM:
    """Planner returns a canned pick per call (consumed in order); extraction
    returns minimal supplier records for any page mentioned in the prompt."""

    def __init__(self, pick_sequence: list[list[str]] | None = None):
        self.pick_sequence = list(pick_sequence or [])
        self.planner_calls = 0
        self.extract_calls = 0
        self.fail_planner = False

    async def chat_json(self, task, system, user, schema=None, max_tokens=512):
        if system == sa.PLAN_SYSTEM:
            self.planner_calls += 1
            if self.fail_planner:
                return SimpleNamespace(ok=False, data=None, mode="json", error="bad")
            picks = self.pick_sequence.pop(0) if self.pick_sequence else []
            return SimpleNamespace(
                ok=True,
                data={"picks": [{"url": u, "reason": "kw"} for u in picks]},
                mode="json",
                error=None,
            )
        # extraction (batch or single): every page is a supplier
        self.extract_calls += 1
        urls = [u for u in PAGES if f"({u})" in user]
        if not urls:
            for u in PAGES:
                if u in user:
                    urls = [u]
                    break
        pages = [
            {
                "url": u,
                "name": "ООО Хард Шоп",
                "region": "Минск",
                "contacts": [{"type": "phone", "value": "+375 17 000-00-00"}],
                "categories": ["крупы"],
                "is_supplier_page": True,
                "confidence": 0.8,
            }
            for u in urls
        ]
        return SimpleNamespace(ok=True, data={"pages": pages}, mode="json", error=None)


@pytest.fixture(autouse=True)
def fast_subagent(monkeypatch):
    monkeypatch.setattr(settings, "SUBAGENT_MAX_ITERATIONS", 2)
    monkeypatch.setattr(settings, "SUBAGENT_PAGE_BUDGET", 15)
    monkeypatch.setattr(settings, "SUBAGENT_WALL_CLOCK_SECONDS", 30)
    monkeypatch.setattr(settings, "SUBAGENT_PLAN_BATCH", 3)
    monkeypatch.setattr(settings, "SUBAGENT_BROWSER_MIN_CHARS", 500)
    monkeypatch.setattr(settings, "ENABLE_CAMOUFOX", False)
    monkeypatch.setattr(settings, "CRAWL_MAX_PAGES_PER_DOMAIN", 10)


def use_fake_http(monkeypatch, pages: dict[str, tuple[int, str]]) -> FakeHttp:
    """The subagent path touches three module-level fetcher singletons:
    subagent._http (page fetches), crawl_plan._http (sitemap/robots), and
    tasks._http (job_crawl's entry fetch). Patch all of them."""
    from app.workers import crawl_plan as cp

    http = FakeHttp(pages)
    monkeypatch.setattr(sa, "_http", http)
    monkeypatch.setattr(cp, "_http", http)
    monkeypatch.setattr(wt, "_http", http)
    return http


async def test_planner_loop_fetches_picks_and_upserts(monkeypatch):
    """Planner picks pages; loop respects the iteration cap; stats carry both
    subagent_* and shared crawl_* keys; records reach the upserter with the
    subagent meta."""
    llm = FakePlannerLLM(
        pick_sequence=[
            ["https://hard-shop.by/kontakt/", "https://hard-shop.by/katalog/"],
            ["https://hard-shop.by/opt/", "https://hard-shop.by/o-kompanii/"],
        ]
    )
    use_fake_http(monkeypatch, PAGES)
    seen_upserts = []

    async def fake_upsert(db, rec, source_url=None, meta=None):
        seen_upserts.append((source_url, meta))

    monkeypatch.setattr(
        "app.workers.pipeline.upsert_supplier_from_extraction", fake_upsert
    )
    stats = await sa.run_subagent_crawl(ENTRY, ENTRY_HTML, client=llm)
    assert stats["subagent_iterations"] == 2
    assert stats["subagent_pages_fetched"] == 4
    assert stats["subagent_planner_calls"] == 2
    assert stats.get("subagent_planner_fallbacks", 0) == 0
    # shared crawl_* contract so run-budget accounting keeps working
    assert stats["crawl_pages_fetched"] == 4
    assert stats["crawl_extractions"] == 4
    assert len(seen_upserts) == 4
    assert all(m == {"subagent": True, "crawl_plan": True} for _u, m in seen_upserts)


async def test_page_budget_stops_the_loop(monkeypatch):
    """SUBAGENT_PAGE_BUDGET caps total fetched pages even with iterations left."""
    monkeypatch.setattr(settings, "SUBAGENT_MAX_ITERATIONS", 5)
    monkeypatch.setattr(settings, "SUBAGENT_PAGE_BUDGET", 3)
    llm = FakePlannerLLM(
        pick_sequence=[
            ["https://hard-shop.by/kontakt/", "https://hard-shop.by/katalog/"],
            ["https://hard-shop.by/opt/", "https://hard-shop.by/o-kompanii/", "https://hard-shop.by/news/"],
        ]
    )
    use_fake_http(monkeypatch, PAGES)
    stats = await sa.run_subagent_crawl(ENTRY, ENTRY_HTML, client=llm)
    assert stats["subagent_pages_fetched"] == 3
    assert stats.get("subagent_budget_exhausted") == 1
    assert stats["subagent_iterations"] <= 5


async def test_planner_failure_falls_back_to_heuristic(monkeypatch):
    """Planner LLM garbage -> heuristic-scored picks keep the loop moving."""
    llm = FakePlannerLLM()
    llm.fail_planner = True
    http = use_fake_http(monkeypatch, PAGES)
    stats = await sa.run_subagent_crawl(ENTRY, ENTRY_HTML, client=llm)
    assert stats["subagent_planner_fallbacks"] >= 1
    # heuristic order: kontakt > filial > katalog ... -> contacts page fetched
    assert "https://hard-shop.by/kontakt/" in http.calls
    assert stats["crawl_extractions"] >= 1


async def test_browser_fallback_for_thin_pages(monkeypatch):
    """A page whose cleaned text is below SUBAGENT_BROWSER_MIN_CHARS gets a
    Camoufox render when ENABLE_CAMOUFOX is on; counted in stats."""

    class FakeCamoufox:
        def __init__(self):
            self.calls: list[str] = []

        async def fetch(self, url: str):
            self.calls.append(url)
            return SimpleNamespace(
                status=200,
                html=(
                    "<html><body>rich rendered wholesale price list with many "
                    "products and contacts for buyers of food goods, branch "
                    "phones and regional warehouses listed in full "
                ) * 6 + "</body></html>",
            )

    thin = dict(PAGES)
    thin["https://hard-shop.by/opt/"] = "<html><body>js</body></html>"
    monkeypatch.setattr(settings, "ENABLE_CAMOUFOX", True)
    llm = FakePlannerLLM(
        pick_sequence=[
            ["https://hard-shop.by/opt/"],
            [
                "https://hard-shop.by/kontakt/",
                "https://hard-shop.by/katalog/",
                "https://hard-shop.by/o-kompanii/",
            ],
        ]
    )

    cam = FakeCamoufox()
    monkeypatch.setattr(wt, "_camoufox", cam)
    use_fake_http(monkeypatch, thin)
    stats = await sa.run_subagent_crawl(ENTRY, ENTRY_HTML, client=llm)
    assert cam.calls == ["https://hard-shop.by/opt/"]
    assert stats["subagent_browser_renders"] == 1
    # 1 render-recovered page; iteration 2 heuristic-fetches 3 more
    # (kontakt/katalog/o-kompanii) before the iteration cap stops the loop
    assert stats["subagent_pages_fetched"] == 4

    # flag off: the render never happens, the page is dropped
    monkeypatch.setattr(settings, "ENABLE_CAMOUFOX", False)
    cam2 = FakeCamoufox()
    monkeypatch.setattr(wt, "_camoufox", cam2)
    stats2 = await sa.run_subagent_crawl(ENTRY, ENTRY_HTML, client=llm)
    assert cam2.calls == []
    assert stats2.get("subagent_browser_renders", 0) == 0


async def test_wall_clock_budget(monkeypatch):
    """A spent wall-clock budget stops the loop before any iteration."""
    monkeypatch.setattr(settings, "SUBAGENT_WALL_CLOCK_SECONDS", 0)
    llm = FakePlannerLLM(pick_sequence=[["https://hard-shop.by/kontakt/"]])
    use_fake_http(monkeypatch, PAGES)
    stats = await sa.run_subagent_crawl(ENTRY, ENTRY_HTML, client=llm)
    assert stats["subagent_iterations"] == 0
    assert stats.get("subagent_pages_fetched", 0) == 0


class FakeDB:
    def add(self, obj): ...

    async def commit(self): ...


class FakeCtx:
    def __init__(self, db):
        self.db = db

    async def __aenter__(self):
        return self.db

    async def __aexit__(self, *exc):
        return False


async def test_flag_off_keeps_r6a_path(monkeypatch):
    """ENABLE_SUBAGENT_CRAWL=false (default): job_crawl runs the R6A plan
    inline and never enqueues the subagent topic."""
    monkeypatch.setattr(settings, "ENABLE_SUBAGENT_CRAWL", False)
    enqueued: list[tuple[str, dict]] = []

    async def fake_enqueue(topic, payload):
        enqueued.append((topic, payload))

    plan_calls: list[tuple] = []

    async def fake_plan(url, html, *, run_id=None, hints=None, client=None):
        plan_calls.append((url, run_id))
        return {"crawl_pages_fetched": 1}

    monkeypatch.setattr("app.queue.redis_arq.queue.enqueue", fake_enqueue)
    monkeypatch.setattr("app.workers.crawl_plan.run_crawl_plan", fake_plan)
    monkeypatch.setattr(wt, "SessionLocal", lambda: FakeCtx(FakeDB()))
    # the entry page served to job_crawl must clear its 1000-char gate
    use_fake_http(monkeypatch, {**PAGES, ENTRY: ENTRY_HTML * 40})

    async def no_stats(run_id, updates):
        pass

    monkeypatch.setattr(wt, "record_enrich_stats", no_stats)
    await wt.job_crawl({}, {"url": ENTRY, "html": ENTRY_HTML * 40, "run_id": "r-1"})
    assert [t for t, _p in enqueued if t == "crawl.subagent"] == []  # no subagent job
    assert plan_calls == [(ENTRY, "r-1")]  # R6A plan ran inline


async def test_flag_on_enqueues_isolated_subagent_job(monkeypatch):
    """ENABLE_SUBAGENT_CRAWL=true: job_crawl hands off to the subagent topic
    instead of running the inline plan."""
    monkeypatch.setattr(settings, "ENABLE_SUBAGENT_CRAWL", True)
    enqueued: list[tuple[str, dict]] = []

    async def fake_enqueue(topic, payload):
        enqueued.append((topic, payload))

    plan_calls: list[tuple] = []

    async def fake_plan(url, html, **kw):
        plan_calls.append(url)
        return {}

    monkeypatch.setattr("app.queue.redis_arq.queue.enqueue", fake_enqueue)
    monkeypatch.setattr("app.workers.crawl_plan.run_crawl_plan", fake_plan)
    monkeypatch.setattr(wt, "SessionLocal", lambda: FakeCtx(FakeDB()))
    use_fake_http(monkeypatch, {**PAGES, ENTRY: ENTRY_HTML * 40})

    async def no_stats(run_id, updates):
        pass

    monkeypatch.setattr(wt, "record_enrich_stats", no_stats)
    await wt.job_crawl({}, {"url": ENTRY, "html": ENTRY_HTML * 40, "run_id": "r-2"})
    assert plan_calls == []  # inline plan skipped
    sub = [(t, p) for t, p in enqueued if t == "crawl.subagent"]
    assert len(sub) == 1
    _topic, payload = sub[0]
    assert payload["url"] == ENTRY and payload["run_id"] == "r-2"

def test_every_topic_has_an_arq_job_mapping():
    """A topic registered in ALL_TOPICS but missing from TOPIC_TO_JOB makes
    queue.enqueue raise KeyError mid-job — and arq never retries failed jobs,
    so the crawls are silently lost (found live, run d3fb1143)."""
    from app.queue.redis_arq import TOPIC_TO_JOB
    from app.queue.topics import ALL_TOPICS

    for topic in ALL_TOPICS:
        assert topic in TOPIC_TO_JOB, f"topic {topic} has no arq job mapping"
    for job in TOPIC_TO_JOB.values():
        assert callable(getattr(wt, job)), f"{job} is not an importable arq job"
