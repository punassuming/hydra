#!/usr/bin/env python3
"""Flag code that works on Linux and breaks on Windows, before it reaches a Windows host.

Most of Hydra is written and tested on Linux, and the Windows bugs found so far were all of a few kinds. This check
looks for them in the product packages (not tests or scripts):

- text I/O without an explicit ``encoding``: ``open``/``Path.open``/``read_text``/``write_text``, text-mode temp
  files, ``os.fdopen``, and ``subprocess`` calls with ``text=True``/``universal_newlines=True``. Windows then uses the
  ANSI code page (cp1252 and the like) and CRLF newlines;
- POSIX-only calls and modules (``os.fork``, ``os.killpg``, ``signal.SIGKILL``, ``fcntl``, ``start_new_session``...);
- POSIX paths written into the code (``/tmp``, ``/bin/bash``, ``/proc/``).

A line that is fine on purpose (inside a platform branch, a container-only path...) carries a
``# portable-ok: <reason>`` comment, on the flagged line or the line above. Exit status 1 when anything is flagged.

Usage: python scripts/check_portability.py [paths...]   (default: the product packages)
"""

from __future__ import annotations

import ast
import re
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
DEFAULT_PATHS = ["worker", "hydra_lite", "scheduler", "cli"]
MARKER = "portable-ok"

POSIX_ATTRS = {
    ("os", "fork"),
    ("os", "forkpty"),
    ("os", "killpg"),
    ("os", "setsid"),
    ("os", "setpgrp"),
    ("os", "getpgid"),
    ("os", "geteuid"),
    ("os", "getuid"),
    ("os", "getgid"),
    ("os", "chown"),
    ("os", "getloadavg"),
    ("os", "WNOHANG"),
    ("signal", "SIGKILL"),
    ("signal", "SIGHUP"),
    ("signal", "SIGUSR1"),
    ("signal", "SIGUSR2"),
    ("signal", "SIGALRM"),
    ("signal", "SIGCHLD"),
    ("signal", "alarm"),
    ("signal", "setitimer"),
}
POSIX_MODULES = {"fcntl", "pwd", "grp", "resource", "termios", "tty", "pty"}
POSIX_KWARGS = {"start_new_session", "preexec_fn", "pass_fds", "process_group", "user", "group"}
SUBPROCESS_FUNCS = {"run", "Popen", "check_output", "check_call", "call"}
# os.open is a low-level byte open; webbrowser.open opens a URL; the rest are binary or not files.
NOT_TEXT_FILE_OWNERS = {"os", "webbrowser", "urllib", "request", "tarfile", "zipfile", "gzip", "sqlite3", "Image"}
TEXT_FILE_FUNCS = {"open", "read_text", "write_text", "NamedTemporaryFile", "TemporaryFile", "SpooledTemporaryFile"}
POSIX_PATH = re.compile(r"(?<![\w.])/(?:tmp(?:/|$)|bin/(?:ba)?sh\b|proc/|dev/null\b|etc/|usr/bin/)")


def _name(node: ast.AST) -> str:
    if isinstance(node, ast.Name):
        return node.id
    if isinstance(node, ast.Attribute):
        return node.attr
    return ""


def _kw(call: ast.Call, name: str):
    return next((k.value for k in call.keywords if k.arg == name), None)


def _truthy_const(node) -> bool:
    return isinstance(node, ast.Constant) and bool(node.value)


def _mode(call: ast.Call, position: int):
    node = _kw(call, "mode")
    if node is None and len(call.args) > position:
        node = call.args[position]
    if node is None:
        return None
    if isinstance(node, ast.Constant) and isinstance(node.value, str):
        return node.value
    return "?"


class Checker(ast.NodeVisitor):
    def __init__(self) -> None:
        self.findings: list[tuple[int, str]] = []

    def flag(self, node: ast.AST, message: str) -> None:
        self.findings.append((node.lineno, message))

    def visit_Import(self, node: ast.Import) -> None:
        for alias in node.names:
            if alias.name.split(".")[0] in POSIX_MODULES:
                self.flag(node, f"POSIX-only module {alias.name!r}")
        self.generic_visit(node)

    def visit_ImportFrom(self, node: ast.ImportFrom) -> None:
        if (node.module or "").split(".")[0] in POSIX_MODULES:
            self.flag(node, f"POSIX-only module {node.module!r}")
        self.generic_visit(node)

    def visit_Attribute(self, node: ast.Attribute) -> None:
        if isinstance(node.value, ast.Name) and (node.value.id, node.attr) in POSIX_ATTRS:
            self.flag(node, f"POSIX-only {node.value.id}.{node.attr}")
        self.generic_visit(node)

    def visit_Constant(self, node: ast.Constant) -> None:
        if isinstance(node.value, str) and POSIX_PATH.search(node.value):
            self.flag(node, f"POSIX path in a string: {node.value[:60]!r}")

    def visit_Call(self, node: ast.Call) -> None:
        func = _name(node.func)
        owner = _name(node.func.value) if isinstance(node.func, ast.Attribute) else ""
        has_encoding = _kw(node, "encoding") is not None
        if owner == "subprocess" and func in SUBPROCESS_FUNCS:
            text = _truthy_const(_kw(node, "text")) or _truthy_const(_kw(node, "universal_newlines"))
            if text and not has_encoding:
                self.flag(node, f"subprocess.{func} with text=True and no encoding= (Windows decodes with the ANSI code page)")
            for kw in node.keywords:
                if kw.arg in POSIX_KWARGS:
                    self.flag(node, f"subprocess.{func}({kw.arg}=...) is POSIX-only")
        elif func in TEXT_FILE_FUNCS and not has_encoding and owner not in NOT_TEXT_FILE_OWNERS:
            if func in {"read_text", "write_text"}:
                if isinstance(node.func, ast.Attribute):  # a bare name is a local helper, not pathlib
                    self.flag(node, f"{func}() without encoding=")
            elif func == "open":
                mode = _mode(node, 0 if owner else 1)
                if mode is None or "b" not in mode:
                    self.flag(node, "open() in text mode without encoding=")
            else:  # temp files default to binary mode
                mode = _mode(node, 0)
                if mode is not None and "b" not in mode:
                    self.flag(node, f"tempfile.{func} in text mode without encoding=")
        elif owner == "os" and func == "fdopen" and not has_encoding:
            mode = _mode(node, 1)
            if mode is None or "b" not in mode:
                self.flag(node, "os.fdopen() in text mode without encoding=")
        self.generic_visit(node)


def check_file(path: Path) -> list[str]:
    source = path.read_text(encoding="utf-8")
    lines = source.splitlines()
    checker = Checker()
    checker.visit(ast.parse(source, filename=str(path)))
    out = []
    for lineno, message in sorted(set(checker.findings)):
        here = lines[lineno - 1] if lineno - 1 < len(lines) else ""
        above = lines[lineno - 2] if lineno >= 2 else ""
        if MARKER in here or MARKER in above:
            continue
        out.append(f"{path.relative_to(ROOT).as_posix()}:{lineno}: {message}")
    return out


def main(argv: list[str]) -> int:
    targets = [ROOT / p for p in (argv or DEFAULT_PATHS)]
    files = sorted(f for t in targets for f in ([t] if t.is_file() else t.rglob("*.py")))
    problems = [p for f in files for p in check_file(f)]
    for line in problems:
        print(line)
    if problems:
        print(
            f"\n{len(problems)} portability problem(s). Fix them, or mark a line that is fine on purpose with "
            f"'# {MARKER}: <reason>'.",
            file=sys.stderr,
        )
        return 1
    print(f"portability check: {len(files)} files clean")
    return 0


if __name__ == "__main__":
    sys.exit(main(sys.argv[1:]))
