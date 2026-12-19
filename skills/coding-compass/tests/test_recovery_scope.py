"""Public SessionStart tests for recovery ticket matching and runs-dir scope."""

import importlib.util
import json
import os
from pathlib import Path
import subprocess
import sys
import tempfile
import time
import unittest
from unittest import mock

HOOKS_DIR = Path(__file__).resolve().parent.parent / "user_hooks"


def load(name):
    spec = importlib.util.spec_from_file_location(f"recovery_scope_{name}", HOOKS_DIR / f"{name}.py")
    assert spec is not None and spec.loader is not None
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


reread = load("reread")

EXPECTED_REFS = (
    "backends.md", "verification.md", "gates.md", "worker-sessions.md",
    "plan-format.md", "supervisor-style.md", "review-verdict.md",
)


def run_hook(payload, home, script="reread.py", extra_env=None):
    env = {**os.environ, "HOME": str(home), "USERPROFILE": str(home), **(extra_env or {})}
    return subprocess.run(
        [sys.executable, str(HOOKS_DIR / script)],
        input=json.dumps(payload), capture_output=True, text=True, env=env, timeout=10,
    )


def fake_compass_repo(temp):
    repo = Path(temp) / "repo"
    compass = repo / "skills" / "coding-compass"
    (compass / "references").mkdir(parents=True)
    (compass / "SKILL.md").write_text("# fake skill\n", encoding="utf-8")
    for ref in EXPECTED_REFS:
        (compass / "references" / ref).write_text(f"# {ref}\n", encoding="utf-8")
    (compass / "references" / "core-card.md").write_text("# fake card\n", encoding="utf-8")
    (repo / "AGENTS.md").write_text("# agents\n", encoding="utf-8")
    return compass, repo


def set_git_origin(repo, slug):
    subprocess.run(["git", "init", "-q"], cwd=repo, check=True, capture_output=True)
    subprocess.run(
        ["git", "remote", "add", "origin", f"https://github.com/{slug}.git"],
        cwd=repo, check=True, capture_output=True,
    )


def compass_path(repo):
    return repo / "skills" / "coding-compass"


def read_core(home, repo, sid, rels):
    for rel in rels:
        proc = run_hook(
            {"hook_event_name": "PostToolUse", "tool_name": "Read",
             "session_id": sid, "cwd": str(repo),
             "tool_input": {"file_path": (compass_path(repo) / rel).as_posix()}},
            home, "after.py",
        )
        if proc.returncode != 0:
            raise AssertionError(proc.stderr)


class TestRecoveryScope(unittest.TestCase):
    def test_recovery_ticket_match_rules(self):
        with tempfile.TemporaryDirectory() as temp:
            compass, repo = fake_compass_repo(temp)
            set_git_origin(repo, "owner/repo")
            home, sid = Path(temp) / "home", "s-rules"
            plan = home / ".agent-runs" / "_plans" / sid
            plan.mkdir(parents=True)
            (plan / "open-loops.md").write_text(
                "| 事项 | 工单 | 卡在哪 | 下一步 | 截止 |\n"
                "|---|---|---|---|---|\n"
                "| 同仓裸号 | #5 | — | — | — |\n"
                "| 异仓裸号 | #6 | — | — | — |\n"
                "| 带仓库 | owner/repo#7 | — | — | — |\n"
                "| 链接 | https://github.com/owner/repo/issues/8 | — | — | — |\n"
                "| 中文紧挨 | 工单#9 | — | — | — |\n"
                "| 配置前缀 | SBS#405 | — | — | — |\n"
                "| 未配置前缀 | XYZ#406 | — | — | — |\n"
                "- 斜杠行 / #25 / 卡在哪 / 下一步 / —\n"
                "正文提到 #11、owner/repo#12、https://github.com/owner/repo/issues/13。\n",
                encoding="utf-8",
            )
            board = home / "board"
            (board / "data").mkdir(parents=True)
            config = home / ".config" / "compass" / "local.json"
            config.parent.mkdir(parents=True)
            config.write_text(json.dumps({
                "schema_version": 1,
                "board": {"directory": str(board), "ticket_repositories": {
                    "#": "owner/repo", "SBS#": "mapped/repo",
                }},
            }), encoding="utf-8")
            rows = (
                ("same-bare", "other-session", "owner/repo", "#5", 5, "NEXT-SAME-BARE"),
                ("same-bare-6", "other-session", "owner/repo", "#6", 6, "NEXT-SAME-6"),
                ("other-bare-6", "other-session", "other/repo", "other/repo#6", 6, "NEXT-OTHER-6"),
                ("qualified", "other-session", "owner/repo", "owner/repo#7", 7, "NEXT-QUALIFIED"),
                ("other-qualified", "other-session", "other/repo", "other/repo#7", 7, "NEXT-OTHER-7"),
                ("link", "other-session", "owner/repo", "https://github.com/owner/repo/issues/8", 8, "NEXT-LINK"),
                ("chinese", "other-session", "owner/repo", "#9", 9, "NEXT-CHINESE"),
                ("prefix-mapped", "other-session", "mapped/repo", "mapped/repo#405", 405, "NEXT-PREFIX-MAPPED"),
                ("prefix-current", "other-session", "owner/repo", "#405", 405, "NEXT-PREFIX-CURRENT"),
                ("unconfigured-owner", "other-session", "owner/repo", "#406", 406, "NEXT-UNCONFIGURED-OWNER"),
                ("unconfigured-mapped", "other-session", "mapped/repo", "mapped/repo#406", 406, "NEXT-UNCONFIGURED-MAPPED"),
                ("slash", "other-session", "owner/repo", "#25", 25, "NEXT-SLASH"),
                ("body-bare", "other-session", "owner/repo", "#11", 11, "NEXT-BODY-BARE"),
                ("body-repo", "other-session", "owner/repo", "owner/repo#12", 12, "NEXT-BODY-REPO"),
                ("body-link", "other-session", "owner/repo", "https://github.com/owner/repo/issues/13", 13, "NEXT-BODY-LINK"),
                ("session-row", sid, "other/repo", "#16", 16, "NEXT-SESSION"),
            )
            board_rows = [
                {"row_id": row_id, "owner_session": owner, "project": project,
                 "ticket": ticket, "issue_number": number, "status": "进行中",
                 "live_status": "待命", "next_step": marker}
                for row_id, owner, project, ticket, number, marker in rows
            ]
            (board / "data" / "board.json").write_text(
                json.dumps({"rows": board_rows}), encoding="utf-8",
            )
            def recover(cwd):
                proc = run_hook(
                    {"hook_event_name": "SessionStart", "source": "resume",
                     "session_id": sid, "cwd": str(cwd)},
                    home,
                )
                self.assertEqual(proc.returncode, 0, proc.stderr)
                return json.loads(proc.stdout)["hookSpecificOutput"]["additionalContext"]
            ctx = recover(repo)
            for marker in ("NEXT-SAME-BARE", "NEXT-SAME-6", "NEXT-QUALIFIED",
                           "NEXT-LINK", "NEXT-CHINESE", "NEXT-PREFIX-MAPPED",
                           "NEXT-SLASH", "NEXT-BODY-BARE", "NEXT-BODY-REPO",
                           "NEXT-BODY-LINK", "NEXT-SESSION"):
                self.assertIn(marker, ctx)
            for marker in ("NEXT-OTHER-6", "NEXT-OTHER-7", "NEXT-PREFIX-CURRENT",
                           "NEXT-UNCONFIGURED-OWNER", "NEXT-UNCONFIGURED-MAPPED"):
                self.assertNotIn(marker, ctx)
            unknown = Path(temp) / "no-git"
            unknown.mkdir()
            ctx = recover(unknown)
            for marker in ("NEXT-SAME-BARE", "NEXT-SAME-6", "NEXT-SLASH", "NEXT-BODY-BARE"):
                self.assertNotIn(marker, ctx)
            self.assertIn("NEXT-SESSION", ctx)

    def test_recovery_runs_dir_follows_home_and_env_override(self):
        with tempfile.TemporaryDirectory() as temp:
            compass, repo = fake_compass_repo(temp)
            home, other_home = Path(temp) / "home", Path(temp) / "other-home"
            sid = "s-runs-home"
            def add_run(runs_dir, run_id):
                folder = runs_dir / run_id
                folder.mkdir(parents=True)
                (folder / "run.json").write_text(json.dumps({
                    "run_id": run_id, "parent_session_id": sid,
                    "latest_status": "RUNNING", "host_pid": os.getpid(),
                    "group": "worker", "task_role": "worker", "ticket_links": [],
                }), encoding="utf-8")
            add_run(home / ".agent-runs", "home-run")
            add_run(other_home / ".agent-runs", "leak-run")
            env_runs = Path(temp) / "env-runs"
            add_run(env_runs, "env-run")
            env = {k: v for k, v in os.environ.items()
                   if k not in ("AGY_TASK_RUNS_DIR", "CODING_COMPASS_SUITE_RUNS_DIR")}
            env.update({"HOME": str(other_home), "USERPROFILE": str(other_home)})
            event = {"hook_event_name": "SessionStart", "source": "resume",
                     "session_id": sid, "cwd": str(repo)}
            with mock.patch.dict(os.environ, env, clear=True):
                ctx = reread.decide(event, home=home)["hookSpecificOutput"]["additionalContext"]
            self.assertIn("home-run", ctx)
            self.assertNotIn("leak-run", ctx)
            self.assertIn(f"运行目录：{(home / '.agent-runs').as_posix()}", ctx)
            with mock.patch.dict(os.environ, {**env, "AGY_TASK_RUNS_DIR": str(env_runs)}, clear=True):
                ctx = reread.decide(event, home=home)["hookSpecificOutput"]["additionalContext"]
            self.assertIn("env-run", ctx)
            self.assertNotIn("home-run", ctx)
            self.assertNotIn("leak-run", ctx)
            self.assertIn(f"运行目录：{env_runs.as_posix()}", ctx)



    def test_changed_rules_timer_reminder_blocks_card_until_read(self):
        with tempfile.TemporaryDirectory() as temp:
            compass, repo = fake_compass_repo(temp)
            home, sid = Path(temp) / "home", "s-timer-fp"
            state = home / ".claude" / "hooks" / "state"
            first = run_hook(
                {"hook_event_name": "SessionStart", "source": "compact",
                 "session_id": sid, "cwd": str(repo)},
                home,
            )
            self.assertEqual(first.returncode, 0, first.stderr)
            self.assertIn(
                "完整重读以下 7 份",
                json.loads(first.stdout)["hookSpecificOutput"]["additionalContext"],
            )
            for rel in reread.CORE_FILES:
                proc = run_hook(
                    {"hook_event_name": "PostToolUse", "tool_name": "Read",
                     "session_id": sid, "cwd": str(repo),
                     "tool_input": {"file_path": (compass / rel).as_posix()}},
                    home, "after.py",
                )
                self.assertEqual(proc.returncode, 0, proc.stderr)
            changed = compass / "references" / "gates.md"
            changed.write_text("# changed\n", encoding="utf-8")
            marker = state / f"{sid}.reread"
            marker.write_text("", encoding="utf-8")
            old = time.time() - 721 * 60
            os.utime(marker, (old, old))
            timer = run_hook(
                {"hook_event_name": "PreToolUse", "tool_name": "Bash",
                 "session_id": sid, "cwd": str(repo),
                 "tool_input": {"command": "agy-task.py spawn"}},
                home, "guard.py",
            )
            self.assertEqual(timer.returncode, 0, timer.stderr)
            timer_ctx = json.loads(timer.stdout)["hookSpecificOutput"]["additionalContext"]
            self.assertIn("完整重读以下 7 份", timer_ctx)
            resumed = run_hook(
                {"hook_event_name": "SessionStart", "source": "compact",
                 "session_id": sid, "cwd": str(repo)},
                home,
            )
            self.assertEqual(resumed.returncode, 0, resumed.stderr)
            ctx = json.loads(resumed.stdout)["hookSpecificOutput"]["additionalContext"]
            self.assertIn("完整重读以下 7 份", ctx)
            self.assertIn(changed.as_posix(), ctx)
            self.assertNotIn("先完整读要点卡", ctx)

    def test_recovery_scan_failure_keeps_other_sections(self):
        if hasattr(os, "geteuid") and os.geteuid() == 0:
            self.skipTest("root can read a mode-000 directory")
        with tempfile.TemporaryDirectory() as temp:
            compass, repo = fake_compass_repo(temp)
            home, sid = Path(temp) / "home", "s-scan-fail"
            plan = home / ".agent-runs" / "_plans" / sid
            plan.mkdir(parents=True)
            (plan / "plan.md").write_text("Decisions:\n- PLAN SURVIVES\n", encoding="utf-8")
            (plan / "open-loops.md").write_text("LOOPS SURVIVES", encoding="utf-8")
            (plan / "notifications.tsv").write_text(
                "target-x\t2026-12-18T09:00\tNOTIFY SURVIVES\n", encoding="utf-8",
            )
            board = home / "board"
            (board / "data").mkdir(parents=True)
            config = home / ".config" / "compass" / "local.json"
            config.parent.mkdir(parents=True)
            config.write_text(json.dumps({
                "schema_version": 1,
                "board": {"directory": str(board), "ticket_repositories": {"#": "owner/repo"}},
            }), encoding="utf-8")
            (board / "data" / "board.json").write_text(json.dumps({"rows": [{
                "row_id": sid, "owner_session": sid, "ticket": "#1",
                "status": "进行中", "live_status": "进行中", "next_step": "BOARD SURVIVES",
            }]}), encoding="utf-8")
            runs = home / ".agent-runs"
            blocked = runs / "blocked"
            blocked.mkdir(parents=True)
            try:
                blocked.chmod(0)
                proc = run_hook(
                    {"hook_event_name": "SessionStart", "source": "resume",
                     "session_id": sid, "cwd": str(repo)},
                    home, extra_env={"AGY_TASK_RUNS_DIR": str(runs)},
                )
            finally:
                blocked.chmod(0o700)
            self.assertEqual(proc.returncode, 0, proc.stderr)
            ctx = json.loads(proc.stdout)["hookSpecificOutput"]["additionalContext"]
            self.assertIn("运行清单读取失败：", ctx)
            self.assertIn(f"运行目录：{runs.as_posix()}", ctx)
            for needle in ("PLAN SURVIVES", "LOOPS SURVIVES", "BOARD SURVIVES",
                           "NOTIFY SURVIVES", "先完整读要点卡"):
                self.assertIn(needle, ctx)
            self.assertNotIn("完整重读以下 7 份", ctx)

    def test_changed_rules_partial_read_still_requires_full_reread(self):
        with tempfile.TemporaryDirectory() as temp:
            compass, repo = fake_compass_repo(temp)
            home, sid = Path(temp) / "home", "s-partial-change"
            first = run_hook(
                {"hook_event_name": "SessionStart", "source": "compact",
                 "session_id": sid, "cwd": str(repo)},
                home,
            )
            self.assertEqual(first.returncode, 0, first.stderr)
            read_core(home, repo, sid, reread.CORE_FILES[:4])
            changed = compass / "references" / "gates.md"
            changed.write_text("# changed\n", encoding="utf-8")
            read_core(home, repo, sid, reread.CORE_FILES[4:])
            resumed = run_hook(
                {"hook_event_name": "SessionStart", "source": "compact",
                 "session_id": sid, "cwd": str(repo)},
                home,
            )
            self.assertEqual(resumed.returncode, 0, resumed.stderr)
            ctx = json.loads(resumed.stdout)["hookSpecificOutput"]["additionalContext"]
            self.assertIn("完整重读以下 7 份", ctx)
            self.assertIn(changed.as_posix(), ctx)
            self.assertNotIn("先完整读要点卡", ctx)
            needed = next(line for line in ctx.splitlines() if "还要重读这些规矩文件" in line)
            self.assertIn(changed.as_posix(), needed)
            self.assertNotIn((compass / "references" / "backends.md").as_posix(), needed)

    def test_changed_rules_full_read_then_compact_reads_card(self):
        with tempfile.TemporaryDirectory() as temp:
            compass, repo = fake_compass_repo(temp)
            home, sid = Path(temp) / "home", "s-full-change"
            first = run_hook(
                {"hook_event_name": "SessionStart", "source": "compact",
                 "session_id": sid, "cwd": str(repo)},
                home,
            )
            self.assertEqual(first.returncode, 0, first.stderr)
            read_core(home, repo, sid, reread.CORE_FILES)
            (compass / "references" / "gates.md").write_text("# changed\n", encoding="utf-8")
            read_core(home, repo, sid, reread.CORE_FILES)
            compact = run_hook(
                {"hook_event_name": "SessionStart", "source": "compact",
                 "session_id": sid, "cwd": str(repo)},
                home,
            )
            self.assertEqual(compact.returncode, 0, compact.stderr)
            ctx = json.loads(compact.stdout)["hookSpecificOutput"]["additionalContext"]
            self.assertIn((compass / "references" / "core-card.md").as_posix(), ctx)
            self.assertIn("不要整份重读", ctx)
            self.assertNotIn("完整重读以下 7 份", ctx)
            self.assertNotIn("# fake skill", ctx)

    def test_new_session_reads_start_progress_without_state_file(self):
        with tempfile.TemporaryDirectory() as temp:
            compass, repo = fake_compass_repo(temp)
            home, sid = Path(temp) / "home", "s-new-state"
            state = home / ".claude" / "hooks" / "state"
            state_file = state / f"{sid}.reread-state"
            self.assertFalse(state_file.exists())
            read_core(home, repo, sid, reread.CORE_FILES)
            self.assertTrue(state_file.is_file())
            compact = run_hook(
                {"hook_event_name": "SessionStart", "source": "compact",
                 "session_id": sid, "cwd": str(repo)},
                home,
            )
            self.assertEqual(compact.returncode, 0, compact.stderr)
            ctx = json.loads(compact.stdout)["hookSpecificOutput"]["additionalContext"]
            self.assertIn((compass / "references" / "core-card.md").as_posix(), ctx)
            self.assertNotIn("完整重读以下 7 份", ctx)

    def test_new_session_without_records_requires_full_reread(self):
        with tempfile.TemporaryDirectory() as temp:
            compass, repo = fake_compass_repo(temp)
            home, sid = Path(temp) / "home", "s-new-no-records"
            compact = run_hook(
                {"hook_event_name": "SessionStart", "source": "compact",
                 "session_id": sid, "cwd": str(repo)},
                home,
            )
            self.assertEqual(compact.returncode, 0, compact.stderr)
            ctx = json.loads(compact.stdout)["hookSpecificOutput"]["additionalContext"]
            self.assertIn("完整重读以下 7 份", ctx)
            self.assertIn("还要重读这些规矩文件", ctx)
            self.assertIn((compass / "SKILL.md").as_posix(), ctx)
            self.assertNotIn("先完整读要点卡", ctx)

    def test_plan_heading_injects_only_last_five_decisions_lines(self):
        with tempfile.TemporaryDirectory() as temp:
            compass, repo = fake_compass_repo(temp)
            home, sid = Path(temp) / "home", "s-plan-tail"
            plan = home / ".agent-runs" / "_plans" / sid
            plan.mkdir(parents=True)
            decisions = [f"- decision-{index}" for index in range(1, 8)]
            (plan / "plan.md").write_text(
                "# Plan\n## Decisions\n" + "\n".join(decisions) + "\n## 红线\n- keep-out\n",
                encoding="utf-8")
            (plan / "open-loops.md").write_text(
                "| 事项 | 工单 | 卡在哪 | 下一步 | 截止 |\n| 未完事项 | #1 | — | NEXT-OPEN | — |\n",
                encoding="utf-8")
            ctx = reread.recovery.format_session_recovery(sid, home, cwd=repo)
            self.assertTrue(all(line in ctx for line in decisions[-5:]))
            self.assertFalse(any(line in ctx for line in decisions[:-5]))
            self.assertNotIn("keep-out", ctx)
            self.assertIn("NEXT-OPEN", ctx)

    def test_plan_accepts_chinese_decision_headings_and_falls_back_to_full_plan(self):
        with tempfile.TemporaryDirectory() as temp:
            home, sid = Path(temp) / "home", "s-plan-zh"
            plan = home / ".agent-runs" / "_plans" / sid
            plan.mkdir(parents=True)
            (plan / "open-loops.md").write_text("LOOPS", encoding="utf-8")
            for heading in (
                "## Decisions", "## 仍有效的决定和红线", "## 仍有效的决定（谁、何时、原话）",
            ):
                with self.subTest(heading=heading):
                    (plan / "plan.md").write_text(
                        f"# 计划\n{heading}\n- 中文决定甲\n- 中文决定乙\n## 其它\n- 其它内容\n",
                        encoding="utf-8",
                    )
                    ctx = reread.recovery.format_session_recovery(sid, home)
                    self.assertIn("中文决定甲", ctx)
                    self.assertIn("中文决定乙", ctx)
                    self.assertNotIn("其它内容", ctx)
            (plan / "plan.md").write_text(
                "# 计划\n- 普通行甲\n- 普通行乙\n", encoding="utf-8"
            )
            ctx = reread.recovery.format_session_recovery(sid, home)
            self.assertIn("普通行甲", ctx)
            self.assertIn("普通行乙", ctx)

    def test_plan_h1_decision_heading_and_empty_section_fall_back_to_full_plan(self):
        with tempfile.TemporaryDirectory() as temp:
            home, sid = Path(temp) / "home", "s-plan-fallback"
            plan = home / ".agent-runs" / "_plans" / sid
            plan.mkdir(parents=True)
            (plan / "open-loops.md").write_text("LOOPS", encoding="utf-8")
            cases = (
                ("# 本次任务的决定与红线\n- 授权甲\n- 红线乙\n## 其它\n- 其他丙\n",
                 ("授权甲", "红线乙", "其他丙")),
                ("# 计划\n## 仍有效的决定\n\n## 红线\n- 红线乙\n",
                 ("红线乙",)),
                ("# Plan\nDecisions:\n- 字段甲\n- 字段乙\n红线: 字段红线\n",
                 ("字段甲", "字段乙", "字段红线")),
            )
            for text, needles in cases:
                with self.subTest(text=text):
                    (plan / "plan.md").write_text(text, encoding="utf-8")
                    ctx = reread.recovery.format_session_recovery(sid, home)
                    for needle in needles:
                        self.assertIn(needle, ctx)

    def test_reread_scan_skipped_by_default_and_runs_when_idle_configured(self):
        import guard as hook_guard
        import recovery as hook_recovery

        with tempfile.TemporaryDirectory() as temp:
            home, state = Path(temp) / "home", Path(temp) / "home" / "state"
            state.mkdir(parents=True)
            sid = "s-scan-once"
            marker = state / f"{sid}.reread"
            runs = home / ".agent-runs"
            runs.mkdir(parents=True)
            read_ev = {"hook_event_name": "PreToolUse", "tool_name": "Read",
                       "session_id": sid, "tool_input": {}}
            decision_ev = {"hook_event_name": "PreToolUse", "tool_name": "Bash",
                           "session_id": sid, "tool_input": {"command": "agy-task.py spawn"}}
            with (
                mock.patch.dict(os.environ, {"AGY_TASK_RUNS_DIR": str(runs)}),
                mock.patch.object(
                    hook_recovery, "has_running_worker_or_reviewer",
                    wraps=hook_recovery.has_running_worker_or_reviewer,
                ) as spy,
            ):
                hook_guard.decide(read_ev, state=state, home=home)
                self.assertTrue(marker.is_file())
                self.assertEqual(spy.call_count, 0)
                old = time.time() - 61 * 60
                os.utime(marker, (old, old))
                ctx = hook_guard.decide(decision_ev, state=state, home=home)[
                    "hookSpecificOutput"]["additionalContext"]
                self.assertIn("Reminder (A7)", ctx)
                self.assertEqual(spy.call_count, 0)
                config = home / ".config" / "compass" / "local.json"
                config.parent.mkdir(parents=True)
                config.write_text(json.dumps({"schema_version": 1, "hooks": {
                    "frozen_paths": [], "reread_idle_minutes": 360}}), encoding="utf-8")
                os.utime(marker, (old, old))
                hook_guard.decide(decision_ev, state=state, home=home)
                self.assertEqual(spy.call_count, 1)
                old = time.time() - 361 * 60
                os.utime(marker, (old, old))
                ctx = hook_guard.decide(decision_ev, state=state, home=home)[
                    "hookSpecificOutput"]["additionalContext"]
                self.assertIn("Reminder (A7)", ctx)
                self.assertEqual(spy.call_count, 2)

    def test_reread_interval_scan_errors_fall_back_to_reread_minutes(self):
        import after as hook_after
        import recovery as hook_recovery

        with tempfile.TemporaryDirectory() as temp:
            home = Path(temp) / "home"
            home.mkdir()
            config = home / ".config" / "compass" / "local.json"
            config.parent.mkdir(parents=True)
            config.write_text(json.dumps({"schema_version": 1, "hooks": {
                "frozen_paths": [], "reread_idle_minutes": 360}}), encoding="utf-8")
            runs = home / ".agent-runs"
            env = {"AGY_TASK_RUNS_DIR": str(runs)}
            sid = "s-scan-error"
            with mock.patch.dict(os.environ, env):
                with mock.patch.object(hook_recovery, "compass_unread", None):
                    self.assertEqual(hook_after.reread_interval(sid, home), 60.0)
            runs.mkdir(parents=True)
            with mock.patch.dict(os.environ, env):
                with mock.patch.object(
                    hook_recovery.compass_unread, "scan_runs", side_effect=OSError("boom")
                ):
                    self.assertEqual(hook_after.reread_interval(sid, home), 60.0)
                if hasattr(os, "geteuid") and os.geteuid() != 0:
                    runs.chmod(0)
                    try:
                        self.assertEqual(hook_after.reread_interval(sid, home), 60.0)
                    finally:
                        runs.chmod(0o700)
            with (
                mock.patch.dict(os.environ, env),
                mock.patch.dict(sys.modules, {"recovery": None}),
            ):
                self.assertEqual(hook_after.reread_interval(sid, home), 60.0)
            config.write_text(json.dumps({"schema_version": 1, "hooks": {
                "frozen_paths": [], "reread_minutes": 45, "reread_idle_minutes": 360}}),
                encoding="utf-8")
            with (
                mock.patch.dict(os.environ, env),
                mock.patch.object(hook_recovery, "compass_unread", None),
            ):
                self.assertEqual(hook_after.reread_interval(sid, home), 45.0)

    def test_reread_interval_defaults_config_invalid_and_env(self):
        import after as hook_after

        with tempfile.TemporaryDirectory() as temp:
            home = Path(temp) / "home"
            config = home / ".config" / "compass" / "local.json"
            config.parent.mkdir(parents=True)
            runs = home / ".agent-runs"
            sid = "s-interval"
            env = {"AGY_TASK_RUNS_DIR": str(runs)}
            def write_config(data):
                text = data if isinstance(data, str) else json.dumps(data)
                config.write_text(text, encoding="utf-8")
            with mock.patch.dict(os.environ, env):
                self.assertEqual(hook_after.reread_interval(sid, home), 60.0)
                write_config({"schema_version": 1, "hooks": {
                    "frozen_paths": [], "reread_idle_minutes": 360}})
                self.assertEqual(hook_after.reread_interval(sid, home), 360.0)
                run = runs / "active"
                run.mkdir(parents=True)
                (run / "run.json").write_text(json.dumps({
                    "run_id": "active", "parent_session_id": sid, "latest_status": "RUNNING",
                    "host_pid": os.getpid(), "group": "worker", "task_role": "worker",
                }), encoding="utf-8")
                self.assertEqual(hook_after.reread_interval(sid, home), 60.0)
                (run / "run.json").write_text(json.dumps({
                    "run_id": "active", "parent_session_id": sid, "latest_status": "RUNNING",
                    "host_pid": os.getpid(), "group": "review", "task_role": "reviewer",
                }), encoding="utf-8")
                self.assertEqual(hook_after.reread_interval(sid, home), 60.0)
                (run / "result.json").write_text('{"status": "SUCCESS"}', encoding="utf-8")
                self.assertEqual(hook_after.reread_interval(sid, home), 360.0)
                with mock.patch.dict(os.environ, {**env, "COMPASS_REREAD_MINUTES": "25"}):
                    self.assertEqual(hook_after.reread_interval(sid, home), 25.0)
                with mock.patch.dict(os.environ, {**env, "COMPASS_REREAD_MINUTES": "0"}):
                    self.assertEqual(hook_after.reread_interval(sid, home), 0.0)
                with mock.patch.dict(os.environ, {**env, "COMPASS_REREAD_MINUTES": "bad"}):
                    self.assertEqual(hook_after.reread_interval(sid, home), 360.0)
                write_config({"schema_version": 1, "hooks": {
                    "frozen_paths": [], "reread_minutes": 45, "reread_idle_minutes": 360}})
                self.assertEqual(hook_after.reread_interval(sid, home), 360.0)
                (run / "result.json").unlink()
                self.assertEqual(hook_after.reread_interval(sid, home), 45.0)
                (run / "result.json").write_text('{"status": "SUCCESS"}', encoding="utf-8")
                write_config({"schema_version": 1, "hooks": {
                    "frozen_paths": [], "reread_minutes": 120, "reread_idle_minutes": 30}})
                self.assertEqual(hook_after.reread_interval(sid, home), 120.0)
                for bad in ("bad", 0, -5, True, None):
                    write_config({"schema_version": 1, "hooks": {
                        "frozen_paths": [], "reread_minutes": bad, "reread_idle_minutes": bad}})
                    self.assertEqual(hook_after.reread_interval(sid, home), 60.0)
                write_config({"schema_version": 1, "hooks": {"frozen_paths": []}})
                self.assertEqual(hook_after.reread_interval(sid, home), 60.0)
            write_config("{not json")
            with mock.patch.dict(os.environ, env):
                self.assertEqual(hook_after.reread_interval(sid, home), 60.0)

    def test_resume_missing_card_falls_back_to_full_reread(self):
        with tempfile.TemporaryDirectory() as temp:
            compass, repo = fake_compass_repo(temp)
            (compass / "references" / "core-card.md").unlink()
            home, sid = Path(temp) / "home", "s-resume-no-card"
            proc = run_hook(
                {"hook_event_name": "SessionStart", "source": "resume",
                 "session_id": sid, "cwd": str(repo)},
                home,
            )
            ctx = json.loads(proc.stdout)["hookSpecificOutput"]["additionalContext"]
            self.assertIn("完整重读以下 7 份", ctx)
            self.assertNotIn("先完整读要点卡", ctx)

    def test_resume_without_read_records_creates_unread_list(self):
        with tempfile.TemporaryDirectory() as temp:
            compass, repo = fake_compass_repo(temp)
            home, sid = Path(temp) / "home", "s-resume-no-records"
            proc = run_hook(
                {"hook_event_name": "SessionStart", "source": "resume",
                 "session_id": sid, "cwd": str(repo)},
                home,
            )
            ctx = json.loads(proc.stdout)["hookSpecificOutput"]["additionalContext"]
            self.assertIn("还要重读这些规矩文件", ctx)
            self.assertIn((compass / "references" / "gates.md").as_posix(), ctx)
            self.assertNotIn("八份核心规矩原文没变", ctx)
            state_file = home / ".claude" / "hooks" / "state" / f"{sid}.reread-state"
            self.assertTrue(state_file.is_file())
            spawn = run_hook(
                {"hook_event_name": "PreToolUse", "tool_name": "Bash",
                 "session_id": sid, "cwd": str(repo),
                 "tool_input": {"command": "agy-task.py spawn"}},
                home, "guard.py",
            )
            guard_ctx = json.loads(spawn.stdout)["hookSpecificOutput"]["additionalContext"]
            self.assertIn("还差", guard_ctx)
            self.assertIn((compass / "references" / "gates.md").as_posix(), guard_ctx)

    def test_timer_permission_error_on_run_json_falls_back_to_60(self):
        if hasattr(os, "geteuid") and os.geteuid() == 0:
            self.skipTest("root can read a mode-000 file")
        import guard as hook_guard

        with tempfile.TemporaryDirectory() as temp:
            home, state, sid = Path(temp) / "home", Path(temp) / "state", "s-perm-run"
            state.mkdir(parents=True)
            marker = state / f"{sid}.reread"
            marker.write_text("", encoding="utf-8")
            old = time.time() - 61 * 60
            os.utime(marker, (old, old))
            config = home / ".config" / "compass" / "local.json"
            config.parent.mkdir(parents=True)
            config.write_text(json.dumps({"schema_version": 1, "hooks": {
                "frozen_paths": [], "reread_idle_minutes": 360}}), encoding="utf-8")
            runs = home / ".agent-runs"
            run = runs / "blocked-run"
            run.mkdir(parents=True)
            run_json = run / "run.json"
            run_json.write_text(json.dumps({
                "run_id": "blocked-run", "parent_session_id": sid,
                "latest_status": "RUNNING", "host_pid": os.getpid(),
                "group": "review", "task_role": "reviewer",
            }), encoding="utf-8")
            run_json.chmod(0)
            try:
                with mock.patch.dict(os.environ, {"AGY_TASK_RUNS_DIR": str(runs)}):
                    ev = {"hook_event_name": "PreToolUse", "tool_name": "Bash",
                          "session_id": sid, "tool_input": {"command": "agy-task.py spawn"}}
                    ctx = hook_guard.decide(ev, state=state, home=home)[
                        "hookSpecificOutput"]["additionalContext"]
            finally:
                run_json.chmod(0o600)
            self.assertIn("Reminder (A7)", ctx)
            self.assertGreater(marker.stat().st_mtime, old)

    def test_recovery_unreadable_plan_dir_keeps_other_output(self):
        if hasattr(os, "geteuid") and os.geteuid() == 0:
            self.skipTest("root can read a mode-000 directory")
        with tempfile.TemporaryDirectory() as temp:
            compass, repo = fake_compass_repo(temp)
            home, sid = Path(temp) / "home", "s-plan-denied"
            plan = home / ".agent-runs" / "_plans" / sid
            plan.mkdir(parents=True)
            (plan / "plan.md").write_text("PLAN HIDDEN", encoding="utf-8")
            (plan / "open-loops.md").write_text("LOOPS HIDDEN", encoding="utf-8")
            (plan / "notifications.tsv").write_text(
                "target-x\t2026-12-18T09:00\tNOTIFY HIDDEN\n", encoding="utf-8",
            )
            board = home / "board"
            (board / "data").mkdir(parents=True)
            config = home / ".config" / "compass" / "local.json"
            config.parent.mkdir(parents=True)
            config.write_text(json.dumps({
                "schema_version": 1,
                "board": {"directory": str(board), "ticket_repositories": {"#": "owner/repo"}},
            }), encoding="utf-8")
            (board / "data" / "board.json").write_text(json.dumps({"rows": [{
                "row_id": sid, "owner_session": sid, "ticket": "#1",
                "status": "进行中", "live_status": "进行中", "next_step": "BOARD VISIBLE",
            }]}), encoding="utf-8")
            runs = home / ".agent-runs"
            try:
                plan.chmod(0)
                proc = run_hook(
                    {"hook_event_name": "SessionStart", "source": "resume",
                     "session_id": sid, "cwd": str(repo)},
                    home, extra_env={"AGY_TASK_RUNS_DIR": str(runs)},
                )
            finally:
                plan.chmod(0o700)
            self.assertEqual(proc.returncode, 0, proc.stderr)
            ctx = json.loads(proc.stdout)["hookSpecificOutput"]["additionalContext"]
            self.assertIn("计划目录读取失败：", ctx)
            for needle in ("BOARD VISIBLE", "先完整读要点卡", "本会话任务清单"):
                self.assertIn(needle, ctx)
            self.assertNotIn("完整重读以下 7 份", ctx)

if __name__ == "__main__":
    unittest.main()
