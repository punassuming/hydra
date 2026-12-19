#!/usr/bin/env python3
"""Summarise a pytest JUnit report for CI and check skipped tests against an allowlist.

    python scripts/ci_test_report.py report.xml [--skip-allowlist tests/windows_skips.txt]

Writes a Markdown summary (failures with their first line, every skipped test with its reason) to
$GITHUB_STEP_SUMMARY when set, else to stdout. With --skip-allowlist, exits 1 when a test was skipped that the list
does not name: a new platform skip has to be a decision written down in that file, not a quiet way to get CI green.
Allowlist lines are test ids as ``classname::name`` (the JUnit fields); a line ending in ``*`` is a prefix; ``#``
starts a comment.
"""

from __future__ import annotations

import argparse
import os
import sys
import xml.etree.ElementTree as ET  # noqa: S405 - our own pytest output


def load_allowlist(path: str) -> list[str]:
    entries = []
    with open(path, encoding="utf-8") as handle:
        for raw in handle:
            line = raw.split("#", 1)[0].strip()
            if line:
                entries.append(line)
    return entries


def allowed(test_id: str, entries: list[str]) -> bool:
    return any(test_id.startswith(e[:-1]) if e.endswith("*") else test_id == e for e in entries)


def main(argv: list[str]) -> int:
    # The console and CI logs on Windows default to the ANSI code page, which cannot print the non-ASCII text
    # these checks are about.
    for stream in (sys.stdout, sys.stderr):
        stream.reconfigure(encoding="utf-8", errors="replace")
    parser = argparse.ArgumentParser()
    parser.add_argument("report")
    parser.add_argument("--skip-allowlist")
    parser.add_argument("--title", default="Test report")
    args = parser.parse_args(argv)

    failed, skipped = [], []
    for case in ET.parse(args.report).getroot().iter("testcase"):  # noqa: S314
        test_id = f"{case.get('classname')}::{case.get('name')}"
        for tag in ("failure", "error"):
            node = case.find(tag)
            if node is not None:
                first = (node.get("message") or node.text or "").strip().splitlines()
                failed.append((test_id, first[0][:200] if first else tag))
        node = case.find("skipped")
        if node is not None:
            skipped.append((test_id, (node.get("message") or "").strip()[:200]))

    unexpected = []
    if args.skip_allowlist:
        entries = load_allowlist(args.skip_allowlist)
        unexpected = [(t, r) for t, r in skipped if not allowed(t, entries)]

    lines = [f"### {args.title}", "", f"{len(failed)} failed, {len(skipped)} skipped", ""]
    if failed:
        lines += ["**Failed**", ""] + [f"- `{t}`: {m}" for t, m in failed] + [""]
    if unexpected:
        lines += [f"**Skipped but not in {args.skip_allowlist}**", ""] + [f"- `{t}`: {r}" for t, r in unexpected] + [""]
    if skipped:
        lines += ["<details><summary>All skipped tests</summary>", ""] + [f"- `{t}`: {r}" for t, r in skipped]
        lines += ["", "</details>", ""]
    text = "\n".join(lines) + "\n"
    summary = os.environ.get("GITHUB_STEP_SUMMARY")
    if summary:
        with open(summary, "a", encoding="utf-8") as handle:
            handle.write(text)
    else:
        sys.stdout.write(text)
    if unexpected:
        for t, r in unexpected:
            print(f"unexpected skip: {t} ({r})", file=sys.stderr)
        return 1
    return 0


if __name__ == "__main__":
    sys.exit(main(sys.argv[1:]))
