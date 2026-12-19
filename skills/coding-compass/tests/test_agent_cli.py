"""Tests for --agent and --model CLI flags and limits in agy-task."""

from helpers import slow
import argparse
import copy
import json
import os
from pathlib import Path
import shutil
import subprocess
import sys
import tempfile
import unittest
from unittest import mock

os.environ["CODING_COMPASS_TEST"] = "1"
os.environ.setdefault("AGY_TASK_BRIEF_CHECK", "0")
for _v in ("AGY_TASK_RUN_ID", "AGY_TASK_RUNS_DIR"):
    os.environ.pop(_v, None)

sys.path.insert(0, str(Path(__file__).resolve().parent.parent / "scripts"))
from agy_task import cli, spawn, run_folders, runner  # noqa: E402


def synthetic_config(root, mutate=None):
    from model_config_fixtures import build_model_config

    config = build_model_config()
    if mutate is not None:
        mutate(config)
    path = Path(root) / "agents.json"
    path.write_text(json.dumps(config, ensure_ascii=False), encoding="utf-8")
    return path


def write_fake_agy(root):
    script = Path(root) / "fake_agy.py"
    counter = Path(root) / "agy-counter"
    record = Path(root) / "agy-record.jsonl"
    script.write_text(
        '''import json, os, sys
from pathlib import Path
args = sys.argv[1:]
record = os.environ.get("FAKE_AGY_RECORD")
if record:
    with open(record, "a", encoding="utf-8") as handle:
        handle.write(json.dumps(args) + "\\n")
counter = Path(os.environ["FAKE_AGY_COUNTER"])
number = int(counter.read_text()) + 1 if counter.exists() else 1
counter.write_text(str(number))
cid = os.environ.get("FAKE_AGY_CID_PREFIX", "conv") + "-" + str(number)
if "--conversation" in args:
    cid = args[args.index("--conversation") + 1]
line = sys.stdin.readline().strip()
if line:
    json.loads(line)["message"]["content"]
forced = os.environ.get("FAKE_AGY_FORCE_ERROR") == "1"
print(json.dumps({"event": "init", "conversation_id": cid}))
print(json.dumps({"event": "result", "result": {
    "conversation_id": cid,
    "status": "ERROR" if forced else "SUCCESS",
    "response": "" if forced else "Done\\nVERDICT: PASS",
}}))
if forced:
    sys.exit(2)
''',
        encoding="utf-8",
    )
    script.chmod(0o755)
    return {"AGY_BIN": str(script), "FAKE_AGY_COUNTER": str(counter),
            "FAKE_AGY_RECORD": str(record)}


class AgentCliTest(unittest.TestCase):
    def setUp(self):
        patcher = mock.patch.dict(os.environ, {'CODEX_FAILOVER': '0'})
        patcher.start()
        self.addCleanup(patcher.stop)
        self.temp_dir = Path(tempfile.mkdtemp(prefix="test_agent_cli_"))
        self.workspace_dir = self.temp_dir / "workspace"
        self.workspace_dir.mkdir()
        self.runs_dir = self.temp_dir / "runs"
        self.runs_dir.mkdir(parents=True)
        self.brief_file = self.temp_dir / "brief.md"
        self.brief_file.write_text("## Goal\ntest\n## Current state\ntest\n## Completion criteria\n- [ ] test\n## Validation\nbreadth: smallest\n")

    def tearDown(self):
        shutil.rmtree(self.temp_dir, ignore_errors=True)

    def test_profile_command_and_legacy_command(self):
        backend = runner.get_backend("codex")
        turn_dir = self.runs_dir / "command" / "turns" / "001"
        turn_dir.mkdir(parents=True)
        kwargs = dict(prompt="test", current_cid=None, json_schema_file=None,
                      timeout_sec=None, model="model-a", effort=None, cwd=self.workspace_dir,
                      run_dir=turn_dir.parent.parent, turn_dir=turn_dir)
        with mock.patch("agy_task.backends.codex._locate_codex_cmd", return_value=["codex"]):
            legacy = backend.build_cmd(**kwargs)
        with mock.patch("agy_task.backends.codex._locate_codex_cmd", return_value=["codex"]):
            explicit_none = backend.build_cmd(**kwargs, profile=None)
        self.assertEqual(legacy, explicit_none)
        self.assertEqual(legacy[:2], ["codex", "exec"])
        self.assertNotIn("-p", legacy)
        for cid in (None, "thread-123"):
            kwargs["current_cid"] = cid
            with mock.patch("agy_task.backends.codex._locate_codex_cmd", return_value=["codex"]):
                command = backend.build_cmd(**kwargs, profile="synthetic-p3")
            self.assertEqual(command[:4], ["codex", "-p", "synthetic-p3", "exec"])
            if cid is None:
                self.assertEqual(command[4:], legacy[2:])
            else:  # `codex exec resume` rejects -s / -C / --add-dir
                self.assertEqual(command[4:6], ["resume", "thread-123"])
                self.assertIn('sandbox_mode="workspace-write"', command)
                self.assertFalse({"-s", "-C", "--add-dir"} & set(command))

    @slow
    def test_profile_spawn_and_resume_keep_recorded_profile(self):
        from test_codex_backend import create_fake_codex_script

        self.fake_codex = create_fake_codex_script(self.temp_dir / "fake_codex.py")
        self.record_file = self.temp_dir / "record.jsonl"
        profile = "synthetic-p3"
        env = {"CODEX_BIN": f"{sys.executable} {self.fake_codex.resolve()}",
               "FAKE_CODEX_RECORD": str(self.record_file), "FAKE_CODEX_MODE": "success",
               "AGY_TASK_ACCOUNT_SETTLE": "0"}
        parser = cli.build_parser()
        args = parser.parse_args([
            "spawn", "--id", "profile-resume", "--brief", str(self.brief_file),
            "--cwd", str(self.workspace_dir), "--why", "profile test",
            "--runs-dir", str(self.runs_dir), "--agent", "codex", "--group", "smoke",
            "--title", "profile test", "--foreground",
        ])
        with mock.patch.dict(os.environ, env), \
             mock.patch("agy_task.concurrency.get_agent_limits",
                        return_value={"profiles": [profile], "max_per_profile": 2}):
            with self.assertRaises(SystemExit) as ctx:
                spawn.cmd_spawn(args)
            self.assertEqual(ctx.exception.code, 0)
        resume = parser.parse_args([
            "resume", "--id", "profile-resume", "--brief", "continue",
            "--why", "profile reuse", "--runs-dir", str(self.runs_dir),
            "--foreground",
        ])
        with mock.patch.dict(os.environ, env), \
             mock.patch("agy_task.concurrency.check_spawn_concurrency", side_effect=AssertionError("must reuse profile")):
            with self.assertRaises(SystemExit) as ctx:
                spawn.cmd_resume(resume)
            self.assertEqual(ctx.exception.code, 0)
        records = [json.loads(line)["args"] for line in self.record_file.read_text(encoding="utf-8").splitlines()]
        self.assertEqual(len(records), 2)
        for command in records:
            self.assertEqual(command[:3], ["-p", profile, "exec"])
        self.assertEqual(records[1][3:5], ["resume", "thread-codex-abc-123"])
        data = json.loads((self.runs_dir / args.id / "run.json").read_text(encoding="utf-8"))
        self.assertEqual(data["profile"], profile)
        self.assertEqual(data["account"], profile)

    @slow
    def test_read_only_groups_leave_dirty_files_uncommitted(self):
        backend = runner.get_backend("codex")
        subprocess.run(["git", "init", str(self.workspace_dir)], check=True, capture_output=True)
        dirty = self.workspace_dir / "someone-elses.txt"
        dirty.write_text("uncommitted work", encoding="utf-8")
        run_dir = self.runs_dir / "read-only"
        turn_dir = run_dir / "turns" / "001"
        turn_dir.mkdir(parents=True)
        before = subprocess.run(["git", "status", "--porcelain"], cwd=self.workspace_dir,
                                check=True, capture_output=True, text=True).stdout
        for group in ("review", "roundtable", "investigation"):
            with self.subTest(group=group):
                (run_dir / "run.json").write_text(json.dumps({
                    "group": group, "worktree": str(self.workspace_dir), "branch": "worker",
                }), encoding="utf-8")
                # Exercise group protection even when the checkout looks like a linked worktree.
                with mock.patch("pathlib.Path.is_file", return_value=group != "smoke"), \
                     mock.patch("agy_task.backends.codex.subprocess.run") as git:
                    backend.post_turn(self.workspace_dir, run_dir, turn_dir, {}, "read-only", None)
                    git.assert_not_called()
                after = subprocess.run(["git", "status", "--porcelain"], cwd=self.workspace_dir,
                                       check=True, capture_output=True, text=True).stdout
                self.assertEqual(before, after)
                self.assertEqual(dirty.read_text(encoding="utf-8"), "uncommitted work")

    def test_spawn_refuses_unknown_agent(self):
        parser = cli.build_parser()
        args = parser.parse_args([
            "spawn", "--id", "run-1", "--brief", str(self.brief_file),
            "--cwd", str(self.temp_dir), "--why", "testing",
            "--runs-dir", str(self.runs_dir), "--agent", "nonexistent",
        ])
        with mock.patch("sys.stderr.write") as mock_err:
            with self.assertRaises(SystemExit) as ctx:
                spawn.cmd_spawn(args)
            self.assertEqual(ctx.exception.code, 2)
            mock_err.assert_called()

    def test_codex_profile_spawn_selects_fourth_and_refuses_when_full(self):
        profiles = [f"synthetic-p{i}" for i in range(1, 5)]
        parser = cli.build_parser()
        args = parser.parse_args([
            "spawn", "--id", "profile-worker", "--brief", str(self.brief_file),
            "--cwd", str(self.temp_dir), "--why", "profile balancing",
            "--runs-dir", str(self.runs_dir), "--agent", "codex", "--group", "smoke",
            "--title", "profile worker", "--foreground",
        ])

        def add_run(profile, i):
            run_dir = self.runs_dir / f"{profile}-{i}"
            run_dir.mkdir()
            (run_dir / "run.json").write_text(json.dumps({
                "agent": "codex", "profile": profile, "latest_status": "RUNNING",
            }), encoding="utf-8")

        for profile, count in zip(profiles, (2, 2, 1, 0)):
            for i in range(count):
                add_run(profile, i)
        with mock.patch("agy_task.concurrency.get_agent_limits",
                        return_value={"max_parallel": 10, "profiles": profiles, "max_per_profile": 2}), \
             mock.patch("agy_task.concurrency.check_and_mark_interrupted", return_value=False), \
             mock.patch("agy_task.spawn.run_headless_agy", return_value=0) as run:
            with self.assertRaises(SystemExit) as ctx:
                spawn.cmd_spawn(args)
            self.assertEqual(ctx.exception.code, 0)
            self.assertEqual(run.call_args.kwargs["profile"], profiles[3])
            data = json.loads((self.runs_dir / args.id / "run.json").read_text(encoding="utf-8"))
            self.assertEqual(data["profile"], profiles[3])

            add_run(profiles[2], 1)
            for i in range(2):
                add_run(profiles[3], i)
            run.reset_mock()
            args.id = "refused-worker"
            with mock.patch("sys.stderr.write"), self.assertRaises(SystemExit) as ctx:
                spawn.cmd_spawn(args)
            self.assertEqual(ctx.exception.code, 2)
            run.assert_not_called()
            self.assertFalse((self.runs_dir / args.id).exists())

    def test_spawn_refuses_unknown_model(self):
        parser = cli.build_parser()
        args = parser.parse_args([
            "spawn", "--id", "run-1", "--brief", str(self.brief_file),
            "--cwd", str(self.temp_dir), "--why", "testing",
            "--runs-dir", str(self.runs_dir), "--agent", "agy", "--model", "bad-model",
        ])
        with mock.patch("sys.stderr.write") as mock_err:
            with self.assertRaises(SystemExit) as ctx:
                spawn.cmd_spawn(args)
            self.assertEqual(ctx.exception.code, 2)
            mock_err.assert_called()

    def test_spawn_records_agent_and_model_in_run_json(self):
        config = synthetic_config(self.temp_dir)
        parser = cli.build_parser()
        args = parser.parse_args([
            "spawn", "--id", "run-codex-1", "--brief", str(self.brief_file),
            "--cwd", str(self.temp_dir), "--why", "testing codex",
            "--runs-dir", str(self.runs_dir), "--agent", "codex", "--group", "smoke",
            "--title", "agent model", "--foreground",
        ])
        with mock.patch.dict(os.environ, {"AGY_TASK_AGENTS_CONFIG": str(config)}), \
             mock.patch("agy_task.spawn.run_headless_agy", return_value=0):
            with self.assertRaises(SystemExit) as ctx:
                spawn.cmd_spawn(args)
            self.assertEqual(ctx.exception.code, 0)

        run_json = self.runs_dir / "run-codex-1" / "run.json"
        self.assertTrue(run_json.exists())
        data = json.loads(run_json.read_text(encoding="utf-8"))
        self.assertEqual(data.get("agent"), "codex")
        self.assertEqual(data.get("model"), "model-a")
        self.assertEqual(data.get("backend"), "codex")

    @mock.patch("agy_task.concurrency.get_agent_limits", new=lambda *a, **kw: {"max_parallel": 2})
    def test_spawn_enforces_max_parallel(self):
        # Codex max_parallel is 4. Create 4 running codex runs.
        for i in range(1, 5):
            r_dir = self.runs_dir / f"codex-run-{i}"
            r_dir.mkdir(parents=True)
            (r_dir / "run.json").write_text(json.dumps({
                "run_id": f"codex-run-{i}",
                "latest_status": "RUNNING",
                "agent": "codex",
            }))
            # mock not interrupted
        parser = cli.build_parser()
        args = parser.parse_args([
            "spawn", "--id", "codex-run-5", "--brief", str(self.brief_file),
            "--cwd", str(self.temp_dir), "--why", "fifth codex run",
            "--runs-dir", str(self.runs_dir), "--agent", "codex", "--group", "smoke",
            "--title", "parallel", "--foreground",
        ])
        with mock.patch("agy_task.run_folders.check_and_mark_interrupted", return_value=False):
            with mock.patch("sys.stderr.write") as mock_err:
                with self.assertRaises(SystemExit) as ctx:
                    spawn.cmd_spawn(args)
                self.assertIn(ctx.exception.code, (1, 2))
                err_text = "".join(call.args[0] for call in mock_err.call_args_list)
                self.assertIn("parallel", err_text.lower())

    def test_resume_reuses_run_agent_and_enforces_max_turns(self):
        # An explicit per-run limit is still supported for custom configurations.
        r_dir = self.runs_dir / "codex-run-1"
        r_dir.mkdir(parents=True)
        (r_dir / "run.json").write_text(json.dumps({
            "run_id": "codex-run-1",
            "latest_status": "SUCCESS",
            "agent": "codex",
            "model": "gpt-6.1-sol",
            "conversation_id": "thread-123",
            "turn_count": 3,
            "cwd": str(self.temp_dir),
        }))
        turns_dir = r_dir / "turns"
        for t in (1, 2, 3):
            (turns_dir / f"{t:03d}").mkdir(parents=True)

        parser = cli.build_parser()
        args = parser.parse_args([
            "resume", "--id", "codex-run-1", "--brief", "turn 4 brief",
            "--why", "continuing past limit",
            "--runs-dir", str(self.runs_dir), "--foreground",
        ])
        with mock.patch("agy_task.spawn.get_agent_limits", return_value={"max_turns": 3}), \
             mock.patch("sys.stderr.write") as mock_err:
            with self.assertRaises(SystemExit) as ctx:
                spawn.cmd_resume(args)
            self.assertIn(ctx.exception.code, (1, 2))
            err_text = "".join(call.args[0] for call in mock_err.call_args_list)
            self.assertIn("turn limit", err_text.lower())

        # The shipped policy permits the fourth turn; only the supervisor caps ticket repairs.
        with mock.patch("agy_task.spawn.run_headless_agy", return_value=0) as run:
            with self.assertRaises(SystemExit) as ctx:
                spawn.cmd_resume(args)
            self.assertEqual(ctx.exception.code, 0)
            self.assertEqual(run.call_args.kwargs["turn_num"], 4)
            self.assertEqual(run.call_args.kwargs["agent"], "codex")


class CodexProfileConcurrencyTest(unittest.TestCase):
    def setUp(self):
        patcher = mock.patch.dict(os.environ, {'CODEX_FAILOVER': '0'})
        patcher.start()
        self.addCleanup(patcher.stop)
    def test_profiles_pick_least_busy_and_refuse_full_pool(self):
        from agy_task.concurrency import check_spawn_concurrency

        profiles = [f"synthetic-p{i}" for i in range(1, 5)]
        with tempfile.TemporaryDirectory() as tmp:
            runs_dir = Path(tmp)

            def add_run(profile, index, agent="codex", status="RUNNING"):
                run_dir = runs_dir / f"{profile}-{index}-{agent}"
                run_dir.mkdir()
                (run_dir / "run.json").write_text(json.dumps({
                    "agent": agent, "profile": profile, "latest_status": status,
                }), encoding="utf-8")

            with mock.patch("agy_task.concurrency.get_agent_limits",
                            return_value={"max_parallel": 10, "profiles": profiles, "max_per_profile": 2}), \
                 mock.patch("agy_task.concurrency.check_and_mark_interrupted", return_value=False):
                for p in profiles[:2]:
                    for i in range(2):
                        add_run(p, i)
                # Two full profiles select the third (stable tie order).
                self.assertEqual(check_spawn_concurrency("codex", runs_dir), (True, profiles[2]))
                add_run(profiles[2], 0)
                add_run(profiles[3], 0, agent="agy")
                add_run(profiles[3], 1, status="SUCCESS")
                self.assertEqual(check_spawn_concurrency("codex", runs_dir), (True, profiles[3]))
                add_run(profiles[2], 1)
                for i in (2, 3):
                    add_run(profiles[3], i)
                ok, message = check_spawn_concurrency("codex", runs_dir)
                self.assertFalse(ok)
                self.assertIn("per-profile limit", message)
                self.assertEqual(check_spawn_concurrency(
                    "codex", runs_dir, current_task_id=f"{profiles[3]}-3-codex",
                ), (True, profiles[3]))

    def test_no_profiles_retains_success_without_selection(self):
        from agy_task.concurrency import check_spawn_concurrency

        with tempfile.TemporaryDirectory() as tmp, \
             mock.patch("agy_task.concurrency.get_agent_limits",
                        return_value={"max_parallel": 2, "profiles": []}):
            self.assertEqual(check_spawn_concurrency("codex", Path(tmp)), (True, ""))


def add_agy_model(config, name, *, roles, review_class="strong", identity=None, tier="cheap"):
    models = config["agents"]["agy"]["models"]
    template = copy.deepcopy(models["model-a"])
    template.update({
        "role": f"synthetic {name}",
        "task_roles": list(roles),
        "review_class": review_class,
        "review_identity": identity,
        "account_tier": tier,
        "anonymous_tokens": [name],
    })
    models[name] = template
    strong = [f"agy/{key}" for key, info in models.items() if info.get("review_class") == "strong"]
    strong += [
        f"{tool}/{key}"
        for tool, info in config["agents"].items() if tool != "agy"
        for key, model in info.get("models", {}).items() if model.get("review_class") == "strong"
    ]
    config["roles"]["strong_models"] = strong


def low_risk_config(root, seats, *, replacement=None):
    def mutate(config):
        targets = []
        for name in seats:
            if name != "model-a":
                add_agy_model(config, name, roles=("reviewer", "roundtable", "investigation"),
                              identity=f"agy/{name}")
            targets.append(f"agy/{name}")
        config["roles"]["round1_reviewers_low"] = targets
        if replacement is not None:
            source, candidate = replacement
            config["roles"]["seat_fallbacks"] = {source: [candidate]}
            config["replacement_rules"] = {
                source: {candidate: {"allowed": True, "require_basis": False}},
            }
    return synthetic_config(root, mutate)


class AgentCliConfigTransformTest(unittest.TestCase):
    """Cross-entry checks: config changes alone move workers, seats and evidence."""

    def setUp(self):
        patcher = mock.patch.dict(os.environ, {"CODEX_FAILOVER": "0"})
        patcher.start()
        self.addCleanup(patcher.stop)
        self.temp_dir = Path(tempfile.mkdtemp(prefix="test_agent_cli_config_"))
        self.repo = self.temp_dir / "repo"
        self.repo.mkdir()
        self.runs_dir = self.temp_dir / "runs"
        self.runs_dir.mkdir()
        self.brief = self.temp_dir / "brief.md"
        self.brief.write_text(
            "## Goal\nConfig transform\n## Current state\nReady\n"
            "## Completion criteria\n- done\n## Validation\nbreadth: smallest\n",
            encoding="utf-8",
        )
        subprocess.run(["git", "init", "-b", "task/config", str(self.repo)], check=True, capture_output=True)
        subprocess.run(["git", "-C", str(self.repo), "config", "user.email", "t@example.com"],
                       check=True, capture_output=True)
        subprocess.run(["git", "-C", str(self.repo), "config", "user.name", "Test"],
                       check=True, capture_output=True)
        (self.repo / "README.md").write_text("hi\n", encoding="utf-8")
        subprocess.run(["git", "-C", str(self.repo), "add", "README.md"], check=True, capture_output=True)
        subprocess.run(["git", "-C", str(self.repo), "commit", "-m", "init"],
                       check=True, capture_output=True)
        self.head_sha = subprocess.run(
            ["git", "-C", str(self.repo), "rev-parse", "HEAD"],
            check=True, capture_output=True, text=True,
        ).stdout.strip()
        self.fake_env = write_fake_agy(self.temp_dir)

    def tearDown(self):
        shutil.rmtree(self.temp_dir, ignore_errors=True)

    def spawn(self, run_id, config, *, extra_env=None, **options):
        argv = [
            sys.executable, str(Path(__file__).resolve().parent.parent / "scripts" / "agy-task.py"),
            "spawn", "--id", run_id, "--brief", str(self.brief), "--cwd", str(self.repo),
            "--runs-dir", str(self.runs_dir), "--why", "config transform",
        ]
        for key, value in options.items():
            flag = "--" + key.replace("_", "-")
            if value is True:
                argv.append(flag)
            elif value is not None and value is not False:
                argv.extend([flag, str(value)])
        argv.append("--foreground")
        env = dict(os.environ)
        env.update({"AGY_TASK_AGENTS_CONFIG": str(config), **self.fake_env})
        if extra_env:
            env.update(extra_env)
        return subprocess.run(argv, capture_output=True, text=True, env=env)

    def resume(self, run_id, config, brief):
        argv = [sys.executable, str(Path(__file__).resolve().parent.parent / "scripts" / "agy-task.py"),
                "resume", "--id", run_id, "--brief", brief, "--why", "resume config",
                "--runs-dir", str(self.runs_dir), "--foreground"]
        env = dict(os.environ)
        env.update({"AGY_TASK_AGENTS_CONFIG": str(config), **self.fake_env})
        return subprocess.run(argv, capture_output=True, text=True, env=env)

    def run_json(self, run_id):
        return json.loads((self.runs_dir / run_id / "run.json").read_text(encoding="utf-8"))

    def record_lines(self):
        path = Path(self.fake_env["FAKE_AGY_RECORD"])
        return [json.loads(line) for line in path.read_text(encoding="utf-8").splitlines()] \
            if path.exists() else []

    def test_config_only_worker_swap_reaches_dispatch_and_brief(self):
        def mutate(config):
            add_agy_model(config, "model-z", roles=("worker", "worker_hard"), review_class="none")
            config["roles"]["worker"] = "agy/model-z"
            config["roles"]["worker_hard"] = "agy/model-z"

        config = synthetic_config(self.temp_dir, mutate)
        result = self.spawn("worker-swap", config, agent=None, ticket="owner/repo#7",
                            title="worker", no_guard=True, no_account_check=True)
        self.assertEqual(result.returncode, 0, result.stderr)
        data = self.run_json("worker-swap")
        self.assertEqual((data["agent"], data["model"], data["task_role"]), ("agy", "model-z", "worker"))
        dispatched = self.record_lines()[-1]
        self.assertEqual(dispatched[dispatched.index("--model") + 1], "model-z")

    def test_removing_last_strong_seat_is_refused_before_any_run(self):
        def mutate(config):
            for role in ("round1_reviewers", "round1_reviewers_medium",
                         "round1_reviewers_low", "round1_reviewers_structural"):
                config["roles"][role] = ["agy/model-c"]
            config["roles"]["round1_reviewers"] = ["agy/model-c"]
            config["roles"]["roundtable"] = ["agy/model-c"]
            config["roles"]["reviewer"] = "agy/model-c"

        from agy_task.agent_config import validate_agent_config

        config = synthetic_config(self.temp_dir, mutate)
        self.assertTrue(validate_agent_config(config))
        result = self.spawn(
            "weak-seat", config, group="review", ticket="owner/repo#1", title="审查",
            review="1/1", review_risk="low", agent="agy", model="model-c",
            no_guard=True, no_account_check=True,
        )
        self.assertEqual(result.returncode, 2)
        self.assertFalse((self.runs_dir / "weak-seat").exists())
        self.assertEqual(self.record_lines(), [])

    def test_cleared_worker_fallbacks_have_no_candidates(self):
        def mutate(config):
            config["roles"]["fallback_workers"] = []
            config["task_fallbacks"]["worker"] = []
            config["task_fallbacks"]["worker_hard"] = []

        from agy_task.model_policy import fallback_targets

        config = synthetic_config(self.temp_dir, mutate)
        loaded = json.loads(config.read_text(encoding="utf-8"))
        self.assertEqual(fallback_targets(loaded, "worker", "agy/model-c"), [])
        self.assertEqual(fallback_targets(loaded, "worker_hard", "agy/model-c"), [])

    def test_dual_role_target_uses_explicit_purpose_and_worker_chain_stays_put(self):
        def mutate(config):
            add_agy_model(config, "model-z", roles=("worker", "worker_hard", "pr_writer"),
                          review_class="none")
            config["roles"]["worker"] = "agy/model-z"
            config["roles"]["pr_writer"] = "agy/model-z"

        config = synthetic_config(self.temp_dir, mutate)
        docs = self.spawn(
            "docs-purpose", config, agent="agy", model="model-z", task_role="pr_writer",
            ticket="owner/repo#8", title="docs", no_guard=True, no_account_check=True,
        )
        self.assertEqual(docs.returncode, 0, docs.stderr)
        data = self.run_json("docs-purpose")
        self.assertEqual(data["task_role"], "pr_writer")
        brief = (self.runs_dir / "docs-purpose" / "turns" / "001" / "brief.md").read_text(encoding="utf-8")
        self.assertIn("## Summary for humans", brief)
        self.assertNotIn("## Reply contract", brief.split("## Summary for humans")[0])

        defaulted = self.spawn(
            "worker-priority", config, agent="agy", model="model-z",
            ticket="owner/repo#8", title="worker", no_guard=True, no_account_check=True,
        )
        self.assertEqual(defaulted.returncode, 0, defaulted.stderr)
        self.assertEqual(self.run_json("worker-priority")["task_role"], "worker")

    def test_low_risk_seats_share_activity_without_ids_and_pass_check_reviews(self):
        config = low_risk_config(self.temp_dir, ("model-a", "model-d"))
        first = self.spawn(
            "low-one", config, group="review", ticket="owner/repo#2", title="审查",
            review="1/2", review_risk="low", agent="agy", model="model-a",
            no_guard=True, no_account_check=True,
        )
        self.assertEqual(first.returncode, 0, first.stderr)
        second = self.spawn(
            "low-two", config, group="review", ticket="owner/repo#2", title="审查",
            review="2/2", agent="agy", model="model-d",
            no_guard=True, no_account_check=True,
        )
        self.assertEqual(second.returncode, 0, second.stderr)
        one, two = self.run_json("low-one"), self.run_json("low-two")
        self.assertEqual(one["review_activity_id"], two["review_activity_id"])
        self.assertEqual(one["review_config_fingerprint"], two["review_config_fingerprint"])
        self.assertEqual((one["review_snapshot"]["risk"], two["review_snapshot"]["risk"]),
                         ("low", "low"))
        self.assertEqual((one["review_sequence"], two["review_sequence"]),
                         ({"k": 1, "m": 2}, {"k": 2, "m": 2}))
        self.assertNotEqual(one["conversation_id"], two["conversation_id"])
        from agy_task.ship_review_checks import check_reviews

        self.assertEqual(
            check_reviews(self.runs_dir, ["low-one", "low-two"], risk="low", commit_sha=self.head_sha),
            (True, ""),
        )

    def test_explicit_activity_and_swap_keep_snapshot_fingerprint_and_risk(self):
        config = low_risk_config(
            self.temp_dir, ("model-a", "model-d"),
            replacement=("agy/model-a", "agy/model-d"),
        )
        chief = self.spawn(
            "swap-chief", config, group="review", ticket="owner/repo#3", title="审查",
            review="1/2", review_risk="low", review_activity="act-fixed",
            agent="agy", model="model-a", extra_env={"FAKE_AGY_FORCE_ERROR": "1"},
            no_guard=True, no_account_check=True,
        )
        self.assertTrue((self.runs_dir / "swap-chief" / "run.json").exists(), chief.stderr)
        replaced = self.spawn(
            "swap-seat", config, group="review", ticket="owner/repo#3", title="审查",
            review="1/2", review_activity="act-fixed", replaces_seat="agy/model-a",
            agent="agy", model="model-d", no_guard=True, no_account_check=True,
        )
        self.assertEqual(replaced.returncode, 0, replaced.stderr)
        chief_data, replaced_data = self.run_json("swap-chief"), self.run_json("swap-seat")
        self.assertEqual(chief_data["review_activity_id"], "act-fixed")
        self.assertEqual(replaced_data["review_activity_id"], "act-fixed")
        self.assertEqual(chief_data["review_config_fingerprint"],
                         replaced_data["review_config_fingerprint"])
        self.assertEqual((chief_data["review_snapshot"]["risk"], replaced_data["review_snapshot"]["risk"]),
                         ("low", "low"))

    def test_resume_keeps_review_activity_and_fingerprint(self):
        config = low_risk_config(self.temp_dir, ("model-a", "model-d"))
        chief = self.spawn(
            "resume-chief", config, group="review", ticket="owner/repo#4", title="审查",
            review="1/2", review_risk="low", agent="agy", model="model-a",
            extra_env={"FAKE_AGY_FORCE_ERROR": "1"},
            no_guard=True, no_account_check=True,
        )
        self.assertTrue((self.runs_dir / "resume-chief" / "run.json").exists(), chief.stderr)
        before = self.run_json("resume-chief")
        result = self.resume(
            "resume-chief", config, "续审：上一轮的结论不算数，重看整单"
        )
        self.assertEqual(result.returncode, 0, result.stderr)
        after = self.run_json("resume-chief")
        self.assertEqual(after["review_activity_id"], before["review_activity_id"])
        self.assertEqual(after["review_config_fingerprint"], before["review_config_fingerprint"])
        self.assertEqual(after["review_snapshot"]["risk"], before["review_snapshot"]["risk"])
        self.assertEqual(after["review_sequence"], before["review_sequence"])
        self.assertEqual(after["conversation_id"], before["conversation_id"])
        self.assertEqual(after["task_role"], before["task_role"])
        self.assertEqual(after["latest_status"], "SUCCESS")

        peer = self.spawn(
            "resume-peer", config, group="review", ticket="owner/repo#4", title="审查",
            review="2/2", review_risk="low", agent="agy", model="model-d",
            no_guard=True, no_account_check=True,
        )
        self.assertEqual(peer.returncode, 0, peer.stderr)
        peer_data = self.run_json("resume-peer")
        self.assertEqual(peer_data["review_activity_id"], after["review_activity_id"])
        self.assertEqual(peer_data["review_config_fingerprint"], after["review_config_fingerprint"])
        self.assertEqual(peer_data["review_sequence"], {"k": 2, "m": 2})
        from agy_task.ship_review_checks import check_reviews

        self.assertEqual(
            check_reviews(self.runs_dir, ["resume-chief", "resume-peer"],
                          risk="low", commit_sha=self.head_sha),
            (True, ""),
        )

    def test_two_activities_for_one_ticket_make_later_seat_ambiguous_before_dispatch(self):
        config = low_risk_config(self.temp_dir, ("model-a", "model-d"))
        for activity in ("act-a", "act-b"):
            created = self.spawn(
                f"chief-{activity}", config, group="review", ticket="owner/repo#5", title="审查",
                review="1/2", review_risk="low", review_activity=activity,
                agent="agy", model="model-a", no_guard=True, no_account_check=True,
            )
            self.assertEqual(created.returncode, 0, created.stderr)
        before = len(self.record_lines())
        ambiguous = self.spawn(
            "later-seat", config, group="review", ticket="owner/repo#5", title="审查",
            review="2/2", review_risk="low", agent="agy", model="model-d",
            no_guard=True, no_account_check=True,
        )
        self.assertEqual(ambiguous.returncode, 2)
        self.assertFalse((self.runs_dir / "later-seat" / "run.json").exists())
        self.assertEqual(len(self.record_lines()), before)

    def test_added_low_seat_requires_latest_pass_from_all_configured_seats(self):
        config = low_risk_config(self.temp_dir, ("model-a", "model-d", "model-e"))
        for index, model in enumerate(("model-a", "model-d"), 1):
            created = self.spawn(
                f"add-seat-{index}", config, group="review", ticket="owner/repo#6", title="审查",
                review=f"{index}/3", review_risk="low", agent="agy", model=model,
                no_guard=True, no_account_check=True,
            )
            self.assertEqual(created.returncode, 0, created.stderr)
        from agy_task.ship_review_checks import check_reviews

        ok, message = check_reviews(
            self.runs_dir, ["add-seat-1", "add-seat-2"], risk="low", commit_sha=self.head_sha,
        )
        self.assertFalse(ok)
        self.assertEqual(message.splitlines(), [
            "Refusal: Review requires latest 1 agy/model-a + 1 agy/model-d + 1 agy/model-e PASS",
            "  agy/model-e: needs 1 PASS on current HEAD (or reusable earlier PASS), has 0",
        ])
        third = self.spawn(
            "add-seat-3", config, group="review", ticket="owner/repo#6", title="审查",
            review="3/3", review_risk="low", agent="agy", model="model-e",
            no_guard=True, no_account_check=True,
        )
        self.assertEqual(third.returncode, 0, third.stderr)
        self.assertEqual(
            check_reviews(self.runs_dir, ["add-seat-1", "add-seat-2", "add-seat-3"],
                          risk="low", commit_sha=self.head_sha),
            (True, ""),
        )


if __name__ == "__main__":
    unittest.main()
