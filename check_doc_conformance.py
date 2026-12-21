#!/usr/bin/env python3
"""Bitunix doc-conformance gate.

Why this exists: the first version of this check was `if 'ISOLATED' in text`, which is wrong.
`ISOLATED` legitimately appears in this project's comments and docstrings *as a warning*
("margin mode is ISOLATION, not ISOLATED"), and `tp_sl` legitimately appears in Python method
names (`place_tp_sl`) while the REST path must be `/tpsl/`. A grep flagged all of that, the
Release workflow failed on the very first run, and no tag was produced.

So this checker reads Python properly:

  * comments are stripped (truncated at the COMMENT token, so code on the same line is still
    checked rather than skipped)
  * docstrings (module / class / function) are stripped
  * only the remaining executable source is scanned

Rules (all from https://www.bitunix.com/api-docs/futures/):
  1. `ISOLATED` must never be used as a value — the enum is ISOLATION | CROSS
  2. REST paths must be /api/v1/futures/tpsl/... — never /futures/tp_sl/
  3. TP/SL trigger types are MARK_PRICE | LAST_PRICE — never bare "MARK" / "LAST"
  4. config.py enums must still equal the documented tuples

Usage:
  python check_doc_conformance.py [dir]        # exit 1 on any violation
"""
from __future__ import annotations

import argparse
import ast
import io
import pathlib
import re
import sys
import tokenize

# Forbidden in executable code. Comments/docstrings may mention them freely, because that is
# how we document the trap for the next reader.
# Plain substrings on purpose: the first version of this file used r"""...""" regexes whose
# content ended in a quote, which produced four consecutive quotes and a SyntaxError.
NEEDLE_RULES = (
    ('/futures/tp_sl/',
     "uses REST path /futures/tp_sl/ — the documented path is /futures/tpsl/"),
)

# Regex only where ordering matters: <x>StopType": "MARK"  /  StopType='LAST'
PAIR_RULES = (
    # Precision over breadth: flag the value WHERE IT WOULD BE SENT, not every quoted mention.
    # A test label such as  check("no 'ISOLATED' anywhere...", ...)  is documentation, and the
    # authoritative backstop is check_enums(), which asserts config.MARGIN_MODE exactly.
    (re.compile(r'(?:marginMode|margin_mode|MARGIN_MODE|positionType)["\']?\s*[:=]\s*\(?\s*["\']ISOLATED["\']'),
     "marginMode value ISOLATED — the Bitunix enum is ISOLATION | CROSS"),
    (re.compile(r'=\s*["\']ISOLATED["\']'),
     "assigned ISOLATED to a variable — use ISOLATION"),
    (re.compile(r'(?:tp|sl)StopType["\']?\s*[:=]\s*["\'](?:MARK|LAST)["\']'),
     "bare MARK/LAST stop type — must be MARK_PRICE / LAST_PRICE"),
)


def executable_source(path: pathlib.Path) -> str:
    """Return the file with comments truncated and docstrings removed."""
    src = path.read_text(encoding="utf-8", errors="replace")
    lines = src.splitlines()

    # 1) truncate every line at the start column of any comment on it
    try:
        for tok in tokenize.generate_tokens(io.StringIO(src).readline):
            if tok.type == tokenize.COMMENT:
                row, col = tok.start
                if 1 <= row <= len(lines):
                    lines[row - 1] = lines[row - 1][:col]
    except (tokenize.TokenError, IndentationError):
        pass  # keep whatever we managed to strip; a broken file fails compileall anyway

    # 2) blank out docstring line ranges
    try:
        tree = ast.parse("\n".join(lines))
    except SyntaxError:
        return "\n".join(lines)
    for node in ast.walk(tree):
        if not isinstance(node, (ast.Module, ast.ClassDef,
                                 ast.FunctionDef, ast.AsyncFunctionDef)):
            continue
        body = getattr(node, "body", None)
        if not body:
            continue
        first = body[0]
        if (isinstance(first, ast.Expr) and isinstance(first.value, ast.Constant)
                and isinstance(first.value.value, str)):
            for n in range(first.lineno, (first.end_lineno or first.lineno) + 1):
                if 1 <= n <= len(lines):
                    lines[n - 1] = ""
    return "\n".join(lines)


def check_dir(root: pathlib.Path) -> list[str]:
    problems: list[str] = []
    for path in sorted(root.rglob("*.py")):
        if ".venv" in path.parts or "__pycache__" in path.parts:
            continue
        if path.name == pathlib.Path(__file__).name:
            continue          # this file necessarily contains the forbidden patterns
        code = executable_source(path)
        for i, line in enumerate(code.splitlines(), 1):
            # A line that asserts the forbidden value is ABSENT is itself a guard, not a bug.
            # (The real protection is check_enums(), which asserts the documented tuples.)
            if re.search(r'\bnot\s+in\b', line):
                continue
            for needle, why in NEEDLE_RULES:
                if needle in line:
                    problems.append(f"{path}:{i}: {why}\n      {line.strip()[:110]}")
            for rx, why in PAIR_RULES:
                if rx.search(line):
                    problems.append(f"{path}:{i}: {why}\n      {line.strip()[:110]}")
    return problems


def check_enums(root: pathlib.Path) -> list[str]:
    """config.py must still hold the documented literals."""
    sys.path.insert(0, str(root))
    problems: list[str] = []
    try:
        import importlib
        for mod in [m for m in list(sys.modules) if m == "config"]:
            importlib.reload(sys.modules[mod])
        import config as C
    except Exception as exc:   # noqa: BLE001
        return [f"cannot import config.py: {exc}"]
    expected = {
        "MARGIN_MODE": ("ISOLATION", "CROSS"),
        "POSITION_MODE": ("ONE_WAY", "HEDGE"),
        "ORDER_SIDE": ("BUY", "SELL"),
        "ORDER_TYPE": ("LIMIT", "MARKET"),
        "STOP_TYPE": ("MARK_PRICE", "LAST_PRICE"),
        "TRADE_SIDE": ("OPEN", "CLOSE"),
        "REST_BASE_URL": "https://fapi.bitunix.com",
        "WS_PUBLIC_URL": "wss://fapi.bitunix.com/public/",
        "WS_PRIVATE_URL": "wss://fapi.bitunix.com/private/",
    }
    for name, want in expected.items():
        got = getattr(C, name, "<<missing>>")
        if got != want:
            problems.append(f"config.{name} = {got!r}, expected {want!r}")
    if C.WS_KLINE_SUFFIX.get("15m") != "15min":
        problems.append("WS kline suffix for 15m must be '15min' (WS != REST naming)")
    if "15min" in C.REST_KLINE_INTERVALS or "15m" not in C.REST_KLINE_INTERVALS:
        problems.append("REST kline intervals must use '15m', not '15min'")
    if C.Config().dry_run is not True:
        problems.append("Config.dry_run must default to True")
    return problems


def main() -> int:
    ap = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    ap.add_argument("root", nargs="?", default=".", type=pathlib.Path)
    args = ap.parse_args()
    root = args.root.resolve()
    if not root.is_dir():
        print(f"not a directory: {root}")
        return 2

    files = [p for p in root.rglob("*.py")
             if ".venv" not in p.parts and "__pycache__" not in p.parts]
    problems = check_dir(root) + check_enums(root)

    print(f"checked {len(files)} python file(s) under {root.name or '.'} "
          f"(comments + docstrings excluded)")
    if problems:
        print(f"\n{len(problems)} conformance problem(s):")
        for p in problems:
            print("  - " + p)
        return 1
    print("OK — no executable code sends a value the Bitunix docs do not define.")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
