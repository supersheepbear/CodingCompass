#!/usr/bin/env python3
"""browser_check.py - Headless browser check script for UI verification."""

from pathlib import Path
import sys

_PARENT_DIR = Path(__file__).resolve().parent
if str(_PARENT_DIR) not in sys.path:
    sys.path.insert(0, str(_PARENT_DIR))

from browser_check import main

if __name__ == "__main__":
    sys.exit(main())
