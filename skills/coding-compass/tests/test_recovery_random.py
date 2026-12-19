"""Seeded random checks for per-file core-rule read records through public hooks."""

import hashlib
import json
import os
from pathlib import Path
import random
import subprocess
import sys
import tempfile
import time
import unittest

HOOKS_DIR = Path(__file__).resolve().parent.parent / "user_hooks"
EXPECTED_REFS = (
    "backends.md", "verification.md", "gates.md", "worker-sessions.md",
    "plan-format.md", "supervisor-style.md", "review-verdict.md",
)
CORE_FILES = ("SKILL.md", *(f"references/{name}" for name in EXPECTED_REFS))
SEEDS = 6
STEPS = 20


def run_hook(script, payload, home):
    env = {**os.environ, "HOME": str(home), "USERPROFILE": str(home)}
    env.pop("AGY_TASK_RUNS_DIR", None)
    env.pop("CODING_COMPASS_SUITE_RUNS_DIR", None)
    return subprocess.run(
        [sys.executable, str(HOOKS_DIR / script)],
        input=json.dumps(payload), capture_output=True, text=True, env=env, timeout=10,
    )


def make_repo(temp):
    repo = Path(temp) / "repo"
    compass = repo / "skills" / "coding-compass"
    (compass / "references").mkdir(parents=True)
    (compass / "SKILL.md").write_text("# fake skill\n", encoding="utf-8")
    for ref in EXPECTED_REFS:
        (compass / "references" / ref).write_text(f"# {ref}\n", encoding="utf-8")
    (compass / "references" / "core-card.md").write_text("# fake card\n", encoding="utf-8")
    (repo / "AGENTS.md").write_text("# agents\n", encoding="utf-8")
    return compass, repo


def digest(path):
    return hashlib.sha256(path.read_bytes()).hexdigest()


def bytes_digest(data):
    return hashlib.sha256(data).hexdigest()


class TestRecoveryRandom(unittest.TestCase):
    def assert_invariants(self, ctx, read_map, current, compass):
        needed = {rel for rel in CORE_FILES if read_map.get(rel) != current[rel]}
        wanted = {(compass / rel).as_posix() for rel in needed}
        card = "不要整份重读" in ctx
        self.assertEqual(card, not wanted, "card/full choice does not match recorded versions")
        if not wanted:
            self.assertNotIn("还要重读这些规矩文件", ctx)
            return
        self.assertIn("完整重读以下 7 份", ctx)
        line = next(
            (line for line in ctx.splitlines() if "还要重读这些规矩文件" in line), ""
        )
        self.assertTrue(line, "full reread did not name the files to reread")
        listed = set(line.split("：", 1)[1].split("、")) if "：" in line else set()
        self.assertEqual(listed, wanted, "named reread files differ from stale versions")

    def compact(self, repo, home, sid, read_map, current, compass):
        proc = run_hook(
            "reread.py",
            {"hook_event_name": "SessionStart", "source": "compact",
             "session_id": sid, "cwd": str(repo)},
            home,
        )
        self.assertEqual(proc.returncode, 0, proc.stderr)
        ctx = json.loads(proc.stdout)["hookSpecificOutput"]["additionalContext"]
        self.assert_invariants(ctx, read_map, current, compass)

    def test_random_read_modify_compact_timer_invariants(self):
        for seed in range(SEEDS):
            rng = random.Random(seed)
            with tempfile.TemporaryDirectory() as temp:
                compass, repo = make_repo(temp)
                home = Path(temp) / "home"
                sid = f"s-random-{seed}"
                state = home / ".claude" / "hooks" / "state"
                current = {rel: digest(compass / rel) for rel in CORE_FILES}
                history = {rel: [(compass / rel).read_bytes()] for rel in CORE_FILES}
                read_map = {}
                log = []
                events = [("read", rel) for rel in rng.sample(CORE_FILES, len(CORE_FILES))]
                target = rng.choice(CORE_FILES)
                events.append(("modify", target))
                events.append(("revert", target))
                kinds = ("read", "modify", "compact", "timer", "revert")
                for _ in range(STEPS - len(events)):
                    kind = rng.choices(kinds, weights=(3, 2, 3, 2, 2), k=1)[0]
                    events.append((kind, rng.choice(CORE_FILES)))
                try:
                    for step, (kind, rel) in enumerate(events):
                        if kind == "read":
                            log.append(f"{step}:read:{rel}")
                            proc = run_hook(
                                "after.py",
                                {"hook_event_name": "PostToolUse", "tool_name": "Read",
                                 "session_id": sid, "cwd": str(repo),
                                 "tool_input": {"file_path": (compass / rel).as_posix()}},
                                home,
                            )
                            self.assertEqual(proc.returncode, 0, proc.stderr)
                            read_map[rel] = current[rel]
                            self.compact(repo, home, sid, read_map, current, compass)
                        elif kind == "modify":
                            log.append(f"{step}:modify:{rel}")
                            path = compass / rel
                            data = path.read_bytes() + f"\n# {seed}-{step}\n".encode()
                            path.write_bytes(data)
                            history[rel].append(data)
                            current[rel] = bytes_digest(data)
                            self.compact(repo, home, sid, read_map, current, compass)
                        elif kind == "revert":
                            candidates = [
                                name for name in CORE_FILES
                                if len({bytes_digest(v) for v in history[name]}) > 1
                            ]
                            target = rel if rel in candidates else rng.choice(candidates)
                            options = [
                                value for value in history[target]
                                if bytes_digest(value) != current[target]
                            ]
                            data = rng.choice(options)
                            log.append(f"{step}:revert:{target}")
                            (compass / target).write_bytes(data)
                            current[target] = bytes_digest(data)
                            self.compact(repo, home, sid, read_map, current, compass)
                        elif kind == "compact":
                            log.append(f"{step}:compact")
                            self.compact(repo, home, sid, read_map, current, compass)
                        else:
                            log.append(f"{step}:timer")
                            marker = state / f"{sid}.reread"
                            marker.parent.mkdir(parents=True, exist_ok=True)
                            if not marker.exists():
                                marker.write_text("", encoding="utf-8")
                            old = time.time() - 721 * 60
                            os.utime(marker, (old, old))
                            proc = run_hook(
                                "guard.py",
                                {"hook_event_name": "PreToolUse", "tool_name": "Bash",
                                 "session_id": sid, "cwd": str(repo),
                                 "tool_input": {"command": "agy-task.py spawn"}},
                                home,
                            )
                            self.assertEqual(proc.returncode, 0, proc.stderr)
                            ctx = json.loads(proc.stdout)["hookSpecificOutput"]["additionalContext"]
                            self.assert_invariants(ctx, read_map, current, compass)
                except AssertionError as exc:
                    self.fail(f"seed={seed} events={' | '.join(log)}\n{exc}")


if __name__ == "__main__":
    unittest.main()
