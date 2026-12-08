"""Tests for the discovery search-improvement layer (prefilter + query parsing)."""

from app.workers.discovery import generate_queries, generate_seed_sites, is_junk_url


def test_junk_domains():
    assert is_junk_url("https://www.youtube.com/watch?v=1") is not None
    assert is_junk_url("https://ru.wikipedia.org/wiki/X") is not None
    assert is_junk_url("https://dzen.ru/video/watch/1") is not None
    assert is_junk_url("https://www.bing.com/ck/a") is not None
    # subdomains match too
    assert is_junk_url("https://m.youtube.com/x") is not None


def test_junk_documents():
    assert is_junk_url("https://example.com/upload/file.pdf") is not None
    assert is_junk_url("https://example.com/docs/report.docx?q=1") is not None


def test_real_supplier_url_passes():
    assert is_junk_url("https://optfood.ru/catalog") is None
    assert is_junk_url("http://мукомол.by/contacts") is None


async def test_generate_queries_parses_llm_json(monkeypatch):
    from app.ai.client import JSONResult

    async def fake_chat_json(task, system, user, max_tokens=400):
        assert "Original query" in user
        return JSONResult(
            ok=True, data={"queries": ["сахар оптом RU", "  ", "мука опт"]}, mode="json_object"
        )

    import app.workers.discovery as d

    monkeypatch.setattr(d.llm, "chat_json", fake_chat_json)
    qs = await generate_queries("мука", "RU", ["reason: junk"], 3)
    assert qs == ["сахар оптом RU", "мука опт"]  # blanks dropped


async def test_generate_queries_tolerates_failure(monkeypatch):
    from app.ai.client import JSONResult

    async def bad_chat_json(task, system, user, max_tokens=400):
        return JSONResult(ok=False, data={}, error="boom", mode="plain")

    import app.workers.discovery as d

    monkeypatch.setattr(d.llm, "chat_json", bad_chat_json)
    assert await generate_queries("мука", None, [], 3) == []


async def test_generate_seed_sites_normalizes_domains(monkeypatch):
    from app.ai.client import JSONResult

    async def fake_chat_json(task, system, user, max_tokens=300):
        return JSONResult(
            ok=True,
            data={
                "domains": [
                    "https://www.OptFood.ru/",
                    "opt-list.ru",
                    "not a domain",
                    "agrocomplex.ru",
                ]
            },
            mode="json_object",
        )

    import app.workers.discovery as d

    monkeypatch.setattr(d.llm, "chat_json", fake_chat_json)
    domains = await generate_seed_sites("RU", 5)
    assert domains == ["optfood.ru", "opt-list.ru", "agrocomplex.ru"]


async def test_generate_seed_sites_tolerates_failure(monkeypatch):
    from app.ai.client import JSONResult

    async def bad_chat_json(task, system, user, max_tokens=300):
        return JSONResult(ok=False, data={}, error="boom", mode="plain")

    import app.workers.discovery as d

    monkeypatch.setattr(d.llm, "chat_json", bad_chat_json)
    assert await generate_seed_sites(None, 3) == []
