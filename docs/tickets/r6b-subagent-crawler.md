# R6B — Subagent crawler (ticket, NOT implemented)

Status: **implemented behind `ENABLE_SUBAGENT_CRAWL` (default off)** —
`backend/app/workers/subagent.py`, isolated arq job `job_subagent_crawl`,
stats keys `subagent_*` (+ shared `crawl_*`), budgets `SUBAGENT_*`.
R6A remains the production path until the benchmark below passes.

## Problem

R6A's crawl plan is a fixed heuristic pipeline inside the enrichment worker:
sitemap → priority pages → pagination lookahead → one batched extraction pass.
That is enough for supplier sites with standard structure, but it has known
ceilings:

- No *iterative* planning: it cannot decide "the price list is behind a
  /opt/ section, fetch 6 more pages there" — page selection is regex-scored,
  not reasoned.
- JS-heavy catalogs (SPA price lists, region pickers) yield empty text to
  plain HTTP fetches; the plan has no browser fallback of its own (only the
  entry page can fall back to Camoufox upstream).
- Budgets are page-count based, not value-based: 50 pages of a news section
  burn the same budget that 5 catalog pages would.

## Proposed shape

A **per-domain subagent crawler**: for each accepted supplier domain, spawn a
bounded agent task that reasons over the site instead of following a fixed
template.

1. **Planner loop.** The subagent sees the entry page text + sitemap URL list
   and proposes the next small batch of URLs to fetch with a one-line reason
   each ("branch contacts for SKU list", "price page"). Fetch → extract →
   re-plan, up to a hard iteration cap.
2. **Browser fallback.** When plain HTTP yields <N chars of text, the
   subagent may request a Camoufox render for that URL (rate-limited, shared
   semaphore with the existing fetcher).
3. **Isolation.** Each subagent runs in its own arq job with its own budget
   (`SUBAGENT_MAX_ITERATIONS`, `SUBAGENT_PAGE_BUDGET`, wall-clock cap), so a
   pathological site cannot stall the enrichment queue the way an in-worker
   loop could.
4. **Same contract as R6A.** Emits the same extraction records and stats keys
   (`crawl_*` plus new `subagent_*`), upserts via
   `upsert_supplier_from_extraction`, merges into run stats — so ranking, UI
   and tests downstream do not change.
5. **Cost guard.** Subagent runs on user-owned discovery runs consume the
   user's BYO budget through the same `resolve_client(task="extraction")`
   path; scheduled crawls use the system key (R4 rules unchanged).

## Acceptance criteria (sketch)

- On a fixed benchmark set of ~10 hard supplier sites (JS catalogs, 100+
  page catalogs, multi-branch sites), subagent crawler finds ≥2x more
  supplier data fields than R6A's plan at ≤2x the LLM token cost.
- Per-domain wall-clock and page budgets are enforced (test with a
  pathological fixture domain).
- Feature-flagged (`ENABLE_SUBAGENT_CRAWL`, default off); R6A remains the
  default path until the benchmark passes.

## Open questions

- One shared Camoufox instance vs per-subagent browser contexts?
- Should the planner see ranked search snippets (query relevance) to
  prioritize catalog vs contacts pages?
- Token accounting granularity: per-iteration usage rollups into run stats.

## Non-goals

- No change to search/ranking or supplier schema.
- No scheduling changes; entry point stays `job_crawl` after the enrich chain.
