# Requirements v2 — implementation report

Round: 2026-12-07…08 · branch `master` · sections in the briefed order
R2 → R7 → R1 → R3 → R5 → R4 → R6A → R6B (R6B recorded, not implemented).
Every section was live-verified against the running compose stack before the
next one started; per-section tests added; full suite green at round end
(**111 passed**, scratch DB `shelfsense_test`).

Commits of this round:

| Commit | Section |
|---|---|
| `377a3d7` | feat(r2): multi-category extraction with synonym mapping + unmapped tracking |
| `e70874b` | fix(r2): lock discovery run row during enrich stats merge |
| `409defc` | feat(r7): contacts are a team with roles |
| `1a9177d` | feat(r1): supplier locations — one card, N location tabs |
| `9a2907d` | fix(r1): extract from cleaned page text; region search matches branch cities |
| `ef62dbe` | feat(r3): manual offers, append-only history, revert, manager role, freshness |
| `54a1e6e` | feat(r4): BYO LLM key — Fernet at rest, resolver, budget guard |
| `dc3a293` | feat(r5): qwen4-35b vs qwen3.8-turbo comparative run + report |
| `4c8712a` | feat(r6a): per-domain crawl plan |
| `d5b584a` | fix(q-011): commit source before enqueueing crawl (found by R6A live run) |

---

## R2 — multi-category extraction

**What.** Extraction no longer assumes one category per supplier: synonym
mapping onto the curated taxonomy, `unmapped_categories` recorded in supplier
meta + run stats, and the cardinal rule — a partial category match **never
filters a supplier out, it only ranks** (search/feed scoring, not WHERE).

**Files.** `backend/app/ai/prompts.py` (schema/prompt), `backend/app/workers/pipeline.py`
(`upsert_supplier_from_extraction`, category counts), `backend/app/api/routers/suppliers.py`
(ranking), tests `test_multi_category.py`.

**Verified.** Unit tests + live run with a multi-category supplier (7 categories,
2+ mapped, unmapped list recorded in `stats.unmapped_categories`).

## R7 — contacts with roles

**What.** Contact records carry a free-text `role` (продажи / снабжение /
директор…), extraction schema asks for it, supplier card renders role badges,
`contacts_with_role` counted in run stats.

**Files.** prompts, `pipeline.py` (`count_role_contacts`), frontend `SupplierCard`,
i18n; test `test_contacts_roles.py`.

**Verified.** Live: bkstrim.by card shows a contact with role=продажи;
`stats.contacts_with_role` increments.

## R1 — supplier locations

**What.** One supplier card with N location tabs (HQ/filials from footer and
contacts pages), `suppliers.locations` JSONB. Dedup tie-break: same domain +
normalized brand merges; different legal entities never over-merge.

**Files.** `pipeline.py` (`count_supplier_locations`, dedup keys), frontend
location tabs; `9a2907d` fixed extraction to use cleaned page text (10-branch
footer of yugopt.com was invisible in raw HTML head) and region search to match
branch cities.

**Verified.** Live: yugopt.com → 8 locations on one card with tabs.

## R3 — manual offers, manager role, freshness

**What.** `supplier_offers` + append-only `supplier_offer_history`; create/
update/revert (`revert` copies the prior state forward as a NEW history entry);
only `role=manager` users may write (403 otherwise); freshness badges on
prices: fresh / warn (30–90 d, `OFFER_FRESHNESS_DAYS_WARN=30`) / stale
(>90 d, `OFFER_FRESHNESS_DAYS_STALE=90`) — old prices are labelled, never hidden.

**Files.** migration `0f3c2d1e…`, models, `routers/offers.py`, frontend offer
panel + freshness badges, i18n.

**Verified.** Live: manager creates offer → edits → reverts; history shows all
three states; non-manager gets 403.

## R5 — qwen4-35b vs qwen3.8-turbo

**What.** Comparative run on the dev machine, same llama.cpp image, 8 fixed
queries (native tools, consent flow with `LLM_SUPPORTS_TOOLS=false`, propose
correctness, latency p50/p95, tokens, 429s, filter quality). Harness
`scripts/llm_compare.py`, raw artifacts `docs/reports/data/*.json`, full write-up
`docs/reports/llm-qwen4-vs-qwen38.md`.

**Result.** qwen4-35b: p50 0.44 s vs 1.02 s (−57 %), p95 1.31 s vs 3.82 s
(−66 %), equal native-tool success (0.8/0.8), equal guardrail behavior, better
extraction yield. **Decision: applied — the stack now runs qwen4 on :8005**
(`LLM_BASE_URL=http://host.docker.internal:8005/v1`,
`LLM_MODEL=Qwen4-35B-A3B`); qwen3.8-turbo stays the fallback profile.

**Reproduce.** See the report's "Reproduce" section (gpu-services compose
profiles `qwen4-35b` / `qwen3-8`, `uv run python scripts/llm_compare.py …`).

## R4 — bring-your-own LLM key

**What.** `user_llm_configs` (Fernet-encrypted `api_key_enc` via
`USER_SECRETS_KEY`, `key_last4` only in API responses — raw key never
returned). Resolver (`app/ai/resolver.py::resolve_client(task=…)`):
user-owned discovery runs use the user key for the **whole pipeline**
(classifier, extraction, crawl-plan extraction, rationale, agent);
scheduled crawls always use the system key; budget exceeded → pipeline
stages fail loudly (`byo_budget_exceeded`), agent falls back to system key
with a warning; feature disabled (403) when `USER_SECRETS_KEY` unset.

**Files.** migration `d1f4a7b8c9e2`, `resolver.py`, `routers/account.py`,
worker wiring in `discovery.py`/`tasks.py`, frontend account page with the
warning «Ваш ключ используется для всех стадий (discovery, enrichment,
rationale, agent). Лимиты и стоимость — на вас.», `.env.example`.

**Verified.** 8 tests (`test_byo_llm.py`) + live: PUT returns last4 only, DB
holds Fernet ciphertext only, empty-key PUT keeps stored key, DELETE works,
month token usage returned.

## R6A — per-domain crawl plan

**What.** After a successful entry crawl, `job_crawl` runs a polite plan for
the whole domain (`app/workers/crawl_plan.py`): robots.txt/sitemap discovery
(one index level), pagination lookahead (`?page=N`, Bitrix `PAGEN_N`),
priority scoring (contacts/filial/catalog/price/about first, junk never),
per-domain concurrency `CRAWL_DOMAIN_CONCURRENCY=4`, jitter
`CRAWL_DOMAIN_JITTER_MS=200`, page timeout 20 s, budgets
`CRAWL_MAX_PAGES_PER_DOMAIN=10` per plan / `CRAWL_PAGE_BUDGET=50` per run,
batch extraction `EXTRACTION_BATCH_SIZE=5` with per-page fallback. Deep-page
extractions upsert into the same supplier card (`meta.crawl_plan=true`);
stats keys `crawl_pages_fetched / crawl_batches / crawl_batch_fallbacks /
crawl_extractions` merge into run stats.

**Tests.** `backend/tests/test_crawl_plan.py` (9): sitemap/index, candidate
filtering, pagination lookahead, budget/concurrency/timeout, batch chunking +
hints, per-page fallback, run-stats merge, run-budget exhaustion.

**Verified live (qwen4, run 6f1d4bb5, «мука оптом»/Воронеж, BYO user):**

```
crawl-plan[6f1d4bb5]: stage=plan domain=bkstrim.by sitemap_urls=0 planned=10
crawl-plan: batch extraction unusable mode=json_object err=malformed…
crawl-plan[6f1d4bb5]: stage=done domain=bkstrim.by fetched=10 batches=2
                      fallbacks=10 extractions=9
```

Confirmed on a second live run after the Q-011 fix (run e7e774a3,
«сахар оптом»/Гомель): **three domains planned in parallel** (sahartorg.by
even found 38 sitemap URLs), all three finished and merged:

```
stage=done domain=sahartorg.by fetched=10 batches=2 fallbacks=8  extractions=9
stage=done domain=sahar.by     fetched=10 batches=2 fallbacks=10 extractions=8
stage=done domain=bkstrim.by   fetched=10 batches=2 fallbacks=10 extractions=8
-- run stats: crawl_pages_fetched=30 crawl_batches=6
--            crawl_batch_fallbacks=28 crawl_extractions=25
--            suppliers_full=1 suppliers_partial=2
-- suppliers with meta.crawl_plan=true: ООО «БК СТРИМ» (0.75),
--   ОАО «Жабинковский сахарный завод» (0.62), ОАО «Сахарторг» (0.88)
```

```sql
SELECT stats->>'crawl_pages_fetched', stats->>'crawl_batches',
       stats->>'crawl_batch_fallbacks', stats->>'crawl_extractions'
FROM discovery_runs WHERE id='6f1d4bb5-…';   -- 10 | 2 | 10 | 9
SELECT name, meta->>'crawl_plan' FROM suppliers
WHERE created_at > '2026-12-08 12:31';       -- ООО «БК СТРИМ» | true
```

Both batch calls came back malformed (qwen4 struggles with the 5-page batch
prompt) and **all 10 pages were recovered by the per-page fallback** — the
degradation path works as designed.

### Q-011 — FK race found by the live run

The uladar.by crawl job was picked up **9 ms** after enqueue and died on
`crawl_jobs_source_id_fkey`: `register_discovered_source` flushes but the
commit landed after the enqueue; arq does not retry failed jobs, so the source
was silently never crawled by that run. Fixed in `d5b584a` (commit before
enqueue), regression test
`test_discovery_stats.py::test_crawl_enqueue_after_source_commit`
(fresh-session visibility at enqueue time). Ledger: `open → fix-proposed`. Re-verified live: run e7e774a3 accepted three
sources with zero FK violations (previously the first source died ~100 % of
the time when arq picked the job up within ~10 ms); its discovery-chain enrich
stats (`suppliers_full/partial`) merged for the first time.

## R6B — subagent crawler

Ticket: `docs/tickets/r6b-subagent-crawler.md`. **Implemented after the v2
round closed** (2026-12-08): `backend/app/workers/subagent.py` + isolated arq
job `job_subagent_crawl`, feature-flag `ENABLE_SUBAGENT_CRAWL` (default off —
R6A stays the production path until the ticket's benchmark passes). Live
verified on run 1284bc07 (7 domains: 18 planner iterations, 87 pages, 12
Camoufox renders for JS-heavy sites, 65 extractions, `subagent_*` stats
merged; `malformed_json=0`). Details in the round report
`docs/reports/qwen4-config-matrix.md` era commits.

---

## Weaknesses (honest)

1. **Batch extraction on qwen4 is unreliable at batch size 5** — both live
   batch calls returned malformed JSON and fell back to per-page calls. That
   doubles LLM calls and tokens exactly where the batch was supposed to save
   them. Next lever: smaller batch size, or a stricter batch prompt/retry.
2. **Run stats lose enrich counters for sources crawled outside the run.** A
   source whose discovery-crawl died (Q-011) was later crawled by the
   scheduler without `run_id` — its supplier data landed, but the run's
   `suppliers_partial/full` etc. did not. Q-011 removes the main cause; the
   scheduler-crawl-by-design case remains (a re-run attributing to no run).
3. **Crawl-plan budget is per-run politeness, not correctness** — concurrent
   domain plans can slightly overshoot `CRAWL_PAGE_BUDGET` (documented in the
   module docstring, not lock-protected).
4. **R5's comparison is single-run per behavioral case** (~20 latency samples
   per model); consent-flow step 1 is non-deterministic across runs on
   qwen3.8. Details in the R5 report's weaknesses.
5. **Live verification ran on one region/query per section** — a handful of
   Belarusian supplier sites; RU/KZ coverage of the crawl plan (Bitrix
   pagination variants, sitemap shapes) is inferred from patterns, not
   sampled.
6. **Committed code still trips repo-wide `ruff check`** (grandfathered
   B008/E741 in old files); the gate is per-file for new code only.
7. **No automated e2e test for the crawl plan against a live site** — the
   9 tests use fakes; the live evidence above is manual.
