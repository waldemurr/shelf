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
- **Supplier card** — multi-category (category match never filters a supplier out, it only
  ranks), contacts **with roles** (sales / purchasing / director…), **location tabs** (one
  card, N offices/warehouses), website/source, region, price, MOQ, certificates, delivery terms.
- **Manual offers** — users with the `manager` role add/edit price offers on supplier cards;
  every change is append-only history with one-step revert; freshness badges (fresh / 30–90 d
  warn / >90 d stale) on both manual and crawled prices.
- **Bring your own LLM key** — a user can store their own OpenAI-compatible key (Fernet-encrypted
  at rest); their discovery runs then use their key for the whole pipeline, with a monthly token
  budget guard. See [BYO LLM key](#bring-your-own-llm-key).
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

### Backups

`pg_dump` runs inside the worker container on an arq cron schedule (daily at
`BACKUP_CRON_HOUR`:`BACKUP_CRON_MINUTE` UTC). Dumps land in the `backups` volume with
`.sha256` sidecars; retention keeps the newest `BACKUP_RETENTION_COUNT` dumps and prunes the
rest (sidecars included). On-demand operations:

```bash
docker compose exec worker python -m app.scripts.backup            # take a backup now
docker compose exec worker python -m app.scripts.backup --list     # list dumps + sizes
docker compose exec worker python -m app.scripts.backup --prune    # apply retention
docker compose exec worker python -m app.scripts.backup --restore /backups/<file>.dump
```

Restore is CLI-only (never scheduled) and asks for confirmation unless `--yes`.
Set `BACKUP_ENABLED=false` to drop the schedule; the CLI keeps working.

---

## LLM providers

The LLM is an external dependency behind a single generic client. **Provider choice is pure
configuration**: if you can `curl` `<LLM_BASE_URL>/chat/completions` with
`Authorization: Bearer <LLM_API_KEY>` and get an OpenAI-shaped response, the app works against it.

Required env (see `.env.example` for more):

```
LLM_BASE_URL=...    # https://openrouter.ai/api/v1 | https://api.openai.com/v1 | http://localhost:8005/v1 | http://ollama:11434/v1
LLM_API_KEY=...     # any non-empty string for local/no-auth servers
LLM_MODEL=...       # default model for all tasks (per-task overrides: LLM_MODEL_EXTRACTION, _CLASSIFIER, _RATIONALE, _AGENT)
```

**Docker networking caveat:** containers cannot reach the host's `localhost`.
- Provider in the compose network → use its service name: `LLM_BASE_URL=http://ollama:11434/v1`.
- Provider on the host (e.g. llama.cpp) → compose already sets
  `extra_hosts: ["host.docker.internal:host-gateway"]` on `api`/`worker`/`scheduler`; use
  `LLM_BASE_URL=http://host.docker.internal:8005/v1`.

**Capability probing:** at startup (lazily, cached, non-fatal) the client probes the endpoint
and logs one line: `LLM provider ready: base_url=… model=… json=json_schema tools=true`.
Override flaky servers with `LLM_SUPPORTS_TOOLS` / `LLM_SUPPORTS_JSON_SCHEMA` (`auto|true|false`).

**Graceful degradation:** structured output prefers `json_schema` → `json_object` → plain text
with a strict JSON instruction, parsed by a tolerant extractor. The agent uses native
tool-calling when available, otherwise a JSON action fallback (the response flags
`tool_mode: "json_fallback"`). The agent stays read-only either way. Errors are typed
(auth / rate-limit / server / timeout / malformed); only transient ones are retried.

### Local model quick start (llama.cpp)

The dev machine serves **Qwen4-35B-A3B** via the gpu-services compose (port 8005)
— it won a head-to-head vs Qwen3.8-Turbo (see
[docs/reports/llm-qwen4-vs-qwen38.md](docs/reports/llm-qwen4-vs-qwen38.md):
p50 latency −57 %, p95 −66 %, better extraction yield at equal tool-call
reliability). Any OpenAI-compatible server works the same way:

```bash
# --jinja enables the model's chat template; tool-calling needs a tool-capable one
llama-server -m <model.gguf> --port 8005 -c 8192 --jinja

# .env
LLM_BASE_URL=http://host.docker.internal:8005/v1
LLM_API_KEY=local
LLM_MODEL=<model-name-served-on-8005>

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

### Crawl plan: work the whole domain, politely (R6A)

An entry page alone rarely carries the full supplier picture. After a successful
crawl (`job_crawl`, HTTP 200, ≥1000 chars) the worker runs a bounded **crawl plan**
for that domain (`backend/app/workers/crawl_plan.py`):

1. **Sitemap discovery** — `robots.txt` → sitemap (indexes recursed, ≤5 child
   sitemaps), URLs filtered to the same host, non-document (no PDF/ZIP), scored
   by priority regexes (contacts/filial/catalog/price/about/delivery first).
2. **Pagination** — `?page=N` / Bitrix `?PAGEN_N=M` links found on the entry page
   are extended by a small lookahead and appended to the plan.
3. **Polite fetch** — per-domain concurrency semaphore (`CRAWL_DOMAIN_CONCURRENCY=4`),
   random jitter (`CRAWL_DOMAIN_JITTER_MS=200`), per-page timeout
   (`CRAWL_PAGE_TIMEOUT_SECONDS=20`), hard budgets: `CRAWL_MAX_PAGES_PER_DOMAIN=10`
   per plan and `CRAWL_PAGE_BUDGET=50` pages per discovery run (shared across
   plans of the same run).
4. **Batch extraction** — up to `EXTRACTION_BATCH_SIZE=5` pages per LLM call
   (pages interleaved in one prompt, each record echoes its `url` so results are
   matched back); a failed batch falls back to per-page extraction, and a failed
   page is skipped, never fatal to the run.
5. **Merge** — deep-page extractions upsert into the same supplier card the
   enrich chain produces (same-domain dedup applies), and the plan's counters
   (`crawl_pages_fetched`, `crawl_batches`, `crawl_batch_fallbacks`,
   `crawl_extractions`) merge into the run's `stats` blob.

A longer-term **subagent crawler** (iterative, LLM-planned, browser fallback) is
recorded as a ticket in [docs/tickets/r6b-subagent-crawler.md](docs/tickets/r6b-subagent-crawler.md)
— deliberately not implemented yet.

### Data model (v2 additions)

| Table / column | Purpose |
|---|---|
| `suppliers.locations` (JSONB) | list of offices/warehouses (`{kind, city, address, ...}`); the card renders one card with N location tabs |
| `supplier_contacts.role` | free-text role per contact (продажи, снабжение, директор…); counted in `contacts_with_role` stats |
| `supplier_offers` | manual price offers (manager-entered) on a supplier; append-only |
| `supplier_offer_history` | every offer create/update/revert recorded as an immutable row; revert copies the prior state forward (never deletes) |
| `users.role` | `user` \| `manager`; only managers may create/edit offers (`403` otherwise) |
| `user_llm_configs` | per-user BYO LLM endpoint (`base_url`, `model`, `api_key_enc` Fernet ciphertext, `monthly_token_budget`, `key_last4`); the raw key is never returned by any API |
| `discovery_runs.stats` | extended with `crawl_pages_fetched/crawl_batches/crawl_batch_fallbacks/crawl_extractions` and `contacts_with_role`, `suppliers_multi_category`, `suppliers_with_multiple_locations`, `unmapped_categories` |

### Manual offers & freshness

`POST /suppliers/{id}/offers` (manager only) adds a price offer; `PATCH` edits;
`POST /suppliers/{id}/offers/{offer_id}/revert` restores the previous state as a
**new** history entry. `GET /suppliers/{id}/offers` returns the offers plus their
history. Freshness: an offer (or crawled price) newer than
`OFFER_FRESHNESS_DAYS_WARN=30` days shows *fresh*; 30–90 days shows a *warn* badge;
older than `OFFER_FRESHNESS_DAYS_STALE=90` shows *stale* — never hidden, just
labelled.

### Bring your own LLM key

In the account page a user can store their own endpoint+key (`PUT /api/account/llm-config`,
needs `BYO_LLM_ENABLED=true` and `USER_SECRETS_KEY` — a Fernet key; see
`.env.example`). Rules:

- The key is encrypted at rest (Fernet) and **never returned** by any API —
  responses carry `key_last4` only.
- **User-owned discovery runs** (started by that user) resolve the LLM client to
  the user's config for the **whole pipeline**: classifier, extraction, crawl-plan
  extraction, rationale and the agent. Scheduled crawls always use the system key.
- **Monthly budget**: when the user's token spend this calendar month exceeds
  `monthly_token_budget`, pipeline stages fail loudly (`byo_budget_exceeded`), the
  agent falls back to the system key and surfaces a warning to the user.
- Without `USER_SECRETS_KEY` the feature is disabled (403) and the stack runs
  purely on the system key.

The UI shows the warning: «Ваш ключ используется для всех стадий (discovery,
enrichment, rationale, agent). Лимиты и стоимость — на вас.»

### Model comparison (Qwen4-35B vs Qwen3.8-Turbo)

Head-to-head on the dev machine — 8 fixed queries (incl. the agent consent flow
with `LLM_SUPPORTS_TOOLS=false`), native tool success, propose correctness,
latency percentiles, tokens, 429s, filter quality:
[docs/reports/llm-qwen4-vs-qwen38.md](docs/reports/llm-qwen4-vs-qwen38.md),
raw runs in `docs/reports/data/`, reproducible harness
`scripts/llm_compare.py`. Result: qwen4 is ~2x faster (p50 0.44 s vs 1.02 s)
with equal reliability and better extraction yield → it is the default local
model (port 8005); qwen3.8-turbo stays as the known-good fallback profile.

### Qwen4 call configuration (thinking, grammars)

Batch extraction was failing on qwen4 because the model spent its thinking
channel (≈2.5k tokens) before the JSON and truncated at `max_tokens`. The
config matrix (`scripts/qwen4_matrix.py`, raw data + write-up in
[docs/reports/qwen4-config-matrix.md](docs/reports/qwen4-config-matrix.md))
fixed it: `LLM_ENABLE_THINKING=false` for extraction (2.2x fewer output
tokens, 2.8x faster, strict JSON 6/6), `LLM_ENABLE_THINKING_AGENT=true`
(the agent is the one workload where thinking earns its tokens — only
thinking-on scored 3/3 on the consent flow). Extraction uses real
grammar-constrained JSON Schemas with `maxItems` array caps (contact-directory
pages otherwise transcribe every contact and blow any token ceiling).
Quality counters `malformed_json` / `tool_call_schema_failures` now land in
`discovery_runs.stats`. Verified live: a discovery run with 8/8 batch calls
parsed, `malformed_json=0` everywhere, zero per-page fallbacks.

### Subagent crawler (R6B, experimental)

Beyond the R6A heuristic crawl plan, an optional **subagent crawler** works a
supplier domain with an LLM planner loop: each iteration the planner sees URL
slugs of unseen candidate pages plus one-line digests of what it already
fetched, and picks the next pages worth fetching (contacts, catalog, prices);
pages yielding too little text are re-rendered through Camoufox. It runs in
its own arq job with its own budgets (`SUBAGENT_MAX_ITERATIONS`,
`SUBAGENT_PAGE_BUDGET`, wall clock) so a pathological site cannot stall
enrichment. Off by default — R6A stays the production path until the
benchmark in [docs/tickets/r6b-subagent-crawler.md](docs/tickets/r6b-subagent-crawler.md)
passes; flip `ENABLE_SUBAGENT_CRAWL=true` to trial it (`subagent_*` keys
appear in run stats).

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

### Agent resilience (R10)

Any LLM/parse/transport failure on `/agent/ask` degrades to the unified contract
with **HTTP 200** instead of a 500: `action="search"`, `result={"items":[]}`,
a user-facing Russian rationale ("Не удалось обработать запрос…" / "Модель не
ответила вовремя…"), and `tools_unavailable_reason` set to the exception CLASS
name (raw messages never reach the client; the full traceback is logged at
ERROR with a per-request correlation id, plus log-only
`agent_errors_total{reason}` counters). The whole path is bounded by
`AGENT_LLM_TIMEOUT_SECONDS` (default 120). `chat_json(strict=True)` on the
agent path retries malformed model output once with a harsher "ONLY JSON"
reminder, then raises a typed `LLMOutputError` that the agent catches. A
broken BYO LLM config falls back to the system key for agent calls only —
discovery/enrichment keep failing loudly. `DiscoveryRateLimited` still maps to
429 (consent contract). The Ask page renders a Retry button next to any error.

### Discovery diagnosis & yield for narrow/local queries (R11)

- **Taxonomy**: `data/categories.csv` is compose-mounted into api/worker and
  re-seeded on boot (idempotent upsert refreshing synonyms).
- **Diagnosis**: every run records `stats.diagnosis` — per-round funnel
  (`serp_urls`, `junk_prefiltered`, `fetch_failed`, `classifier_rejected`,
  `llm_unparseable`, accepted counts, relaxed-retry counts) plus a
  `classifier_rejected_confidence_histogram`.
- **Relaxed retry**: when a batch's candidates are ALL rejected, they are
  re-classified once and accepted on `is_supplier_page OR confidence >=
  DISCOVER_CLASSIFIER_MIN_CONFIDENCE` (default 0.3);
  `stats.classifier_relaxed_retry=true` records it.
- **City → region**: a query naming a city but no region ("карамель Орша") is
  expanded with the region before SERP queries (static RU/BY/KZ map in
  `app/core/geo.py`); `stats.region_expanded_from_city` records it.
- **UI**: the Discover page shows a neutral zero-result message plus a
  collapsible "почему" block fed from `stats.diagnosis` (counts only).

### Agent history: folders, sessions, DnD sidebar (R8)

`agent_folders` / `agent_sessions` / `agent_messages` persist conversations
(alembic `e8b3c5d7f9a1`). `POST /agent/ask` accepts `session_id` (when absent a
session is created automatically; title = first query). Assistant rows store
the unified contract verbatim plus a compact `result_ref` pointer. CRUD:
`GET/POST/PATCH/DELETE /agent/folders`, `…/agent/sessions`,
`GET /agent/sessions/{id}/messages`, `…/reorder`, `…/move` — ownership from the
JWT everywhere (cross-user = 403). Deleting a folder **reparents** its sessions
to root (never cascade-deletes history); deleting a session cascades its
messages. The Ask page has a left sidebar: folder tree, drag-and-drop to
reorder sessions and move them between folders, inline rename, delete with
confirm, and a persisted-history renderer (no raw JSON).

### Manager card editing with revisions (R9)

`supplier_card_history` (alembic `b7e1d3f5a9c2`) is an append-only audit
trail with whole-card snapshots (fields + categories + contacts + locations).
Manager-only writes (`require_manager`), public reads:

- `PATCH /suppliers/{id}` — partial; `normalized_name` is auto-derived from
  `name`; `category_ids` replaces the set (names or ids accepted).
- `POST /suppliers/{id}/revert` `{history_id}` — restores a prior snapshot as
  a NEW history row (history is never mutated).
- `GET /suppliers/{id}/history` — newest first, with attribution.
- Nested `POST/PATCH/DELETE /suppliers/{id}/contacts` and `…/locations`
  (single-primary invariant; the primary location mirrors onto region/city).

Dedup safety: a name/website edit colliding with another supplier returns 409
with the conflicting id; `merge: true` performs the merge (children reassigned,
a merge history row written on BOTH cards, duplicate row deleted).
`supplier_card_edits_total{field}` is logged per write. The UI adds an Edit
button on the card for managers: scalar form, category chips, contact/location
table editors, and a history tab with per-entry Revert.

### Markdown everywhere free text is shown (R12)

All LLM-originated free text — agent rationale/answers, supplier `description`,
offer `notes` — renders through a shared `MarkdownText` component
(`react-markdown` + `remark-gfm` + `rehype-sanitize`): headings, lists,
emphasis, links, fenced code and GFM tables only. The sanitize schema strips
raw HTML, images, `javascript:` hrefs and every attribute but link metadata
(links get `rel="noopener noreferrer"` + `target="_blank"` for http(s)).
Unit tests (`frontend/src/components/MarkdownText.test.tsx`) pin the policy:
`<script>` and `<img onerror>` die, tables/links render, plain text survives
unchanged.

### Email verification via Mailtrap (R16)

Registration requires a confirmed mailbox (config-driven, no provider lock-in):

- `POST /auth/register` → `202 {"verification_required": true}` — **no access
  token**; a single-use token (only its SHA-256 hash stored) goes out by SMTP
  with a `{FRONTEND_URL}/verify-email?token=…` link. `EMAIL_VERIFICATION_REQUIRED=false`
  restores the legacy `201 + access_token` behavior.
- `POST /auth/verify-email {token}` → marks verified, clears the token, returns
  an access token. Expired (`EMAIL_VERIFICATION_TTL_SECONDS`, default 24h) or
  already-used tokens → 400. Unverified login → `403 email_not_verified` (the
  UI shows the "check your email" screen with a Resend button).
- `POST /auth/resend-verification` — 3/hour per email (429 beyond that), 202
  for unknown/already-verified addresses without leaking which.
- SMTP failures never block registration (logged, resend covers them).

Config: `SMTP_HOST/PORT/USER/PASSWORD/FROM/TLS`, `EMAIL_VERIFICATION_*`,
`FRONTEND_URL`. Mailtrap sandbox: `SMTP_HOST=smtp.mailtrap.io`, `SMTP_PORT=2525`,
`SMTP_TLS=true`. Ops-promoted accounts (`python -m app.scripts.promote <email>
[manager|admin]`) bypass verification.

### Targeted deep enrich per supplier (R13)

The agent tool `enrich_supplier(supplier_id, fields, confirmed)` re-crawls ONE
supplier's own site on an explicit user request only ("уточни контакты у …"):

- seeds = website + source_url + `ENRICH_SECOND_HOP_PATHS`; same-domain links
  found on fetched pages are ranked by the cheap LLM and the top
  `DEEP_ENRICH_LLM_LINKS` are followed (this escapes sites whose contacts sit
  under non-standard URLs); depth is `DEEP_ENRICH_MAX_DEPTH` **server-clamped
  ≤ 2**, budget `DEEP_ENRICH_MAX_PAGES` (default 8).
- merge reuses the discovery pipeline (`upsert_supplier_from_extraction`):
  non-destructive, richer value wins, contacts dedupe on (type, value),
  locations/categories union, unmapped categories kept on
  `meta.unmapped_categories`. Anything useful found along the way is kept.
- one `supplier_card_history` row with `source="deep_enrich"`,
  `initiator="agent"` (the UI shows a provenance badge).
- cooldowns: per supplier `DEEP_ENRICH_COOLDOWN_SECONDS` (1800) and per user
  `DEEP_ENRICH_USER_COOLDOWN_SECONDS` (600) → HTTP 429 `retry_after_seconds`.
- stats land in the `app_counters` table: `deep_enrich_runs`,
  `deep_enrich_pages_fetched`, `deep_enrich_fields_added`,
  `deep_enrich_llm_links_followed`, `deep_enrich_success`.
- `AGENT_DEEP_ENRICH_AUTO` (default **false**, admin-toggleable) runs ONE
  bounded enrich (depth 1, 5 pages) for the top supplier with empty contacts
  after a search answer. Trade-off: answers can take ~30s longer and spend
  extra extraction tokens; same cooldowns apply.

### Entity links + side panel in chat (R14)

The unified contract now carries `result_refs: [{kind, id, label}]` (ids match
`result`; suppliers and discovery runs; both tool modes + the error contract).
The Ask page renders them as chips under the answer; clicking opens a
Claude-style right-hand drawer with a compact supplier card or live discovery
run status (existing endpoints only). The drawer is URL-aware:
`/ask?panel=supplier:<id>` is shareable and survives reload; on mobile it is a
full-screen sheet and the chat stays mounted underneath.

### Admin panel (R15)

`/admin` (role `admin`; managers/buyers get 403 on every `/admin/*` endpoint):

- **Users** — list (email, role, verified, created, last login, active), role
  change (buyer/manager/admin), password reset via email (R16 SMTP,
  `/reset-password?token=…`), activate/deactivate (deactivated login →
  `403 account_disabled`). No hard delete in v1; an admin cannot demote or
  deactivate themselves.
- **Discovery runs** — status-filterable table with phase/heartbeat (R18),
  token spend and duration; **re-run** creates a new run attributed to the
  admin; **cancel** arms the R18 cancel token (202; the worker stops at the
  next checkpoint).
- **Backups** — one line: newest dump filename, timestamp, size, sha256 status.
- **Runtime settings** — the whitelisted knob list (type + range validated
  server-side; violations → 422) stored in `runtime_settings` with a full
  `runtime_settings_history` audit (key, old, new, who, when). Values take
  effect LIVE in every process (api/worker/scheduler refresh the settings
  singleton at job/tick start), e.g. changing
  `DISCOVER_CLASSIFIER_MIN_CONFIDENCE` 0.3→0.4 is visible in the next run's
  log line.

### Buyer discovery requests (R17)

Buyers never start discovery directly:

- `POST /discover` as a buyer → `403` (managers/admins keep direct start).
- The agent's `propose_discovery` for a buyer creates a `discovery_requests`
  row (status `pending`) instead of the manager confirm loop; the answer says
  the request was sent to a manager. `start_discovery` refuses for buyers at
  the tool layer; `get_discovery_status` is read-only and scoped to the
  buyer's own runs.
- `POST /discover/requests` queues one too — rate-limited per user
  (`DISCOVERY_REQUEST_COOLDOWN_SECONDS`, default 3600 → 429 with
  `retry_after_seconds`; the agent path arms the same key).
- Admin panel → "Запросы на поиск": pending first, **approve** (creates the
  run attributed to the requester, sets `run_id`, status `started`) or
  **reject** with a reason (`review_note`). Buyers track their requests in the
  account page ("Мои запросы") and poll `GET /discover/{run_id}`.

### Run cancellation + observability (R18)

A `RunContext` (contextvar) travels with every discovery/crawl/enrich job.
At every checkpoint — **between discovery rounds, between crawl pages, before
every LLM call** — it publishes `stats.phase` +
`stats.last_heartbeat_at` (atomic `jsonb_set`) and raises when the run's
cancel token exists (`run:cancel:{run_id}` in Redis, TTL = the run's max
lifetime) or the wall-clock deadline is exhausted. In-flight HTTP fetches
finish (best-effort); nothing new starts. On cancel: `status='cancelled'`,
`finished_at`, `stats.cancelled_at_phase`, one log line
(`cancel observed phase=…`). Admin cancel (R15) arms the same token → 202.

The scheduler's stale-run reaper closes Q-018: runs in `pending`/`running`
whose heartbeat (or, if they never heartbeated, `started_at`) is older than
`RUN_STALE_SECONDS` (default 900) become `failed` with
`stats.error='stale_worker'` — a worker dying mid-job no longer strands a run
in `running` forever.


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
  tickets/          # recorded future work (e.g. r6b-subagent-crawler)
  reports/          # experiment reports + raw data (llm-qwen4-vs-qwen38)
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
