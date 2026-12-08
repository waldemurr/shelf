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
                              └──▶  LLM (any OpenAI-compatible endpoint: extraction · classifier · rationale · agent)
```

Compose services: `api`, `worker`, `scheduler`, `postgres`, `redis`, `frontend` (nginx).

---

## Quick start

```bash
cp .env.example .env          # fill LLM_BASE_URL / LLM_API_KEY / LLM_MODEL, JWT_SECRET, etc.
docker compose up --build
# API:      http://localhost:8500/docs
# Frontend: http://localhost:8501
```

Seed the curated dataset:

```bash
docker compose exec api python -m app.scripts.seed
```

---

## LLM providers

The LLM is an external dependency behind a single generic client. **Provider choice is pure
configuration**: if you can `curl` `<LLM_BASE_URL>/chat/completions` with
`Authorization: Bearer <LLM_API_KEY>` and get an OpenAI-shaped response, the app works against it.

Required env (see `.env.example` for more):

```
LLM_BASE_URL=...    # https://openrouter.ai/api/v1 | https://api.openai.com/v1 | http://localhost:8006/v1 | http://ollama:11434/v1
LLM_API_KEY=...     # any non-empty string for local/no-auth servers
LLM_MODEL=...       # default model for all tasks (per-task overrides: LLM_MODEL_EXTRACTION, _CLASSIFIER, _RATIONALE, _AGENT)
```

**Docker networking caveat:** containers cannot reach the host's `localhost`.
- Provider in the compose network → use its service name: `LLM_BASE_URL=http://ollama:11434/v1`.
- Provider on the host (e.g. llama.cpp) → compose already sets
  `extra_hosts: ["host.docker.internal:host-gateway"]` on `api`/`worker`/`scheduler`; use
  `LLM_BASE_URL=http://host.docker.internal:8006/v1`.

**Capability probing:** at startup (lazily, cached, non-fatal) the client probes the endpoint
and logs one line: `LLM provider ready: base_url=… model=… json=json_schema tools=true`.
Override flaky servers with `LLM_SUPPORTS_TOOLS` / `LLM_SUPPORTS_JSON_SCHEMA` (`auto|true|false`).

**Graceful degradation:** structured output prefers `json_schema` → `json_object` → plain text
with a strict JSON instruction, parsed by a tolerant extractor. The agent uses native
tool-calling when available, otherwise a JSON action fallback (the response flags
`tool_mode: "json_fallback"`). The agent stays read-only either way. Errors are typed
(auth / rate-limit / server / timeout / malformed); only transient ones are retried.

### Local model quick start (llama.cpp)

```bash
# --jinja enables the model's chat template; tool-calling needs a tool-capable one
llama-server -m <model.gguf> --port 8006 -c 8192 --jinja

# .env
LLM_BASE_URL=http://host.docker.internal:8006/v1
LLM_API_KEY=local
LLM_MODEL=<model-name-served-on-8006>

docker compose up -d --build
docker compose exec api python -m app.scripts.llm_check
```

Smoke test any provider from the api container (or locally against it):

```bash
docker compose exec api python -m app.scripts.llm_check
# prints base_url/model and PASS/FAIL per capability: chat, json, tools
```

`GET /healthz` also reports LLM reachability and capabilities (non-fatal info).

> **Trade-off note:** local/small models are slower and noticeably weaker at classification
> and extraction. If discovery yields zero sources, check worker logs — every stage logs
> exactly why candidates were rejected.

### Stealth browsing (camoufox)

With `ENABLE_CAMOUFOX=true` the worker runs a stealth-Firefox (camoufox) browser:

- **Discovery search** goes through it first (`camoufox-ddg-lite` → `camoufox-bing`).
  Plain-httpx search endpoints remain as fallback — from server IPs, DDG answers
  bot challenges (HTTP 202) and Bing serves informational junk for Cyrillic queries;
  in a real browser both return genuine results.
- **Page fetch fallback**: if a candidate page blocks httpx (403, challenge pages)
  or returns JS-only content, it is re-fetched through the browser before being
  classified.

The browser build is **not** baked into the backend image (it added ~1.3 GB and
~10 min to every rebuild). It lives in the `camoufox_data` volume, mounted into the
`worker` only (`api` never browses). One-time setup after the first build:

```bash
docker compose --profile init run --rm camoufox-fetch   # downloads the browser into the volume
docker compose up -d                                     # normal start
```

Set `CAMOUFOX_CACHE_DIR` / the compose `XDG_CACHE_HOME` mount so the path is
deterministic. If the volume is empty, the worker logs
`Camoufox browser not installed — run the init profile` and falls back to plain
httpx instead of crashing silently. Launching the browser costs seconds; it is
reused across fetches.

---

## Data flow

1. **Seed** — `app/scripts/seed.py` loads `data/seed_suppliers.csv` + `data/categories.csv`.
2. **Scheduled crawl** — scheduler enqueues `crawl.requests` per enabled `sources` on
   `crawl_interval`. Worker fetches, extraction LLM returns structured supplier JSON,
   upsert + dedup + index.
3. **On-demand discovery** — `POST /discover {query, region}` creates a `discovery_runs`
   row, worker searches through the stealth-Firefox browser (camoufox) first when
   `ENABLE_CAMOUFOX=true` — plain-httpx endpoints are the fallback since search engines
   bot-gate datacenter IPs (DDG answers 202, Bing serves junk) — prefilters junk
   (PDFs, social/video/wiki domains), LLM-classifies candidate pages, registers new `sources`
   (kind=`discovered`), enqueues crawls. **Search improvement layer:** if a round yields fewer
   than `DISCOVER_TARGET_SOURCES` accepted sources, the LLM reformulates the query
   (`DISCOVER_QUERIES_PER_ROUND` variants per round, up to `DISCOVER_MAX_ROUNDS`) using the
   rejection reasons as feedback. If search engines still yield nothing, a final step asks
   the LLM for known supplier company domains and verifies each (fetch + classify) — so
   hallucinated domains are filtered naturally. Poll `GET /discover/{run_id}`.
4. **Search** — `GET /suppliers` / `GET /feed` hit pg_trgm + tsvector, ranked by
   `score = f(category_match, region_match, completeness, freshness, price_presence)`.
5. **Rationale** — top-N suppliers + query → LLM 1–2 sentence "why contact", cached per
   (query, supplier-set).
6. **Agent** — `POST /agent/ask {query, confirm_discovery?}` → tool-calling over read-only
   `search_suppliers`, `get_supplier`, `propose_discovery`, `start_discovery`,
   `get_discovery_status` (native tools, or the JSON fallback with the same contract).

### Discovery observability (found vs known, per-run stats)

`GET /discover/{run_id}` returns `{sources_found, sources_new, sources_existing,
suppliers_found, status, stats}`. `sources_found` is the total; `sources_new` counts
URLs registered this run, `sources_existing` counts URLs already in the database —
re-running the same query shows "все найденные источники уже в базе" instead of a
misleading `0/0`. The UI Discover page renders the breakdown plus a collapsible
details block with the raw `stats` blob. Engineering aggregate:
`GET /admin/discovery/stats?since=<iso>` → mean/median `sources_new`, rounds,
duration, tokens across runs.

Each run's `stats` JSONB records: `rounds`, `queries_tried`, `urls_fetched`,
`camoufox_fallbacks`, `junk_prefiltered`, `rejection_reasons` (top-10 counter),
`seed_sites_proposed/verified`, `duration_ms`, `llm` (calls / tokens in / out,
counted via a contextvar accumulator reset per run), and enrichment outcomes
(`suppliers_partial`, `suppliers_full`, `second_hop_triggered`, `second_hop_success`).

### Enrichment: homepages become (partial) suppliers

Discovered sources are crawled and extracted with a relaxed prompt: a corporate
homepage with a company name + region/city + (a contact channel OR a category hint)
is accepted as a **partial** supplier card (`meta.partial=true`,
`data_completeness<1`) — no product listing required. When the first extraction
yields fewer than `ENRICH_MIN_FIELDS` non-null fields and `ENRICH_SECOND_HOP=true`,
the worker HEAD-checks `/contacts,/contact,/about,/o-kompanii,/catalog,/produkty,
/kontakty` (`ENRICH_SECOND_HOP_PATHS`) on the same domain, crawls the first 200,
re-extracts, and merges non-destructively (first hop wins; lists union;
`meta.second_hop_url` records the hop). At most one second hop, per-domain rate
limited by the shared fetcher.

### Agent consent flow

1. The agent prefers `search_suppliers`. If results < `DISCOVER_MIN_RESULTS`, it
   calls **`propose_discovery`** (read-only) and stops: the response has
   `action="propose_discovery"` with `awaiting_confirmation: true`.
2. The frontend asks the user to confirm; the next request passes
   `confirm_discovery: true`, which is the only way `start_discovery` executes
   (the tool's own `confirmed` argument must also be true).
3. `get_discovery_status(run_id)` returns the same shape as `GET /discover/{run_id}`
   (including `sources_new`/`sources_existing`/`stats`).
4. Rate limit: `start_discovery` is allowed once per `AGENT_DISCOVER_COOLDOWN_SECONDS`
   (default 600 s) per user; afterwards the API returns **429** with
   `retry_after_seconds`.
5. `(query, region) → filters` are cached in Redis (`agent:filters:<sha1>`,
   `AGENT_FILTERS_CACHE_TTL_SECONDS`, default 1 h) — a repeated ask skips the
   extraction LLM call.

Unified response contract, identical in native-tool and `json_fallback` modes
(force with `LLM_SUPPORTS_TOOLS=false`):

```json
{
  "action": "search | propose_discovery | start_discovery | get_discovery_status | answer",
  "filters": {"q": "...", "category": null, "region": null},
  "result": {"...tool-specific payload..."},
  "rationale": "string",
  "tool_mode": "native | json_fallback",
  "tools_unavailable_reason": null
}
```

Live smoke test:

```bash
TOKEN=...  # login token
curl -s -X POST localhost:8502/api/agent/ask -H "Authorization: Bearer $TOKEN" \
  -H 'Content-Type: application/json' \
  -d '{"query":"где купить муку оптом в Казани?"}' | jq '{action, rationale, tool_mode}'
# -> action=propose_discovery; then confirm:
curl -s -X POST localhost:8502/api/agent/ask -H "Authorization: Bearer $TOKEN" \
  -H 'Content-Type: application/json' \
  -d '{"query":"да, запусти поиск по муке в Казани","confirm_discovery":true}' \
  | jq '{action, result}'
# second immediate start -> HTTP 429 with retry_after_seconds
```

---

## Trade-offs (deliberate, documented)

| Choice | Why | Migration path |
|---|---|---|
| **Redis + arq** instead of Kafka | 3-day MVP; async-native; tiny ops surface | `Queue` interface in `app/queue/base.py`; add `KafkaQueue` implementing same topics + `pause`/`lag` |
| **Postgres search** (pg_trgm + tsvector) | No extra infra at seed scale | Add Qdrant/OpenSearch later behind `SearchBackend` interface |
| **Ranked list only** | Comparison table is future | `GET /suppliers/compare?ids=` can be added without schema change |
| **Email/password only** | Magic links are future | Auth layer isolates issuer; add provider later |
| **No admin UI** | CLI + admin API sufficient | `/admin/*` endpoints already exist |
| **Camoufox for discovery search + blocked pages** | Free search engines bot-gate plain httpx from server IPs; stealth Firefox restores real results | Paid search API (SerpAPI/Yandex XML) plugged into `_candidate_urls` |
| **Generic OpenAI-compatible LLM client, stateless calls** | Any provider (OpenRouter, OpenAI, Ollama, llama.cpp, vLLM, LM Studio, gateway) with zero code change — config is URL + key + model | Local/small models are slower and weaker at classification/extraction; prompts may need tuning. Capability probing + graceful degradation (`json_schema` → `json_object` → plain; native tools → JSON fallback) keep it working everywhere |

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
  ai/             # generic OpenAI-compatible client (client.py), agent, prompts, json_utils
  scripts/        # seed.py, llm_check.py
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

MIT
