"""Repair-team contract v1: load and check a contract before any model is launched.

Pure module: no model calls, no writes. `check_contract` collects every problem
instead of stopping at the first one, so a malformed contract is rejected once.
"""

import json
import subprocess
from dataclasses import dataclass, field
from pathlib import Path

SCHEMA_VERSIONS = {1}
ROW_KINDS = {"accept", "reject", "tamper"}
ORACLE_TYPES = {"approved_rule", "hand_calc", "reference_impl"}
# A single schema pass validates shape before any semantic lookup.
TEXT = str
ORACLE = {"type": TEXT, "source": TEXT}
ROW = {"id": TEXT, "kind": TEXT, "entry": TEXT, "given": (str, dict, list),
       "when": (str, dict, list), "then": (str, dict, list), "public_error": (str, type(None)),
       "state_change": (str, dict), "oracle": ORACLE}
FIELD_SOURCE = {"field": TEXT, "source": TEXT, "new_format": TEXT, "legacy_missing": TEXT}
SCHEMA = {"schema_version": int, "issue": {"repo": TEXT, "number": int, "source_version": TEXT},
          "baseline_sha": TEXT, "allowed_paths": [TEXT], "public_entries": [TEXT],
          "rows": [ROW], "field_sources": [FIELD_SOURCE], "unresolved": [TEXT]}


def _shape(value, schema, path, errors):
    """Validate all siblings; return a sanitized tree for safe semantic checks."""
    if isinstance(schema, dict):
        if not isinstance(value, dict):
            errors.append(f"{path}: must be an object")
            return {}
        clean = {}
        for key, child in schema.items():
            label = f"{path}.{key}" if path else key
            if key not in value:
                suffix = " required top-level field" if not path else ""
                errors.append(f"{label}: missing{suffix}")
            else:
                clean[key] = _shape(value[key], child, label, errors)
        if schema is ROW:
            for key, child in {"fields": [TEXT], "compat_exception": (str, dict, type(None))}.items():
                if key in value:
                    clean[key] = _shape(value[key], child, f"{path}.{key}", errors)
        return clean
    if isinstance(schema, list):
        if not isinstance(value, list):
            errors.append(f"{path}: must be a list")
            return []
        return [_shape(item, schema[0], f"{path}[{index}]", errors)
                for index, item in enumerate(value)]
    types = schema if isinstance(schema, tuple) else (schema,)
    if not isinstance(value, types) or (int in types and isinstance(value, bool)):
        errors.append(f"{path}: must be " + "/".join(t.__name__ for t in types))
        return None
    if isinstance(value, str) and not value.strip():
        errors.append(f"{path}: must be a non-empty string")
    if path == "issue.number" and isinstance(value, int) and value <= 0:
        errors.append(f"{path}: must be positive")
    return value


@dataclass
class ContractCheck:
    errors: list[str] = field(default_factory=list)
    unresolved: list[str] = field(default_factory=list)

    @property
    def ok(self) -> bool:
        return not self.errors

    @property
    def can_leave_diagnosis(self) -> bool:
        return self.ok and not self.unresolved


class _GitError(Exception):
    """Raised when git itself cannot be executed."""


def _git(cwd: Path, *args: str):
    try:
        return subprocess.run(
            ["git", *args],
            check=False,
            cwd=str(cwd),
            capture_output=True,
            text=True,
            encoding="utf-8",
            errors="replace",
        )
    except (OSError, ValueError) as exc:
        raise _GitError(f"cannot run git: {exc}") from exc


def _git_tail(proc) -> str:
    text = (proc.stderr or proc.stdout or "").strip()
    return text.splitlines()[-1] if text else f"exit code {proc.returncode}"


def _resolve_entry(raw, cwd: Path):
    """Return (resolved, problem) for a repo-relative path."""
    if not isinstance(raw, str) or not raw.strip():
        return None, "must be a non-empty string"
    if "\0" in raw:
        return None, "invalid path: embedded null character"
    candidate = Path(raw)
    if candidate.is_absolute():
        return None, f"must be relative to the repository: {raw}"
    root = cwd.resolve()
    try:
        resolved = (root / candidate).resolve()
        resolved.relative_to(root)
    except (OSError, ValueError):
        return None, f"escapes repository: {raw}"
    return resolved, None


def _check_allowed_paths(data: dict, cwd: Path, errors: list[str]) -> None:
    if "allowed_paths" not in data:
        return
    paths = data["allowed_paths"]
    if not isinstance(paths, list):
        errors.append("allowed_paths: must be a list")
        return
    for index, raw in enumerate(paths):
        _, problem = _resolve_entry(raw, cwd)
        if problem:
            errors.append(f"allowed_paths[{index}]: {problem}")


def _check_baseline(data: dict, cwd: Path, errors: list[str]) -> None:
    if "baseline_sha" not in data:
        return
    sha = data["baseline_sha"]
    if not isinstance(sha, str) or not sha.strip():
        errors.append("baseline_sha: must be a non-empty string")
        return
    sha = sha.strip()

    try:
        resolved = _git(cwd, "rev-parse", "--verify", f"{sha}^{{commit}}")
    except _GitError as exc:
        errors.append(f"baseline_sha: {exc}")
        return
    if resolved.returncode != 0:
        errors.append(f"baseline_sha: '{sha}' is not resolvable in {cwd}")
        return

    try:
        ancestor = _git(cwd, "merge-base", "--is-ancestor", sha, "HEAD")
    except _GitError as exc:
        errors.append(f"baseline_sha: {exc}")
        return
    if ancestor.returncode == 1:
        errors.append(f"baseline_sha: '{sha}' is not HEAD or an ancestor of HEAD")
        return
    if ancestor.returncode != 0:
        errors.append(f"baseline_sha: git merge-base failed: {_git_tail(ancestor)}")
        return

    paths = data.get("allowed_paths")
    if not isinstance(paths, list):
        return
    valid = [p for p in paths if isinstance(p, str) and p and _resolve_entry(p, cwd)[1] is None]
    if not valid:
        return
    try:
        diff = _git(cwd, "diff", "--name-only", f"{sha}..HEAD", "--", *valid)
    except _GitError as exc:
        errors.append(f"baseline_sha: {exc}")
        return
    if diff.returncode != 0:
        errors.append(f"baseline_sha: git diff failed: {_git_tail(diff)}")
        return
    changed = [line for line in diff.stdout.splitlines() if line.strip()]
    if changed:
        errors.append("allowed_paths: changed since baseline: " + ", ".join(changed))


def _check_rows(data: dict, errors: list[str]) -> None:
    entries = {entry for entry in data.get("public_entries", []) if isinstance(entry, str)}
    seen = {}
    for index, row in enumerate(data.get("rows", [])):
        prefix = f"rows[{index}]"
        rid = row.get("id")
        if isinstance(rid, str):
            if rid in seen:
                errors.append(f"{prefix}.id: duplicate id '{rid}' (first at rows[{seen[rid]}])")
            seen[rid] = index
        entry = row.get("entry")
        if isinstance(entry, str) and entry not in entries:
            errors.append(f"{prefix}.entry: '{entry}' is not in public_entries")
        kind = row.get("kind")
        if isinstance(kind, str):
            if kind not in ROW_KINDS:
                errors.append(f"{prefix}.kind: unknown kind '{kind}'")
            public_error = row.get("public_error")
            if kind in ("reject", "tamper") and not public_error:
                errors.append(f"{prefix}.public_error: required for kind '{kind}'")
            if kind == "accept" and public_error is not None:
                errors.append(f"{prefix}.public_error: must be null for kind 'accept'")
            if kind == "tamper" and not row.get("fields"):
                errors.append(f"{prefix}.fields: required for tamper rows")
        oracle = row.get("oracle", {})
        oracle_type = oracle.get("type")
        if isinstance(oracle_type, str) and oracle_type not in ORACLE_TYPES:
            errors.append(f"{prefix}.oracle.type: unknown '{oracle_type}'")


def check_contract(data: dict, cwd: Path) -> ContractCheck:
    """Check a parsed v1 contract; malformed fields never escape as exceptions."""
    if not isinstance(data, dict):
        return ContractCheck(errors=["contract: top-level value must be an object"])
    errors: list[str] = []
    clean = _shape(data, SCHEMA, "", errors)
    version = clean.get("schema_version")
    if "schema_version" in data and version not in SCHEMA_VERSIONS:
        errors.append(f"schema_version: unknown version {data['schema_version']!r} "
                      f"(supported: {sorted(SCHEMA_VERSIONS)})")
    unresolved = [item for item in clean.get("unresolved", []) if isinstance(item, str)]
    for index, source in enumerate(clean.get("field_sources", [])):
        policy = source.get("legacy_missing")
        if isinstance(policy, str) and policy not in {"fill", "reject", "undecidable"}:
            errors.append(f"field_sources[{index}].legacy_missing: unknown '{policy}'")
        if policy == "undecidable":
            unresolved.append(f"field_sources[{index}]: legacy missing-field policy undecidable")
    _check_allowed_paths(clean, Path(cwd), errors)
    _check_baseline(clean, Path(cwd), errors)
    _check_rows(clean, errors)
    return ContractCheck(errors=errors, unresolved=unresolved)


def load_and_check(path: Path, cwd: Path) -> ContractCheck:
    """Read a contract file and check it; unreadable files and bad JSON become errors."""
    try:
        text = Path(path).read_text(encoding="utf-8")
    except (OSError, UnicodeError, ValueError, TypeError) as exc:
        return ContractCheck(errors=[f"contract: cannot read {path}: {exc}"])
    try:
        data = json.loads(text)
    except json.JSONDecodeError as exc:
        return ContractCheck(errors=[f"contract: invalid JSON: {exc}"])
    return check_contract(data, cwd)
