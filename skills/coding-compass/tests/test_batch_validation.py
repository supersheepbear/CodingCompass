"""Frozen worktree, external scratch dirs, and same-SHA evidence tests."""

from helpers import slow

import json
from pathlib import Path
import stat
import unittest

from batch_validation_test_helpers import RepoCase, _counter_code, _git, _py_cmd

from agy_task.batch_validation import (
    ValidationError,
    ensure_disjoint,
    evidence_allows,
    evidence_path,
    freeze_worktree,
    load_evidence,
    release_once,
    restore_writable,
    validate_frozen,
)


class TestFrozenWorktree(RepoCase):
    @slow
    def test_detached_read_only_and_separate_from_merge_dir(self):
        sha = _git(self.repo, "rev-parse", "HEAD").stdout.strip()
        worktree = self.root / "validation" / sha[:12] / "worktree"
        full = freeze_worktree(self.repo, sha, worktree)
        self.assertEqual(full, sha)
        self.assertEqual(_git(worktree, "rev-parse", "HEAD").stdout.strip(), sha)
        self.assertEqual(_git(worktree, "branch", "--show-current").stdout.strip(), "")
        self.assertEqual((worktree / "f.txt").stat().st_mode & stat.S_IWUSR, 0)
        ensure_disjoint(self.repo, worktree)
        with self.assertRaises(ValidationError):
            ensure_disjoint(self.repo, self.repo / "nested")
        restore_writable(worktree)

    @slow
    def test_probe_then_smoke_with_external_tmp_and_cache(self):
        sha = _git(self.repo, "rev-parse", "HEAD").stdout.strip()
        probe_marker = self.root / "probe.txt"
        smoke_marker = self.root / "smoke.txt"
        probe = _py_cmd(
            "import os,pathlib; "
            "src=pathlib.Path('f.txt'); "
            "assert not (src.stat().st_mode & 0o200); "
            f"pathlib.Path({str(probe_marker)!r}).write_text(os.environ['TMP'])"
        )
        smoke = _py_cmd(f"import pathlib; pathlib.Path({str(smoke_marker)!r}).write_text('smoke')")
        result = validate_frozen(
            self.repo,
            sha,
            records_dir=self.root / "records",
            kind="ticket-a",
            root=self.root / "validation",
            probe_cmd=probe,
            smoke_cmd=smoke,
        )
        self.assertTrue(result.ok, result.reason)
        expected_tmp = (self.root / "validation" / sha[:12] / "tmp").resolve()
        self.assertEqual(Path(probe_marker.read_text(encoding="utf-8")).resolve(), expected_tmp)
        self.assertEqual(smoke_marker.read_text(encoding="utf-8"), "smoke")
        self.assertTrue(Path(result.probe.log_path).is_file())
        record = json.loads(Path(result.record_path).read_text(encoding="utf-8"))
        self.assertEqual(record["sha"], sha)
        self.assertEqual(record["status"], "PASS")

    @slow
    def test_failed_probe_stops_before_smoke(self):
        sha = _git(self.repo, "rev-parse", "HEAD").stdout.strip()
        smoke_marker = self.root / "smoke.txt"
        result = validate_frozen(
            self.repo,
            sha,
            records_dir=self.root / "records",
            kind="ticket-a",
            root=self.root / "validation",
            probe_cmd=_py_cmd("import sys; sys.exit(1)"),
            smoke_cmd=_py_cmd(f"import pathlib; pathlib.Path({str(smoke_marker)!r}).write_text('smoke')"),
        )
        self.assertFalse(result.ok)
        self.assertEqual(result.reason, "probe failed")
        self.assertFalse(smoke_marker.exists())
        self.assertEqual(json.loads(Path(result.record_path).read_text(encoding="utf-8"))["status"], "FAIL")


class TestEvidenceIsolation(RepoCase):
    @slow
    def test_old_sha_evidence_cannot_release_new_sha(self):
        sha1 = _git(self.repo, "rev-parse", "HEAD").stdout.strip()
        records = self.root / "records"
        first = validate_frozen(
            self.repo,
            sha1,
            records_dir=records,
            kind="ticket-a",
            root=self.root / "validation",
        )
        self.assertTrue(first.ok)
        self.assertTrue(evidence_allows(records, sha1, "ticket-a"))
        sha2 = self.commit("two\n")
        self.assertNotEqual(sha1, sha2)
        self.assertFalse(evidence_allows(records, sha2, "ticket-a"))
        second = validate_frozen(
            self.repo,
            sha2,
            records_dir=records,
            kind="ticket-a",
            root=self.root / "validation",
        )
        self.assertTrue(second.ok)
        self.assertTrue(evidence_allows(records, sha2, "ticket-a"))
        self.assertNotEqual(first.record_path, second.record_path)

    @slow
    def test_record_with_other_sha_is_ignored(self):
        sha1 = _git(self.repo, "rev-parse", "HEAD").stdout.strip()
        sha2 = self.commit("two\n")
        records = self.root / "records"
        records.mkdir()
        path = evidence_path(records, sha2, "ticket-a")
        path.write_text(json.dumps({"sha": sha1, "status": "PASS"}), encoding="utf-8")
        self.assertIsNone(load_evidence(records, sha2, "ticket-a"))
        self.assertFalse(evidence_allows(records, sha2, "ticket-a"))

    @slow
    def test_release_runs_once_per_sha_and_failure_needs_new_sha(self):
        sha1 = _git(self.repo, "rev-parse", "HEAD").stdout.strip()
        counter = self.root / "counter.txt"
        records = self.root / "records"
        first = release_once(
            self.repo,
            sha1,
            records_dir=records,
            root=self.root / "validation",
            full_test_cmd=_py_cmd(_counter_code(counter)),
        )
        second = release_once(
            self.repo,
            sha1,
            records_dir=records,
            root=self.root / "validation",
            full_test_cmd=_py_cmd(_counter_code(counter)),
        )
        self.assertTrue(first.ok)
        self.assertTrue(second.ok)
        self.assertEqual(counter.read_text(encoding="utf-8"), "1")

        sha2 = self.commit("two\n")
        release_once(
            self.repo,
            sha2,
            records_dir=records,
            root=self.root / "validation",
            full_test_cmd=_py_cmd(_counter_code(counter)),
        )
        self.assertEqual(counter.read_text(encoding="utf-8"), "2")

        sha3 = self.commit("three\n")
        fail_cmd = _py_cmd(_counter_code(counter, exit_code=1))
        failed = release_once(
            self.repo,
            sha3,
            records_dir=records,
            root=self.root / "validation",
            full_test_cmd=fail_cmd,
        )
        again = release_once(
            self.repo,
            sha3,
            records_dir=records,
            root=self.root / "validation",
            full_test_cmd=fail_cmd,
        )
        self.assertFalse(failed.ok)
        self.assertFalse(again.ok)
        self.assertEqual(counter.read_text(encoding="utf-8"), "3")
        sha4 = self.commit("four\n")
        release_once(
            self.repo,
            sha4,
            records_dir=records,
            root=self.root / "validation",
            full_test_cmd=fail_cmd,
        )
        self.assertEqual(counter.read_text(encoding="utf-8"), "4")

    @slow
    def test_validation_directory_may_not_be_the_merge_directory(self):
        sha = _git(self.repo, "rev-parse", "HEAD").stdout.strip()
        with self.assertRaises(ValidationError):
            validate_frozen(
                self.repo,
                sha,
                records_dir=self.root / "records",
                kind="ticket-a",
                root=self.repo,
                probe_cmd=_py_cmd("print('x')"),
            )


if __name__ == "__main__":
    unittest.main()
