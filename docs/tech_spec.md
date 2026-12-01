# Technical Spec: Food Supplier Discovery Service — Final (MVP, 3 days)

**Status:** Confirmed. Ready for implementation.
**Defaults locked:** Vite+React, full compose on VPS, search+discover is a first-class task (source discovery, not just fixed list), email/password auth, no admin UI at MVP.

---

## 1. Product Summary

B2B supplier discovery for **food purchasing managers** across **RU / BY / KZ**. Users search by category + region, get a **ranked e-comm-style list** with price, contacts, and an AI "why contact this one" rationale. Personal account for saved suppliers, notes, search history. RU/EN UI.

**Search & discover is core:** the service must both (a) let users search a known corpus, and (b) actively **discover new suppliers/sources** via scheduled crawl jobs — the corpus grows over time, not a static seed.

---

## 2. Architecture

```
┌────────────────────┐
│  Vite+React SPA    │  RU/EN · feed · search · card · account
│  (nginx in compose)│
└─────────┬──────────┘
          │ REST/JSON
┌─────────▼──────────────────────────────────────┐
│                FastAPI Backend                  │
│  auth · suppliers · search · feed · discover   │
│  notes · saved · history · recommend · agent   │
│  OpenRouter client (outbound only)             │
└──┬───────────────┬───────────────────┬─────────┘
   │               │                   │
┌──▼─────┐   ┌─────▼──────┐   ┌────────▼────────┐
│Postgres│   │ Redis+arq  │   │   OpenRouter    │
│pg_trgm │   │ queue+cache│   │  (LLM via HTTP) │
│tsvector│   │ ratelimit  │   └─────────────────┘
└────────┘   └─────┬──────┘
                   │
             ┌─────▼──────────┐
             │  arq Worker    │
             │ crawl · enrich │
             │ dedup · index  │
             │ discover       │
             └─────┬──────────┘
                   │
             ┌─────▼──────────┐
             │ Fetcher layer  │
             │ httpx/camoufox │
             │ + adapters     │
             └────────────────┘
```

**Compose services:** `api`, `worker`, `scheduler`, `postgres`, `redis`, `frontend` (nginx serving built SPA).

---

## 3. Data Model

```sql
suppliers (
  id, name, normalized_name, description,
  website, source_url, source_id,
  region, city, operating_regions text[],
  moq_text, price_value numeric, price_currency, price_unit,
  certificates jsonb, delivery_terms text,
  rating numeric, data_completeness numeric,
  created_at, updated_at, last_seen_at
)

categories (id, name_ru, name_en, parent_id, synonyms text[])

supplier_categories (supplier_id, category_id)

supplier_contacts (id, supplier_id, type, value, is_verified)

sources (
  id, name, base_url, adapter_key, enabled,
  crawl_interval, last_run, kind,  -- 'directory' | 'discovered' | 'manual'
  discovered_from_url, discovered_at
)

crawl_jobs (
  id, source_id, status, payload jsonb,
  attempts, scheduled_at, finished_at, error
)

discovery_runs (
  id, query, region, status, sources_found, suppliers_found,
  started_at, finished_at
)

users (id, email, password_hash, locale)
user_notes (user_id, supplier_id, note, created_at)
saved_suppliers (user_id, supplier_id, created_at)
search_events (id, user_id, query, filters jsonb, result_count, created_at)
```

Search: `tsvector` GIN on `suppliers(name, description)`, `pg_trgm` on `normalized_name`. Category/region via indexed joins.

---

## 4. Queue Abstraction (Kafka-ready, Redis today)

```python
# app/queue/base.py
class Queue(Protocol):
    async def enqueue(self, topic: str, payload: dict) -> str: ...
    async def consume(self, topic: str, handler: Callable) -> None: ...
    async def pause(self, topic: str) -> None: ...
    async def lag(self, topic: str) -> int: ...
```

- **MVP:** `RedisArqQueue` — topic = arq job name, `pause` via Redis flag, `lag` via arq queue length.
- **Future:** `KafkaQueue` — same interface, same logical topics.

**Logical topics:** `crawl.requests`, `crawl.results`, `supplier.upserts`, `supplier.enrich`, `discover.requests`, `dlq.*`

**Backpressure:** scheduler checks `queue.lag()` before enqueueing; per-domain token bucket in Redis. Maps to Kafka consumer lag later.

**Trade-off (in README):** Redis+arq is not durable/replayable like Kafka — acceptable for MVP, migration path via abstraction.

---

## 5. Search & Discover (first-class)

### 5a. Search (known corpus)
`GET /suppliers?category=&region=&q=&page=&sort=` — pg_trgm + tsvector, filters, ranked by `score = f(category_match, region_match, completeness, freshness, price_presence)`.

### 5b. Discover (grow the corpus)
Two discovery mechanisms:

1. **Scheduled source crawl** — every `sources.crawl_interval`, scheduler enqueues `crawl.requests` for enabled sources. Worker fetches, extracts suppliers, upserts.
2. **On-demand discovery** — `POST /discover` (auth) with `{query, region}`. Worker:
   - Builds search URLs from configured search engines / directories (configurable list, e.g. public B2B directories, `site:` queries).
   - Fetches result pages, **LLM-identifies candidate supplier URLs** (extraction prompt returns `{is_supplier_page, confidence, fields}`).
   - Registers new `sources` (kind=`discovered`) and enqueues `crawl.requests` for each.
   - Tracks progress in `discovery_runs`; user polls `GET /discover/{id}`.
   - Rate-limited, deduped against existing `sources.base_url` and `suppliers.website`.

Discovery is **where new suppliers come from**; search is over what's been discovered. This satisfies "search and discover is also a task."

**Dedup:** normalized name + domain + phone fuzzy match; LLM tiebreak on ambiguous cases.

---

## 6. Scraping Layer

- `Fetcher` interface: `HttpFetcher` (httpx, default) → `CamoufoxFetcher` (fallback, per-source config).
- Adapters: declarative YAML selectors where possible, code adapter for complex sources.
- Respect robots.txt at adapter level; per-domain rate limits.
- Raw payload stored (`jsonb` or file) for reprocessing.
- **3-day realistic:** 1 live directory adapter + on-demand discovery pipeline + curated seed (~200–500 suppliers). Camoufox only if a target blocks httpx.

---

## 7. AI Layer (OpenRouter, stateless calls)

All via outbound HTTP to OpenRouter; provider/models configurable in `.env`.

1. **Extraction** — raw doc → structured `supplier` JSON (JSON-schema response). Runs on `supplier.enrich`. Cheap model.
2. **Discovery classifier** — given fetched page, is it a supplier page? Which fields? Used in discover pipeline. Cheap model.
3. **Rationale** — given query + top-N suppliers, 1–2 sentence "why contact" per supplier. Cached per (query, supplier-set). Mid model.
4. **Agent endpoint** — `POST /agent/query`, NL → structured filters via read-only tool-calling (`search_suppliers`, `get_supplier`, `discover`). No write tools. Guardrails in system prompt.

Cost control: batching, rationale cache, cheap-tier models, length caps.

---

## 8. API Surface

```
POST /auth/register | /auth/login | /auth/refresh
GET  /categories
GET  /suppliers?category=&region=&q=&page=&sort=
GET  /suppliers/{id}
GET  /feed?q=&filters=...
POST /suppliers/{id}/notes        (auth)
POST /suppliers/{id}/save         (auth)
GET  /me/saved | /me/notes | /me/history
POST /discover                    (auth) → {run_id}
GET  /discover/{run_id}           (auth) → status, counts
POST /agent/query                 (auth)
POST /admin/sources/{id}/crawl    (admin)
GET  /healthz
```

JWT, email/password. OpenAPI auto-generated.

---

## 9. Frontend (Vite+React, RU/EN)

- Vite + React, `react-i18next`, React Query, Tailwind.
- Screens: **feed** (ranked cards, filters, search), **supplier card**, **discover** (trigger + progress), **account** (saved/notes/history), **auth**.
- Ranked card: name, region, category tags, price, MOQ, completeness badge, AI rationale snippet.
- Language toggle persisted in profile + localStorage.
- Served by nginx in compose.

---

## 10. Non-Functional

- `docker-compose up` brings up all services.
- `.env.example`, no secrets in repo.
- Structured JSON logs; per-source crawl + discovery metrics to stdout.
- Tests: adapter fixture tests, API happy-path contract tests.
- README: architecture, run, data flow, **trade-offs** (Redis→Kafka, pg_trgm→Qdrant, no comparison, no admin UI).

---

## 11. 3-Day Build Plan

**Day 1 — Foundation**
- Compose (api, worker, scheduler, postgres, redis, frontend), schema, FastAPI skeleton, auth
- Queue abstraction + arq worker, categories seed
- Seed ingestion script (curated CSV → DB)
- Search endpoint (pg_trgm + tsvector), basic feed

**Day 2 — Pipeline + Discovery + UI**
- Fetcher + first live adapter e2e
- Extraction via OpenRouter in worker
- Discovery pipeline (`/discover` + worker + `discovery_runs`)
- Frontend: feed, supplier card, auth, RU/EN i18n

**Day 3 — AI + account + docs**
- Rationale generation + cache
- Account: saved, notes, history
- Agent endpoint (read-only tools)
- Discover UI
- README, `.env.example`, deploy to VPS, demo check
- Stretch: 2nd adapter / Camoufox only if hours remain

---

## 12. Deliverables

1. Prototype link (VPS deploy)
2. Repository (backend, frontend, compose, docs)
3. `README.md` — architecture, run, data flow, trade-offs, Kafka migration path
4. `docs/agent_prompt.md` (see §13)
5. HR message — pitch, links, done vs. future
