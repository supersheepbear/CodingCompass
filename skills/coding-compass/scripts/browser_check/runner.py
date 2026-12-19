"""Browser check runner, process lifecycle, and step execution."""

import json
import os
from pathlib import Path
import shutil
import socket
import subprocess
import sys
import tempfile
import time
from typing import Any
import urllib.request

from .client import MiniWS, CDPClient

SCRIPTS_DIR = Path(__file__).resolve().parent.parent
if str(SCRIPTS_DIR) not in sys.path:
    sys.path.insert(0, str(SCRIPTS_DIR))
import platform_desktop


def find_browser() -> str | None:
    return platform_desktop.find_browser()


def find_free_port() -> int:
    with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as s:
        s.bind(("127.0.0.1", 0))
        return s.getsockname()[1]


def validate_steps(steps: Any) -> list[dict[str, Any]]:
    if not isinstance(steps, list):
        raise ValueError("Steps must be a JSON list of step objects")
    for idx, s in enumerate(steps):
        if not isinstance(s, dict):
            raise ValueError(f"Step {idx} must be an object")
        if "click" in s:
            if not isinstance(s["click"], str):
                raise ValueError(f"Step {idx}: 'click' must be a CSS selector string")
        elif "type" in s:
            val = s["type"]
            if not (isinstance(val, (list, tuple)) and len(val) == 2 and isinstance(val[0], str) and isinstance(val[1], str)):
                raise ValueError(f"Step {idx}: 'type' must be a [css_selector, text] list")
        elif "key" in s:
            if not isinstance(s["key"], str):
                raise ValueError(f"Step {idx}: 'key' must be a string")
        elif "wait" in s:
            val = s["wait"]
            if not (isinstance(val, (int, float)) and not isinstance(val, bool) and val >= 0):
                raise ValueError(f"Step {idx}: 'wait' must be a non-negative number")
        elif "wait_for" in s:
            if not isinstance(s["wait_for"], str):
                raise ValueError(f"Step {idx}: 'wait_for' must be a CSS selector string")
        elif "hover" in s:
            if not isinstance(s["hover"], str):
                raise ValueError(f"Step {idx}: 'hover' must be a CSS selector string")
        elif "eval" in s:
            if not (isinstance(s["eval"], str) and isinstance(s.get("as"), str)):
                raise ValueError(f"Step {idx}: 'eval' must be a string and provide an 'as' string key")
        elif "count" in s:
            if not (isinstance(s["count"], str) and isinstance(s.get("as"), str)):
                raise ValueError(f"Step {idx}: 'count' must be a CSS selector string and provide an 'as' string key")
        else:
            raise ValueError(f"Step {idx}: unknown step action: {set(s.keys())}")
    return steps


def load_steps(steps_arg: str | None) -> list[dict[str, Any]]:
    if not steps_arg:
        return []
    p = Path(steps_arg)
    content = p.read_text(encoding="utf-8") if p.exists() and p.is_file() else steps_arg
    return validate_steps(json.loads(content))


def build_report(
    url: str,
    console_errors: list[str],
    page_errors: list[str],
    external_requests: list[str],
    facts: dict[str, Any],
    steps: list[dict[str, Any]],
    duration_s: float,
) -> dict[str, Any]:
    ok = (
        len(console_errors) == 0
        and len(page_errors) == 0
        and len(external_requests) == 0
        and all(s.get("ok", False) for s in steps)
    )
    return {
        "url": url,
        "ok": ok,
        "console_errors": list(console_errors),
        "page_errors": list(page_errors),
        "external_requests": list(external_requests),
        "facts": dict(facts),
        "steps": list(steps),
        "duration_s": round(duration_s, 3),
    }


def get_exit_code(report: dict[str, Any]) -> int:
    return 0 if report.get("ok") else 1


def _execute_step(cdp: CDPClient, s: dict[str, Any], timeout: float, t0: float, facts: dict[str, Any]):
    if "click" in s:
        sel = json.dumps(s["click"])
        cdp.evaluate(
            f"(() => {{ const el = document.querySelector({sel}); "
            f"if (!el) throw new Error('Element not found: ' + {sel}); "
            f"el.scrollIntoView({{block:'center',inline:'center'}}); el.click(); }})()"
        )
    elif "type" in s:
        sel, txt = json.dumps(s["type"][0]), json.dumps(s["type"][1])
        cdp.evaluate(
            f"(() => {{ const el = document.querySelector({sel}); "
            f"if (!el) throw new Error('Element not found: ' + {sel}); el.focus(); "
            f"const p = Object.getPrototypeOf(el); "
            f"const st = Object.getOwnPropertyDescriptor(p, 'value')?.set || "
            f"Object.getOwnPropertyDescriptor(HTMLInputElement.prototype, 'value')?.set; "
            f"if (st) st.call(el, {txt}); else el.value = {txt}; "
            f"el.dispatchEvent(new Event('input', {{bubbles:true}})); "
            f"el.dispatchEvent(new Event('change', {{bubbles:true}})); }})()"
        )
    elif "key" in s:
        k = json.dumps(s["key"])
        cdp.evaluate(
            f"(() => {{ const el = document.activeElement || document.body; "
            f"el.dispatchEvent(new KeyboardEvent('keydown', {{key:{k}, bubbles:true, cancelable:true}})); "
            f"el.dispatchEvent(new KeyboardEvent('keyup', {{key:{k}, bubbles:true, cancelable:true}})); }})()"
        )
    elif "wait" in s:
        cdp.drain_events(float(s["wait"]))
    elif "wait_for" in s:
        sel = json.dumps(s["wait_for"])
        w_end = time.time() + min(10.0, max(1.0, timeout - (time.time() - t0)))
        found = False
        while time.time() < w_end:
            if cdp.evaluate(f"document.querySelector({sel}) !== null"):
                found = True
                break
            cdp.drain_events(0.1)
        if not found:
            raise TimeoutError(f"Timed out waiting for element: {s['wait_for']}")
    elif "hover" in s:
        sel = json.dumps(s["hover"])
        cdp.evaluate(
            f"(() => {{ const el = document.querySelector({sel}); "
            f"if (!el) throw new Error('Element not found: ' + {sel}); "
            f"el.dispatchEvent(new MouseEvent('mouseover', {{bubbles:true}})); "
            f"el.dispatchEvent(new MouseEvent('mouseenter', {{bubbles:true}})); }})()"
        )
    elif "eval" in s:
        facts[s["as"]] = cdp.evaluate(s["eval"])
    elif "count" in s:
        sel = json.dumps(s["count"])
        facts[s["as"]] = cdp.evaluate(f"document.querySelectorAll({sel}).length")


def run_check(url: str, steps: list[dict[str, Any]], timeout: float = 30.0, headless: bool = True) -> dict[str, Any]:
    fake_rep = os.environ.get("FAKE_BROWSER_REPORT")
    if fake_rep:
        try:
            # For large reports, probing Path(fake_rep).is_file() raises
            # OSError (name too long) before json.loads ever runs.
            if fake_rep.lstrip().startswith(("{", "[")):
                return json.loads(fake_rep)
            p = Path(fake_rep)
            if p.is_file():
                return json.loads(p.read_text(encoding="utf-8"))
        except Exception:
            pass
    browser_bin = find_browser()
    if not browser_bin:
        raise RuntimeError("No Chrome or Microsoft Edge browser found on system")
    t0 = time.time()
    prof_dir = tempfile.mkdtemp(prefix="browser_check_prof_")
    port = find_free_port()
    cmd = [
        browser_bin,
        f"--remote-debugging-port={port}",
        f"--user-data-dir={prof_dir}",
        "--no-first-run",
        "--no-default-browser-check",
        "--disable-background-networking",
        "--disable-sync",
        "--disable-gpu",
        "about:blank",
    ]
    if headless:
        cmd.append("--headless=new")
    proc = subprocess.Popen(cmd, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
    ws = None
    try:
        ws_url = None
        deadline = time.time() + 10.0
        while time.time() < deadline:
            try:
                with urllib.request.urlopen(f"http://127.0.0.1:{port}/json", timeout=1.0) as resp:
                    data = json.loads(resp.read().decode("utf-8"))
                    if isinstance(data, list) and data:
                        for it in data:
                            if it.get("type") == "page" and "webSocketDebuggerUrl" in it:
                                ws_url = it["webSocketDebuggerUrl"]
                                break
                        if not ws_url and "webSocketDebuggerUrl" in data[0]:
                            ws_url = data[0]["webSocketDebuggerUrl"]
                        if ws_url:
                            break
            except Exception:
                time.sleep(0.1)
        if not ws_url:
            raise TimeoutError(f"Browser did not start DevTools on port {port}")
        ws = MiniWS(ws_url, timeout=timeout)
        cdp = CDPClient(ws)
        for dom in ["Page", "Runtime", "Log", "Network"]:
            cdp.send_cmd(f"{dom}.enable")
        cdp.send_cmd("Page.navigate", {"url": url})
        load_deadline = time.time() + min(10.0, timeout)
        while time.time() < load_deadline:
            cdp.drain_events(0.1)
            try:
                if cdp.evaluate("document.readyState") == "complete":
                    break
            except Exception:
                pass

        facts: dict[str, Any] = {}
        steps_results: list[dict[str, Any]] = []
        for s in steps:
            step_ok, step_err = True, None
            try:
                _execute_step(cdp, s, timeout, t0, facts)
            except Exception as e:
                step_ok, step_err = False, str(e)
            steps_results.append({"step": s, "ok": step_ok, "error": step_err})
            if not step_ok:
                break
        cdp.drain_events(0.2)
        return build_report(
            url,
            cdp.console_errors,
            cdp.page_errors,
            cdp.external_requests,
            facts,
            steps_results,
            time.time() - t0,
        )
    finally:
        if ws:
            ws.close()
        try:
            proc.terminate()
            proc.wait(timeout=2.0)
        except Exception:
            try:
                proc.kill()
            except Exception:
                pass
        for _ in range(5):
            try:
                shutil.rmtree(prof_dir, ignore_errors=True)
                break
            except Exception:
                time.sleep(0.1)
