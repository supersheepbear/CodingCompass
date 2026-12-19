"""Tests for 'agy-task.py plan-summary': read-only counts from a schema-1 manifest."""

import json
from pathlib import Path
import subprocess
import sys
import tempfile
import unittest

CLI = Path(__file__).resolve().parents[1] / "scripts" / "agy-task.py"


class PlanSummaryTest(unittest.TestCase):
    def setUp(self):
        holder = tempfile.TemporaryDirectory()
        self.addCleanup(holder.cleanup)
        self.dir = Path(holder.name)

    def manifest(self, **overrides):
        data = {
            "schema": 1,
            "spec": "owner/repo#100",
            "cap": 4,
            "tickets": [
                {"id": "owner/repo#1", "kind": "implementation", "state": "done"},
                {"id": "owner/repo#2", "kind": "implementation", "state": "planned"},
                {"id": "owner/repo#3", "kind": "implementation", "state": "planned"},
                {"id": "owner/repo#4", "kind": "implementation", "state": "done"},
            ],
            "exceptions": [],
        }
        data.update(overrides)
        return data

    def write(self, data, name="manifest.json", ensure_ascii=False):
        path = self.dir / name
        path.write_text(json.dumps(data, ensure_ascii=ensure_ascii), encoding="utf-8")
        return path

    def run_cli(self, path):
        return subprocess.run(
            [sys.executable, str(CLI), "plan-summary", "--file", str(path)],
            capture_output=True,
            check=False,
        )

    def test_counts_explicit_implementation_list_and_explains_dedupe_and_exclusions(self):
        data = self.manifest(tickets=[
            {"id": "owner/repo#1", "kind": "implementation", "state": "done"},
            {"id": "owner/repo#2", "kind": "implementation", "state": "planned"},
            {"id": "owner/repo#3", "kind": "implementation", "state": "planned"},
            {"id": "owner/repo#4", "kind": "implementation", "state": "done"},
            {"id": "owner/repo#2", "kind": "implementation", "state": "planned"},
            {"id": "owner/repo#7", "kind": "investigation", "state": "done"},
            {"id": "owner/repo#8", "kind": "review", "state": "done"},
        ])
        path = self.write(data)
        before = path.read_bytes()

        proc = self.run_cli(path)

        self.assertEqual(proc.returncode, 0, proc.stderr.decode("utf-8"))
        out = proc.stdout.decode("utf-8")
        self.assertIn("Spec: owner/repo#100", out)
        self.assertIn("显式清单", out)
        self.assertIn("已规划 4 / 已完成 2 / 上限 4", out)
        self.assertIn("investigation 1（owner/repo#7）", out)
        self.assertIn("review 1（owner/repo#8）", out)
        self.assertIn("1 条完全相同的重复记录", out)
        self.assertNotIn("警告", out)
        self.assertEqual(path.read_bytes(), before)

    def test_sourced_exception_keeps_original_cap_visible_and_over_cap_only_warns(self):
        tickets = [
            {"id": f"owner/repo#{number}", "kind": "implementation",
             "state": "done" if number <= 2 else "planned"}
            for number in (1, 2, 3, 4, 5)
        ]
        exception = {
            "original_cap": 4,
            "scope": "额外一张迁移工单",
            "source": "HANDOFF.md 2026-10-27",
            "approved_words": "8 个决定都按推荐答案",
        }
        data = self.manifest(tickets=tickets, exceptions=[exception])

        proc = self.run_cli(self.write(data))

        self.assertEqual(proc.returncode, 0, proc.stderr.decode("utf-8"))
        out = proc.stdout.decode("utf-8")
        self.assertIn("已规划 5 / 已完成 2 / 上限 4", out)
        self.assertIn("原上限: 4", out)
        self.assertIn("范围=额外一张迁移工单", out)
        self.assertIn("来源=HANDOFF.md 2026-10-27", out)
        self.assertIn("批准原话=8 个决定都按推荐答案", out)
        self.assertIn("警告", out)
        self.assertIn("不是继续的授权", out)

        raised = self.run_cli(self.write(
            self.manifest(cap=5, tickets=tickets, exceptions=[exception]), "raised.json",
        ))
        self.assertEqual(raised.returncode, 0, raised.stderr.decode("utf-8"))
        raised_out = raised.stdout.decode("utf-8")
        self.assertIn("上限 5", raised_out)
        self.assertIn("原上限: 4", raised_out)
        self.assertIn("超过原上限 4", raised_out)

        unsourced = self.run_cli(self.write(self.manifest(cap=5, tickets=tickets), "unsourced.json"))
        self.assertEqual(unsourced.returncode, 2)
        self.assertIn("需要带来源的例外", unsourced.stderr.decode("utf-8"))
        self.assertNotIn("实施票:", unsourced.stdout.decode("utf-8"))

    def test_invalid_manifests_fail_aggregately_without_a_summary(self):
        cases = [
            ("unknown schema", self.manifest(schema=2), "schema"),
            ("boolean schema", self.manifest(schema=True), "schema"),
            ("nonpositive cap", self.manifest(cap=0), "cap"),
            ("bad ticket id", self.manifest(tickets=[
                {"id": "nope", "kind": "implementation", "state": "planned"},
            ]), "tickets[0].id"),
            ("bad state", self.manifest(tickets=[
                {"id": "owner/repo#1", "kind": "implementation", "state": "blocked"},
            ]), "tickets[0].state"),
            ("bad kind", self.manifest(tickets=[
                {"id": "owner/repo#1", "kind": "chore", "state": "planned"},
            ]), "tickets[0].kind"),
            ("conflicting duplicate", self.manifest(tickets=[
                {"id": "owner/repo#1", "kind": "implementation", "state": "planned"},
                {"id": "owner/repo#1", "kind": "implementation", "state": "done"},
            ]), "冲突"),
            ("missing exception source", self.manifest(exceptions=[{
                "original_cap": 4, "scope": "范围", "approved_words": "原话",
            }]), "exceptions[0].source"),
            ("exception rewrites original cap", self.manifest(exceptions=[{
                "original_cap": 5, "scope": "范围", "source": "来源", "approved_words": "原话",
            }]), "exceptions[0].original_cap"),
        ]
        for name, data, needle in cases:
            with self.subTest(name):
                proc = self.run_cli(self.write(data, f"{name.replace(' ', '_')}.json"))
                stderr = proc.stderr.decode("utf-8")
                self.assertEqual(proc.returncode, 2, stderr)
                self.assertIn(needle, stderr)
                self.assertNotIn("实施票:", proc.stdout.decode("utf-8"))

        aggregated = self.run_cli(self.write(self.manifest(schema=9, cap=-1, tickets="nope"), "many.json"))
        stderr = aggregated.stderr.decode("utf-8")
        self.assertEqual(aggregated.returncode, 2)
        for needle in ("schema", "cap", "tickets"):
            self.assertIn(needle, stderr)
        self.assertIn("计划清单无效", stderr)

        surrogate = self.write(
            self.manifest(exceptions=[{
                "original_cap": 4, "scope": "范围", "source": "\ud800", "approved_words": "原话",
            }]),
            "surrogate.json",
            ensure_ascii=True,
        )
        unencodable = self.run_cli(surrogate)
        unencodable_stderr = unencodable.stderr.decode("utf-8")
        self.assertEqual(unencodable.returncode, 2, unencodable_stderr)
        self.assertIn("exceptions[0].source", unencodable_stderr)
        self.assertNotIn("实施票:", unencodable.stdout.decode("utf-8"))

        missing = self.run_cli(self.dir / "absent.json")
        self.assertEqual(missing.returncode, 2)
        self.assertIn("无法读取", missing.stderr.decode("utf-8"))


if __name__ == "__main__":
    unittest.main()
