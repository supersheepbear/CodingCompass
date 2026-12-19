"""Tests for review fixes items 1-8 in agy-task ship."""

import json
import os
from pathlib import Path
import shutil
import subprocess
import sys
import tempfile
import unittest

SCRIPTS_DIR = Path(__file__).resolve().parent.parent / "scripts"
if str(SCRIPTS_DIR) not in sys.path:
    sys.path.insert(0, str(SCRIPTS_DIR))

from agy_task.agent_config import load_agent_config
from agy_task.ship import ship_commit
from agy_task.spawn import cmd_spawn

try:
    from .helpers import create_fake_agy, slow
    from .test_codex_backend import create_fake_codex_script
    from .test_pi_backend import create_fake_pi_script
    from .test_ship import add_local_remote, write_review_lineup, write_review_pass
except ImportError:
    from helpers import create_fake_agy, slow
    from test_codex_backend import create_fake_codex_script
    from test_pi_backend import create_fake_pi_script
    from test_ship import add_local_remote, write_review_lineup, write_review_pass

SAMPLE_VALID_BODY = """## 大白话
- 要做什么：加 ship 命令。
- 为什么做：合并前统一检查。
- 怎么算做完：检查都过才合并。

## 概要
Added ship command and pr skill.

## 证据（修改前→修改后）
- **修改前:** 没有统一 ship 关口。
- **修改后:** 所有合并经由 agy-task ship。

## 合并风险（单向或双向门、影响范围）
- **Door:** 双向门 (two-way)
- **Blast Radius:** 影响发布流程

Closes #62
Closes #70
"""


class DummySpawnArgs:
    def __init__(self, id, agent="agy", runs_dir=None, cwd=None, brief=None):
        self.id = id
        self.agent = agent
        self.model = None
        self.runs_dir = str(runs_dir) if runs_dir else None
        self.cwd = str(cwd) if cwd else None
        self.brief = str(brief) if brief else None
        self.why = "test review"
        self.group = "review"
        self.no_brief_check = True
        self.no_account_check = True
        self.no_reply_contract = True
        self.guard = False
        self.parent = None
        self.title = None
        self.timeout = None
        self.json_schema = None
        self.budget = None
        self.size = "small"
        self.ticket = ["owner/repo#70"]
        self.new_ticket = None
        self.spec = None
        self.brief_header = None
        self.var = []
        self.fork = False
        self.plan = None
        self.review = None


@slow
class TestShipFixes(unittest.TestCase):
    def setUp(self):
        self.temp_dir = Path(tempfile.mkdtemp(prefix="test_ship_fx_"))
        self.repo_dir = self.temp_dir / "repo"
        self.repo_dir.mkdir(parents=True, exist_ok=True)
        self.runs_dir = self.temp_dir / "runs"
        self.runs_dir.mkdir(parents=True, exist_ok=True)
        self.dummy_brief = self.temp_dir / "brief.md"
        self.dummy_brief.write_text("Review brief", encoding="utf-8")

        subprocess.run(["git", "init", "-b", "task/v6-ship", str(self.repo_dir)], check=True, capture_output=True)
        subprocess.run(["git", "-C", str(self.repo_dir), "config", "user.name", "Test Worker"], check=True, capture_output=True)
        subprocess.run(["git", "-C", str(self.repo_dir), "config", "user.email", "worker@example.com"], check=True, capture_output=True)

        readme = self.repo_dir / "README.md"
        readme.write_text("Hello", encoding="utf-8")
        subprocess.run(["git", "-C", str(self.repo_dir), "add", "README.md"], check=True, capture_output=True)
        subprocess.run(["git", "-C", str(self.repo_dir), "commit", "-m", "feat: initial feature commit"], check=True, capture_output=True)
        subprocess.run(["git", "-C", str(self.repo_dir), "branch", "main"], check=True, capture_output=True)

        proc = subprocess.run(["git", "-C", str(self.repo_dir), "rev-parse", "HEAD"], check=True, capture_output=True, text=True)
        self.head_sha = proc.stdout.strip()

        proc_cd = subprocess.run(["git", "-C", str(self.repo_dir), "rev-parse", "--git-common-dir"], check=True, capture_output=True, text=True)
        self.common_dir = Path(proc_cd.stdout.strip())
        if not self.common_dir.is_absolute():
            self.common_dir = (self.repo_dir / self.common_dir).resolve()

        self.full_suite_dir = self.common_dir / "compass" / "full-suite"
        self.full_suite_dir.mkdir(parents=True, exist_ok=True)

        self.fake_gh_log = self.temp_dir / "fake_gh.log"
        self.fake_git_log = self.temp_dir / "fake_git.log"

        self.fake_gh_script = self.temp_dir / "fake_gh.py"
        self.fake_gh_script.write_text("""import json, os, sys
log_file = os.environ.get("FAKE_GH_LOG")
if log_file:
    with open(log_file, "a", encoding="utf-8") as f:
        f.write(json.dumps(sys.argv[1:]) + "\\n")
args = sys.argv[1:]
if len(args) >= 2 and args[0] == "pr" and args[1] == "view":
    sys.stderr.write("no pull requests found\\n")
    sys.exit(1)
elif len(args) >= 2 and args[0] == "pr" and args[1] == "create":
    print("https://github.com/org/repo/pull/12")
    sys.exit(0)
elif len(args) >= 2 and args[0] == "pr" and args[1] == "merge":
    print("Merged pull request #12")
    sys.exit(0)
sys.exit(0)
""", encoding="utf-8")

        self.fake_git_script = self.temp_dir / "fake_git.py"
        self.fake_git_script.write_text("""import json, os, subprocess, sys
log_file = os.environ.get("FAKE_GIT_LOG")
if log_file:
    with open(log_file, "a", encoding="utf-8") as f:
        f.write(json.dumps(sys.argv[1:]) + "\\n")
args = sys.argv[1:]
if "push" in args:
    print("Everything up-to-date")
    sys.exit(0)
res = subprocess.run(["git", *args])
sys.exit(res.returncode)
""", encoding="utf-8")

        self.fake_agy_script = create_fake_agy(self.temp_dir / "fake_agy.py")
        self.fake_codex_script = create_fake_codex_script(self.temp_dir / "fake_codex.py")
        self.fake_codex_script.write_text(
            self.fake_codex_script.read_text(encoding="utf-8").replace(
                "Left: none", "Left: none\n\nVERDICT: PASS"), encoding="utf-8")
        self.fake_pi_script = create_fake_pi_script(self.temp_dir / "fake_pi.py")
        self.fake_commandcode_script = self.temp_dir / "fake_commandcode.py"
        self.fake_commandcode_script.write_text("""import json
print(json.dumps({"type": "result", "subtype": "success",
                  "finalText": "Left: none\\n\\nVERDICT: PASS", "durationMs": 1}))
""", encoding="utf-8")
        self.fake_opencode_script = self.temp_dir / "fake_opencode.py"
        self.fake_opencode_script.write_text("""import json, uuid
sid = f"ses_fake_oc_{uuid.uuid4().hex[:8]}"
for ev in (
    {"type": "step_start", "sessionID": sid, "part": {"type": "step-start"}},
    {"type": "text", "sessionID": sid, "part": {"type": "text", "text": "Review ok\\n\\nVERDICT: PASS"}},
    {"type": "step_finish", "sessionID": sid, "part": {"type": "step-finish", "tokens": {"input": 10, "output": 5, "reasoning": 0, "cache": {"read": 0}}}},
):
    print(json.dumps(ev))
""", encoding="utf-8")

        self.orig_env = os.environ.copy()
        os.environ["CODEX_FAILOVER"] = "0"
        os.environ["AGY_TASK_GH_BIN"] = str(self.fake_gh_script)
        os.environ["AGY_TASK_GIT_BIN"] = str(self.fake_git_script)
        os.environ["AGY_BIN"] = str(self.fake_agy_script)
        os.environ["CODEX_BIN"] = f"{sys.executable} {self.fake_codex_script.resolve()}"
        os.environ["PI_BIN"] = f"{sys.executable} {self.fake_pi_script.resolve()}"
        os.environ["COMMANDCODE_BIN"] = f"{sys.executable} {self.fake_commandcode_script.resolve()}"
        os.environ["OPENCODE_BIN"] = f"{sys.executable} {self.fake_opencode_script.resolve()}"
        os.environ["ODKEY_BIN"] = ""
        os.environ["FAKE_GH_LOG"] = str(self.fake_gh_log)
        os.environ["FAKE_GIT_LOG"] = str(self.fake_git_log)

    def tearDown(self):
        os.environ.clear()
        os.environ.update(self.orig_env)
        shutil.rmtree(self.temp_dir, ignore_errors=True)

    def _write_record(self, commit_sha, failures=0, errors=0, skipped=0, allowed_skips=None, ok=True):
        record_file = self.full_suite_dir / f"{commit_sha}.json"
        data = {
            "commit": commit_sha,
            "ran": 100,
            "failures": failures,
            "errors": errors,
            "skipped": skipped,
            "allowed_skips": allowed_skips if allowed_skips is not None else [],
            "ok": ok,
            "finished_at": "2026-10-18T12:00:00Z",
            "duration_s": 15.0,
        }
        record_file.write_text(json.dumps(data), encoding="utf-8")
        return record_file

    def _spawn_review(self, run_id, agent="agy", model=None, k=1, m=1):
        prev = os.environ.get("FAKE_AGY_RESPONSE")
        os.environ["FAKE_AGY_RESPONSE"] = "Review ok\n\nVERDICT: PASS"
        try:
            args = DummySpawnArgs(
                id=run_id, agent=agent, runs_dir=self.runs_dir,
                cwd=self.repo_dir, brief=self.dummy_brief,
            )
            args.model = model
            args.review = f"{k}/{m}"
            cmd_spawn(args)
        except SystemExit:
            pass
        finally:
            if prev is None:
                os.environ.pop("FAKE_AGY_RESPONSE", None)
            else:
                os.environ["FAKE_AGY_RESPONSE"] = prev

    def test_item1_branch_commit_sha_and_match_head_commit(self):
        self._write_record(self.head_sha, ok=True, skipped=0)
        write_review_pass(self.runs_dir, self.head_sha)
        reviews = write_review_lineup(self.runs_dir, self.head_sha)
        add_local_remote(self.repo_dir, self.temp_dir)
        rc, msg = ship_commit(self.repo_dir, SAMPLE_VALID_BODY, spec="62", tickets=["org/repo#70"], runs_dir=self.runs_dir, reviews=reviews, merge=True)
        self.assertEqual(rc, 0)
        gh_calls = [json.loads(c) for c in self.fake_gh_log.read_text(encoding="utf-8").splitlines()]
        merge_calls = [c for c in gh_calls if c[:2] == ["pr", "merge"]]
        self.assertTrue(merge_calls)
        self.assertIn("--match-head-commit", merge_calls[0])
        self.assertIn(self.head_sha, merge_calls[0])

    def test_item2_unresolvable_diff_base_refuses(self):
        self._write_record(self.head_sha, ok=True)
        rc, msg = ship_commit(self.repo_dir, SAMPLE_VALID_BODY, spec="62", tickets=["70"], base_branch="nonexistent_xyz", runs_dir=self.runs_dir)
        self.assertNotEqual(rc, 0)
        self.assertIn("cannot resolve base", msg.lower())

    def test_item3_incomplete_record_or_mismatched_commit_refuses(self):
        record_file = self.full_suite_dir / f"{self.head_sha}.json"
        record_file.write_text("{}", encoding="utf-8")
        rc, msg = ship_commit(self.repo_dir, SAMPLE_VALID_BODY, spec="62", tickets=["70"], runs_dir=self.runs_dir)
        self.assertNotEqual(rc, 0)
        self.assertIn("missing required field", msg.lower())

        self._write_record(self.head_sha, ok=True)
        rec_data = json.loads(record_file.read_text(encoding="utf-8"))
        rec_data["commit"] = "wrong_sha"
        record_file.write_text(json.dumps(rec_data), encoding="utf-8")
        rc, msg = ship_commit(self.repo_dir, SAMPLE_VALID_BODY, spec="62", tickets=["70"], runs_dir=self.runs_dir)
        self.assertNotEqual(rc, 0)
        self.assertIn("does not match target commit", msg.lower())

    def test_item4_missing_spec_or_ticket_refuses(self):
        self._write_record(self.head_sha, ok=True)
        rc, msg = ship_commit(self.repo_dir, SAMPLE_VALID_BODY, spec="", tickets=["70"], runs_dir=self.runs_dir)
        self.assertNotEqual(rc, 0)
        self.assertIn("--spec is required", msg)

        rc, msg = ship_commit(self.repo_dir, SAMPLE_VALID_BODY, spec="62", tickets=[], runs_dir=self.runs_dir)
        self.assertNotEqual(rc, 0)
        self.assertIn("--ticket is required", msg)

    def test_item5_ticket_number_parsed_from_hash_sign(self):
        self._write_record(self.head_sha, ok=True)
        write_review_pass(self.runs_dir, self.head_sha, ticket=("team2/repo", 70))
        rc, msg = ship_commit(self.repo_dir, SAMPLE_VALID_BODY, spec="team2/repo#62", tickets=["team2/repo#70"], runs_dir=self.runs_dir)
        self.assertEqual(rc, 0, f"Expected success but got refusal: {msg}")

    def test_item6_empty_evidence_or_merge_danger_content_refuses(self):
        self._write_record(self.head_sha, ok=True)
        empty_risk = "## 大白话\n- 要做什么：加 ship 命令。\n- 为什么做：合并前统一检查。\n- 怎么算做完：检查都过才合并。\n\n## 概要\nS\n## 证据\nE\n## 合并风险（单向或双向门、影响范围）\n\nCloses #62\nCloses #70\n"
        rc, msg = ship_commit(self.repo_dir, empty_risk, spec="62", tickets=["70"], runs_dir=self.runs_dir)
        self.assertNotEqual(rc, 0)
        self.assertTrue("合并风险" in msg or "content" in msg.lower())

    def test_item7_pr_title_from_commit_subject_never_heading(self):
        self._write_record(self.head_sha, ok=True)
        write_review_pass(self.runs_dir, self.head_sha)
        rc, msg = ship_commit(self.repo_dir, SAMPLE_VALID_BODY, spec="62", tickets=["org/repo#70"], runs_dir=self.runs_dir)
        self.assertEqual(rc, 0)
        create_calls = [c for c in self.fake_gh_log.read_text(encoding="utf-8").splitlines() if "create" in c]
        self.assertIn("feat: initial feature commit", create_calls[0])
        self.assertNotIn("概要", create_calls[0])

    def test_item8_diffstat_threshold_without_large_and_real_producer(self):
        roles = load_agent_config()["roles"]
        reviewer_agent, reviewer_model = roles["reviewer"].split("/", 1)
        big_file = self.repo_dir / "big.txt"
        big_file.write_text("\n".join(f"line {i}" for i in range(300)), encoding="utf-8")
        subprocess.run(["git", "-C", str(self.repo_dir), "add", "big.txt"], check=True, capture_output=True)
        subprocess.run(["git", "-C", str(self.repo_dir), "commit", "-m", "feat: large diff change"], check=True, capture_output=True)

        new_sha = subprocess.run(["git", "-C", str(self.repo_dir), "rev-parse", "HEAD"], check=True, capture_output=True, text=True).stdout.strip()
        self._write_record(new_sha, ok=True, skipped=0)

        review_ids = []
        for i, target in enumerate(roles["round1_reviewers"], 1):
            seat_agent, seat_model = target.split("/", 1)
            rid = f"rev_primary_{i}"
            review_ids.append(rid)
            self._spawn_review(
                rid, agent=seat_agent, model=seat_model,
                k=i, m=len(roles["round1_reviewers"]),
            )
            if i == 1:
                rc, msg = ship_commit(
                    self.repo_dir, SAMPLE_VALID_BODY, spec="62", tickets=["owner/repo#70"],
                    threshold=301, runs_dir=self.runs_dir, dry_run=True,
                )
                self.assertEqual(rc, 0, msg)

        rc, msg = ship_commit(self.repo_dir, SAMPLE_VALID_BODY, spec="62", tickets=["70"], is_large=False, runs_dir=self.runs_dir)
        self.assertNotEqual(rc, 0)
        self.assertIn("Review requires", msg)
        self.assertIn(f"{reviewer_agent}/{reviewer_model}", msg)

        rc, msg = ship_commit(self.repo_dir, SAMPLE_VALID_BODY, spec="62", tickets=["70"], reviews=review_ids, is_large=False, runs_dir=self.runs_dir)
        self.assertEqual(rc, 0, f"Expected success with producer reviews but got: {msg}")

    def test_plain_language_prefix_heading_refuses(self):
        self._write_record(self.head_sha, ok=True)
        body = (
            "## Plaintext diagnostics\n"
            "- diagnostic details\n\n"
            "## 概要\nSummary\n\n"
            "## 证据\nEvidence\n\n"
            "## 合并风险（单向或双向门、影响范围）\n"
            "- **Door:** two-way\n"
            "- **Blast Radius:** none\n\n"
            "Closes #62\nCloses #70\n"
        )
        rc, msg = ship_commit(self.repo_dir, body, spec="62", tickets=["70"], runs_dir=self.runs_dir)
        self.assertNotEqual(rc, 0)
        self.assertIn("大白话", msg)

    def test_plain_language_fenced_heading_refuses(self):
        self._write_record(self.head_sha, ok=True)
        body = (
            "```markdown\n"
            "## 大白话\n"
            "- 要做什么：示例\n"
            "- 为什么做：示例\n"
            "- 怎么算做完：示例\n"
            "```\n\n"
            "## 概要\nSummary\n\n"
            "## 证据\nEvidence\n\n"
            "## 合并风险（单向或双向门、影响范围）\n"
            "- **Door:** two-way\n"
            "- **Blast Radius:** none\n\n"
            "Closes #62\nCloses #70\n"
        )
        rc, msg = ship_commit(self.repo_dir, body, spec="62", tickets=["70"], runs_dir=self.runs_dir)
        self.assertNotEqual(rc, 0)
        self.assertIn("大白话", msg)

    def test_plain_language_empty_content_refuses(self):
        self._write_record(self.head_sha, ok=True)
        body = (
            "## 大白话\n\n"
            "## 概要\nSummary\n\n"
            "## 证据\nEvidence\n\n"
            "## 合并风险（单向或双向门、影响范围）\n"
            "- **Door:** two-way\n"
            "- **Blast Radius:** none\n\n"
            "Closes #62\nCloses #70\n"
        )
        rc, msg = ship_commit(self.repo_dir, body, spec="62", tickets=["70"], runs_dir=self.runs_dir)
        self.assertNotEqual(rc, 0)
        self.assertTrue("大白话" in msg and "empty" in msg.lower())

    def test_dry_run_reports_all_blockers_without_push_or_gh(self):
        rc, msg = ship_commit(self.repo_dir, SAMPLE_VALID_BODY, spec="", tickets=[], runs_dir=self.runs_dir, dry_run=True)
        self.assertEqual(rc, 1, msg)
        self.assertIn("[full-suite record]", msg)
        self.assertIn("[PR body]", msg)
        self.assertIn("--spec is required", msg)
        git_calls = self.fake_git_log.read_text(encoding="utf-8") if self.fake_git_log.exists() else ""
        self.assertNotIn("push", git_calls)
        self.assertFalse(self.fake_gh_log.exists())
        self._write_record(self.head_sha, ok=True)
        write_review_pass(self.runs_dir, self.head_sha)
        rc, msg = ship_commit(self.repo_dir, SAMPLE_VALID_BODY, spec="62", tickets=["org/repo#70"], runs_dir=self.runs_dir, dry_run=True)
        self.assertEqual(rc, 0, msg)
        self.assertIn("no blockers", msg)


if __name__ == "__main__":
    unittest.main()
