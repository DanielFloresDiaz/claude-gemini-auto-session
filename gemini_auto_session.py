#!/usr/bin/env python3
"""Gemini-only CLI for auto-starting Gemini's (Antigravity) 5-hour session window."""

from __future__ import annotations

import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent))

from auto_session.cli import gemini_main  # noqa: E402

if __name__ == "__main__":
    sys.exit(gemini_main())
