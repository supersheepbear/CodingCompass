"""Pure text and git checks shared by guard.py and after.py.

Hooks are installed as loose scripts, so this module must not import the compass scripts/ tree.
"""

import hashlib
import re
import subprocess
from pathlib import Path

TEST_LINES_REMIND = 120
EDIT_TOOLS = ("Write", "Edit", "MultiEdit")
URL_TLDS = {"com", "org", "net", "io", "dev", "ai", "cn", "co", "edu", "gov", "app", "sh"}
CITE = re.compile(r"([^\s\"'`()\[\]<>|,;]+?\.[A-Za-z][A-Za-z0-9]{0,7}):(\d+)(?:[-–](\d+))?")


def written_text(data: dict) -> str:
    """Return the new content carried by a Write, Edit or MultiEdit tool_input."""
    parts = [data.get("content"), data.get("new_string")]
    edits = data.get("edits")
    if isinstance(edits, list):
        parts += [edit.get("new_string") for edit in edits if isinstance(edit, dict)]
    return "\n".join(part for part in parts if isinstance(part, str))


def is_test_path(path: str) -> bool:
    """Return True when path has a tests folder segment."""
    return "tests" in [part for part in path.replace("\\", "/").split("/") if part]


def spec_load_reminder(path: str, data: dict) -> str | None:
    """G10: a test loads a module by file path instead of a normal import."""
    if not is_test_path(path) or "spec_from_file_location" not in written_text(data):
        return None
    return ("Reminder (G10): this test loads a module with importlib spec_from_file_location. "
            "Repo rule: load it through a subprocess or a normal import instead.")


def git(repo: Path, *args: str) -> str | None:
    """Run one git command and return stdout, or None when git fails or is missing."""
    try:
        res = subprocess.run(["git", "-C", str(repo), *args], capture_output=True,
                             text=True, encoding="utf-8", errors="replace", timeout=15, check=False)
    except (OSError, subprocess.SubprocessError):
        return None
    return res.stdout if res.returncode == 0 else None


def repo_root(folder: str) -> Path | None:
    """Return the git top-level that contains folder, or None."""
    out = git(Path(folder), "rev-parse", "--show-toplevel")
    return Path(out.strip()) if out and out.strip() else None


def merge_base(repo: Path) -> str | None:
    """Return the merge-base of HEAD and main (or master), locally or on origin, or None."""
    for branch in ("main", "master", "origin/main", "origin/master"):
        out = git(repo, "merge-base", "HEAD", branch)
        if out and out.strip():
            return out.strip()
    return None


def is_test_py(path: str) -> bool:
    """Return True for a .py test file, matching ship_checks' test-line counting."""
    name = path.rsplit("/", 1)[-1]
    return path.endswith(".py") and ("/tests/" in path or path.startswith("tests/") or name.startswith("test_"))


def added_test_lines(repo: Path) -> int | None:
    """Count added test lines from the merge-base plus untracked test files."""
    base = merge_base(repo)
    if base is None:
        return None
    out = git(repo, "diff", "--numstat", "-z", "--no-renames", base, "--")
    if out is None:
        return None
    total = 0
    for record in out.split("\0"):
        parts = record.split("\t", 2)
        if len(parts) == 3 and parts[0].isdigit() and is_test_py(parts[2]):
            total += int(parts[0])
    for path in (git(repo, "ls-files", "--others", "--exclude-standard", "-z") or "").split("\0"):
        if not is_test_py(path):
            continue
        try:
            total += len((repo / path).read_text(encoding="utf-8").splitlines())
        except (OSError, UnicodeDecodeError):
            continue
    return total


def test_growth_reminder(path: str, cwd: str = "") -> tuple[str, int] | None:
    """A5: return (repo digest, added test lines) when a tests/ write is over the early warning."""
    if not is_test_path(path):
        return None
    file = Path(path)
    if not file.is_absolute() and cwd:
        file = Path(cwd) / file
    root = repo_root(str(file.parent))
    if root is None:
        return None
    lines = added_test_lines(root)
    if lines is None or lines <= TEST_LINES_REMIND:
        return None
    return hashlib.sha1(str(root).encode("utf-8")).hexdigest()[:10], lines


def growth_reminder(lines: int) -> str:
    """Build the A5 reminder for a branch with too many added test lines."""
    # 质量和架构比硬性的代码量或测试量比例上限更重要。
    return (f"Reminder (A5): this branch adds {lines} test lines (advisory warning above {TEST_LINES_REMIND}). "
            "Project max_test_ratio also only warns (non-blocking); "
            "architecture review checks for duplicate tests—never delete tests guarding independent risks.")


def _resolve(path: str, root: Path) -> Path:
    """Resolve a citation target against the repository top-level."""
    file = Path(path)
    return file if file.is_absolute() else root / file


def _targets(text: str, match: re.Match) -> list[str]:
    """Return the matched path plus wider variants that add one preceding space-separated word."""
    targets = [match.group(1)]
    start = match.start(1)
    while start > 0 and text[start - 1] == " ":
        start -= 1
        word = re.search(r"([^\s\"'`()\[\]<>|,;]+)$", text[:start])
        if not word:
            break
        start = word.start(1)
        targets.append(text[start:match.end(1)])
    return targets


def broken_citations(text: str, doc: Path) -> list[str]:
    """Return path:line citations whose target file is missing or whose line range is invalid."""
    root = repo_root(str(doc.parent))
    if root is None:
        return []
    problems = []
    for match in CITE.finditer(text):
        line = int(match.group(2))
        end = int(match.group(3)) if match.group(3) else line
        cite = match.group(0)
        target = next((path for path in reversed(_targets(text, match)) if _resolve(path, root).is_file()), None)
        if target is None:
            token_start = match.start(1)
            while token_start > 0 and not text[token_start - 1].isspace():
                token_start -= 1
            bare = match.group(1).replace("\\", "/")
            if "://" in text[token_start:match.end(0)] or bare.startswith("//"):
                continue
            if "/" not in bare and bare.rsplit(".", 1)[-1].lower() in URL_TLDS:
                continue
            problems.append(f"{cite} (missing file)")
            continue
        if line < 1 or end < 1 or end < line:
            problems.append(f"{cite} (invalid line range)")
            continue
        try:
            count = len(_resolve(target, root).read_text(encoding="utf-8").splitlines())
        except (OSError, UnicodeDecodeError):
            continue
        if end > count:
            problems.append(f"{cite} (file has {count} lines)")
    return problems


def citation_reminder(path: str, data: dict, cwd: str = "") -> str | None:
    """A6: a saved design doc cites path:line targets that do not resolve."""
    doc = Path(path)
    if not doc.is_absolute() and cwd:
        doc = Path(cwd) / doc
    if "/docs/design/" not in f"/{doc.as_posix()}":
        return None
    try:
        text = doc.read_text(encoding="utf-8")
    except (OSError, UnicodeDecodeError):
        return None
    broken = broken_citations(text, doc)
    if not broken:
        return None
    shown = "; ".join(broken[:10])
    more = f"; +{len(broken) - 10} more" if len(broken) > 10 else ""
    return (f"Reminder (A6): {len(broken)} path:line citation(s) in this design doc do not resolve "
            f"({shown}{more}). Fix the path or drop a line number the file cannot back up.")
