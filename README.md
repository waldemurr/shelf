# Food Supplier Discovery Service

B2B supplier discovery for **food purchasing managers** across **Russia, Belarus, Kazakhstan**.
Search by category + region, get a ranked e-comm-style list with prices, contacts and an
AI "why contact this one" rationale. Personal account for saved suppliers, notes, history.
RU/EN UI.

**Stack:** FastAPI · Postgres (pg_trgm + tsvector) · Redis + arq · OpenRouter · Vite+React ·
Docker Compose.

---

## What it does

- **Search** a growing corpus of food suppliers by category, region, free-text.
- **Discover** new suppliers on demand (`POST /discover`) — the worker builds search URLs,
  fetches pages, LLM-classifies candidate supplier pages, registers new sources and crawls them.
- **Ranked feed** — e-comm style cards: name, region, category tags, price, MOQ,
  completeness badge, AI rationale snippet.
- **Supplier card** — contacts, website/source, region, categories, price, MOQ,
  certificates, delivery terms.
- **Personal account** — saved suppliers, notes, search history.
- **Agent endpoint** — natural-language query → structured filters via read-only tools.

---

## Architecture

```
Vite+React SPA  ──REST──▶  FastAPI  ──▶  Postgres (search: pg_trgm + tsvector)
                              │
                              ├──▶  Redis + arq  ──▶  arq worker  ──▶  Fetcher (httpx/camoufox)
                              │                                       └─ per-source adapters
                              └──▶  OpenRouter (extraction · discovery classifier · rationale · agent)
```

Compose services: `api`, `worker`, `scheduler`, `postgres`, `redis`, `frontend` (nginx).

---

## Quick start

```bash
cp .env.example .env          # fill OPENROUTER_API_KEY, JWT_SECRET, etc.
docker compose up --build
# API:      http://localhost:8000/docs
# Frontend: http://localhost:3000
```

Seed the curated dataset:

```bash
docker compose exec api python -m app.scripts.seed
```

---

## Data flow

1. **Seed** — `app/scripts/seed.py` loads `data/seed_suppliers.csv` + `data/categories.csv`.
2. **Scheduled crawl** — scheduler enqueues `crawl.requests` per enabled `sources` on
   `crawl_interval`. Worker fetches, extraction LLM returns structured supplier JSON,
   upsert + dedup + index.
3. **On-demand discovery** — `POST /discover {query, region}` creates a `discovery_runs`
   row, worker builds search URLs, fetches, LLM classifies candidate supplier pages,
   registers new `sources` (kind=`discovered`), enqueues crawls. Poll `GET /discover/{run_id}`.
4. **Search** — `GET /suppliers` / `GET /feed` hit pg_trgm + tsvector, ranked by
   `score = f(category_match, region_match, completeness, freshness, price_presence)`.
5. **Rationale** — top-N suppliers + query → LLM 1–2 sentence "why contact", cached per
   (query, supplier-set).
6. **Agent** — `POST /agent/query` → tool-calling over read-only `search_suppliers`,
   `get_supplier`, `discover`.

---

## Trade-offs (deliberate, documented)

| Choice | Why | Migration path |
|---|---|---|
| **Redis + arq** instead of Kafka | 3-day MVP; async-native; tiny ops surface | `Queue` interface in `app/queue/base.py`; add `KafkaQueue` implementing same topics + `pause`/`lag` |
| **Postgres search** (pg_trgm + tsvector) | No extra infra at seed scale | Add Qdrant/OpenSearch later behind `SearchBackend` interface |
| **Ranked list only** | Comparison table is future | `GET /suppliers/compare?ids=` can be added without schema change |
| **Email/password only** | Magic links are future | Auth layer isolates issuer; add provider later |
| **No admin UI** | CLI + admin API sufficient | `/admin/*` endpoints already exist |
| **Camoufox opportunistic** | Only if a target blocks httpx | Per-source config flag |
| **OpenRouter, stateless calls** | No self-hosting, free-tier models for demo | Provider swap in `.env` |

**Honest caveats:** Redis+arq is not durable/replayable like Kafka; Postgres full-text is not
semantic search; extraction quality depends on source HTML and model tier; discovery is
best-effort and rate-limited.

---

## Project layout

```
backend/app/
  api/            # routers: auth, suppliers, feed, discover, agent, admin
  core/           # config, security, logging
  db/             # models, session, migrations
  queue/          # base.py (Queue protocol), redis_arq.py, topics.py
  workers/        # arq tasks: crawl, enrich, discover, index
  fetchers/       # base.py, http.py, camoufox.py
  adapters/       # per-source adapters (YAML + code)
  ai/             # openrouter client, prompts, extraction, rationale, agent
  scripts/        # seed.py
frontend/
  src/              # pages: Feed, SupplierCard, Discover, Account, Auth
  public/locales/   # ru, en
docs/
  tech_spec.md
data/
  seed_suppliers.csv
  categories.csv
docker-compose.yml
.env.example
```

---

## Testing

```bash
docker compose exec api pytest
```

Adapter fixture tests + API happy-path contract tests.

---

## License

Internal / test-task deliverable.