# Rounds R12–R18 — delivery report (2026-12-10)

Order executed: **R12 → R16 → R13 → R14 → R18 → R15 → R17** (the recommended
swap — cancel was real before the admin panel landed). Tests: **279 backend
pytest** + **8 frontend vitest**, all green at the final commit; every section
was live-verified against the compose stack before the next one started.

## Commits

| Round | Commit | Content |
|---|---|---|
| R12 | `4ba8e14` | `MarkdownText` (react-markdown + remark-gfm + rehype-sanitize), wired into Ask/SupplierDetail/OffersPanel; vitest infra |
| R16 | `3621153` | email verification: 202 register, verify/resend endpoints, `app/services/email.py` (aiosmtplib), hashed single-use tokens, `/verify-email` page |
| R13 | `7f78ed8` | `enrich_supplier` agent tool, LLM link discovery, `source="deep_enrich"` history provenance, `app_counters` stats |
| R14 | `a314f5e` | `result_refs` in the unified contract (both modes), `EntityDrawer`, `?panel=` URL state |
| R18 | `f98743a` | `RunContext` contextvar, cancel token `run:cancel:{run_id}`, heartbeat phases, stale-run reaper (Q-018) |
| R15 | `4ef6a5a` | admin endpoints (`require_admin`), `/admin` tabs, live runtime settings + audit history, password reset |
| R17 | `20a2f27` | `discovery_requests` queue, buyer agent guards, approve/reject, cooldowns |

Migrations (in order): `c5d8e9f2a3b4` (email verification) → `c8f1b4d6e9a0`
(deep enrich provenance + counters) → `d9e2c4a6f1b7` (admin user fields +
runtime settings) → `e1a3f5b7c8d9` (discovery requests). Alembic head after the
round: `e1a3f5b7c8d9`.

## Env contract added

```
SMTP_HOST SMTP_PORT SMTP_USER SMTP_PASSWORD SMTP_FROM SMTP_TLS
EMAIL_VERIFICATION_REQUIRED EMAIL_VERIFICATION_TTL_SECONDS FRONTEND_URL
DEEP_ENRICH_MAX_DEPTH DEEP_ENRICH_MAX_PAGES DEEP_ENRICH_LLM_LINKS
DEEP_ENRICH_COOLDOWN_SECONDS DEEP_ENRICH_USER_COOLDOWN_SECONDS
AGENT_DEEP_ENRICH_AUTO
DISCOVERY_REQUEST_COOLDOWN_SECONDS
RUN_STALE_SECONDS RUN_MAX_LIFETIME_SECONDS
```

## Live evidence per section

### R12 — markdown rendering
- Unit: 8 vitest cases (`<script>`/`<img onerror>` stripped, link/table/headings
  render, plain text unchanged, `javascript:` href dropped).
- Live: agent answer rendered with `<strong>`, `<li>`, zero raw `**` in the DOM
  (`strongCount: 2, liCount: 1, rawAsterisks: false` via DOM probe at :8510).

### R16 — email verification (local SMTP E2E; Mailtrap creds pending user)
- register → `HTTP 202 {"verification_required":true}` (no access token);
- unverified login → `403 {"detail":"email_not_verified"}`;
- real SMTP conversation captured by a debug relay: `To: e2e-r16@example.com`,
  `Subject: ShelfSense: подтвердите email`, multipart/alternative;
- verify with the email token → `200` + access token; token reuse → `400`;
  login → `200`;
- SQL: `email_verified = t`, `email_verification_token is null`;
- rate limit observed live (`429 resend_rate_limited` after 3/hour);
- SMTP-down case: registration still 202, token stored, unit-tested.

### R13 — deep enrich
- Live ask: «Уточни контакты у ООО «Торговый дом «Молочные горки»» →
  `updated=true, fields_added=[contacts, locations], pages_fetched=6,
  llm_links_followed=5, depth=1`;
- SQL: history row `source=deep_enrich, initiator=agent, contacts_after=3`;
  contacts with roles and per-field `source_url` recorded
  (`https://tdmg.by/katalog`, `…/page33298058.html`);
- SQL: all five `app_counters.deep_enrich_*` rows populated;
- repeat → `429 {"retry_after_seconds":1778}` (supplier cooldown); second
  supplier → `429` from the **user** cooldown (568s);
- unconfirmed tool call refuses (unit), depth clamp (unit), categories kept
  incl. `meta.unmapped_categories` (unit).

### R14 — side panel
- Live: 5 supplier chips rendered under the answer; click → drawer with the
  right supplier; URL `/ask?panel=supplier%3A68e7c712-…`; reload reopens the
  drawer; close restores the chat and drops the param.
- Backend: `result_refs` present in native AND fallback modes and ids match
  `result` (`tests/test_agent_contract.py::test_result_refs_present_in_native_and_fallback`).

### R18 — cancellation + observability
- Live cancel: token armed → worker log
  `cancel observed phase=classify reason=cancel_token -> status=cancelled`,
  run status `cancelled`, `stats.cancelled_at_phase=classify`;
- live reaper: worker killed mid-run → scheduler log
  `reaper: 1 stale run(s) -> failed (stale_worker)` → run `failed`,
  `stats.error='stale_worker'` (with `RUN_STALE_SECONDS=60` for the test, then
  restored to 900);
- heartbeats: `stats.phase` + `stats.last_heartbeat_at` visible via
  `GET /discover/{id}` and the admin runs table.

### R15 — admin panel
- buyer → `403 admin role required` on every admin endpoint (parametrized test
  + live curl);
- live settings change: `PATCH /admin/settings` 0.3→0.4 → audit row
  (`None -> 0.4`), next discovery log line
  `runtime settings classifier_min_confidence=0.4 max_rounds=3`;
- out-of-range / unknown key / `DEEP_ENRICH_MAX_DEPTH=3` → `422`;
- re-run → new run attributed to the admin (`user_id` = admin, SQL);
- cancel from the admin panel on a running discovery → 202 → worker
  `cancel observed phase=collect` → `cancelled`;
- backups line: real `pg_dump` via the script → endpoint returns filename,
  timestamp, size, `status=ok`;
- reset-password: email captured (mock) + hashed token stored (test).

### R17 — buyer requests
- buyer `POST /discover` → `403 …use POST /discover/requests`;
- buyer agent ask (no results) → `action=propose_discovery`,
  `queued_for_approval=true`, SQL row `status=pending`;
- admin approve → `{"run_id": …, "status":"started"}`; run belongs to the
  buyer; buyer polls `GET /discover/{run_id}` and sees it running;
- reject sets `review_note` (test);
- cooldown: endpoint `429 {"retry_after_seconds":3541}`; the agent propose path
  arms the same Redis key (verified live);
- manager keeps direct `POST /discover` (test).

## Repro commands

```bash
uv run pytest backend/tests -q            # 279 passed
cd frontend && npm test && npm run build  # 8 passed, tsc clean

# live: deep enrich cooldown
TOKEN=$(curl -s -X POST localhost:8502/auth/login -d "username=…&password=…" | jq -r .access_token)
curl -s -X POST localhost:8502/agent/ask -H "Authorization: Bearer $TOKEN" \
  -H 'Content-Type: application/json' -d '{"query":"уточни контакты у ООО «Торговый дом «Молочные горки»"}'

# live: runtime settings effect
curl -s -X PATCH localhost:8502/admin/settings -H "Authorization: Bearer $ADMIN" \
  -H 'Content-Type: application/json' -d '{"key":"DISCOVER_CLASSIFIER_MIN_CONFIDENCE","value":0.4}'
docker logs shelf_sense-worker-1 | grep "runtime settings"

# live: cancel + reaper
curl -s -X POST localhost:8502/admin/discovery-runs/{run_id}/cancel -H "Authorization: Bearer $ADMIN"
docker exec shelf_sense-redis-1 redis-cli set run:cancel:{run_id} 1 EX 3600
docker logs shelf_sense-scheduler-1 | grep reaper
```

## Honest weaknesses

1. **LLM link-discovery cost (R13)** — every depth level spends one classifier
   call + the follow-up extractions; a run costs ~5-8 extraction calls on top
   of the default paths. The cooldowns bound abuse, not cost. A per-day quota
   per user would be the next knob.
2. **Runtime settings drift window (R15)** — a PATCH is live in the api
   process immediately; workers/scheduler pick it up at their next job/tick
   start (≤ REFRESH_EVERY_SECONDS=10s cache + job start). A run that started
   before the change finishes with the old knobs — intentional (no mid-run
   flip-flop), documented here.
3. **Audit growth (R15)** — `runtime_settings_history` and
   `supplier_card_history` are append-only with no pruning; at current volumes
   this is years of rows, but a retention policy will be needed eventually.
4. **Side-panel deep links (R14)** — `?panel=supplier:<id>` survives reload but
   the drawer silently degrades to an empty state for deleted suppliers
   (404 → spinner stops, no error copy yet); discovery-run links are not
   ownership-checked on the frontend (the API scopes data by token anyway).
5. **Mailtrap deliverability** — the full E2E was proven against a real SMTP
   relay on the host (debug capture of the actual conversation); the
   Mailtrap-specific inbox check still needs the user's Mailtrap credentials
   (config swap only, no code path differs).
6. **Best-effort cancel on in-flight fetches (R18)** — a page fetch already
   started finishes; with a slow site up to CRAWL_DOMAIN_CONCURRENCY pages can
   complete after the token was armed. The next checkpoint (LLM call / next
   page / round) stops the run.
7. **Buyer fuzzy search (R17)** — hybrid search finds ≥3 fuzzy matches for
   almost any query, so the agent rarely reaches the "propose" threshold on
   its own; the live verification used an explicit "organize a search" phrasing.
   A stricter relevance cut for the propose trigger is worth revisiting.

## Ledger

Q-018 (stranded running runs) is fixed by the R18 reaper; moved
open → fix-proposed with the fix commit + test (`ledger_edit.py`), verification
is the verifier's call per the workflow. No new findings were opened: each
round shipped with its own tests, and no reproduction failed during the round.
