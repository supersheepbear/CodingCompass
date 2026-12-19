"""New-ticket creation uses a separately written, checked human body."""

import contextlib
import io
from pathlib import Path
import subprocess
import sys
import tempfile
import unittest
from types import SimpleNamespace
from unittest.mock import patch

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "scripts"))
from agy_task.cli import build_parser
from agy_task.ticket_rule import create_new_ticket_if_requested, create_ticket_via_gh, enforce_ticket_rule


PLAIN_BODY = """## 大白话

这次把登录偶尔失败的问题修好了，改完会先测再合。

## 完成标准

- 登录连续一百次都成功。

## 给 AI 的细节

- 改的是 `auth/login.py`。
"""


class NewTicketBodyTests(unittest.TestCase):
    def test_create_uses_the_supplied_human_body(self):
        with tempfile.TemporaryDirectory() as tmp:
            body = Path(tmp) / "ticket.md"
            body.write_text(PLAIN_BODY, encoding="utf-8")
            args = SimpleNamespace(new_ticket="修复登录", ticket_body=str(body), runs_dir=None)
            with patch("agy_task.ticket_rule.create_ticket_via_gh", return_value={"repo": "o/r", "number": 93}) as create, \
                    patch("agy_task.run_summary.sync_repo_warning"):
                links = create_new_ticket_if_requested(args, {"repo": "o/r", "number": 85, "title": "Spec"}, [])
            self.assertEqual(links, [{"repo": "o/r", "number": 93}])
            self.assertEqual(create.call_args.args[2], PLAIN_BODY)
            self.assertNotIn("## Goal", create.call_args.args[2])

    def test_body_label_parent_and_gh_failure_paths(self):
        body = PLAIN_BODY
        for failure in (None, "link", "create", "lookup", "exception"):
            calls, bodies = [], []

            def gh(cmd, **kwargs):
                calls.append(cmd)
                if "create" in cmd:
                    bodies.append(Path(cmd[cmd.index("--body-file") + 1]).read_text(encoding="utf-8"))
                    if failure == "exception":
                        raise OSError("不可用")
                    return subprocess.CompletedProcess(cmd, int(failure == "create"), "https://github.com/o/r/issues/93", "创建失败" if failure == "create" else "")
                if "--jq" in cmd:
                    return subprocess.CompletedProcess(cmd, 0, "损坏" if failure == "lookup" else "12345", "")
                return subprocess.CompletedProcess(cmd, int(failure == "link"), "", "关联失败" if failure == "link" else "")

            with self.subTest(failure=failure), patch("agy_task.ticket_rule.is_gh_available", return_value=(True, ["gh"])), \
                    patch("agy_task.ticket_rule.subprocess.run", side_effect=gh), \
                    contextlib.redirect_stderr(io.StringIO()) as err, contextlib.redirect_stdout(io.StringIO()) as out:
                if failure in {"create", "exception"}:
                    with self.assertRaises(SystemExit) as stopped:
                        create_ticket_via_gh({"repo": "o/r", "number": 85}, "计算提速", body)
                    self.assertEqual(stopped.exception.code, 1)
                    self.assertEqual(len(calls), 1)
                    self.assertIn("停止派发", err.getvalue())
                else:
                    self.assertEqual(create_ticket_via_gh({"repo": "o/r", "number": 85}, "计算提速", body), {"repo": "o/r", "number": 93})
                    if failure:
                        self.assertIn("已创建 o/r#93", err.getvalue())
                        self.assertIn("继续派发", err.getvalue())
                    else:
                        self.assertIn("repos/o/r/issues/85/sub_issues", calls[-1])
                        self.assertIn("sub_issue_id=12345", calls[-1])
                        self.assertIn("已关联", out.getvalue())
                self.assertIn("Parent: #85", bodies[0])
                self.assertIn("这次把登录偶尔失败的问题修好了", bodies[0])
                self.assertNotIn("## 给 AI 的细节", bodies[0].split("Parent: #85", 1)[0])
                self.assertEqual(calls[0][calls[0].index("--label") + 1], "ready-for-agent")

    def test_empty_or_detail_only_ticket_body_is_refused_before_gh(self):
        cases = ("", "  \n\t\n", "## 给 AI 的细节\n\n- `auth/login.py`\n")
        for content in cases:
            with self.subTest(content=repr(content)), tempfile.TemporaryDirectory() as tmp:
                body = Path(tmp) / "ticket.md"
                body.write_text(content, encoding="utf-8")
                args = SimpleNamespace(new_ticket="修复登录", ticket_body=str(body), runs_dir=None)
                with patch("agy_task.ticket_rule.create_ticket_via_gh") as create, \
                        contextlib.redirect_stderr(io.StringIO()) as err, self.assertRaises(SystemExit) as stopped:
                    create_new_ticket_if_requested(args, {"repo": "o/r", "number": 85, "title": "Spec"}, [])
                self.assertEqual(stopped.exception.code, 2)
                create.assert_not_called()
                self.assertIn("no human-readable text", err.getvalue())

    def test_new_ticket_without_a_body_file_is_refused(self):
        args = build_parser().parse_args([
            "spawn", "--id", "x", "--brief", "b.md", "--cwd", ".", "--why", "test",
            "--new-ticket", "修复登录", "--spec", "owner/repo#85",
        ])
        with contextlib.redirect_stderr(io.StringIO()) as err, self.assertRaises(SystemExit) as stopped:
            enforce_ticket_rule(args, runs_dir=Path(tempfile.gettempdir()) / "no-such-runs")
        self.assertEqual(stopped.exception.code, 2)
        self.assertIn("--ticket-body", err.getvalue())

    def test_a_body_with_code_words_before_the_detail_section_is_refused(self):
        with tempfile.TemporaryDirectory() as tmp:
            body = Path(tmp) / "ticket.md"
            body.write_text("## 大白话\n改的是 `auth/login.py`。\n", encoding="utf-8")
            args = build_parser().parse_args([
                "spawn", "--id", "x", "--brief", "b.md", "--cwd", ".", "--why", "test",
                "--new-ticket", "修复登录", "--ticket-body", str(body), "--spec", "owner/repo#85",
            ])
            with contextlib.redirect_stderr(io.StringIO()) as err, self.assertRaises(SystemExit) as stopped:
                enforce_ticket_rule(args, runs_dir=Path(tempfile.gettempdir()) / "no-such-runs")
            self.assertEqual(stopped.exception.code, 2)
            self.assertIn("human-speak", err.getvalue())
            self.assertIn("第 2 行", err.getvalue())
            self.assertIn("## 给 AI 的细节", err.getvalue())


if __name__ == "__main__":
    unittest.main()
