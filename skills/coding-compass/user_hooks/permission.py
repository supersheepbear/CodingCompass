"""PermissionRequest hook: answer "deny" instead of showing a dialog nobody will click.

The user often leaves sessions running unattended; a permission dialog then stalls the whole run.
P1 every permission dialog is denied with a reason that says what to do instead.
Create ~/.claude/hooks/state/present while sitting at the computer to get the dialogs back.
"""

import json
import sys
from pathlib import Path

_HOOK_DIR = Path(__file__).resolve().parent
_SCRIPTS_DIR = _HOOK_DIR.parent / "scripts"
sys.path.append(str(_SCRIPTS_DIR))
sys.path.insert(0, str(_HOOK_DIR))
from human_speak_check import with_whole_command_note
try:
    import compass_local
except ImportError:  # loose copy without the shared reader keeps the old defaults
    compass_local = None

REASON = (
    "Denied (P1): this needs a confirmation dialog, and the user is away so nobody would answer it. "
    "Use an alternative that needs no confirmation (for example `git revert -m 1` instead of `git reset --hard`, "
    "a new output folder instead of overwriting). If only the user can decide, leave the question in chat "
    "and carry on with work it does not block."
)


def _home(home: Path | None) -> Path:
    return Path(home) if home is not None else Path.home()


def _present_file(home: Path | None) -> tuple[Path | None, str | None]:
    """Return (configured present marker, error text)."""
    if compass_local is None:
        return _home(home) / ".claude" / "hooks" / "state" / "present", None
    try:
        cfg = compass_local.load_local_config(home)
    except compass_local.LocalConfigError as exc:
        return None, str(exc)
    hooks = cfg.get("hooks") if cfg else None
    if not isinstance(hooks, dict) or "present_file" not in hooks:
        return _home(home) / ".claude" / "hooks" / "state" / "present", None
    value = hooks["present_file"]
    if not isinstance(value, str) or not value.strip():
        return None, "hooks.present_file"
    try:
        return compass_local.local_path(value, _home(home)), None
    except compass_local.LocalConfigError as exc:
        return None, f"hooks.present_file: {exc}"


def decide(event: dict, present: Path | None = None, home: Path | None = None) -> dict | None:
    """Return the hook output for one PermissionRequest event, or None to show the dialog.

    Args:
        event: The PermissionRequest payload from Claude Code.
        present: Marker file override; when it exists the user is at the computer.
        home: Home used to resolve the configured present marker.

    Returns:
        The JSON object to print, or None.
    """
    tool = event.get("tool_name", "")
    if present is None:
        present, error = _present_file(home)
        if error is not None:
            return {"hookSpecificOutput": {"hookEventName": "PermissionRequest", "decision": {
                "behavior": "deny",
                "message": with_whole_command_note(
                    f"{REASON} (tool: {tool}; local configuration error: {error})"
                )}}}
    if present.exists():
        return None
    return {"hookSpecificOutput": {"hookEventName": "PermissionRequest",
                                   "decision": {"behavior": "deny", "message": with_whole_command_note(
                                       f"{REASON} (tool: {tool})")}}}


def main() -> None:
    """Read the event from stdin and print the decision."""
    try:
        event = json.load(sys.stdin)
    except (json.JSONDecodeError, ValueError):
        event = {}
    result = decide(event)
    if result:
        print(json.dumps(result))


if __name__ == "__main__":
    main()
