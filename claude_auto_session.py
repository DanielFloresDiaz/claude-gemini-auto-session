#!/usr/bin/env python3
"""Claude-only CLI for auto-starting Claude's 5-hour session window."""

from __future__ import annotations

import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent))

from auto_session.cli import claude_main  # noqa: E402

if __name__ == "__main__":
    sys.exit(claude_main())
