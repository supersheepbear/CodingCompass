"""ZCode backend protocol, terminal state, and resume tests; all mutable state lives in TEMP."""

import contextlib
import io
import itertools
import json
import os
from pathlib import Path
import sys
import tempfile
import unittest
from unittest import mock

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "scripts"))
sys.path.insert(0, str(Path(__file__).resolve().parent))

from agy_task import build_parser, cmd_resume, cmd_spawn
from agy_task.agent_stats import SUPPORTED_AGENTS, collect_runs
from agy_task.backends import get_backend
from agy_task.backends.zcode import cleanup_run_key_dir, state_dir_for
from agy_task.stream import StreamProcessor
from run_history.stream_steps import commands_and_errors, infer_tool_from_stream, parse_steps

try:
    from .test_zcode_sandbox import BWRAP_OK, ZCodeTestSupport
except ImportError:
    from test_zcode_sandbox import BWRAP_OK, ZCodeTestSupport

FIXTURES = Path(__file__).resolve().parent / "fixtures" / "zcode"
SPAWN_BRIEF = (
    "## Goal\ntest\n## Current state\ntest\n## Completion criteria\n- [ ] test\n"
    "## Validation\nbreadth: smallest\n"
)


def ro_bind_index(cmd: list[str], target: str) -> int:
    return next(
        i for i in range(len(cmd) - 2)
        if cmd[i] == "--ro-bind" and cmd[i + 1] == cmd[i + 2] == target
    )


class ZCodeBackendTest(ZCodeTestSupport, unittest.TestCase):
    def test_stream_protocol_fixture(self):
        backend = get_backend("zcode")
        proc = StreamProcessor("z1", self.runs, cwd=self.root, backend=backend)
        for line in (FIXTURES / "exp1.stream.jsonl").read_text(encoding="utf-8").splitlines():
            proc.feed_line(line)
        res = proc.finalize(0)
        self.assertEqual(res["status"], "SUCCESS")
        self.assertEqual(proc.conversation_id, "sess_d4371f2d-9777-4bf9-848b-93634bee295b")
        self.assertIn("你好，ZCode。", res["response"])
        self.assertEqual(res["usage"], {
            "input_tokens": 40218, "output_tokens": 249, "cached_input_tokens": 26496,
        })

    def test_runner_refuses_exit_zero_without_result(self):
        with mock.patch("agy_task.stream.read_last_assistant_message", return_value=None):
            rc, payload, _ = self._run("noresult-run", "NO_RESULT")
        self.assertEqual(rc, 1)
        self.assertEqual(payload["status"], "ERROR")
        self.assertIn("missing result", payload["error"])

    def test_runner_prompt_over_limit_keeps_brief(self):
        oversized = "中" * (96 * 1024 // 3 + 100) + "\nEND-BIG"
        rc, payload, _ = self._run("big-run", oversized)
        self.assertEqual(rc, 1)
        self.assertEqual(payload["status"], "ERROR")
        self.assertIn("exceeds 98304 bytes", payload["error_details"]["message"])
        brief = self.runs / "big-run" / "turns" / "001" / "brief.md"
        self.assertTrue(brief.is_file())
        self.assertIn("END-BIG", brief.read_text(encoding="utf-8"))
        self.assertFalse(self._key("big-run").exists())

    def test_runner_protocol_failures_and_receipt(self):
        cases = {
            "dup-result": ("DUP_RESULT", 1, "ERROR", None),
            "result-not-last": ("RESULT_NOT_LAST", 1, "ERROR", None),
            "session-mismatch": ("SESSION_MISMATCH", 1, "ERROR", None),
            "turn-failed": ("TURN_FAILED", 1, "ERROR", None),
            "turn-failed-no-session": ("TURN_FAILED_NO_SESSION", 1, "ERROR", None),
            "turn-failed-child": ("TURN_FAILED_CHILD", 0, "SUCCESS", None),
            "turn-completed-error": ("TURN_COMPLETED_ERROR", 1, "ERROR", None),
            "result-then-bad": ("RESULT_THEN_BAD", 1, "ERROR", None),
            "receipt-blocked": ("RECEIPT_BLOCKED", 6, "BLOCKED", None),
            "receipt-partial": ("RECEIPT_PARTIAL", 6, "BLOCKED", None),
        }
        with mock.patch("agy_task.stream.read_last_assistant_message", return_value=None):
            for run_id, (marker, rc_expected, status, _unused) in cases.items():
                with self.subTest(run_id=run_id):
                    rc, payload, commit = self._run(run_id, marker)
                    self.assertEqual(rc, rc_expected)
                    self.assertEqual(payload["status"], status)
                    commit.assert_called_once()


    @unittest.skipUnless(BWRAP_OK, "bubblewrap is unavailable")

    def test_protocol_exit_code_beats_receipt_and_session(self):
        with mock.patch("agy_task.stream.read_last_assistant_message", return_value=None):
            rc_ok, ok_payload, _ = self._run("exit-ok", "RECEIPT_PARTIAL")
            with mock.patch.dict(os.environ, {"ZCODE_FAKE_EXIT_CODE": "9"}):
                rc_bad, bad_payload, _ = self._run("exit-bad", "RECEIPT_PARTIAL")
        self.assertEqual(rc_ok, 6)
        self.assertEqual(ok_payload["status"], "BLOCKED")
        self.assertEqual(rc_bad, 1)
        self.assertEqual(bad_payload["status"], "ERROR")
        self.assertEqual(bad_payload["exit_code"], 9)
        self.assertIsNone(bad_payload["conversation_id"])
        saved = json.loads((self.runs / "exit-bad" / "run.json").read_text(encoding="utf-8"))
        self.assertIsNone(saved.get("conversation_id"))

    @unittest.skipUnless(BWRAP_OK, "bubblewrap is unavailable")

    def test_missing_or_partial_usage_does_not_crash_summary(self):
        expected = {
            "full": {"input": 10, "output": 2, "cache": 3},
            "partial": {"input": 10, "output": 2, "cache": 0},
            "none": {"input": 0, "output": 0, "cache": 0},
        }
        with mock.patch("agy_task.stream.read_last_assistant_message", return_value=None):
            for mode, tokens in expected.items():
                with self.subTest(mode=mode), \
                        mock.patch.dict(os.environ, {"ZCODE_FAKE_USAGE": mode}):
                    rc, payload, _ = self._run(f"usage-{mode}", "")
                    self.assertEqual(rc, 0, payload)
                    self.assertEqual(payload["status"], "SUCCESS")
                    summary = json.loads(
                        (self.runs / f"usage-{mode}" / "summary.json").read_text(encoding="utf-8")
                    )
                    self.assertEqual(summary["status"], "SUCCESS")
                    self.assertEqual(summary["tokens"], tokens)

    def test_reply_contract_does_not_override_protocol_error(self):
        with mock.patch.dict(os.environ, {"CODING_COMPASS_TEST": ""}), \
                mock.patch("agy_task.stream.read_last_assistant_message", return_value=None):
            for marker in ("NO_RESULT", "DUP_RESULT", "TURN_FAILED"):
                with self.subTest(marker=marker):
                    rc, payload, _ = self._run(
                        f"reply-{marker.lower()}", f"Reply contract:\nConclusion: completed\n{marker}",
                    )
                    self.assertEqual(rc, 1)
                    self.assertEqual(payload["status"], "ERROR")
                    self.assertEqual(payload["exit_code"], 0)
                    self.assertIn("zcode protocol", payload["error"])

    @unittest.skipUnless(BWRAP_OK, "bubblewrap is unavailable")

    def test_resume_reuses_session_and_data_dir(self):
        run_dir = self._write_run("resume-run")
        data = json.loads((run_dir / "run.json").read_text(encoding="utf-8"))
        data["conversation_id"] = "sess_zcode_test"
        data["cwd"] = str(self.root)
        (run_dir / "run.json").write_text(json.dumps(data), encoding="utf-8")
        with mock.patch("agy_task.stream.read_last_assistant_message", return_value=None):
            rc, payload, _ = self._run(
                "resume-run", "again", timeout_sec=20,
                resume_cid="sess_zcode_test", turn_num=2,
            )
        self.assertEqual(rc, 0)
        self.assertEqual(payload["conversation_id"], "sess_zcode_test")
        self.assertIn("resume=sess_zcode_test", payload["response"])
        self.assertFalse(self._key("resume-run").exists())
        self.assertTrue(state_dir_for(run_dir).is_dir())

    @unittest.skipUnless(BWRAP_OK, "bubblewrap is unavailable")

    def test_resume_session_mismatch_is_error(self):
        run_dir = self._write_run("resume-mismatch")
        data = json.loads((run_dir / "run.json").read_text(encoding="utf-8"))
        data.update({"conversation_id": "sess_requested", "cwd": str(self.root)})
        (run_dir / "run.json").write_text(json.dumps(data), encoding="utf-8")
        env = {"ZCODE_FAKE_SESSION": "sess_new"}
        with mock.patch.dict(os.environ, env), \
                mock.patch("agy_task.stream.read_last_assistant_message", return_value=None):
            rc, payload, _ = self._run(
                "resume-mismatch", "again", resume_cid="sess_requested", turn_num=2,
            )
        self.assertEqual(rc, 1, payload)
        self.assertEqual(payload["status"], "ERROR")
        self.assertIn("requested resume session", payload["error"])
        self.assertIsNone(payload["conversation_id"])
        saved = json.loads((run_dir / "run.json").read_text(encoding="utf-8"))
        self.assertEqual(saved["conversation_id"], "sess_requested")

    def test_resume_changed_cwd_is_refused_for_zcode(self):
        run_dir = self._write_run("resume-cwd")
        data = json.loads((run_dir / "run.json").read_text(encoding="utf-8"))
        data.update({
            "conversation_id": "sess_zcode_test",
            "cwd": str(self.root),
            "latest_status": "SUCCESS",
            "ticket_links": [],
        })
        (run_dir / "run.json").write_text(json.dumps(data), encoding="utf-8")
        (run_dir / "result.json").write_text(json.dumps({
            "status": "SUCCESS", "conversation_id": "sess_zcode_test",
        }), encoding="utf-8")
        existing = self.root.parent / "other-cwd"
        existing.mkdir()
        brief = self.root.parent / "brief.md"
        brief.write_text("## Goal\nContinue\n## Why\nT\n## Current state\nR\n"
                         "## Completion criteria\n- x\n## Validation\nx\n", encoding="utf-8")
        for other in (existing, self.root.parent / "missing-cwd"):
            args = build_parser().parse_args([
                "resume", "--id", "resume-cwd", "--brief", str(brief), "--cwd", str(other),
                "--runs-dir", str(self.runs), "--why", "continue", "--no-account-check",
                "--foreground",
            ])
            stderr = io.StringIO()
            with contextlib.redirect_stderr(stderr), \
                    mock.patch("agy_task.spawn.run_headless_agy") as runner, \
                    self.assertRaises(SystemExit) as raised:
                cmd_resume(args)
            self.assertEqual(raised.exception.code, 2)
            self.assertIn("zcode resume must use the original cwd", stderr.getvalue())
            runner.assert_not_called()

    def test_reject_resume_cwd_ignores_non_zcode(self):
        from agy_task.backends.zcode import reject_resume_cwd

        other = self.root.parent / "other-cwd"
        other.mkdir(exist_ok=True)
        reject_resume_cwd({"agent": "opencode", "cwd": str(self.root)}, other)

    def _spawn_args(self, task_id, *read_dirs):
        brief = self.root.parent / "readdir-brief.md"
        if not brief.is_file():
            brief.write_text(SPAWN_BRIEF, encoding="utf-8")
        argv = [
            "spawn", "--id", task_id, "--brief", str(brief), "--cwd", str(self.root),
            "--why", "test read dir", "--runs-dir", str(self.runs),
            "--agent", "zcode", "--model", "ds-flash-eco", "--group", "smoke",
            "--task-role", "smoke", "--no-account-check", "--foreground",
        ]
        for directory in read_dirs:
            argv.extend(["--read-dir", directory])
        return build_parser().parse_args(argv)

    def test_read_dir_is_ro_bound_after_home_and_on_resume(self):
        home = self.root.parent / "home"
        extra = home / "notes"
        extra.mkdir(parents=True)
        outside = self.root.parent / "other-read"
        outside.mkdir()
        run_dir = self._write_run("readdir-run")
        data = json.loads((run_dir / "run.json").read_text(encoding="utf-8"))
        data["read_dirs"] = [str(extra), str(outside)]
        (run_dir / "run.json").write_text(json.dumps(data), encoding="utf-8")
        backend = get_backend("zcode")
        with mock.patch.dict(os.environ, {"HOME": str(home)}):
            cmd = backend.build_cmd(
                "read", None, None, None, "ds-flash-eco", "high", self.root, run_dir, run_dir,
            )
            resume_cmd = backend.build_cmd(
                "again", "sess_zcode_test", None, None, "ds-flash-eco", "high",
                self.root, run_dir, run_dir,
            )
        cleanup_run_key_dir("readdir-run", self.runs)
        for built in (cmd, resume_cmd):
            home_index = next(
                i for i in range(len(built) - 1)
                if built[i] == "--tmpfs" and built[i + 1] == str(home.resolve())
            )
            self.assertGreater(ro_bind_index(built, str(extra.resolve())), home_index)
            self.assertGreater(ro_bind_index(built, str(outside.resolve())), home_index)
        self.assertEqual(resume_cmd[resume_cmd.index("--resume") + 1], "sess_zcode_test")

    @unittest.skipUnless(BWRAP_OK, "bubblewrap is unavailable")
    def test_read_dir_is_readable_and_not_writable_in_sandbox(self):
        home = self.root.parent / "home-sandbox"
        extra = home / "notes"
        hidden = home / "hidden"
        extra.mkdir(parents=True)
        hidden.mkdir()
        note = extra / "note.txt"
        note.write_text("visible", encoding="utf-8")
        secret = hidden / "secret.txt"
        secret.write_text("secret", encoding="utf-8")
        link = home / "linked"
        link.symlink_to(extra, target_is_directory=True)
        run_dir = self._write_run("readdir-sandbox")
        data = json.loads((run_dir / "run.json").read_text(encoding="utf-8"))
        data["read_dirs"] = [str(link)]
        (run_dir / "run.json").write_text(json.dumps(data), encoding="utf-8")
        backend = get_backend("zcode")
        with mock.patch.dict(os.environ, {"HOME": str(home)}):
            cmd = backend.build_cmd(
                "read", None, None, None, "ds-flash-eco", "high", self.root, run_dir, run_dir,
            )
        cleanup_run_key_dir("readdir-sandbox", self.runs)
        index = next(
            i for i in range(len(cmd) - 2)
            if cmd[i] == "--ro-bind"
            and cmd[i + 1] == str(extra.resolve())
            and cmd[i + 2] == str(link)
        )
        self.assertEqual(cmd[index + 2], str(link))
        self.assertNotEqual(cmd[index + 2], str(extra.resolve()))
        env = {"HOME": str(home), "ZCODE_FAKE_READ_DIR": str(link / "note.txt"),
               "ZCODE_FAKE_HIDDEN_DIR": str(secret)}
        with mock.patch.dict(os.environ, env), \
                mock.patch("agy_task.stream.read_last_assistant_message", return_value=None):
            rc, payload, _ = self._run("readdir-sandbox", "READ_PATHS")
        self.assertEqual(rc, 0, payload)
        self.assertIn("readdir=read:visible", payload["response"])
        self.assertIn("hidden=blocked", payload["response"])
        self.assertIn("readdir-write=blocked", payload["response"])
        self.assertEqual(note.read_text(encoding="utf-8"), "visible")

    @unittest.skipUnless(BWRAP_OK, "bubblewrap is unavailable")
    def test_read_dir_parent_allows_other_files_and_temp_stays_writable(self):
        parent = self.root.parent
        note = parent / "outer-note.txt"
        note.write_text("outer", encoding="utf-8")
        run_dir = self._write_run("readdir-parent")
        data = json.loads((run_dir / "run.json").read_text(encoding="utf-8"))
        data["read_dirs"] = [str(parent)]
        (run_dir / "run.json").write_text(json.dumps(data), encoding="utf-8")
        env = {"ZCODE_FAKE_READ_DIR": str(note),
               "ZCODE_FAKE_HIDDEN_DIR": str(parent / "missing-hidden")}
        with tempfile.TemporaryDirectory() as xdg_name, \
                mock.patch.dict(os.environ, {**env, "XDG_RUNTIME_DIR": xdg_name}), \
                mock.patch("agy_task.stream.read_last_assistant_message", return_value=None):
            backend = get_backend("zcode")
            cmd = backend.build_cmd(
                "read", None, None, None, "ds-flash-eco", "high", self.root, run_dir, run_dir,
            )
            read_index = ro_bind_index(cmd, str(parent.resolve()))
            temp_index = next(
                i for i in range(len(cmd) - 2)
                if cmd[i] == "--bind" and cmd[i + 1] == cmd[i + 2] == str(self.temp_dir.resolve())
            )
            self.assertGreater(temp_index, read_index)
            rc, payload, _ = self._run("readdir-parent", "READ_PATHS WRITE_TEMP")
        self.assertEqual(rc, 0, payload)
        self.assertIn("readdir=read:outer", payload["response"])
        self.assertIn("temp=ok", payload["response"])
        self.assertIn("readdir-write=blocked", payload["response"])

    def test_spawn_refuses_unsafe_read_dirs(self):
        key_root = Path(os.environ["XDG_RUNTIME_DIR"]) / "compass-zcode"
        inner = key_root / "inner"
        inner.mkdir(parents=True)
        cases = {
            "home": (str(Path.home()), "must not be HOME"),
            "root": ("/", "must not be HOME"),
            "key-root": (str(key_root), "ZCode key root"),
            "key-inside": (str(inner), "ZCode key root"),
            "key-ancestor": (str(self.runtime), "ZCode key root"),
            "missing": (str(self.root.parent / "missing-read-dir"), "not an existing directory"),
        }
        for label, (value, reason) in cases.items():
            args = self._spawn_args(f"readdir-refuse-{label}", value)
            with self.subTest(label=label), contextlib.redirect_stderr(io.StringIO()) as err:
                with self.assertRaises(SystemExit) as raised:
                    cmd_spawn(args)
                self.assertEqual(raised.exception.code, 2)
                self.assertIn(reason, err.getvalue())

    def test_spawn_stores_read_dir_for_resume(self):
        home = self.root.parent / "home-store"
        extra = home / "notes"
        extra.mkdir(parents=True)
        link = home / "notes-link"
        link.symlink_to(extra, target_is_directory=True)
        temp = self.root.parent / "temp-store"
        temp.mkdir()
        args = self._spawn_args("readdir-store", str(link))
        env = {"HOME": str(home), "TMPDIR": str(temp)}
        with mock.patch.dict(os.environ, env), \
                mock.patch("agy_task.spawn.run_headless_agy", return_value=0) as worker, \
                mock.patch("agy_task.concurrency.check_spawn_concurrency", return_value=(True, None)):
            with self.assertRaises(SystemExit) as raised:
                cmd_spawn(args)
        self.assertEqual(raised.exception.code, 0)
        self.assertTrue(worker.called)
        data = json.loads((self.runs / "readdir-store" / "run.json").read_text(encoding="utf-8"))
        self.assertEqual(data["read_dirs"], [str(link)])
        self.assertNotEqual(data["read_dirs"][0], str(extra.resolve()))

    def test_read_dir_only_warns_for_non_zcode(self):
        from argparse import Namespace

        from agy_task.spawn_metadata import build_spawn_metadata

        args = Namespace(read_dirs=["/tmp/ignored-read-dir"])
        with contextlib.redirect_stderr(io.StringIO()) as err:
            data = build_spawn_metadata(
                args, "## Goal\nWork\n", {},
                run_group="smoke", run_title="read dir", spec_data=None,
                agent_name="opencode", model_name="m", profile=None,
            )
        self.assertIn("--read-dir only applies to zcode", err.getvalue())
        self.assertNotIn("read_dirs", data)

    def test_install_docs_put_node_before_npm_and_link_current(self):
        manual = (
            Path(__file__).resolve().parent.parent
            / "references" / "manual" / "tools-sessions.md"
        ).read_text(encoding="utf-8")
        before_npm = manual.split("npm install -g pnpm", 1)[0]
        self.assertIn('PATH="$BUILD/node/bin:$PATH"', before_npm)
        self.assertIn('ln -sfn "$(basename "$VER")" "$(dirname "$VER")/current"', manual)
        self.assertIn("resume always reuses the saved `run.json.temp_dir`", manual)

    def test_run_history_detects_zcode_before_codex(self):
        from run_history.stream_steps import infer_tool_from_stream

        self.assertEqual(infer_tool_from_stream(FIXTURES / "exp1.stream.jsonl"), "zcode")
        codex = self.root.parent / "codex-stream.ndjson"
        codex.write_text(
            json.dumps({"type": "thread.started", "thread_id": "abc"}) + "\n"
            + json.dumps({"type": "turn.started"}) + "\n",
            encoding="utf-8",
        )
        self.assertEqual(infer_tool_from_stream(codex), "codex")
        self.assertEqual(infer_tool_from_stream(FIXTURES / "resume.stream.jsonl"), "zcode")
        steps = StreamProcessor("hist", self.runs, cwd=self.root, backend=get_backend("zcode"))
        for line in (FIXTURES / "resume.stream.jsonl").read_text(encoding="utf-8").splitlines():
            steps.feed_line(line)
        self.assertEqual(steps.finalize(0)["status"], "SUCCESS")


class ZCodeProgressTest(unittest.TestCase):
    def test_recording_parses_steps_and_commands(self):
        stream = FIXTURES / "exp1.stream.jsonl"
        steps = parse_steps(stream, tool="zcode")
        self.assertEqual([s["tool_name"] for s in steps], ["Write", "Bash"])
        self.assertEqual(steps[1]["args"], "cat hello.txt")
        self.assertEqual(steps[1]["state"], "DONE")
        commands, errors = commands_and_errors(stream, tool="zcode")
        self.assertEqual(len(commands), 1)
        self.assertIn("cat hello.txt", commands[0])
        self.assertIn("你好，ZCode。", commands[0])
        self.assertEqual(errors, [])

    def test_infer_routes_to_zcode_without_tool_arg(self):
        stream = FIXTURES / "exp1.stream.jsonl"
        self.assertEqual(infer_tool_from_stream(stream), "zcode")
        self.assertEqual(parse_steps(stream), parse_steps(stream, tool="zcode"))

    def test_failed_tool_and_turn_errors_are_reported(self):
        with tempfile.TemporaryDirectory() as tmp:
            stream = Path(tmp) / "stream.jsonl"
            events = [
                {
                    "type": "model.streaming",
                    "sessionId": "sess_err",
                    "payload": {
                        "kind": "tool_call",
                        "toolCallId": "call_err",
                        "toolName": "Bash",
                        "input": {"command": "false"},
                    },
                },
                {
                    "type": "tool.updated",
                    "sessionId": "sess_err",
                    "payload": {
                        "kind": "result",
                        "toolCallId": "call_err",
                        "result": {
                            "success": False,
                            "error": "exit status 1",
                            "content": "failed",
                        },
                        "duration": 12,
                    },
                },
                {
                    "type": "turn.failed",
                    "sessionId": "sess_err",
                    "payload": {"error": "boom"},
                },
            ]
            stream.write_text("\n".join(json.dumps(e) for e in events) + "\n", encoding="utf-8")
            steps = parse_steps(stream, tool="zcode")
            self.assertEqual(len(steps), 1)
            self.assertEqual(steps[0]["state"], "FAILED")
            self.assertEqual(steps[0]["error"], "exit status 1")
            self.assertAlmostEqual(steps[0]["duration"], 0.012)
            commands, errors = commands_and_errors(stream, tool="zcode")
            self.assertEqual(commands, ["false || failed\nerror: exit status 1"])
            self.assertEqual(errors, ["exit status 1", "boom"])

    def test_error_event_order_keeps_failed_and_reports_error(self):
        message = "String to replace not found in file."
        cid = "call_order"
        events = {
            "scheduled": {
                "type": "tool.updated",
                "payload": {
                    "kind": "scheduled",
                    "toolCallId": cid,
                    "toolName": "Edit",
                    "input": {"file_path": "/w/a.py", "old_string": "x"},
                },
            },
            "started": {
                "type": "tool.updated",
                "payload": {"kind": "started", "toolCallId": cid, "toolName": "Edit"},
            },
            "error": {
                "type": "tool.updated",
                "payload": {
                    "kind": "error",
                    "toolCallId": cid,
                    "error": {"type": "ToolExecutionError", "message": message},
                },
            },
            "result": {
                "type": "tool.updated",
                "payload": {
                    "kind": "result",
                    "toolCallId": cid,
                    "result": {"success": True, "content": "ok"},
                    "duration": 5,
                },
            },
            "committed": {
                "type": "session.updated",
                "payload": {
                    "toolCallId": cid,
                    "toolName": "Edit",
                    "status": "tool_result_committed",
                    "input": {"file_path": "/w/a.py"},
                },
            },
        }
        no_error = [item for item in events.items() if item[0] != "error"]
        cases = list(itertools.permutations(events.items())) + list(
            itertools.permutations(no_error)
        )
        with tempfile.TemporaryDirectory() as tmp:
            stream = Path(tmp) / "stream.jsonl"
            for case in cases:
                names = [name for name, _ in case]
                with self.subTest(order=names):
                    stream.write_text(
                        "\n".join(json.dumps(ev) for _, ev in case) + "\n",
                        encoding="utf-8",
                    )
                    steps = parse_steps(stream, tool="zcode")
                    self.assertEqual(len(steps), 1)
                    reported = "error" in names
                    self.assertEqual(steps[0]["state"], "FAILED" if reported else "DONE")
                    _, errors = commands_and_errors(stream, tool="zcode")
                    self.assertEqual(errors, [message] if reported else [])

    def test_agent_stats_accepts_zcode_run(self):
        self.assertIn("zcode", SUPPORTED_AGENTS)
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            turn = root / "runs" / "zcode-run" / "turns" / "001"
            turn.mkdir(parents=True)
            (root / "runs" / "zcode-run" / "run.json").write_text(
                json.dumps({
                    "run_id": "zcode-run",
                    "agent": "zcode",
                    "model": "ds-flash-eco",
                    "created_at": "2026-12-08T09:00:00+00:00",
                    "latest_status": "SUCCESS",
                }),
                encoding="utf-8",
            )
            (turn / "result.json").write_text(
                json.dumps({
                    "status": "SUCCESS",
                    "exit_code": 0,
                    "duration": 10.0,
                    "started_at": "2026-12-08T09:00:00+00:00",
                    "ended_at": "2026-12-08T09:00:10+00:00",
                    "usage": {
                        "input_tokens": 100,
                        "output_tokens": 20,
                        "cached_input_tokens": 40,
                    },
                }),
                encoding="utf-8",
            )
            (turn / "stream.ndjson").write_text(
                json.dumps({
                    "type": "result",
                    "sessionId": "sess_z",
                    "usage": {"modelRequestCount": 3, "inputTokens": 100},
                }) + "\n",
                encoding="utf-8",
            )
            codex_dir, cc_dir = root / "codex", root / "commandcode"
            codex_dir.mkdir()
            cc_dir.mkdir()
            runs = collect_runs(
                since="all", agent="zcode", runs_dir=root / "runs",
                codex_dir=codex_dir, commandcode_dir=cc_dir,
            )
            self.assertEqual(len(runs), 1)
            rec = runs[0]
            self.assertEqual(rec["agent"], "zcode")
            self.assertEqual(rec["duration_seconds"], 10.0)
            self.assertEqual(rec["request_count"], 3)
            self.assertEqual(
                (rec["input_tokens"], rec["output_tokens"], rec["cached_tokens"]),
                (100, 20, 40),
            )


if __name__ == "__main__":
    unittest.main()
