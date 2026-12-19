"""Tests for ship retro warning (>3 rounds or bounce) and --skip-retro override."""

import contextlib
import io
import json
import subprocess
import sys
import unittest
from pathlib import Path
from unittest import mock

TESTS_DIR = Path(__file__).resolve().parent
SCRIPTS_DIR = TESTS_DIR.parent / "scripts"
for _p in (SCRIPTS_DIR, TESTS_DIR):
    if str(_p) not in sys.path:
        sys.path.insert(0, str(_p))

from agy_task.cli import build_parser
from agy_task.commands import ship_cmd
from agy_task.ship import ship_commit
from test_ship import SAMPLE_VALID_BODY, _ShipCommandMixin


class TestShipRetroWarning(_ShipCommandMixin, unittest.TestCase):
    def setUp(self):
        super().setUp()
        subprocess.run(
            ["git", "-C", str(self.repo_dir), "remote", "add", "origin", "git@github.com:org/repo.git"],
            check=True, capture_output=True,
        )
        self._write_record(self.head_sha, ok=True)

    def _ship(self, **kw) -> tuple[int, str, str]:
        defaults = {"repo_path": self.repo_dir, "body": SAMPLE_VALID_BODY, "spec": "62", "tickets": ["70"], "runs_dir": self.runs_dir}
        defaults.update(kw)
        stderr = io.StringIO()
        with contextlib.redirect_stderr(stderr):
            rc, msg = ship_commit(**defaults)
        return rc, msg, stderr.getvalue()

    def _write_review_history(
        self,
        turns: list[tuple[str, str, str]],
        *,
        rid: str = "rev-hist",
        linked: bool = True,
        agent: str = "codex",
        model: str = "gpt-6.2-sol",
        head_sha: str | None = None,
    ) -> str:
        run_dir = self.runs_dir / rid
        run_dir.mkdir(parents=True, exist_ok=True)
        meta = {"run_id": rid, "group": "review", "agent": agent, "model": model, "latest_status": "SUCCESS"}
        if linked:
            meta["ticket_links"] = [{"repo": "org/repo", "number": 70}]
        (run_dir / "run.json").write_text(json.dumps(meta), encoding="utf-8")
        last_data = None
        for idx, (s, e, verdict) in enumerate(turns, 1):
            tdir = run_dir / "turns" / f"{idx:03d}"
            tdir.mkdir(parents=True, exist_ok=True)
            last_data = {"started_at": s, "ended_at": e, "response": f"VERDICT: {verdict}", "status": "SUCCESS"}
            if head_sha:
                last_data["head_sha"] = head_sha
            (tdir / "result.json").write_text(json.dumps(last_data), encoding="utf-8")
        if last_data:
            (run_dir / "result.json").write_text(json.dumps(last_data), encoding="utf-8")
        return rid

    def test_clean_pr_emits_no_retro_warning(self):
        self._write_review_history(
            [("2026-11-28T10:00:00+00:00", "2026-11-28T10:10:00+00:00", "PASS")],
            head_sha=self.head_sha,
        )
        rc, msg, err = self._ship()
        self.assertEqual(rc, 0, msg)
        self.assertNotIn("复盘", err)

    def test_bounced_pr_warns_without_blocking_and_retro_section_suppresses(self):
        self._write_review_history([
            ("2026-11-28T10:00:00+00:00", "2026-11-28T10:10:00+00:00", "FAIL"),
            ("2026-11-28T10:30:00+00:00", "2026-11-28T10:40:00+00:00", "PASS"),
        ], head_sha=self.head_sha)
        rc, msg, err = self._ship()
        self.assertEqual(rc, 0, msg)
        self.assertIn("本 PR 触发复盘提醒", err)
        self.assertIn("--skip-retro", err)

        rc2, msg2, err2 = self._ship(body=SAMPLE_VALID_BODY + "\n## 复盘\n- 根因：漏了边界条件，已补单测。\n")
        self.assertEqual(rc2, 0, msg2)
        self.assertNotIn("本 PR 触发复盘提醒", err2)

    def test_over_three_rounds_skip_retro_records_reason_and_empty_reason_refused(self):
        self._write_review_history([
            ("2026-11-28T10:00:00+00:00", "2026-11-28T10:05:00+00:00", "FAIL"),
            ("2026-11-28T10:20:00+00:00", "2026-11-28T10:25:00+00:00", "FAIL"),
            ("2026-11-28T10:40:00+00:00", "2026-11-28T10:45:00+00:00", "FAIL"),
            ("2026-11-28T11:00:00+00:00", "2026-11-28T11:05:00+00:00", "FAIL"),
            ("2026-11-28T11:20:00+00:00", "2026-11-28T11:25:00+00:00", "PASS"),
        ], head_sha=self.head_sha)
        rc, msg, err = self._ship(skip_retro="已在 PR #700 统一复盘")
        self.assertEqual(rc, 0, msg)
        self.assertNotIn("本 PR 触发复盘提醒", err)
        self.assertIn("Retro skipped: 已在 PR #700 统一复盘", err)

        dec_files = list((self.runs_dir / "_plans").rglob("decisions.jsonl"))
        self.assertEqual(len(dec_files), 1)
        skips = [json.loads(ln) for ln in dec_files[0].read_text(encoding="utf-8").splitlines() if '"skip_retro"' in ln]
        self.assertEqual(len(skips), 1)
        self.assertEqual(skips[0]["why"], "已在 PR #700 统一复盘")

        rc_empty, msg_empty, _ = self._ship(skip_retro="   ")
        self.assertNotEqual(rc_empty, 0)
        self.assertIn("--skip-retro", msg_empty)

    def test_explicit_review_run_bounce_and_dry_run_skip_does_not_mutate(self):
        rid = self._write_review_history(
            [
                ("2026-11-28T10:00:00+00:00", "2026-11-28T10:10:00+00:00", "FAIL"),
                ("2026-11-28T10:20:00+00:00", "2026-11-28T10:30:00+00:00", "PASS"),
            ],
            rid="rev-unlinked", linked=False, head_sha=self.head_sha,
        )
        ds_id1 = self._write_review_history(
            [("2026-11-28T10:20:00+00:00", "2026-11-28T10:30:00+00:00", "PASS")],
            rid="rev-unlinked-ds1", linked=False,
            agent="opencode", model="relay/deepseek-v4.1-flash", head_sha=self.head_sha,
        )
        ds_id2 = self._write_review_history(
            [("2026-11-28T10:20:00+00:00", "2026-11-28T10:30:00+00:00", "PASS")],
            rid="rev-unlinked-ds2", linked=False,
            agent="opencode", model="relay/deepseek-v4.1-flash", head_sha=self.head_sha,
        )
        rc, msg, err = self._ship(reviews=[rid, ds_id1, ds_id2], risk="low", dry_run=True)
        self.assertEqual(rc, 0, msg)
        self.assertIn("Warning:", err)
        self.assertIn("复盘", err)

        rc2, msg2, err2 = self._ship(reviews=[rid, ds_id1, ds_id2], risk="low", dry_run=True, skip_retro="dry-run test")
        self.assertEqual(rc2, 0, msg2)
        self.assertIn("Retro skipped: dry-run test", err2)
        self.assertFalse((self.runs_dir / "_plans").exists())

    def test_cli_skip_retro_is_registered_and_forwarded(self):
        args = build_parser().parse_args(["ship", "--body", "test", "--skip-retro", "covered in retro37"])
        self.assertEqual(args.skip_retro, "covered in retro37")
        with mock.patch.object(ship_cmd, "ship_commit", return_value=(0, "PR ready")) as ship, \
                self.assertRaises(SystemExit) as exit_info:
            ship_cmd.run(args)
        self.assertEqual(exit_info.exception.code, 0)
        self.assertEqual(ship.call_args.kwargs["skip_retro"], "covered in retro37")


if __name__ == "__main__":
    unittest.main()
