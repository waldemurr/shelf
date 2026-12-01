# Quality process — finding-driven development

The quality loop is the source of truth. Tickets, chat threads, and PR comments are
ephemeral; the ledger is not. Every defect travels the same path:

    auditor ──► staging file ──► merge ──► open
    fixer   ──► fix-proposed (fix_commit + test)
    verifier──► verified (verified_by)   |   fix-proposed ──► open (reason)

Humans steer with `decision` and `needs_decision: true`. The loop skips items that
need a product call. Nothing is "done" until a verifier reproduced the fix.

## Why the ledger, not a ticket tracker

- **Machine-checkable.** `scripts/ledger_check.py` enforces the schema and the
  lifecycle; CI runs it. A red ledger blocks merge.
- **Single shared state.** Auditors, fixers, verifiers, and humans all read and write
  the same artifact through the same scripts. No side channels.
- **Append-only history via git.** Each transition is a commit; the diff is the audit
  trail.
- **Staging for concurrency.** Several auditors run at once; each writes its own
  staging file with `id: Q-?`. `--merge` assigns `Q-NNN` atomically and deletes the
  staging file, so ids are never guessed and never collide.

## Artifacts

| Path | Purpose | Who writes |
|---|---|---|
| `docs/quality/ledger.yaml` | The ledger | only via `ledger_edit.py` / `--merge` / `ledger_clean.py` |
| `docs/quality/staging/*.yaml` | Auditor output, pre-merge | auditors |
| `scripts/ledger_check.py` | Validate / query / merge | — |
| `scripts/ledger_edit.py` | Status transitions (enforced) | fixer / verifier / human |
| `scripts/ledger_clean.py` | Normalize string values, preserve formatting | anyone after bulk edits |

## Entry schema

The normative copy is the header comment of `ledger.yaml`. Summary:

- `id` — `Q-NNN` (assigned by merge) or `F-NN` (carried-over audit items).
- `module` — the path the defect lives in.
- `severity` — `critical | high | medium | low` (definitions in the header).
- `kind` — `bug | security | contract | dead-code | perf | docs | test | tooling | decision`.
- `title` — one line.
- `evidence` — what, where (`file:line`), how to reproduce (failing test or command).
- `status` — `open | fix-proposed | verified | rejected | wontfix | closed-prior`.
- `found_by`, `found_at` — who and when.
- `fix_commit`, `test` — required for `fix-proposed` and `verified`.
- `verified_by` — required for `verified`.
- `decision` — required for `rejected | wontfix | closed-prior`.
- `needs_decision: true` — a product/owner decision is required; the loop skips it.

`hypotheses:` holds things an agent believes but could not reproduce. Not findings.
Fields: `module`, `question`, `found_by`, `found_at`.

## Status transitions

Enforced by `ledger_edit.py`:

```
open          → fix-proposed   (requires --fix-commit, --test)
open          → wontfix        (requires --decision; human only)
open          → rejected       (fixer; reproduction does not fail)
fix-proposed  → verified       (requires --verified-by; verifier only)
fix-proposed  → open           (requires --reason; clears fix_commit, test)
verified      → open           (requires --reason; clears fix_commit, test, verified_by)
```

## Roles

- **Auditor** — reproduces, stages findings. Cannot merge, cannot verify.
- **Fixer** — moves `open → fix-proposed` with commit + test. Cannot verify.
- **Verifier** — moves `fix-proposed → verified` with evidence. Cannot add findings.
- **Human** — any transition; `wontfix`; sets/clears `needs_decision`.

## Merge

```bash
uv run python scripts/ledger_check.py --merge docs/quality/staging/*.yaml
```

- Each staged finding must have `id: Q-?` and `status: open`.
- Merge assigns the next `Q-NNN`, skips duplicates by `(module, title)`, appends
  hypotheses, deletes the staging file, then rewrites the ledger preserving the
  header comment.

## CI

`scripts/ledger_check.py` with no args validates the in-place ledger and exits
non-zero on any violation. This is a required check. Do not disable it.

## Formatting

Use `scripts/ledger_clean.py` after bulk edits. It collapses real newlines and
literal `\n` inside string values to a single space, preserves quotes and key order,
and puts exactly one blank line before every `- id:` entry (none between a section
header and its first entry). Never reformat with a generic YAML dumper.
