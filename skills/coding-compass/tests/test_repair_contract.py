import json
import os
import shutil
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path
from unittest import mock

os.environ["CODING_COMPASS_TEST"] = "1"

TESTS_DIR = Path(__file__).resolve().parent
SCRIPTS_DIR = TESTS_DIR.parent / "scripts"
if str(SCRIPTS_DIR) not in sys.path:
    sys.path.insert(0, str(SCRIPTS_DIR))

from agy_task.repair_contract import check_contract, load_and_check

try:
    from .helpers import slow
except ImportError:
    from helpers import slow

AGY_TASK_PY = SCRIPTS_DIR / "agy-task.py"
GIT_IDENTITY = ["-c", "user.email=tester@example.com", "-c", "user.name=Tester"]


@slow
class TestRepairContract(unittest.TestCase):
    def setUp(self):
        self.tmp = Path(tempfile.mkdtemp(prefix="test_repair_contract_"))
        self.repo = self.tmp / "repo"
        self.repo.mkdir()
        subprocess.run(
            ["git", "init", "-b", "main"],
            cwd=self.repo,
            check=True,
            capture_output=True,
            text=True,
        )
        (self.repo / "src").mkdir()
        (self.repo / "src" / "app.py").write_text("x = 1\n", encoding="utf-8")
        self.baseline = self._commit("initial")

    def tearDown(self):
        shutil.rmtree(self.tmp, ignore_errors=True)

    def _git(self, *args):
        return subprocess.run(
            ["git", *GIT_IDENTITY, *args],
            cwd=self.repo,
            check=True,
            capture_output=True,
            text=True,
            encoding="utf-8",
        )

    def _commit(self, message):
        self._git("add", "-A")
        tree = self._git("write-tree").stdout.strip()
        head = subprocess.run(["git", "rev-parse", "--verify", "HEAD"], cwd=self.repo, check=False,
                              capture_output=True, text=True)
        parents = ["-p", head.stdout.strip()] if head.returncode == 0 else []
        env = {**os.environ, "GIT_AUTHOR_NAME": "Tester", "GIT_AUTHOR_EMAIL": "test@example.invalid",
               "GIT_COMMITTER_NAME": "Tester", "GIT_COMMITTER_EMAIL": "test@example.invalid"}
        sha = subprocess.check_output(["git", "commit-tree", tree, *parents, "-m", message],
                                      cwd=self.repo, env=env, text=True).strip()
        self._git("update-ref", "HEAD", sha)
        return sha

    def _side_commit(self):
        self._git("checkout", "-b", "side")
        (self.repo / "side.txt").write_text("side\n", encoding="utf-8")
        sha = self._commit("side")
        self._git("checkout", "main")
        return sha

    def _row(self, rid):
        return {
            "id": rid,
            "kind": "accept",
            "entry": "entry.a",
            "given": "a stored fact",
            "when": "it is loaded",
            "then": "it is visible",
            "public_error": None,
            "state_change": {},
            "fields": [],
            "oracle": {"type": "approved_rule", "source": "issue comment 42"},
            "compat_exception": None,
        }

    def _contract(self):
        return {
            "schema_version": 1,
            "issue": {"repo": "owner/repo", "number": 118, "source_version": "comment 42"},
            "baseline_sha": self.baseline,
            "allowed_paths": ["src"],
            "public_entries": ["entry.a"],
            "rows": [self._row("r1"), self._row("r2")],
            "field_sources": [],
            "unresolved": [],
        }

    def test_each_error_class_is_reported(self):
        side = self._side_commit()
        cases = [
            ("version", lambda d: d.__setitem__("schema_version", 2), "unknown version 2"),
            ("baseline_unresolvable", lambda d: d.__setitem__("baseline_sha", "0" * 40), "not resolvable"),
            ("baseline_not_ancestor", lambda d: d.__setitem__("baseline_sha", side), "not HEAD or an ancestor"),
            ("reject_without_public_error",
             lambda d: d["rows"][0].update(kind="reject"),
             "rows[0].public_error: required for kind 'reject'"),
            ("tamper_without_public_error",
             lambda d: d["rows"][0].update(kind="tamper", fields=["a"]),
             "rows[0].public_error: required for kind 'tamper'"),
            ("accept_with_public_error",
             lambda d: d["rows"][0].update(public_error="boom"),
             "rows[0].public_error: must be null for kind 'accept'"),
            ("duplicate_id", lambda d: d["rows"][1].update(id="r1"), "rows[1].id: duplicate id 'r1'"),
            ("unknown_entry", lambda d: d["rows"][0].update(entry="nope"), "rows[0].entry: 'nope' is not in public_entries"),
            ("tamper_without_fields",
             lambda d: d["rows"][0].update(kind="tamper", public_error="boom"),
             "rows[0].fields: required for tamper rows"),
            ("missing_oracle", lambda d: d["rows"][0].pop("oracle"), "rows[0].oracle: missing"),
            ("missing_oracle_source",
             lambda d: d["rows"][0].update(oracle={"type": "approved_rule"}),
             "rows[0].oracle.source: missing"),
            ("unknown_oracle_type",
             lambda d: d["rows"][0].update(oracle={"type": "vibes", "source": "x"}),
             "rows[0].oracle.type: unknown 'vibes'"),
            ("path_escapes",
             lambda d: d["allowed_paths"].append("../outside"),
             "allowed_paths[1]: escapes repository"),
        ]
        # Independent lists from the v1 contract, so deleting a schema field breaks tests.
        for key in ("schema_version", "issue", "baseline_sha", "allowed_paths", "public_entries",
                    "rows", "field_sources", "unresolved"):
            cases.append((f"missing_{key}", lambda d, k=key: d.pop(k), f"{key}: missing"))
            cases.append((f"bad_{key}", lambda d, k=key: d.__setitem__(k, False), key))
        for key in ("id", "kind", "entry", "given", "when", "then", "public_error", "state_change", "oracle"):
            cases.append((f"missing_row_{key}", lambda d, k=key: d["rows"][0].pop(k), f"rows[0].{key}: missing"))
            cases.append((f"bad_row_{key}", lambda d, k=key: d["rows"][0].update({k: False}), f"rows[0].{key}"))
        for key in ("field", "source", "new_format", "legacy_missing"):
            cases.append((f"bad_source_{key}", lambda d, k=key: d.update(field_sources=[{
                "field": "a", "source": "rule", "new_format": "validate", "legacy_missing": "reject", k: []}]),
                f"field_sources[0].{key}"))
        cases.append(("null_in_baseline", lambda d: d.update(baseline_sha="bad\0sha"), "cannot run git"))
        cases.append(("null_in_path", lambda d: d.update(allowed_paths=["bad\0path"]), "allowed_paths[0]"))
        for key in ("repo", "number", "source_version"):
            cases.append((f"missing_issue_{key}", lambda d, k=key: d["issue"].pop(k), f"issue.{key}: missing"))
            cases.append((f"bad_issue_{key}", lambda d, k=key: d["issue"].update({k: []}), f"issue.{key}"))
        for key in ("fields", "compat_exception"):
            cases.append((f"bad_optional_{key}", lambda d, k=key: d["rows"][0].update({k: False}), f"rows[0].{key}"))
        for key in ("allowed_paths", "public_entries", "unresolved"):
            cases.append((f"bad_item_{key}", lambda d, k=key: d.update({k: [[]]}), f"{key}[0]"))
        for bad in ([], {}, None, True, 1):
            cases.append((f"unhashable_{bad}", lambda d, v=bad: d["rows"][0].update(
                id=v, entry=v, kind=v, oracle={"type": v, "source": False}), "rows[0].id"))
        for name, mutate, expected in cases:
            with self.subTest(case=name):
                data = self._contract()
                mutate(data)
                result = check_contract(data, self.repo)
                self.assertFalse(result.ok)
                self.assertIn(expected, "\n".join(result.errors))

        with self.subTest(case="allowed_paths_changed"):
            data = self._contract()
            (self.repo / "src" / "app.py").write_text("x = 2\n", encoding="utf-8")
            self._commit("change inside allowed path")
            result = check_contract(data, self.repo)
            self.assertIn("allowed_paths: changed since baseline", "\n".join(result.errors))

    def test_multi_error_contract_lists_everything(self):
        data = self._contract()
        data["schema_version"] = 9
        data.pop("issue")
        data["rows"][0].update(kind="reject", public_error=None)
        data["rows"][0].pop("oracle")
        data["rows"][1].update(id="r1", entry="nope")
        data["allowed_paths"].append("../outside")
        data["unresolved"] = ["who approves the new semantics"]

        result = check_contract(data, self.repo)
        text = "\n".join(result.errors)
        for expected in (
            "schema_version: unknown version 9",
            "issue: missing required top-level field",
            "rows[0].public_error: required for kind 'reject'",
            "rows[0].oracle: missing",
            "rows[1].id: duplicate id 'r1'",
            "rows[1].entry: 'nope' is not in public_entries",
            "allowed_paths[1]: escapes repository",
        ):
            self.assertIn(expected, text)
        self.assertEqual(len(result.errors), 7)
        self.assertEqual(result.unresolved, ["who approves the new semantics"])
        self.assertFalse(result.can_leave_diagnosis)
        data.update(issue=None, field_sources="invalid")
        data.pop("unresolved")
        data["rows"][0].pop("state_change")
        data["rows"][1].update(id=[], entry=[], kind=[], oracle={"type": [], "source": False})
        text = "\n".join(check_contract(data, self.repo).errors)
        for field in ("issue", "field_sources", "unresolved", "rows[0].state_change",
                      "rows[1].id", "rows[1].entry", "rows[1].kind", "rows[1].oracle.type"):
            self.assertIn(field + ":", text)

    def test_valid_contract_and_unresolved_gate(self):
        result = check_contract(self._contract(), self.repo)
        self.assertEqual(result.errors, [])
        self.assertTrue(result.ok)
        self.assertTrue(result.can_leave_diagnosis)

        data = self._contract()
        data["unresolved"] = ["field semantics for legacy rows"]
        gated = check_contract(data, self.repo)
        self.assertTrue(gated.ok)
        self.assertEqual(gated.unresolved, ["field semantics for legacy rows"])
        self.assertFalse(gated.can_leave_diagnosis)

        path = self.tmp / "contract.json"
        path.write_text(json.dumps(data), encoding="utf-8")
        self.assertTrue(load_and_check(path, self.repo).ok)
        data["unresolved"] = []
        data["field_sources"] = [{"field": "value", "source": "approved rule", "new_format": "check type",
                                  "legacy_missing": "fill"}]
        self.assertTrue(check_contract(data, self.repo).can_leave_diagnosis)
        data["field_sources"][0]["legacy_missing"] = "undecidable"
        self.assertFalse(check_contract(data, self.repo).can_leave_diagnosis)

    def test_unreadable_and_invalid_json_are_single_errors(self):
        missing = load_and_check(self.tmp / "absent.json", self.repo)
        self.assertEqual(len(missing.errors), 1)
        self.assertIn("cannot read", missing.errors[0])

        bad = self.tmp / "bad.json"
        bad.write_text("{not json", encoding="utf-8")
        invalid = load_and_check(bad, self.repo)
        self.assertEqual(len(invalid.errors), 1)
        self.assertIn("invalid JSON", invalid.errors[0])

    def test_git_failure_is_reported_not_raised(self):
        plain = self.tmp / "plain"
        plain.mkdir()
        result = check_contract(self._contract(), plain)
        self.assertFalse(result.ok)
        self.assertTrue(any(e.startswith("baseline_sha:") for e in result.errors))

        with mock.patch(
            "agy_task.repair_contract.subprocess.run", side_effect=FileNotFoundError("git")
        ):
            missing_git = check_contract(self._contract(), self.repo)
        self.assertIn("cannot run git", "\n".join(missing_git.errors))

    def test_cli_exit_codes_and_json(self):
        path = self.tmp / "contract.json"
        path.write_text(json.dumps(self._contract()), encoding="utf-8")
        cmd = [sys.executable, str(AGY_TASK_PY), "contract", "check", str(path),
               "--cwd", str(self.repo)]
        proc = subprocess.run(cmd, check=False, capture_output=True, text=True, encoding="utf-8")
        self.assertEqual(proc.returncode, 0, proc.stderr)
        self.assertIn("0 unresolved", proc.stdout)

        data = self._contract()
        data["schema_version"] = 7
        data["rows"][1]["id"] = "r1"
        path.write_text(json.dumps(data), encoding="utf-8")
        rejected = subprocess.run(cmd, check=False, capture_output=True, text=True, encoding="utf-8")
        self.assertEqual(rejected.returncode, 2)
        self.assertIn("unknown version 7", rejected.stderr)
        self.assertIn("duplicate id 'r1'", rejected.stderr)

        as_json = subprocess.run(cmd + ["--json"], check=False, capture_output=True, text=True, encoding="utf-8")
        self.assertEqual(as_json.returncode, 2)
        payload = json.loads(as_json.stdout)
        self.assertFalse(payload["ok"])
        self.assertGreaterEqual(len(payload["errors"]), 2)
        self.assertEqual(payload["unresolved"], [])


if __name__ == "__main__":
    unittest.main()
