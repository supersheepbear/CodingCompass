"""Run titles: pure formatting, spawn integration, review rules, resume, and batch argv."""

import contextlib, io, json, os, shutil, subprocess, sys, tempfile, unittest
from pathlib import Path
from unittest.mock import patch

TESTS_DIR = Path(__file__).resolve().parent
SCRIPTS_DIR = TESTS_DIR.parent / "scripts"
sys.path[:0] = [str(TESTS_DIR), str(SCRIPTS_DIR)]

from helpers import create_fake_agy, run_cli, slow, spawn_cmd  # noqa: E402
from agy_task import detach, run_folders, spawn  # noqa: E402
from agy_task.cli import build_parser  # noqa: E402
from agy_task.ticket_rule import create_new_ticket_if_requested  # noqa: E402
from agy_task.tickets import (TitleError, choose_short_title, format_run_title,  # noqa: E402
                              has_bad_encoding, parse_review_sequence, require_clean_text,
                              resolve_short_title, short_title, validate_run_title_inputs)

FAKE_GH = '''import json, os, sys
a = sys.argv[1:]; rec = os.environ.get("FAKE_GH_RECORD_FILE")
if a[:2] == ["issue", "view"]:
    num = a[2] if len(a) > 2 else "10"; titles = json.loads(os.environ.get("FAKE_GH_TITLES", "{}"))
    print(json.dumps({"title": titles.get(str(num), os.environ.get("FAKE_GH_TITLE", "工单标题")), "number": int(num)})); sys.exit(0)
if a[:2] == ["issue", "create"]:
    rec and open(rec, "a", encoding="utf-8").write(json.dumps(a, ensure_ascii=False) + "\\n"); print("https://github.com/owner/repo/issues/99"); sys.exit(0)
print(json.dumps({"data": {"repository": {"issues": {"nodes": [], "pageInfo": {"hasNextPage": False}}}}}))
'''

class TestTitleFormatting(unittest.TestCase):
    def test_worker_review_and_group_titles(self):
        self.assertEqual(format_run_title("", "批次脚本", 103), "#103 批次脚本")
        self.assertEqual(format_run_title("worker", "批次脚本", 103), "#103 批次脚本")
        self.assertEqual(format_run_title("review", "", 103), "审查 #103")
        for review, expected in [((1, 2), "审查 #103 (1/2)"), ((2, 2), "审查 #103 (2/2)"),
                                 ((1, 1), "审查 #103")]:
            self.assertEqual(format_run_title("review", "", 103, review), expected)
        self.assertEqual(format_run_title("investigation", "面板 bug", 9), "调查：面板 bug")
        self.assertEqual(format_run_title("investigation", "面板 bug", None), "调查：面板 bug")
        self.assertEqual(format_run_title("smoke", "2 张假工单", 9), "冒烟：2 张假工单")
        for call in (("review", "", None), ("smoke", "  ", 10), ("", "  ", 10), ("worker", "", 10)):
            with self.subTest(call=call), self.assertRaises(TitleError):
                format_run_title(*call)

    def test_short_title_trims_and_counts_unicode_chars(self):
        cases = [("  中文  ", "中文"), ("一二三四五六七八", "一二三四五六七八"), ("abcdefghi", "abcdefgh"),
                 ("一二三四五六七八九", "一二三四五六七八"), ("abc中文def", "abc中文def")]
        for text, expected in cases:
            self.assertEqual(short_title(text), expected); self.assertNotIn("…", short_title(text))

    def test_choose_short_title_precedence(self):
        links = [{"repo": "o/r", "number": 1}, {"repo": "o/r", "number": 2}]; fetched = []
        def fetch(repo, number):
            fetched.append((repo, number)); return "工单标题"
        def fetch2(repo, number):
            fetched.append((repo, number)); return "SECOND" if number == 2 else ""
        self.assertEqual(choose_short_title("显式标题", links, "新工单", fetch), "显式标题")
        self.assertEqual(fetched, [])
        self.assertEqual(choose_short_title(None, links, "新工单", fetch), "新工单")
        self.assertEqual(fetched, [])
        self.assertEqual(choose_short_title(None, links, None, fetch), "工单标题")
        self.assertEqual(fetched, [("o/r", 1)])
        fetched.clear()
        self.assertEqual(choose_short_title(None, links, None, fetch2), "")
        self.assertEqual(fetched, [("o/r", 1)])
        self.assertEqual(choose_short_title(None, [], None, fetch), "")

    def test_full_ticket_title_is_not_truncated(self):
        temp = Path(tempfile.mkdtemp())
        self.addCleanup(shutil.rmtree, temp, True)
        body = temp / "body.md"
        body.write_text("## 大白话\n新工单正文。\n", encoding="utf-8")
        args = type("Args", (), {"new_ticket": "很长的完整工单标题", "ticket": [], "runs_dir": None,
                                 "ticket_body": str(body), "brief": str(TESTS_DIR / "test_run_titles.py")})()
        with patch("agy_task.ticket_rule.create_ticket_via_gh",
                   return_value={"repo": "owner/repo", "number": 99}) as create, \
                patch("agy_task.run_summary.sync_repo_warning"):
            links = create_new_ticket_if_requested(args, {"repo": "owner/repo", "number": 1}, [])
        self.assertEqual((create.call_count, create.call_args.args[1], links[0]),
                         (1, "很长的完整工单标题", {"repo": "owner/repo", "number": 99}))
        self.assertEqual(short_title("很长的完整工单标题"), "很长的完整工单标")

    def test_parse_review_sequence(self):
        self.assertEqual([parse_review_sequence(v) for v in ("1/2", "2/2", "1/1", "1/3", "3/3")], [(1, 2), (2, 2), (1, 1), (1, 3), (3, 3)]); self.assertIsNone(parse_review_sequence(None))
        for bad in ("0/2", "3/2", "4/3", "1/0", "1", "x/y"):
            with self.subTest(value=bad), self.assertRaises(TitleError):
                parse_review_sequence(bad)

    def test_lossy_text_is_rejected_before_truncation(self):
        bad_gbk = "中文".encode("gbk").decode("utf-8", errors="replace")
        bad_utf8 = b"\xe4\xb8".decode("utf-8", errors="replace")
        ninth = "12345678\ufffd"  # truncating to 8 chars would hide this one
        mojibake = "测试".encode("utf-8").decode("gbk")  # valid Unicode without U+FFFD
        for text in (bad_gbk, bad_utf8, ninth):
            with self.subTest(text=text):
                self.assertTrue("\ufffd" in text and has_bad_encoding(text))
                with self.assertRaises(TitleError):
                    require_clean_text(text, "--title")
        self.assertNotIn("\ufffd", mojibake)
        self.assertTrue(has_bad_encoding(mojibake))
        self.assertRaises(TitleError, require_clean_text, mojibake, "--title")
        self.assertRaises(TitleError, validate_run_title_inputs, "smoke", mojibake, None, None)
        args = type("Args", (), {"id": mojibake, "title": None, "new_ticket": None})()
        self.assertRaises(TitleError, resolve_short_title, args)
        self.assertRaises(TitleError, format_run_title, "smoke", mojibake)
        for good in ("中文标题", "冒烟：中文短名", "面板 bug", "ASCII 123", "12345"):
            self.assertFalse(has_bad_encoding(good), good); require_clean_text(good, "--title")

    def test_validate_run_title_inputs(self):
        self.assertEqual(validate_run_title_inputs("review", None, None, "1/2"), ("review", (1, 2)))
        self.assertEqual(validate_run_title_inputs(None, "标题", None, None, nested=True), ("smoke", None))
        self.assertEqual(validate_run_title_inputs(None, "标题", None, None), ("", None))
        for invalid in [("review", None, "新工单", None), ("smoke", None, None, "1/2"),
                        (None, "标题", None, "1/2")]:
            with self.subTest(args=invalid), self.assertRaises(TitleError):
                validate_run_title_inputs(*invalid)

class SpawnTitleBase(unittest.TestCase):
    """Temp run dir, fake agy/gh executables, and a UTF-8 environment."""
    def setUp(self):
        self.temp_dir = Path(tempfile.mkdtemp(prefix="test_titles_"))
        self.cwd_dir, self.runs_dir = self.temp_dir / "worker_ws", self.temp_dir / "runs"
        self.cwd_dir.mkdir(parents=True); self.runs_dir.mkdir(parents=True)
        self.agy_record, self.gh_record = self.temp_dir / "agy.json", self.temp_dir / "gh.jsonl"
        self.fake_agy = create_fake_agy(self.temp_dir / "fake_agy.py")
        fake_gh = self.temp_dir / "fake_gh.py"; fake_gh.write_text(FAKE_GH, encoding="utf-8")
        config = self.temp_dir / "agents.json"
        config.write_text(json.dumps(self._synthetic_config(), ensure_ascii=False), encoding="utf-8")
        self.orig_env = os.environ.copy()
        os.environ.update({
            "AGY_BIN": str(self.fake_agy), "AGY_TASK_GH": str(fake_gh),
            "AGY_TASK_AGENTS_CONFIG": str(config),
            "FAKE_GH_RECORD_FILE": str(self.gh_record), "FAKE_AGY_RECORD_FILE": str(self.agy_record),
            "CODING_COMPASS_TEST": "1", "AGY_TASK_BRIEF_CHECK": "0", "PYTHONIOENCODING": "utf-8"})
        os.environ.pop("AGY_TASK_RUN_ID", None)
        self.brief_file = self.cwd_dir / "brief.md"
        self.brief_file.write_text(
            "## Goal\nTitles\n## Why\nTesting\n## Current state\nInit\n"
            "## Completion criteria\n- ok\n## Validation\nbreadth: smallest\n", encoding="utf-8")
        self.ticket_body_file = self.cwd_dir / "ticket.md"
        self.ticket_body_file.write_text("## 大白话\n新工单正文。\n", encoding="utf-8")

    @staticmethod
    def _synthetic_config():
        from model_config_fixtures import build_model_config
        from agy_task.model_policy import TASK_ROLES

        cfg = build_model_config()
        fake = dict(cfg["agents"]["agy"]["models"]["model-c"])
        fake.update({
            "review_class": "strong",
            "task_roles": list(TASK_ROLES),
            "review_identity": "agy/fake-title",
            "executor_note_roles": [],
            "account_tier": "cheap",
        })
        neon = dict(fake)
        neon.update({"review_class": "strong", "review_identity": "agy/neon"})
        cfg["agents"]["agy"]["models"]["fake-title"] = fake
        cfg["agents"]["agy"]["models"]["gemini-4-neon-high"] = neon
        cfg["agents"]["agy"]["default_model"] = "fake-title"
        for key in ("worker", "worker_hard", "reviewer"):
            cfg["roles"][key] = "agy/fake-title"
        for key in ("round1_reviewers", "round1_reviewers_medium", "round1_reviewers_low", "round1_reviewers_structural"):
            cfg["roles"][key] = ["agy/gemini-4-neon-high", "agy/fake-title"]
        cfg["replacement_rules"].setdefault("agy/gemini-4-neon-high", {})[
            "agy/fake-title"
        ] = {"allowed": True, "require_basis": True}
        cfg["roles"].setdefault("seat_fallbacks", {})["agy/gemini-4-neon-high"] = [
            "agy/fake-title"
        ]
        cfg["roles"]["fallback_workers"] = ["agy/fake-title"]
        cfg["roles"]["fallback_reviewers"] = ["agy/fake-title"]
        for key in ("worker", "worker_hard", "reviewer"):
            cfg["task_fallbacks"][key] = ["agy/fake-title"]
        cfg["roles"]["strong_models"] = [
            f"{agent}/{model}"
            for agent, info in cfg["agents"].items()
            for model, traits in info["models"].items()
            if traits.get("review_class") == "strong"
        ]
        return cfg

    def tearDown(self):
        os.environ.clear(); os.environ.update(self.orig_env)
        shutil.rmtree(self.temp_dir, ignore_errors=True)

    def spawn(self, run_id, *extra):
        argv = spawn_cmd(id=run_id, brief=self.brief_file, cwd=self.cwd_dir, why="title test",
                         runs_dir=self.runs_dir, no_guard=True, no_account_check=True) + list(extra)
        if "--group" not in argv and "--task-role" not in argv:
            argv += ["--task-role", "worker"]
        if "--new-ticket" in argv and "--ticket-body" not in argv:
            argv += ["--ticket-body", str(self.ticket_body_file)]
        return run_cli(argv[2:], cwd=self.cwd_dir)

    def tickets(self, run_id):
        links = json.loads((self.runs_dir / run_id / "run.json").read_text(encoding="utf-8"))
        return [(t.get("repo"), t.get("number")) for t in links.get("ticket_links", [])]

    def spawn_ok(self, run_id, *extra):
        res = self.spawn(run_id, *extra)
        self.assertEqual(res.returncode, 0, res.stderr)
        data = json.loads((self.runs_dir / run_id / "run.json").read_text(encoding="utf-8"))
        summary = self.runs_dir / run_id / "summary.json"
        if summary.is_file():
            snapshot = json.loads(summary.read_text(encoding="utf-8"))
            self.assertEqual((snapshot.get("title"), snapshot.get("group"), snapshot.get("tickets")),
                             (data["title"], data.get("group"), [f"{t['repo']}#{t['number']}" for t in data.get("ticket_links", [])]))
        return data

    def assert_blocked(self, run_id, *extra):
        with patch("agy_task.spawn.run_headless_agy") as run, \
                patch("agy_task.spawn.record_decision") as decision, \
                patch("agy_task.spawn.create_new_ticket_if_requested") as create, \
                patch("agy_task.detach.dispatch_spawn") as dispatch:
            res = self.spawn(run_id, *extra)
        self.assertEqual(res.returncode, 2, res.stderr)
        for label, mocked in (("run_headless_agy", run), ("record_decision", decision), ("create_new_ticket_if_requested", create), ("dispatch_spawn", dispatch)):
            self.assertEqual(mocked.call_count, 0, label)
        self.assertEqual(((self.runs_dir / run_id).exists(), self.agy_record.exists()), (False, False))
        return res

class TestSpawnTitles(SpawnTitleBase):
    @slow
    def test_worker_titles(self):
        explicit = self.spawn_ok("worker-explicit", "--ticket", "owner/repo#10", "--title", "显式标题")
        self.assertEqual((explicit.get("title"), explicit.get("group")), ("#10 显式标题", None))
        self.assertEqual(self.tickets("worker-explicit"), [("owner/repo", 10)])
        os.environ["FAKE_GH_TITLE"] = "批次脚本修复"; self.addCleanup(os.environ.pop, "FAKE_GH_TITLE", None)
        ticket = self.spawn_ok("worker-ticket", "--ticket", "owner/repo#10")
        self.assertEqual((ticket.get("title"), self.tickets("worker-ticket")),
                         ("#10 批次脚本修复", [("owner/repo", 10)]))
        multi = self.spawn_ok("worker-multi", "--ticket", "owner/repo#10",
                              "--ticket", "owner/repo#11", "--title", "多票")
        self.assertEqual((multi.get("title"), self.tickets("worker-multi")),
                         ("#10 多票", [("owner/repo", 10), ("owner/repo", 11)]))

    @slow
    def test_new_ticket_keeps_full_title_for_gh(self):
        data = self.spawn_ok("worker-newticket", "--new-ticket", "中文工单完整标题超长", "--spec", "owner/repo#1")
        self.assertEqual((data.get("title"), self.tickets("worker-newticket")),
                         ("#99 中文工单完整标题", [("owner/repo", 99)]))
        calls = [json.loads(line) for line in self.gh_record.read_text(encoding="utf-8").splitlines()]
        creates = [call for call in calls if call[:2] == ["issue", "create"]]
        self.assertEqual([len(creates), creates[0][creates[0].index("--title") + 1]], [1, "中文工单完整标题超长"])

    def test_missing_title_falls_back_to_run_id(self):
        args = type("Args", (), {"id": "worker-123", "title": None, "new_ticket": None})()
        self.assertEqual(resolve_short_title(args), "worker-1")
        data = self.spawn_ok("fallback-run", "--group", "smoke")
        self.assertEqual(data.get("title"), "冒烟：fallback")
        os.environ["FAKE_GH_TITLES"] = json.dumps({"10": "", "11": "SECOND"}); self.addCleanup(os.environ.pop, "FAKE_GH_TITLES", None)
        data = self.spawn_ok("primary-empty", "--ticket", "owner/repo#10", "--ticket", "owner/repo#11")
        self.assertEqual((data.get("title"), self.tickets("primary-empty")),
                         ("#10 primary-", [("owner/repo", 10), ("owner/repo", 11)]))

    def test_mojibake_run_id_fallback_is_rejected(self):
        bad = "测试".encode("utf-8").decode("gbk")
        res = self.assert_blocked(bad, "--group", "smoke")
        self.assertIn("mojibake", res.stderr)

    def test_new_ticket_labels_the_new_primary(self):
        os.environ["FAKE_GH_TITLES"] = json.dumps({"10": "OLD TITLE"}); self.addCleanup(os.environ.pop, "FAKE_GH_TITLES", None)
        data = self.spawn_ok("new-primary", "--ticket", "owner/repo#10", "--new-ticket", "NEW TITLE", "--spec", "owner/repo#1")
        self.assertEqual((data.get("title"), self.tickets("new-primary")), ("#99 NEW TITL", [("owner/repo", 99), ("owner/repo", 10)]))
        calls = [json.loads(line) for line in self.gh_record.read_text(encoding="utf-8").splitlines()]
        create = [call for call in calls if call[:2] == ["issue", "create"]][0]
        self.assertEqual(create[create.index("--title") + 1], "NEW TITLE")

    @slow
    def test_group_titles(self):
        cases = [("group-investigation", "investigation", "面板 bug", "调查：面板 bug"),
                 ("group-smoke", "smoke", "2 张假工单", "冒烟：2 张假工单")]
        for run_id, group, short, expected in cases:
            with self.subTest(group=group):
                data = self.spawn_ok(run_id, "--group", group, "--title", short)
                self.assertEqual((data.get("title"), data.get("group")), (expected, group))
        os.environ["AGY_TASK_RUN_ID"] = "parent-run"; self.addCleanup(os.environ.pop, "AGY_TASK_RUN_ID", None)  # nested -> smoke
        data = self.spawn_ok("implicit-smoke", "--title", "隐式冒烟")
        self.assertEqual((data.get("title"), data.get("group")), ("冒烟：隐式冒烟", "smoke"))

    def test_refused_title_has_zero_side_effects(self):
        for title in ("12345678\ufffd", "面板\ufffdbug", "测试".encode("utf-8").decode("gbk")):
            with self.subTest(title=title):
                res = self.assert_blocked("blocked-run", "--group", "smoke", "--title", title); self.assertIn("U+FFFD", res.stderr)

class TestResumeKeepsTitle(unittest.TestCase):
    ARGS = dict(task_id="zh-run", parent_id=None, worktree=None, branch=None, current_account="acct-1")
    def test_later_turns_keep_title_group_and_tickets(self):
        with tempfile.TemporaryDirectory(prefix="test_titles_resume_") as tmp:
            run_json = Path(tmp) / "run.json"
            call = dict(run_json_path=run_json, cwd=Path(tmp), **self.ARGS)
            run_folders.sync_run_json_turn_start(title="#10 修复", current_turn=1, group="batch", ticket_links=[{"repo": "owner/repo", "number": 10}], **call)
            first = json.loads(run_json.read_text(encoding="utf-8"))
            for turn in (2, 3):
                run_folders.sync_run_json_turn_start(title=None, current_turn=turn, group=None,
                                                     ticket_links=None, **call)
            after_raw = run_json.read_text(encoding="utf-8"); after = json.loads(after_raw)
            self.assertEqual((after["title"], after["group"], after["ticket_links"]), (first["title"], "batch", first["ticket_links"]))
            self.assertEqual(after["title"], "#10 修复")
            self.assertIn("#10 修复", after_raw); self.assertNotIn("\\u", after_raw)

class TestDetachRoundTrip(unittest.TestCase):
    def make_args(self, root, *extra):
        (root / "brief.md").write_text("## Goal\nx\n", encoding="utf-8")
        (root / "ws").mkdir(exist_ok=True); (root / "runs").mkdir(exist_ok=True)
        argv = ["spawn", "--id", "zh-run", "--brief", str(root / "brief.md"), "--cwd", str(root / "ws"),
                "--why", "test", "--runs-dir", str(root / "runs")] + list(extra)
        return build_parser().parse_args(argv), root / "runs"

    def test_request_file_keeps_utf8_title(self):
        with tempfile.TemporaryDirectory(prefix="test_titles_detach_") as tmp:
            args, runs = self.make_args(Path(tmp), "--title", "中文标题", "--group", "smoke", "--detach", "--no-guard", "--no-account-check")
            ready = runs / "zh-run" / "host.ready.json"
            class FakePopen:
                def __init__(self, *a, **kwargs):
                    ready.parent.mkdir(parents=True, exist_ok=True)
                    ready.write_text(json.dumps({"host_pid": os.getpid()}), encoding="utf-8")
                poll = wait = lambda self: 0
            with patch.object(detach.subprocess, "Popen", FakePopen), \
                    contextlib.redirect_stdout(io.StringIO()) as out:
                launched = detach.launch_detached(args)
            self.assertEqual((launched, "detached" in out.getvalue()), (0, True))
            raw = (runs / "zh-run" / "host.request.json").read_text(encoding="utf-8")
            self.assertEqual((json.loads(raw)["args"]["title"], json.loads(raw)["args"]["group"]), ("中文标题", "smoke"))
            self.assertIn("中文标题", raw); self.assertNotIn("\\u4e2d", raw)

    def test_garbled_title_never_dispatches_a_host(self):
        with tempfile.TemporaryDirectory(prefix="test_titles_detach_") as tmp:
            args, runs = self.make_args(Path(tmp), "--title", "12345678\ufffd", "--group", "smoke", "--detach", "--no-guard", "--no-account-check")
            with patch("agy_task.detach.dispatch_spawn") as dispatch, \
                    contextlib.redirect_stderr(io.StringIO()) as err:
                with self.assertRaises(SystemExit) as ctx:
                    spawn.cmd_spawn(args)
            self.assertEqual((ctx.exception.code, dispatch.call_count), (2, 0))
            self.assertIn("U+FFFD", err.getvalue()); self.assertFalse((runs / "zh-run").exists())

if __name__ == "__main__":
    unittest.main()
