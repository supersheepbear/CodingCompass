"""Tests for agy-task ship subcommand core functionality."""

import json
import os
from pathlib import Path
import shutil
import subprocess
import sys
import tempfile
import time
import unittest
from collections import Counter

SCRIPTS_DIR = Path(__file__).resolve().parent.parent / "scripts"
if str(SCRIPTS_DIR) not in sys.path:
    sys.path.insert(0, str(SCRIPTS_DIR))

from agy_task.agent_config import load_agent_config
from agy_task.ship import ship_commit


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


try:
    from .helpers import slow
except ImportError:
    from helpers import slow


def write_review_pass(runs_dir, commit_sha, ticket=("org/repo", 70), run_id="small-review"):
    agent, model = load_agent_config()["roles"]["round1_reviewers"][0].split("/", 1)
    run_dir = runs_dir / run_id
    run_dir.mkdir(parents=True, exist_ok=True)
    repo, number = ticket
    run_file = run_dir / "run.json"
    run_file.write_text(json.dumps({
        "group": "review", "agent": agent, "model": model,
        "latest_status": "SUCCESS",
        "ticket_links": [{"repo": repo, "number": number}],
        "review_turns": [{"turn": 1, "verdict": "PASS", "head_sha": commit_sha}],
    }), encoding="utf-8")
    return run_file


def write_review_lineup(runs_dir, commit_sha, risk="high", ticket=("org/repo", 70), prefix="lineup"):
    tiers = load_agent_config()["legacy_review_policy"]["risk_tiers"]
    repo, number = ticket
    run_ids = []
    for idx, target in enumerate(tiers[risk], 1):
        agent, model = target.split("/", 1)
        run_id = f"{prefix}-{risk}-{idx}"
        run_dir = runs_dir / run_id
        run_dir.mkdir(parents=True, exist_ok=True)
        (run_dir / "run.json").write_text(json.dumps({
            "group": "review", "agent": agent, "model": model,
            "latest_status": "SUCCESS",
            "ticket_links": [{"repo": repo, "number": number}],
            "review_turns": [{"turn": 1, "verdict": "PASS", "head_sha": commit_sha}],
        }), encoding="utf-8")
        run_ids.append(run_id)
    return run_ids


def add_local_remote(repo_dir, temp_dir, name="origin", slug="org/repo", branch="main"):
    owner, repo = slug.split("/", 1)
    remote = Path(temp_dir) / "remotes" / "github.com" / owner / f"{repo}.git"
    remote.parent.mkdir(parents=True, exist_ok=True)
    subprocess.run(["git", "init", "--bare", str(remote)], check=True, capture_output=True)
    subprocess.run(
        ["git", "-C", str(repo_dir), "remote", "add", name, str(remote)],
        check=True, capture_output=True,
    )
    subprocess.run(
        ["git", "-C", str(repo_dir), "push", "-q", name, branch],
        check=True, capture_output=True,
    )
    return remote


class _ShipCommandMixin:
    def setUp(self):
        self.temp_dir = Path(tempfile.mkdtemp(prefix="test_ship_core_"))
        self.repo_dir = self.temp_dir / "repo"
        self.repo_dir.mkdir(parents=True, exist_ok=True)
        self.runs_dir = self.temp_dir / "runs"
        self.runs_dir.mkdir(parents=True, exist_ok=True)

        subprocess.run(["git", "init", "-b", "task/v6-ship", str(self.repo_dir)], check=True, capture_output=True)
        subprocess.run(["git", "-C", str(self.repo_dir), "config", "user.name", "Test Worker"], check=True, capture_output=True)
        subprocess.run(["git", "-C", str(self.repo_dir), "config", "user.email", "worker@example.com"], check=True, capture_output=True)

        readme = self.repo_dir / "README.md"
        readme.write_text("Hello", encoding="utf-8")
        subprocess.run(["git", "-C", str(self.repo_dir), "add", "README.md"], check=True, capture_output=True)
        subprocess.run(["git", "-C", str(self.repo_dir), "commit", "-m", "Initial commit"], check=True, capture_output=True)
        subprocess.run(["git", "-C", str(self.repo_dir), "branch", "main"], check=True, capture_output=True)

        proc = subprocess.run(["git", "-C", str(self.repo_dir), "rev-parse", "HEAD"], check=True, capture_output=True, text=True)
        self.head_sha = proc.stdout.strip()

        proc_cd = subprocess.run(["git", "-C", str(self.repo_dir), "rev-parse", "--git-common-dir"], check=True, capture_output=True, text=True)
        common_dir_str = proc_cd.stdout.strip()
        self.common_dir = Path(common_dir_str)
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
    if "--json" in args and args[args.index("--json") + 1] == "state":
        state = os.environ.get("FAKE_GH_PR_STATE", "MERGED")
        if state == "ERROR":
            sys.stderr.write("HTTP 502: state lookup failed\\n")
            sys.exit(1)
        print(json.dumps({"state": state}))
        sys.exit(0)
    if os.environ.get("FAKE_GH_PR_ERROR_ALWAYS") == "1":
        sys.stderr.write("HTTP 502: temporary failure\\n")
        sys.exit(1)
    fail_once = os.environ.get("FAKE_GH_PR_FAIL_ONCE")
    if fail_once and not os.path.exists(fail_once):
        with open(fail_once, "w", encoding="utf-8") as marker:
            marker.write("failed\\n")
        sys.stderr.write("HTTP 502: temporary failure\\n")
        sys.exit(1)
    wanted_repo = os.environ.get("FAKE_GH_PR_REPO")
    if wanted_repo:
        repo_arg = args[args.index("--repo") + 1] if "--repo" in args else ""
        if repo_arg != wanted_repo:
            sys.stderr.write("no pull requests found\\n")
            sys.exit(1)
    if os.environ.get("FAKE_GH_PR_EXISTS") == "1":
        print(json.dumps({
            "number": 12,
            "url": os.environ.get("FAKE_GH_PR_URL", "https://github.com/org/repo/pull/12"),
            "state": "OPEN",
            "baseRefName": os.environ.get("FAKE_GH_PR_BASE", "main"),
            "title": os.environ.get("FAKE_GH_PR_TITLE", "Existing PR title"),
        }))
        sys.exit(0)
    else:
        sys.stderr.write("no pull requests found\\n")
        sys.exit(1)
elif len(args) >= 2 and args[0] == "pr" and args[1] == "create":
    print(os.environ.get("FAKE_GH_PR_URL", "https://github.com/org/repo/pull/12"))
    sys.exit(0)
elif len(args) >= 2 and args[0] == "pr" and args[1] == "edit":
    print("https://github.com/org/repo/pull/12")
    sys.exit(0)
elif len(args) >= 2 and args[0] == "pr" and args[1] == "merge":
    print("Merged pull request #12")
    sys.exit(0)
elif len(args) >= 2 and args[0] == "issue" and args[1] == "comment":
    if os.environ.get("FAKE_GH_COMMENT_FAIL") == "1":
        sys.stderr.write("HTTP 403: comment forbidden\\n")
        sys.exit(1)
    sys.exit(0)
elif len(args) >= 2 and args[0] == "issue" and args[1] == "view":
    milestone = os.environ.get("FAKE_GH_MILESTONE", "")
    title = os.environ.get("FAKE_GH_ISSUE_TITLE", "")
    print(json.dumps({"milestone": {"title": milestone} if milestone else None, "title": title}))
    sys.exit(0)
elif len(args) >= 2 and args[0] == "api":
    if "-X" in args and "PATCH" in args:
        if os.environ.get("FAKE_GH_PATCH_FAIL") == "1":
            sys.stderr.write("HTTP 403: admin rights required\\n")
            sys.exit(1)
        sys.exit(0)
    if os.environ.get("FAKE_GH_API_FAIL") == "1":
        sys.stderr.write("offline\\n")
        sys.exit(1)
    print(os.environ.get("FAKE_GH_DELETE_BRANCH", "true"))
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
else:
    res = subprocess.run(["git", *args])
    sys.exit(res.returncode)
""", encoding="utf-8")

        self.orig_env = os.environ.copy()
        os.environ["AGY_TASK_GH_BIN"] = str(self.fake_gh_script)
        os.environ["AGY_TASK_GH"] = str(self.fake_gh_script)
        os.environ["AGY_TASK_GIT_BIN"] = str(self.fake_git_script)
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


@slow
class TestShipCommandCore(_ShipCommandMixin, unittest.TestCase):
    def test_ship_cli_defaults_spec_to_ticket(self):
        self._write_record(self.head_sha)
        write_review_pass(self.runs_dir, self.head_sha)
        body_file = self.temp_dir / "body.md"
        body_file.write_text(SAMPLE_VALID_BODY.replace("Closes #62\n", ""), encoding="utf-8")
        cmd = [
            sys.executable, str(SCRIPTS_DIR / "agy-task.py"), "ship", "--dry-run",
            "--cwd", str(self.repo_dir), "--runs-dir", str(self.runs_dir),
            "--body-file", str(body_file),
        ]
        ticket = ["--ticket", "org/repo#70"]
        implicit = subprocess.run(cmd + ticket, capture_output=True, text=True)
        explicit = subprocess.run(cmd + ticket + ["--spec", "org/repo#70"], capture_output=True, text=True)
        self.assertEqual(implicit.returncode, 0, implicit.stderr)
        self.assertEqual((implicit.returncode, implicit.stdout, implicit.stderr),
                         (explicit.returncode, explicit.stdout, explicit.stderr))

        missing = subprocess.run(cmd, capture_output=True, text=True)
        self.assertEqual(missing.returncode, 1)
        self.assertIn("--spec is required", missing.stderr)
        self.assertIn("At least one --ticket is required", missing.stderr)

    def test_small_ship_requires_latest_formal_pass_for_target_commit_and_ticket(self):
        self._write_record(self.head_sha)
        subprocess.run(
            ["git", "-C", str(self.repo_dir), "remote", "add", "origin", "https://github.com/org/repo.git"],
            check=True, capture_output=True,
        )
        kwargs = dict(repo_path=self.repo_dir, body=SAMPLE_VALID_BODY, spec="62",
                      tickets=["#70"], runs_dir=self.runs_dir)

        rc, msg = ship_commit(**kwargs)
        self.assertEqual(rc, 1)
        self.assertIn("待发布提交", msg)
        self.assertIn("没有正式审查 PASS", msg)
        self.assertIn("--group review", msg)

        run_file = write_review_pass(self.runs_dir, self.head_sha)
        valid_run = json.loads(run_file.read_text(encoding="utf-8"))
        for change in (
            {"ticket_links": [{"repo": "another/repo", "number": 70}]},
            {"task_role": "pre_reviewer"},
            {"latest_status": "RUNNING"},
            {"review_turns": [{"turn": 1, "verdict": "PASS", "head_sha": "b" * 40}]},
            {"review_turns": [*valid_run["review_turns"], {"turn": 2, "verdict": "FAIL"}]},
        ):
            with self.subTest(change=change):
                run_file.write_text(json.dumps({**valid_run, **change}), encoding="utf-8")
                rc, msg = ship_commit(**kwargs)
                self.assertEqual(rc, 1, msg)
                self.assertIn("没有正式审查 PASS", msg)
        git_calls = self.fake_git_log.read_text(encoding="utf-8")
        self.assertNotIn("push", git_calls)
        self.assertFalse(self.fake_gh_log.exists())

        write_review_pass(self.runs_dir, self.head_sha[:12], ticket=("ORG/Repo", 70))
        rc, msg = ship_commit(**kwargs, dry_run=True)
        self.assertEqual(rc, 0, msg)

    def test_small_ship_refusal_names_publish_commit_without_spawn_command(self):
        git = ["git", "-C", str(self.repo_dir)]
        publish_sha = subprocess.run(
            [*git, "commit-tree", "HEAD^{tree}", "-p", "HEAD", "-m", "Publish target"],
            check=True, capture_output=True, text=True,
        ).stdout.strip()
        subprocess.run(
            [*git, "branch", "publish", publish_sha],
            check=True, capture_output=True,
        )
        self._write_record(publish_sha)
        write_review_pass(self.runs_dir, self.head_sha)
        rc, msg = ship_commit(
            self.repo_dir, SAMPLE_VALID_BODY, spec="62", tickets=["org/repo#70"],
            runs_dir=self.runs_dir, head_branch="publish",
        )
        self.assertEqual(rc, 1, msg)
        self.assertIn(f"待发布提交 {publish_sha} 上没有正式审查 PASS", msg)
        self.assertNotIn(self.head_sha, msg)
        self.assertIn("检出这个提交的工作树", msg)
        self.assertIn("agy-task.py spawn --help", msg)
        self.assertNotIn("spawn ", msg.replace("agy-task.py spawn --help", ""))

    def test_merge_requires_ticket_milestone_and_reports_roadmap_step(self):
        self._write_record(self.head_sha)
        write_review_pass(self.runs_dir, self.head_sha)
        reviews = write_review_lineup(self.runs_dir, self.head_sha)
        add_local_remote(self.repo_dir, self.temp_dir)
        (self.repo_dir / "pyproject.toml").write_text(
            "[tool.coding-compass]\nrequire_milestone = true\n", encoding="utf-8"
        )
        os.environ.pop("FAKE_GH_MILESTONE", None)
        body = SAMPLE_VALID_BODY + "Closes #71\n"
        kwargs = dict(repo_path=self.repo_dir, body=body, spec="62",
                      tickets=["#70", "org/repo#71"], runs_dir=self.runs_dir, reviews=reviews)

        rc, msg = ship_commit(**kwargs, dry_run=True)
        self.assertEqual(rc, 1, msg)
        self.assertIn("[milestones]", msg)
        self.assertIn("org/repo#70", msg)
        self.assertIn("org/repo#71", msg)

        self.fake_gh_log.unlink(missing_ok=True)
        rc, msg = ship_commit(**kwargs, merge=True, no_cleanup=True)
        self.assertEqual(rc, 1, msg)
        self.assertIn("org/repo#70", msg)
        self.assertIn("org/repo#71", msg)
        self.assertNotIn('"pr"', self.fake_gh_log.read_text(encoding="utf-8"))

        os.environ["FAKE_GH_MILESTONE"] = "阶段 1"
        rc, msg = ship_commit(**kwargs, merge=True, no_cleanup=True)
        self.assertEqual(rc, 0, msg)
        self.assertIn("如果这张单改变了阶段状态，就更新路线图那一行的状态句；子单进度写到总单里", msg)

    def test_merge_milestone_check_stays_off_when_config_disabled(self):
        self._write_record(self.head_sha)
        write_review_pass(self.runs_dir, self.head_sha)
        (self.repo_dir / "pyproject.toml").write_text(
            "[tool.coding-compass]\nrequire_milestone = false\n", encoding="utf-8"
        )
        rc, msg = ship_commit(
            repo_path=self.repo_dir, body=SAMPLE_VALID_BODY, spec="62",
            tickets=["org/repo#70"], runs_dir=self.runs_dir, dry_run=True,
        )
        self.assertEqual(rc, 0, msg)
        self.assertNotIn("milestones", msg)

    def test_refusal_missing_full_suite_record(self):
        rc, msg = ship_commit(
            repo_path=self.repo_dir,
            body=SAMPLE_VALID_BODY,
            spec="62",
            tickets=["70"],
            runs_dir=self.runs_dir,
        )
        self.assertNotEqual(rc, 0)
        self.assertIn("no full-suite record", msg.lower())
        self.assertIn(f"cd {self.repo_dir.resolve()}", msg)
        self.assertIn("nohup ", msg)
        self.assertIn("&", msg)
        self.assertIn("> ", msg)
        self.assertIn("2>&1", msg)
        self.assertIn("full-suite --cwd", msg)
        self.assertNotIn("run_full.py", msg)
        log_line = next(line for line in msg.splitlines() if ">" in line)
        self.assertIn(str(self.common_dir / "compass" / "full-suite"), log_line)

    def test_refusal_missing_full_suite_record_compass_entry(self):
        suite = self.repo_dir / "skills" / "coding-compass" / "tests" / "run_full.py"
        suite.parent.mkdir(parents=True, exist_ok=True)
        suite.write_text("", encoding="utf-8")
        rc, msg = ship_commit(
            repo_path=self.repo_dir,
            body=SAMPLE_VALID_BODY,
            spec="62",
            tickets=["70"],
            runs_dir=self.runs_dir,
            dry_run=True,
        )
        self.assertNotEqual(rc, 0)
        self.assertIn("[full-suite record]", msg)
        self.assertIn("No full-suite record found", msg)
        self.assertIn(f"cd {self.repo_dir.resolve()}", msg)
        self.assertIn("nohup python3 skills/coding-compass/tests/run_full.py", msg)
        self.assertIn(f"{self.head_sha}.log", msg)
        self.assertIn("2>&1 &", msg)
        self.assertNotIn("full-suite --cwd", msg)

    def test_missing_full_suite_command_returns_before_suite_finishes(self):
        suite = self.repo_dir / "skills" / "coding-compass" / "tests" / "run_full.py"
        suite.parent.mkdir(parents=True, exist_ok=True)
        suite.write_text("import time\ntime.sleep(2)\n", encoding="utf-8")
        rc, msg = ship_commit(
            repo_path=self.repo_dir,
            body=SAMPLE_VALID_BODY,
            spec="62",
            tickets=["70"],
            runs_dir=self.runs_dir,
        )
        self.assertNotEqual(rc, 0)
        command = next(line for line in msg.splitlines() if line.startswith("cd "))
        started = time.monotonic()
        result = subprocess.run(["bash", "-c", command], capture_output=True, timeout=5)
        elapsed = time.monotonic() - started
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertLess(elapsed, 1.0)

    def test_refusal_full_suite_failures_or_errors(self):
        self._write_record(self.head_sha, failures=1, ok=False)
        rc, msg = ship_commit(
            repo_path=self.repo_dir,
            body=SAMPLE_VALID_BODY,
            spec="62",
            tickets=["70"],
            runs_dir=self.runs_dir,
        )
        self.assertNotEqual(rc, 0)
        self.assertEqual(len(msg.strip().splitlines()), 1)
        self.assertIn("failure", msg.lower())

    def test_refusal_full_suite_skipped_not_allowed(self):
        self._write_record(self.head_sha, skipped=3, allowed_skips=[])
        rc, msg = ship_commit(
            repo_path=self.repo_dir,
            body=SAMPLE_VALID_BODY,
            spec="62",
            tickets=["70"],
            runs_dir=self.runs_dir,
        )
        self.assertNotEqual(rc, 0)
        self.assertEqual(len(msg.strip().splitlines()), 1)
        self.assertIn("skipped", msg.lower())

    def test_refusal_missing_template_sections_or_merge_danger(self):
        self._write_record(self.head_sha, ok=True)
        bad_body = "## 概要\nSome summary\n## 证据\nSome evidence\nCloses #62\nCloses #70\n"
        rc, msg = ship_commit(
            repo_path=self.repo_dir,
            body=bad_body,
            spec="62",
            tickets=["70"],
            runs_dir=self.runs_dir,
        )
        self.assertNotEqual(rc, 0)
        self.assertEqual(msg.count("Refusal:"), 1)
        self.assertIn("references/gates.md", msg)
        self.assertIn("大白话", msg)
        self.assertIn("合并风险", msg)

    def test_refusal_missing_plain_section(self):
        self._write_record(self.head_sha, ok=True)
        body = SAMPLE_VALID_BODY.split("## 概要", 1)[1]
        rc, msg = ship_commit(repo_path=self.repo_dir, body="## 概要" + body, spec="62", tickets=["70"], runs_dir=self.runs_dir)
        self.assertNotEqual(rc, 0)
        self.assertIn("大白话", msg)

    def test_refusal_missing_closes_spec_or_ticket(self):
        self._write_record(self.head_sha, ok=True)
        body_no_closes = """## 大白话
- 要做什么：加 ship 命令。
- 为什么做：合并前统一检查。
- 怎么算做完：检查都过才合并。

## 概要
Summary
## 证据
Evidence
## 合并风险（单向或双向门、影响范围）
- **Door:** two-way
- **Blast Radius:** none
Closes #62
"""
        rc, msg = ship_commit(
            repo_path=self.repo_dir,
            body=body_no_closes,
            spec="62",
            tickets=["70"],
            runs_dir=self.runs_dir,
        )
        self.assertNotEqual(rc, 0)
        self.assertEqual(msg.count("Refusal:"), 1)
        self.assertIn("references/gates.md", msg)
        self.assertIn("closes #70", msg.lower())

    def test_refusal_large_change_without_reviews(self):
        self._write_record(self.head_sha, ok=True)
        rc, msg = ship_commit(
            repo_path=self.repo_dir,
            body=SAMPLE_VALID_BODY,
            spec="62",
            tickets=["70"],
            reviews=[],
            is_large=True,
            runs_dir=self.runs_dir,
        )
        self.assertEqual(rc, 1)
        summary, *details = msg.splitlines()
        roles = load_agent_config()["roles"]
        self.assertIn(roles["reviewer"], summary)
        self.assertEqual(details, [
            f"  {seat}: needs {need} PASS on current HEAD (or reusable earlier PASS), has 0"
            for seat, need in Counter(roles["round1_reviewers"]).items()
        ])
        self.assertIn("Review requires", msg)


class TestMergeReviewGate(_ShipCommandMixin, unittest.TestCase):
    def setUp(self):
        super().setUp()
        add_local_remote(self.repo_dir, self.temp_dir)
        self._write_record(self.head_sha, ok=True)

    def _ship(self, risk, reviews=()):
        return ship_commit(
            repo_path=self.repo_dir, body=SAMPLE_VALID_BODY, spec="62",
            tickets=["org/repo#70"], runs_dir=self.runs_dir,
            reviews=list(reviews), merge=True, risk=risk, no_cleanup=True,
        )

    def test_merge_without_reviews_refuses_every_risk_tier(self):
        for risk in ("low", "medium", "high", "structural"):
            with self.subTest(risk=risk):
                write_review_lineup(self.runs_dir, self.head_sha, risk=risk, prefix=f"auto-{risk}")
                rc, msg = self._ship(risk)
                self.assertEqual(rc, 1, msg)
                self.assertIn("--review", msg)
                self.assertIn("全部正式审查记录", msg)

    def test_merge_with_full_lineup_passes_every_risk_tier(self):
        for risk in ("low", "medium", "high", "structural"):
            with self.subTest(risk=risk):
                reviews = write_review_lineup(self.runs_dir, self.head_sha, risk=risk, prefix=f"full-{risk}")
                rc, msg = self._ship(risk, reviews=reviews)
                self.assertEqual(rc, 0, msg)


if __name__ == "__main__":
    unittest.main()
