"""Dependency-aware batch orchestration."""

from ..ship_review_checks import _sha_matches
from .errors import BatchError
from .local import LocalOperations
from .manifest import BatchOptions, Ticket
from .operations import BatchOperations
from .state import BatchState, _safe_slug
from .review import review_verdict


class BatchOrchestrator:
    def __init__(self, options: BatchOptions, tickets: list[Ticket], state: BatchState, ops: BatchOperations):
        self.options = options
        self.tickets = {ticket.id: ticket for ticket in tickets}
        self.order = [ticket.id for ticket in tickets]
        self.state = state
        self.ops = ops
        if isinstance(ops, LocalOperations):
            ops._progress = state.data["tickets"]

    @property
    def data(self) -> dict:
        return self.state.data

    def progress(self, ticket_id: str) -> dict:
        return self.data["tickets"][ticket_id]

    def active(self) -> dict:
        return self.data.setdefault("active", {})

    def _all_done(self) -> bool:
        return all(self.progress(ticket_id)["status"] == "done" for ticket_id in self.order)

    def _deps_done(self, ticket: Ticket) -> bool:
        return all(self.progress(dep)["status"] == "done" for dep in ticket.deps)

    def _pending_reviews(self) -> list[str]:
        return [ticket_id for ticket_id in self.order if self.progress(ticket_id)["status"] == "review_pending"]

    def _start_pending_reviews(self) -> bool:
        started = False
        for ticket_id in self._pending_reviews():
            ticket = self.tickets[ticket_id]
            progress = self.progress(ticket_id)
            seats = self.ops.review_seats(ticket)
            needed = len(seats)
            if len(self.active()) + needed > self.options.max_parallel:
                continue
            if not all(self.ops.can_spawn(seat_agent, list(self.active().values()))[0] for seat_agent, _ in seats):
                continue
            round_no = int(progress.get("review_round", 0)) + 1
            progress["review_round"] = round_no
            progress["reviews"] = []
            progress["status"] = "review"
            for index, (seat_agent, seat_model) in enumerate(seats, 1):
                ok, why = self.ops.can_spawn(seat_agent, list(self.active().values()))
                if not ok:
                    self._block(f"ticket {ticket_id}: {why}", ticket_id)
                    return True
                try:
                    run_id = self.ops.spawn_review(
                        ticket,
                        index,
                        round_no,
                        progress.get("base_sha") or "",
                        progress.get("ticket_sha") or "",
                        progress.get("integration_sha") or "",
                    )
                except BatchError as exc:
                    self._block(f"ticket {ticket_id}: {exc}", ticket_id)
                    return True
                try:
                    self.ops.ensure_started(run_id)
                except BatchError as exc:
                    self._block(f"ticket {ticket_id}: {exc}", ticket_id)
                    return True
                profile = self.ops.run_profile(run_id)
                progress["reviews"].append(
                    {
                        "run": run_id,
                        "index": index,
                        "round": round_no,
                        "agent": seat_agent,
                        "model": seat_model,
                        "status": "RUNNING",
                        "verdict": "",
                        "profile": profile,
                        "report": None,
                    }
                )
                self.active()[run_id] = {
                    "ticket": ticket_id,
                    "kind": "review",
                    "index": index,
                    "round": round_no,
                    "agent": seat_agent,
                    "model": seat_model,
                    "profile": profile,
                }
            profiles = [entry.get("profile") for entry in progress["reviews"] if entry.get("profile")]
            progress["review_profile_collision"] = len(profiles) > 1 and len(set(profiles)) < len(profiles)
            if progress["review_profile_collision"]:
                self._block(
                    f"ticket {ticket_id}: reviewers shared profile; decision needed",
                    ticket_id,
                )
                return True
            started = True
        return started

    def _dispatch_ready(self) -> int:
        count = 0
        for ticket_id in self.order:
            ticket = self.tickets[ticket_id]
            progress = self.progress(ticket_id)
            if progress["status"] != "pending" or not self._deps_done(ticket):
                continue
            if len(self.active()) >= self.options.max_parallel:
                break
            try:
                ok, why = self.ops.can_spawn(self.ops.worker_agent, list(self.active().values()))
            except BatchError as exc:
                self._block(f"ticket {ticket_id}: {exc}", ticket_id)
                return count
            if not ok:
                break
            try:
                sha = self.ops.integration_head()
                worktree, branch = self.ops.ensure_worktree(ticket, sha)
                run_id = self.ops.spawn_worker(ticket, worktree, branch, sha)
            except BatchError as exc:
                self._block(f"ticket {ticket_id}: {exc}", ticket_id)
                return count
            profile = self.ops.run_profile(run_id)
            progress.update(
                status="running",
                worker_run=run_id,
                worktree=str(worktree),
                branch=branch,
                profile=profile,
            )
            self.active()[run_id] = {
                "ticket": ticket_id,
                "kind": "worker",
                "agent": self.ops.worker_agent,
                "profile": profile,
            }
            count += 1
        return count

    def _repair(self, ticket_id: str, reason: str, report: str | None) -> None:
        progress = self.progress(ticket_id)
        if progress.get("repairs", 0) >= 1:
            self._block(f"ticket {ticket_id}: repair already attempted; {reason}", ticket_id)
            return
        run_id = progress.get("worker_run")
        if not run_id:
            self._block(f"ticket {ticket_id}: no original worker to resume; {reason}", ticket_id)
            return
        progress["repairs"] = int(progress.get("repairs", 0)) + 1
        brief = self.state.path.parent / "briefs" / f"{_safe_slug(ticket_id)}-repair{progress['repairs']}.md"
        brief.parent.mkdir(parents=True, exist_ok=True)
        brief.write_text(
            "\n".join(
                [
                    f"Ticket {ticket_id} needs one repair.",
                    f"Failure: {reason}",
                    f"Report: {report or 'not available'}",
                    "Fix only that failure, then stop so the batch can re-integrate and re-review.",
                    "",
                ]
            ),
            encoding="utf-8",
        )
        progress["status"] = "repairing"
        progress["reason"] = reason
        progress["report"] = report
        try:
            self.ops.resume_worker(self.tickets[ticket_id], run_id, brief)
        except BatchError as exc:
            self._block(f"ticket {ticket_id}: {exc}", ticket_id)
            return
        self.active()[run_id] = {
            "ticket": ticket_id,
            "kind": "repair",
            "agent": self.ops.worker_agent,
            "profile": progress.get("profile") or "",
        }

    def _handle_worker(self, ticket_id: str, run_id: str, status: str) -> None:
        ticket = self.tickets[ticket_id]
        progress = self.progress(ticket_id)
        result = self.ops.run_result(run_id)
        actual = str(result.get("status") or status).upper()
        if actual != "SUCCESS":
            self._repair(ticket_id, f"worker {actual}", result.get("report"))
            return
        ticket_sha = result.get("auto_commit")
        if not ticket_sha:
            self._repair(ticket_id, "worker produced no commit", result.get("report"))
            return
        progress["ticket_sha"] = ticket_sha
        rc, head, base = self.ops.integrate(ticket)
        if rc == 4:
            self._repair(ticket_id, "integration tests failed", result.get("report"))
            return
        if rc != 0:
            self._block(f"ticket {ticket_id}: integration failed (exit {rc})", ticket_id)
            return
        progress["integrated"] = True
        progress["integration_sha"] = head
        progress["base_sha"] = base
        self.data["integration_sha"] = head
        validation = self.ops.validate(ticket, head)
        progress["validation_record"] = validation.record_path
        if not validation.ok:
            self._repair(ticket_id, validation.reason or "validation failed", validation.report_path)
            return
        progress["status"] = "review_pending"

    def _handle_review(self, ticket_id: str, run_id: str, status: str, info: dict) -> None:
        ticket = self.tickets[ticket_id]
        progress = self.progress(ticket_id)
        round_no = int(info.get("round", progress.get("review_round", 1)))
        entry = next((item for item in progress.get("reviews", []) if item.get("run") == run_id), None)
        if entry is None:
            return
        result = self.ops.run_result(run_id)
        actual = str(result.get("status") or status).upper()
        entry["status"] = actual
        verdict = review_verdict(result.get("response") or "")
        recorded_sha = str(result.get("head_sha") or result.get("commit_sha") or result.get("reviewed_sha") or "").strip()
        expected_sha = str(progress.get("integration_sha") or progress.get("ticket_sha") or "").strip()
        if not recorded_sha or (expected_sha and not _sha_matches(recorded_sha, expected_sha)):
            verdict = "BLOCK"
        entry["verdict"] = verdict
        entry["report"] = result.get("report")
        round_entries = [item for item in progress.get("reviews", []) if int(item.get("round", 0)) == round_no]
        if any(item.get("status") == "RUNNING" for item in round_entries):
            return
        if all(item.get("status") == "SUCCESS" and item.get("verdict") == "PASS" for item in round_entries):
            progress["status"] = "done"
            progress["reason"] = None
            return
        report = next(
            (item.get("report") for item in round_entries if item.get("status") != "SUCCESS" or item.get("verdict") != "PASS"),
            None,
        )
        self._repair(ticket_id, "review blocked", report)

    def _handle(self, run_id: str, info: dict, status: str) -> None:
        ticket_id = info.get("ticket")
        if not ticket_id:
            return
        if info.get("kind") == "review":
            self._handle_review(ticket_id, run_id, status, info)
        else:
            self._handle_worker(ticket_id, run_id, status)

    def _block(self, reason: str, ticket_id: str | None) -> None:
        self.data["result"] = "BLOCKED"
        self.data["decision"] = reason
        if ticket_id:
            progress = self.progress(ticket_id)
            progress["status"] = "blocked"
            progress["reason"] = reason

    def _finalize(self) -> int:
        try:
            sha = self.ops.integration_head()
            result = self.ops.release(sha)
        except BatchError as exc:
            self._block(f"final validation failed: {exc}", None)
            return 2
        self.data["final_sha"] = sha
        self.data["release"] = {"sha": sha, "status": result.status, "record": result.record_path}
        if not result.ok:
            self._block(f"final full test failed at {sha}; a new SHA is required before re-validation", None)
            return 2
        self.data["result"] = "SUCCESS"
        self.data["decision"] = None
        return 0

    def run(self) -> int:
        while True:
            if self.data.get("decision"):
                return 2
            if self.data.get("result") == "SUCCESS":
                return 0
            if self._start_pending_reviews():
                self.state.save()
                continue
            active = self.active()
            if active:
                run_id, status = self.ops.wait_any(list(active))
                info = active.pop(run_id, None)
                if info is None:
                    continue
                try:
                    self._handle(run_id, info, status)
                except BatchError as exc:
                    self._block(f"ticket {info.get('ticket')}: {exc}", info.get("ticket"))
                self.state.save()
                continue
            if self._all_done():
                code = self._finalize()
                self.state.save()
                return code
            if self._dispatch_ready():
                self.state.save()
                continue
            self._block("no runnable ticket and no active run", None)
            self.state.save()
            return 2
