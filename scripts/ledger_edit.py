#!/usr/bin/env python3
"""
Edit a finding's status in docs/quality/ledger.yaml without rewriting the
whole file (preserves comments, multi-line quoted blocks, key order).

Usage:
    python scripts/ledger_edit.py status Q-051 fix-proposed \
        --fix-commit abc1234 \
        --test "path/to/file_test.go::TestName"

    python scripts/ledger_edit.py status Q-051 verified \
        --verified-by "verifier 2026-11-12: ..."

    python scripts/ledger_edit.py status Q-051 open --reason "wrong fix"
    python scripts/ledger_edit.py status Q-051 wontfix --decision "..."

    --dry-run    print the diff, do not write
    --no-check   skip the final test_ledger.py run

Allowed transitions (enforced):
    open          -> fix-proposed (needs --fix-commit, --test)
    open          -> wontfix     (needs --decision)
    fix-proposed  -> verified    (needs --verified-by)
    fix-proposed  -> open        (needs --reason; clears fix_commit/test)
    verified      -> open        (needs --reason; clears fix_commit/test/verified_by)

Field layout inside a finding (order preserved):
    - id:
      module:
      severity:
      kind:
      title:
      evidence:
      status:      <-- replaced here
      fix_commit:  <-- inserted/removed after status
      test:        <-- inserted/removed after status
      verified_by: <-- inserted/removed after status
      residual:
      ...
"""

from __future__ import annotations

import argparse
import re
import subprocess
import sys
from pathlib import Path

DEFAULT_LEDGER = "docs/quality/ledger.yaml"
ID_LINE_RE = re.compile(r"^- id:\s*(Q-\d{3}|F-\d{2})\s*$")
STATUS_LINE_RE = re.compile(r"^  status:\s*\S+\s*$")
FIELD_LINE_RE = re.compile(r"^  ([a-z_]+):\s*(.*)$")
NEXT_ID_RE = re.compile(r"^- id:")

TRANSITIONS = {
    ("open", "fix-proposed"): ("fix_commit", "test"),
    ("open", "wontfix"): ("decision",),
    ("fix-proposed", "verified"): ("verified_by",),
    ("fix-proposed", "open"): (),
    ("verified", "open"): (),
}

CLEAR_ON = {
    ("fix-proposed", "open"): ("fix_commit", "test"),
    ("verified", "open"): ("fix_commit", "test", "verified_by"),
}


def read_block(lines: list[str], start: int) -> tuple[int, int]:
    """Return [start, end) line range for the finding block beginning at start."""
    end = start + 1
    while end < len(lines) and not NEXT_ID_RE.match(lines[end]):
        end += 1
    return start, end


def find_block(lines: list[str], fid: str) -> tuple[int, int]:
    for i, ln in enumerate(lines):
        m = ID_LINE_RE.match(ln)
        if m and m.group(1) == fid:
            return read_block(lines, i)
    raise SystemExit(f"FAIL: finding {fid} not found in ledger")


def current_status(block: list[str], fid: str) -> str:
    for ln in block:
        m = re.match(r"^  status:\s*(\S+)\s*$", ln)
        if m:
            return m.group(1)
    raise SystemExit(f"FAIL: finding {fid} has no status field")


def field_indices(block: list[str]) -> dict[str, int]:
    out: dict[str, int] = {}
    for i, ln in enumerate(block):
        m = FIELD_LINE_RE.match(ln)
        if m:
            out[m.group(1)] = i
    return out


def quote_yaml(value: str) -> str:
    """Single-quote a scalar if it needs it (keeps plain values plain)."""
    if re.match(r"^[A-Za-z0-9_./@+-]+$", value) and ":" not in value:
        return value
    # YAML single-quote: double the inner single quotes
    return "'" + value.replace("'", "''") + "'"


def _remove_field(lines: list[str], key: str) -> list[str]:
    """Remove '  key: ...' plus any multi-line continuation lines that follow it."""
    out: list[str] = []
    i = 0
    n = len(lines)
    while i < n:
        ln = lines[i]
        m = FIELD_LINE_RE.match(ln)
        if m is not None and m.group(1) == key:
            i += 1
            while (
                i < n
                and not FIELD_LINE_RE.match(lines[i])
                and not ID_LINE_RE.match(lines[i])
                and lines[i].startswith((" ", "\t"))
            ):
                i += 1
            continue
        out.append(ln)
        i += 1
    return out


def build_new_block(
    block: list[str],
    fid: str,
    new_status: str,
    add: dict[str, str],
    clear: tuple[str, ...],
) -> list[str]:
    """Return the rewritten block (status replaced, fields added/removed)."""
    idx = field_indices(block)
    # Locate status line; there must be exactly one
    status_i = idx.get("status")
    if status_i is None:
        raise SystemExit(f"FAIL: {fid} has no status field")

    out = list(block)
    for key in clear:
        out = _remove_field(out, key)

    idx2 = field_indices(out)
    status_i = idx2["status"]
    out[status_i] = f"  status: {new_status}\n"

    for k in add:
        out = _remove_field(out, k)

    idx3 = field_indices(out)
    status_i = idx3["status"]
    insert_at = status_i + 1
    new_lines = []
    order = ("fix_commit", "test", "verified_by", "decision")
    for key in order:
        if key in add:
            new_lines.append(f"  {key}: {quote_yaml(add[key])}\n")
    out[insert_at:insert_at] = new_lines
    return out


def run_validator(ledger: Path) -> int:
    """Run the project's ledger validator. kb-platform uses ledger_check.py
    (no args = validate the in-place ledger). Prefer ledger_check.py when present."""
    here = Path(__file__).resolve().parent

    ledger_check = here / "ledger_check.py"
    if ledger_check.exists():
        print(f"\n-> python {ledger_check}", file=sys.stderr)
        return subprocess.call([sys.executable, str(ledger_check)])

    print("WARN: no validator (ledger_check.py) found, skipping", file=sys.stderr)
    return 0


def main() -> int:
    ap = argparse.ArgumentParser()
    sub = ap.add_subparsers(dest="cmd", required=True)

    sp = sub.add_parser("status", help="change a finding's status")
    sp.add_argument("id", help="finding id, e.g. Q-051")
    sp.add_argument("new_status", choices=sorted({b for _, b in TRANSITIONS} | {"wontfix"}))
    sp.add_argument("--fix-commit")
    sp.add_argument("--test")
    sp.add_argument("--verified-by")
    sp.add_argument("--decision")
    sp.add_argument("--reason", help="for reverting to open (appended to residual)")
    sp.add_argument("--ledger", default=DEFAULT_LEDGER)
    sp.add_argument("--dry-run", action="store_true")
    sp.add_argument("--no-check", action="store_true")

    args = ap.parse_args()
    if args.cmd != "status":
        return 2

    ledger = Path(args.ledger)
    if not ledger.exists():
        print(f"FAIL: ledger not found: {ledger}", file=sys.stderr)
        return 1

    lines = ledger.read_text(encoding="utf-8").splitlines(keepends=True)
    start, end = find_block(lines, args.id)
    block = lines[start:end]
    cur = current_status(block, args.id)
    new = args.new_status

    key = (cur, new)
    if key not in TRANSITIONS:
        allowed = ", ".join(f"{a}->{b}" for a, b in sorted(TRANSITIONS))
        print(
            f"FAIL: transition {cur} -> {new} not allowed. Allowed: {allowed}",
            file=sys.stderr,
        )
        return 1

    required = TRANSITIONS[key]
    provided = {
        "fix_commit": args.fix_commit,
        "test": args.test,
        "verified_by": args.verified_by,
        "decision": args.decision,
    }
    missing = [r for r in required if not provided.get(r)]
    if missing:
        print(f"FAIL: {cur} -> {new} requires: {', '.join(missing)}", file=sys.stderr)
        return 1

    add = {k: v for k, v in provided.items() if v}
    clear = CLEAR_ON.get(key, ())

    new_block = build_new_block(block, args.id, new, add, clear)

    # If reverting to open with --reason, append it to residual (or create it)
    if new == "open" and args.reason:
        idx = field_indices(new_block)
        if "residual" in idx:
            ri = idx["residual"]
            # Only handle single-line residual here; multi-line stays untouched
            if new_block[ri].rstrip().endswith(("'", '"')) and new_block[ri].count("'") % 2 == 0:
                new_block[ri] = new_block[ri].rstrip("\n") + f" (reopened: {args.reason})\n"
            else:
                # Multi-line residual: prepend a new residual line, keep old
                new_block.insert(ri, f"  residual: {quote_yaml('Reopened: ' + args.reason)}\n")
        else:
            # Insert before decision/verified_by if present, else at end of block
            ins = len(new_block)
            for k in ("decision", "verified_by"):
                if k in idx:
                    ins = min(ins, idx[k])
            new_block.insert(ins, f"  residual: {quote_yaml('Reopened: ' + args.reason)}\n")

    new_lines = lines[:start] + new_block + lines[end:]
    new_text = "".join(new_lines)

    if args.dry_run:
        import difflib

        diff = difflib.unified_diff(
            "".join(lines).splitlines(keepends=True),
            new_text.splitlines(keepends=True),
            fromfile=str(ledger),
            tofile=str(ledger) + " (proposed)",
        )
        sys.stdout.writelines(diff)
        return 0

    original = ledger.read_text(encoding="utf-8")
    ledger.write_text(new_text, encoding="utf-8")
    print(f"updated {args.id}: {cur} -> {new}", file=sys.stderr)

    if args.no_check:
        return 0
    rc = run_validator(ledger)
    if rc != 0:
        print("\nFAIL: validator rejected the edit. Restoring.", file=sys.stderr)
        ledger.write_text(original, encoding="utf-8")
        return rc
    return 0


if __name__ == "__main__":
    sys.exit(main())
