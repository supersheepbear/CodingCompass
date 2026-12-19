"""Finish replaces the explicit full-suite placeholder before opening a PR."""

import json
import os
from pathlib import Path
import sys
import unittest
from unittest import mock

os.environ["CODING_COMPASS_TEST"] = "1"
os.environ.pop("AGY_TASK_RUN_ID", None)

TESTS_DIR = Path(__file__).resolve().parent
if str(TESTS_DIR) not in sys.path:
    sys.path.insert(0, str(TESTS_DIR))

try:
    from .test_finish_cmd import BODY, FinishCommandTest, SHIP_OK
except ImportError:
    from test_finish_cmd import BODY, FinishCommandTest, SHIP_OK

PLACEHOLDER_BODY = BODY.replace(
    "修改前没有统一收尾入口；修改后一条命令串起预检、正文返工和全测。",
    "完整测试：待补",
)
EXTRA_PLACEHOLDER_BODY = PLACEHOLDER_BODY.replace(
    "新增收尾命令。", "新增收尾命令；发布说明：待补。"
)
PARTIAL_PLACEHOLDER_BODY = BODY.replace(
    "修改前没有统一收尾入口；修改后一条命令串起预检、正文返工和全测。",
    "完整测试：待补充测试范围",
)
LINUX_PLACEHOLDER_BODY = BODY.replace(
    "修改前没有统一收尾入口；修改后一条命令串起预检、正文返工和全测。",
    "完整测试：待补 Linux 回归结果",
)
ANGLE_PLACEHOLDER_BODY = BODY.replace(
    "修改前没有统一收尾入口；修改后一条命令串起预检、正文返工和全测。",
    "完整测试：<全测数字>\n\n完整测试结果：<全测数字>。",
)
SUPERVISOR_PLACEHOLDER_BODY = BODY.replace(
    "修改前没有统一收尾入口；修改后一条命令串起预检、正文返工和全测。",
    "完整测试：待主管填入",
)
COMBINED_PLACEHOLDER_BODY = BODY.replace(
    "修改前没有统一收尾入口；修改后一条命令串起预检、正文返工和全测。",
    "完整测试：待补（<全测数字>）\n\n完整测试结果：待主管填入。\n\n完整测试结果待补",
)
NON_EVIDENCE_PLACEHOLDER_BODY = BODY.replace(
    "修改前没有统一收尾入口；修改后一条命令串起预检、正文返工和全测。",
    "完整测试：待补\n\n说明：主管会在待主管填入后复核。",
)


class FinishPlaceholderTest(FinishCommandTest):
    def _record_counts(self, *, ran=2, failures=0, errors=0, skipped=0):
        path = self._record()
        data = json.loads(path.read_text(encoding="utf-8"))
        if isinstance(skipped, list):
            allowed_skips = list(skipped)
        elif isinstance(skipped, int):
            allowed_skips = [f"allowed-skip-{index}" for index in range(skipped)]
        else:
            allowed_skips = []
        data.update(
            ran=ran, failures=failures, errors=errors, skipped=skipped,
            allowed_skips=allowed_skips,
        )
        path.write_text(json.dumps(data), encoding="utf-8")
        return path

    def test_placeholder_is_filled_with_counts_and_short_sha_before_ship(self):
        self.body.write_text(PLACEHOLDER_BODY, encoding="utf-8")
        self._record()
        with mock.patch(
            "agy_task.commands.finish_cmd._ship_pr", return_value=SHIP_OK
        ) as ship:
            result = self._finish("--ship")
        self.assertEqual(result.returncode, 0, result.stdout + result.stderr)
        text = self.body.read_text(encoding="utf-8")
        self.assertIn("完整测试：2 个测试全过（跳过 0 个）", text)
        self.assertIn(f"提交 {self.sha[:8]}", text)
        self.assertNotIn("待补", text)
        ship.assert_called_once()
        self.assertIn("可以发布", result.stdout)

    def test_angle_placeholder_is_filled_with_counts_before_ship(self):
        self.body.write_text(ANGLE_PLACEHOLDER_BODY, encoding="utf-8")
        self._record_counts(ran=5, skipped=2)
        expected = f"3 个测试全过（跳过 2 个），提交 {self.sha[:8]}"

        def ship_pr(args, cwd, body_file, *rest):
            self.assertNotIn("<全测数字>", Path(body_file).read_text(encoding="utf-8"))
            return SHIP_OK

        with mock.patch(
            "agy_task.commands.finish_cmd._ship_pr", side_effect=ship_pr
        ) as ship:
            result = self._finish("--ship")
        self.assertEqual(result.returncode, 0, result.stdout + result.stderr)
        text = self.body.read_text(encoding="utf-8")
        self.assertIn(f"完整测试：{expected}", text)
        self.assertIn(f"完整测试结果：{expected}", text)
        self.assertEqual(text.count(expected), 2)
        self.assertNotIn("<全测数字>", text)
        ship.assert_called_once()

    def test_skipped_list_record_fills_its_length(self):
        self.body.write_text(ANGLE_PLACEHOLDER_BODY, encoding="utf-8")
        self._record_counts(ran=5, skipped=["tests.test_a", "tests.test_b"])
        expected = f"3 个测试全过（跳过 2 个），提交 {self.sha[:8]}"
        with mock.patch(
            "agy_task.commands.finish_cmd._ship_pr", return_value=SHIP_OK
        ) as ship:
            result = self._finish("--ship")
        self.assertEqual(result.returncode, 0, result.stdout + result.stderr)
        text = self.body.read_text(encoding="utf-8")
        self.assertIn(f"完整测试：{expected}", text)
        self.assertNotIn("<全测数字>", text)
        ship.assert_called_once()

    def test_unknown_skipped_type_falls_back_to_zero(self):
        self.body.write_text(ANGLE_PLACEHOLDER_BODY, encoding="utf-8")
        self._record_counts(ran=5, skipped={"unexpected": 1})
        expected = f"5 个测试全过（跳过 0 个），提交 {self.sha[:8]}"
        with mock.patch(
            "agy_task.commands.finish_cmd._ship_pr", return_value=SHIP_OK
        ) as ship:
            result = self._finish("--ship")
        self.assertEqual(result.returncode, 0, result.stdout + result.stderr)
        self.assertIn(expected, self.body.read_text(encoding="utf-8"))
        ship.assert_called_once()

    def test_supervisor_placeholder_is_filled_with_counts_before_ship(self):
        self.body.write_text(SUPERVISOR_PLACEHOLDER_BODY, encoding="utf-8")
        self._record()
        with mock.patch(
            "agy_task.commands.finish_cmd._ship_pr", return_value=SHIP_OK
        ) as ship:
            result = self._finish("--ship")
        self.assertEqual(result.returncode, 0, result.stdout + result.stderr)
        text = self.body.read_text(encoding="utf-8")
        self.assertIn("完整测试：2 个测试全过（跳过 0 个）", text)
        self.assertNotIn("待主管", text)
        ship.assert_called_once()

    def test_combined_evidence_spellings_are_replaced(self):
        self.body.write_text(COMBINED_PLACEHOLDER_BODY, encoding="utf-8")
        self._record_counts(ran=5, skipped=2)
        expected = f"3 个测试全过（跳过 2 个），提交 {self.sha[:8]}"
        with mock.patch(
            "agy_task.commands.finish_cmd._ship_pr", return_value=SHIP_OK
        ) as ship:
            result = self._finish("--ship")
        self.assertEqual(result.returncode, 0, result.stdout + result.stderr)
        text = self.body.read_text(encoding="utf-8")
        self.assertIn(f"完整测试：{expected}", text)
        self.assertIn(f"完整测试结果：{expected}", text)
        self.assertEqual(text.count(expected), 3)
        self.assertNotIn("<全测数字>", text)
        self.assertNotIn("待补", text)
        self.assertNotIn("待主管", text)
        ship.assert_called_once()

    def test_non_evidence_placeholder_lines_are_ignored(self):
        self.body.write_text(NON_EVIDENCE_PLACEHOLDER_BODY, encoding="utf-8")
        self._record()
        with mock.patch(
            "agy_task.commands.finish_cmd._ship_pr", return_value=SHIP_OK
        ) as ship:
            result = self._finish("--ship")
        self.assertEqual(result.returncode, 0, result.stdout + result.stderr)
        text = self.body.read_text(encoding="utf-8")
        self.assertIn("完整测试：2 个测试全过（跳过 0 个）", text)
        self.assertIn("说明：主管会在待主管填入后复核。", text)
        ship.assert_called_once()

    def test_angle_placeholder_without_record_refuses_before_ship(self):
        self.body.write_text(ANGLE_PLACEHOLDER_BODY, encoding="utf-8")
        with (
            mock.patch("agy_task.commands.finish_cmd._preflight", return_value=[]),
            mock.patch("agy_task.commands.finish_cmd._ship_pr") as ship,
        ):
            result = self._finish("--ship")
        self.assertEqual(result.returncode, 1)
        self.assertIn("cannot read full-suite counts", result.stdout)
        self.assertIn("<全测数字>", self.body.read_text(encoding="utf-8"))
        ship.assert_not_called()

    def test_non_evidence_publish_note_is_not_treated_as_a_placeholder(self):
        self.body.write_text(EXTRA_PLACEHOLDER_BODY, encoding="utf-8")
        self._record()
        with mock.patch(
            "agy_task.commands.finish_cmd._ship_pr", return_value=SHIP_OK
        ) as ship:
            result = self._finish("--ship")
        self.assertEqual(result.returncode, 0, result.stdout + result.stderr)
        text = self.body.read_text(encoding="utf-8")
        self.assertIn("完整测试：2 个测试全过（跳过 0 个）", text)
        self.assertIn("发布说明：待补。", text)
        ship.assert_called_once()

    def test_partial_evidence_line_value_is_replaced(self):
        self.body.write_text(PARTIAL_PLACEHOLDER_BODY, encoding="utf-8")
        self._record()
        with mock.patch(
            "agy_task.commands.finish_cmd._ship_pr", return_value=SHIP_OK
        ) as ship:
            result = self._finish("--ship")
        self.assertEqual(result.returncode, 0, result.stdout + result.stderr)
        text = self.body.read_text(encoding="utf-8")
        self.assertIn("完整测试：2 个测试全过（跳过 0 个）", text)
        self.assertNotIn("待补充", text)
        ship.assert_called_once()

    def test_non_evidence_placeholder_spellings_are_left_alone(self):
        cases = {
            "paragraph": "全绿。完整测试：待补。",
            "prefix": "合并前的完整测试：待补。",
        }
        for name, evidence in cases.items():
            with self.subTest(name=name):
                self.body.write_text(
                    BODY.replace(
                        "修改前没有统一收尾入口；修改后一条命令串起预检、正文返工和全测。",
                        evidence,
                    ),
                    encoding="utf-8",
                )
                self._record()
                with mock.patch(
                    "agy_task.commands.finish_cmd._ship_pr", return_value=SHIP_OK
                ) as ship:
                    result = self._finish("--ship")
                self.assertEqual(result.returncode, 0, result.stdout + result.stderr)
                self.assertIn(evidence, self.body.read_text(encoding="utf-8"))
                ship.assert_called_once()

    def test_evidence_line_with_trailing_text_is_replaced(self):
        self.body.write_text(LINUX_PLACEHOLDER_BODY, encoding="utf-8")
        self._record()
        with mock.patch(
            "agy_task.commands.finish_cmd._ship_pr", return_value=SHIP_OK
        ) as ship:
            result = self._finish("--ship")
        self.assertEqual(result.returncode, 0, result.stdout + result.stderr)
        text = self.body.read_text(encoding="utf-8")
        self.assertIn("完整测试：2 个测试全过（跳过 0 个）", text)
        self.assertNotIn("待补 Linux 回归结果", text)
        ship.assert_called_once()

    def test_suite_failure_keeps_pr_closed_and_leaves_placeholder(self):
        self.body.write_text(PLACEHOLDER_BODY, encoding="utf-8")
        with (
            mock.patch("agy_task.commands.finish_cmd._run_full_suite", return_value=1),
            mock.patch("agy_task.commands.finish_cmd._ship_pr") as ship,
        ):
            result = self._finish("--ship")
        self.assertEqual(result.returncode, 1)
        self.assertIn("full suite failed", result.stdout)
        self.assertIn("待补", self.body.read_text(encoding="utf-8"))
        ship.assert_not_called()


def _iter_tests(suite):
    for test in suite:
        if isinstance(test, unittest.TestSuite):
            yield from _iter_tests(test)
        else:
            yield test


def load_tests(loader, standard_tests, pattern):
    own = {name for name in vars(FinishPlaceholderTest) if name.startswith("test")}
    return unittest.TestSuite(
        test for test in _iter_tests(standard_tests) if test._testMethodName in own
    )


if __name__ == "__main__":
    unittest.main()
