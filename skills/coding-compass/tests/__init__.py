"""Tests package for coding-compass."""

import os

# Guarantee test environment variable is set
os.environ["CODING_COMPASS_TEST"] = "1"
os.environ.setdefault("AGY_TASK_BRIEF_CHECK", "0")
# A test run inside a worker must not file hook events against that worker's real run folder.
os.environ.pop("AGY_TASK_RUN_ID", None)
os.environ.pop("AGY_TASK_RUNS_DIR", None)  # old fixtures use short briefs; test_brief_check turns it on
