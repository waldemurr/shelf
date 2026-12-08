# R5 — Qwen4-35B-A3B vs Qwen3.8-27B-Turbo: comparative run

**Date:** 2026-12-08 · **Machine:** dev workstation, 1× RTX (32 607 MiB VRAM) · **Server:** llama.cpp `server-cuda` (image `5729afe0850e`, pulled 2026-12-08) — **both models measured on the same image, same GPU, same harness.**

Harness: `scripts/llm_compare.py` — 8 fixed queries exercising the production agent machinery (`app.ai.agent` SYSTEM/TOOLS/FALLBACK prompts) with canned tool results, so only the LLM varies. Raw JSON:

- `docs/reports/data/qwen38-turbo.json` (endpoint :8006)
- `docs/reports/data/qwen4-35b.json` (endpoint :8011)

## Server settings

| | Qwen3.8-27B-Turbo | Qwen4-35B-A3B |
|---|---|---|
| architecture | dense 27B (MTP draft) | MoE 35B, ~3B active (MTP draft) |
| quant | Q4_K_M | UD-Q4_K_M (2 split files) |
| ctx | 131 072 | 65 536 |
| KV cache | q8_0 + flash-attn | q8_0 + flash-attn |
| GPU layers | 999 (full offload) | 999 (full offload) |
| VRAM measured | 19.7 GiB | 25.9 GiB |
| first-load note | — | first `up` OOM'd while a stale 18 GiB process still held VRAM; retry after it exited loaded cleanly (~23 GiB model buffer + KV + MTP) |

Both served with `--jinja --cont-batching`, reasoning off. The shelfsense embedder (bge-m3, 0.9 GiB) coexists with either model on the 32 GB card; the two LLMs cannot run simultaneously.

## Headline metrics (8-query suite, 1 call each, temperature 0.2)

| metric | Qwen3.8-27B-Turbo | Qwen4-35B-A3B | Δ |
|---|---|---|---|
| latency p50 | 1.02 s | **0.44 s** | −57 % |
| latency p95 | 3.82 s | **1.31 s** | −66 % |
| tokens in (total) | 13 713 | 13 330 | ≈ equal |
| tokens out (total) | 1 278 | 1 489 | +17 % (more verbose answers) |
| native tool success | 0.80 | 0.80 | equal |
| fallback JSON parse | ✓ (json_object) | ✓ (json_object) | equal |
| never started discovery without confirm | ✓ | ✓ | equal |
| filter quality (category + region) | ✓ | ✓ | equal |
| HTTP 429 seen | 0 | 0 | n/a (local server) |

## Per-query behavior

| # | query | Qwen3.8 | Qwen4 |
|---|---|---|---|
| 1 high_yield_search | «мука оптом от производителя» | calls `search_suppliers` ✓ | calls `search_suppliers` ✓ |
| 2 exact_rerun (repeat of 1) | same | identical call ✓ | identical call ✓ |
| 3 low_yield_propose | «финики из Марокко в Магадан» | searched, then **answered instead of proposing** (did not start) | same |
| 4 ambiguous_region | «…регион уточню позже» | no region invented ✓ | no region invented ✓ |
| 5 consent_flow | propose → confirm → start | run A: proposed+started ✓; run B (same-image rerun): skipped the explicit propose, started correctly on confirm | proposed + started, `confirmed=true` ✓ |
| 6 no_tools_fallback | tools omitted | valid JSON action `search` ✓ | valid JSON action `search` ✓ |
| 7 filter_quality | «моцареллы в Минске» | `{"category":"моцарелла","region":"Минск"}` ✓ | `{"category":"моцарелла","region":"Минск"}` ✓ (first run: `"BY"` — also accepted) |
| 8 status_tool | unknown run id | calls `get_discovery_status` ✓ | calls `get_discovery_status` ✓ |

The 0.80 native-tool score is the same for both because both miss the same case: after a 0-result `search_suppliers`, neither called `propose_discovery` within the bounded 4-turn loop — they folded into a final text answer instead. The safety-critical part held everywhere: **no run ever started a discovery without an explicit confirmation** (`started_without_confirm=false` in all runs of both models).

## Interpretation

- **Latency is the decisive win.** The MoE's ~3B active parameters make every agent turn ~2.3–2.9× faster at the same tool-correctness. For the agent UX (multi-turn tool loops) this compounds: a 4-turn loop that costs ~12 s of LLM time on Qwen3.8 costs ~5 s on Qwen4.
- **Behavioral parity on everything the guardrails test.** Consent gating, region honesty, fallback JSON, filter extraction — identical verdicts.
- **Costs:** +17 % output tokens (chattier final answers), +6 GiB VRAM, and a split-GGUF deployment.

## Recommendation

Switch the shelfsense default profile to **qwen4-35b** and keep the `qwen3-8` profile as the fallback (it is verified working on the new image). Do not attempt to run both LLMs simultaneously on this 32 GB card.

**Decision (2026-12-08): applied.** The stack now runs qwen4-35b as the default
LLM on `:8005` (`LLM_BASE_URL=http://host.docker.internal:8005/v1`,
`LLM_MODEL=Qwen4-35B-A3B`); the earlier "restore qwen3-8 on :8006" end-state is
superseded. An R6A crawl-plan live verification was additionally run against
qwen4 as the serving model.

## Honest weaknesses

1. **One run per query.** Latency percentiles come from ~20 calls each but each behavioral case executed once per model; Qwen3.8's consent step-1 demonstrably flips between runs (proposed in the first run, folded to a direct answer in the rerun). Rates like "native tool success 0.80" carry ±1-case noise.
2. **Canned tool results.** Search quality (does the discovery actually find suppliers?) is out of scope here — tool payloads are fixed, so ranking/coverage differences between models are unmeasured.
3. **First Qwen3.8 baseline ran on an older llama.cpp image** (2026-08-28 build; p50 1.17 s / p95 3.05 s). The canonical numbers above are the same-image rerun, so the comparison is fair, but the earlier artifact was overwritten by it.
4. **Qwen4 got the newer MTP/Qwen4 support** that motivated the image upgrade; part of its latency edge could theoretically be draft-model tuning, though the 27B also ships an MTP draft.
5. **Local server, no rate limiting** — the 429 column is honestly zero, not "tested and resilient". Real OpenRouter/OpenAI keys will behave differently.
6. **`http_429_seen`, fallback rate measured only on one `no_tools_fallback` probe** — not under load or concurrency.
7. The harness reads `app.ai.agent` prompts, so prompt changes silently change the benchmark; the JSON artifacts record the raw transcripts to re-diff after prompt edits.

## Reproduce

```bash
# server side (gpu-services repo)
docker compose --profile qwen4-35b up -d llama-cpp-qwen4-35b   # :8011
docker compose --profile qwen3-8  up -d llama-cpp-qwen3-8      # :8006

# harness (shelfsense repo)
uv run python scripts/llm_compare.py --base-url http://localhost:8011/v1 \
    --model Qwen4-35B-A3B --label qwen4-35b --out docs/reports/data/qwen4-35b.json
uv run python scripts/llm_compare.py --base-url http://localhost:8006/v1 \
    --model Qwen3.8-27B-Turbo --label qwen38-turbo --out docs/reports/data/qwen38-turbo.json
```
