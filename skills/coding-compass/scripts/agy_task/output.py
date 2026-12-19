"""Output formatting helpers for CLI commands (summary vs verbose)."""

import json
from pathlib import Path
import re
from typing import Optional, Tuple

ERROR_PATTERN = re.compile(r"(?i)\b(FAIL|FAILED|FAILURE|ERROR|TRACEBACK|EXCEPTION|ASSERTIONERROR|FATAL|PANIC)\b")


def cap_and_summarize_lines(
    text: str,
    max_lines: int = 15,
    max_bytes: int = 1800,
    max_line_len: int = 300,
) -> str:
    """Cap lines and total bytes of failure text, keeping error block and last lines."""
    if not text:
        return ""

    raw_lines = [l.rstrip() for l in text.splitlines() if l.strip()]
    if not raw_lines:
        return ""

    capped_lines = []
    for l in raw_lines:
        if len(l) > max_line_len:
            cut_len = len(l) - max_line_len
            capped_lines.append(f"{l[:max_line_len]} ... [{cut_len} chars cut, use --verbose]")
        else:
            capped_lines.append(l)

    if len(capped_lines) <= max_lines:
        selected_lines = capped_lines
    else:
        # Check if tail already contains an error reason
        tail_candidates = capped_lines[-max_lines:]
        tail_has_error = any(ERROR_PATTERN.search(l) for l in tail_candidates)

        if tail_has_error:
            selected_lines = tail_candidates
        else:
            # Error happened earlier and was followed by cleanup lines
            err_idx = None
            for i, l in enumerate(capped_lines):
                if ERROR_PATTERN.search(l):
                    err_idx = i
                    break

            if err_idx is None:
                selected_lines = tail_candidates
            else:
                start_err = max(0, err_idx - 1)
                err_block = capped_lines[start_err : min(len(capped_lines), start_err + 6)]
                tail_lines = capped_lines[-6:]
                omitted = len(capped_lines) - 6 - (start_err + len(err_block))
                if omitted > 0:
                    selected_lines = err_block + [f"... [{omitted} lines omitted, use --verbose] ..."] + tail_lines
                else:
                    selected_lines = tail_candidates

    result = "\n".join(selected_lines)
    res_bytes = result.encode("utf-8")
    if len(res_bytes) > max_bytes:
        target_len = max(0, max_bytes - 60)
        cut_str = res_bytes[:target_len].decode("utf-8", errors="ignore")
        bytes_cut = len(res_bytes) - len(cut_str.encode("utf-8"))
        result = f"{cut_str}\n... [{bytes_cut} bytes cut, use --verbose]"

    return result


def get_failure_tail_and_full(run_dir: Path, res_path: Optional[Path], max_lines: int = 15) -> Tuple[str, str]:
    """Extract (tail_str, full_str) of failure output for a run."""
    full_text = ""
    err_text = ""
    resp_text = ""
    if res_path and res_path.is_file():
        try:
            data = json.loads(res_path.read_text(encoding="utf-8"))
            err_text = (data.get("error") or "").strip()
            resp_text = (data.get("response") or "").strip()
            if err_text and resp_text:
                full_text = f"Error: {err_text}\nResponse:\n{resp_text}"
            else:
                full_text = err_text or resp_text
        except Exception:
            pass

    if not full_text:
        stream_path = run_dir / "stream.ndjson"
        if not stream_path.is_file() and (run_dir / "turns").is_dir():
            turns = sorted([d for d in (run_dir / "turns").iterdir() if d.is_dir() and d.name.isdigit()])
            if turns:
                stream_path = turns[-1] / "stream.ndjson"
        if stream_path.is_file():
            try:
                lines = stream_path.read_text(encoding="utf-8", errors="replace").splitlines()
                full_text = "\n".join(lines)
            except Exception:
                pass

    if not full_text:
        return "", ""

    if err_text and resp_text:
        err_summary = cap_and_summarize_lines(err_text, max_lines=6, max_bytes=600)
        resp_summary = cap_and_summarize_lines(resp_text, max_lines=8, max_bytes=800)
        tail = f"Error: {err_summary}\nResponse tail:\n{resp_summary}"
    else:
        tail = cap_and_summarize_lines(full_text, max_lines=max_lines)

    return tail, full_text


def format_run_finished_output(
    rid: str,
    status: str,
    res_path: Optional[Path],
    req_path_extra: str = "",
    run_dir: Optional[Path] = None,
    verbose: bool = False,
) -> str:
    """Format a terminal run line and, when one exists, its result.json path.

    The status is printed as observed. A run without result.json (for example
    INTERRUPTED) is reported as unavailable; no result path is invented.
    """
    res_path_str = f" {res_path}" if res_path else ""
    blocked_extra = " (exit 6)" if status == "BLOCKED" and "(exit 6)" not in req_path_extra else ""
    summary_line = f"[{rid}] {status}{res_path_str}{blocked_extra}{req_path_extra}"
    if res_path is None:
        return f"{summary_line}\nresult: unavailable (no result.json)"
    if status == "SUCCESS":
        if verbose and res_path and res_path.is_file():
            try:
                data = json.loads(res_path.read_text(encoding="utf-8"))
                resp = data.get("response")
                if resp:
                    return f"{summary_line}\n{resp}"
            except Exception:
                pass
        return summary_line

    rdir = run_dir or (res_path.parent if res_path else None)
    if not rdir:
        return summary_line

    tail, full = get_failure_tail_and_full(rdir, res_path)
    if not tail:
        return summary_line

    if verbose:
        return f"{summary_line}\n{full}"
    out = f"{summary_line}\nLast failure lines:\n{tail}"
    if len(out.encode("utf-8")) > 2048:
        target = 2048 - 45
        cut = out.encode("utf-8")[:target].decode("utf-8", errors="ignore")
        out = f"{cut}\n... [bytes cut, use --verbose]"
    return out


def format_cmd_failure_output(cmd_output: str, max_lines: int = 15) -> str:
    """Return capped failure summary of command output."""
    return cap_and_summarize_lines(cmd_output, max_lines=max_lines, max_bytes=1800)
