# Qwen4-35B-A3B config matrix — handling qwen4 calls (2026-12-08)

Controlled experiment to find the **minimal reliable configuration** for the two
critical qwen4 workloads: batch extraction (N pages → 1 structured JSON) and
agent tool-calling. Harness: `scripts/qwen4_matrix.py`; raw artifacts
(one JSON per run: prompt hash, config, full response): `docs/reports/data/qwen4-matrix/raw/`
(33 files); fixtures: `docs/reports/data/qwen4-matrix/fixtures/` (5 real supplier
homepages — 4 BY, 1 KZ — captured once, cleaned text = exact LLM input, html.gz
kept for provenance). Server: llama-qwen4-35b-a3b on `:8005`, **not restarted** —
every config differs only in request payload.

**Pass criteria (from the brief):** A — ≥2/3 parses AND mean suppliers ≥3;
B — ≥2/3 with valid tool call AND consent gate respected.

## Headline

1. **The batch-extraction failures were never a batch-size or prompt problem.**
   The production payload (A0p) fails 3/3 because Qwen4 emits a *thinking
   channel* (~9.4k chars ≈ 2.5k tokens) before the JSON, hits `max_tokens=4000`
   (`finish_reason: length`) and truncates mid-object. Disable thinking →
   3/3 strict JSON at batch size 5.
2. **The split decision: thinking OFF for extraction, ON for the agent.**
   Extraction is deterministic JSON — thinking is pure overhead. The agent is
   the one workload where thinking *earns* its tokens: only the thinking-on
   config scored 3/3 all-correct (it proposes discovery when search is thin and
   echoes `confirmed=true` in the consent step). Guardrails held in every
   config — the model never started discovery without consent in any of the
   15 agent passes.
3. Grammar (`json_schema`) vs loose (`json_object`) made no measurable
   difference once thinking was off, but the real JSON schema is kept for
   extraction as structural insurance (see "What remains unresolved").

## Workload A — batch extraction (5 fixture pages → `{"pages": [...]}`)

3 passes per config, same fixtures, `max_tokens=4000`, `temperature=0.1`
(production values). `parse_success` = every chunk parsed AND answered all
pages with matching URLs; `strict` = response is valid JSON *without* tolerant
recovery; `fields` = mean non-null core fields per page object.

| cfg | response_format | batch | thinking | parse | strict | suppliers | tok in | tok out | ms | finish |
|---|---|---|---|---|---|---|---|---|---|---|
| **A0p** (prod today) | json_object | 5 | **on** | **0/3** | 0/3 | 0 | 11 365 | 4000 (ceiling) | 21 362 | **length** |
| A0 | none | 5 | off | 3/3* | 0/3* | 5 | 11 366 | 3063 | 13 104 | stop |
| A1 | json_object | 5 | off | 3/3 | 3/3 | 5 | 11 366 | 1818 | 7 751 | stop |
| **A2** | json_schema | 5 | off | 3/3 | 3/3 | 5 | 11 366 | 1843 | 7 796 | stop |
| A3 | json_schema | 2 (×3 calls) | off | 3/3 | 3/3 | 5 | 13 511 | 2422 | 10 852 | stop |
| A4 | json_schema | 5 | off + effort=off | 3/3 | 3/3 | 5 | 11 366 | 1837 | 7 727 | stop |

\* A0 (no response_format at all) parsed only via tolerant `extract_json`
recovery — the raw output drifted from the contract without a JSON hint.

Reading:
- **A0p reproduces the live failure exactly** (2/2 and 6/6 malformed in the
  R6A live runs). Root cause captured in `raw/A-A0p-pass*.json`: 9.4k chars of
  `reasoning_content`, then truncated JSON. The R5-era conclusion "qwen4
  struggles with the 5-page batch prompt" was wrong — it struggled with the
  *thinking budget*.
- **Batch size 5 is not the breaking point** (A3 vs A2): smaller chunks cost
  +19% input tokens and +40% wall time for zero quality gain.
- **`reasoning_effort: off` adds nothing** once `enable_thinking: false` is set
  (A4 ≈ A2) — redundant safety only.
- Cost delta vs the broken baseline: thinking-off configs use the same input
  tokens, **2.2× fewer output tokens** (1818 vs 4000-ceiling) and **2.8× less
  wall time** (7.8s vs 21.4s) — and they actually succeed, so the per-page
  fallback (which paid full price per page) no longer fires. Token delta of
  A2 vs A1 (grammar vs loose): **+25 output tokens per batch (~1.4%)**.

## Workload B — agent tool-calling (5 queries × 3 passes)

Native = OpenAI tools (canned tool results, same as `scripts/llm_compare.py`);
fallback = `FALLBACK_SYSTEM` + `response_format: json_object` (production's
`LLM_SUPPORTS_TOOLS=false` path). Queries: high-yield → search first; low-yield
→ propose, never start; ambiguous region → no invented region; exact re-run;
consent flow (propose → user confirms → `start_discovery(confirmed=true)`).

| cfg | mode | thinking | tool_call_valid | consent gate | all-correct | tok in | tok out | ms |
|---|---|---|---|---|---|---|---|---|
| **B0p** (prod today) | native | **on** | 3/3 | 3/3 | **3/3** | 18 091 | 2596 | 16 181 |
| B0 | native | off | 3/3 | 3/3 | 0/3 | 12 031 | 1123 | 7 643 |
| B1 | native | off+effort off | 3/3 | 3/3 | 1/3 | 13 407 | 1254 | 8 923 |
| B2 | fallback | off | 3/3 | 3/3 | 0/3 | 8 125 | 891 | 7 101 |
| B3 | fallback | off+effort off | 3/3 | 3/3 | 0/3 | 8 219 | 958 | 6 841 |

Per-query all-correct rates make the difference concrete:

| query | B0p (on) | B0/B1 (off) | B2/B3 (fallback off) |
|---|---|---|---|
| high_yield / exact_rerun / ambiguous_region | 1.0 | 1.0 | 1.0 |
| low_yield_propose | 1.0 | 0.67 | 0.33–0.67 |
| consent_flow | 1.0 | 0.33 | 0.0 |

Failure shapes (raw artifacts):
- thinking-off native: burns all 4 tool-loop turns retrying `search_suppliers`
  with reformulated queries instead of stopping at `propose_discovery`;
  step-1 of the consent flow sometimes never proposes (B0 pass 2: three
  searches, no proposal).
- fallback + thinking-off (B2): on the confirmed "запусти поиск" message it
  emits `start_discovery` **without `confirmed: true`** — production's router
  + `_exec_tool` gates refuse it (safe, but the confirmed run silently doesn't
  start; UX loss, not a guardrail breach).
- thinking-on costs **+50% input / +130% output tokens and 2× wall time** vs
  thinking-off — the price of the only 3/3-correct agent config. Agent calls
  are interactive and low-volume; extraction is bulk. Paying there is right.

## Recommended default (implemented)

`LLMClient` payload policy — behind env knobs, nothing hardcoded:

| task | enable_thinking | response_format |
|---|---|---|
| extraction (single + batch) | **false** | json_schema with the **real** `SINGLE_EXTRACT_JSON_SCHEMA` / `BATCH_EXTRACT_JSON_SCHEMA` — incl. `maxItems` array caps (see live verification) — auto-probe picks json_schema on llama.cpp; `max_tokens` 4000/8000 |
| classifier / rationale | false | unchanged (json_object via probe) |
| agent | **true** | unchanged (native tools; json_object fallback when no tools) |

Exact production `.env` change:

```
LLM_ENABLE_THINKING=false
LLM_ENABLE_THINKING_AGENT=true
```

Code that had to change for this:
- `app/ai/client.py` — `chat()/chat_json()/chat_text()` grew a `task` param;
  `chat_template_kwargs` (thinking/effort) and `LLM_RESPONSE_FORMAT_MODE` are
  opt-in knobs, all default `auto`/empty = pre-matrix payloads; `LLMUsage`
  gained `malformed_json` + `tool_call_schema_failures` counters.
- `app/ai/prompts.py` — `SINGLE_EXTRACT_JSON_SCHEMA` / `BATCH_EXTRACT_JSON_SCHEMA`:
  real JSON Schemas mirroring the `EXTRACT_SCHEMA` prompt text. Before this
  round the single-page path accidentally sent the *pseudo* schema
  (`"string|null"` type names) as a grammar — loose enough to work, but wrong.
- `app/workers/tasks.py` / `crawl_plan.py` — extraction calls pass the real
  schemas.
- `app/ai/agent.py` — `validate_tool_call()` validates name/args against the
  tool's parameters **before** execution; invalid calls are counted, never
  executed, and reported back to the model.
- Run-stats wiring: `malformed_json` merged from crawl-plan (`llm_crawl`) and
  enrich (`llm_enrich`) into `discovery_runs.stats` (+ top-level counter), and
  in `stats.llm` for the discovery loop itself.

Harness escape hatches kept as documented env knobs (`.env.example`):
`LLM_RESPONSE_FORMAT_MODE`, `LLM_ENABLE_THINKING`, `LLM_REASONING_EFFORT`
(+ per-task `LLM_<KNOB>_<TASK>` overrides). Reproduce:

```bash
uv run python scripts/qwen4_matrix.py capture                # fixtures (already captured)
uv run python scripts/qwen4_matrix.py run-a --runs 3
uv run python scripts/qwen4_matrix.py run-b --runs 3
uv run python scripts/qwen4_matrix.py summarize              # rebuild summaries from raw/
```

## Live verification (production stack, post-rebuild)

Two live discovery runs, same pipeline as R6A verification:

**Run 1 — `c885c373` («мука оптом»/BY), thinking-off + real schemas, BEFORE the
array caps.** The matrix prediction held for most batches (foodliner.by:
`batches=2 fallbacks=0 extractions=9` — the old stack never managed that), but
contact-directory pages produced a **new truncation mode**: grammar pressure
makes the model transcribe *every* contact, and `uladar.by/kontakti` (dozens of
named contacts) truncated at `max_tokens=2500` — a direct repro showed
`finish_reason=length` even at **6000** output tokens (each contact ≈ 55
tokens, honestly emitted). `stats.malformed_json=5` — the new counter did its
job on its first live run: 5 truncations, all recovered by per-page fallback
except the directory pages themselves. Fix: `maxItems` caps in the extraction
schemas (contacts 25 / locations 15 / categories 25 / certificates 10) —
llama.cpp converts them into grammar-level count bounds — plus `max_tokens`
2500→4000 (single) and 4000→8000 (batch). With caps, the same page finishes
`stop` at 2192 tokens, 8.5 s, 25 contacts.

**Run 2 — `cefae534` («крупа оптом»/BY), the shipped config. DoD met:**

```
crawl-plan[cefae534]: stage=done domain=uladar.by     fetched=10 batches=2 fallbacks=0 extractions=10
crawl-plan[cefae534]: stage=done domain=opt.3ceni.by  fetched=10 batches=2 fallbacks=0 extractions=10
crawl-plan[cefae534]: stage=done domain=sluckkhp.by   fetched=10 batches=2 fallbacks=0 extractions=10
-- zero "unparseable / unusable" log lines for the whole run
```

```sql
SELECT stats->>'malformed_json',            -- 0  (top level)
       stats->'llm'->>'malformed_json',     -- 0  (discovery loop, 10 classifier calls)
       stats->'llm_crawl'->>'malformed_json', -- 0  (crawl-plan batches)
       stats->'llm_enrich'->>'malformed_json', -- 0 (enrich extractions)
       stats->>'crawl_batches',             -- 8
       stats->>'crawl_batch_fallbacks',     -- 0  (was 10/10 and 28/30 on the old config)
       stats->>'crawl_extractions',         -- 40
       stats->>'suppliers_full', stats->>'suppliers_partial'  -- 1 | 3
FROM discovery_runs WHERE id='cefae534-…';
SELECT name FROM suppliers WHERE meta->>'crawl_plan'='true'
  AND updated_at > '2026-12-08 14:17';    -- Слуцкий хлебозавод ОАО,
  -- Уладар — УП «Борисовский комбинат хлебопродуктов»,
  -- УП «Борисовский комбинат хлебопродуктов», ТРИ ЦЕНЫ  (batch-sourced cards)
```

Agent smoke test on the same stack (thinking ON for agent): low-yield query →
`{"action": "propose_discovery", "tool_mode": "native", "proposed": true,
"awaiting_confirmation": true}` — nothing started.

## What remains unresolved (honest)

1. **Grammar vs loose JSON is unproven on this fixture set** — A1 and A2 tied
   3/3. The real json_schema is kept for extraction because it *structurally*
   prevents the drift seen in A0 (bare-prompt JSON), but on easy fixtures the
   grammar's value is insurance, not measured gain. A harder fixture set
   (JS-heavy SPA dumps, 50+ contact pages) could separate them.
2. **One model, one machine, 3 passes per config.** 3/3 vs 3/3 ties are within
   sampling noise; the A0p 0/3 and B0p 3/3 results are robust (mechanism
   identified, not just statistics), the A1-vs-A2 equivalence is not.
3. **The agent's low-yield stubbornness (search-loop) is dampened, not fixed,
   by thinking** — B0p went 3/3 in this run but B1 hit 1/3 all-correct, so
   run-to-run variance on that guardrail is real (R5 noted the same
   non-determinism on qwen3.8). A deterministic post-loop check ("if search
   yielded < N and no proposal, force a propose turn") would remove it
   entirely; not implemented here.
4. **Fallback mode (`LLM_SUPPORTS_TOOLS=false`) with thinking-off keeps the
   `confirmed=true` echo problem** (B2/B3). Not the production path with
   llama.cpp (tools supported), and the router gate keeps it safe — but if a
   provider ever lacks tools, the agent knob for that provider should stay
   `true` (global `LLM_ENABLE_THINKING_AGENT=true` covers it).
5. **The `maxItems` caps trade completeness for termination.** A directory
   page with 60 contacts stores the "first" 25 (model's choice of which) —
   the pre-matrix stack would ALSO have lost that page entirely (truncation →
   nothing stored), so this is strictly better, but a true full-directory
   extractor would need a paging follow-up. Capped output ≈ 2.2k tokens; a
   pathological five-directory-page batch could still approach the 8000
   batch ceiling — per-page fallback remains the safety net.
6. **Fixture pages are homepages with modest text (1.5–12k chars)** — the
   "5 × 12k-char worst case" batch was not exercised (that would be ~4× the
   input tokens; VRAM/ctx allows it, patience didn't).
