"""Validate, query and merge docs/quality/ledger.yaml.

    uv run python scripts/ledger_check.py                     validate; exit 1 on any violation
    uv run python scripts/ledger_check.py --summary           counts by status and severity
    uv run python scripts/ledger_check.py --open [--module P] [--min-severity S] [--verbose]
    uv run python scripts/ledger_check.py --show Q-012
    uv run python scripts/ledger_check.py --validate-file docs/quality/staging/x.yaml
    uv run python scripts/ledger_check.py --merge docs/quality/staging/x.yaml [more...]
        append staged findings/hypotheses to the ledger, assign Q-NNN ids, delete the staged file

The ledger is the only shared state between the quality agents, so its rules are
enforced here and not in prose: a finding needs a reproduction; `verified` needs a
test and a verifier; `wontfix` needs a human decision; ids are unique. Auditors write
staging files (ids `Q-?`) because several of them run at once.
"""

from __future__ import annotations

import argparse
import re
import sys
from pathlib import Path
from typing import Any

import yaml

ROOT = Path(__file__).resolve().parent.parent
LEDGER = ROOT / "docs" / "quality" / "ledger.yaml"
SEVERITIES = ["critical", "high", "medium", "low"]
KINDS = {
    "bug",
    "security",
    "contract",
    "dead-code",
    "perf",
    "docs",
    "test",
    "tooling",
    "decision",
}
STATUSES = {"open", "fix-proposed", "verified", "rejected", "wontfix", "closed-prior"}
REQUIRED = {
    "id",
    "module",
    "severity",
    "kind",
    "title",
    "evidence",
    "status",
    "found_by",
    "found_at",
}


def load_file(path: Path) -> dict[str, Any]:
    data = yaml.safe_load(path.read_text(encoding="utf-8")) or {}
    if not isinstance(data, dict):
        raise SystemExit(f"{path}: top level must be a mapping")
    data.setdefault("findings", [])
    data.setdefault("hypotheses", [])
    if not isinstance(data["findings"], list) or not isinstance(data["hypotheses"], list):
        raise SystemExit(f"{path}: findings and hypotheses must be lists")
    return data


def validate(data: dict[str, Any], *, staged: bool = False) -> list[str]:
    errors: list[str] = []
    seen: set[str] = set()
    for i, f in enumerate(data["findings"]):
        where = f"findings[{i}] ({f.get('id', '?')})"
        if not isinstance(f, dict):
            errors.append(f"{where}: not a mapping")
            continue
        missing = REQUIRED - set(f)
        if missing:
            errors.append(f"{where}: missing {sorted(missing)}")
            continue
        if staged:
            if f["id"] != "Q-?":
                errors.append(f"{where}: staged entries use id 'Q-?' (assigned at merge)")
            if f["status"] != "open":
                errors.append(f"{where}: staged entries are 'open'")
        elif not re.fullmatch(r"[FQ]-\d{2,3}", str(f["id"])):
            errors.append(f"{where}: id must look like Q-012 or F-02")
        if f["id"] in seen and not staged:
            errors.append(f"{where}: duplicate id")
        seen.add(f["id"])
        if f["severity"] not in SEVERITIES:
            errors.append(f"{where}: severity must be one of {SEVERITIES}")
        if f["kind"] not in KINDS:
            errors.append(f"{where}: kind must be one of {sorted(KINDS)}")
        if f["status"] not in STATUSES:
            errors.append(f"{where}: status must be one of {sorted(STATUSES)}")
        if not str(f["evidence"]).strip():
            errors.append(f"{where}: evidence is empty (a finding needs a reproduction)")
        if f["status"] in {"fix-proposed", "verified"} and not f.get("fix_commit"):
            errors.append(f"{where}: {f['status']} needs fix_commit")
        if f["status"] in {"fix-proposed", "verified"} and not f.get("test"):
            errors.append(
                f"{where}: {f['status']} needs test (path::name or the reproduction command)"
            )
        if f["status"] == "verified" and not f.get("verified_by"):
            errors.append(f"{where}: verified needs verified_by")
        if f["status"] in {"wontfix", "rejected", "closed-prior"} and not f.get("decision"):
            errors.append(f"{where}: {f['status']} needs decision (who and why)")
    for i, h in enumerate(data["hypotheses"]):
        if not isinstance(h, dict) or not {"module", "question", "found_by"} <= set(h):
            errors.append(f"hypotheses[{i}]: needs module, question, found_by")
    return errors


def dump(data: dict[str, Any]) -> None:
    """Rewrite the ledger keeping the header comment block."""
    text = LEDGER.read_text(encoding="utf-8")
    header = text[: text.index("\nfindings:")] + "\n"
    body = yaml.safe_dump(
        {"findings": data["findings"], "hypotheses": data["hypotheses"]},
        sort_keys=False,
        allow_unicode=True,
        width=110,
    )
    LEDGER.write_text(header + body, encoding="utf-8")


def merge(data: dict[str, Any], staged_paths: list[Path]) -> list[str]:
    next_n = 1 + max(
        (int(str(f["id"])[2:]) for f in data["findings"] if str(f["id"]).startswith("Q-")),
        default=0,
    )
    titles = {(f["module"], f["title"]) for f in data["findings"]}
    assigned: list[str] = []
    for path in staged_paths:
        staged = load_file(path)
        errors = validate(staged, staged=True)
        if errors:
            raise SystemExit(f"{path}:\n" + "\n".join(errors))
        for f in staged["findings"]:
            if (f["module"], f["title"]) in titles:
                print(f"skip duplicate: {f['module']} — {f['title']}", file=sys.stderr)
                continue
            f["id"] = f"Q-{next_n:03d}"
            next_n += 1
            data["findings"].append(f)
            titles.add((f["module"], f["title"]))
            assigned.append(f"{f['id']}\t{f['severity']}\t{f['module']}\t{f['title']}")
        data["hypotheses"].extend(staged["hypotheses"])
        path.unlink()
    return assigned


def main() -> int:
    p = argparse.ArgumentParser()
    p.add_argument("--summary", action="store_true")
    p.add_argument("--open", action="store_true", help="list ids with status open")
    p.add_argument(
        "--status",
        choices=sorted(STATUSES),
        help="list ids with this status (overrides --open)",
    )
    p.add_argument("--module", help="filter: module path prefix")
    p.add_argument("--min-severity", choices=SEVERITIES, default="low")
    p.add_argument("--verbose", action="store_true")
    p.add_argument("--show", metavar="ID")
    p.add_argument("--validate-file", metavar="PATH", help="validate a staging file and exit")
    p.add_argument("--merge", metavar="PATH", nargs="+", help="merge staging files into the ledger")
    a = p.parse_args()

    if a.validate_file:
        errors = validate(load_file(Path(a.validate_file)), staged=True)
        if errors:
            print("\n".join(errors), file=sys.stderr)
            return 1
        print(f"{a.validate_file}: ok")
        return 0

    data = load_file(LEDGER)
    errors = validate(data)
    if errors:
        print("\n".join(errors), file=sys.stderr)
        return 1

    if a.merge:
        for line in merge(data, [Path(x) for x in a.merge]):
            print(line)
        dump(data)
        return 0

    findings = data["findings"]

    if a.show:
        for f in findings:
            if f["id"] == a.show:
                print(yaml.safe_dump(f, sort_keys=False, allow_unicode=True))
                return 0
        print(f"{a.show}: not found", file=sys.stderr)
        return 1

    if a.open or a.status:
        wanted = a.status or "open"
        cut = SEVERITIES.index(a.min_severity)
        rows = [
            f
            for f in findings
            if f["status"] == wanted
            and SEVERITIES.index(f["severity"]) <= cut
            and (not a.module or str(f["module"]).startswith(a.module.rstrip("/")))
        ]
        rows.sort(key=lambda f: (SEVERITIES.index(f["severity"]), f["id"]))
        for f in rows:
            flag = " [needs decision]" if f.get("needs_decision") else ""
            print(
                f"{f['id']}\t{f['severity']}\t{f['module']}\t{f['title']}{flag}"
                if a.verbose
                else f["id"]
            )
        return 0

    if a.summary:
        by_status: dict[str, int] = {}
        by_sev: dict[str, int] = {}
        for f in findings:
            by_status[f["status"]] = by_status.get(f["status"], 0) + 1
            if f["status"] == "open":
                by_sev[f["severity"]] = by_sev.get(f["severity"], 0) + 1
        print("status:", dict(sorted(by_status.items())))
        print("open by severity:", {s: by_sev.get(s, 0) for s in SEVERITIES})
        print("hypotheses:", len(data["hypotheses"]))
        return 0

    print(f"ledger ok: {len(findings)} findings, {len(data['hypotheses'])} hypotheses")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
