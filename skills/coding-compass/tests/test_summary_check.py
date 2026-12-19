import importlib.util
import json
import os
from pathlib import Path
import shutil
import sys
import tempfile
import unittest

SCRIPTS_DIR = Path(__file__).resolve().parent.parent / "scripts"
if str(SCRIPTS_DIR) not in sys.path:
    sys.path.insert(0, str(SCRIPTS_DIR))

spec_hook = importlib.util.spec_from_file_location("agy_guard_hook", SCRIPTS_DIR / "agy-guard-hook.py")
agy_guard = importlib.util.module_from_spec(spec_hook)
spec_hook.loader.exec_module(agy_guard)

try:
    from agy_task.summary_check import check_human_summary
except ImportError:
    check_human_summary = None


class TestSummaryChecker(unittest.TestCase):
    def setUp(self):
        if check_human_summary is None:
            self.fail("check_human_summary is not implemented yet")

    def test_good_summary(self):
        text = """Here is the work done.
## Summary for humans
Asked: 优化用户登录流程
Why: 方便新用户快速上手
Did: 改进了密码输入错误的提示语言
Result: 用户看到更通俗的提示文字
Left: 无
"""
        issues = check_human_summary(text)
        self.assertEqual(issues, [])

    def test_missing_why(self):
        text = """## Summary for humans
Asked: 优化用户登录流程
Did: 改进了提示
Result: 成功
Left: 无
"""
        issues = check_human_summary(text)
        self.assertIn("missing_field:why", issues)

    def test_uses_last_summary_block(self):
        text = """First draft:
## Summary for humans
Asked: 优化 API
Did: 增加 endpoint
Result: 成功
Left: 无

Final answer:
## Summary for humans
Asked: 优化用户登录流程
Why: 方便新用户快速上手
Did: 改进了密码输入错误的提示语言
Result: 用户看到更通俗的提示文字
Left: 无
"""
        issues = check_human_summary(text)
        self.assertEqual(issues, [])

    def test_missing_section(self):
        text = "Done without any summary section."
        issues = check_human_summary(text)
        self.assertTrue(any("missing_section" in i or "section" in i.lower() for i in issues))

    def test_missing_fields(self):
        text = """## Summary for humans
Asked: 优化登录
Did: 修改提示
"""
        issues = check_human_summary(text)
        self.assertTrue(any("result" in i.lower() for i in issues))
        self.assertTrue(any("left" in i.lower() for i in issues))

    def test_too_long_summary(self):
        text = """## Summary for humans
Asked: 任务
Did: 处理
Result: 成功
Left: 无
Line 5
Line 6
Line 7
Line 8
Line 9
"""
        issues = check_human_summary(text)
        self.assertTrue(any("8" in i or "line" in i.lower() or "too_long" in i.lower() for i in issues))

    def test_summary_stops_before_body_after_blank(self):
        bodies = (
            "### Findings\n" + "\n".join(["改了 src/app.py 的 API 端点"] * 10),
            "普通段落：改了 src/app.py 的 API 端点\n第二行\n第三行\n第四行\n第五行",
        )
        for body in bodies:
            with self.subTest(body=body[:12]):
                text = (
                    "Executing: worker | In scope: test | Out of scope: none | "
                    "Validation: smallest | Authority: worker\n\n"
                    "## Summary for humans\n"
                    "Asked: 优化登录\nWhy: 让提示更清楚\nDid: 改了提示文字\n"
                    "Result: 登录提示更清楚\nLeft: 无\n\n"
                    f"{body}\n\n## Receipt\n- Conclusion: completed\n"
                )
                self.assertEqual(check_human_summary(text), [])

    def test_jargon_summaries(self):
        jargon_samples = [
            ("Contains API", "Asked: 提供 API 接口\nDid: 完成\nResult: 正常\nLeft: 无"),
            ("Contains endpoint", "Asked: 增加 endpoint\nDid: 完成\nResult: 正常\nLeft: 无"),
            ("Contains refactor", "Asked: 任务\nDid: 进行 refactor 代码\nResult: 正常\nLeft: 无"),
            ("Contains regex", "Asked: 任务\nDid: 编写 regex 匹配\nResult: 正常\nLeft: 无"),
            ("Contains DevTools", "Asked: 任务\nDid: 打开 DevTools 调试\nResult: 正常\nLeft: 无"),
            ("Contains CDP", "Asked: 任务\nDid: 使用 CDP 协议\nResult: 正常\nLeft: 无"),
            ("Contains unit test", "Asked: 任务\nDid: 编写 unit test 测试\nResult: 正常\nLeft: 无"),
            ("Contains fast set", "Asked: 任务\nDid: 跑 fast set 验证\nResult: 正常\nLeft: 无"),
            ("Contains worktree", "Asked: 任务\nDid: 切换 worktree 目录\nResult: 正常\nLeft: 无"),
            ("Contains commit SHA", "Asked: 任务\nDid: 记录 commit SHA 值\nResult: 正常\nLeft: 无"),
            ("Contains backticks", "Asked: 任务\nDid: 修改 `config` 设置\nResult: 正常\nLeft: 无"),
            ("Contains file path", "Asked: 任务\nDid: 修改了 src/app/login.py 文件\nResult: 正常\nLeft: 无"),
        ]
        for name, body in jargon_samples:
            full_text = f"## Summary for humans\n{body}"
            issues = check_human_summary(full_text)
            self.assertTrue(len(issues) > 0, f"Expected issues for jargon test '{name}', got none")


class TestStopHookSummaryCheck(unittest.TestCase):
    def setUp(self):
        self.temp_dir = Path(tempfile.mkdtemp(prefix="test_stop_summary_"))
        self.runs_dir = self.temp_dir / "runs"
        self.runs_dir.mkdir(parents=True, exist_ok=True)
        self.run_id = "test-stop-run"
        self.run_dir = self.runs_dir / self.run_id
        self.run_dir.mkdir(parents=True, exist_ok=True)

        self.orig_env = os.environ.copy()
        os.environ["AGY_TASK_RUNS_DIR"] = str(self.runs_dir)
        os.environ["AGY_TASK_RUN_ID"] = self.run_id

    def tearDown(self):
        os.environ.clear()
        os.environ.update(self.orig_env)
        shutil.rmtree(self.temp_dir, ignore_errors=True)

    def _create_transcript_jsonl(self, assistant_text: str) -> Path:
        t_path = self.temp_dir / "transcript.jsonl"
        lines = [
            json.dumps({"source": "USER", "content": "do work"}),
            json.dumps({"source": "MODEL", "content": assistant_text}),
        ]
        t_path.write_text("\n".join(lines), encoding="utf-8")
        return t_path

    def test_stop_asks_once_then_allows(self):
        # Bad summary with jargon and missing fields
        bad_reply = """## Summary for humans
Asked: 优化 API
Did: 修改了 src/main.py
"""
        t_path = self._create_transcript_jsonl(bad_reply)
        payload = {
            "terminationReason": "NO_TOOL_CALL",
            "fullyIdle": True,
            "transcriptPath": str(t_path),
            "executionNum": 1,
        }

        # First Stop call -> ask to rewrite (decision: continue)
        res1 = agy_guard.evaluate_stop(payload)
        self.assertEqual(res1.get("decision"), "continue")
        self.assertIn("reason", res1)
        self.assertTrue((self.run_dir / "summary_check.marker").exists(), "Marker must be created")

        # Second Stop call -> allows (decision: "")
        res2 = agy_guard.evaluate_stop(payload)
        self.assertEqual(res2.get("decision", ""), "")

    def test_stop_allows_good_summary(self):
        good_reply = """## Summary for humans
Asked: 优化说明
Why: 让信息更清晰
Did: 简化了文字
Result: 更加直观
Left: 无
"""
        t_path = self._create_transcript_jsonl(good_reply)
        payload = {
            "terminationReason": "NO_TOOL_CALL",
            "fullyIdle": True,
            "transcriptPath": str(t_path),
            "executionNum": 1,
        }
        res = agy_guard.evaluate_stop(payload)
        self.assertEqual(res.get("decision", ""), "")

    def test_stop_hook_skipped_when_not_idle(self):
        bad_reply = """## Summary for humans
Asked: 优化 API
Did: 修改了 src/main.py
"""
        t_path = self._create_transcript_jsonl(bad_reply)
        payload = {
            "terminationReason": "NO_TOOL_CALL",
            "fullyIdle": False,
            "transcriptPath": str(t_path),
            "executionNum": 1,
        }
        res = agy_guard.evaluate_stop(payload)
        self.assertEqual(res.get("decision"), "continue")
        self.assertIn("Background commands are still running", res.get("reason", ""))
        self.assertNotIn("Summary for humans has issues", res.get("reason", ""))
        self.assertFalse((self.run_dir / "summary_check.marker").exists())

    def test_stop_hook_marker_per_turn(self):
        turns_dir = self.run_dir / "turns"
        turn1 = turns_dir / "001"
        turn2 = turns_dir / "002"
        turn1.mkdir(parents=True, exist_ok=True)
        turn2.mkdir(parents=True, exist_ok=True)

        bad_reply = """## Summary for humans
Asked: 优化 API
"""
        t_path = self._create_transcript_jsonl(bad_reply)
        payload = {
            "terminationReason": "NO_TOOL_CALL",
            "fullyIdle": True,
            "transcriptPath": str(t_path),
            "executionNum": 1,
        }
        res = agy_guard.evaluate_stop(payload)
        self.assertEqual(res.get("decision"), "continue")
        self.assertTrue((turn2 / "summary_check.marker").exists())
        self.assertFalse((turn1 / "summary_check.marker").exists())
        self.assertFalse((self.run_dir / "summary_check.marker").exists())

    def test_stop_silently_skips_unreadable_transcript(self):
        payload = {
            "terminationReason": "NO_TOOL_CALL",
            "fullyIdle": True,
            "transcriptPath": str(self.temp_dir / "nonexistent.jsonl"),
            "executionNum": 1,
        }
        res = agy_guard.evaluate_stop(payload)
        self.assertEqual(res.get("decision", ""), "")


if __name__ == "__main__":
    unittest.main()
