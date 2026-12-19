"""Review spawning and worker resume for LocalOperations."""

from pathlib import Path
import json
import subprocess
import sys
import time

from .errors import BatchError
from ..model_policy import model_traits
from ..resume_brief import REVIEW_CONTINUATION_SENTENCE, _goal, _normalize_goal


DEEPSEEK_REVIEW_ANGLES = (
    "关键结果、数据一致性与状态",
    "中断、重启与恢复",
    "老行为不变与能删的代码",
)


class LocalReviewMixin:
    def _review_role(self, ticket, target: str) -> dict:
        try:
            policy = self.review_policy(ticket)
            return model_traits(policy, target)
        except (AttributeError, KeyError, ValueError):
            return {}

    def _review_brief(self, ticket, index: int, round_no: int, base_sha: str, ticket_sha: str, integration_sha: str) -> str:
        seats = self.review_seats(ticket)
        angle = ""
        if 1 <= index <= len(seats):
            target = "/".join(seats[index - 1])
            if self._review_role(ticket, target).get("review_class") == "executor":
                ds_index = sum(
                    1 for seat in seats[:index]
                    if self._review_role(ticket, "/".join(seat)).get("review_class") == "executor"
                )
                angle = DEEPSEEK_REVIEW_ANGLES[(ds_index - 1) % len(DEEPSEEK_REVIEW_ANGLES)]
        why_lines = ["Dependent tickets are released only after every required review passes."]
        if round_no > 1:
            why_lines.extend([
                f"这是续审（第 {round_no} 轮）。Goal 沿用上一轮原文，以本节和 Current state 为准：待审范围 {base_sha}..{ticket_sha}（集成提交 {integration_sha}）。",
                f"续审要求：1. {REVIEW_CONTINUATION_SENTENCE}，重新对整单下结论并核对旧问题是否带出新问题；2. 在本单改动及它直接调用的代码里，列出并补查至少两处上一轮未查到的地方，无关老代码不补查；3. 换角度造反例实跑每个改动分支；4. 禁用“同上”，每条结论附本轮实跑证据；5. 每条发现标明“本单引入”或“改动前就有”（基线上能复现），改动前就有的单列、不判本单 FAIL，除非本单让它变得碰得到或更严重。",
            ])
        return "\n".join(
            [
                "## Goal",
                f"Review ticket {ticket.id} ({ticket.title}) independently, reviewer {index}.",
                "## Why",
                *why_lines,
                "## Current state",
                f"Baseline: {base_sha}; ticket tip: {ticket_sha}; integrated SHA: {integration_sha}; review round: {round_no}.",
                f"HEAD: {integration_sha}",
                "## Completion criteria",
                f"- Inspect only changes in {base_sha}..{ticket_sha}.",
                *([f"- 审查角度：{angle}（先查这个角度，再补查整单）。"] if angle else []),
                "## Validation",
                "breadth: smallest",
                "",
            ]
        )

    def _seat_target(self, ticket, index: int) -> tuple[str, str, int]:
        seats = self.review_seats(ticket)
        if 1 <= index <= len(seats):
            return seats[index - 1][0], seats[index - 1][1], len(seats)
        return self.review_agent, self.review_model, max(len(seats), ticket.reviewers)

    def _read_run_data(self, run_id: str) -> dict | None:
        try:
            data = json.loads((self.runs_dir / run_id / "run.json").read_text(encoding="utf-8"))
        except (OSError, ValueError, TypeError):
            return None
        return data if isinstance(data, dict) else None

    def _activity_slot(self, activity_id: str | None, k: int | None) -> tuple[str | None, dict | None]:
        if not isinstance(activity_id, str) or not activity_id or type(k) is not int:
            return None, None
        try:
            activity = json.loads(
                (self.runs_dir / "_review_activities" / f"{activity_id}.json").read_text(encoding="utf-8")
            )
        except (OSError, ValueError, TypeError):
            return None, None
        if not isinstance(activity, dict):
            return None, None
        slot = (activity.get("slot_runs") or {}).get(str(k))
        return activity.get("activity_id"), slot if isinstance(slot, dict) else None

    def review_binding(self, run_id: str) -> dict:
        """Return the last legal review binding for a logical batch run id."""
        logical = run_id
        current = run_id
        activity_id: str | None = None
        k: int | None = None
        state = "none"
        seen: set[str] = set()
        while True:
            if current in seen:
                raise BatchError(f"Review handoff cycle at run '{current}'")
            seen.add(current)
            data = self._read_run_data(current)
            if data is None:
                return {
                    "logical_run_id": logical, "run_id": current,
                    "activity_id": activity_id, "k": k,
                    "state": "missing" if current == logical else "pending",
                }
            if isinstance(data.get("review_activity_id"), str):
                activity_id = data["review_activity_id"]
            sequence = data.get("review_sequence")
            if isinstance(sequence, dict) and type(sequence.get("k")) is int:
                k = sequence["k"]
            handoff = data.get("review_handoff")
            if not isinstance(handoff, dict):
                return {
                    "logical_run_id": logical, "run_id": current,
                    "activity_id": activity_id, "k": k, "state": state if state != "none" else "bound",
                }
            handoff_activity = handoff.get("activity_id")
            handoff_k = handoff.get("k")
            if isinstance(handoff_activity, str) and handoff_activity:
                if activity_id is not None and handoff_activity != activity_id:
                    raise BatchError(f"Review handoff for '{current}' changes activity")
                activity_id = handoff_activity
            if type(handoff_k) is int:
                if k is not None and handoff_k != k:
                    raise BatchError(f"Review handoff for '{current}' changes seat k")
                k = handoff_k
            observed_activity, slot = self._activity_slot(activity_id, k)
            if observed_activity is not None:
                activity_id = observed_activity
            if slot is not None:
                slot_run = slot.get("run_id")
                if (
                    slot.get("status") == "bound"
                    and isinstance(slot_run, str) and slot_run and slot_run != current
                    and (self.runs_dir / slot_run / "run.json").is_file()
                ):
                    current = slot_run
                    state = "bound"
                    continue
            hstate = str(handoff.get("state") or "pending")
            if hstate == "failed":
                return {
                    "logical_run_id": logical, "run_id": current,
                    "activity_id": activity_id, "k": k, "state": "failed",
                }
            target = handoff.get("new_run_id")
            if hstate == "bound" and isinstance(target, str) and target:
                if not (self.runs_dir / target / "run.json").is_file():
                    return {
                        "logical_run_id": logical, "run_id": current,
                        "activity_id": activity_id, "k": k, "state": "pending",
                    }
                current = target
                state = "bound"
                continue
            return {
                "logical_run_id": logical, "run_id": current,
                "activity_id": activity_id, "k": k, "state": "pending",
            }

    def _can_resume_review(self, run_id: str, seat_agent: str, seat_model: str, brief_text: str) -> bool:
        run_dir = self.runs_dir / run_id
        run_file = run_dir / "run.json"
        if not run_file.is_file():
            return False
        try:
            data = json.loads(run_file.read_text(encoding="utf-8"))
        except Exception:
            return False
        if not (
            isinstance(data, dict)
            and data.get("group") == "review"
            and (data.get("agent") or data.get("backend")) == seat_agent
            and data.get("model") == seat_model
            and data.get("latest_status") == "SUCCESS"
            and isinstance(data.get("conversation_id"), str)
            and data["conversation_id"].strip()
        ):
            return False
        new_goal = _goal(brief_text)
        original = next((p for p in (run_dir / "turns/001/brief.md", run_dir / "brief.md") if p.is_file()), None)
        if new_goal is not None and original is not None:
            try:
                old_goal = _goal(original.read_text(encoding="utf-8"))
            except OSError:
                return False
            if old_goal is not None and _normalize_goal(old_goal) != _normalize_goal(new_goal):
                return False
        return True

    def resume_review(self, ticket, run_id: str, brief: Path, round_no: int, index: int) -> None:
        run_dir = self.runs_dir / run_id
        old_turn = self._turn_count(run_dir)
        argv = [
            sys.executable,
            str(self.script),
            "resume",
            "--id",
            run_id,
            "--brief",
            str(brief),
            "--why",
            f"batch {self.batch_id} review {ticket.id} round {round_no} reviewer {index}",
            "--runs-dir",
            str(self.runs_dir),
        ]
        self._launch_detached(argv, run_dir / "host.log")
        deadline = time.monotonic() + 10.0
        while time.monotonic() < deadline:
            new_turn = self._turn_count(run_dir)
            if new_turn > old_turn and (run_dir / "turns" / f"{new_turn:03d}").is_dir():
                return
            time.sleep(0.02)
        raise BatchError(f"Resume review for '{ticket.id}' seat {index} did not start a new turn")

    def ensure_started(self, run_id: str, timeout: float = 5.0) -> None:
        run_dir = self.runs_dir / run_id
        deadline = time.monotonic() + timeout
        while time.monotonic() < deadline:
            try:
                data = json.loads((run_dir / "run.json").read_text(encoding="utf-8"))
                if data.get("latest_status") == "RUNNING" or (run_dir / "result.json").is_file():
                    return
            except Exception:
                pass
            time.sleep(0.02)
        raise BatchError(f"Run '{run_id}' did not start within {timeout:.0f}s")

    def _worker_ticket_ref(self, ticket) -> str:
        progress = getattr(self, "_progress", {}).get(ticket.id, {})
        run_id = progress.get("worker_run")
        if not run_id:
            raise BatchError(f"Cannot review '{ticket.id}' without its worker run")
        try:
            data = json.loads((self.runs_dir / run_id / "run.json").read_text(encoding="utf-8"))
        except Exception as exc:
            raise BatchError(f"Cannot read worker ticket for '{ticket.id}': {exc}")
        links = data.get("ticket_links") or []
        if not links:
            raise BatchError(f"Worker run '{run_id}' has no ticket link to review")
        link = links[0]
        return f"{link['repo']}#{link['number']}"

    def spawn_review(self, ticket, index: int, round_no: int, base_sha: str, ticket_sha: str, integration_sha: str) -> str:
        seat_agent, seat_model, total_seats = self._seat_target(ticket, index)
        brief_text = self._review_brief(ticket, index, round_no, base_sha, ticket_sha, integration_sha)
        brief = self.briefs_dir / f"{self._slug(ticket.id)}-review{round_no}-{index}.md"
        brief.parent.mkdir(parents=True, exist_ok=True)
        brief.write_text(brief_text, encoding="utf-8")
        if round_no > 1:
            for prev_round in range(round_no - 1, 0, -1):
                cand_id = f"batch-{self.batch_id}-{self._slug(ticket.id)}-review{prev_round}-{index}"
                binding = self.review_binding(cand_id)
                effective = binding.get("run_id") or cand_id
                if self._can_resume_review(effective, seat_agent, seat_model, brief_text):
                    self.resume_review(ticket, effective, brief, round_no, index)
                    return effective
        run_id = f"batch-{self.batch_id}-{self._slug(ticket.id)}-review{round_no}-{index}"
        if (self.runs_dir / run_id / "run.json").is_file():
            return run_id
        ticket_ref = self._worker_ticket_ref(ticket)
        risk_tier = getattr(ticket, "risk", None) or "medium"
        argv = [
            sys.executable,
            str(self.script),
            "spawn",
            "--id",
            run_id,
            "--brief",
            str(brief),
            "--cwd",
            str(self.repo),
            "--why",
            f"batch {self.batch_id} review {ticket.id} round {round_no} reviewer {index}",
            "--detach",
            "--agent",
            seat_agent,
            "--model",
            seat_model,
            "--runs-dir",
            str(self.runs_dir),
            "--ticket",
            ticket_ref,
            "--group",
            "review",
            "--task-role",
            "reviewer",
            "--review-risk",
            risk_tier,
            "--review-activity",
            self._review_activity_id(ticket),
            "--review",
            f"{index}/{total_seats}",
        ]
        result = self._run(argv, timeout=180)
        if result.returncode != 0:
            raise BatchError(f"Cannot spawn review for '{ticket.id}': {self._tail(result)}")
        return run_id

    def _turn_count(self, run_dir: Path) -> int:
        try:
            data = json.loads((run_dir / "run.json").read_text(encoding="utf-8"))
            return int(data.get("turn_count", 1))
        except Exception:
            return 0

    def _launch_detached(self, argv: list[str], log_path: Path) -> None:
        log_path.parent.mkdir(parents=True, exist_ok=True)
        kwargs = {}
        if sys.platform == "win32":
            kwargs["creationflags"] = (
                getattr(subprocess, "CREATE_NO_WINDOW", 0)
                | getattr(subprocess, "CREATE_NEW_PROCESS_GROUP", 0)
            )
        else:
            kwargs["start_new_session"] = True
        with log_path.open("ab") as log:
            subprocess.Popen(
                argv,
                stdin=subprocess.DEVNULL,
                stdout=log,
                stderr=log,
                close_fds=True,
                **kwargs,
            )

    def resume_worker(self, ticket, run_id: str, brief: Path) -> None:
        run_dir = self.runs_dir / run_id
        old_turn = self._turn_count(run_dir)
        argv = [
            sys.executable,
            str(self.script),
            "resume",
            "--id",
            run_id,
            "--brief",
            str(brief),
            "--why",
            f"batch {self.batch_id} repair {ticket.id}",
            "--runs-dir",
            str(self.runs_dir),
        ]
        self._launch_detached(argv, run_dir / "host.log")
        deadline = time.monotonic() + 10.0
        while time.monotonic() < deadline:
            new_turn = self._turn_count(run_dir)
            if new_turn > old_turn and (run_dir / "turns" / f"{new_turn:03d}").is_dir():
                return
            time.sleep(0.02)
        raise BatchError(f"Resume for '{ticket.id}' did not start a new turn")
