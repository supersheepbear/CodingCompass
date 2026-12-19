"""Wait, result, concurrency, integration, and validation for LocalOperations."""

from pathlib import Path
import json
import os
import re
import shlex
import subprocess
import sys
import time

from ..agent_config import get_agent_limits
from ..model_policy import TERMINAL_STATUSES
from ..run_folders import is_pid_alive
from .. import batch_validation
from .errors import BatchError
from .state import _safe_slug


class LocalValidationMixin:
    def _effective_binding_run(self, run_id: str) -> str:
        try:
            binding = self.review_binding(run_id)
        except AttributeError:
            return run_id
        if binding.get("state") == "pending":
            timeout = self.options.wait_timeout if self.options.wait_timeout is not None else 120.0
            deadline = time.monotonic() + timeout
            while binding.get("state") == "pending" and time.monotonic() < deadline:
                time.sleep(0.05)
                binding = self.review_binding(run_id)
            if binding.get("state") == "pending":
                raise BatchError(
                    f"Review handoff for '{run_id}' is pending; recovery is not complete"
                )
        return binding.get("run_id") or run_id

    def wait_any(self, run_ids: list[str]) -> tuple[str, str]:
        if not run_ids:
            raise BatchError("wait_any called with no runs")
        logical_ids = list(dict.fromkeys(run_ids))
        bindings = {run_id: self.review_binding(run_id) for run_id in logical_ids}
        effective_by_logical = {
            run_id: binding.get("run_id") or run_id for run_id, binding in bindings.items()
        }
        timeout = self.options.wait_timeout if self.options.wait_timeout is not None else 120.0
        deadline = time.monotonic() + timeout
        while True:
            effective_ids = list(dict.fromkeys(effective_by_logical.values()))
            argv = [
                sys.executable,
                str(self.script),
                "wait",
                "--any",
                "--no-watch",
                "--poll",
                "1s",
                "--start-grace",
                "30s",
                "--runs-dir",
                str(self.runs_dir),
                "--id",
                *effective_ids,
            ]
            if self.options.wait_timeout is not None:
                argv += ["--timeout", str(self.options.wait_timeout)]
            wait_timeout = None
            if self.options.wait_timeout is not None:
                wait_timeout = max(120.0, self.options.wait_timeout + 120.0)
            result = self._run(argv, timeout=wait_timeout)
            match = re.search(r"(?m)^\[([^\]]+)\]\s+(\S+)", result.stdout or "")
            if result.returncode != 0 or not match:
                raise BatchError(f"wait failed: {self._tail(result)}")
            matched = match.group(1)
            status = match.group(2)
            logical = next(
                (run_id for run_id in logical_ids if effective_by_logical[run_id] == matched),
                matched,
            )
            binding = self.review_binding(logical)
            new_effective = binding.get("run_id") or logical
            if new_effective != effective_by_logical[logical]:
                effective_by_logical[logical] = new_effective
                continue
            if binding.get("state") == "pending":
                if status in TERMINAL_STATUSES | {"MISSING"}:
                    if time.monotonic() >= deadline:
                        raise BatchError(
                            f"Review handoff for '{logical}' is pending; recovery is not complete"
                        )
                    time.sleep(0.05)
                    continue
            return logical, status

    def run_result(self, run_id: str) -> dict:
        effective = self._effective_binding_run(run_id)
        try:
            data = self._read_run_result(effective)
        except AttributeError:
            data = LocalValidationMixin._read_run_result(self, effective)
        data["effective_run_id"] = effective
        return data

    def _read_run_result(self, run_id: str) -> dict:
        run_dir = self.runs_dir / run_id
        # finalize() publishes a preliminary result before post_turn() commits.
        # run.json becomes terminal only after the final result has been copied.
        timeout = self.options.wait_timeout if self.options.wait_timeout is not None else 120.0
        deadline = time.monotonic() + timeout
        metadata = run_dir / "run.json"
        run = {}
        while metadata.is_file():
            try:
                run = json.loads(metadata.read_text(encoding="utf-8"))
            except (OSError, ValueError):
                run = {"latest_status": "RUNNING"}  # a concurrent write; retry
            if run.get("latest_status") != "RUNNING":
                break
            host_pid = run.get("host_pid")
            if host_pid and not is_pid_alive(int(host_pid)):
                raise BatchError(f"Run '{run_id}' host stopped before final result publication")
            if time.monotonic() >= deadline:
                raise BatchError(f"Run '{run_id}' final result publication timed out")
            time.sleep(0.05)

        # Top-level result.json can still describe the preceding repair turn.
        path = run_dir / "result.json"
        turns = run_dir / "turns"
        numbered = []
        if turns.is_dir():
            numbered = sorted((d for d in turns.iterdir() if d.is_dir() and d.name.isdigit()),
                              key=lambda d: int(d.name))
            turn_count = max(int(run.get("turn_count", 1)),
                             int(numbered[-1].name) if numbered else 1)
            path = turns / f"{turn_count:03d}" / "result.json"
        try:
            data = json.loads(path.read_text(encoding="utf-8"))
        except Exception:
            return {"status": "MISSING", "report": str(path)}
        latest_status = str(run.get("latest_status") or "").strip().upper()
        if latest_status and latest_status != "SUCCESS":
            data["status"] = latest_status
        if (data.get("status") == "SUCCESS" and not data.get("auto_commit")
                and run.get("group") == "batch" and run.get("branch") == f"task/{run_id}"):
            # A no-op repair has no new auto_commit; retain this worker's earlier
            # commit only when Git confirms it still belongs to the task branch.
            for previous in reversed(numbered):
                if previous / "result.json" == path:
                    continue
                try:
                    prior = json.loads((previous / "result.json").read_text(encoding="utf-8"))
                except (OSError, ValueError):
                    continue
                candidate = prior.get("auto_commit")
                if not candidate:
                    continue
                branch = f"refs/heads/{run['branch']}"
                ancestor = self._run(["git", "-C", str(self.repo), "merge-base",
                                      "--is-ancestor", str(candidate), branch])
                if ancestor.returncode == 0:
                    data["auto_commit"] = self._git("rev-parse", branch)
                    break
        data["report"] = str(path.resolve())
        return data

    def run_profile(self, run_id: str) -> str:
        try:
            data = json.loads((self.runs_dir / run_id / "run.json").read_text(encoding="utf-8"))
            return str(data.get("profile") or "")
        except Exception:
            return ""

    def can_spawn(self, agent: str, active: list[dict]) -> tuple[bool, str]:
        try:
            limits = get_agent_limits(agent)
        except Exception as exc:
            raise BatchError(f"Cannot read agent limits for '{agent}': {exc}")
        same_agent = [entry for entry in active if entry.get("agent") == agent]
        max_agent = limits.get("max_parallel", 4)
        if len(same_agent) >= max_agent:
            return False, f"agent '{agent}' reached max_parallel {max_agent}"
        if agent == "codex":
            profiles = limits.get("profiles") or []
            max_profile = limits.get("max_per_profile") or 2
            if profiles:
                counts = {profile: 0 for profile in profiles}
                for entry in same_agent:
                    profile = entry.get("profile") or ""
                    if profile in counts:
                        counts[profile] += 1
                if min(counts.values()) >= max_profile:
                    return False, f"all codex profiles reached max_per_profile {max_profile}"
        return True, ""

    def _noop_test(self) -> str:
        if os.name == "nt":
            return subprocess.list2cmdline([sys.executable, "-c", "pass"])
        return f"{shlex.quote(sys.executable)} -c pass"

    def integrate(self, ticket) -> tuple[int, str, str]:
        progress = getattr(self, "_progress", {}).get(ticket.id, {})
        branch = progress.get("branch") or f"task/batch-{self.batch_id}-{_safe_slug(ticket.id)}"
        head_before = self.integration_head()
        ancestor = self._run(["git", "-C", str(self.repo), "merge-base", "--is-ancestor", branch, "HEAD"])
        if ancestor.returncode == 0:
            base = self._run(["git", "-C", str(self.repo), "merge-base", branch, "HEAD"]).stdout.strip()
            return 0, head_before, base
        base_result = self._run(["git", "-C", str(self.repo), "merge-base", branch, "HEAD"])
        base = base_result.stdout.strip() if base_result.returncode == 0 else head_before
        argv = [
            sys.executable,
            str(self.script),
            "integrate",
            "--worktree",
            str(self.repo),
            "--branch",
            branch,
            "--why",
            f"batch {self.batch_id} ticket {ticket.id}",
            "--into",
            self.options.into,
            "--keep",
            "--test-cmd",
            self._noop_test(),
        ]
        result = self._run(argv, timeout=300)
        head_after = self.integration_head() if result.returncode == 0 else head_before
        if result.returncode != 0 and self.options.verbose:
            print(self._tail(result, 8))
        return result.returncode, head_after, base

    def validate(self, ticket, sha: str):
        try:
            return batch_validation.validate_frozen(
                self.repo,
                sha,
                records_dir=self.records_dir,
                kind=f"ticket-{ticket.id}",
                root=self.validation_root,
                probe_cmd=self.options.probe_cmd,
                smoke_cmd=self.options.smoke_cmd,
            )
        except batch_validation.ValidationError as exc:
            raise BatchError(str(exc))

    def release(self, sha: str):
        try:
            return batch_validation.release_once(
                self.repo,
                sha,
                records_dir=self.records_dir,
                root=self.validation_root,
                full_test_cmd=self.options.full_test_cmd,
            )
        except batch_validation.ValidationError as exc:
            raise BatchError(str(exc))
