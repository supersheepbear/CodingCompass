#!/usr/bin/env python3
"""Live Command Code probe; run from a checkout with Command Code credentials."""
from pathlib import Path
import subprocess
import tempfile

from agy_task.agent_config import resolve_agent_model
from agy_task.backends.commandcode import CommandCodeBackend


def main():
    repo = Path(__file__).resolve().parents[3]
    reason = ""
    passed = False
    with tempfile.TemporaryDirectory(prefix="commandcode-worktree-") as temp:
        root = Path(temp)
        worktree, run_dir = root / "worktree", root / "run"
        run_dir.mkdir()
        added = False
        guard = None
        try:
            subprocess.run(["git", "-C", str(repo), "worktree", "add", "--detach",
                            str(worktree), "HEAD"], check=True, capture_output=True, timeout=120)
            added = True
            backend = CommandCodeBackend()
            guard = backend.setup_guard(worktree, run_dir, True)
            _, model, info = resolve_agent_model("commandcode")
            prompt = (
                'Use shell_command to run python -c "print(4242)" > commandcode-shell.txt '
                'in the current directory. Then use the write_file tool to write exactly '
                'worktree-write-ok into commandcode-write.txt. Do both actions now.'
            )
            # Use agy-task's --yolo launch and its project deny rules unchanged.
            cmd = backend.build_cmd(prompt, None, None, 180, model, info.get("effort"),
                                    worktree, run_dir, run_dir)
            result = subprocess.run(cmd, cwd=worktree, capture_output=True, text=True,
                                    encoding="utf-8", errors="replace", timeout=180)
            shell_file = worktree / "commandcode-shell.txt"
            write_file = worktree / "commandcode-write.txt"
            # Shell redirection may produce UTF-16 on Windows PowerShell.
            raw = shell_file.read_bytes() if shell_file.exists() else b""
            shell_text = raw.decode("utf-16" if raw.startswith((b"\xff\xfe", b"\xfe\xff")) else "utf-8-sig")
            passed = (result.returncode == 0 and shell_text.strip() == "4242"
                      and write_file.exists()
                      and write_file.read_text(encoding="utf-8").strip() == "worktree-write-ok")
            if not passed:
                reason = f"exit={result.returncode}; shell/write evidence missing or incorrect"
                detail = (result.stderr or result.stdout).strip().splitlines()
                if detail:
                    reason += f"; {detail[0][:200]}"
        except Exception as exc:
            reason = f"{type(exc).__name__}: {exc}"
        finally:
            try:
                if guard:
                    guard.cleanup()
                if added:
                    subprocess.run(["git", "-C", str(repo), "worktree", "remove", "--force",
                                    str(worktree)], check=True, capture_output=True, timeout=120)
            except Exception as exc:
                passed = False
                reason += f"; cleanup: {exc}"
    print("PASS" if passed else "FAIL: " + " ".join(reason.splitlines()))
    return 0 if passed else 1


if __name__ == "__main__":
    raise SystemExit(main())
