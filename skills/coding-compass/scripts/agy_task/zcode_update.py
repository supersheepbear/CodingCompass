"""Auto-update the installed ZCode build during round preflight."""

import os
import re
import shutil
import subprocess
import sys
import tempfile
import time
from pathlib import Path
from typing import Callable

from platform_process import capture_task

REPO_URL = "https://github.com/zai-org/ZCode.git"
NODE_VERSION = "24.14.0"
PNPM_VERSION = "10.33.2"
TOTAL_TIMEOUT_SEC = 20 * 60
SELF_CHECK_TIMEOUT_SEC = 60.0
TAG_RE = re.compile(r"^v(\d+)\.(\d+)\.(\d+)$")
VERSION_DIR_RE = re.compile(r"^v\d+\.\d+\.\d+-\w+$")


def install_root(env: dict[str, str] | None = None) -> Path:
    """Return the ZCode install root (the parent of the `current` symlink)."""
    source = os.environ if env is None else env
    return Path(source.get("COMPASS_ZCODE_HOME") or "~/.local/share/compass/zcode").expanduser()


def parse_remote_tags(output: str) -> list[tuple[tuple[int, int, int], str]]:
    """Parse `git ls-remote --tags --refs` output, keeping only formal vX.Y.Z tags."""
    found: list[tuple[tuple[int, int, int], str]] = []
    for line in output.splitlines():
        parts = line.split()
        if len(parts) != 2 or not parts[1].startswith("refs/tags/"):
            continue
        tag = parts[1][len("refs/tags/"):]
        match = TAG_RE.match(tag)
        if match:
            found.append(((int(match.group(1)), int(match.group(2)), int(match.group(3))), tag))
    return sorted(found, key=lambda item: item[0])


def installed_version(current: Path) -> tuple[tuple[int, int, int] | None, Path | None]:
    """Return the version of the build `current` points at and its directory, or (None, None)."""
    if not current.exists():
        return None, None
    target = current.resolve()
    match = TAG_RE.match(target.name.rsplit("-", 1)[0])
    if not match:
        return None, target
    return (int(match.group(1)), int(match.group(2)), int(match.group(3))), target


def _exe(name: str, env: dict[str, str]) -> str:
    return shutil.which(name, path=env.get("PATH")) or name


def _run_step(argv: list[str], timeout: float, *, cwd: Path | None = None,
              env: dict[str, str] | None = None) -> subprocess.CompletedProcess[str]:
    """Run one subprocess in its own process group on Linux so a timeout kills its children."""
    if sys.platform.startswith("linux"):
        return capture_task(argv, timeout=timeout, cwd=cwd, env=env,
                            text=True, encoding="utf-8", errors="replace")
    return subprocess.run(argv, cwd=cwd, env=env, capture_output=True, text=True,
                          encoding="utf-8", errors="replace", timeout=timeout)


def _call(argv: list[str], label: str, deadline: float, *, cwd: Path | None = None,
          env: dict[str, str] | None = None) -> str:
    """Run one build step, returning stripped stdout; raise RuntimeError on failure."""
    remaining = deadline - time.monotonic()
    if remaining <= 0:
        raise RuntimeError(f"{label} timed out")
    try:
        res = _run_step(argv, remaining, cwd=cwd, env=env)
    except subprocess.TimeoutExpired:
        raise RuntimeError(f"{label} timed out") from None
    if res.returncode != 0:
        tail = (res.stderr.strip() or res.stdout.strip()).splitlines()
        detail = f": {tail[-1]}" if tail else ""
        raise RuntimeError(f"{label} failed (exit {res.returncode}){detail}")
    return res.stdout.strip()


def _build_version(tag: str, staging: Path, env: dict[str, str],
                   log: Callable[[str], None], deadline: float) -> str:
    """Compile the requested tag into staging; return the checked-out commit short hash."""
    build_dir = Path(tempfile.mkdtemp(prefix="zcode-build-"))
    try:
        node_dir = build_dir / "node"
        node_dir.mkdir()
        tarball = f"node-v{NODE_VERSION}-linux-x64.tar.xz"
        log(f"[preflight] zcode: fetching Node {NODE_VERSION}")
        _call([_exe("curl", env), "-fsSLO", f"https://nodejs.org/dist/v{NODE_VERSION}/{tarball}"],
              "curl node", deadline, cwd=build_dir, env=env)
        _call([_exe("tar", env), "-xf", tarball, "-C", str(node_dir), "--strip-components=1"],
              "tar node", deadline, cwd=build_dir, env=env)

        node_bin = node_dir / "bin"
        build_env = dict(env)
        build_env["HOME"] = str(build_dir)
        build_env["PATH"] = os.pathsep.join([str(node_bin), build_env.get("PATH", "")])
        _call([_exe("npm", build_env), "install", "-g", f"pnpm@{PNPM_VERSION}", "--prefix", str(node_dir)],
              "npm pnpm", deadline, env=build_env)

        src = build_dir / "src"
        _call([_exe("git", env), "clone", "--branch", tag, "--depth", "1", REPO_URL, str(src)],
              "git clone", deadline, cwd=build_dir, env=env)
        commit = _call([_exe("git", env), "-C", str(src), "rev-parse", "--short", "HEAD"],
                       "git rev-parse", deadline, env=env)
        if not commit:
            raise RuntimeError("git rev-parse returned no commit")
        pnpm = str(node_bin / "pnpm") if (node_bin / "pnpm").is_file() else _exe("pnpm", build_env)
        _call([pnpm, "install", "--frozen-lockfile"], "pnpm install", deadline, cwd=src, env=build_env)
        _call([pnpm, "--filter", "@zcode/cli...", "build"], "pnpm build", deadline, cwd=src, env=build_env)

        shutil.copytree(src / "apps/zcode-cli/packages/cli/dist", staging / "dist")
        shutil.move(str(node_dir), str(staging / "node"))
        return commit
    finally:
        shutil.rmtree(build_dir, ignore_errors=True)


def _self_check(staging: Path, env: dict[str, str]) -> str | None:
    """Run the new build's --version with a stripped environment; return a failure reason or None."""
    node = staging / "node/bin/node"
    script = staging / "dist/zcode.cjs"
    if not (node.is_file() and script.is_file()):
        return "new build is missing node or dist"
    check_home = Path(tempfile.mkdtemp(prefix="zcode-check-"))
    check_env = {
        "PATH": os.pathsep.join([str(staging / "node/bin"), env.get("PATH", "")]),
        "HOME": str(check_home),
        "XDG_CONFIG_HOME": str(check_home / "config"),
        "XDG_CACHE_HOME": str(check_home / "cache"),
        "XDG_DATA_HOME": str(check_home / "data"),
        "XDG_STATE_HOME": str(check_home / "state"),
    }
    for key in ("LANG", "LC_ALL", "LC_CTYPE", "TZ"):
        if env.get(key):
            check_env[key] = env[key]
    try:
        res = _run_step([str(node), str(script), "--version"], SELF_CHECK_TIMEOUT_SEC, env=check_env)
    except (OSError, subprocess.TimeoutExpired) as exc:
        return f"self-check error: {exc}"
    finally:
        shutil.rmtree(check_home, ignore_errors=True)
    if res.returncode != 0:
        return f"self-check failed (exit {res.returncode})"
    return None


def _switch_current(root: Path, name: str) -> None:
    """Atomically repoint <root>/current at the build directory `name`."""
    staged_link = root / "current.tmp"
    staged_link.unlink(missing_ok=True)
    os.symlink(name, staged_link)
    os.replace(staged_link, root / "current")


def _prune_versions(root: Path, keep: set[str]) -> None:
    """Delete version directories other than the current and previous builds."""
    for entry in root.iterdir():
        if entry.is_symlink() or not entry.is_dir() or not VERSION_DIR_RE.match(entry.name):
            continue
        if entry.name not in keep:
            shutil.rmtree(entry, ignore_errors=True)


def update_zcode(*, notifier: Callable[..., object], runs_dir: Path | None = None,
                 env: dict[str, str] | None = None, log: Callable[[str], None] = print) -> str:
    """Update the installed ZCode build; return updated, current, skipped or failed."""
    source_env = dict(os.environ if env is None else env)
    if (source_env.get("ZCODE_BIN") or "").strip() or (source_env.get("ZCODE_INSTALL_DIR") or "").strip():
        log("[preflight] zcode 已固定版本，跳过自动更新")
        return "skipped"
    root = install_root(source_env)
    current = root / "current"
    if not current.exists():
        log("[preflight] zcode not installed; skipping auto-update")
        return "skipped"
    version, target = installed_version(current)
    if version is None:
        log("[preflight] zcode current is not a versioned build; skipping auto-update")
        return "skipped"

    try:
        res = subprocess.run([_exe("git", source_env), "ls-remote", "--tags", "--refs", REPO_URL],
                             capture_output=True, text=True, encoding="utf-8", errors="replace",
                             timeout=60.0, env=source_env)
    except (OSError, subprocess.TimeoutExpired) as exc:
        log(f"[preflight] zcode tag lookup skipped: {exc}")
        return "skipped"
    if res.returncode != 0:
        log(f"[preflight] zcode tag lookup skipped (exit {res.returncode})")
        return "skipped"

    tags = parse_remote_tags(res.stdout)
    if not tags or tags[-1][0] <= version:
        log(f"[preflight] zcode {target.name} is up to date")
        return "current"
    _, tag = tags[-1]

    staging = root / ".zcode-update.tmp"
    shutil.rmtree(staging, ignore_errors=True)
    log(f"[preflight] zcode updating {target.name} to {tag}")
    try:
        commit = _build_version(tag, staging, source_env, log, time.monotonic() + TOTAL_TIMEOUT_SEC)
        error = _self_check(staging, source_env)
    except Exception as exc:
        error = str(exc)
        commit = ""
    if error:
        shutil.rmtree(staging, ignore_errors=True)
        log(f"[preflight] zcode update failed: {error}")
        notifier("zcode", f"ZCode 自动更新失败，保留旧版: {error}", runs_dir=runs_dir)
        return "failed"

    dest = root / f"{tag}-{commit}"
    try:
        if dest.exists():
            shutil.rmtree(dest)
        staging.rename(dest)
        _switch_current(root, dest.name)
    except Exception as exc:
        shutil.rmtree(staging, ignore_errors=True)
        shutil.rmtree(dest, ignore_errors=True)
        log(f"[preflight] zcode switch failed: {exc}")
        notifier("zcode", f"ZCode 自动更新失败，保留旧版: {exc}", runs_dir=runs_dir)
        return "failed"

    try:
        _prune_versions(root, {dest.name, target.name})
    except OSError as exc:
        log(f"[preflight] zcode prune failed: {exc}")
    log(f"[preflight] zcode updated to {dest.name}")
    return "updated"
