"""Publish-language guard: gh bodies must be human-readable before the AI details."""

import importlib.util
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path
from unittest import mock

HOOKS_DIR = Path(__file__).resolve().parent.parent / "user_hooks"
SCRIPTS_DIR = Path(__file__).resolve().parent.parent / "scripts"
for _p in (SCRIPTS_DIR, HOOKS_DIR):
    if str(_p) not in sys.path:
        sys.path.insert(0, str(_p))

import human_speak_check
from human_speak_check import check_body

spec = importlib.util.spec_from_file_location("guard_publish_language", HOOKS_DIR / "guard.py")
guard = importlib.util.module_from_spec(spec)
spec.loader.exec_module(guard)


def decide(command, root):
    event = {"tool_name": "Bash", "tool_input": {"command": command},
             "session_id": "publish", "cwd": str(root)}
    out = guard.decide(event, state=root / "state", home=root / "home") or {}
    return out.get("hookSpecificOutput", {})


GOOD_BODY = "## 大白话\n这次把登录偶尔失败修好了。\n\n## 给 AI 的细节\n改的是 `auth/login.py`。\n"


def skill_body(text):
    lines = text.splitlines()
    end = next(index for index, line in enumerate(lines[1:], 1) if line.strip() == "---")
    return "\n".join(lines[end + 1:]).lstrip()


class TestCheckBody(unittest.TestCase):
    def test_plain_text_ticket_refs_urls_and_details_pass(self):
        text = (
            "## 大白话\n这次把偶尔登录失败修好了。\n\nCloses #12\n"
            "参考 https://github.com/o/r/issues/12 和 owner/repo#12。\n\n"
            "## 给 AI 的细节\n改的是 `auth/login.py`。\n```python\nprint('x')\n```\n"
            "$ git status\n"
        )
        self.assertEqual(check_body(text), [])

    def test_mermaid_fence_is_allowed_but_other_fence_is_reported(self):
        text = (
            "## 大白话\n"
            "```mermaid\nflowchart TD\n    输入-->处理-->输出\n```\n"
            "```python\nprint('x')\n```\n"
        )
        problems = check_body(text)
        self.assertEqual(len(problems), 1, problems)
        self.assertIn("第 6 行", problems[0])
        self.assertIn("代码块", problems[0])

    def test_mermaid_content_is_checked_for_paths_and_inline_code(self):
        path_text = "## 大白话\n```mermaid\nflowchart TD\n    A[a/b.py]-->B\n```\n"
        problems = check_body(path_text)
        self.assertTrue(any("文件路径 a/b.py" in item for item in problems))
        code_text = "## 大白话\n```mermaid\nflowchart TD\n    A[`x`]-->B\n```\n"
        problems = check_body(code_text)
        self.assertTrue(any("反引号" in item for item in problems))

    def test_mermaid_does_not_check_command_lines(self):
        text = "## 大白话\n```mermaid\nflowchart TD\n    A[git status]-->B\n```\n"
        self.assertEqual(check_body(text), [])

    def test_lines_after_a_mermaid_fence_are_checked_again(self):
        text = (
            "## 大白话\n见 src/app.py\n```mermaid\nflowchart TD\n    git status\n```\n"
            "git status 看结果\n"
        )
        problems = check_body(text)
        self.assertTrue(any("第 2 行" in item and "文件路径" in item for item in problems))
        self.assertTrue(any("第 7 行" in item and "命令行" in item for item in problems))
        self.assertFalse(any("第 5 行" in item for item in problems))

    def test_code_words_paths_commands_and_code_blocks_are_reported(self):
        text = (
            "## 大白话\n"
            "改的是 `auth/login.py`，跑 `git diff` 看。\n"
            "```python\nprint('x')\n```\n"
            "见 /data/example/x.py。\n"
            "$ git status\n"
        )
        problems = check_body(text)
        self.assertIn("第 2 行", problems[0])
        self.assertTrue(any("反引号" in item and "auth/login.py" in item for item in problems))
        self.assertTrue(any("代码块" in item and "第 3 行" in item for item in problems))
        self.assertTrue(any("文件路径" in item and "/data/example/x.py" in item for item in problems))
        self.assertTrue(any("命令行" in item and "第 7 行" in item for item in problems))

    def test_relative_path_and_command_line_are_reported(self):
        problems = check_body("## 大白话\n改的是 a/b.py。\ngit status 看结果。\n")
        self.assertTrue(any("文件路径 a/b.py" in item for item in problems))
        self.assertTrue(any("命令行" in item for item in problems))

    def test_slash_between_chinese_words_is_not_a_path(self):
        line = "> codex官方账号并行上限/额度不够, 那才换api用."
        self.assertEqual(check_body("## 大白话\n" + line + "\n"), [])

    def test_final_path_definition_reports_each_kind(self):
        for token in ("a/b.py", "src/app.py:12", "src/app.py:12-20",
                      r"C:\Users\x\a.py", "~/x", "/srv/y", "./x", "../x", "a/b/c"):
            with self.subTest(token=token):
                problems = check_body(f"## 大白话\n见 {token}。\n")
                self.assertTrue(any(f"文件路径 {token}" in item for item in problems), problems)

    def test_final_path_definition_excludes_non_paths(self):
        cases = (
            "status/receipt", "spawn/resume", "PR/issue",
            "2026/12/07", "3/5", "A/B",
        )
        for token in cases:
            with self.subTest(token=token):
                self.assertEqual(check_body(f"## 大白话\n见 {token}。\n"), [])


class TestPublishGuard(unittest.TestCase):
    def test_inline_body_must_use_body_file(self):
        with tempfile.TemporaryDirectory() as temp:
            spec = decide('gh issue create --title "创建工单" --body "直接写在命令里"', Path(temp))
            self.assertEqual(spec["permissionDecision"], "deny")
            self.assertIn("--body-file", spec["permissionDecisionReason"])

    def test_good_body_file_gets_the_full_prompt_once_then_a_short_pointer(self):
        with tempfile.TemporaryDirectory() as temp:
            root = Path(temp)
            body = root / "body.md"
            body.write_text(GOOD_BODY, encoding="utf-8")
            command = f"gh pr create --title 新建 --body-file {body}"
            first = decide(command, root)
            self.assertNotIn("permissionDecision", first)
            self.assertIn("Reminder (G5)", first["additionalContext"])
            self.assertTrue((root / "state" / "publish.writing-full").is_file())
            second = decide(command, root)
            self.assertNotIn("permissionDecision", second)
            ctx = second["additionalContext"]
            self.assertIn("Reminder (G5)", ctx)
            self.assertIn("本会话已看过写作规范全文", ctx)
            self.assertIn("24 小时", ctx)
            self.assertIn("human-speak", ctx)

    def test_short_pointer_names_the_skill_file_that_supplies_the_prompt(self):
        with tempfile.TemporaryDirectory() as temp:
            root = Path(temp)
            skill = root / "home" / ".agents" / "skills" / "human-speak" / "SKILL.md"
            skill.parent.mkdir(parents=True)
            skill.write_text("---\nname: human-speak\n---\n安装版写作指令。\n", encoding="utf-8")
            good = root / "good.md"
            good.write_text(GOOD_BODY, encoding="utf-8")
            command = f"gh pr create --title 好 --body-file {good}"
            first = decide(command, root)
            self.assertIn("安装版写作指令", first["additionalContext"])
            second = decide(command, root)
            self.assertIn(skill.as_posix(), second["additionalContext"])
            self.assertNotIn("安装版写作指令", second["additionalContext"])

    def test_unusable_state_keeps_the_full_prompt_and_does_not_block(self):
        with tempfile.TemporaryDirectory() as temp:
            root = Path(temp)
            (root / "state").write_text("not a directory", encoding="utf-8")
            body = root / "body.md"
            body.write_text(GOOD_BODY, encoding="utf-8")
            command = f"gh pr create --title 新建 --body-file {body}"
            for _ in range(2):
                spec = decide(command, root)
                self.assertNotIn("permissionDecision", spec)
                self.assertIn("Reminder (G5)", spec["additionalContext"])

    def test_bad_body_file_and_title_are_denied(self):
        with tempfile.TemporaryDirectory() as temp:
            root = Path(temp)
            body = root / "body.md"
            body.write_text("## 大白话\n改的是 `src/app.py`。\n", encoding="utf-8")
            spec = decide(f"gh pr create --title 新建 --body-file {body}", root)
            self.assertEqual(spec["permissionDecision"], "deny")
            self.assertIn("文件路径", spec["permissionDecisionReason"])
            body.write_text("## 大白话\n事情说清楚了。\n", encoding="utf-8")
            spec = decide(f"gh pr create --title '修 src/app.py' --body-file {body}", root)
            self.assertEqual(spec["permissionDecision"], "deny")
            self.assertIn("标题", spec["permissionDecisionReason"])

    def test_attached_short_options_are_recognized(self):
        with tempfile.TemporaryDirectory() as temp:
            root = Path(temp)
            bad = root / "bad.md"
            bad.write_text("## 大白话\n改的是 `src/app.py`。\n", encoding="utf-8")
            spec = decide('gh issue comment 12 -b"直接写在命令里"', root)
            self.assertEqual(spec["permissionDecision"], "deny")
            spec = decide(f"gh pr create -F{bad} --title 好", root)
            self.assertEqual(spec["permissionDecision"], "deny")
            self.assertIn("src/app.py", spec["permissionDecisionReason"])
            good = root / "good.md"
            good.write_text(GOOD_BODY, encoding="utf-8")
            spec = decide(f"gh pr create -t'修 src/app.py' -F{good}", root)
            self.assertEqual(spec["permissionDecision"], "deny")
            self.assertIn("标题", spec["permissionDecisionReason"])

    def test_fill_and_stdin_body_are_denied(self):
        with tempfile.TemporaryDirectory() as temp:
            root = Path(temp)
            cases = (
                ("gh pr create --title 好 --fill", "文件"),
                ("gh pr create --title 好 -f", "文件"),
                ("gh issue comment 12 --body-file -", "标准输入"),
                ("gh pr create --title 好 -F-", "标准输入"),
            )
            for command, expected in cases:
                with self.subTest(command=command):
                    spec = decide(command, root)
                    self.assertEqual(spec["permissionDecision"], "deny")
                    self.assertIn("--body-file", spec["permissionDecisionReason"])
                    self.assertIn(expected, spec["permissionDecisionReason"])

    def test_environment_prefixes_are_recognized(self):
        with tempfile.TemporaryDirectory() as temp:
            root = Path(temp)
            good = root / "good.md"
            good.write_text(GOOD_BODY, encoding="utf-8")
            for command in (
                'GH_TOKEN=x gh pr create --title 好 --body "直接写"',
                'GH_HOST=y gh issue comment 12 -b"直接写"',
                'env GH_TOKEN=z gh pr create --title 好 --body "直接写"',
            ):
                with self.subTest(command=command):
                    spec = decide(command, root)
                    self.assertEqual(spec["permissionDecision"], "deny")
                    self.assertIn("--body-file", spec["permissionDecisionReason"])
            spec = decide(f"GH_TOKEN=x gh pr create --title 好 --body-file {good}", root)
            self.assertNotIn("permissionDecision", spec)
            self.assertIn("Reminder (G5)", spec["additionalContext"])

    def test_installed_skill_file_supplies_the_prompt(self):
        with tempfile.TemporaryDirectory() as temp:
            root = Path(temp)
            skill = root / "home" / ".agents" / "skills" / "human-speak" / "SKILL.md"
            skill.parent.mkdir(parents=True)
            skill.write_text("---\nname: human-speak\n---\n安装版写作指令。\n", encoding="utf-8")
            good = root / "good.md"
            good.write_text(GOOD_BODY, encoding="utf-8")
            spec = decide(f"gh pr create --title 好 --body-file {good}", root)
            self.assertIn("安装版写作指令", spec["additionalContext"])

    def test_writing_prompt_equals_skill_file_original(self):
        repo = Path(__file__).resolve().parents[3]
        source = subprocess.run(
            ["git", "show", "HEAD:skills/human-speak/SKILL.md"],
            cwd=repo, check=True, capture_output=True, text=True,
        ).stdout
        skill = SCRIPTS_DIR.parents[1] / "human-speak" / "SKILL.md"
        prompt, _paths = human_speak_check.read_writing_prompt(candidates=[skill])
        self.assertEqual(prompt, skill_body(source))

    def test_missing_skill_file_still_allows_and_denies_with_a_location(self):
        with tempfile.TemporaryDirectory() as temp:
            root = Path(temp)
            missing = root / "missing-skill.md"
            good = root / "good.md"
            good.write_text(GOOD_BODY, encoding="utf-8")
            with mock.patch.object(human_speak_check, "_skill_candidates", return_value=[missing]):
                spec = decide(f"gh pr create --title 好 --body-file {good}", root)
                self.assertNotIn("permissionDecision", spec)
                self.assertIn("读不到 human-speak 写作指令原文", spec["additionalContext"])
                self.assertIn(str(missing), spec["additionalContext"])
                bad = root / "bad.md"
                bad.write_text("## 大白话\n改的是 `src/app.py`。\n", encoding="utf-8")
                spec = decide(f"gh pr create --title 好 --body-file {bad}", root)
                self.assertEqual(spec["permissionDecision"], "deny")
                self.assertIn("读不到 human-speak 写作指令原文", spec["permissionDecisionReason"])
                self.assertIn(str(missing), spec["permissionDecisionReason"])

    def test_missing_body_file_without_a_known_write_is_only_a_warning(self):
        with tempfile.TemporaryDirectory() as temp:
            root = Path(temp)
            spec = decide("gh pr comment 12 --body-file missing.md", root)
            self.assertNotIn("permissionDecision", spec)
            self.assertIn("读不到正文文件", spec["additionalContext"])

    def test_same_command_heredoc_writing_the_same_path_is_denied(self):
        with tempfile.TemporaryDirectory() as temp:
            root = Path(temp)
            target = root / "x.md"
            command = f"cat > {target} <<'EOF'\n## 大白话\n好\nEOF\ngh pr create --title 好 --body-file {target}"
            spec = decide(command, root)
            self.assertEqual(spec["permissionDecision"], "deny")
            self.assertIn("先单独一条命令写好文件，再用另一条命令发布", spec["permissionDecisionReason"])

    def test_cd_relative_path_ignores_same_name_file_in_session_dir(self):
        for content in ("## 大白话\n坏正文 `src/app.py`\n", GOOD_BODY):
            with self.subTest(content=content[:5]), tempfile.TemporaryDirectory() as temp:
                root = Path(temp)
                (root / "sub").mkdir()
                (root / "body.md").write_text(content, encoding="utf-8")
                spec = decide("cd sub && gh pr create --title 好 --body-file body.md", root)
                self.assertNotIn("permissionDecision", spec)
                self.assertIn("无法确定", spec["additionalContext"])

    def test_absolute_body_path_is_still_checked_after_cd(self):
        with tempfile.TemporaryDirectory() as temp:
            root = Path(temp)
            (root / "sub").mkdir()
            absolute = root / "abs.md"
            absolute.write_text("## 大白话\n坏正文 `src/app.py`\n", encoding="utf-8")
            spec = decide(f"cd sub && gh pr create --title 好 --body-file {absolute}", root)
            self.assertEqual(spec["permissionDecision"], "deny")
            self.assertIn("src/app.py", spec["permissionDecisionReason"])

    def test_variable_body_path_is_not_a_false_deny(self):
        with tempfile.TemporaryDirectory() as temp:
            root = Path(temp)
            (root / "body.md").write_text(GOOD_BODY, encoding="utf-8")
            spec = decide('gh pr create --title 好 --body-file "$PWD/body.md"', root)
            self.assertNotIn("permissionDecision", spec)
            self.assertIn("读不到正文文件", spec["additionalContext"])

    def test_writing_full_prompt_is_reinjected_after_a_day(self):
        import os
        import time
        with tempfile.TemporaryDirectory() as temp:
            root = Path(temp)
            body = root / "body.md"
            body.write_text(GOOD_BODY, encoding="utf-8")
            command = f"gh pr create --title 新建 --body-file {body}"
            first = decide(command, root)
            marker = root / "state" / "publish.writing-full"
            old = time.time() - 24 * 60 * 60 - 1
            os.utime(marker, (old, old))
            again = decide(command, root)
            self.assertGreater(marker.stat().st_mtime, old)
            short = decide(command, root)
            self.assertIn("本会话已看过写作规范全文", short["additionalContext"])

    def test_other_commands_do_not_get_the_publish_reminder(self):
        with tempfile.TemporaryDirectory() as temp:
            spec = decide("echo hello", Path(temp))
            self.assertNotIn("G5", str(spec))

    def test_writing_reminder_reads_repo_file_when_home_has_none(self):
        with tempfile.TemporaryDirectory() as temp:
            prompt, paths = human_speak_check.read_writing_prompt(Path(temp))
            self.assertIsNotNone(prompt)
            self.assertTrue(paths)


if __name__ == "__main__":
    unittest.main()
