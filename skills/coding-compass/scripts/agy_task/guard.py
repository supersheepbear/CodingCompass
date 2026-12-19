"""Workspace safety guard hook installation and cleanup."""

from contextlib import contextmanager
import json
import os
from pathlib import Path
import time
import uuid

from .run_folders import get_git_info
from platform_ops import pid_alive as is_pid_alive

HOOK_SCRIPT_NAME = "agy-guard-hook.py"


@contextmanager
def _guard_lock(lock_file: Path, timeout: float = 10.0):
    start = time.time()
    acquired = False
    lock_file.parent.mkdir(parents=True, exist_ok=True)
    while True:
        try:
            fd = os.open(str(lock_file), os.O_CREAT | os.O_EXCL | os.O_WRONLY)
            os.close(fd)
            acquired = True
            break
        except FileExistsError:
            try:
                st = lock_file.stat()
                if time.time() - st.st_mtime > 10.0:
                    lock_file.unlink(missing_ok=True)
                    continue
            except OSError:
                pass
            if time.time() - start > timeout:
                break
            time.sleep(0.02)
    try:
        yield acquired
    finally:
        if acquired:
            try:
                lock_file.unlink(missing_ok=True)
            except OSError:
                pass


class GuardHookInstaller:
    """Manages workspace-local .agents/hooks.json and git exclude entries with refcounting."""

    def __init__(self, workspace: Path):
        self.workspace = workspace.resolve()
        self.agents_dir = self.workspace / ".agents"
        self.hooks_file = self.agents_dir / "hooks.json"
        self.refcount_file = self.agents_dir / "guard_refcount.json"
        self.lock_file = self.agents_dir / ".guard_refcount.lock"
        scripts_dir = Path(__file__).resolve().parent.parent
        self.guard_script = scripts_dir / HOOK_SCRIPT_NAME
        self.instance_id = uuid.uuid4().hex

        self.created_agents_dir = False
        self.created_hooks_file = False
        self.original_hooks_data: dict | None = None
        self.exclude_file: Path | None = None
        self.added_to_exclude = False

    def _read_refcount_state(self) -> dict:
        if self.refcount_file.exists():
            try:
                return json.loads(self.refcount_file.read_text(encoding="utf-8"))
            except Exception:
                pass
        return {}

    def _write_refcount_state(self, state: dict):
        try:
            self.refcount_file.write_text(
                json.dumps(state, indent=2), encoding="utf-8"
            )
        except Exception:
            pass

    def _get_active_instances(self, state: dict) -> dict:
        instances = state.get("instances", {})
        if not isinstance(instances, dict):
            return {}
        active = {}
        for inst_id, info in instances.items():
            if isinstance(info, dict) and is_pid_alive(info.get("pid", 0)):
                active[inst_id] = info
        return active

    def install(self):
        with _guard_lock(self.lock_file):
            state = self._read_refcount_state()
            active_instances = self._get_active_instances(state)

            if not active_instances:
                if "original_state" not in state or not state["original_state"]:
                    orig = {
                        "created_agents_dir": not self.agents_dir.exists(),
                        "created_hooks_file": not self.hooks_file.exists(),
                        "original_hooks_data": None,
                        "added_to_exclude": False,
                    }
                    if self.hooks_file.exists():
                        try:
                            orig["original_hooks_data"] = json.loads(
                                self.hooks_file.read_text(encoding="utf-8")
                            )
                        except Exception:
                            orig["original_hooks_data"] = {}
                    state["original_state"] = orig

            orig_state = state.get("original_state", {})
            self.created_agents_dir = bool(orig_state.get("created_agents_dir"))
            self.created_hooks_file = bool(orig_state.get("created_hooks_file"))
            self.original_hooks_data = orig_state.get("original_hooks_data")

            # 1. Update or create .agents/hooks.json
            self.agents_dir.mkdir(parents=True, exist_ok=True)
            hooks_data = dict(self.original_hooks_data or {})

            cmd_str = f"python {self.guard_script.as_posix()}"
            hooks_data["agy-guard"] = {
                "PreToolUse": [
                    {
                        "matcher": "*",
                        "hooks": [{"type": "command", "command": cmd_str, "timeout": 15}],
                    }
                ],
                "PostInvocation": [{"type": "command", "command": cmd_str, "timeout": 15}],
                "Stop": [{"type": "command", "command": cmd_str, "timeout": 15}],
            }
            self.hooks_file.write_text(json.dumps(hooks_data, indent=2), encoding="utf-8")

            # 2. Update git exclude if in a git repository/worktree
            _, _, exclude_path = get_git_info(self.workspace)
            if exclude_path:
                self.exclude_file = exclude_path
                try:
                    exclude_path.parent.mkdir(parents=True, exist_ok=True)
                    existing_lines = []
                    if exclude_path.exists():
                        existing_lines = exclude_path.read_text(encoding="utf-8").splitlines()
                    if ".agents/" not in existing_lines and ".agents" not in existing_lines:
                        with open(exclude_path, "a", encoding="utf-8") as f:
                            if existing_lines and existing_lines[-1] != "":
                                f.write("\n")
                            f.write(".agents/\n")
                        orig_state["added_to_exclude"] = True
                        state["original_state"] = orig_state
                except Exception:
                    pass

            self.added_to_exclude = bool(orig_state.get("added_to_exclude"))

            active_instances[self.instance_id] = {
                "pid": os.getpid(),
                "installed_at": time.time(),
            }
            state["instances"] = active_instances
            self._write_refcount_state(state)

    def cleanup(self):
        should_remove_agents_dir = False
        with _guard_lock(self.lock_file):
            state = self._read_refcount_state()
            active_instances = self._get_active_instances(state)

            active_instances.pop(self.instance_id, None)

            remaining_active = {
                inst_id: info
                for inst_id, info in active_instances.items()
                if is_pid_alive(info.get("pid", 0))
            }

            if remaining_active:
                state["instances"] = remaining_active
                self._write_refcount_state(state)
                return

            orig_state = state.get("original_state", {})
            created_hooks_file = orig_state.get("created_hooks_file", self.created_hooks_file)
            original_hooks_data = orig_state.get("original_hooks_data", self.original_hooks_data)
            created_agents_dir = orig_state.get("created_agents_dir", self.created_agents_dir)
            added_to_exclude = orig_state.get("added_to_exclude", self.added_to_exclude)

            # 1. Restore or remove hooks.json
            try:
                if self.hooks_file.exists():
                    if created_hooks_file:
                        self.hooks_file.unlink(missing_ok=True)
                    elif original_hooks_data is not None:
                        self.hooks_file.write_text(
                            json.dumps(original_hooks_data, indent=2), encoding="utf-8"
                        )
            except Exception:
                pass

            # 2. Restore git exclude
            _, _, exclude_path = get_git_info(self.workspace)
            target_exclude = self.exclude_file or exclude_path
            if target_exclude and added_to_exclude and target_exclude.exists():
                try:
                    lines = target_exclude.read_text(encoding="utf-8").splitlines()
                    new_lines = [l for l in lines if l.strip() not in (".agents/", ".agents")]
                    content = "\n".join(new_lines)
                    if content:
                        content += "\n"
                    target_exclude.write_text(content, encoding="utf-8")
                except Exception:
                    pass

            # 3. Remove refcount file
            try:
                self.refcount_file.unlink(missing_ok=True)
            except Exception:
                pass

            should_remove_agents_dir = created_agents_dir

        # 4. Outside lock (lock file is now unlinked): remove .agents if empty
        if should_remove_agents_dir and self.agents_dir.exists():
            try:
                if not any(self.agents_dir.iterdir()):
                    self.agents_dir.rmdir()
            except Exception:
                pass
