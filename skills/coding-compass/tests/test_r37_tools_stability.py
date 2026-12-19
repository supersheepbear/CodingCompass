"""TDD regression tests for 3.7 retro PR1 (tool stability) in coding-compass."""

from concurrent.futures import ThreadPoolExecutor
import contextlib
import importlib
import io
import json
import os
from pathlib import Path
import shutil
import subprocess
import sys
import tempfile
import unittest
from unittest import mock

TESTS_DIR = Path(__file__).resolve().parent
SCRIPTS_DIR = TESTS_DIR.parent / "scripts"
for _p in (SCRIPTS_DIR, TESTS_DIR):
    if str(_p) not in sys.path:
        sys.path.insert(0, str(_p))

os.environ["CODING_COMPASS_TEST"] = "1"
os.environ.setdefault("AGY_TASK_BRIEF_CHECK", "0")
for _v in ("AGY_TASK_RUN_ID", "AGY_TASK_RUNS_DIR"):
    os.environ.pop(_v, None)

accounts = importlib.import_module("agy_task.accounts")
cli = importlib.import_module("agy_task.cli")
codex_failover = importlib.import_module("agy_task.codex_failover")
runner = importlib.import_module("agy_task.runner")
spawn = importlib.import_module("agy_task.spawn")
auto_commit = importlib.import_module("agy_task.backends.commit").auto_commit
_opencode_mod = importlib.import_module("agy_task.backends.opencode")
build_opencode_permissions = _opencode_mod.build_opencode_permissions
_extract_allowed_temp_dirs = _opencode_mod._extract_allowed_temp_dirs
build_round2_brief = importlib.import_module("agy_task.roundtable_format").build_round2_brief


BRIEF_TEXT = (
    "## Goal\nVerify r37 tool stability\n"
    "## Why\n3.7 retro ruling\n"
    "## Current state\nBaseline: 35efb75\n"
    "## Completion criteria\n- [ ] passes\n"
    "## Validation\nbreadth: smallest\n"
)


class AccountLockScopeTest(unittest.TestCase):
    def setUp(self):
        self.tmp = Path(tempfile.mkdtemp(prefix="r37-lock-")).resolve()
        self.addCleanup(lambda: shutil.rmtree(self.tmp, ignore_errors=True))
        self.runs = self.tmp / "runs"
        self.runs.mkdir()
        self.ws = self.tmp / "ws"
        self.ws.mkdir()
        self.brief = self.tmp / "brief.md"
        self.brief.write_text(BRIEF_TEXT, encoding="utf-8")

    def test_two_opencode_spawns_and_codex_do_not_wait_for_account_lock(self):
        """Holding agy's AccountLock must not block concurrent opencode (DeepSeek) or codex spawns."""
        holder = accounts.AccountLock(self.runs, "agy-holder")
        self.assertTrue(holder.acquire(timeout=1.0))
        self.addCleanup(holder.release)

        started = []

        def fake_run(task_id, prompt, cwd, **kwargs):
            started.append((task_id, kwargs.get("agent"), kwargs.get("account_lock")))
            return 0

        def spawn_one(run_id: str, agent: str, model: str) -> int:
            args = cli.build_parser().parse_args([
                "spawn", "--id", run_id, "--brief", str(self.brief),
                "--cwd", str(self.ws), "--why", "parallel non-agy spawn",
                "--runs-dir", str(self.runs), "--agent", agent, "--model", model,
                "--group", "investigation", "--title", "并行测试", "--no-guard",
                "--foreground",
            ])
            with self.assertRaises(SystemExit) as cm:
                spawn.cmd_spawn(args)
            return cm.exception.code

        with mock.patch("agy_task.spawn.run_headless_agy", side_effect=fake_run), \
                mock.patch("agy_task.accounts.AccountLock.acquire", side_effect=AssertionError("non-agy must not acquire AccountLock")), \
                ThreadPoolExecutor(max_workers=3) as pool:
            f1 = pool.submit(spawn_one, "ds-1", "opencode", "relay/deepseek-v4.1-flash")
            f2 = pool.submit(spawn_one, "ds-2", "opencode", "relay/deepseek-v4.1-flash")
            f3 = pool.submit(spawn_one, "sol-1", "codex", "gpt-6.2-sol")
            codes = [f1.result(timeout=5), f2.result(timeout=5), f3.result(timeout=5)]

        self.assertEqual(codes, [0, 0, 0])
        self.assertEqual(len(started), 3)
        self.assertTrue(all(lock is None for _, _, lock in started), started)
        self.assertTrue(holder.lock_file.exists())

    def test_runner_non_agy_never_acquires_account_lock(self):
        """Direct runner calls (e.g. roundtable / resume) for opencode/codex must not touch AccountLock."""
        holder = accounts.AccountLock(self.runs, "agy-holder")
        self.assertTrue(holder.acquire(timeout=1.0))
        self.addCleanup(holder.release)

        def fake_exec(**kwargs):
            if kwargs.get("on_started"):
                kwargs["on_started"]()
            return codex_failover.TurnOutcome(exit_code=0)

        with mock.patch("agy_task.runner.codex_failover.execute_turn", side_effect=fake_exec), \
                mock.patch("agy_task.runner.get_git_info", return_value=(None, None, None)), \
                mock.patch("agy_task.accounts.AccountLock.acquire", side_effect=AssertionError("runner non-agy acquired AccountLock")):
            for agent in ("opencode", "codex"):
                with self.subTest(agent=agent):
                    rc = runner.run_headless_agy(
                        f"direct-{agent}", "hi", self.ws, runs_dir=self.runs,
                        agent=agent, model={"opencode": "relay/deepseek-v4.1-flash",
                                            "codex": "gpt-6.1-sol"}[agent],
                        guard=False, no_account_check=False, group="review",
                    )
                    self.assertEqual(rc, 0)

    def test_agy_spawn_does_not_hold_account_lock_during_gh_ticket_creation(self):
        """Network calls like gh --new-ticket must run outside AccountLock (verified by concurrent lock timing)."""
        import time

        lock_file = self.runs / "_locks" / "account.lock"
        other_wait = {}

        def slow_create_ticket(*_args, **_kwargs):
            self.assertFalse(lock_file.exists(), "AccountLock must not be held during gh ticket creation")
            t0 = time.monotonic()
            other = accounts.AccountLock(self.runs, "concurrent-agy")
            acquired = other.acquire(timeout=1.0)
            other_wait["elapsed"] = time.monotonic() - t0
            other_wait["acquired"] = acquired
            if acquired:
                other.release()
            time.sleep(0.15)

        args = cli.build_parser().parse_args([
            "spawn", "--id", "agy-gh-test", "--brief", str(self.brief),
            "--cwd", str(self.ws), "--why", "test lock outside gh",
            "--runs-dir", str(self.runs), "--agent", "agy", "--model", "gemini-3.8-flash-medium",
            "--group", "smoke", "--title", "锁外建票", "--no-guard", "--no-account-check",
            "--task-role", "smoke", "--foreground",
        ])
        with mock.patch("agy_task.spawn.create_new_ticket_if_requested", side_effect=slow_create_ticket), \
                mock.patch("agy_task.spawn.run_headless_agy", return_value=0) as run_mock:
            with self.assertRaises(SystemExit) as cm:
                spawn.cmd_spawn(args)
        self.assertEqual(cm.exception.code, 0)
        self.assertTrue(other_wait.get("acquired"), f"another agy could not acquire lock during gh: {other_wait}")
        self.assertLess(other_wait["elapsed"], 1.0)
        self.assertIsNone(run_mock.call_args.kwargs.get("account_lock"))


class AccountSelectionPenaltyAndModelFilterTest(unittest.TestCase):
    def setUp(self):
        self.tmp = Path(tempfile.mkdtemp(prefix="r37-acct-")).resolve()
        self.addCleanup(lambda: shutil.rmtree(self.tmp, ignore_errors=True))
        self.runs = self.tmp / "runs"
        self.runs.mkdir()
        self.home = self.tmp / "home"
        (self.home / ".config" / "compass").mkdir(parents=True, exist_ok=True)
        (self.home / ".config" / "compass" / "local.json").write_text(json.dumps({
            "schema_version": 1,
            "accounts": {"premium_accounts": ["paid-main@example.test", "paid-alt@example.test"]},
        }), encoding="utf-8")
        env_patch = mock.patch.dict(os.environ, {"HOME": str(self.home)})
        env_patch.start()
        self.addCleanup(env_patch.stop)

    def _add_live_agy_run(self, run_id: str, account: str) -> None:
        rdir = self.runs / run_id
        tdir = rdir / "turns" / "001"
        tdir.mkdir(parents=True)
        (rdir / "run.json").write_text(json.dumps({
            "run_id": run_id, "agent": "agy", "backend": "agy",
            "latest_status": "RUNNING", "turn_count": 1, "account": account,
        }), encoding="utf-8")
        (tdir / "pid").write_text(f"{os.getpid()}\n", encoding="utf-8")

    def _row(self, n: int, email: str, g5: float, g7: float = 10.0, active: bool = False) -> dict:
        return {
            "number": n, "email": email, "active": active,
            "usage": {"gemini-5h": {"usedPct": g5}, "gemini-weekly": {"usedPct": g7}},
        }

    def test_running_penalty_is_sort_only_and_never_triggers_98_hard_cap(self):
        """3 running tasks (+120% virtual penalty) on a 20%-used premium account must NOT hit the 98% skip cap."""
        for i in range(3):
            self._add_live_agy_run(f"live-prem-{i}", "paid-main@example.test")
        listing = {"accounts": [self._row(2, "paid-main@example.test", 20.0, active=True)]}
        with mock.patch.object(accounts, "get_aswap_cmd", return_value=["aswap"]), \
                mock.patch.object(accounts, "query_aswap_list", return_value=(True, listing, "")), \
                mock.patch.object(accounts, "perform_aswap_switch", return_value=(True, "paid-main@example.test")), \
                contextlib.redirect_stderr(io.StringIO()):
            chosen = accounts.pick_best_account("gemini-4-neon-high", runs_dir=self.runs)
        self.assertEqual(chosen, "paid-main@example.test")

    def test_running_penalty_is_sort_only_for_cheap_80_cap_too(self):
        """2 running tasks (+80% penalty) on a 10%-used cheap account must still stay in cheap tier when alone."""
        for i in range(2):
            self._add_live_agy_run(f"live-cheap-{i}", "cheap-a@x")
        listing = {"accounts": [
            self._row(2, "paid-main@example.test", 5.0),
            self._row(3, "cheap-a@x", 10.0, active=True),
        ]}
        with mock.patch.object(accounts, "get_aswap_cmd", return_value=["aswap"]), \
                mock.patch.object(accounts, "query_aswap_list", return_value=(True, listing, "")), \
                mock.patch.object(accounts, "perform_aswap_switch", return_value=(True, "paid-main@example.test")) as sw, \
                contextlib.redirect_stderr(io.StringIO()):
            chosen = accounts.pick_best_account("gemini-4-hydrogen-high", runs_dir=self.runs)
        self.assertEqual(chosen, "cheap-a@x")
        sw.assert_not_called()

    def test_model_availability_filters_out_unsupported_account(self):
        """Accounts recorded as lacking a model must be excluded by pick_best_account."""
        self.assertTrue(hasattr(accounts, "record_model_unavailable"))
        accounts.record_model_unavailable("paid-main@example.test", "gemini-4-neon-high", runs_dir=self.runs)
        listing = {"accounts": [
            self._row(2, "paid-main@example.test", 5.0, active=True),
            self._row(13, "paid-alt@example.test", 40.0),
        ]}
        with mock.patch.object(accounts, "get_aswap_cmd", return_value=["aswap"]), \
                mock.patch.object(accounts, "query_aswap_list", return_value=(True, listing, "")), \
                mock.patch.object(accounts, "perform_aswap_switch", return_value=(True, "paid-alt@example.test")) as sw, \
                contextlib.redirect_stderr(io.StringIO()):
            chosen = accounts.pick_best_account("gemini-4-neon-high", runs_dir=self.runs)
        self.assertEqual(chosen, "paid-alt@example.test")
        sw.assert_called_once_with(13)


class ExceptionSanitizationTest(unittest.TestCase):
    def test_exception_details_retains_original_text_while_masking_keys_and_tokens(self):
        err = RuntimeError(
            "codex HTTP 401 on /work/repo: Authorization: Bearer eyJhbGciOiJIUzI1NiJ9.payload123456.sig7890123 "
            "sk-proj-secret1234567890 api_key=my_secret_key_999 token=tok_xyz987654 token-secret"
        )
        details = codex_failover.exception_details(err, "launch")
        self.assertEqual(details["stage"], "launch")
        self.assertEqual(details["exception_type"], "RuntimeError")
        msg = details.get("message", "")
        self.assertIn("codex HTTP 401 on /work/repo", msg)
        for secret in (
            "eyJhbGciOiJIUzI1NiJ9",
            "sk-proj-secret1234567890",
            "my_secret_key_999",
            "tok_xyz987654",
            "token-secret",
        ):
            self.assertNotIn(secret, msg)

    def test_runner_writes_sanitized_exception_message_into_result_json(self):
        tmp = Path(tempfile.mkdtemp(prefix="r37-err-")).resolve()
        self.addCleanup(lambda: shutil.rmtree(tmp, ignore_errors=True))
        runs = tmp / "runs"
        ws = tmp / "ws"
        runs.mkdir()
        ws.mkdir()
        err = RuntimeError("pick-best: no usable account; header Bearer sk-live-secret999999")
        with mock.patch("agy_task.runner.get_git_info", return_value=(None, None, None)), \
                mock.patch("agy_task.backends.codex.CodexBackend.build_cmd", side_effect=err), \
                contextlib.redirect_stderr(io.StringIO()) as stderr:
            rc = runner.run_headless_agy(
                "err-msg-test", "hi", ws, runs_dir=runs, agent="codex", guard=False, no_account_check=True,
            )
        self.assertEqual(rc, 1)
        result = json.loads((runs / "err-msg-test" / "result.json").read_text(encoding="utf-8"))
        msg = result.get("error_details", {}).get("message", "")
        self.assertIn("pick-best: no usable account", msg)
        self.assertNotIn("sk-live-secret999999", json.dumps(result) + stderr.getvalue())

    def test_sanitize_error_message_masks_env_vars_urls_pem_and_prefixes(self):
        """Generic secret families (env vars, URL user:pass, PEM blocks, common prefixes) must all be masked."""
        pem = "-----BEGIN RSA PRIVATE KEY-----\nMIIEowIBAAKCAQEAsecretbody123\n-----END RSA PRIVATE KEY-----"
        raw = (
            "KeyError: 'model' on https://example.com/status "
            "AWS_SECRET_ACCESS_KEY=wJalrXUtnFEMI/K7MDENG "
            "AZURE_OPENAI_API_KEY=az_secret_987654 "
            "HUGGINGFACE_TOKEN=hf_AbCdEfGhIjKlMnOp "
            "DB_PASSWORD=my_db_pass_42 "
            "postgres://admin:pg_secret_pw@db.internal:5432/app "
            "redis://:redis_pw_99@127.0.0.1:6379/0 "
            "AKIAIOSFODNN7EXAMPLE ghp_1234567890abcdef12 "
            f"{pem}"
        )
        msg = codex_failover.sanitize_error_message(raw, max_len=1000)
        self.assertIn("KeyError: 'model'", msg)
        self.assertIn("https://example.com/status", msg)
        for secret in (
            "wJalrXUtnFEMI",
            "az_secret_987654",
            "hf_AbCdEfGhIjKlMnOp",
            "my_db_pass_42",
            "pg_secret_pw",
            "redis_pw_99",
            "AKIAIOSFODNN7EXAMPLE",
            "ghp_1234567890abcdef12",
            "MIIEowIBAAKCAQEAsecretbody123",
        ):
            self.assertNotIn(secret, msg)


class DirtyWorkspaceAndScopedCommitTest(unittest.TestCase):
    def setUp(self):
        self.tmp = Path(tempfile.mkdtemp(prefix="r37-commit-")).resolve()
        self.addCleanup(lambda: shutil.rmtree(self.tmp, ignore_errors=True))
        self.repo = self.tmp / "repo"
        self.repo.mkdir()
        self.runs = self.tmp / "runs"
        self.runs.mkdir()
        self._git("init")
        self._git("config", "user.name", "Test")
        self._git("config", "user.email", "test@example.invalid")
        (self.repo / "base.txt").write_text("base\n", encoding="utf-8")
        self._git("add", "base.txt")
        self._git("commit", "-m", "init")

    def _git(self, *args: str) -> str:
        return subprocess.run(
            ["git", *args], cwd=self.repo, capture_output=True, text=True, check=True,
        ).stdout.rstrip("\r\n")

    def test_auto_commit_excludes_start_dirty_files_and_preserves_prestaged(self):
        """auto_commit must commit only this turn's files, leaving pre-existing dirty/staged files untouched."""
        (self.repo / "base.txt").write_text("other modified\n", encoding="utf-8")
        (self.repo / "other_untracked.txt").write_text("other untracked\n", encoding="utf-8")
        (self.repo / "other_staged.txt").write_text("other staged\n", encoding="utf-8")
        self._git("add", "other_staged.txt")

        run_dir = self.runs / "scoped-run"
        turn_dir = run_dir / "turns" / "001"
        turn_dir.mkdir(parents=True)
        (run_dir / "run.json").write_text(json.dumps({"group": "implementation"}), encoding="utf-8")
        (turn_dir / "start_dirty.json").write_text(
            json.dumps(["base.txt", "other_staged.txt", "other_untracked.txt"]), encoding="utf-8",
        )

        # Worker's own change in this turn
        (self.repo / "worker_file.txt").write_text("worker change\n", encoding="utf-8")
        payload = {"status": "SUCCESS", "response": ""}
        with contextlib.redirect_stdout(io.StringIO()):
            auto_commit(self.repo, run_dir, turn_dir, payload, "scoped-run", "scoped")

        self.assertEqual(payload["status"], "SUCCESS", payload)
        self.assertIn("auto_commit", payload)
        committed = self._git("show", "--name-only", "--format=", "HEAD").splitlines()
        self.assertEqual(committed, ["worker_file.txt"])
        status_after = self._git("status", "--porcelain", "-uall")
        self.assertIn(" M base.txt", status_after)
        self.assertIn("A  other_staged.txt", status_after)
        self.assertIn("?? other_untracked.txt", status_after)

    def test_auto_commit_handles_git_mv_rename_and_git_rm_with_prestaged_other(self):
        """Staged rename (git mv) and staged deletion (git rm) must commit cleanly without pathspec failure."""
        (self.repo / "sub").mkdir()
        (self.repo / "sub" / "k.txt").write_text("hello\n", encoding="utf-8")
        (self.repo / "delme.txt").write_text("bye\n", encoding="utf-8")
        self._git("add", "-A")
        self._git("commit", "-m", "add files")

        # Pre-existing staged file belonging to someone else
        (self.repo / "other_staged.txt").write_text("other\n", encoding="utf-8")
        self._git("add", "other_staged.txt")

        run_dir = self.runs / "rename-run"
        turn_dir = run_dir / "turns" / "001"
        turn_dir.mkdir(parents=True)
        (run_dir / "run.json").write_text(json.dumps({"group": "implementation"}), encoding="utf-8")
        (turn_dir / "start_dirty.json").write_text(json.dumps(["other_staged.txt"]), encoding="utf-8")

        # Worker runs git mv + edits renamed file + git rm
        self._git("mv", "sub/k.txt", "sub/k2.txt")
        (self.repo / "sub" / "k2.txt").write_text("hello edited\n", encoding="utf-8")
        self._git("rm", "delme.txt")

        payload = {"status": "SUCCESS", "response": ""}
        with contextlib.redirect_stdout(io.StringIO()):
            auto_commit(self.repo, run_dir, turn_dir, payload, "rename-run", "rename")

        self.assertEqual(payload["status"], "SUCCESS", payload)
        self.assertIn("auto_commit", payload)
        committed = self._git("show", "--name-status", "--format=", "HEAD")
        self.assertIn("sub/k2.txt", committed)
        self.assertIn("delme.txt", committed)
        self.assertNotIn("other_staged.txt", committed)
        self.assertEqual((self.repo / "sub" / "k2.txt").read_text(encoding="utf-8"), "hello edited\n")
        self.assertIn("A  other_staged.txt", self._git("status", "--porcelain", "-uall"))

    def test_auto_commit_handles_dotfiles_and_dotdirs(self):
        """Leading dots like .gitignore and .github/workflows/ci.yml must not be stripped by path normalization."""
        run_dir = self.runs / "dotfile-run"
        turn_dir = run_dir / "turns" / "001"
        turn_dir.mkdir(parents=True)
        (run_dir / "run.json").write_text(json.dumps({"group": "implementation"}), encoding="utf-8")

        (self.repo / ".gitignore").write_text("*.pyc\n", encoding="utf-8")
        (self.repo / ".github" / "workflows").mkdir(parents=True)
        (self.repo / ".github" / "workflows" / "ci.yml").write_text("name: ci\n", encoding="utf-8")

        payload = {"status": "SUCCESS", "response": ""}
        with contextlib.redirect_stdout(io.StringIO()):
            auto_commit(self.repo, run_dir, turn_dir, payload, "dotfile-run", "dotfiles")

        self.assertEqual(payload["status"], "SUCCESS", payload)
        self.assertIn("auto_commit", payload)
        committed = sorted(self._git("show", "--name-only", "--format=", "HEAD").splitlines())
        self.assertEqual(committed, [".github/workflows/ci.yml", ".gitignore"])

    def test_spawn_refuses_writer_in_dirty_directory_but_allows_read_only(self):
        """Launching a writer in a dirty git dir must be refused (exit 2); read-only groups remain allowed."""
        (self.repo / "someone_else.py").write_text("wip = 1\n", encoding="utf-8")
        brief = self.tmp / "brief.md"
        brief.write_text(BRIEF_TEXT, encoding="utf-8")

        writer_args = cli.build_parser().parse_args([
            "spawn", "--id", "dirty-writer", "--brief", str(brief),
            "--cwd", str(self.repo), "--why", "test dirty refusal",
            "--runs-dir", str(self.runs), "--agent", "opencode",
            "--model", "relay/deepseek-v4.1-flash", "--group", "implementation",
            "--ticket", "owner/repo#1", "--title", "脏目录写手", "--no-guard",
            "--foreground",
        ])
        err_buf = io.StringIO()
        with mock.patch("agy_task.spawn.run_headless_agy") as run_mock, \
                contextlib.redirect_stderr(err_buf), \
                self.assertRaises(SystemExit) as cm:
            spawn.cmd_spawn(writer_args)
        self.assertEqual(cm.exception.code, 2)
        run_mock.assert_not_called()
        self.assertIn("someone_else.py", err_buf.getvalue())

        # Read-only investigation/review in the same dirty directory is allowed.
        review_args = cli.build_parser().parse_args([
            "spawn", "--id", "dirty-review", "--brief", str(brief),
            "--cwd", str(self.repo), "--why", "test dirty review allowed",
            "--runs-dir", str(self.runs), "--agent", "codex",
            "--model", "gpt-6.1-sol", "--group", "review",
            "--ticket", "owner/repo#1", "--title", "脏目录审查", "--review", "1/3",
            "--no-guard", "--foreground",
        ])
        with mock.patch("agy_task.spawn.run_headless_agy", return_value=0) as run_mock, \
                contextlib.redirect_stderr(io.StringIO()), \
                self.assertRaises(SystemExit) as cm:
            spawn.cmd_spawn(review_args)
        self.assertEqual(cm.exception.code, 0)
        run_mock.assert_called_once()


class RoundtableRound2FileManifestTest(unittest.TestCase):
    def setUp(self):
        self.tmp = Path(tempfile.mkdtemp(prefix="r37-rt2-")).resolve()
        self.addCleanup(lambda: shutil.rmtree(self.tmp, ignore_errors=True))
        self.r1_dir = self.tmp / "r1"

    def test_round2_brief_uses_file_paths_not_inline_text_and_marks_failed_seats(self):
        huge_body = " ".join(f"UNIQUE_TOKEN_{i}" for i in range(2000))
        r1_results = [
            {"seat_index": 1, "role": "怀疑者", "agent": "agy", "model": "gemini-4-neon-high",
             "status": "SUCCESS", "exit_code": 0, "answer": f"Skeptic argument: {huge_body}"},
            {"seat_index": 2, "role": "架构师", "agent": "opencode", "model": "relay/deepseek-v4.1-flash",
             "status": "ERROR", "exit_code": 1, "answer": "", "error": "task_timeout"},
            {"seat_index": 3, "role": "用户代言人", "agent": "agy", "model": "gemini-4-hydrogen-high",
             "status": "SUCCESS", "exit_code": 0, "answer": ""},
        ]
        brief = build_round2_brief(
            role="怀疑者",
            why="test r2 manifest",
            question_text="Should we refactor?",
            round1_results=r1_results,
            anonymous=False,
            cwd=self.tmp,
            r1_dir=self.r1_dir,
        )
        # Full Round 1 text must NOT be inlined into the brief
        self.assertNotIn("UNIQUE_TOKEN_0", brief)
        self.assertNotIn("UNIQUE_TOKEN_1999", brief)
        self.assertLess(len(brief), 8000)

        # Answer file exists on disk with full content and its path is referenced in the brief
        pos_a_file = self.r1_dir / "position-A.md"
        self.assertTrue(pos_a_file.is_file(), f"expected {pos_a_file}")
        self.assertIn(str(pos_a_file.resolve()), brief)
        file_content = pos_a_file.read_text(encoding="utf-8")
        self.assertIn("UNIQUE_TOKEN_0", file_content)
        self.assertIn("UNIQUE_TOKEN_1999", file_content)

        # Failed and empty/absent seats must be explicitly marked, without creating fake answer files
        self.assertFalse((self.r1_dir / "position-B.md").exists())
        self.assertFalse((self.r1_dir / "position-C.md").exists())
        positions_chunk = brief.split("## Positions")[1].split("## Output Contract")[0]
        self.assertIn("Position B", positions_chunk)
        self.assertIn("Position C", positions_chunk)
        self.assertIn("FAILED", positions_chunk.upper())

    def test_opencode_permissions_allow_round1_answers_dir_readonly(self):
        brief = (
            "## Positions\n"
            f"Round 1 answers dir: {self.r1_dir.resolve()}\n"
            f"- **Position A**: `{self.r1_dir.resolve() / 'position-A.md'}`\n"
        )
        ws = self.tmp / "ws"
        ws.mkdir()
        allowed = _extract_allowed_temp_dirs(brief, ws)
        self.assertIn(self.r1_dir.resolve(), allowed)
        perms = build_opencode_permissions(ws, allowed, network=True)
        r1_posix = self.r1_dir.resolve().as_posix().rstrip("/")
        self.assertEqual(perms["external_directory"].get(f"{r1_posix}/*"), "allow")
        self.assertEqual(perms["edit"].get("/*"), "deny")


if __name__ == "__main__":
    unittest.main()
