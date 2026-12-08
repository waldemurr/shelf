"""§5: partial suppliers from homepages + single second-hop contact crawl."""

import httpx
import pytest

import app.workers.tasks as tasks
from app.workers.pipeline import supplier_field_count
from app.workers.tasks import _merge_extraction

HOMEPAGE_HTML = """<html><body>
<h1>ООО «ОптПродукт» — оптовая поставка продуктов</h1>
<p>Работаем по Москве и Московской области с 2008 года.</p>
<div id="contacts">Телефон: +7 (495) 111-22-33, email: info@optprodukt.ru</div>
</body></html>"""

CONTACTS_HTML = """<html><body>
<h1>Контакты</h1>
<p>Адрес: Москва, ул. Складская, 5. Тел: +7 (495) 111-22-33.</p>
<p>Поставка: мука, сахар, крупы оптом. Доставка по РФ, минимальный заказ 10000 руб.</p>
</body></html>"""


def _home_extraction() -> dict:
    return {
        "name": "ООО «ОптПродукт»",
        "description": None,
        "region": "Москва",
        "city": None,
        "website": None,
        "contacts": [{"type": "phone", "value": "+7 (495) 111-22-33"}],
        "categories": [],
        "price_value": None,
        "price_currency": None,
        "price_unit": None,
        "moq_text": None,
        "certificates": [],
        "delivery_terms": None,
        "partial": True,
        "is_supplier_page": True,
        "confidence": 0.8,
    }


# ---- merge logic --------------------------------------------------------------


def test_supplier_field_count_lists_count():
    data = _home_extraction()
    # region + contacts = 2 meaningful fields -> below ENRICH_MIN_FIELDS=3
    assert supplier_field_count(data) == 2
    data["categories"] = ["мука"]
    assert supplier_field_count(data) >= 3


def test_merge_prefers_first_hop_and_unions_lists():
    first = _home_extraction()
    second = {
        "name": "Другое имя",  # must NOT override
        "city": "Москва",
        "delivery_terms": "Доставка по РФ",
        "moq_text": "от 10000 руб.",
        "contacts": [
            {"type": "phone", "value": "+7 (495) 111-22-33"},
            {"type": "email", "value": "sales@optprodukt.ru"},
        ],
        "categories": ["мука", "сахар"],
        "partial": False,
    }
    merged = _merge_extraction(first, second)
    assert merged["name"] == first["name"]  # first hop wins
    assert merged["city"] == "Москва"  # gap filled by second hop
    assert merged["delivery_terms"] == "Доставка по РФ"
    assert merged["moq_text"] == "от 10000 руб."
    assert {"email", "phone"} == {c["type"] for c in merged["contacts"]}
    assert sorted(merged["categories"]) == ["мука", "сахар"]
    assert merged["partial"] is False  # completed card
    # the first dict is never mutated
    assert first["city"] is None and first["partial"] is True


# ---- second-hop orchestration ---------------------------------------------------


class _FakeResponse:
    def __init__(self, status_code: int, text: str = "") -> None:
        self.status_code = status_code
        self.text = text


@pytest.fixture()
def enrich_env(monkeypatch):
    """Capture upserts + stats; stub LLM extraction per page."""
    upserted: list = []
    stats: list = []

    class FakeSession:
        async def __aenter__(self):
            return self

        async def __aexit__(self, *a):
            return False

        async def commit(self):
            pass

    async def fake_upsert(db, data, source_url="", meta=None):
        upserted.append((data, source_url, meta))
        return None

    async def fake_record(run_id, delta):
        stats.append((run_id, delta))
        return None

    monkeypatch.setattr(tasks, "SessionLocal", FakeSession)
    monkeypatch.setattr(tasks, "upsert_supplier_from_extraction", fake_upsert)
    monkeypatch.setattr(tasks, "record_enrich_stats", fake_record)
    return upserted, stats


def _stub_llm(monkeypatch, per_url: dict):
    async def fake_extract(url, html, client=None):
        return per_url.get(url)

    monkeypatch.setattr(tasks, "_extract", fake_extract)


def _stub_fetch(monkeypatch, heads: dict, gets: dict):
    async def fake_head(url):
        return _FakeResponse(heads.get(url, 404))

    async def fake_fetch(url):
        if url in gets:
            page = gets[url]
            from app.fetchers.base import RawDoc

            return RawDoc(url=url, status=200, html=page, fetched_at="now", fetcher="http")
        raise httpx.ConnectError("nope")

    monkeypatch.setattr(tasks._http._client, "head", fake_head)
    monkeypatch.setattr(tasks._http, "fetch", fake_fetch)


async def test_homepage_becomes_partial_supplier_with_second_hop(monkeypatch, enrich_env):
    upserted, stats = enrich_env
    contacts_url = "https://optprodukt.ru/contacts"
    _stub_llm(
        monkeypatch,
        {
            "https://optprodukt.ru/": _home_extraction(),
            contacts_url: {
                "name": "ООО «ОптПродукт»",
                "region": "Московская область",
                "city": "Москва",
                "delivery_terms": "Доставка по РФ",
                "contacts": [{"type": "email", "value": "sales@optprodukt.ru"}],
                "categories": ["мука"],
                "partial": False,
                "is_supplier_page": True,
            },
        },
    )
    _stub_fetch(monkeypatch, heads={contacts_url: 200}, gets={contacts_url: CONTACTS_HTML})

    res = await tasks.job_enrich({}, {"url": "https://optprodukt.ru/", "run_id": "run-9"})
    assert res == {"ok": True}
    assert len(upserted) == 1
    data, source_url, meta = upserted[0]
    assert meta["partial"] is False  # completed by the second hop
    assert meta["second_hop_url"] == contacts_url
    assert data["city"] == "Москва"
    assert stats == [
        ("run-9", {"second_hop_triggered": 1, "second_hop_success": 1, "suppliers_full": 1})
    ]


async def test_homepage_with_few_fields_stays_partial_without_hop(monkeypatch, enrich_env):
    upserted, stats = enrich_env
    _stub_llm(monkeypatch, {"https://onlyhome.ru/": _home_extraction()})
    _stub_fetch(monkeypatch, heads={}, gets={})  # every HEAD fails -> no hop

    res = await tasks.job_enrich({}, {"url": "https://onlyhome.ru/", "run_id": "run-8"})
    assert res == {"ok": True}
    data, _, meta = upserted[0]
    assert meta["partial"] is True  # partial card still upserted
    assert "second_hop_url" not in meta
    assert stats == [("run-8", {"suppliers_partial": 1})]


async def test_no_second_hop_when_fields_sufficient(monkeypatch, enrich_env):
    upserted, stats = enrich_env
    rich = _home_extraction() | {
        "city": "Москва",
        "categories": ["мука"],
        "delivery_terms": "по РФ",
    }
    _stub_llm(monkeypatch, {"https://richshop.ru/": rich})
    heads: dict = {}

    async def fail_head(url):
        raise AssertionError("HEAD must not run when fields are sufficient")

    monkeypatch.setattr(tasks._http._client, "head", fail_head)

    await tasks.job_enrich({}, {"url": "https://richshop.ru/", "run_id": "run-7"})
    assert upserted[0][2]["partial"] is True  # flag from extraction, but no crawl
    assert "second_hop_url" not in upserted[0][2]
    assert stats == [("run-7", {"suppliers_partial": 1})]


async def test_not_a_supplier_page_skips_upsert(monkeypatch, enrich_env):
    upserted, stats = enrich_env
    _stub_llm(monkeypatch, {"https://blog.ru/": {"is_supplier_page": False}})
    _stub_fetch(monkeypatch, heads={}, gets={})
    res = await tasks.job_enrich({}, {"url": "https://blog.ru/", "run_id": None})
    assert res == {"ok": False}
    assert upserted == [] and stats == []
