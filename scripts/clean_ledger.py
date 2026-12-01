#!/usr/bin/env python3
"""Clean docs/quality/ledger.yaml:
- collapse real newlines and literal '\\n' inside string values to a single space
- keep key order and quotes
- exactly one blank line BEFORE every '  - id:' entry, none between a section
  header ('findings:' / 'hypotheses:') and its first entry
"""

import re
import sys
from io import StringIO
from pathlib import Path

from ruamel.yaml import YAML
from ruamel.yaml.scalarstring import FoldedScalarString, LiteralScalarString

path = Path(sys.argv[1] if len(sys.argv) > 1 else "docs/quality/ledger.yaml")
out_path = Path(sys.argv[2]) if len(sys.argv) > 2 else path.with_suffix(".yaml")

yaml = YAML()
yaml.preserve_quotes = True
yaml.width = 100
yaml.indent(mapping=2, sequence=2, offset=0)

data = yaml.load(path)


def clean_str(s: str) -> str:
    s = re.sub(r"\s*\n\s*", " ", s)
    s = s.replace("\\n", " ")
    s = re.sub(r"[ \t]+", " ", s)
    return s.strip()


def walk(node):
    if isinstance(node, dict):
        for k, v in list(node.items()):
            if isinstance(v, str) and not isinstance(v, (LiteralScalarString, FoldedScalarString)):
                node[k] = clean_str(v)
            else:
                walk(v)
    elif isinstance(node, list):
        for i, v in enumerate(list(node)):
            if isinstance(v, str) and not isinstance(v, (LiteralScalarString, FoldedScalarString)):
                node[i] = clean_str(v)
            else:
                walk(v)


walk(data)

buf = StringIO()
yaml.dump(data, buf)
text = buf.getvalue()
lines = text.splitlines()
nonblank = [ln for ln in lines if ln.strip() != ""]

out = []
prev_was_section_header = False
for line in nonblank:
    is_entry = (
        line.startswith("- id:")
        or line.startswith("- module:")
        or line == ("hypotheses:")
        or line == ("findings:")
    )
    is_section_header = line.rstrip().endswith(":") and not line.startswith(" ")

    if is_entry:
        if out and not prev_was_section_header:
            out.append("")
    out.append(line)
    prev_was_section_header = is_section_header

new_text = "\n".join(out).rstrip() + "\n"
out_path.write_text(new_text, encoding="utf-8")
print(f"wrote {out_path}")
