"""A7 reread tiers: short card by default, one named reference per command, full only on change."""

import importlib.util
import json
import os
from concurrent.futures import ThreadPoolExecutor
import subprocess
import sys
import tempfile
import time
import unittest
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
    spec = importlib.util.spec_from_file_location(f"reread_tier_{name}", HOOKS_DIR / f"{name}.py")
    assert spec is not None and spec.loader is not None
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


guard, reread, install, after = (load(n) for n in ("guard", "reread", "install", "after"))


def run_hook(script, payload, home, extra_env=None):
    """Run an installed or repository hook with an isolated HOME."""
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


def read_all_core(compass, repo, sid, state, home):
    for rel in reread.CORE_FILES:
        after.decide({
            "hook_event_name": "PostToolUse", "tool_name": "Read",
            "session_id": sid, "cwd": str(repo),
            "tool_input": {"file_path": (compass / rel).as_posix()},
        }, state=state, home=home)


def write_recovery_inputs(home, repo, sid, word):
    plan = home / ".agent-runs" / "_plans" / sid
    plan.mkdir(parents=True, exist_ok=True)
    (plan / "plan.md").write_text(f"# Plan\nDecisions:\n- {word} PLAN\n红线: keep\n", encoding="utf-8")
    (plan / "open-loops.md").write_text(f"{word} LOOPS", encoding="utf-8")
    board, rows = home / "board", home / "board" / "data" / "rows"
    rows.mkdir(parents=True, exist_ok=True)
    config = home / ".config" / "compass" / "local.json"
    config.parent.mkdir(parents=True, exist_ok=True)
    config.write_text(json.dumps({"schema_version": 1, "hooks": {"frozen_paths": []}, "board": {"directory": str(board), "ticket_repositories": {"#": "owner/repo"}}}), encoding="utf-8")
    (rows / f"{sid}.json").write_text(json.dumps({"owner_session": sid, "status": "进行中", "ticket": "#1", "stage": f"{word} STAGE", "next_step": f"{word} NEXT"}), encoding="utf-8")
    board_file = board / "data" / "board.json"
    existing = []
    if board_file.is_file():
        existing = json.loads(board_file.read_text(encoding="utf-8")).get("rows", [])
    existing = [row for row in existing if row.get("row_id") != sid]
    existing.append({"row_id": sid, "owner_session": sid, "ticket": "#1", "status": "进行中",
                     "live_status": "进行中", "next_step": f"{word} NEXT"})
    board_file.write_text(json.dumps({"rows": existing}), encoding="utf-8")
    (repo / "docs").mkdir(exist_ok=True)
    (repo / "docs" / "roadmap.md").write_text("# ROADMAP BODY\n", encoding="utf-8")


class TestRereadTiers(unittest.TestCase):
    def test_after_reread_timer_reads_card_until_files_change(self):
        with tempfile.TemporaryDirectory() as temp:
            compass, repo = fake_compass_repo(temp)
            home = Path(temp) / "home"
            state, sid = home / ".claude" / "hooks" / "state", "s-hash"
            reread.decide(
                {"hook_event_name": "SessionStart", "source": "compact",
                 "cwd": str(repo), "session_id": sid},
                home=home,
            )
            state.mkdir(parents=True, exist_ok=True)
            marker = state / f"{sid}.reread"
            marker.write_text("", encoding="utf-8")
            read_all_core(compass, repo, sid, state, home)
            write_recovery_inputs(home, repo, sid, "A7")
            ev = {"hook_event_name": "PreToolUse", "tool_name": "Bash",
                  "session_id": sid, "cwd": str(repo), "tool_input": {"command": "agy-task.py integrate"}}
            early = time.time() - 59 * 60
            os.utime(marker, (early, early))
            self.assertNotIn("A7 PLAN", guard.decide(ev, state=state, home=home)["hookSpecificOutput"]["additionalContext"])
            old = time.time() - 361 * 60
            os.utime(marker, (old, old))
            unchanged = guard.decide(ev, state=state, home=home)
            ctx = unchanged["hookSpecificOutput"]["additionalContext"]
            self.assertIn("Reminder (A7)", ctx)
            self.assertNotIn("完整重读以下 7 份", ctx)
            self.assertIn((compass / "references" / "core-card.md").as_posix(), ctx)
            self.assertIn((repo / "AGENTS.md").as_posix(), ctx)
            self.assertNotIn("# agents", ctx)
            self.assertIn("A7 PLAN", ctx)
            self.assertIn("A7 LOOPS", ctx)
            self.assertIn("A7 NEXT", ctx)
            self.assertIn((repo / "docs" / "roadmap.md").as_posix(), ctx)
            self.assertNotIn("ROADMAP BODY", ctx)
            changed_ref = compass / "references" / "gates.md"
            changed_ref.write_text("# changed\n", encoding="utf-8")
            os.utime(marker, (old, old))
            changed = guard.decide(ev, state=state, home=home)
            ctx = changed["hookSpecificOutput"]["additionalContext"]
            self.assertIn("完整重读以下 7 份", ctx)
            self.assertIn(changed_ref.as_posix(), ctx)
            self.assertIn((compass / "references" / "backends.md").as_posix(), ctx)
            self.assertIn((repo / "AGENTS.md").as_posix(), ctx)
            for rule in KEY_RULES:
                self.assertIn(rule, ctx)

    def test_a7_ship_points_to_gates_and_review_points_to_verdict(self):
        with tempfile.TemporaryDirectory() as temp:
            compass, repo = fake_compass_repo(temp)
            home, sid = Path(temp) / "home", "s-command"
            reread.decide(
                {"hook_event_name": "SessionStart", "source": "compact",
                 "cwd": str(repo), "session_id": sid},
                home=home,
            )
            state = home / ".claude" / "hooks" / "state"
            read_all_core(compass, repo, sid, state, home)
            marker = state / f"{sid}.reread"
            marker.write_text("", encoding="utf-8")
            old = time.time() - 361 * 60
            for command, expected, absent in (
                ("agy-task.py ship --merge", "gates.md", "verification.md"),
                ("agy-task.py repair-team", "review-verdict.md", "worker-sessions.md"),
                ("agy-task.py spawn --id x", "worker-sessions.md", "gates.md"),
            ):
                with self.subTest(command=command):
                    os.utime(marker, (old, old))
                    ev = {"hook_event_name": "PreToolUse", "tool_name": "Bash", "session_id": sid,
                          "cwd": str(repo), "tool_input": {"command": command}}
                    ctx = guard.decide(ev, state=state, home=home)["hookSpecificOutput"]["additionalContext"]
                    self.assertIn((compass / "references" / expected).as_posix(), ctx)
                    self.assertNotIn((compass / "references" / absent).as_posix(), ctx)
                    self.assertIn("core-card.md", ctx)

    def test_a7_without_a_session_record_falls_back_to_the_full_reread(self):
        with tempfile.TemporaryDirectory() as temp:
            compass, repo = fake_compass_repo(temp)
            home, state = Path(temp) / "home", Path(temp) / "state"
            state.mkdir(parents=True)
            marker = state / "s-norec.reread"
            marker.write_text("", encoding="utf-8")
            write_recovery_inputs(home, repo, "s-norec", "LONG")
            ev = {"hook_event_name": "PreToolUse", "tool_name": "Bash", "session_id": "s-norec",
                  "cwd": str(repo), "tool_input": {"command": "agy-task.py spawn"}}
            early = time.time() - 59 * 60
            os.utime(marker, (early, early))
            self.assertNotIn("LONG PLAN", guard.decide(ev, state=state, home=home)["hookSpecificOutput"]["additionalContext"])
            old = time.time() - 361 * 60
            os.utime(marker, (old, old))
            ctx = guard.decide(ev, state=state, home=home)["hookSpecificOutput"]["additionalContext"]
            self.assertIn("完整重读以下 7 份", ctx)
            for ref in EXPECTED_REFS:
                self.assertIn((compass / "references" / ref).as_posix(), ctx)
            self.assertIn("LONG PLAN", ctx)
            self.assertIn("LONG LOOPS", ctx)
            self.assertIn("LONG NEXT", ctx)
            self.assertIn((repo / "docs" / "roadmap.md").as_posix(), ctx)
            self.assertNotIn("ROADMAP BODY", ctx)
            state_file = reread.reread_state_path(state, "s-norec")
            self.assertTrue(state_file.is_file())
            read_all_core(compass, repo, "s-norec", state, home)
            self.assertEqual(reread.load_read_hashes(state_file), reread.core_hashes(compass))

    def test_each_command_reference_has_its_own_throttle(self):
        with tempfile.TemporaryDirectory() as temp:
            compass, repo = fake_compass_repo(temp)
            home, sid = Path(temp) / "home", "s-ptr"
            reread.decide(
                {"hook_event_name": "SessionStart", "source": "compact",
                 "cwd": str(repo), "session_id": sid},
                home=home,
            )
            state = home / ".claude" / "hooks" / "state"
            read_all_core(compass, repo, sid, state, home)
            timer = state / f"{sid}.reread"
            timer.write_text("", encoding="utf-8")
            old = time.time() - 361 * 60
            os.utime(timer, (old, old))
            spawn = {"hook_event_name": "PreToolUse", "tool_name": "Bash", "session_id": sid,
                     "cwd": str(repo), "tool_input": {"command": "agy-task.py spawn --id x"}}
            first = guard.decide(spawn, state=state, home=home)["hookSpecificOutput"]["additionalContext"]
            self.assertIn("Reminder (A7)", first)
            self.assertIn((compass / "references" / "worker-sessions.md").as_posix(), first)
            self.assertNotIn((compass / "references" / "gates.md").as_posix(), first)
            self.assertTrue((state / f"{sid}.ref-worker-sessions.md").is_file())
            ship = {"hook_event_name": "PreToolUse", "tool_name": "Bash", "session_id": sid,
                    "cwd": str(repo), "tool_input": {"command": "agy-task.py ship --dry-run"}}
            second = guard.decide(ship, state=state, home=home)["hookSpecificOutput"]["additionalContext"]
            self.assertIn((compass / "references" / "gates.md").as_posix(), second)
            self.assertNotIn("Reminder (A7)", second)
            self.assertTrue((state / f"{sid}.ref-gates.md").is_file())
            self.assertIsNone(guard.decide(spawn, state=state, home=home))

    def test_install_never_writes_through_a_linked_skill_dir(self):
        with tempfile.TemporaryDirectory() as temp:
            home = Path(temp) / "home"
            linked = Path(temp) / "shared-skill"
            (linked / "references").mkdir(parents=True)
            (linked / "SKILL.md").write_text("# linked skill\n", encoding="utf-8")
            (linked / "references" / "gates.md").write_text("# gates\n", encoding="utf-8")
            (linked / "references" / "core-card.md").write_text("# original card\n", encoding="utf-8")
            skill = home / ".claude" / "skills" / "coding-compass"
            skill.parent.mkdir(parents=True)
            try:
                skill.symlink_to(linked, target_is_directory=True)
            except OSError:
                self.skipTest("symlinks unavailable")
            before = {p.relative_to(linked).as_posix(): p.read_bytes() for p in linked.rglob("*") if p.is_file()}
            install.install(home)
            after = {p.relative_to(linked).as_posix(): p.read_bytes() for p in linked.rglob("*") if p.is_file()}
            self.assertEqual(before, after)
            hooks = home / ".claude" / "hooks"
            card = hooks / "compass-core-card.md"
            self.assertEqual(card.read_bytes(), (COMPASS_DIR / "references" / "core-card.md").read_bytes())
            spec = importlib.util.spec_from_file_location("installed_reread_card", hooks / "reread.py")
            installed_reread = importlib.util.module_from_spec(spec)
            spec.loader.exec_module(installed_reread)
            self.assertEqual(installed_reread.card_path(linked), card)

    def test_standalone_install_keeps_the_card_but_reads_full_reread(self):
        with tempfile.TemporaryDirectory() as temp:
            home = Path(temp) / "home"
            install.install(home)
            hooks, state = home / ".claude" / "hooks", home / ".claude" / "hooks" / "state"
            card = hooks / "compass-core-card.md"
            self.assertEqual(card.read_bytes(), (COMPASS_DIR / "references" / "core-card.md").read_bytes())
            self.assertTrue((hooks / "board_storage.py").is_file())
            (home / ".agent-runs" / "_plans" / "installed-card").mkdir(parents=True)
            (home / ".agent-runs" / "_plans" / "installed-card" / "plan.md").write_text(
                "Decisions:\n- INSTALLED PLAN\n", encoding="utf-8")
            installed = run_hook(hooks / "reread.py", {"hook_event_name": "SessionStart", "source": "resume",
                                           "session_id": "installed-card"}, home)
            self.assertIn("INSTALLED PLAN", json.loads(installed.stdout)["hookSpecificOutput"]["additionalContext"])
            state.mkdir(parents=True, exist_ok=True)
            marker = state / "installed-card.reread"
            marker.write_text("", encoding="utf-8")
            old = time.time() - 361 * 60
            os.utime(marker, (old, old))
            out = run_hook(hooks / "guard.py", {"tool_name": "Bash", "session_id": "installed-card",
                                                "tool_input": {"command": "agy-task.py spawn"}}, home)
            ctx = json.loads(out.stdout)["hookSpecificOutput"]["additionalContext"]
            self.assertIn("完整重读以下 7 份", ctx)
            self.assertNotIn("先完整读要点卡", ctx)
            self.assertEqual(install.install(home), [])

    def test_missing_core_sources_skip_pointer_and_force_full_reread(self):
        with tempfile.TemporaryDirectory() as temp:
            home = Path(temp) / "home"
            install.install(home)
            hooks, state = home / ".claude" / "hooks", home / ".claude" / "hooks" / "state"
            ship = {"tool_name": "Bash", "session_id": "s-empty",
                    "tool_input": {"command": "agy-task.py ship --dry-run"}}
            fresh = run_hook(hooks / "guard.py", ship, home)
            self.assertNotIn("这次命令对应的规矩", fresh.stdout)
            self.assertFalse((state / "s-empty.ref-gates.md").exists())
            marker = state / "s-empty.reread"
            old = time.time() - 361 * 60
            os.utime(marker, (old, old))
            expired = run_hook(hooks / "guard.py", ship, home)
            ctx = json.loads(expired.stdout)["hookSpecificOutput"]["additionalContext"]
            self.assertIn("完整重读以下 7 份", ctx)
            self.assertNotIn("这次命令对应的规矩", ctx)
            self.assertFalse((state / "s-empty.ref-gates.md").exists())


class TestCoreCard(unittest.TestCase):
    def test_compact_and_resume_keep_the_writing_full_marker_within_day(self):
        with tempfile.TemporaryDirectory() as temp:
            home = Path(temp) / "home"
            state = home / ".claude" / "hooks" / "state"
            state.mkdir(parents=True)
            marker = state / "s-w.writing-full"
            for source in ("startup", "clear", "compact", "resume"):
                marker.write_text("sent", encoding="utf-8")
                reread.decide({"hook_event_name": "SessionStart", "source": source,
                               "session_id": "s-w"}, home=home)
                self.assertTrue(marker.exists(), source)

    def test_worker_session_commands_point_to_worker_sessions(self):
        for command in ("agy-task.py resume", "agy-task.py roundtable",
                        "agy-task.py batch", "agy-task.py integrate"):
            self.assertEqual(reread.command_files(command), ("worker-sessions.md",))


class TestRereadReadGate(unittest.TestCase):
    def _start_compact(self, home, repo, sid):
        reread.decide(
            {"hook_event_name": "SessionStart", "source": "compact",
             "cwd": str(repo), "session_id": sid},
            home=home,
        )
        return home / ".claude" / "hooks" / "state"

    def _read(self, compass, rel, repo, sid, state, home):
        event = {
            "hook_event_name": "PostToolUse",
            "tool_name": "Read",
            "session_id": sid,
            "cwd": str(repo),
            "tool_input": {"file_path": (compass / rel).as_posix(), "offset": 0, "limit": 20},
        }
        after.decide(event, state=state, home=home)

    def _guard(self, command, repo, sid, state, home):
        event = {"hook_event_name": "PreToolUse", "tool_name": "Bash", "session_id": sid,
                 "cwd": str(repo), "tool_input": {"command": command}}
        return guard.decide(event, state=state, home=home) or {}

    def _context(self, spec):
        inner = spec.get("hookSpecificOutput") if "hookSpecificOutput" in spec else spec
        return (inner or {}).get("additionalContext", "")

    def test_compact_reminder_lists_unread_files_until_all_eight_are_read(self):
        with tempfile.TemporaryDirectory() as temp:
            compass, repo = fake_compass_repo(temp)
            home, sid = Path(temp) / "home", "s-gate"
            state = self._start_compact(home, repo, sid)
            spec = self._guard("agy-task.py spawn --id x", repo, sid, state, home)["hookSpecificOutput"]
            self.assertNotEqual(spec.get("permissionDecision"), "deny")
            context = self._context(spec)
            self.assertIn("Reminder (A7)", context)
            self.assertIn("还差", context)
            self.assertIn((compass / "SKILL.md").as_posix(), context)
            self.assertIn((compass / "references" / "backends.md").as_posix(), context)
            for rel in reread.CORE_FILES:
                self._read(compass, rel, repo, sid, state, home)
            allowed = self._guard("agy-task.py spawn --id x", repo, sid, state, home)
            self.assertNotEqual(
                allowed.get("hookSpecificOutput", {}).get("permissionDecision"), "deny",
            )
            self.assertNotIn("还差", self._context(allowed))

    def test_each_decision_command_gets_the_reread_reminder(self):
        with tempfile.TemporaryDirectory() as temp:
            compass, repo = fake_compass_repo(temp)
            home, sid = Path(temp) / "home", "s-commands"
            state = self._start_compact(home, repo, sid)
            for command in ("agy-task.py spawn --id x", "agy-task.py resume --id x",
                            "agy-task.py ship", "agy-task.py finish",
                            "agy-task.py roundtable", "agy-task.py batch",
                            "agy-task.py integrate", "agy-task.py repair-team"):
                with self.subTest(command=command):
                    spec = self._guard(command, repo, sid, state, home)["hookSpecificOutput"]
                    self.assertNotEqual(spec.get("permissionDecision"), "deny")
                    self.assertIn("还差", self._context(spec))

    def test_read_only_commands_pass_without_the_reread_reminder(self):
        with tempfile.TemporaryDirectory() as temp:
            compass, repo = fake_compass_repo(temp)
            home, sid = Path(temp) / "home", "s-readonly"
            state = self._start_compact(home, repo, sid)
            for command in ("agy-task.py receipt --id x", "agy-task.py status",
                            "agy-task.py wait", "agy-task.py dismiss x"):
                with self.subTest(command=command):
                    spec = self._guard(command, repo, sid, state, home)
                    self.assertNotEqual(
                        spec.get("hookSpecificOutput", {}).get("permissionDecision"), "deny",
                    )
                    self.assertNotIn("还差", self._context(spec))

    def test_missing_or_corrupt_read_state_never_blocks_or_reminds(self):
        with tempfile.TemporaryDirectory() as temp:
            compass, repo = fake_compass_repo(temp)
            home, sid = Path(temp) / "home", "s-corrupt"
            state = self._start_compact(home, repo, sid)
            state_file = reread.reread_state_path(state, sid)
            state_file.write_bytes(b"\xff\xfe\x00corrupt")
            spec = self._guard("agy-task.py spawn", repo, sid, state, home)
            self.assertNotEqual(
                spec.get("hookSpecificOutput", {}).get("permissionDecision"), "deny",
            )
            self.assertNotIn("还差", self._context(spec))
            state_file.unlink()
            spec = self._guard("agy-task.py spawn", repo, sid, state, home)
            self.assertNotEqual(
                spec.get("hookSpecificOutput", {}).get("permissionDecision"), "deny",
            )
            self.assertNotIn("还差", self._context(spec))

    def test_parallel_read_hooks_keep_all_eight_reads(self):
        with tempfile.TemporaryDirectory() as temp:
            compass, repo = fake_compass_repo(temp)
            home, sid = Path(temp) / "home", "s-parallel"
            state = self._start_compact(home, repo, sid)
            events = [
                {"hook_event_name": "PostToolUse", "tool_name": "Read",
                 "session_id": sid, "cwd": str(repo),
                 "tool_input": {"file_path": (compass / rel).as_posix()}}
                for rel in reread.CORE_FILES
            ]
            with ThreadPoolExecutor(max_workers=len(events)) as pool:
                procs = list(pool.map(lambda event: run_hook("after.py", event, home), events))
            self.assertTrue(all(proc.returncode == 0 for proc in procs))
            spec = self._guard("agy-task.py spawn", repo, sid, state, home)
            self.assertNotIn("还差", self._context(spec))

    def test_a_second_compact_clears_the_read_progress(self):
        with tempfile.TemporaryDirectory() as temp:
            compass, repo = fake_compass_repo(temp)
            home, sid = Path(temp) / "home", "s-reset"
            state = self._start_compact(home, repo, sid)
            for rel in reread.CORE_FILES:
                self._read(compass, rel, repo, sid, state, home)
            allowed = self._guard("agy-task.py spawn", repo, sid, state, home)
            self.assertNotEqual(
                allowed.get("hookSpecificOutput", {}).get("permissionDecision"), "deny",
            )
            self.assertNotIn("还差", self._context(allowed))
            (compass / "references" / "gates.md").write_text("# changed\n", encoding="utf-8")
            reread.decide(
                {"hook_event_name": "SessionStart", "source": "resume",
                 "cwd": str(repo), "session_id": sid},
                home=home,
            )
            reminded = self._guard("agy-task.py spawn", repo, sid, state, home)["hookSpecificOutput"]
            self.assertNotEqual(reminded.get("permissionDecision"), "deny")
            self.assertIn("还差", self._context(reminded))
    def test_plan_maintenance_is_advisory_and_throttled(self):
        with tempfile.TemporaryDirectory() as temp:
            compass, repo = fake_compass_repo(temp)
            home = Path(temp) / "home"
            state = home / ".claude" / "hooks" / "state"
            place, now = home / ".agent-runs" / "_plans", time.time()
            def run(sid, plan_lines, loops_lines, age, command):
                folder = place / sid
                folder.mkdir(parents=True, exist_ok=True)
                (folder / "plan.md").write_text("line\n" * plan_lines, encoding="utf-8")
                if loops_lines is not None:
                    loops = folder / "open-loops.md"
                    loops.write_text("line\n" * loops_lines, encoding="utf-8")
                    if age is not None:
                        os.utime(loops, ((now - age, now - age)))
                return self._guard(command, repo, sid, state, home).get("hookSpecificOutput", {})
            first = run("s-plan", 61, None, None, "agy-task.py spawn")
            self.assertNotEqual(first.get("permissionDecision"), "deny")
            self.assertIn("压缩 plan.md", self._context(first))
            self.assertIn("更新 open-loops.md", self._context(first))
            with mock.patch.object(guard.time, "time", return_value=now):
                self.assertNotIn("Reminder (plan)", self._context(
                    run("s-plan", 61, None, None, "agy-task.py resume")))
                cases = (
                    (41, None, "agy-task.py ship --merge", "压缩 open-loops.md", "压缩 plan.md"),
                    (40, 31 * 60, "agy-task.py resume", "更新 open-loops.md", "压缩 open-loops.md"),
                    (40, 1800, "agy-task.py spawn", "", "Reminder (plan)"),
                )
                for index, (loops_lines, age, command, present, absent) in enumerate(cases):
                    ctx = self._context(run(f"s-case-{index}", 60, loops_lines, age, command))
                    self.assertIn(present, ctx)
                    self.assertNotIn(absent, ctx)
    def test_recovery_injects_only_the_current_session(self):
        with tempfile.TemporaryDirectory() as temp:
            compass, repo = fake_compass_repo(temp)
            home = Path(temp) / "home"
            base = home / ".agent-runs" / "_plans"
            for sid, word in (("s-a", "ALPHA"), ("s-b", "BETA")):
                write_recovery_inputs(home, repo, sid, word)
            def recover(source):
                return reread.decide({"hook_event_name": "SessionStart", "source": source, "session_id": "s-a", "cwd": str(home)}, home=home)["hookSpecificOutput"]["additionalContext"]
            for source in ("compact", "resume", "startup"):
                ctx = recover(source)
                for word in ("PLAN", "LOOPS", "NEXT"):
                    check = self.assertNotIn if source == "startup" else self.assertIn
                    check(f"ALPHA {word}", ctx)
                self.assertNotIn("BETA", ctx)
            (base / "s-a" / "open-loops.md").unlink()
            (base / "s-a" / "plan.md").write_bytes(b"\xff\xfe")
            ctx = recover("resume")
            for needle in ("先创建", "读不了，核对这个文件", "ALPHA NEXT"):
                self.assertIn(needle, ctx)
    def test_recovery_injects_live_tasks_and_board_program_state(self):
        with tempfile.TemporaryDirectory() as temp:
            compass, repo = fake_compass_repo(temp)
            set_git_origin(repo, "owner/repo")
            home, sid = Path(temp) / "home", "s-live"
            runs = home / "runs"
            plan = home / ".agent-runs" / "_plans" / sid
            plan.mkdir(parents=True)
            (plan / "plan.md").write_text("PLAN SENTINEL", encoding="utf-8")
            (plan / "open-loops.md").write_text(
                "| 事项 | 工单 | 卡在哪 | 下一步 | 截止 |\n"
                "|---|---|---|---|---|\n"
                "| 旧会话工单 | #700 | — | — | — |\n"
                "| 跨仓 | owner/repo#701 | — | — | — |\n",
                encoding="utf-8",
            )
            board, rows = home / "board", home / "board" / "data" / "rows"
            rows.mkdir(parents=True)
            config = home / ".config" / "compass" / "local.json"
            config.parent.mkdir(parents=True)
            config.write_text(json.dumps({
                "schema_version": 1,
                "board": {"directory": str(board), "ticket_repositories": {"#": "owner/repo"}},
            }), encoding="utf-8")
            for row_id, owner, ticket in (
                ("row-700", "old-session", "#700"),
                ("row-701", "old-session", "#701"),
                ("row-702", sid, "#702"),
            ):
                (rows / f"{row_id}.json").write_text(json.dumps({
                    "owner_session": owner, "status": "进行中", "ticket": ticket,
                    "stage_key": "审查", "review_verdict": "PASS",
                }), encoding="utf-8")
            built = subprocess.run(
                [sys.executable, str(COMPASS_DIR / "scripts" / "board.py"), "build"],
                env={**os.environ, "HOME": str(home), "USERPROFILE": str(home),
                     "AGY_TASK_RUNS_DIR": str(runs)},
                capture_output=True, text=True, timeout=30,
            )
            self.assertEqual(built.returncode, 0, built.stderr)
            def write_run(run_id, data, result=None):
                folder = runs / run_id
                folder.mkdir(parents=True)
                data.setdefault("run_id", run_id)
                (folder / "run.json").write_text(json.dumps(data), encoding="utf-8")
                if result is not None:
                    turn = folder / "turns" / "001"
                    turn.mkdir(parents=True)
                    (turn / "result.json").write_text(json.dumps({"status": result}), encoding="utf-8")
            write_run("run-active", {
                "parent_session_id": sid, "latest_status": "RUNNING", "host_pid": os.getpid(),
                "group": "worker", "task_role": "worker",
                "ticket_links": [{"repo": "owner/repo", "number": 696}],
            })
            write_run("run-done", {
                "parent_session_id": sid, "latest_status": "SUCCESS",
                "group": "review", "task_role": "reviewer",
                "ticket_links": [{"repo": "owner/repo", "number": 697}],
            }, result="SUCCESS")
            write_run("run-other", {
                "parent_session_id": "other-session", "latest_status": "SUCCESS",
                "group": "review", "task_role": "reviewer",
                "ticket_links": [{"repo": "owner/repo", "number": 999}],
            }, result="SUCCESS")
            proc = run_hook(
                "reread.py",
                {"hook_event_name": "SessionStart", "source": "resume",
                 "session_id": sid, "cwd": str(repo)},
                home, {"AGY_TASK_RUNS_DIR": str(runs)},
            )
            self.assertEqual(proc.returncode, 0, proc.stderr)
            ctx = json.loads(proc.stdout)["hookSpecificOutput"]["additionalContext"]
            self.assertIn("程序状态优先于摘要和短表", ctx)
            for needle in (
                "run-active", "run-done", "owner/repo#696", "owner/repo#697",
                "岗位=worker", "岗位=reviewer", "状态=RUNNING", "状态=SUCCESS",
                "#700", "#701", "#702", "状态=待命", "下一步=等完整测试或合并",
            ):
                self.assertIn(needle, ctx)
            self.assertNotIn("run-other", ctx)
            self.assertNotIn("#999", ctx)

    def test_recovery_missing_board_or_runs_gives_readable_hint(self):
        with tempfile.TemporaryDirectory() as temp:
            compass, repo = fake_compass_repo(temp)
            home, sid = Path(temp) / "home", "s-hint"
            board = home / "board"
            config = home / ".config" / "compass" / "local.json"
            config.parent.mkdir(parents=True)
            config.write_text(json.dumps({
                "schema_version": 1,
                "board": {"directory": str(board), "ticket_repositories": {"#": "owner/repo"}},
            }), encoding="utf-8")
            proc = run_hook(
                "reread.py",
                {"hook_event_name": "SessionStart", "source": "compact",
                 "session_id": sid, "cwd": str(repo)},
                home, {"AGY_TASK_RUNS_DIR": str(home / "missing-runs")},
            )
            self.assertEqual(proc.returncode, 0, proc.stderr)
            ctx = json.loads(proc.stdout)["hookSpecificOutput"]["additionalContext"]
            self.assertIn("任务清单：读不到运行目录", ctx)
            self.assertIn("进度板：读不到程序状态", ctx)
            (board / "data").mkdir(parents=True)
            (board / "data" / "board.json").write_text(
                json.dumps({"rows": [{"owner_session": "other", "ticket": "#9"}]}),
                encoding="utf-8",
            )
            ctx = json.loads(run_hook(
                "reread.py",
                {"hook_event_name": "SessionStart", "source": "resume",
                 "session_id": sid, "cwd": str(repo)},
                home, {"AGY_TASK_RUNS_DIR": str(home / "missing-runs")},
            ).stdout)["hookSpecificOutput"]["additionalContext"]
            self.assertIn("进度板：没有匹配行", ctx)

    def test_recovery_injects_pending_notifications_and_honors_manual_delete(self):
        with tempfile.TemporaryDirectory() as temp:
            compass, repo = fake_compass_repo(temp)
            home, sid = Path(temp) / "home", "s-notify"
            plan = home / ".agent-runs" / "_plans" / sid
            plan.mkdir(parents=True)
            outbox = plan / "notifications.tsv"
            outbox.write_text(
                "target-a\t2026-12-18T09:00:00\thello #696\n"
                "target-b\t2026-12-18T09:05\tsecond note\n",
                encoding="utf-8",
            )
            event = {"hook_event_name": "SessionStart", "source": "resume",
                     "session_id": sid, "cwd": str(repo)}
            ctx = json.loads(run_hook("reread.py", event, home).stdout)[
                "hookSpecificOutput"]["additionalContext"]
            for needle in ("target-a", "2026-12-18T09:00:00", "hello #696",
                           "target-b", "2026-12-18T09:05", "second note"):
                self.assertIn(needle, ctx)
            outbox.write_text("target-b\t2026-12-18T09:05\tsecond note\n", encoding="utf-8")
            ctx = json.loads(run_hook("reread.py", event, home).stdout)[
                "hookSpecificOutput"]["additionalContext"]
            self.assertNotIn("target-a", ctx)
            self.assertNotIn("hello #696", ctx)
            self.assertIn("target-b", ctx)
            self.assertIn("second note", ctx)

    def test_compact_recovery_reads_card_until_rules_change(self):
        with tempfile.TemporaryDirectory() as temp:
            compass, repo = fake_compass_repo(temp)
            home, sid = Path(temp) / "home", "s-rules-change"
            def recover(source):
                proc = run_hook(
                    "reread.py",
                    {"hook_event_name": "SessionStart", "source": source,
                     "session_id": sid, "cwd": str(repo)},
                    home,
                )
                self.assertEqual(proc.returncode, 0, proc.stderr)
                return json.loads(proc.stdout)["hookSpecificOutput"]["additionalContext"]
            first = recover("compact")
            self.assertIn("完整重读以下 7 份", first)
            self.assertNotIn("先完整读要点卡", first)
            for rel in reread.CORE_FILES:
                proc = run_hook("after.py", {
                    "hook_event_name": "PostToolUse", "tool_name": "Read",
                    "session_id": sid, "cwd": str(repo),
                    "tool_input": {"file_path": (compass / rel).as_posix()},
                }, home)
                self.assertEqual(proc.returncode, 0, proc.stderr)
            compact = recover("compact")
            self.assertIn((compass / "references" / "core-card.md").as_posix(), compact)
            self.assertIn((repo / "AGENTS.md").as_posix(), compact)
            self.assertIn("不要整份重读", compact)
            self.assertNotIn("完整重读以下 7 份", compact)
            self.assertNotIn("# fake skill", compact)
            changed = compass / "references" / "gates.md"
            changed.write_text("# changed\n", encoding="utf-8")
            compact_after_change = recover("compact")
            self.assertIn("完整重读以下 7 份", compact_after_change)
            self.assertIn(changed.as_posix(), compact_after_change)
            resumed = recover("resume")
            self.assertIn((compass / "references" / "core-card.md").as_posix(), resumed)
            self.assertIn(changed.as_posix(), resumed)
            self.assertIn("不要整份重读", resumed)
            self.assertNotIn("八份核心规矩原文没变", resumed)
            self.assertNotIn("完整重读以下 7 份", resumed)
            self.assertNotIn("# fake skill", resumed)

class TestRereadTimerAndPlanTail(unittest.TestCase):
    def _ctx(self, result):
        return ((result or {}).get("hookSpecificOutput") or {}).get("additionalContext", "")

    def test_timer_defaults_to_60_and_uses_configured_idle_interval(self):
        with tempfile.TemporaryDirectory() as temp:
            compass, repo = fake_compass_repo(temp)
            home, sid = Path(temp) / "home", "s-timer-scope"
            state = home / ".claude" / "hooks" / "state"
            read_all_core(compass, repo, sid, state, home)
            (marker := state / f"{sid}.reread").write_text("", encoding="utf-8")
            ev = {"hook_event_name": "PreToolUse", "tool_name": "Bash", "session_id": sid,
                  "cwd": str(repo), "tool_input": {"command": "agy-task.py spawn"}}
            runs = home / ".agent-runs"
            now = time.time()
            def at(age):
                stamp = now - age * 60
                os.utime(marker, (stamp, stamp))
                with mock.patch.dict(os.environ, {"AGY_TASK_RUNS_DIR": str(runs)}):
                    return self._ctx(guard.decide(ev, state=state, home=home))
            def add_run(run_id, session, group, role):
                folder = runs / run_id
                folder.mkdir(parents=True)
                (folder / "run.json").write_text(json.dumps({
                    "run_id": run_id, "parent_session_id": session, "latest_status": "RUNNING",
                    "host_pid": os.getpid(), "group": group, "task_role": role,
                }), encoding="utf-8")
                return folder
            self.assertNotIn("Reminder (A7)", at(59))
            self.assertIn("Reminder (A7)", at(61))
            config = home / ".config" / "compass" / "local.json"
            config.parent.mkdir(parents=True)
            config.write_text(json.dumps({"schema_version": 1, "hooks": {
                "frozen_paths": [], "reread_idle_minutes": 360}}), encoding="utf-8")
            self.assertNotIn("Reminder (A7)", at(359))
            self.assertIn("Reminder (A7)", at(361))
            run = add_run("active-worker", sid, "worker", "worker")
            self.assertNotIn("Reminder (A7)", at(59))
            self.assertIn("Reminder (A7)", at(61))
            (run / "run.json").write_text(json.dumps({
                "run_id": "active-worker", "parent_session_id": sid, "latest_status": "RUNNING",
                "host_pid": os.getpid(), "group": "review", "task_role": "reviewer",
            }), encoding="utf-8")
            self.assertIn("Reminder (A7)", at(61))
            (run / "result.json").write_text('{"status": "SUCCESS"}', encoding="utf-8")
            self.assertNotIn("Reminder (A7)", at(61))
            self.assertIn("Reminder (A7)", at(361))
            add_run("other-worker", "other-session", "worker", "worker")
            self.assertNotIn("Reminder (A7)", at(61))
            stamp = now - 31 * 60
            os.utime(marker, (stamp, stamp))
            with mock.patch.dict(os.environ, {"AGY_TASK_RUNS_DIR": str(runs),
                                              "COMPASS_REREAD_MINUTES": "30"}):
                self.assertIn("Reminder (A7)", self._ctx(guard.decide(ev, state=state, home=home)))

if __name__ == "__main__":
    unittest.main()
