"""Camoufox integration in discovery: browser-first search + page fetch fallback.

All browser interaction is faked; only the wiring is under test.
"""
import pytest

import app.workers.discovery as d
from app.core.config import settings
from app.fetchers.base import RawDoc


def _doc(html: str, status: int = 200, fetcher: str = "http") -> RawDoc:
    return RawDoc(url="http://x", status=status, html=html,
                  fetched_at="now", fetcher=fetcher)


async def test_browser_search_provider_used_first(monkeypatch):
    settings.ENABLE_CAMOUFOX = True
    rendered = "<html><a class='result-link' href='https://optfood.ru/catalog'>x</a></html>"

    async def fake_fetch(url: str) -> RawDoc:
        assert "lite.duckduckgo.com" in url
        return _doc(rendered)

    async def fail_http(*a, **kw):  # must not be reached
        raise AssertionError("httpx providers should not run when browser succeeds")

    monkeypatch.setattr(d._camoufox, "fetch", fake_fetch)
    monkeypatch.setattr(d._http._client, "post", fail_http)
    urls = await d._candidate_urls("мука", "RU")
    assert urls == ["https://optfood.ru/catalog"]


async def test_falls_back_to_http_when_browser_fails(monkeypatch):
    settings.ENABLE_CAMOUFOX = True

    async def bad_fetch(url: str) -> RawDoc:
        raise RuntimeError("browser dead")

    class Resp:
        status_code = 200
        text = "<html><a class='result__a' href='https://optfood.ru/'>x</a></html>"

    async def ok_post(*a, **kw):
        return Resp()

    monkeypatch.setattr(d._camoufox, "fetch", bad_fetch)
    monkeypatch.setattr(d._http._client, "post", ok_post)
    urls = await d._candidate_urls("мука", None)
    assert urls == ["https://optfood.ru/"]


async def test_browser_skipped_when_disabled(monkeypatch):
    settings.ENABLE_CAMOUFOX = False

    async def nope(*a, **kw):
        raise AssertionError("camoufox must not run when disabled")

    class Resp:
        status_code = 200
        text = "<html><a class='result__a' href='https://optfood.ru/'>x</a></html>"

    async def ok_post(*a, **kw):
        return Resp()

    monkeypatch.setattr(d._camoufox, "fetch", nope)
    monkeypatch.setattr(d._http._client, "post", ok_post)
    assert await d._candidate_urls("мука", None) == ["https://optfood.ru/"]


async def test_fetch_page_falls_back_to_browser_on_blocked(monkeypatch):
    settings.ENABLE_CAMOUFOX = True

    async def blocked(url: str) -> RawDoc:
        return _doc("<html>Access denied</html>", status=403)

    async def rendered(url: str) -> RawDoc:
        return _doc("<html>" + "текст страницы " * 100 + "</html>", fetcher="camoufox")

    monkeypatch.setattr(d._http, "fetch", blocked)
    monkeypatch.setattr(d._camoufox, "fetch", rendered)
    doc = await d._fetch_page("https://someshop.ru/", "run-1")
    assert doc is not None and doc.fetcher == "camoufox"


async def test_fetch_page_returns_none_when_both_fail(monkeypatch):
    settings.ENABLE_CAMOUFOX = True

    async def bad(url: str) -> RawDoc:
        raise ConnectionError("down")

    monkeypatch.setattr(d._http, "fetch", bad)
    monkeypatch.setattr(d._camoufox, "fetch", bad)
    assert await d._fetch_page("https://deadhost.example/", "run-1") is None


async def test_fetch_page_httpx_ok_short_circuits(monkeypatch):
    settings.ENABLE_CAMOUFOX = True

    async def ok(url: str) -> RawDoc:
        return _doc("<html>" + "content " * 300 + "</html>")

    async def nope(url: str) -> RawDoc:
        raise AssertionError("browser fallback must not run when httpx is fine")

    monkeypatch.setattr(d._http, "fetch", ok)
    monkeypatch.setattr(d._camoufox, "fetch", nope)
    doc = await d._fetch_page("https://optfood.ru/", "run-1")
    assert doc is not None and doc.fetcher == "http"


@pytest.fixture(autouse=True)
def restore_flag():
    yield
    settings.ENABLE_CAMOUFOX = False
