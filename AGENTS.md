# AGENTS.md — working agreement for AI agents on this repo

This repo is developed **finding-driven**: the quality loop, not a ticket tracker,
is the source of truth for what is broken, what is being fixed, and what is done.
Humans read the ledger; agents read and write it through the scripts below.

---

## 1. The ledger is the only shared state

`docs/quality/ledger.yaml` is the single artifact that connects all agents and humans.
If it is not in the ledger, it did not happen. If you changed something and did not
update the ledger, your work is invisible to the next agent.

- **Schema and rules:** the header comment of `ledger.yaml` is normative. Read it first.
- **Validator:** `scripts/ledger_check.py` (no args = validate in place; also a CI step).
- **Editor:** `scripts/ledger_edit.py status …` — the *only* sanctioned way to change
  a finding's status (preserves comments, key order, multi-line blocks, enforces
  transitions).
- **Cleaner:** `scripts/ledger_clean.py` — collapses stray newlines/`\n` in string
  values. Run before committing after bulk edits; never hand-format the file.
- **Staging & merge:** auditors write `docs/quality/staging/<agent>-<ts>.yaml` with
  `id: Q-?` and `status: open`. Merge with
  `ledger_check.py --merge docs/quality/staging/*.yaml`; it assigns `Q-NNN` ids and
  deletes the staging file. Never edit `ledger.yaml` directly to add a finding.

**Golden rules**
- Findings need a reproduction in `evidence`. No reproduction → it's a `hypothesis`.
- `fix-proposed` needs `fix_commit` **and** `test`.
- `verified` needs `verified_by` and is set **only by the verifier**.
- `wontfix` / `rejected` / `closed-prior` need `decision` (who and why).
- `needs_decision: true` → the loop skips it; wait for a human.
- Ids are unique; new ones look like `Q-012` (carried-over audit items are `F-NN`).

---

## 2. Status machine (enforced by `ledger_edit.py`)

```
open ──► fix-proposed ──► verified
 │            │
 │            └──► open  (needs --reason; clears fix_commit, test)
 ├──► wontfix (needs --decision, human only)
 └──► rejected (reproduction does not fail)

verified ──► open (needs --reason; clears fix_commit, test, verified_by)
```

Any other transition is rejected by the script. Do not hand-edit `status:`.

Examples:

```bash
# fixer
uv run python scripts/ledger_edit.py status Q-051 fix-proposed \
  --fix-commit abc1234 \
  --test "path/to/file_test.go::TestName"

# verifier
uv run python scripts/ledger_edit.py status Q-051 verified \
  --verified-by "verifier 2026-11-12: reproduction now passes on main@abc1234"

# reopen after a bad fix
uv run python scripts/ledger_edit.py status Q-051 open --reason "regression in staging"

# human decision
uv run python scripts/ledger_edit.py status Q-051 wontfix --decision "out of scope for v1"
```

---

## 3. Roles and what each agent may write

| Role | May do | May NOT do |
|---|---|---|
| **Auditor** | append to a staging file with `id: Q-?`, `status: open`; add hypotheses | edit `ledger.yaml`; set `verified` |
| **Fixer** | move `open → fix-proposed` with `fix_commit` + `test`; `open → rejected` | set `verified`; touch other findings |
| **Verifier** | `fix-proposed → verified` with `verified_by`; `fix-proposed → open` with reason | touch `open` findings; invent ids |
| **Human** | any transition; `wontfix`; `needs_decision` | — |

**Escalate, don't guess.** If a finding needs a product call, set `needs_decision: true`
via the editor and stop. The loop skips it.

---

## 4. Workflow

### Auditor
1. Reproduce against `main`. Capture the failing test path or the command.
2. Write `docs/quality/staging/<agent>-<timestamp>.yaml`:

   ```yaml
   findings:
     - id: Q-?
       module: backend/app/api/routers/discover.py
       severity: high
       kind: bug
       title: discovery run never marked done when candidate fetch fails
       evidence: |
         pytest backend/tests/test_discover.py::test_discovery_marks_done_on_fetch_error
         (fails on main@HEAD)
       status: open
       found_by: auditor-1
       found_at: 2026-12-01
   hypotheses:
     - module: backend/app/workers/discovery.py
       question: does ddg rate-limit silently under burst?
       found_by: auditor-1
       found_at: 2026-12-01
   ```
3. Validate: `uv run python scripts/ledger_check.py --validate-file <staging>`.
4. Hand off to the merge step (integrator or the next cron tick):
   `uv run python scripts/ledger_check.py --merge docs/quality/staging/*.yaml`.

### Fixer
1. Pick from `ledger_check.py --open --min-severity medium --verbose`.
2. Fix on a branch; commit; record the short SHA.
3. Move to `fix-proposed` with `--fix-commit` and `--test`.
4. If it does not reproduce on `main`, transition `open → rejected` with a decision.

### Verifier
1. Pick `ledger_check.py --status fix-proposed`.
2. Check out the fix commit, run the recorded `test` and the stated reproduction.
3. Pass → `fix-proposed → verified` with `--verified-by "…: evidence"`.
   Fail → `fix-proposed → open` with `--reason "…"`.

### Human
- Use `ledger_edit.py status … wontfix --decision "…"` or set `needs_decision: true`.
- The loop skips `needs_decision` and `wontfix` items.

---

## 5. Before you commit

```bash
uv run python scripts/ledger_clean.py docs/quality/ledger.yaml   # normalize strings
uv run python scripts/ledger_check.py                            # must exit 0
```

CI runs `ledger_check.py`; a red ledger blocks merge. Do not disable it.

---

## 6. What not to do

- Do not edit `ledger.yaml` by hand to add findings. Use a staging file + `--merge`.
- Do not write `status:` yourself. Use `ledger_edit.py`.
- Do not mark `verified` unless you are the verifier and reproduced the fix.
- Do not invent ids. `Q-NNN` is assigned by `--merge`; `Q-?` is staging-only.
- Do not remove `needs_decision` to unblock yourself.
- Do not reformat the ledger with a generic YAML dumper. `ledger_clean.py` preserves
  quotes and key order; everything else loses comments and ordering.

---

## 7. Quick reference

```bash
# inspect
uv run python scripts/ledger_check.py --summary
uv run python scripts/ledger_check.py --open --min-severity high --verbose
uv run python scripts/ledger_check.py --module backend/app/workers
uv run python scripts/ledger_check.py --show Q-012

# stage & merge
uv run python scripts/ledger_check.py --validate-file docs/quality/staging/a.yaml
uv run python scripts/ledger_check.py --merge docs/quality/staging/*.yaml

# edit status (only sanctioned mutator)
uv run python scripts/ledger_edit.py status Q-051 fix-proposed \
  --fix-commit abc1234 --test "tests/test_x.py::test_y"

# normalize strings after bulk edits
uv run python scripts/ledger_clean.py docs/quality/ledger.yaml
```

---

## 8. Finding-driven development

Every defect enters the system as a **finding with a reproduction**, is worked by a
**fixer**, and is closed only by a **verifier**. The ledger is the single record of
this loop: it carries severity, evidence, the fix commit, the test, and the verdict.
Humans steer the loop through `decision` and `needs_decision`; agents never mark
their own work verified. If it is not in the ledger, it did not happen.
