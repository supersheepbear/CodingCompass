"""Real stop entry feeds the shared terminal list so a STOPPED review seat reopens."""

import json
from pathlib import Path
import sys
import tempfile
import unittest

sys.path.insert(0, str(Path(__file__).resolve().parent.parent / "scripts"))
sys.path.insert(0, str(Path(__file__).resolve().parent))

from agy_task import model_policy
from agy_task.review_snapshot import build_review_snapshot
from agy_task.stop import stop_worker
from model_config_fixtures import build_model_config


class StopThenReopenTest(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory(prefix="stop-reopen-")
        self.addCleanup(self.temp.cleanup)
        self.runs = Path(self.temp.name) / "runs"
        self.runs.mkdir()
        self.snapshot = build_review_snapshot(build_model_config(), "high", "act")

    def _stopped_run(self, run_id):
        run_dir = self.runs / run_id
        run_dir.mkdir()
        (run_dir / "run.json").write_text(json.dumps({
            "run_id": run_id,
            "turn_count": 1,
            "latest_status": "RUNNING",
            "agent": "codex",
            "model": "model-a",
            "group": "review",
            "task_role": "reviewer",
        }), encoding="utf-8")
        self.assertTrue(stop_worker(run_id, self.runs, reason="supervisor stop"))
        data = json.loads((run_dir / "run.json").read_text(encoding="utf-8"))
        self.assertEqual(data["latest_status"], "STOPPED")
        return data

    def _decide(self, run_data, target, *, active):
        facts = model_policy.ReviewRunFacts(
            initial_record="complete",
            target="codex/model-a",
            run_id=run_data["run_id"],
            activity_id="act",
            k=1,
            m=1,
            task_role="reviewer",
            latest_status=run_data["latest_status"],
            active=active,
        )
        slot = model_policy.ReviewSlotState(
            activity_id="act",
            k=1,
            task_role="reviewer",
            original_seat="codex/model-a",
            current_target="codex/model-a",
            current_run_id=run_data["run_id"],
            binding_state="bound",
            run=facts,
        )
        return model_policy.decide_review_seat(
            self.snapshot,
            slot_key=("act", 1),
            slot=slot,
            request=model_policy.ReviewSeatRequest(
                operation="register",
                target=target,
                run_id="run-new",
                activity_id="act",
                k=1,
                m=1,
                task_role="reviewer",
            ),
        )

    def test_real_stop_then_same_seat_reopen_and_replace(self):
        data = self._stopped_run("stopped-review")
        self.assertEqual(self._decide(data, "codex/model-a", active=False).action, "REOPEN")
        self.assertEqual(self._decide(data, "codex/model-b", active=False).action, "REPLACE")

    def test_stopped_seat_with_live_process_still_refused(self):
        data = self._stopped_run("stopped-live")
        with self.assertRaisesRegex(ValueError, "SEAT_BUSY"):
            self._decide(data, "codex/model-a", active=True)


if __name__ == "__main__":
    unittest.main()
