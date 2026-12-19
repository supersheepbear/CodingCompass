#!/usr/bin/env python3
"""Check Markdown docs changed since a base ref: cited repo paths exist, "现有测试" ids resolve.

Opt-in per project; warns by default, `--strict` exits 1 on any warning. Stdlib only.
Rules: references/knowledge.md.
"""

import argparse
import re
import subprocess
import sys
from pathlib import Path

CODE_SPAN = re.compile(r"`([^`\n]+)`")
LINK = re.compile(r"\]\(([^)\s]+)\)")
FILE_EXTS = {".py", ".md", ".json", ".toml", ".yaml", ".yml", ".csv", ".txt", ".ipynb", ".sql", ".sh", ".ps1"}
EXISTING = "现有测试"
PLANNED = "计划测试"


def changed_docs(repo: Path, base: str) -> list[Path]:
    """Markdown files added or modified between `base` and the working tree."""
    res = subprocess.run(
        ["git", "diff", "--name-only", "--diff-filter=d", base, "--", "*.md"],
        cwd=repo, capture_output=True, text=True, encoding="utf-8", check=True,
    )
    return [repo / line for line in res.stdout.splitlines() if line.strip()]


def _looks_like_path(token: str) -> bool:
    if re.search(r"[\s<>*{}$%|]|://", token) or token.startswith(("~", "/", "-", "#")) or re.match(r"[A-Za-z]:", token):
        return False
    return "/" in token or Path(token).suffix.lower() in FILE_EXTS


def _strip(token: str) -> str:
    """Drop `::func`, `#anchor` and `:line` suffixes, leaving the file path."""
    token = token.split("::", 1)[0].split("#", 1)[0]
    return re.sub(r":\d+(-\d+)?$", "", token)


def _resolve(repo: Path, doc: Path, rel: str) -> bool:
    return any((root / rel).exists() for root in (repo, doc.parent))


def _test_ids(lines: list[str], label: str) -> list[tuple[int, str]]:
    """Code spans under a `label` table column or after a `label` on a plain line."""
    found: list[tuple[int, str]] = []
    column = None
    for no, line in enumerate(lines, 1):
        cells = [c.strip() for c in line.strip().strip("|").split("|")] if line.lstrip().startswith("|") else None
        if cells is None:
            column = None
            if label in line:
                found += [(no, t) for t in CODE_SPAN.findall(line.split(label, 1)[1])]
        elif any(label in c for c in cells):
            column = next(i for i, c in enumerate(cells) if label in c)
        elif column is not None and column < len(cells):
            found += [(no, t) for t in CODE_SPAN.findall(cells[column])]
    return found


def check_doc(repo: Path, doc: Path) -> list[str]:
    """Return one warning per broken path citation or unresolved existing-test id."""
    warnings: list[str] = []
    name = doc.relative_to(repo).as_posix()
    lines, fenced = [], False
    for line in doc.read_text(encoding="utf-8").splitlines():
        if line.lstrip().startswith("```"):
            fenced = not fenced
            line = ""
        lines.append("" if fenced else line)
    planned = set(_test_ids(lines, PLANNED))  # planned tests need not exist yet
    for no, line in enumerate(lines, 1):
        tokens = [t for t in CODE_SPAN.findall(line) if _looks_like_path(t) and (no, t) not in planned]
        tokens += [t for t in LINK.findall(line) if not re.match(r"[a-z]+:|#", t)]
        for token in tokens:
            if not _resolve(repo, doc, _strip(token)):
                warnings.append(f"{name}:{no}: cited path not found: {token}")
    for no, test_id in _test_ids(lines, EXISTING):
        file, _, func = test_id.partition("::")
        path = next((r / file for r in (repo, doc.parent) if (r / file).is_file()), None)
        if path is None:
            warnings.append(f"{name}:{no}: {EXISTING} file not found: {test_id}")
        elif func and not re.search(rf"^\s*(async\s+)?(def|class)\s+{re.escape(func.split('::')[-1])}\b",
                                    path.read_text(encoding="utf-8"), re.MULTILINE):
            warnings.append(f"{name}:{no}: {EXISTING} function not found: {test_id}")
    return warnings


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--repo", default=".", help="project root (default: current folder)")
    parser.add_argument("--base", default="origin/main", help="git ref to diff against")
    parser.add_argument("--strict", action="store_true", help="exit 1 when any warning is found")
    args = parser.parse_args(argv)
    repo = Path(args.repo).resolve()
    warnings = [w for doc in changed_docs(repo, args.base) for w in check_doc(repo, doc)]
    for warning in warnings:
        print(warning)
    print(f"doc_check: {len(warnings)} warning(s)")
    return 1 if warnings and args.strict else 0


if __name__ == "__main__":
    sys.exit(main())
