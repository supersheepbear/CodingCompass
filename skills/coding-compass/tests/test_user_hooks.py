"""User-level hooks never answer "ask": risky commands are denied with the safe alternative."""

import importlib.util
import io
import json
import os
import shutil
import subprocess
import sys
import tempfile
import time
import unittest
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path
from unittest import mock

HOOKS_DIR = Path(__file__).resolve().parent.parent / "user_hooks"
COMPASS_DIR = HOOKS_DIR.parent
EXPECTED_REFS = ("backends.md", "verification.md", "gates.md", "worker-sessions.md", "plan-format.md", "supervisor-style.md", "review-verdict.md")
KEY_RULES = (
    "按用户真实使用路径定修不修",
    "不纵容过度防御，碰不到的输入只求结果一致或受控拒绝",
    "罕见边角记清单",
    "同一处边角第二轮就由主管收手，收成一条保守规则，并写明哪些真实使用仍必须放行",
)


def load(name):
    spec = importlib.util.spec_from_file_location(f"user_hook_{name}", HOOKS_DIR / f"{name}.py")
    assert spec is not None and spec.loader is not None
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


guard, permission, after, reread, install = (load(n) for n in ("guard", "permission", "after", "reread", "install"))


FROZEN_PATHS = ("/data/dataset", "/data/sample/v6", "/data/sample/v8",
                "D:/data/dataset", "D:/data/sample/v6", "D:/data/sample/v8")


def bash(command, cwd=".", home=None):
    out = guard.decide({"tool_name": "Bash", "tool_input": {"command": command},
                        "cwd": cwd}, home=home) or {}
    return out.get("hookSpecificOutput", {})


class TestUserHooks(unittest.TestCase):
    def _frozen_home(self, **hooks):
        temp = Path(tempfile.mkdtemp(prefix="test_user_hooks_home_"))
        self.addCleanup(shutil.rmtree, temp, True)
        home = temp / "home"
        config = home / ".config" / "compass" / "local.json"
        config.parent.mkdir(parents=True)
        config.write_text(json.dumps({"schema_version": 1, "hooks": {
            "frozen_paths": list(FROZEN_PATHS), **hooks}}), encoding="utf-8")
        return home

    def test_risky_commands_deny_with_alternative(self):
        home = self._frozen_home()
        cases = {
            "git reset --hard HEAD~1": "git revert -m 1",
            "git push --force origin main": "push a new branch",
            "cp out.parquet D:/data/dataset/x.parquet": "new folder",
            "rm -rf D:/data/sample/v6/day1": "Leave it in place",
            "cp out.parquet /data/sample/v8/day1.parquet": "new folder",
        }
        for command, hint in cases.items():
            with self.subTest(command=command):
                spec = bash(command, home=home)
                self.assertEqual(spec.get("permissionDecision"), "deny")
                self.assertIn(hint, spec["permissionDecisionReason"])

    def test_live_sample_versions_not_denied(self):
        home = self._frozen_home()
        for command in (
            "cp out.parquet /data/sample/v7/day1.parquet",
            "cp out.parquet /data/sample/v9/day1.parquet",
            "rm -rf D:/data/sample/v7/day1",
            "rm -rf D:/data/sample/v9/day1",
        ):
            with self.subTest(command=command):
                self.assertNotEqual(bash(command, home=home).get("permissionDecision"), "deny")

    def test_merge_never_asks_or_reminds(self):
        for command in ("gh pr merge 12 --repo me/SampleRepo", "python agy-task.py ship --merge --branch feature"):
            with self.subTest(command=command), mock.patch("subprocess.run") as run:
                self.assertEqual(bash(command), {})
                run.assert_not_called()

    def test_permission_dialog_denied_unless_present(self):
        with tempfile.TemporaryDirectory() as temp:
            marker = Path(temp) / "present"
            out = permission.decide({"tool_name": "Bash"}, present=marker)
            self.assertEqual(out["hookSpecificOutput"]["decision"]["behavior"], "deny")
            self.assertIn(
                "leave the question in chat",
                out["hookSpecificOutput"]["decision"]["message"],
            )
            marker.touch()
            self.assertIsNone(permission.decide({"tool_name": "Bash"}, present=marker))

    def test_spawn_reminder_only_when_a_run_started(self):
        command = (
            "python skills/coding-compass/scripts/agy-task.py spawn --id x "
            "--brief b.md --cwd . --why why"
        )

        def spawn_event(response):
            return {
                "hook_event_name": "PostToolUse",
                "tool_name": "Bash",
                "tool_input": {"command": command},
                "tool_response": response,
            }

        self.assertIsNone(after.decide(spawn_event({"stdout": "Error: --ticket is required", "stderr": ""})))
        self.assertIsNone(after.decide(spawn_event({"stdout": "", "stderr": ""})))
        out = after.decide(spawn_event({"stdout": "[x] status: SUCCESS, result: r.json", "stderr": ""}))
        self.assertIn("Reminder (A2)", out["hookSpecificOutput"]["additionalContext"])

    def test_spawn_reminder_for_a_background_start(self):
        command = "python skills/coding-compass/scripts/agy-task.py spawn --id x --brief b.md --cwd . --why why"

        def spawn_event(response):
            return {
                "hook_event_name": "PostToolUse",
                "tool_name": "Bash",
                "tool_input": {"command": command},
                "tool_response": response,
                "session_id": "session-bg",
            }

        with tempfile.TemporaryDirectory() as temp:
            state = Path(temp)
            out = after.decide(spawn_event({"stdout": "", "stderr": "", "backgroundTaskId": "b123"}), state=state)
            self.assertIn("Reminder (A2)", out["hookSpecificOutput"]["additionalContext"])
            self.assertIsNone(after.decide(spawn_event({"stdout": "", "stderr": "", "backgroundTaskId": ""}), state=state))

    def test_background_task_id_counts_even_with_output(self):
        command = (
            "python skills/coding-compass/scripts/agy-task.py spawn --id x "
            "--brief b.md --cwd . --why why"
        )
        event = {
            "hook_event_name": "PostToolUse",
            "tool_name": "Bash",
            "tool_input": {"command": command},
            "tool_response": {
                "stdout": "worker starting\n",
                "stderr": "",
                "backgroundTaskId": "b123",
            },
        }
        out = after.decide(event)
        self.assertIn("Reminder (A2)", out["hookSpecificOutput"]["additionalContext"])

    def test_publish_stamp_not_written_for_a_deny_only(self):
        event = {
            "tool_name": "Bash",
            "tool_input": {
                "command": "gh pr create --title t --body b; git reset --hard HEAD"
            },
            "session_id": "session-deny",
        }
        with tempfile.TemporaryDirectory() as temp:
            state = Path(temp)
            out = guard.handle(event, state=state, stream=io.StringIO())
            self.assertEqual(out["hookSpecificOutput"]["permissionDecision"], "deny")
            self.assertFalse((state / "session-deny.writing-full").exists())

    def test_publish_reminder_full_once_then_short_and_checks_body_file(self):
        with tempfile.TemporaryDirectory() as temp:
            root = Path(temp)
            home, state = root / "home", root / "state"
            good = root / "good.md"
            good.write_text("## 大白话\n这次把登录偶尔失败修好了。\n\n## 给 AI 的细节\n改的是 `auth/login.py`。\n", encoding="utf-8")
            event = {"tool_name": "Bash", "tool_input": {"command": f"gh pr create --title 新建 --body-file {good}"},
                     "session_id": "session-1", "cwd": str(root)}
            first = guard.handle(event, state=state, home=home, stream=io.StringIO())["hookSpecificOutput"]
            self.assertIn("Reminder (G5)", first["additionalContext"])
            self.assertNotIn("permissionDecision", first)
            self.assertTrue((state / "session-1.writing-full").is_file())
            second = guard.handle(event, state=state, home=home, stream=io.StringIO())["hookSpecificOutput"]
            self.assertIn("Reminder (G5)", second["additionalContext"])
            self.assertIn("本会话已看过写作规范全文", second["additionalContext"])
            self.assertNotIn("permissionDecision", second)
            bad = root / "bad.md"
            bad.write_text("## 大白话\n改的是 `auth/login.py`。\n", encoding="utf-8")
            event["tool_input"]["command"] = f"gh pr create --title 新建 --body-file {bad}"
            out = guard.handle(event, state=state, home=home, stream=io.StringIO())
            spec = out["hookSpecificOutput"]
            self.assertEqual(spec["permissionDecision"], "deny")
            self.assertIn("文件路径", spec["permissionDecisionReason"])
            self.assertIn("改成大白话，或挪到 ## 给 AI 的细节 之后", spec["permissionDecisionReason"])

    def test_wait_reminder_once_per_session_per_fifteen_minutes(self):
        home = self._frozen_home(wait_commands=["my-wait-all"])
        state = home / "state"
        event = {"tool_name": "Bash", "session_id": "wait-1",
                 "tool_input": {"command": "~/.local/bin/my-wait-all wait-1"}}
        first = guard.decide(event, state=state, home=home)["hookSpecificOutput"]
        self.assertEqual(first["additionalContext"], (
            "Reminder (G11): 要开始等了，等之前先看计划的下一步，有没有不依赖正在跑的任务、"
            "现在就能派的事，能并行就先派再等。"
        ))
        self.assertNotIn("permissionDecision", first)
        event["tool_input"]["command"] = "python3 scripts/agy-task.py wait --id a"
        self.assertIsNone(guard.decide(event, state=state, home=home))
        other = dict(event, session_id="wait-2")
        self.assertIsNotNone(guard.decide(other, state=state, home=home))
        marker = state / "wait-1.wait-reminder"
        old = time.time() - 15 * 60
        os.utime(marker, (old, old))
        again = guard.decide(event, state=state, home=home)["hookSpecificOutput"]
        self.assertIn("Reminder (G11)", again["additionalContext"])
        self.assertIsNone(guard.decide(event, state=state, home=home))

    def test_wait_reminder_ignores_heredoc_and_other_commands(self):
        home = self._frozen_home(wait_commands=["my-wait-all"])
        state = home / "state"
        for command in (
            "cat <<'EOF'\nmy-wait-all\nagy-task.py wait\nEOF",
            "cat <<'WAIT-DOC'\nmy-wait-all\nagy-task.py wait\nWAIT-DOC",
            "agy-task.py status",
        ):
            with self.subTest(command=command):
                event = {"tool_name": "Bash", "session_id": "wait-1", "tool_input": {"command": command}}
                self.assertIsNone(guard.decide(event, state=state, home=home))
        self.assertFalse((state / "wait-1.wait-reminder").exists())

    def test_wait_commands_config_defaults_and_invalid_values(self):
        homes = (self._frozen_home() / "unconfigured", self._frozen_home(),
                 self._frozen_home(wait_commands=[]), self._frozen_home(wait_commands="my-wait-all"),
                 self._frozen_home(wait_commands=["my-wait-all", 1]), self._frozen_home(wait_commands=[""]))
        for home in homes:
            with self.subTest(home=home):
                self.assertEqual(bash("my-wait-all", home=home), {})
                reminder = bash("agy-task.py wait", home=home)
                self.assertIn("Reminder (G11)", reminder["additionalContext"])
                self.assertNotIn("permissionDecision", reminder)

    def test_wait_commands_match_literal_substrings_even_in_searches(self):
        home = self._frozen_home(wait_commands=["my-wait-all", "/tools with spaces/wait+extra"])
        for command in (
            "./my-wait-all --group a",
            '"/tools with spaces/wait+extra" --group a',
            'python3 "scripts/agy-task.py" wait --id x',
            "python3 '/scripts with spaces/agy-task.py' wait --id x",
            "python3 \\\n  scripts/agy-task.py wait --id x",
            "python3 scripts/agy-task.py \\\n  wait --id x",
            "python3 scripts/agy-task.py\\\n  wait --id x",
            "rg -lF 'agy-task.py wait' worker-sessions.md",
            "grep 'my-wait-all' worker-sessions.md",
            "echo my-wait-all",
        ):
            with self.subTest(command=command):
                self.assertIn("Reminder (G11)", bash(command, home=home)["additionalContext"])
        self.assertEqual(bash('"/other/wait+extra"', home=home), {})

    def test_wait_reminder_failure_leaves_no_marker_and_can_retry(self):
        home = self._frozen_home()
        state = home / "state"
        event = {"tool_name": "Bash", "session_id": "wait-1",
                 "tool_input": {"command": "agy-task.py wait"}}
        marker = state / "wait-1.wait-reminder"
        with mock.patch.object(guard, "_matches_wait_command", side_effect=RuntimeError("match failed")):
            stream = io.StringIO()
            self.assertIsNone(guard.handle(event, state=state, home=home, stream=stream))
            self.assertEqual(stream.getvalue(), "")
        self.assertFalse(marker.exists())
        spec = guard.handle(event, state=state, home=home, stream=io.StringIO())["hookSpecificOutput"]
        self.assertIn("Reminder (G11)", spec["additionalContext"])
        self.assertTrue(marker.is_file())

    def test_wait_reminder_when_state_is_unavailable(self):
        home = self._frozen_home()
        state = home / "state"
        state.write_text("not a directory", encoding="utf-8")
        event = {"tool_name": "Bash", "session_id": "wait-1",
                 "tool_input": {"command": "agy-task.py wait"}}
        for _ in range(2):
            spec = guard.decide(event, state=state, home=home)["hookSpecificOutput"]
            self.assertIn("Reminder (G11)", spec["additionalContext"])
            self.assertNotIn("permissionDecision", spec)
        state.unlink()
        state.mkdir()
        (state / "wait-1.wait-reminder").mkdir()
        spec = guard.decide(event, state=state, home=home)["hookSpecificOutput"]
        self.assertIn("Reminder (G11)", spec["additionalContext"])
        (state / "wait-1.wait-reminder").rmdir()
        with mock.patch.object(Path, "touch", side_effect=PermissionError):
            spec = guard.decide(event, state=state, home=home)["hookSpecificOutput"]
            self.assertIn("Reminder (G11)", spec["additionalContext"])
            self.assertNotIn("permissionDecision", spec)

    def test_reread_compact_injects_full_skill_and_resume_reads_only_card(self):
        skill_text = (COMPASS_DIR / "SKILL.md").read_text(encoding="utf-8").strip()
        with tempfile.TemporaryDirectory() as temp:
            repo = Path(temp) / "repo"
            sub = repo / "sub"
            sub.mkdir(parents=True)
            agents_md = repo / "AGENTS.md"
            agents_md.write_text("# Red lines\n", encoding="utf-8")
            compact = reread.decide({"hook_event_name": "SessionStart", "source": "compact", "cwd": str(sub)}, compass_dir=COMPASS_DIR)
            ctx = compact["hookSpecificOutput"]["additionalContext"]
            self.assertIn("上下文刚被压缩/恢复，开工前先完整重读 compass", ctx)
            self.assertIn(skill_text, ctx)
            self.assertIn("完整重读以下 7 份硬规矩参考文件（全文，不挑段落）", ctx)
            self.assertIn(agents_md.as_posix(), ctx)
            refs_tail = ctx.split(skill_text, 1)[1]
            self.assertNotIn("按需读", refs_tail)
            self.assertNotIn("VERDICT: BLOCK", ctx)
            for ref in EXPECTED_REFS:
                self.assertIn((COMPASS_DIR / "references" / ref).as_posix(), ctx)
            for rule in KEY_RULES:
                self.assertIn(rule, ctx)
            resumed = reread.decide({"hook_event_name": "SessionStart", "source": "resume", "cwd": str(sub)}, compass_dir=COMPASS_DIR)
            resume_ctx = resumed["hookSpecificOutput"]["additionalContext"]
            self.assertIn((COMPASS_DIR / "references" / "core-card.md").as_posix(), resume_ctx)
            self.assertIn(agents_md.as_posix(), resume_ctx)
            self.assertIn("不要整份重读", resume_ctx)
            self.assertNotIn("完整重读以下 7 份", resume_ctx)
            self.assertNotIn(skill_text, resume_ctx)

    def test_reread_startup_and_clear_inject_short_reminder_only(self):
        for source in ("startup", "clear"):
            with self.subTest(source=source):
                out = reread.decide(
                    {"hook_event_name": "SessionStart", "source": source},
                    compass_dir=COMPASS_DIR,
                )
                spec = out["hookSpecificOutput"]
                self.assertEqual(spec["hookEventName"], "SessionStart")
                ctx = spec["additionalContext"]
                self.assertIn("SKILL.md", ctx)
                self.assertNotIn("硬关口只有三个", ctx)

    def test_reread_injects_open_ops_alerts_for_all_session_start_sources(self):
        with tempfile.TemporaryDirectory() as temp:
            ops = Path(temp) / "ops"
            ops.mkdir()
            (ops / "latest.json").write_text(json.dumps({"open_incidents": [
                {"key": "k1", "tier": "immediate", "summary": "boom first"},
                {"key": "k2", "tier": "daily", "summary": "s" * 200},
            ]}), encoding="utf-8")
            with mock.patch.dict(os.environ, {"COMPASS_OPS_STATE_DIR": str(ops)}):
                for source in ("startup", "resume", "compact", "clear"):
                    with self.subTest(source=source):
                        ctx = reread.decide(
                            {"hook_event_name": "SessionStart", "source": source},
                            compass_dir=COMPASS_DIR,
                        )["hookSpecificOutput"]["additionalContext"]
                        self.assertIn("当前未处理的运维报警（2 条）", ctx)
                        self.assertIn("k1 immediate boom first", ctx)
                        self.assertIn("k2 daily " + "s" * 150, ctx)
                        self.assertTrue(ctx.rstrip().endswith("k2 daily " + "s" * 150))

    def test_reread_truncates_open_ops_alerts_at_ten(self):
        with tempfile.TemporaryDirectory() as temp:
            ops = Path(temp) / "ops"
            ops.mkdir()
            incidents = [
                {"key": f"k{i}", "tier": "daily", "summary": f"alert {i}"}
                for i in range(12)
            ]
            (ops / "latest.json").write_text(
                json.dumps({"open_incidents": incidents}), encoding="utf-8"
            )
            with mock.patch.dict(os.environ, {"COMPASS_OPS_STATE_DIR": str(ops)}):
                ctx = reread.decide(
                    {"hook_event_name": "SessionStart", "source": "startup"},
                    compass_dir=COMPASS_DIR,
                )["hookSpecificOutput"]["additionalContext"]
            self.assertIn("当前未处理的运维报警（12 条）", ctx)
            self.assertIn("k9 daily alert 9", ctx)
            self.assertNotIn("k10 daily alert 10", ctx)
            self.assertIn("另有 2 条", ctx)

    def test_reread_corrupt_ops_state_adds_nothing(self):
        with tempfile.TemporaryDirectory() as temp:
            ops = Path(temp) / "ops"
            ops.mkdir()
            (ops / "latest.json").write_text("{not json", encoding="utf-8")
            event = {"hook_event_name": "SessionStart", "source": "startup"}
            with mock.patch.dict(os.environ, {"COMPASS_OPS_STATE_DIR": str(ops / "missing")}):
                baseline = reread.decide(event, compass_dir=COMPASS_DIR)
            with mock.patch.dict(os.environ, {"COMPASS_OPS_STATE_DIR": str(ops)}):
                result = reread.decide(event, compass_dir=COMPASS_DIR)
            self.assertEqual(
                result["hookSpecificOutput"]["additionalContext"],
                baseline["hookSpecificOutput"]["additionalContext"],
            )

    def test_reread_missing_skill_falls_back_to_path_and_exits_zero(self):
        with tempfile.TemporaryDirectory() as temp:
            tmp = Path(temp)
            missing = tmp / "missing-compass"
            out = reread.decide({"source": "compact"}, compass_dir=missing)
            ctx = out["hookSpecificOutput"]["additionalContext"]
            self.assertIn("上下文刚被压缩/恢复，开工前先完整重读 compass", ctx)
            self.assertIn("未找到 SKILL.md", ctx)
            self.assertIn((missing / "SKILL.md").as_posix(), ctx)

            home = tmp / "home"
            hooks = home / ".claude" / "hooks"
            hooks.mkdir(parents=True)
            copied = hooks / "reread.py"
            shutil.copy2(HOOKS_DIR / "reread.py", copied)
            env = {**os.environ, "HOME": str(home), "USERPROFILE": str(home)}
            res = subprocess.run(
                [sys.executable, str(copied)],
                input=json.dumps({"source": "resume", "cwd": str(tmp)}),
                capture_output=True, text=True, env=env, timeout=30,
            )
            self.assertEqual(res.returncode, 0, res.stderr)
            payload = json.loads(res.stdout)
            resume_ctx = payload["hookSpecificOutput"]["additionalContext"]
            self.assertIn("未找到 SKILL.md", resume_ctx)
            self.assertNotIn("先完整读要点卡", resume_ctx)

            bad = subprocess.run(
                [sys.executable, str(copied)],
                input="{not-json", capture_output=True, text=True, env=env, timeout=30,
            )
            self.assertEqual(bad.returncode, 0)
            self.assertEqual(bad.stdout.strip(), "")

    def _run_hook(self, script, payload, home, extra_env=None, encoding="utf-8"):
        env = {**os.environ, "HOME": str(home), "USERPROFILE": str(home), **(extra_env or {})}
        return subprocess.run(
            [sys.executable, str(HOOKS_DIR / script)],
            input=json.dumps(payload), capture_output=True, text=True, encoding=encoding, env=env, timeout=10,
        )

    def test_installed_a7_reminds_after_timeout_and_can_disable(self):
        with tempfile.TemporaryDirectory() as temp:
            home = Path(temp) / "home"
            state, marker = home / ".claude" / "hooks" / "state", home / ".claude" / "hooks" / "state" / "s-time.reread"
            install.install(home)
            loops = home / ".agent-runs" / "_plans" / "s-time" / "open-loops.md"
            loops.parent.mkdir(parents=True)
            loops.write_text("fresh\n", encoding="utf-8")
            (loops.parent / "plan.md").write_text("Decisions:\n- A7 PLAN\n", encoding="utf-8")
            board = home / "board"
            (board / "data" / "rows").mkdir(parents=True)
            config = home / ".config" / "compass" / "local.json"
            config.write_text(json.dumps({"schema_version": 1, "hooks": {"frozen_paths": []}, "board": {"directory": str(board), "ticket_repositories": {"#": "owner/repo"}}}), encoding="utf-8")
            (board / "data" / "rows" / "time.json").write_text(json.dumps({"owner_session": "s-time", "status": "进行中", "ticket": "owner/repo#629", "stage": "A7 STAGE", "next_step": "A7 NEXT"}), encoding="utf-8")
            (board / "data" / "board.json").write_text(json.dumps({"rows": [{"row_id": "time", "owner_session": "s-time", "ticket": "owner/repo#629", "status": "进行中", "live_status": "进行中", "next_step": "A7 NEXT"}]}), encoding="utf-8")
            hook = home / ".claude" / "hooks" / "guard.py"
            settings = json.loads((hook.parent.parent / "settings.json").read_text(encoding="utf-8"))
            registered = settings["hooks"]["PreToolUse"][0]["hooks"][0]["command"]
            self.assertIn(hook.as_posix(), registered)
            ev = {"hook_event_name": "PreToolUse", "tool_name": "Bash", "session_id": "s-time",
                  "tool_input": {"command": "agy-task.py spawn"}}
            startup = self._run_hook(hook.with_name("reread.py"),
                                     {"hook_event_name": "SessionStart", "source": "startup", "session_id": "s-time"},
                                     home)
            self.assertEqual(startup.returncode, 0, startup.stderr)
            self.assertFalse(marker.exists())
            status = {**ev, "tool_input": {"command": "agy-task.py status"}}
            disabled = self._run_hook(hook, status, home, {"COMPASS_REREAD_MINUTES": "0"})
            self.assertEqual((disabled.returncode, disabled.stdout, marker.exists()), (0, "", False))
            first = self._run_hook(hook, status, home)
            self.assertEqual((first.returncode, first.stdout.strip(), marker.is_file()), (0, "", True))
            self.assertFalse((state / "s-time.calls").exists())
            now = time.time()
            os.utime(marker, (now - 59 * 60, now - 59 * 60))
            for extra in (None, {"COMPASS_REREAD_MINUTES": "bad"}):
                output = self._run_hook(hook, ev, home, extra).stdout
                self.assertNotIn("Reminder (A7)", output)
                self.assertNotIn("A7 PLAN", output)
            os.utime(marker, (now - 61 * 60, now - 61 * 60))
            self.assertEqual(self._run_hook(hook, status, home).stdout.strip(), "")
            self.assertEqual(marker.stat().st_mtime, now - 61 * 60)
            self.assertEqual(self._run_hook(hook, ev, home, {"COMPASS_REREAD_MINUTES": "0"}).stdout.strip(), "")
            self.assertEqual(marker.stat().st_mtime, now - 61 * 60)
            hit = self._run_hook(hook, ev, home)
            spec = json.loads(hit.stdout)["hookSpecificOutput"]
            self.assertEqual(spec["hookEventName"], "PreToolUse")
            self.assertNotIn("permissionDecision", spec)
            hit_ctx = spec["additionalContext"]
            self.assertIn("Reminder (A7)", hit_ctx)
            self.assertIn("完整重读以下 7 份", hit_ctx)
            self.assertIn("SKILL.md", hit_ctx)
            self.assertIn("AGENTS.md", hit_ctx)
            self.assertIn("A7 PLAN", hit_ctx)
            self.assertIn("A7 NEXT", hit_ctx)
            self.assertNotIn("硬关口只有三个", hit_ctx)
            for ref in EXPECTED_REFS:
                self.assertIn(ref, hit_ctx)
            for rule in KEY_RULES:
                self.assertIn(rule, hit_ctx)
            self.assertGreater(marker.stat().st_mtime, now - 60)
            self.assertEqual(self._run_hook(hook, ev, home).stdout.strip(), "")

    def test_after_reread_concurrency_corrupt_state_and_cp1252(self):
        with tempfile.TemporaryDirectory() as temp:
            tmp = Path(temp)
            home, state = tmp / "home", tmp / "home" / ".claude" / "hooks" / "state"
            state.mkdir(parents=True)
            loops = home / ".agent-runs" / "_plans" / "s-conc" / "open-loops.md"
            loops.parent.mkdir(parents=True)
            loops.write_text("fresh\n", encoding="utf-8")
            marker = state / "s-conc.reread"
            marker.write_bytes(b"\xff\xfe\x00corrupt")
            old = time.time() - 361 * 60
            os.utime(marker, (old, old))
            ev = {"hook_event_name": "PreToolUse", "tool_name": "Bash", "session_id": "s-conc",
                  "tool_input": {"command": "agy-task.py spawn"}}
            with ThreadPoolExecutor(max_workers=8) as pool:
                procs = list(pool.map(lambda _: self._run_hook("guard.py", ev, home), range(8)))
            self.assertTrue(all(p.returncode == 0 for p in procs))
            self.assertTrue(any("Reminder (A7)" in p.stdout for p in procs))
            follow_up = json.loads(self._run_hook("guard.py", ev, home).stdout)[
                "hookSpecificOutput"]["additionalContext"]
            self.assertIn("Reminder (A7)", follow_up)
            self.assertIn("还差", follow_up)
            self.assertNotIn("over 60 minutes", follow_up)
            os.utime(marker, (old, old))
            with mock.patch.object(after.os, "utime", side_effect=OSError("rofs")):
                spec = guard.decide(ev, state=state, home=home)["hookSpecificOutput"]
                self.assertIn("Reminder (A7)", spec["additionalContext"])
                self.assertNotIn("permissionDecision", spec)
            self.assertEqual(marker.stat().st_mtime, old)
            with mock.patch.object(after.os, "open", side_effect=OSError("rofs")):
                spec = guard.decide({**ev, "session_id": "s-ro"}, state=state, home=home)["hookSpecificOutput"]
                self.assertIn("Reminder (A7)", spec["additionalContext"])
            bad_home, bad_state = tmp / "bad", tmp / "bad" / ".claude" / "hooks" / "state"
            bad_state.parent.mkdir(parents=True)
            bad_state.write_text("x", encoding="utf-8")
            bad_event = {**ev, "session_id": "s-bad"}
            for tool, command in (("Read", ""), ("Bash", "agy-task.py status")):
                failure = self._run_hook("guard.py", {**bad_event, "tool_name": tool,
                                         "tool_input": {"command": command}}, bad_home)
                self.assertEqual((failure.returncode, failure.stdout), (0, ""))
            failure = self._run_hook("guard.py", bad_event, bad_home)
            self.assertEqual(failure.returncode, 0, failure.stderr)
            spec = json.loads(failure.stdout)["hookSpecificOutput"]
            self.assertIn("Reminder (A7)", spec["additionalContext"])
            self.assertNotIn("permissionDecision", spec)
            skill_text = (COMPASS_DIR / "SKILL.md").read_text(encoding="utf-8").strip()
            cp = self._run_hook("reread.py", {"source": "compact", "cwd": str(COMPASS_DIR.parent.parent)},
                                home, {"PYTHONIOENCODING": "cp1252"}, encoding="cp1252")
            self.assertEqual(cp.returncode, 0, cp.stderr)
            self.assertTrue(cp.stdout.strip())
            self.assertIn(skill_text, json.loads(cp.stdout)["hookSpecificOutput"]["additionalContext"])
            os.utime(marker, (old, old))
            cp_after = self._run_hook("guard.py", ev, home, {"PYTHONIOENCODING": "cp1252"}, encoding="cp1252")
            self.assertEqual(cp_after.returncode, 0, cp_after.stderr)
            self.assertIn("Reminder (A7)", json.loads(cp_after.stdout)["hookSpecificOutput"]["additionalContext"])

    def test_a7_only_checks_before_bash_decision_commands(self):
        with tempfile.TemporaryDirectory() as temp:
            state, home = Path(temp) / "state", Path(temp) / "home"
            marker = state / "s-tools.reread"
            ev = {"hook_event_name": "PreToolUse", "tool_name": "Bash", "session_id": "s-tools"}
            ignored = (
                ("Read", "agy-task.py spawn"), ("Grep", "agy-task.py ship"),
                ("PowerShell", "agy-task.py batch"), ("Bash", "echo ok"),
                ("Bash", "agy-task.py status"), ("Bash", "agy-task.py receipt --id x"),
                ("Bash", "agy-task.py wait"), ("Bash", "agy-task.py spawn-extra"),
                ("Bash", "other-agy-task.py spawn"), ("Bash", "cat <<'EOF'\nagy-task.py ship\nEOF"),
            )
            old = time.time() - 361 * 60
            post = {**ev, "hook_event_name": "PostToolUse", "tool_input": {"command": "agy-task.py spawn"}}
            self.assertIsNone(after.decide(post, state=state, home=home))
            self.assertFalse(marker.exists())
            for tool, command in ignored:
                with self.subTest(tool=tool, command=command):
                    event = {**ev, "tool_name": tool, "tool_input": {"command": command}}
                    if marker.exists():
                        marker.unlink()
                    self.assertNotIn("Reminder (A7)", str(guard.decide(event, state=state, home=home)))
                    self.assertTrue(marker.is_file())
                    os.utime(marker, (old, old))
                    self.assertNotIn("Reminder (A7)", str(guard.decide(event, state=state, home=home)))
                    self.assertEqual(marker.stat().st_mtime, old)
            self.assertIsNone(after.decide(post, state=state, home=home))
            self.assertEqual(marker.stat().st_mtime, old)
            for command in (
                'python3 "scripts with spaces/agy-task.py" spawn',
                "agy-task.py \\\n  'resume'", "agy-task.py ship --merge",
                "cd /somewhere && agy-task.py roundtable",
                "agy-task.py\tbatch", "agy-task.py integrate", "agy-task.py repair-team",
            ):
                with self.subTest(command=command):
                    os.utime(marker, (old, old))
                    result = guard.decide({**ev, "tool_input": {"command": command}}, state=state, home=home)
                    self.assertIn("Reminder (A7)", result["hookSpecificOutput"]["additionalContext"])
                    self.assertGreater(marker.stat().st_mtime, old)


class TestLocalHookSettings(unittest.TestCase):
    """after/permission/reread resolve their paths from the local document."""

    def setUp(self):
        self.temp_dir = Path(tempfile.mkdtemp(prefix="test_local_hook_set_"))
        self.home = self.temp_dir / "home"
        self.config = self.home / ".config" / "compass" / "local.json"
        self.config.parent.mkdir(parents=True)

    def tearDown(self):
        shutil.rmtree(self.temp_dir, ignore_errors=True)

    def write_config(self, data):
        self.config.write_text(
            data if isinstance(data, str) else json.dumps(data), encoding="utf-8"
        )

    def test_after_uses_configured_state_dir(self):
        self.write_config({"schema_version": 1, "hooks": {"frozen_paths": [], "state_dir": "~/hook-state"}})
        event = {"hook_event_name": "PreToolUse", "tool_name": "Bash", "session_id": "s-cfg",
                 "tool_input": {"command": "agy-task.py resume"}}
        result = guard.decide(event, home=self.home)
        self.assertIn("worker-sessions.md", result["hookSpecificOutput"]["additionalContext"])
        self.assertTrue((self.home / "hook-state" / "s-cfg.reread").is_file())
        self.assertTrue((self.home / "hook-state" / "s-cfg.ref-worker-sessions.md").is_file())

    def test_after_broken_config_warns_once_per_session_across_events(self):
        self.write_config("{not json")
        for sid in ("config-first", "config-second"):
            for index, event in enumerate((
                {"hook_event_name": "SessionStart", "source": "startup"},
                {"hook_event_name": "PostToolUse", "tool_name": "Read"},
                {"hook_event_name": "SessionStart", "source": "compact"},
            )):
                with self.subTest(session=sid, event=index):
                    out = after.decide({**event, "session_id": sid}, home=self.home)
                    ctx = out["hookSpecificOutput"]["additionalContext"] if out else ""
                    self.assertEqual("local configuration is unusable" in ctx, index == 0)

    def test_permission_uses_configured_present_file(self):
        self.write_config({"schema_version": 1, "hooks": {"present_file": "~/present-here"}})
        event = {"tool_name": "Bash"}
        self.assertEqual(
            permission.decide(event, home=self.home)["hookSpecificOutput"]["decision"]["behavior"],
            "deny",
        )
        (self.home / "present-here").touch()
        self.assertIsNone(permission.decide(event, home=self.home))

    def test_reread_uses_configured_ops_state_dir(self):
        self.write_config({"schema_version": 1, "ops": {"state_dir": "~/ops"}})
        ops = self.home / "ops"
        ops.mkdir()
        (ops / "latest.json").write_text(json.dumps({"open_incidents": [
            {"key": "cfg-key", "tier": "immediate", "summary": "configured alert"},
        ]}), encoding="utf-8")
        ctx = reread.decide(
            {"hook_event_name": "SessionStart", "source": "startup"},
            compass_dir=COMPASS_DIR, home=self.home,
        )["hookSpecificOutput"]["additionalContext"]
        self.assertIn("当前未处理的运维报警（1 条）", ctx)
        self.assertIn("cfg-key immediate configured alert", ctx)

    def test_reread_broken_config_notes_once_and_still_gives_short_reminder(self):
        self.write_config("{not json")
        out = reread.decide(
            {"hook_event_name": "SessionStart", "source": "startup"},
            compass_dir=COMPASS_DIR, home=self.home,
        )
        ctx = out["hookSpecificOutput"]["additionalContext"]
        self.assertIn("本机配置错误", ctx)
        self.assertIn("SKILL.md", ctx)
        self.assertNotIn("当前未处理的运维报警", ctx)

    def test_permission_broken_config_stays_deny(self):
        self.write_config("{not json")
        out = permission.decide({"tool_name": "Bash"}, home=self.home)
        self.assertEqual(out["hookSpecificOutput"]["decision"]["behavior"], "deny")
        self.assertIn("local configuration error", out["hookSpecificOutput"]["decision"]["message"])


if __name__ == "__main__":
    unittest.main()
