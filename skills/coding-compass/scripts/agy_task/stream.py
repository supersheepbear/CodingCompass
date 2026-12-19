"""Streaming JSON event processing, board events, and result.json generation."""

from datetime import datetime, timezone
import json
from pathlib import Path
import re
import sys
import time
from typing import Any, Optional

from .receipt import conclusion_status_value, extract_receipt
from .run_folders import _write_json_atomic
from .summary_check import (
    check_human_summary,
    extract_summary_section,
    read_last_assistant_message,
    scan_receipt_for_secrets,
)


def extract_human_summary(text: Optional[str]) -> Optional[dict]:
    """Extract ## Summary for humans section into a structured dictionary.

    Returns:
    - dict with asked, did, result, left (if present), plus text raw section.
    - None when ## Summary for humans heading is absent.
    - If malformed (missing fields), returns partial dict with text and present fields.
    """
    if not text or not isinstance(text, str):
        return None

    raw_section = extract_summary_section(text)
    if raw_section is None:
        return None
    summary: dict = {"text": raw_section}

    field_patterns = {k: rf"(?im)^[-*]?\s*(?:\*\*)?{k}(?:\*\*)?:\s*(.*)" for k in ("asked", "why", "did", "result", "left")}

    field_matches = []
    for f_name, f_pat in field_patterns.items():
        for m in re.finditer(f_pat, raw_section):
            field_matches.append((m.start(), m.end(), f_name, m.group(1)))

    if not field_matches:
        return summary

    field_matches.sort(key=lambda x: x[0])

    for i, (_, end, f_name, first_line_val) in enumerate(field_matches):
        next_start = field_matches[i + 1][0] if i + 1 < len(field_matches) else len(raw_section)
        remainder = raw_section[end:next_start]
        val = (first_line_val + remainder).strip()
        summary[f_name] = val

    return summary


_BLOCKED_RECEIPT = re.compile(
    r"(?im)^.{0,12}(?:Conclusion|结论)\W{0,8}(?:blocked|partial|受阻|阻塞|部分完成)"
)


def _mark_receipt_format_warning(rec: dict) -> dict:
    """Keep a review PASS but make the unrecognized Receipt Conclusion visible."""
    warning = "回执格式不全：审查末行是 VERDICT: PASS，但回执里的 `Conclusion` 写法没有被识别；已按通过处理。"
    return {**rec, "text": f"{rec.get('text') or ''}\n\n- 格式提醒：{warning}", "format_warning": warning}


def count_full_suite_runs_in_stream(stream_path: Path) -> int:
    """Count run_command steps whose command contains 'unittest discover' in stream.ndjson."""
    if not stream_path.exists():
        return 0

    count = 0
    seen_indices = set()
    active_fallback_seen = False

    try:
        with open(stream_path, "r", encoding="utf-8", errors="replace") as f:
            for line in f:
                line = line.strip()
                if not line:
                    continue
                try:
                    ev = json.loads(line)
                except Exception:
                    continue
                if ev.get("event") != "step_update":
                    continue
                step = ev.get("step_update", {})
                if step.get("step_type") != "tool" or step.get("tool_name") != "run_command":
                    continue

                tool_info = step.get("tool_info", {})
                params = tool_info.get("parameters", {}) if isinstance(tool_info, dict) else {}
                cmd_text = ""
                if isinstance(params, dict):
                    cmd_text = " ".join(str(v) for v in params.values())
                elif isinstance(params, str):
                    cmd_text = params

                if "unittest discover" in cmd_text:
                    step_idx = step.get("step_index")
                    if step_idx is not None:
                        if step_idx not in seen_indices:
                            seen_indices.add(step_idx)
                            count += 1
                    else:
                        state = step.get("state")
                        if state == "ACTIVE":
                            count += 1
                            active_fallback_seen = True
                        elif state == "DONE":
                            if not active_fallback_seen:
                                count += 1
                            active_fallback_seen = False
                        else:
                            count += 1
    except Exception:
        pass

    return count


class StreamProcessor:
    """Parses streaming JSON events and generates result.json."""

    def __init__(
        self,
        task_id: str,
        run_dir: Path,
        events_path: Path | None = None,
        title: str | None = None,
        parent_id: str | None = None,
        cwd: Path | None = None,
        output_dir: Path | None = None,
        account: str | None = None,
        backend: Any = None,
    ):
        self.task_id = task_id
        self.run_dir = run_dir
        self.output_dir = output_dir or run_dir
        self.title = title
        self.parent_id = parent_id
        self.cwd = cwd or Path.cwd()
        self.account = account or "unknown"
        self.backend = backend

        self.stream_file = self.output_dir / "stream.ndjson"
        self.result_file = self.output_dir / "result.json"

        self.conversation_id: str | None = None
        self.result_data: dict | None = None
        self.error_details: dict | None = None
        self.last_response_text = ""
        self.turn_count = 0
        self.usage: dict | None = None
        self.start_ts = time.time()
        self.full_suite_runs_observed = 0
        self.require_receipt = False
        self.review_run = False

    def feed_line(self, line: str):
        line = line.strip()
        if not line:
            return

        with open(self.stream_file, "a", encoding="utf-8") as f:
            f.write(line + "\n")

        if self.backend:
            try:
                self.backend.feed_stream_line(line, self)
            except Exception as error:
                from .codex_failover import exception_details
                self.error_details = exception_details(error, "runtime")
                raise RuntimeError("stream_error") from None
            return

        try:
            ev = json.loads(line)
        except Exception:
            return

        ev_type = ev.get("event")
        if ev_type == "init":
            self.conversation_id = ev.get("conversation_id")
        elif ev_type == "step_update":
            step = ev.get("step_update", {})
            if not self.conversation_id:
                self.conversation_id = step.get("conversation_id")
            step_type = step.get("step_type")
            state = step.get("state")
            tool_name = step.get("tool_name")
            text_delta = step.get("text_delta")
            if text_delta:
                self.last_response_text += text_delta
        elif ev_type == "result":
            res = ev.get("result", {})
            self.result_data = res
            if not self.conversation_id:
                self.conversation_id = res.get("conversation_id")
            if "response" in res:
                self.last_response_text = res["response"]
            if "num_turns" in res:
                self.turn_count = res["num_turns"]
            if "usage" in res:
                self.usage = res["usage"]

    def finalize(
        self,
        exit_code: int,
        timed_out: bool = False,
        error: str | None = None,
        started_at: str | None = None,
        ended_at: str | None = None,
        error_details: dict | None = None,
        recovered_errors: tuple[dict, ...] = (),
    ) -> dict:
        if self.backend:
            self.backend.finalize_stream(self)
        protocol_ok = None
        if self.backend:
            decide = getattr(self.backend, "evaluate_protocol", None)
            if decide:
                protocol_ok = decide(self, exit_code)
        duration = time.time() - self.start_ts

        req_file = self.run_dir / "approval_request.json"
        approval_req = None
        blocked_reason = None
        data = self.result_data or {}
        status = data.get("status", "SUCCESS" if exit_code == 0 else "ERROR")
        response = data.get("response", self.last_response_text)
        duration = data.get("duration_seconds", duration)
        num_turns = data.get("num_turns", self.turn_count or 1) if data else self.turn_count
        usage = data.get("usage", self.usage)
        if req_file.is_file():
            status = "BLOCKED"
            try:
                approval_req = json.loads(req_file.read_text(encoding="utf-8"))
                tgt = approval_req.get("target", "")
                blocked_reason = approval_req.get("reason") or (f"wanted to write {tgt}, blocked" if tgt else "blocked")
            except Exception:
                blocked_reason = "blocked"

        if started_at is None:
            started_at = datetime.fromtimestamp(self.start_ts, tz=timezone.utc).isoformat()
        if ended_at is None:
            ended_at = datetime.now(timezone.utc).isoformat()

        if not error and self.result_data and self.result_data.get("error"):
            error = self.result_data.get("error")
        if not error and status == "BLOCKED" and blocked_reason:
            error = blocked_reason

        summary_text = response
        if self.conversation_id:
            t_path = (
                Path.home()
                / ".gemini"
                / "antigravity-cli"
                / "brain"
                / str(self.conversation_id)
                / ".system_generated"
                / "logs"
                / "transcript.jsonl"
            )
            last_msg = read_last_assistant_message(t_path)
            if last_msg:
                summary_text = last_msg

        rec = extract_receipt(summary_text)
        sec_warn = None
        masked_sec = scan_receipt_for_secrets(rec.get("text") if rec else None)
        if masked_sec:
            sec_warn = f"receipt contains potential secret: {masked_sec}"
            print(f"Warning: {sec_warn}", flush=True)
            try:
                from .notify import notify_secret_detected
                notify_secret_detected(self.task_id, masked_sec, runs_dir=self.run_dir.parent if self.run_dir else None)
            except Exception:
                pass

        if timed_out:
            status = "TIMEOUT"
        elif status == "SUCCESS" and exit_code != 0:
            status = "ERROR"
        launch_failed = bool(error_details and error_details['stage'] == 'launch')
        if launch_failed and not timed_out:
            status = "ERROR"

        if protocol_ok is False:
            if not timed_out:
                status = "ERROR"
        elif (
            not launch_failed
            and status not in ("TIMEOUT", "NEEDS_APPROVAL")
            and rec
            and rec.get("conclusion")
        ):
            c_low = conclusion_status_value(
                str(rec["conclusion"]).strip().lower(),
                rec.get("conclusion_label") == "结论",
            )
            if re.match(r"^(blocked|partial)\b", c_low):
                status = "BLOCKED"
        elif (
            not launch_failed
            and exit_code == 0
            and status in ("SUCCESS", "ERROR")
            and self.require_receipt
        ):
            status = "PARTIAL"
            error = error or "partial reply: missing Receipt Conclusion"

        from .ship_review_checks import extract_last_verdict
        if (
            self.review_run and status not in ("SUCCESS", "TIMEOUT", "NEEDS_APPROVAL")
            and exit_code == 0 and not (timed_out or launch_failed or approval_req)
            and protocol_ok is not False
            and extract_last_verdict(response) == "PASS"
            and not _BLOCKED_RECEIPT.search((rec or {}).get("text") or "")
            and not re.match(r"(blocked|partial)", str((rec or {}).get("conclusion") or "").strip().lower())
        ):
            status, error = "SUCCESS", None
            if rec:
                rec = _mark_receipt_format_warning(rec)

        eff_exit_code = 6 if status in ("BLOCKED", "PARTIAL") else exit_code
        result_payload = {
            "conversation_id": self.conversation_id,
            "status": status,
            "exit_code": eff_exit_code,
            "account": self.account,
            "response": response,
            "summary": extract_human_summary(summary_text),
            "summary_issues": check_human_summary(summary_text),
            "receipt": rec,
            "secret_warning": sec_warn,
            "secret_alert": sec_warn,
            "full_suite_runs_observed": self.full_suite_runs_observed if self.full_suite_runs_observed > 0
                else count_full_suite_runs_in_stream(self.stream_file),
            "duration": duration,
            "num_turns": num_turns,
            "usage": usage,
            "timed_out": timed_out,
            "error": "quota" if getattr(self, "quota_detected", False) and not error else error,
            "started_at": started_at,
            "ended_at": ended_at,
        }
        if error_details:
            result_payload["error_details"] = error_details
            if error_details["stage"] == "launch":
                result_payload["exit_code"] = None
        if recovered_errors:
            result_payload["recovered_errors"] = list(recovered_errors)
        if status == "BLOCKED" and blocked_reason:
            result_payload["reason"] = blocked_reason
        if approval_req:
            result_payload["approval_request"] = approval_req
            if "target" in approval_req:
                result_payload["requested_path"] = approval_req["target"]

        # Always write result.json
        try:
            _write_json_atomic(self.result_file, result_payload)
        except Exception as e:
            sys.stderr.write(f"failed to write result.json: {e}\n")

        return result_payload
