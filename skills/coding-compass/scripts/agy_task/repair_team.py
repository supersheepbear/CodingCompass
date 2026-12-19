"""Read-only repair diagnosis; every outcome stops before implementation."""

import hashlib
import json
import math
import re
import subprocess
import time
import uuid
from concurrent.futures import ThreadPoolExecutor, as_completed
from pathlib import Path

from . import roundtable
from .agent_config import load_agent_config
from .repair_records import collect_call
from .run_folders import get_default_runs_dir
from .tickets import parse_timeout

ROLES = ("structure and root cause", "legal inputs and compatibility challenger",
         "minimal change and consumers")
READ_ONLY = ("READ-ONLY diagnosis. Do not edit repository files, commit, or implement anything. "
             "Return artifacts in your reply only. Stop after diagnosis.\n")
CONTRACT_SCHEMA = """Contract v1 fields: schema_version=1; issue {repo, number, source_version};
baseline_sha; allowed_paths (repository-relative only, e.g. 'src/app.py': absolute paths fail
"must be relative to the repository", escaping paths fail "escapes repository"); public_entries;
rows[] {id, kind (accept/reject/tamper), entry, given, when, then, public_error, state_change,
fields, oracle {type (approved_rule/hand_calc/reference_impl), source}, compat_exception};
field_sources[] {field, source, new_format, legacy_missing (fill/reject/undecidable)};
unresolved[]. Preserve evidence sources and compatibility exceptions. Never invent approved
semantics or independent answers; put missing answers in unresolved.
"""


def _write(path, data):
    """Replace complete artifacts atomically, so interrupted writes remain readable."""
    path.parent.mkdir(parents=True, exist_ok=True)
    temporary = path.with_name(path.name + ".tmp")
    temporary.write_text(json.dumps(data, ensure_ascii=False, indent=2), encoding="utf-8")
    temporary.replace(path)


def _git(cwd, *args):
    result = subprocess.run(["git", *args], cwd=cwd, capture_output=True, check=True)
    return result.stdout.decode("utf-8", errors="replace")


def _snapshot(cwd):
    status = _git(cwd, "status", "--porcelain", "-z", "--untracked-files=all")
    # Include dirty content: a second edit can leave porcelain status unchanged.
    paths = {}
    tokens = iter(status.split("\0"))
    for token in tokens:
        if not token:
            continue
        name = token[3:]
        path = cwd / name
        paths[name] = {"status": token[:2], "sha256": hashlib.sha256(path.read_bytes()).hexdigest() if path.is_file() else None}
        if "R" in token[:2] or "C" in token[:2]:
            paths[next(tokens)] = None
    return {"head": _git(cwd, "rev-parse", "HEAD").strip(), "status": status, "paths": paths, "index": _git(cwd, "diff", "--cached", "--binary")}


def _reply(text):
    """Accept a JSON object alone or in a fenced reply, never arbitrary prose."""
    if not isinstance(text, str):
        raise TypeError("response must be JSON text")
    fences = re.findall(r"```(?:json)?\s*\n(.*?)```", text, re.DOTALL)
    data = json.loads(fences[0] if fences else text)
    if not isinstance(data, dict):
        raise TypeError("response must be a JSON object")
    return data


def _validate(args, cwd):
    errors, seats, brief, timeout = [], [], "", None
    for name in ("why", "baseline", "id", "cwd", "brief"):
        if not str(getattr(args, name, "") or "").strip():
            errors.append(f"--{name} is required and cannot be empty")
    try:
        brief = Path(args.brief).expanduser().read_text(encoding="utf-8")
        if not brief.strip():
            errors.append("--brief must not be empty")
    except (OSError, UnicodeError, TypeError, AttributeError) as exc:
        errors.append(f"--brief: {exc}")
    try:
        timeout = parse_timeout(getattr(args, "timeout", None))
        if timeout is not None and (not math.isfinite(timeout) or timeout <= 0):
            raise ValueError("must be finite and positive")
    except (ValueError, TypeError) as exc:
        errors.append(f"--timeout: {exc}")
    try:
        baseline = str(getattr(args, "baseline", "") or "")
        _git(cwd, "rev-parse", "--verify", "--end-of-options", baseline + "^{commit}")
        _git(cwd, "merge-base", "--is-ancestor", baseline, "HEAD")
    except (OSError, subprocess.CalledProcessError):
        errors.append("--baseline must name an existing commit at HEAD or its ancestor")
    try:
        config = load_agent_config()
        diagnosis = config.get("repair_diagnosis")
        configured = diagnosis.get("seats") if isinstance(diagnosis, dict) else None
        configured_synthesis = diagnosis.get("synthesis") if isinstance(diagnosis, dict) else None
        if getattr(args, "seats", None) is None:
            if not isinstance(configured, list) or len(configured) != 3:
                errors.append("repair_diagnosis.seats must list exactly three targets")
                targets = []
            else:
                targets = list(configured)
        else:
            targets = args.seats.split(",")
        if len(targets) != 3:
            errors.append("--seats requires exactly three agent/model targets")
        synthesis = getattr(args, "synthesis", None)
        if synthesis is None:
            if not isinstance(configured_synthesis, str) or not configured_synthesis.strip():
                errors.append("repair_diagnosis.synthesis must name a target")
                synthesis = ""
            else:
                synthesis = configured_synthesis
        for target in [*targets, synthesis]:
            agent, _, model = target.strip().partition("/")
            info = config.get("agents", {}).get(agent, {}).get("models", {}).get(model)
            if info is None:
                errors.append(f"Unknown seat: {target}")
                continue
            seats.append({"agent": agent, "model": model, "effort": info.get("effort", "high")})
    except (OSError, ValueError) as exc:
        errors.append(str(exc))
    return errors, seats, brief, timeout


def _check_contract(path, cwd):
    # Slice 2 is delivered independently; command discovery must not require it.
    from . import repair_contract
    return repair_contract.load_and_check(path, cwd)


def cmd_diagnose(args):
    """Run three independent investigations and one synthesis, then stop."""
    started = time.monotonic()
    cwd = Path(getattr(args, "cwd", None) or ".").expanduser().resolve()
    runs = Path(getattr(args, "runs_dir", None) or get_default_runs_dir()).expanduser().resolve()
    identifier = str(getattr(args, "id", "") or "")
    valid_id = (bool(re.fullmatch(r"[A-Za-z0-9][A-Za-z0-9_.-]{0,99}", identifier)) and not identifier.endswith(".")
                and not re.match(r"(?i)^(?:CON|PRN|AUX|NUL|COM[1-9]|LPT[1-9])(?:\.|$)", identifier))
    folder = runs / "_repair" / (identifier if valid_id else f"rejected-{uuid.uuid4().hex}")
    state = {"id": identifier, "state": "partial", "phase": "preflight", "errors": [], "seats": [],
             "baseline": getattr(args, "baseline", None), "implementation_started": False, "artifact_dir": str(folder)}
    calls = []

    def save():
        counted = all(isinstance(c.get("attempt_count"), int) for c in calls)
        priced = calls and all(c.get("attempt_count") == 1 and "cost" in c for c in calls)
        _write(folder / "budget.json", {"model_calls_used": sum(c["attempt_count"] for c in calls) if counted else "unknown",
               "model_calls_reason": "runner attempt evidence" if counted else "incomplete evidence; see calls",
               "model_calls_lower_bound": sum(c.get("attempt_count_lower_bound", 0) for c in calls),
               "runner_dispatches": sum(c["dispatched"] for c in calls) if all("dispatched" in c for c in calls) else "unknown",
               "dispatch_reason": "completed dispatch records; running workers may not have reported yet",
               "wall_seconds": round(time.monotonic() - started, 3), "calls": calls,
               "cost": [c["cost"] for c in calls] if priced else "unknown",
               "cost_reason": "reported by backend" if priced else "cost not reported for every attempt"})
        _write(folder / "state.json", state)

    def new_call(seat, name):
        record = {**seat, "name": name, "status": "running",
                  "network_requested": bool(getattr(args, "network", False)),
                  "network_effective": "unknown", "network_reason": "backend has not reported actual network access"}
        calls.append(record)
        if name != "synthesis":
            state["seats"].append(record)
        save()
        return record

    def call(record, prompt):
        # Workers own only their local record. The coordinator publishes snapshots.
        record = dict(record)
        name = record["name"]
        seat = {key: record[key] for key in ("agent", "model", "effort")}
        task_role = "repair_synthesis" if name == "synthesis" else "repair_diagnose"
        directory = runs / f"repair-{identifier}-{name}"
        data, failure = None, None
        try:
            directory.mkdir(parents=True, exist_ok=False)
            _write(directory / "run.json", {"group": "investigation"})
            record["dispatched"] = True
            try:
                rc = roundtable.run_headless_agy(
                    task_id=directory.name, prompt=prompt, cwd=cwd, runs_dir=runs, guard=True,
                    title=f"Repair diagnosis {identifier}: {name}", timeout_sec=timeout,
                    no_account_check=False, task_role=task_role, **seat,
                    **({"network": record["network_requested"]} if seat["agent"] == "codex" else {}))
            except RuntimeError as exc:
                exclude = (cwd / _git(cwd, "rev-parse", "--git-path", "info/exclude").strip()).resolve()
                before, _, rest = str(exc).partition(f"Command Code guard preserved unexpected edit: {exclude};")
                if before or "original retained in " not in rest:
                    raise
                journal = rest.split("original retained in ", 1)[1].strip()
                try:
                    saved = json.loads(Path(journal).read_text())
                    original = bytes.fromhex(saved["original"] or "")
                    temporary = bytes.fromhex(saved["temporary"])
                except (OSError, ValueError, TypeError, KeyError) as error:
                    raise ValueError(f"guard record unreadable for {exclude}: {error}") from error
                added = original + (b"\n" if original and not original.endswith(b"\n") else b"") + b".commandcode/\n"
                if temporary != added or Path(exclude).read_bytes() != added[:-1]:
                    raise ValueError(f"guard preserved unexpected edit: {exclude}; original retained in {journal}")
                record["guard_note"] = f"runner-owned git exclude edit preserved by guard: {exclude}"
                rc = 0
            result = json.loads((directory / "result.json").read_text(encoding="utf-8"))
            record["exit_code"] = rc
            if rc != 0 or result.get("status") != "SUCCESS":
                raise ValueError(f"backend failed: exit={rc}, status={result.get('status')}")
            data = _reply(result.get("response"))
            record["status"] = "success"
        except BaseException as exc:  # noqa: BLE001 - marshal interrupts back to coordinator
            record["status"] = "interrupted" if isinstance(exc, (KeyboardInterrupt, SystemExit)) else "failed"
            record["error"] = str(exc) or type(exc).__name__
            failure = exc
        finally:
            if record.get("dispatched"):
                collect_call(record, directory)
            else:
                record.update(dispatched=False, attempts=[], attempt_count=0, attempt_count_lower_bound=0, actual_agent="unknown", actual_model="unknown", identity_reason="backend was not dispatched")
        return data, record, failure

    def accept(record, outcome):
        data, completed, failure = outcome
        record.update(completed)
        if record.get("model_changed") or record.get("accounting_gaps"):
            state["errors"].append(f"{record['name']}: model changed or attempt evidence incomplete")
        if failure:
            state["errors"].append(f"{record['name']}: {record['error']}")
        save()
        return data, failure

    def finish_seat(future, record):
        data, failure = accept(record, future.result())
        if isinstance(failure, (KeyboardInterrupt, SystemExit)):
            state["interrupted"] = True
        if failure:
            return
        try:
            for key in ("root_cause_hypotheses", "evidence", "counter_evidence", "open_disagreements"):
                if not isinstance(data.get(key), list):
                    raise TypeError(f"diagnosis.{key} must be an array")
            data.update(seat=record["actual_agent"], model=record["actual_model"],
                        requested_agent=record["agent"], requested_model=record["model"], baseline=args.baseline)
            _write(folder / "seats" / record["name"] / "diagnosis.json", data)
            diagnoses.append(data)
        except Exception as exc:  # noqa: BLE001 - isolate malformed seat replies
            record.update(status="failed", error=str(exc))
            state["errors"].append(f"{record['name']}: {exc}")
        save()

    try:
        folder.mkdir(parents=True, exist_ok=False)
    except FileExistsError:
        print(json.dumps({**state, "state": "rejected", "errors": [f"Run already exists: {folder}"]}))
        return 2
    before = None
    try:
        save()
        errors, seats, brief, timeout = _validate(args, cwd)
        if not valid_id:
            errors.append("--id must be a safe run name (letters, digits, dot, underscore, hyphen)")
        state["errors"].extend(errors)
        if errors:
            state["state"] = "rejected"
        else:
            before = _snapshot(cwd)
            state["before"] = before
            state["phase"] = "seats"
            diagnoses = []
            context = READ_ONLY + f"Baseline: {args.baseline}\nWhy: {args.why}\nBrief:\n{brief}\n"
            futures = {}
            interrupted = False
            with ThreadPoolExecutor(max_workers=3) as pool:
                for index, (seat, role) in enumerate(zip(seats[:3], ROLES), 1):
                    slug = re.sub(r"[^A-Za-z0-9_.-]", "_", seat["model"])
                    record = new_call(seat, f"{index}-{slug}")
                    prompt = context + f"Role: {role}. Investigate independently.\n" + (
                        "Return JSON with array fields root_cause_hypotheses, evidence, counter_evidence, open_disagreements. Do not read other seats' outputs.")
                    futures[pool.submit(call, record, prompt)] = record
                try:
                    for future in as_completed(futures):
                        finish_seat(future, futures[future])
                except (KeyboardInterrupt, SystemExit):
                    interrupted = True
                    state.update(state="partial", interrupted=True)
                    save()
                finally:
                    # Running dispatches cannot be safely killed as threads. Drain them
                    # before returning, preserving their final records and artifacts.
                    pool.shutdown(wait=True)
                    for future, record in futures.items():
                        if record["status"] == "running":
                            finish_seat(future, record)
            if interrupted or state.get("interrupted"):
                raise KeyboardInterrupt
            state["phase"] = "synthesis"
            try:
                record = new_call(seats[3], "synthesis")
                data, failure = accept(record, call(record, context + CONTRACT_SCHEMA +
                            "Synthesize once. No voting. List disagreements as-is, including failed seats. "
                            "Return JSON {\"contract\": <contract object>, \"unresolved\": <markdown string>}.\n"
                            + json.dumps({"diagnoses": diagnoses, "failures": state["errors"]}, ensure_ascii=False)))
                if failure:
                    raise failure
                if "contract" not in data:
                    raise FileNotFoundError("contract missing from synthesis reply")
                _write(folder / "contract.json", data["contract"])
                if not isinstance(data.get("unresolved"), str):
                    raise TypeError("synthesis unresolved must be a Markdown string")
                (folder / "unresolved.md").write_text(data["unresolved"], encoding="utf-8")
                state["phase"] = "contract-check"
                checked = _check_contract(folder / "contract.json", cwd)
                state["unresolved"] = checked.unresolved
                state["synthesis_unresolved"] = data["unresolved"]
                disagreements = [{"seat": d["seat"], "model": d["model"], "items": d["open_disagreements"]} for d in diagnoses if d["open_disagreements"]]
                state["open_disagreements"] = disagreements
                # Keep original disagreements even if synthesis omitted or settled them.
                with (folder / "unresolved.md").open("a", encoding="utf-8") as stream:
                    if disagreements or checked.unresolved:
                        stream.write("\n\n## Preserved unresolved items\n\n```json\n" + json.dumps({"seat_disagreements": disagreements, "contract_unresolved": checked.unresolved},
                            ensure_ascii=False, indent=2) + "\n```\n")
                if checked.errors:
                    state["state"] = "partial" if state["errors"] else "rejected"
                    state["errors"].extend(str(error) for error in checked.errors)
                elif not checked.ok:
                    state["errors"].append("contract check did not succeed")
                elif not state["errors"]:
                    pending = (checked.unresolved or disagreements or data["unresolved"].strip() or not checked.can_leave_diagnosis)
                    state["state"] = "unresolved" if pending else "diagnosed"
            except Exception as exc:  # noqa: BLE001 - persist partial artifacts at the phase boundary
                state["errors"].append(f"synthesis/contract: {exc}")
    except (KeyboardInterrupt, SystemExit):
        state.update(state="partial", interrupted=True)
        state["errors"].append("diagnosis interrupted")
    except Exception as exc:  # noqa: BLE001 - final state must survive unexpected failures
        state.update(state="partial")
        state["errors"].append(str(exc))
    finally:
        if before is not None:
            try:
                after = _snapshot(cwd)
                state["after"] = after
                if after != before:
                    paths = set(before["paths"]) | set(after["paths"])
                    changed = {p for p in paths if before["paths"].get(p) != after["paths"].get(p)}
                    if before["head"] != after["head"]:
                        changed.update(_git(cwd, "diff", "--name-only", "-z", before["head"], after["head"]).split("\0"))
                        changed.discard("")
                    state["changed_paths"] = sorted(changed) or ["HEAD/index"]
                    state["errors"].append("read-only violation: cwd working tree or HEAD changed")
                    state["state"] = "partial"
            except Exception as exc:  # noqa: BLE001 - inability to verify read-only is partial
                state["state"] = "partial"
                state["errors"].append(f"read-only check failed: {exc}")
        state["phase"] = "stopped"
        save()
    print(json.dumps(state, ensure_ascii=False))
    return {"rejected": 2, "partial": 1}.get(state["state"], 0)
