#!/usr/bin/env python3
"""
agy-task.py - Deterministic CLI wrapper for headless agy sessions.
Provides spawn, resume, and status commands. Captures stream-json events,
emits Agent Board events, writes result.json, and manages workspace safety guard hooks.
"""

from pathlib import Path
import sys

_SCRIPTS_DIR = Path(__file__).resolve().parent
if str(_SCRIPTS_DIR) not in sys.path:
    sys.path.insert(0, str(_SCRIPTS_DIR))

from agy_task import *
from agy_task.cli import main

if __name__ == "__main__":
    main()
