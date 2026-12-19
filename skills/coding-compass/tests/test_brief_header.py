from argparse import Namespace
import json
import os
import shutil
import subprocess
os.environ["CODING_COMPASS_TEST"] = "1"  # never touch the real aswap login
import sys
import tempfile
import unittest
from pathlib import Path

SCRIPTS_DIR = Path(__file__).resolve().parent.parent / "scripts"
if str(SCRIPTS_DIR) not in sys.path:
    sys.path.insert(0, str(SCRIPTS_DIR))

import importlib.util
spec = importlib.util.spec_from_file_location("agy_task", SCRIPTS_DIR / "agy-task.py")
agy_task = importlib.util.module_from_spec(spec)
spec.loader.exec_module(agy_task)

AGY_TASK_PY = SCRIPTS_DIR / "agy-task.py"
DEFAULT_TEMPLATE_PATH = Path(__file__).resolve().parent.parent / "references" / "worker-brief-header.md"

from agy_task.briefs import get_reply_contract
from agy_task.resume_brief import build_resume_brief
from helpers_aswap import enable_aswap_config

try:
    from .helpers import spawn_cmd, slow
except ImportError:
    from helpers import spawn_cmd, slow


class TestBriefHeaderTemplate(unittest.TestCase):
    def setUp(self):
        self.temp_dir = Path(tempfile.mkdtemp(prefix="test_brief_header_"))
        self.runs_dir = self.temp_dir / "runs"
        self.runs_dir.mkdir(parents=True, exist_ok=True)
        self.workspace = self.temp_dir / "workspace"
        self.workspace.mkdir(parents=True, exist_ok=True)

        self.fake_agy = self.temp_dir / "fake_agy.py"
        self.fake_agy.write_text(
            '''import sys
import json

args = sys.argv[1:]
conv_id = "conv-fake-header-1"
for i, arg in enumerate(args):
    if arg == "--conversation" and i + 1 < len(args):
        conv_id = args[i + 1]

prompt = ""
if "-p" in args:
    p_idx = args.index("-p")
    if p_idx + 1 < len(args):
        prompt = args[p_idx + 1]

print(json.dumps({"event": "init", "conversation_id": conv_id}))
print(json.dumps({
    "event": "result",
    "result": {
        "conversation_id": conv_id,
        "status": "SUCCESS",
        "response": f"Reply to prompt of len {len(prompt)}",
        "duration_seconds": 0.1,
        "num_turns": 1,
        "usage": {"total_tokens": 5}
    }
}))
sys.exit(0)
''',
            encoding="utf-8",
        )

        self.orig_env = os.environ.copy()
        os.environ["AGY_BIN"] = str(self.fake_agy)

    def tearDown(self):
        os.environ.clear()
        os.environ.update(self.orig_env)
        shutil.rmtree(self.temp_dir, ignore_errors=True)

    def test_default_template_exists_and_has_required_placeholders(self):
        """The default template must exist at references/worker-brief-header.md and contain all placeholders."""
        self.assertTrue(
            DEFAULT_TEMPLATE_PATH.is_file(),
            f"Expected default template to exist at {DEFAULT_TEMPLATE_PATH}",
        )
        content = DEFAULT_TEMPLATE_PATH.read_text(encoding="utf-8")
        for placeholder in [
            "{worktree}",
            "{branch}",
        ]:
            self.assertIn(placeholder, content)

    def test_render_brief_header_substitution(self):
        """Helper renders {name} placeholders correctly."""
        template = "Worktree: {worktree}\nBranch: {branch}\nSpec: {spec}"
        vars_dict = {
            "worktree": "C:\\path\\to\\tree",
            "branch": "task/cv2-a",
            "spec": "#20",
        }
        rendered = agy_task.render_brief_header(template, vars_dict)
        self.assertEqual(
            rendered,
            "Worktree: C:\\path\\to\\tree\nBranch: task/cv2-a\nSpec: #20",
        )

    def test_default_header_examples_do_not_override_actual_brief_sections(self):
        from agy_task.briefs import validate_brief
        brief = (
            "## Goal\nWrite the report\n## Why\nAcceptance\n"
            "## Current state\nBase 8363469; code complete\n"
            "## Completion criteria\n- Report delivered\n## Validation\nbreadth: smallest\n"
        )

        delivered = agy_task.apply_brief_header(
            brief, str(DEFAULT_TEMPLATE_PATH), ["worktree=C:/temp/project", "branch=task/docs"],
        )

        self.assertNotIn("brief-examples:", delivered)
        self.assertNotIn("name: human-speak", delivered)
        self.assertEqual(validate_brief(delivered), [])

    def test_render_brief_header_literal_braces(self):
        """Helper treats {{ and }} as literal braces in output and does not treat them as variables."""
        template = "Format: {{escaped}}\nCode: if (x) {{ return; }}\nVar: {var}"
        rendered = agy_task.render_brief_header(template, {"var": "hello"})
        self.assertEqual(
            rendered,
            "Format: {escaped}\nCode: if (x) { return; }\nVar: hello",
        )

    def test_render_brief_header_missing_variables_error(self):
        """Missing variables raise an error listing all missing names."""
        template = "A: {missing_a}, B: {present_b}, C: {missing_c}"
        with self.assertRaises(ValueError) as ctx:
            agy_task.render_brief_header(template, {"present_b": "value_b"})
        msg = str(ctx.exception)
        self.assertIn("missing_a", msg)
        self.assertIn("missing_c", msg)

    @slow
    def test_spawn_with_brief_header_records_combined_text(self):
        """agy-task spawn --brief-header <file> --var name=val prepends filled header to brief.md."""
        header_file = self.workspace / "header.md"
        header_file.write_text("HEADER: worktree={worktree}, branch={branch}", encoding="utf-8")

        brief_file = self.workspace / "brief.md"
        brief_file.write_text(
            "BODY: Do the work.\n\n## Goal\nDo work\n## Current state\nReady\n## Completion criteria\n- Done\n## Validation\nbreadth: smallest\n",
            encoding="utf-8",
        )

        res = subprocess.run(
            spawn_cmd(
                id='worker-header-test',
                brief=brief_file,
                cwd=self.workspace,
                runs_dir=self.runs_dir,
                why='test spawn with brief header',
                group='smoke',
                brief_header=header_file,
                var=[f'worktree={self.workspace}', 'branch=task/cv2-a'],
            ),
            capture_output=True,
            text=True,
        )
        self.assertEqual(res.returncode, 0, f"spawn failed: {res.stderr}")

        recorded_brief = self.runs_dir / "worker-header-test" / "turns" / "001" / "brief.md"
        self.assertTrue(recorded_brief.exists())
        content = recorded_brief.read_text(encoding="utf-8")
        self.assertIn(f"HEADER: worktree={self.workspace}, branch=task/cv2-a", content)
        self.assertIn("BODY: Do the work.", content)

    @slow
    def test_spawn_missing_variable_exits_nonzero_and_lists_all_missing(self):
        """spawn exits non-zero before launching agy and lists every missing variable name."""
        header_file = self.workspace / "header.md"
        header_file.write_text("{alpha} and {beta} and {gamma}", encoding="utf-8")

        brief_file = self.workspace / "brief.md"
        brief_file.write_text("Task brief", encoding="utf-8")

        res = subprocess.run(
            spawn_cmd(
                id='worker-missing-var',
                brief=brief_file,
                cwd=self.workspace,
                runs_dir=self.runs_dir,
                why='test missing var',
                group='smoke',
                brief_header=header_file,
                var='alpha=1',
            ),
            capture_output=True,
            text=True,
        )
        self.assertNotEqual(res.returncode, 0)
        combined = res.stderr + res.stdout
        self.assertIn("beta", combined)
        self.assertIn("gamma", combined)
        # Ensure agy was not launched (turn directory should not exist)
        self.assertFalse((self.runs_dir / "worker-missing-var").exists())

    @slow
    def test_resume_with_brief_header_records_combined_text(self):
        """agy-task resume with --brief-header prepends filled header for turn 2."""
        header_file = self.workspace / "header.md"
        header_file.write_text("HEADER: turn={turn}", encoding="utf-8")

        brief_file = self.workspace / "brief.md"
        brief_file.write_text("Turn 1 brief\n\n## Goal\nTurn 1\n## Current state\nInit\n## Completion criteria\n- ok\n## Validation\nbreadth: smallest\n", encoding="utf-8")

        # First turn without header
        res_spawn = subprocess.run(
            spawn_cmd(
                id='worker-resume-header',
                brief=brief_file,
                cwd=self.workspace,
                runs_dir=self.runs_dir,
                why='first turn',
                group='smoke',
            ),
            capture_output=True, text=True,
        )
        self.assertEqual(res_spawn.returncode, 0, f"spawn failed: {res_spawn.stderr}")

        # Second turn with header
        res_resume = subprocess.run(
            [sys.executable, str(AGY_TASK_PY), "resume", "--id", "worker-resume-header",
             "--prompt", "Turn 2 brief", "--runs-dir", str(self.runs_dir),
             "--why", "second turn with header", "--brief-header", str(header_file), "--var", "turn=2",
             "--foreground"],
            capture_output=True, text=True,
        )
        self.assertEqual(res_resume.returncode, 0, f"resume failed: {res_resume.stderr}")

        turn2_brief = self.runs_dir / "worker-resume-header" / "turns" / "002" / "brief.md"
        self.assertTrue(turn2_brief.exists())
        content = turn2_brief.read_text(encoding="utf-8")
        self.assertIn("HEADER: turn=2", content)
        self.assertIn("Turn 2 brief", content)

    @slow
    def test_resume_accepts_brief_flag_inline_and_file(self):
        brief_file = self.workspace / "brief.md"
        brief_file.write_text("Initial brief\n\n## Goal\nInit\n## Current state\nInit\n## Completion criteria\n- ok\n## Validation\nbreadth: smallest\n", encoding="utf-8")
        res_spawn = subprocess.run(
            spawn_cmd(
                id='worker-resume-brief',
                brief=brief_file,
                cwd=self.workspace,
                runs_dir=self.runs_dir,
                why='initial brief spawn',
                group='smoke',
            ),
            capture_output=True, text=True,
        )
        self.assertEqual(res_spawn.returncode, 0)

        # Resume using --brief inline text
        res_resume_inline = subprocess.run(
            [sys.executable, str(AGY_TASK_PY), "resume", "--id", "worker-resume-brief",
             "--brief", "Turn 2 inline brief", "--runs-dir", str(self.runs_dir),
             "--why", "resume inline brief", "--foreground"],
            capture_output=True, text=True,
        )
        self.assertEqual(res_resume_inline.returncode, 0, f"resume with --brief failed: {res_resume_inline.stderr}")
        t2_brief = self.runs_dir / "worker-resume-brief" / "turns" / "002" / "brief.md"
        self.assertIn("Turn 2 inline brief", t2_brief.read_text(encoding="utf-8"))

        # Resume using --brief file
        t3_file = self.workspace / "brief_t3.md"
        t3_file.write_text("Turn 3 from file", encoding="utf-8")
        res_resume_file = subprocess.run(
            [sys.executable, str(AGY_TASK_PY), "resume", "--id", "worker-resume-brief",
             "--brief", str(t3_file), "--runs-dir", str(self.runs_dir),
             "--why", "resume file brief", "--foreground"],
            capture_output=True, text=True,
        )
        self.assertEqual(res_resume_file.returncode, 0, f"resume with --brief file failed: {res_resume_file.stderr}")
        t3_brief = self.runs_dir / "worker-resume-brief" / "turns" / "003" / "brief.md"
        self.assertIn("Turn 3 from file", t3_brief.read_text(encoding="utf-8"))

    @slow
    def test_resume_help_hides_prompt_and_exposes_brief(self):
        res = subprocess.run([sys.executable, str(AGY_TASK_PY), "resume", "-h"], capture_output=True, text=True)
        self.assertEqual(res.returncode, 0)
        self.assertIn("--brief", res.stdout)
        self.assertNotIn("--prompt", res.stdout)


class TestProjectReviewRulesResume(unittest.TestCase):
    def setUp(self):
        self.temp_dir = Path(tempfile.mkdtemp(prefix="test_review_rules_resume_"))
        self.addCleanup(shutil.rmtree, self.temp_dir, ignore_errors=True)
        self.workspace = self.temp_dir / "workspace"
        self.workspace.mkdir()
        self.runs = self.temp_dir / "runs"
        self.run_dir = self.runs / "rev"
        self.run_dir.mkdir(parents=True)
        self.rule = self.workspace / "docs" / "review.md"
        self.rule.parent.mkdir()
        self.rule.write_text("Resume rule: irreversible state is high risk.\n", encoding="utf-8")
        (self.workspace / ".coding-compass.toml").write_text(
            'review_rules = ["docs/review.md"]\n', encoding="utf-8"
        )
        self.run_data = {
            "agent": "agy",
            "model": "model-a",
            "group": "review",
            "cwd": str(self.workspace),
            "conversation_id": "conv-review-rules",
            "task_role": "reviewer",
        }
        (self.run_dir / "run.json").write_text(json.dumps(self.run_data), encoding="utf-8")
        self.fake_agy = self.temp_dir / "fake_agy.py"
        self.fake_agy.write_text(
            '''import json
import sys

args = sys.argv[1:]
conv_id = "conv-resume-rules"
if "--conversation" in args:
    conv_id = args[args.index("--conversation") + 1]
print(json.dumps({"event": "init", "conversation_id": conv_id}))
print(json.dumps({"event": "result", "result": {
    "conversation_id": conv_id, "status": "SUCCESS", "response": "ok",
    "duration_seconds": 0.1, "num_turns": 1, "usage": {"total_tokens": 5}}}))
sys.exit(0)
''',
            encoding="utf-8",
        )
        self.orig_env = os.environ.copy()
        self.addCleanup(self._restore_env)
        os.environ["AGY_BIN"] = str(self.fake_agy)
        os.environ["AGY_TASK_AGENTS_CONFIG"] = str(enable_aswap_config(self.temp_dir))

    def _restore_env(self):
        os.environ.clear()
        os.environ.update(self.orig_env)

    def _args(self):
        return Namespace(
            brief=(
                "## Goal\nApply project rules\n## Why\n续审：上一轮的结论不算数\n"
                "## Current state\nFirst review done\n## Completion criteria\n- Checked\n"
                "## Validation\nbreadth: smallest\n"
            ),
            brief_header=None,
            var=None,
            why="resume review",
            no_reply_contract=False,
            no_deepseek_note=False,
            no_human_speak_note=False,
        )

    def test_resume_fills_temp_dir_placeholder_from_run_data(self):
        args = self._args()
        args.brief = args.brief.replace(
            "## Current state\n", "## Current state\nTemp dir: /tmp/work/<run-id>/\n"
        )
        registered = self.temp_dir / "registered-temp"
        run_data = dict(self.run_data, temp_dir=str(registered))
        brief = build_resume_brief(
            args, self.run_dir, run_data, self.workspace,
            self.runs, "agy", "model-a",
        )
        self.assertNotIn("<run-id>", brief)
        self.assertIn(f"Temp dir: {registered.as_posix()}/", brief)
        self.assertIn(f"`{registered.as_posix()}/progress.md`", brief)

    def test_resume_loads_declared_rules_once(self):
        brief = build_resume_brief(
            self._args(), self.run_dir, self.run_data, self.workspace,
            self.runs, "agy", "model-a",
        )
        self.assertIn("本次审查必须加载以下项目规则", brief)
        self.assertIn("docs/review.md", brief)
        self.assertIn("Resume rule: irreversible state is high risk.", brief)
        self.assertEqual(
            brief.count("Resume rule: irreversible state is high risk."), 1
        )

    def test_resume_rule_mentioning_reply_contract_keeps_full_contract(self):
        self.rule.write_text(
            "Project rule: reviewers must follow Reply contract: exactly.\n",
            encoding="utf-8",
        )
        brief = build_resume_brief(
            self._args(), self.run_dir, self.run_data, self.workspace,
            self.runs, "agy", "model-a",
        )
        self.assertEqual(brief.count(get_reply_contract()), 1)
        self.assertEqual(brief.count("## Receipt"), 1)

    def test_resume_accepts_rules_with_constrained_headings(self):
        self.rule.write_text("## Validation\nrule text\n## Goal\nrule goal\n", encoding="utf-8")
        brief = build_resume_brief(
            self._args(), self.run_dir, self.run_data, self.workspace,
            self.runs, "agy", "model-a",
        )
        self.assertEqual(brief.count("\n## Validation"), 1)
        self.assertEqual(brief.count("\n## Goal"), 1)
        self.assertIn("\n> ## Validation\n> rule text", brief)
        self.assertIn("\n> ## Goal\n> rule goal", brief)
        self.assertIn("breadth: smallest", brief)

    def test_resume_refuses_reviewer_without_continuation_template(self):
        import contextlib
        import io

        args = self._args()
        args.brief = args.brief.replace("续审：上一轮的结论不算数\n", "Resume review\n")
        error = io.StringIO()
        with contextlib.redirect_stderr(error), self.assertRaises(SystemExit) as raised:
            build_resume_brief(
                args, self.run_dir, self.run_data, self.workspace,
                self.runs, "agy", "model-a",
            )
        self.assertEqual(raised.exception.code, 2)
        self.assertIn("worker-brief-header.md", error.getvalue())
        self.assertIn("上一轮的结论不算数", error.getvalue())
        self.assertIn("没有派出", error.getvalue())

    def test_resume_allows_reviewer_with_continuation_template(self):
        brief = build_resume_brief(
            self._args(), self.run_dir, self.run_data, self.workspace,
            self.runs, "agy", "model-a",
        )
        self.assertIn("上一轮的结论不算数", brief)

    def test_resume_does_not_check_pre_reviewer_template(self):
        args = self._args()
        args.brief = args.brief.replace("续审：上一轮的结论不算数\n", "Resume review\n")
        run_data = dict(self.run_data, task_role="pre_reviewer")
        brief = build_resume_brief(
            args, self.run_dir, run_data, self.workspace,
            self.runs, "agy", "model-a",
        )
        self.assertIn("Resume review", brief)

    def test_resume_dispatches_with_constrained_rule_headings(self):
        self.rule.write_text("## Validation\nrule text\n## Goal\nrule goal\n", encoding="utf-8")
        res = subprocess.run(
            [
                sys.executable, str(AGY_TASK_PY), "resume", "--id", "rev",
                "--brief", self._args().brief, "--runs-dir", str(self.runs),
                "--why", "resume review", "--no-account-check", "--foreground",
            ],
            capture_output=True, text=True,
        )
        self.assertEqual(res.returncode, 0, res.stderr + res.stdout)
        turn_brief = self.run_dir / "turns" / "002" / "brief.md"
        self.assertTrue(turn_brief.is_file())
        content = turn_brief.read_text(encoding="utf-8")
        self.assertEqual(content.count("\n## Validation"), 1)
        self.assertIn("\n> ## Validation\n> rule text", content)
        self.assertIn("\n> ## Goal\n> rule goal", content)
        self.assertIn("breadth: smallest", content)

    def test_resume_rechecks_rule_after_first_load_and_deletion(self):
        self.rule.unlink()
        res = subprocess.run(
            [
                sys.executable, str(AGY_TASK_PY), "resume", "--id", "rev",
                "--brief", self._args().brief, "--runs-dir", str(self.runs),
                "--why", "resume review", "--no-account-check", "--foreground",
            ],
            capture_output=True, text=True,
        )
        self.assertEqual(res.returncode, 2, res.stderr + res.stdout)
        self.assertIn("review_rules", res.stderr)
        self.assertIn("docs/review.md", res.stderr)
        self.assertFalse((self.run_dir / "turns" / "002").exists())


if __name__ == "__main__":
    unittest.main()
