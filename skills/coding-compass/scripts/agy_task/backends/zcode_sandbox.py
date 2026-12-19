"""Build the bubblewrap mount plan for the ZCode worker backend."""

from pathlib import Path
import shutil
import subprocess


def _git_ro_paths(cwd: Path) -> list[Path]:
    paths: list[Path] = []
    dot_git = cwd / ".git"
    if dot_git.exists():
        paths.append(dot_git)
    for name in ("--git-dir", "--git-common-dir"):
        try:
            proc = subprocess.run(
                ["git", "-C", str(cwd), "rev-parse", name],
                capture_output=True, text=True, timeout=5, check=False,
            )
        except (OSError, subprocess.SubprocessError):
            continue
        raw = proc.stdout.strip()
        if proc.returncode != 0 or not raw:
            continue
        path = Path(raw)
        if not path.is_absolute():
            path = cwd / path
        try:
            paths.append(path.resolve())
        except OSError:
            continue
    return paths


def _unique_existing(paths: list[Path]) -> list[Path]:
    seen: set[str] = set()
    result: list[Path] = []
    for path in paths:
        try:
            resolved = path.resolve()
        except OSError:
            continue
        key = str(resolved)
        if key in seen or not resolved.exists():
            continue
        seen.add(key)
        result.append(resolved)
    return result


def build_sandbox(
    *,
    cwd: Path,
    temp_dir: Path,
    key_dir: Path,
    key_root: Path,
    provider_config: Path,
    state_dir: Path,
    install_dir: Path,
    writable: bool,
    read_only_dirs: list[Path],
    read_dir_mounts: list[tuple[Path, Path]] | None = None,
) -> list[str]:
    """Return bwrap arguments plus ``--``; caller appends the ZCode command."""
    bwrap = shutil.which("bwrap")
    if not bwrap:
        raise ValueError(
            "zcode backend requires bubblewrap (bwrap); install it with "
            "`sudo apt-get install -y bubblewrap`"
        )
    cwd = Path(cwd).resolve()
    temp_dir = Path(temp_dir).resolve()
    key_dir = Path(key_dir).resolve()
    key_root = Path(key_root).resolve()
    provider_config = Path(provider_config).resolve()
    state_dir = Path(state_dir).resolve()
    install_dir = Path(install_dir).resolve()
    real_home = Path.home().resolve()

    args = [
        bwrap,
        "--die-with-parent",
        "--new-session",
        "--unshare-pid",
        "--ro-bind", "/", "/",
    ]
    if real_home != Path("/"):
        args.extend(["--tmpfs", str(real_home)])
    args.extend(["--tmpfs", "/tmp", "--dev", "/dev", "--proc", "/proc"])
    args.extend(["--tmpfs", str(key_root)])
    for source, target in read_dir_mounts or []:
        args.extend(["--ro-bind", str(source), str(target)])
    if writable:
        args.extend(["--bind", str(cwd), str(cwd)])
    else:
        args.extend(["--ro-bind", str(cwd), str(cwd)])
    args.extend(["--bind", str(temp_dir), str(temp_dir)])
    args.extend(["--bind", str(state_dir), str(state_dir)])
    args.extend(["--ro-bind", str(install_dir), str(install_dir)])
    args.extend(["--ro-bind", str(key_dir), str(key_dir)])

    overlay = _unique_existing([*read_only_dirs, *_git_ro_paths(cwd)])
    for path in overlay:
        args.extend(["--ro-bind", str(path), str(path)])

    args.extend([
        "--chdir", str(cwd),
        "--setenv", "HOME", str(state_dir),
        "--setenv", "USERPROFILE", str(state_dir),
        "--setenv", "ZCODE_DATA_BASE_DIR", str(state_dir),
        "--setenv", "ZCODE_PERSONAL_PROVIDER_CONFIG_FILE", str(provider_config),
        "--setenv", "PATH", "/usr/local/bin:/usr/bin:/bin",
        "--setenv", "TMPDIR", "/tmp",
        "--",
    ])
    return args
