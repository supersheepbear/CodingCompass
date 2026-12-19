"""Small-change reuse excludes new pure test and benchmark tool files."""

import importlib
import json
from pathlib import Path
import subprocess
import sys
import tempfile
import unittest

sys.path.insert(0, str(Path(__file__).resolve().parent.parent / "scripts"))
sys.path.insert(0, str(Path(__file__).resolve().parent))

check_reviews = importlib.import_module("agy_task.ship_checks").check_reviews


SOL = "codex/gpt-6.1-sol"
NEON = "agy/gemini-4-neon-high"
DS = "opencode/relay/deepseek-v4.1-flash"
BASELINE = "abcdef1234567890"


class TestShipSmallChange(unittest.TestCase):
    def setUp(self):
        self.temp = Path(tempfile.mkdtemp(prefix="test_ship_small_change_"))
        self.runs = self.temp / "runs"
        self.runs.mkdir()
        self.repo = self.temp / "repo"
        self.repo.mkdir()
        self._git("init", "-b", "main")
        self._git("config", "user.email", "test@local")
        self._git("config", "user.name", "Test")
        for path in ("pkg/mod.py", "src/pkg/core.py"):
            target = self.repo / path
            target.parent.mkdir(parents=True, exist_ok=True)
            target.write_text("line = 1\n", encoding="utf-8")
        for name in ("one", "two", "three", "four"):
            path = self.repo / "skills" / "coding-compass" / "scripts" / "agy_task" / name / "mod.py"
            path.parent.mkdir(parents=True, exist_ok=True)
            path.write_text("line = 1\n", encoding="utf-8")
            doc = self.repo / "docs" / name / "note.md"
            doc.parent.mkdir(parents=True, exist_ok=True)
            doc.write_text("note\n", encoding="utf-8")
            (doc.parent / "config.json").write_text("{}\n", encoding="utf-8")
            repo_doc = self.repo / "skills" / "coding-compass" / "docs" / name / "config.json"
            repo_doc.parent.mkdir(parents=True, exist_ok=True)
            repo_doc.write_text("{}\n", encoding="utf-8")
            skill = self.repo / "skills" / "coding-compass" / "references" / name / "SKILL.md"
            skill.parent.mkdir(parents=True, exist_ok=True)
            skill.write_text("instructions\n", encoding="utf-8")
        self._git("add", ".")
        self._git("commit", "-m", "base")
        self.old_sha = self._git("rev-parse", "HEAD")

    def tearDown(self):
        import shutil

        shutil.rmtree(self.temp, ignore_errors=True)

    def _git(self, *args):
        res = subprocess.run(["git", "-C", str(self.repo), *args],
                             capture_output=True, text=True, check=True)
        return res.stdout.strip()

    def _commit(self, branch, files):
        self._git("checkout", "-B", branch, self.old_sha)
        for rel, content in files.items():
            path = self.repo / rel
            path.parent.mkdir(parents=True, exist_ok=True)
            path.write_text(content, encoding="utf-8")
        self._git("add", ".")
        self._git("commit", "-m", branch)
        return self._git("rev-parse", "HEAD")

    def _turn(self, sha, verdict, minute, baseline=None):
        turn = {
            "status": "SUCCESS",
            "response": f"VERDICT: {verdict}",
            "started_at": f"2026-11-30T12:{minute:02d}:00+00:00",
            "ended_at": f"2026-11-30T12:{minute + 1:02d}:00+00:00",
            "head_sha": sha,
        }
        if baseline:
            turn["baseline"] = baseline
        return turn

    def _seat(self, run_id, target, turns, *, replaces_seat=None):
        agent, model = target.split("/", 1)
        run = self.runs / run_id
        run.mkdir()
        info = {
            "agent": agent,
            "model": model,
            "group": "review",
            "latest_status": "SUCCESS",
            "turn_count": len(turns),
            "conversation_id": f"cid-{run_id}",
        }
        if replaces_seat:
            info["replaces_seat"] = replaces_seat
        for index, entry in enumerate(turns, 1):
            turn = run / "turns" / f"{index:03d}"
            turn.mkdir(parents=True)
            (turn / "result.json").write_text(json.dumps(entry), encoding="utf-8")
        (run / "run.json").write_text(json.dumps(info), encoding="utf-8")
        (run / "result.json").write_text(json.dumps(turns[-1]), encoding="utf-8")
        return run_id

    def _panel(self, head_sha, prefix):
        return [
            self._seat(f"{prefix}_sol", SOL, [
                self._turn(self.old_sha, "FAIL", 1), self._turn(head_sha, "PASS", 5),
            ]),
            self._seat(f"{prefix}_neon", NEON, [self._turn(self.old_sha, "PASS", 0)],
                       replaces_seat=SOL),
            self._seat(f"{prefix}_ds1", DS, [
                self._turn(self.old_sha, "PASS", 0), self._turn(head_sha, "PASS", 5),
            ]),
            self._seat(f"{prefix}_ds2", DS, [self._turn(self.old_sha, "PASS", 0)]),
            self._seat(f"{prefix}_ds3", DS, [self._turn(self.old_sha, "PASS", 0)]),
        ]

    def _quiet_panel(self, head_sha, prefix, *, old_baseline=BASELINE, head_baseline=BASELINE,
                     executor_head=True, sol_old_pass=True):
        cfg = self._config()
        activity = f"{prefix}-quiet"
        sol_turns = []
        if sol_old_pass:
            sol_turns.append(self._turn(self.old_sha, "PASS", 0, old_baseline))
        else:
            sol_turns.append(self._turn(head_sha, "PASS", 5, head_baseline))
        ds_turns = [self._turn(self.old_sha, "PASS", 0, old_baseline)]
        if executor_head:
            ds_turns.append(self._turn(head_sha, "PASS", 5, head_baseline))
        old = [self._turn(self.old_sha, "PASS", 0, old_baseline)]
        return [
            self._register(cfg, SOL, f"{prefix}_sol", 1, activity, sol_turns),
            self._register(cfg, DS, f"{prefix}_ds1", 2, activity, ds_turns),
            self._register(cfg, DS, f"{prefix}_ds2", 3, activity, old),
            self._register(cfg, DS, f"{prefix}_ds3", 4, activity, old),
        ]

    def _legacy_quiet_panel(self, head_sha, prefix, *, old_baseline=BASELINE,
                            head_baseline=BASELINE, executor_head=True):
        ds_turns = [self._turn(self.old_sha, "PASS", 0, old_baseline)]
        if executor_head:
            ds_turns.append(self._turn(head_sha, "PASS", 5, head_baseline))
        return [
            self._seat(f"{prefix}_sol", SOL, [self._turn(self.old_sha, "PASS", 0, old_baseline)]),
            self._seat(f"{prefix}_neon", NEON, [self._turn(self.old_sha, "PASS", 0, old_baseline)],
                       replaces_seat=SOL),
            self._seat(f"{prefix}_ds1", DS, ds_turns),
            self._seat(f"{prefix}_ds2", DS, [self._turn(self.old_sha, "PASS", 0, old_baseline)]),
            self._seat(f"{prefix}_ds3", DS, [self._turn(self.old_sha, "PASS", 0, old_baseline)]),
        ]

    def _config(self):
        from agy_task.agent_config import load_agent_config

        cfg = load_agent_config()
        cfg["roles"]["round1_reviewers_structural"] = [SOL, DS, DS, DS]
        return cfg

    def _register(self, cfg, target, run_id, k, activity_id, turns):
        from agy_task import review_snapshot

        def writer(snapshot, _decision):
            run = self.runs / run_id
            run.mkdir(parents=True, exist_ok=True)
            agent, model = target.split("/", 1)
            data = {
                "run_id": run_id,
                "agent": agent,
                "backend": agent,
                "model": model,
                "group": "review",
                "latest_status": "SUCCESS",
                "task_role": "reviewer",
                "review_activity_id": snapshot["activity_id"],
                "review_config_fingerprint": snapshot["config_fingerprint"],
                "review_sequence": {"k": k, "m": 4},
                "model_config_version": 2,
                "review_snapshot": snapshot,
                "conversation_id": f"cid-{run_id}",
            }
            (run / "run.json").write_text(json.dumps(data), encoding="utf-8")
            for index, entry in enumerate(turns, 1):
                turn = run / "turns" / f"{index:03d}"
                turn.mkdir(parents=True, exist_ok=True)
                (turn / "result.json").write_text(json.dumps(entry), encoding="utf-8")
            (run / "result.json").write_text(json.dumps(turns[-1]), encoding="utf-8")

        review_snapshot.open_review_activity(
            self.runs, config=cfg, target=target,
            ticket={"repo": "synthetic/repo", "number": 719},
            review_sequence=(k, 4), run_id=run_id, risk="structural",
            activity_id=activity_id, write_run=writer,
        )
        return run_id

    def test_new_test_file_still_allows_small_change_reuse(self):
        head = self._commit("test-only", {
            "tests/test_new.py": "def test_new():\n    assert True\n",
        })
        panel = self._panel(head, "test_only")
        self.assertTrue(check_reviews(
            self.runs, panel, risk="structural", commit_sha=head, repo_path=self.repo
        )[0])

    def test_operation_skuld_layout_allows_a_new_test_file(self):
        head = self._commit("operation-skuld-test", {
            "tests/test_core.py": "def test_core():\n    assert True\n",
        })
        panel = self._panel(head, "operation_skuld_test")
        self.assertTrue(check_reviews(
            self.runs, panel, risk="structural", commit_sha=head, repo_path=self.repo
        )[0])

    def test_repo_layout_allows_nested_test_and_benchmark_directories(self):
        for index, rel in enumerate((
            "skills/coding-compass/tests/test_new.py",
            "skills/coding-compass/test/test_new.py",
            "skills/coding-compass/benchmarks/tool.py",
        )):
            with self.subTest(path=rel):
                head = self._commit("nested-exempt", {rel: "line = 2\n"})
                panel = self._panel(head, f"nested_exempt_{index}")
                self.assertTrue(check_reviews(
                    self.runs, panel, risk="structural", commit_sha=head, repo_path=self.repo
                )[0])

    def test_new_benchmark_tool_file_still_allows_small_change_reuse(self):
        head = self._commit("tool-only", {
            "benchmarks/tool.py": "print('tool')\n",
        })
        panel = self._panel(head, "tool_only")
        self.assertTrue(check_reviews(
            self.runs, panel, risk="structural", commit_sha=head, repo_path=self.repo
        )[0])

    def test_new_production_file_blocks_small_change_reuse(self):
        head = self._commit("src-only", {"src/new_mod.py": "x = 1\n"})
        panel = self._panel(head, "src_only")
        self.assertFalse(check_reviews(
            self.runs, panel, risk="structural", commit_sha=head, repo_path=self.repo
        )[0])

    def test_nested_production_directories_count_against_the_limit(self):
        head = self._commit("nested-production", {
            f"skills/coding-compass/scripts/agy_task/{name}/mod.py": "line = 2\n"
            for name in ("one", "two", "three", "four")
        })
        panel = self._panel(head, "nested_production")
        self.assertFalse(check_reviews(
            self.runs, panel, risk="structural", commit_sha=head, repo_path=self.repo
        )[0])

    def test_docs_directory_files_are_documents_in_both_layouts(self):
        for index, root in enumerate(("docs", "skills/coding-compass/docs")):
            with self.subTest(root=root):
                head = self._commit("docs-segment", {
                    f"{root}/{name}/config.json": "{\"changed\": true}\n"
                    for name in ("one", "two", "three", "four")
                })
                panel = self._panel(head, f"docs_segment_{index}")
                self.assertTrue(check_reviews(
                    self.runs, panel, risk="structural", commit_sha=head, repo_path=self.repo
                )[0])

    def test_new_docs_file_blocks_small_change_reuse_in_both_layouts(self):
        for index, root in enumerate(("docs", "skills/coding-compass/docs")):
            with self.subTest(root=root):
                head = self._commit("new-docs", {f"{root}/new.md": "new note\n"})
                panel = self._panel(head, f"new_docs_{index}")
                self.assertFalse(check_reviews(
                    self.runs, panel, risk="structural", commit_sha=head, repo_path=self.repo
                )[0])

    def test_repo_skill_files_count_as_production(self):
        head = self._commit("skill-production", {
            f"skills/coding-compass/references/{name}/SKILL.md": "instructions 2\n"
            for name in ("one", "two", "three", "four")
        })
        panel = self._panel(head, "skill_production")
        self.assertFalse(check_reviews(
            self.runs, panel, risk="structural", commit_sha=head, repo_path=self.repo
        )[0])

    def test_document_directories_do_not_count_against_the_limit(self):
        head = self._commit("docs-only", {
            f"docs/{name}/note.md": "note 2\n"
            for name in ("one", "two", "three", "four")
        })
        panel = self._panel(head, "docs_only")
        self.assertTrue(check_reviews(
            self.runs, panel, risk="structural", commit_sha=head, repo_path=self.repo
        )[0])

    def test_test_only_change_reuses_old_pass_with_one_deepseek_head_pass(self):
        head = self._commit("quiet-test-only", {
            "tests/test_quiet.py": "def test_quiet():\n    assert True\n",
        })
        panel = self._quiet_panel(head, "quiet")
        self.assertTrue(check_reviews(
            self.runs, panel, risk="structural", commit_sha=head, repo_path=self.repo
        )[0])

    def test_test_only_change_requires_one_deepseek_head_pass(self):
        head = self._commit("quiet-no-executor", {
            "tests/test_quiet.py": "def test_quiet():\n    assert True\n",
        })
        panel = self._quiet_panel(head, "quiet_no_executor", executor_head=False)
        self.assertFalse(check_reviews(
            self.runs, panel, risk="structural", commit_sha=head, repo_path=self.repo
        )[0])

    def test_test_only_change_rejects_non_test_paths(self):
        for index, rel in enumerate(("src/new_mod.py", "docs/note.md", "tools/tool.py")):
            with self.subTest(path=rel):
                head = self._commit(f"quiet-nontest-{index}", {rel: "value = 1\n"})
                panel = self._quiet_panel(head, f"quiet_nontest_{index}")
                self.assertFalse(check_reviews(
                    self.runs, panel, risk="structural", commit_sha=head, repo_path=self.repo
                )[0])

    def test_test_only_change_rejects_test_tool_files(self):
        for index, rel in enumerate(("tests/run_full.py", "tests/conftest.py", "tests/fixtures/data.json")):
            with self.subTest(path=rel):
                head = self._commit(f"quiet-toolfile-{index}", {rel: "value = 1\n"})
                panel = self._quiet_panel(head, f"quiet_toolfile_{index}")
                self.assertFalse(check_reviews(
                    self.runs, panel, risk="structural", commit_sha=head, repo_path=self.repo
                )[0])

    def test_test_only_change_rejects_missing_old_seat_pass(self):
        head = self._commit("quiet-missing-old", {
            "tests/test_quiet.py": "def test_quiet():\n    assert True\n",
        })
        panel = self._quiet_panel(head, "missing_old", sol_old_pass=False)
        self.assertFalse(check_reviews(
            self.runs, panel, risk="structural", commit_sha=head, repo_path=self.repo
        )[0])

    def test_test_only_change_rejects_legacy_records(self):
        head = self._commit("quiet-legacy", {
            "tests/test_quiet.py": "def test_quiet():\n    assert True\n",
        })
        panel = self._legacy_quiet_panel(head, "legacy_quiet")
        self.assertFalse(check_reviews(
            self.runs, panel, risk="structural", commit_sha=head, repo_path=self.repo
        )[0])

    def test_test_only_change_rejects_over_300_lines(self):
        head = self._commit("quiet-big-test", {
            "tests/test_big.py": "".join(f"line{i} = {i}\n" for i in range(301)),
        })
        panel = self._quiet_panel(head, "quiet_big")
        self.assertFalse(check_reviews(
            self.runs, panel, risk="structural", commit_sha=head, repo_path=self.repo
        )[0])

    def test_test_only_change_rejects_changed_baseline(self):
        head = self._commit("quiet-baseline", {
            "tests/test_quiet.py": "def test_quiet():\n    assert True\n",
        })
        panel = self._quiet_panel(head, "quiet_baseline", head_baseline="1234567890abcdef")
        self.assertFalse(check_reviews(
            self.runs, panel, risk="structural", commit_sha=head, repo_path=self.repo
        )[0])


if __name__ == "__main__":
    unittest.main()
