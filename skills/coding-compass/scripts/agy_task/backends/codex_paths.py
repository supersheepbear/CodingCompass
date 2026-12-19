"""Path and denial parsing helpers for the codex backend."""
import os
from pathlib import Path
import re
import sys

DENIAL_SIGS = (
    "is denied", "access is denied", "permission denied", "permissiondenied",
    "unauthorizedaccessexception", "rejected: blocked by policy", "blocked by policy",
)


def is_real_path(target: str) -> bool:
    """Accept only real paths: starts with drive letter or ~, and has an existing parent."""
    if not target or not isinstance(target, str):
        return False
    if sys.platform == "win32":
        if not (re.match(r'^[a-zA-Z]:[\\/]', target) or target.startswith("~")):
            return False
    else:
        if not (target.startswith("/") or target.startswith("~")):
            return False
    try:
        p = Path(target).expanduser().resolve()
        return p.parent.exists() and p.parent.is_dir()
    except Exception:
        return False


def extract_report_dir(prompt: str, cwd: Path | None = None) -> Path:
    """Extract report/receipt directory from prompt or fallbacks."""
    m = re.search(
        r'(?i)(?:save\s+(?:the\s+)?(?:same\s+)?Receipt(?:\s+text)?\s+to|Report:\s*your.*?save.*?to|Report:.*?to)\s+([\'"`]?)([a-zA-Z]:[\\/][^\r\n\'"`]+|~[\\/][^\r\n\'"`]+|/[^\r\n\'"`]+)\1',
        prompt or "",
    )
    if m:
        val = m.group(2).strip().rstrip(";.,")
        if sys.platform != "win32" and re.match(r"^[a-zA-Z]:[\\/]", val):
            # A drive-letter path from a Windows prompt cannot be resolved on
            # POSIX; strip the filename lexically so the receipts dir is kept.
            directory = val.rstrip("\\/")
            cut = max(directory.rfind("\\"), directory.rfind("/"))
            name = directory[cut + 1:]
            if cut > 1 and "." in name:
                directory = directory[:cut]
            return Path(directory).expanduser().resolve()
        p = Path(val).expanduser().resolve()
        return p.parent if p.suffix else p
    env_rep = os.environ.get("AGY_REPORT_DIR")
    if env_rep:
        return Path(env_rep).resolve()
    if cwd:
        cand = cwd.parent.parent / "receipts" if cwd.parent.name == "wt" else cwd / "receipts"
        return cand.resolve() if cand.is_dir() else (cwd / "receipts").resolve()
    return (Path.home() / ".agent-specs" / "receipts").resolve()


def extract_written_targets(text: str) -> list[str]:
    """Extract file paths targeted for writing in shell commands or denial errors."""
    targets: list[str] = []
    if not text:
        return targets
    pats = [
        re.compile(r'(?:Set-Content|Out-File|New-Item|Add-Content)\b.*?(?:-(?:Literal)?Path|-(?:File)?Path)?\s*[\'"`]([a-zA-Z]:[\\/][^\'"\r\n]+|~[\\/][^\'"\r\n]+|/[^\'"\r\n]+)[\'"`]', re.I),
        re.compile(r'(?:Set-Content|Out-File|New-Item|Add-Content)\b.*?(?:-(?:Literal)?Path|-(?:File)?Path)?\s+([a-zA-Z]:[\\/][^\s\'"`|;>]+|~[\\/][^\s\'"`|;>]+|/[^\s\'"`|;>]+)', re.I),
        re.compile(r'(?:Copy-Item|Move-Item)\b.*?-Destination\s*[\'"`]([a-zA-Z]:[\\/][^\'"\r\n]+|~[\\/][^\'"\r\n]+|/[^\'"\r\n]+)[\'"`]', re.I),
        re.compile(r'(?:Copy-Item|Move-Item)\b.*?-Destination\s+([a-zA-Z]:[\\/][^\s\'"`|;>]+|~[\\/][^\s\'"`|;>]+|/[^\s\'"`|;>]+)', re.I),
        re.compile(r'(?:>{1,2}|\btee\s+(?:-a\s+)?)\s*[\'"`]([a-zA-Z]:[\\/][^\'"\r\n]+|~[\\/][^\'"\r\n]+|/[^\'"\r\n]+)[\'"`]', re.I),
        re.compile(r'(?:>{1,2}|\btee\s+(?:-a\s+)?)\s+([a-zA-Z]:[\\/][^\s\'"`|;>]+|~[\\/][^\s\'"`|;>]+|/[^\s\'"`|;>]+)', re.I),
        re.compile(r'WriteAllText\s*\(\s*[\'"`]([a-zA-Z]:[\\/][^\'"\r\n]+|~[\\/][^\'"\r\n]+|/[^\'"\r\n]+)[\'"`]', re.I),
        re.compile(r'(?:Access to the path|Access is denied:|Failed to write file)\s*[\'"`]([a-zA-Z]:[\\/][^\'"\r\n]+|~[\\/][^\'"\r\n]+|/[^\'"\r\n]+)[\'"`]', re.I),
    ]
    for pat in pats:
        for m in pat.finditer(text):
            p = re.sub(r'\\\\+', r'\\', m.group(1).rstrip('\'"`),;\\ \t\r\n'))
            if p and p not in targets:
                targets.append(p)
    return targets


def is_path_allowed(target: str, cwd: Path, run_dir: Path | None = None) -> bool:
    """Check if target path is within workspace, run dir, or standard allowed roots."""
    try:
        t_str = str(Path(target).resolve()).lower()
    except Exception:
        return True

    allowed = [Path(p) for p in [cwd, run_dir, run_dir.parent if run_dir else None] if p]
    if os.environ.get("AGY_GUARD_ALLOWED_DIRS"):
        allowed.extend(Path(p.strip()) for p in os.environ["AGY_GUARD_ALLOWED_DIRS"].split(os.pathsep) if p.strip())
    allowed.append(Path(os.environ.get("TEMP", os.environ.get("TMP", "/tmp"))))
    allowed.extend([Path.home() / ".agent-runs", Path.home() / ".agent-specs"])

    for root in allowed:
        try:
            r_str = str(root.resolve()).lower()
            if t_str == r_str or t_str.startswith(r_str.rstrip("\\/") + os.sep.lower()):
                return True
        except Exception:
            continue
    return False
