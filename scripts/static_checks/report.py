#!/usr/bin/env python3
"""Turn linter output into "new findings only" results and GitHub annotations.

Used by scripts/static_checks.sh. Subcommands:

  ruff-new   Ruff findings in files changed between BASE and HEAD that are not
             already in BASE. A finding is "old" when BASE has one with the same
             rule, message and source line text, so moved code does not count as new.
  eslint     ESLint JSON (stdin) -> annotations; errors are the blocking tier.

Exit status: 1 when a blocking-tier finding is printed, else 0.
"""

from __future__ import annotations

import argparse
import collections
import json
import os
import subprocess
import sys
from pathlib import Path

IN_ACTIONS = os.environ.get("GITHUB_ACTIONS") == "true"
WORKTREE = "WORKTREE"


def emit(level: str, path: str, line: int, col: int, title: str, message: str) -> None:
    """Print one finding as a GitHub annotation in CI, or file:line:col locally."""
    if IN_ACTIONS:
        message = message.replace("%", "%25").replace("\r", "%0D").replace("\n", "%0A")
        print(f"::{level} file={path},line={line},col={col},title={title}::{message}")
    else:
        print(f"{path}:{line}:{col}: [{level}] {title}: {message}")


def git(*args: str) -> str:
    return subprocess.run(["git", *args], check=True, capture_output=True, text=True).stdout


def file_at(rev: str, path: str) -> str | None:
    """File contents at a commit, or in the working tree for WORKTREE; None if absent."""
    if rev == WORKTREE:
        file_path = Path(path)
        return file_path.read_text(encoding="utf-8", errors="replace") if file_path.is_file() else None
    result = subprocess.run(["git", "show", f"{rev}:{path}"], capture_output=True, text=True)
    return result.stdout if result.returncode == 0 else None


def changed_python_files(base: str, head: str) -> list[str]:
    args = ["diff", "--name-only", "--diff-filter=AMR", base]
    if head != WORKTREE:
        args.append(head)
    return [p for p in git(*args, "--", "*.py").splitlines() if p]


def ruff_findings(ruff: str, select: str, ignore: str, path: str, source: str) -> list[dict]:
    result = subprocess.run(
        [ruff, "check", "--no-cache", "--select", select, *(["--ignore", ignore] if ignore else []),
         "--force-exclude",
         "--output-format", "json", "--stdin-filename", path, "-"],
        input=source, capture_output=True, text=True,
    )
    if result.returncode not in (0, 1):
        raise SystemExit(f"ruff failed on {path}: {result.stderr.strip()}")
    return json.loads(result.stdout or "[]")


def finding_key(finding: dict, lines: list[str]) -> tuple[str, str, str]:
    row = finding["location"]["row"]
    text = lines[row - 1].strip() if 0 < row <= len(lines) else ""
    return (finding["code"], finding["message"], text)


def cmd_ruff_new(args: argparse.Namespace) -> int:
    new_total = 0
    for path in changed_python_files(args.base, args.head):
        head_src = file_at(args.head, path)
        if head_src is None:
            continue
        base_src = file_at(args.base, path) or ""
        base_keys = collections.Counter(
            finding_key(f, base_src.splitlines())
            for f in ruff_findings(args.ruff, args.select, args.ignore, path, base_src)
        ) if base_src else collections.Counter()
        head_lines = head_src.splitlines()
        for finding in ruff_findings(args.ruff, args.select, args.ignore, path, head_src):
            key = finding_key(finding, head_lines)
            if base_keys[key] > 0:
                base_keys[key] -= 1
                continue
            new_total += 1
            loc = finding["location"]
            emit(args.level, path, loc["row"], loc["column"], f"ruff {finding['code']}", finding["message"])
    tier = "blocking" if args.level == "error" else "warning"
    print(f"ruff ({tier} rules {args.select}): {new_total} new finding(s)", file=sys.stderr)
    return 1 if args.level == "error" and new_total else 0


def cmd_eslint(args: argparse.Namespace) -> int:
    results = json.load(sys.stdin)
    errors = warnings = 0
    root = Path(args.root).resolve()
    for result in results:
        path = os.path.join(args.prefix, os.path.relpath(result["filePath"], root))
        for message in result["messages"]:
            level = "error" if message["severity"] == 2 else "warning"
            errors += level == "error"
            warnings += level == "warning"
            emit(level, path, message.get("line", 1), message.get("column", 1),
                 f"eslint {message.get('ruleId') or 'parse'}", message["message"])
    print(f"eslint: {errors} new error(s) (blocking), {warnings} warning(s)", file=sys.stderr)
    return 1 if errors else 0


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    sub = parser.add_subparsers(dest="command", required=True)

    ruff = sub.add_parser("ruff-new")
    ruff.add_argument("--base", required=True)
    ruff.add_argument("--head", default=WORKTREE, help="commit, or WORKTREE for the working tree")
    ruff.add_argument("--select", required=True)
    ruff.add_argument("--ignore", default="")
    ruff.add_argument("--level", choices=("error", "warning"), required=True)
    ruff.add_argument("--ruff", default="ruff")
    ruff.set_defaults(func=cmd_ruff_new)

    eslint = sub.add_parser("eslint")
    eslint.add_argument("--root", default=".", help="directory ESLint ran in")
    eslint.add_argument("--prefix", default="", help="path of that directory from the repo root")
    eslint.set_defaults(func=cmd_eslint)

    args = parser.parse_args()
    return args.func(args)


if __name__ == "__main__":
    sys.exit(main())
