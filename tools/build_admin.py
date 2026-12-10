#!/usr/bin/env python3
"""Bundle modular web/ sources into the single-file root admin.html.

Supported directives in web/index.html (on their own lines):
  <!-- @include relative/path.html -->   Inline an HTML partial
  <!-- @style relative/path.css -->      Inline CSS (adjacent directives merge into one <style>)
  <!-- @script relative/path.js -->      Inline JS  (adjacent directives merge into one <script>)

Usage:
  python3 tools/build_admin.py           # Build admin.html
  python3 tools/build_admin.py --check   # Exit non-zero if admin.html is out of date
"""
from __future__ import annotations

import argparse
import re
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
WEB_DIR = ROOT / "web"
ENTRY = WEB_DIR / "index.html"
OUTPUT = ROOT / "admin.html"

DIRECTIVE_RE = re.compile(r"^\s*<!--\s*@(include|style|script)\s+([^\s]+)\s*-->\s*$")


def _read_part(rel_path: str) -> str:
    path = (WEB_DIR / rel_path).resolve()
    if not str(path).startswith(str(WEB_DIR.resolve())):
        raise ValueError(f"Path escapes web/: {rel_path}")
    return path.read_text(encoding="utf-8").rstrip("\n")


def build_html() -> str:
    lines = ENTRY.read_text(encoding="utf-8").splitlines()
    out: list[str] = []
    i = 0
    n = len(lines)

    while i < n:
        m = DIRECTIVE_RE.match(lines[i])
        if not m:
            out.append(lines[i])
            i += 1
            continue

        kind = m.group(1)
        if kind == "include":
            out.append(_read_part(m.group(2)))
            i += 1
            continue

        # Merge consecutive @style or @script directives into a single tag
        tag = "style" if kind == "style" else "script"
        parts: list[str] = []
        while i < n:
            m2 = DIRECTIVE_RE.match(lines[i])
            if not m2 or m2.group(1) != kind:
                break
            parts.append(_read_part(m2.group(2)))
            i += 1
        out.append(f"<{tag}>")
        out.append("\n\n".join(parts))
        out.append(f"</{tag}>")

    return "\n".join(out) + "\n"


def main() -> int:
    parser = argparse.ArgumentParser(description="Build single-file admin.html from web/")
    parser.add_argument("--check", action="store_true", help="Verify admin.html matches web/ without writing")
    args = parser.parse_args()

    rendered = build_html()
    if args.check:
        current = OUTPUT.read_text(encoding="utf-8") if OUTPUT.exists() else ""
        if current != rendered:
            print("admin.html is out of date. Run: python3 tools/build_admin.py", file=sys.stderr)
            return 1
        print("OK: admin.html is up to date.")
        return 0

    OUTPUT.write_text(rendered, encoding="utf-8")
    print(f"Built {OUTPUT.relative_to(ROOT)} ({len(rendered.encode('utf-8'))} bytes)")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
