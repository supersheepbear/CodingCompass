"""Install the user-level Claude Code hooks from this folder into ~/.claude.

Copies guard.py, after.py, permission.py, write_checks.py, reread.py and plan_watch.py to ~/.claude/hooks, plus
scripts/platform_ops.py, scripts/human_speak_check.py, scripts/retro_state.py, scripts/git_remotes.py and scripts/compass_unread.py because the hooks and shell waiters import them as sibling modules, registers the
PreToolUse, PermissionRequest, PostToolUse and SessionStart hooks, and sets env vars that stop git/gh from opening
editors, pagers or credential prompts. The shell waiters (compass-stop-guard, compass-watch-all)
go to ~/.local/bin, which the Stop hook command points at; they are POSIX-only and
skipped on Windows. Card: ~/.claude/hooks/compass-core-card.md.
A hook counts as already installed when its command mentions this script's path anywhere, so
interpreter options (`python -u`), `py -3`, env-var prefixes and extra arguments do not add a second
registration. A mention only prevents a new registration; it never licenses changing that hook or its
matcher. Only a plain `<interpreter> <script>` command is ours to remove or rewrite; compound
commands and other launchers are left untouched. On POSIX a plain `python <script>` command from an
older install is migrated to `python3 <script>`; Windows keeps `python`. Duplicate registrations
collapse into the first strict entry, which gains the tools the later strict copies covered.
Every file it replaces is first copied to <name>.bak-<timestamp>. Running it twice changes nothing.
"""

import argparse
import copy
import json
import os
import shlex
import shutil
import sys
import tempfile
import time
from pathlib import Path

_SCRIPTS = Path(__file__).resolve().parent.parent / "scripts"
if str(_SCRIPTS) not in sys.path:
    sys.path.insert(0, str(_SCRIPTS))
import platform_ops  # noqa: E402

HOOKS = ("guard.py", "after.py", "permission.py", "write_checks.py", "reread.py", "plan_watch.py", "recovery.py")
SHARED = (_SCRIPTS / "platform_ops.py", _SCRIPTS / "platform_process.py", _SCRIPTS / "human_speak_check.py", _SCRIPTS / "roadmap_state.py", _SCRIPTS / "retro_state.py", _SCRIPTS / "git_remotes.py", _SCRIPTS / "board_storage.py", _SCRIPTS / "compass_unread.py")
LOCAL_MODULE = _SCRIPTS / "compass_local.py"
CORE_CARD = Path(__file__).resolve().parent.parent / "references" / "core-card.md"
SHELL_HOOKS = ("compass-stop-guard", "compass-watch-all")
CONFIG_DIR = (".config", "compass")
REQUIRED_MARKER = "local-required"


class InstallError(RuntimeError):
    """An installation input is missing or unusable; nothing was half-reported as done."""
STOP_GUARD = "compass-stop-guard"
POST_TOOLS = ("Bash", "PowerShell", "Write", "Edit", "MultiEdit")
SESSION_SOURCES = ("startup", "resume", "compact", "clear")
INTERPRETERS = ("python", "python3", "py", "python.exe", "python3.exe", "py.exe")
WINDOWS = os.name == "nt"
ENV = {
    "GIT_TERMINAL_PROMPT": "0",
    "GCM_INTERACTIVE": "never",
    "GIT_EDITOR": "true",
    "GIT_PAGER": "cat",
    "PAGER": "cat",
    "GH_PROMPT_DISABLED": "1",
}


def _chmod(path: Path, mode: int) -> None:
    """Set POSIX permissions; Windows keeps its own ACL and is never claimed as tested."""
    if WINDOWS:
        return
    try:
        os.chmod(path, mode)
    except OSError:
        pass


def backup(path: Path, stamp: str) -> None:
    """Copy path to path.bak-<stamp> when it exists."""
    if path.exists():
        shutil.copy2(path, path.with_name(f"{path.name}.bak-{stamp}"))
        if path.suffix == ".json":
            _chmod(path.with_name(f"{path.name}.bak-{stamp}"), 0o600)


def _atomic_write(path: Path, text: str, mode: int = 0o600) -> None:
    """Write text through a same-directory temp file and replace."""
    path.parent.mkdir(parents=True, exist_ok=True)
    _chmod(path.parent, 0o700)
    fd, tmp = tempfile.mkstemp(prefix=f".{path.name}.", dir=str(path.parent))
    try:
        with os.fdopen(fd, "w", encoding="utf-8") as stream:
            stream.write(text)
            stream.flush()
            os.fsync(stream.fileno())
        _chmod(Path(tmp), mode)
        os.replace(tmp, path)
    except BaseException:
        try:
            os.unlink(tmp)
        except OSError:
            pass
        raise


def _read_json(path: Path, label: str) -> dict | None:
    if not path.exists():
        return None
    try:
        data = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, UnicodeError, ValueError) as exc:
        raise InstallError(f"cannot read {label}") from exc
    if not isinstance(data, dict):
        raise InstallError(f"{label} root must be an object")
    return data


def _validate_config(data: object, label: str, require_frozen: bool) -> dict:
    """Check the shared local-config shape without printing any values."""
    if not isinstance(data, dict):
        raise InstallError(f"{label} root must be an object")
    version = data.get("schema_version")
    if type(version) is not int or version != 1:
        raise InstallError(f"{label} schema_version must be integer 1")
    for name in ("agents", "connections", "accounts", "notify", "hooks", "ops", "board", "host"):
        if name in data and not isinstance(data[name], dict):
            raise InstallError(f"{label} {name} must be an object")
    hooks = data.get("hooks")
    if require_frozen:
        if not isinstance(hooks, dict) or "frozen_paths" not in hooks:
            raise InstallError(f"{label} hooks.frozen_paths is required")
        frozen = hooks["frozen_paths"]
        if not isinstance(frozen, list) or not all(
            isinstance(item, str) and item.strip() for item in frozen
        ):
            raise InstallError(f"{label} hooks.frozen_paths must be a string list")
    if isinstance(hooks, dict) and "supervisor_code_roots" in hooks:
        roots = hooks["supervisor_code_roots"]
        if not isinstance(roots, list) or not all(
            isinstance(item, str) and item.strip() for item in roots
        ):
            raise InstallError(f"{label} hooks.supervisor_code_roots must be a string list")
    return data


def _merge_config(existing: dict, legacy: dict) -> dict:
    """Fill missing keys from legacy; present user values, including lists, win."""
    result = copy.deepcopy(existing)
    for key, value in legacy.items():
        if key == "schema_version":
            continue
        if key not in result:
            result[key] = copy.deepcopy(value)
        elif isinstance(result[key], dict) and isinstance(value, dict):
            result[key] = _merge_config(result[key], value)
    return result


def _empty_config() -> dict:
    """Return the un-enabled first-install shape; explicit [] means protection is off."""
    return {
        "schema_version": 1,
        "agents": {},
        "connections": {},
        "accounts": {"premium_accounts": []},
        "notify": {},
        "hooks": {"frozen_paths": [], "supervisor_code_roots": []},
        "ops": {},
        "board": {},
        "host": {"resident_process_names": [], "resident_process_prefixes": []},
    }


def _has_old_hooks(home: Path) -> bool:
    """Detect an actual prior hook install by its copied scripts, not a bare settings edit."""
    hooks = home / ".claude" / "hooks"
    return any((hooks / name).is_file() for name in HOOKS)


def _has_ops_state_dir(config: dict | None) -> bool:
    if not isinstance(config, dict):
        return False
    ops = config.get("ops")
    return (isinstance(ops, dict) and isinstance(ops.get("state_dir"), str)
            and bool(ops["state_dir"].strip()))


def _trial_read_config(config: dict) -> None:
    """Reject a candidate through the same loader production dispatch uses."""
    overrides = {key: config[key] for key in ("agents", "connections") if key in config}
    try:
        from agy_task import agent_config
        agent_config.load_agent_config(local_overrides=overrides)
    except Exception as exc:
        raise InstallError(f"candidate local configuration failed runtime read: {exc}") from exc


def _config_paths(home: Path) -> tuple[Path, Path]:
    folder = home.joinpath(*CONFIG_DIR)
    return folder / "local.json", folder / "legacy-local.json"


def same_path(text: str, script: Path) -> bool:
    """Return True when text names script; slashes unified, case-insensitive on Windows."""
    try:
        left = Path(text.replace("\\", "/")).expanduser().resolve()
    except (OSError, ValueError, RuntimeError):
        return False
    right = script.expanduser().resolve()
    if WINDOWS:
        return left.as_posix().casefold() == right.as_posix().casefold()
    return left.as_posix() == right.as_posix()


def words_of(command: str):
    """Split a hook command; None when it cannot be parsed."""
    try:
        return shlex.split(str(command), posix=not WINDOWS)
    except ValueError:
        return None


def mentions_script(command: str, script: Path) -> bool:
    """Return True when command mentions script anywhere, whatever the launcher or options."""
    words = words_of(command)
    return bool(words) and any(same_path(word.strip("\"'"), script) for word in words if word.strip("\"'"))


def exact_command(command: str, script: Path) -> bool:
    """Return True when command is exactly <python interpreter> <script> and nothing else."""
    words = words_of(command)
    if not words or len(words) != 2:
        return False
    interpreter = Path(words[0].strip("\"'").replace("\\", "/")).name.lower()
    return interpreter in INTERPRETERS and same_path(words[1].strip("\"'"), script)


def migrate_command(command: str, script: Path) -> str:
    """Return a plain installer command updated to this platform's interpreter.

    Old POSIX installs wrote ``python "<script>"`` even where only ``python3`` exists. Only the
    strict ``<interpreter> <script>`` shape is rewritten; options, env prefixes, compound commands
    and other launchers are returned unchanged so a user edit is never touched. Windows keeps its
    existing ``python`` command.
    """
    target = platform_ops.python_command()
    words = words_of(command)
    if target == "python" or not words or len(words) != 2:
        return command
    interpreter = Path(words[0].strip("\"'").replace("\\", "/")).name.lower()
    if interpreter != "python" or not same_path(words[1].strip("\"'"), script):
        return command
    return f'{target} "{script.as_posix()}"'


def covers_all(matcher) -> bool:
    """Return True when matcher triggers for every tool."""
    return matcher in (None, "", "*")


def merged_matcher(matcher, extras):
    """Return matcher widened to cover extras; `*` absorbs everything."""
    if covers_all(matcher):
        return matcher
    tools = [t.strip() for t in str(matcher).split("|") if t.strip()]
    for extra in extras:
        if covers_all(extra):
            return "*"
        for tool in str(extra).split("|"):
            tool = tool.strip()
            if tool and tool not in tools:
                tools.append(tool)
    return "|".join(tools)


def hook_entry(script: Path, matcher: str) -> dict:
    """Return one installer-shaped hook entry for script."""
    interpreter = platform_ops.python_command()
    return {"matcher": matcher,
            "hooks": [{"type": "command", "command": f'{interpreter} "{script.as_posix()}"', "timeout": 10}]}


def names_script(command: str, script: Path, home: Path) -> bool:
    """Return True when command names script, expanding a leading ~/ against home.

    The Stop hook is written by hand as ``~/.local/bin/compass-stop-guard``, so a plain
    :func:`same_path` check against the installing home would miss it in a test home.
    """
    words = words_of(command)
    if not words:
        return False
    for word in words:
        text = word.strip("\"'")
        if text.startswith("~/"):
            text = str(home) + text[1:]
        if same_path(text, script):
            return True
    return False


def stop_entry(script: Path) -> dict:
    """Return one Stop hook entry that runs a shell waiter directly."""
    return {"hooks": [{"type": "command", "command": f'"{script.as_posix()}"', "timeout": 30}]}


def register_stop(entries: list, script: Path, home: Path) -> None:
    """Add a Stop hook for script unless an existing hook already runs it.

    Any mention counts, including the hand-written ``~/`` form and extra arguments, so a
    second install never adds a duplicate.
    """
    if any(names_script(h.get("command", ""), script, home) for e in entries for h in e.get("hooks", [])):
        return
    entries.append(stop_entry(script))


def install_shell_hooks(home: Path, stamp: str, changes: list) -> Path:
    """Copy the POSIX waiter scripts from this folder into home/.local/bin.

    Args:
        home: The user's home folder.
        stamp: Backup suffix shared with the Python hooks.
        changes: List of change lines to append to.

    Returns:
        The installed compass-stop-guard path, for the Stop hook command.
    """
    bindir = home / ".local" / "bin"
    bindir.mkdir(parents=True, exist_ok=True)
    for name in SHELL_HOOKS:
        src = Path(__file__).with_name(name)
        dst = bindir / name
        if dst.exists() and dst.read_bytes() == src.read_bytes():
            if dst.stat().st_mode & 0o111:
                continue
            dst.chmod(0o755)
            changes.append(f"made {name} executable")
            continue
        backup(dst, stamp)
        shutil.copy2(src, dst)
        dst.chmod(0o755)
        changes.append(f"copied {name} to ~/.local/bin")
    return bindir / STOP_GUARD


def register(entries: list, script: Path, matcher: str, required=None) -> None:
    """Register script in entries, collapsing duplicates into the first strict hook.

    A mention of script only suppresses adding a registration. Every change below uses the strict
    exact-command test: a hook that merely mentions script is left untouched, matcher included, and
    is never the one dropped. When only mentions exist, nothing is added or changed. The surviving
    strict command is migrated from a legacy ``python`` to the platform interpreter on POSIX. When
    the first strict hook is shared with other hooks, it moves to its own entry so the others keep
    their matcher; the new entry keeps the original matcher plus required and covered tools.
    """
    found = [(e, h) for e in entries for h in e.get("hooks", []) if mentions_script(h.get("command", ""), script)]
    if not found:
        entries.append(hook_entry(script, matcher))
        return
    strict = [(e, h) for e, h in found if exact_command(h.get("command", ""), script)]
    if not strict:
        return
    owner, first = strict[0]
    first["command"] = migrate_command(first.get("command", ""), script)
    extras = [required] if required is not None else []
    for entry, hook in strict[1:]:
        extras.append(entry.get("matcher"))
        entry["hooks"] = [h for h in entry["hooks"] if h is not hook]
        if not entry["hooks"]:
            entries[:] = [e for e in entries if e is not entry]
    target = merged_matcher(owner.get("matcher"), extras)
    others = [h for h in owner.get("hooks", []) if h is not first]
    if others:
        if target != owner.get("matcher"):
            owner["hooks"] = [h for h in owner["hooks"] if h is not first]
            entries.append({"matcher": target, "hooks": [first]})
    elif target != owner.get("matcher"):
        owner["matcher"] = target


def _copy_module(src: Path, dst: Path, stamp: str, changes: list) -> None:
    dst.parent.mkdir(parents=True, exist_ok=True)
    if dst.exists() and dst.read_bytes() == src.read_bytes():
        return
    backup(dst, stamp)
    shutil.copy2(src, dst)
    changes.append(f"copied {src.name}")


def _prepare_config(home: Path, legacy_values: dict | None, stamp: str, changes: list) -> None:
    """Write the snapshot and main config before any hook is replaced."""
    main_path, snapshot_path = _config_paths(home)
    existing = _read_json(main_path, "local.json")
    if existing is not None:
        _validate_config(existing, "local.json", require_frozen=False)
    legacy = None
    if legacy_values is not None:
        legacy = _validate_config(copy.deepcopy(legacy_values), "legacy migration input", require_frozen=True)

    if _has_old_hooks(home):
        if legacy is None and existing is None:
            raise InstallError(
                "old hooks are installed but no verifiable legacy migration input was provided"
            )
        if legacy is not None and not (_has_ops_state_dir(legacy) or _has_ops_state_dir(existing)):
            raise InstallError(
                "old hooks are installed; the migration input is missing ops.state_dir; "
                "add ops.state_dir with the old ops state directory and rerun"
            )

    if legacy is not None:
        merged = _merge_config(existing, legacy) if existing is not None else copy.deepcopy(legacy)
        _validate_config(merged, "migrated local.json", require_frozen=True)
        _trial_read_config(merged)
        if not snapshot_path.exists():
            _atomic_write(snapshot_path, json.dumps(merged, indent=2, ensure_ascii=False) + "\n")
            _chmod(home.joinpath(*CONFIG_DIR), 0o700)
            changes.append("wrote compatibility snapshot")
        if existing is None or merged != existing:
            backup(main_path, stamp)
            _atomic_write(main_path, json.dumps(merged, indent=2, ensure_ascii=False) + "\n")
            changes.append("wrote local.json from migration input")
        return

    if existing is not None:
        return
    fresh = _empty_config()
    _trial_read_config(fresh)
    if not snapshot_path.exists():
        _atomic_write(snapshot_path, json.dumps(fresh, indent=2, ensure_ascii=False) + "\n")
        _chmod(home.joinpath(*CONFIG_DIR), 0o700)
        changes.append("wrote compatibility snapshot")
    _atomic_write(main_path, json.dumps(fresh, indent=2, ensure_ascii=False) + "\n")
    changes.append("wrote unconfigured local.json")


def _try_lock(stream) -> bool:
    """Take a non-blocking exclusive lock; False when another install holds it."""
    try:
        if os.name == "nt":
            import msvcrt
            if stream.tell() == 0:
                stream.write(b"\0")
                stream.flush()
            stream.seek(0)
            msvcrt.locking(stream.fileno(), msvcrt.LK_NBLCK, 1)
        else:
            import errno
            import fcntl
            try:
                fcntl.flock(stream.fileno(), fcntl.LOCK_EX | fcntl.LOCK_NB)
            except OSError as exc:
                if exc.errno in (errno.EACCES, errno.EAGAIN):
                    return False
                raise
    except OSError as exc:
        if getattr(exc, "errno", None) in (11, 13):
            return False
        raise
    return True


def _unlock(stream) -> None:
    if os.name == "nt":
        import msvcrt
        stream.seek(0)
        msvcrt.locking(stream.fileno(), msvcrt.LK_UNLCK, 1)
    else:
        import fcntl
        fcntl.flock(stream.fileno(), fcntl.LOCK_UN)


def install(home: Path, *, legacy_values: dict | None = None) -> list[str]:
    """Install hooks and settings under home/.claude after migrating local values.

    Args:
        home: The user's home folder.
        legacy_values: Complete local-config document prepared by the supervisor. When a
            prior hook install exists this is required; a fresh home gets empty fields.

    Returns:
        One line per change made.

    Raises:
        InstallError: On a concurrent install, missing migration input, or bad config.
    """
    home = Path(home)
    libdir = home / ".local" / "lib" / "compass"
    libdir.mkdir(parents=True, exist_ok=True)
    _chmod(libdir, 0o700)
    lock_path = libdir / "install.lock"
    with open(lock_path, "a+b") as lock:
        if not _try_lock(lock):
            raise InstallError("another installation is already running for this home")
        try:
            return _install_locked(home, legacy_values, libdir)
        finally:
            _unlock(lock)


def _install_locked(home: Path, legacy_values: dict | None, libdir: Path) -> list[str]:
    stamp = time.strftime("%Y%m%d-%H%M%S")
    changes: list[str] = []
    _prepare_config(home, legacy_values, stamp, changes)
    claude = home / ".claude"
    hooks = claude / "hooks"
    hooks.mkdir(parents=True, exist_ok=True)
    _copy_module(LOCAL_MODULE, hooks / LOCAL_MODULE.name, stamp, changes)
    for module in (LOCAL_MODULE, _SCRIPTS / "compass_unread.py", _SCRIPTS / "board_storage.py"):
        _copy_module(module, libdir / module.name, stamp, changes)
    marker = libdir / REQUIRED_MARKER
    text = "this install requires local.json or legacy-local.json\n"
    if not marker.exists() or marker.read_text(encoding="utf-8") != text:
        _atomic_write(marker, text)
        changes.append("wrote local-required marker")
    scripts_marker = libdir / "scripts-root"
    scripts_text = _SCRIPTS.resolve().as_posix() + "\n"
    if not scripts_marker.exists() or scripts_marker.read_text(encoding="utf-8") != scripts_text:
        _atomic_write(scripts_marker, scripts_text)
        changes.append("wrote scripts-root marker")

    card = hooks / "compass-core-card.md"
    srcs = [Path(__file__).with_name(n) for n in HOOKS] + list(SHARED)
    for src, dst in [(p, hooks / p.name) for p in srcs] + [(CORE_CARD, card)]:
        _copy_module(src, dst, stamp, changes)

    settings_path = claude / "settings.json"
    settings = _read_json(settings_path, "settings.json") or {}
    before = json.dumps(settings, sort_keys=True)
    env = settings.setdefault("env", {})
    for key, value in ENV.items():
        env.setdefault(key, value)
    registered = settings.setdefault("hooks", {})
    register(registered.setdefault("PermissionRequest", []), hooks / "permission.py", "*", required="*")
    register(registered.setdefault("PreToolUse", []), hooks / "guard.py", "*")
    register(registered.setdefault("PostToolUse", []), hooks / "after.py", "*", required="*")
    session_matcher = "|".join(SESSION_SOURCES)
    register(registered.setdefault("SessionStart", []), hooks / "reread.py",
             session_matcher, required=session_matcher)
    if platform_ops.sys.platform != "win32":
        stop_guard = install_shell_hooks(home, stamp, changes)
        register_stop(registered.setdefault("Stop", []), stop_guard, home)
    if json.dumps(settings, sort_keys=True) != before:
        backup(settings_path, stamp)
        settings_path.write_text(json.dumps(settings, indent=2, ensure_ascii=False) + "\n", encoding="utf-8")
        changes.append("updated settings.json (env + hooks)")
    return changes


def _legacy_from_file(path: Path) -> dict:
    try:
        data = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, UnicodeError, ValueError) as exc:
        raise InstallError(f"cannot read --legacy-input {path.name}") from exc
    if not isinstance(data, dict):
        raise InstallError("legacy input root must be an object")
    return data


def main() -> None:
    """Parse arguments and install."""
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--home", type=Path, default=Path.home(), help="Home folder to install into.")
    parser.add_argument("--legacy-input", type=Path, default=None,
                        help="JSON file with the complete local-config migration values.")
    args = parser.parse_args()
    try:
        legacy = _legacy_from_file(args.legacy_input) if args.legacy_input is not None else None
        for line in install(args.home, legacy_values=legacy) or ["already up to date"]:
            print(line)
    except (InstallError, OSError) as exc:
        print(f"Error: {exc}", file=sys.stderr)
        raise SystemExit(1)


if __name__ == "__main__":
    main()
