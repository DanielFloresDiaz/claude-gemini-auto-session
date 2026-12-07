"""Unit tests for auto_session.common."""

from __future__ import annotations

import contextlib
import io
import json
import tempfile
import unittest
from datetime import datetime
from pathlib import Path
from unittest import mock

from auto_session import common


class TestActiveHours(unittest.TestCase):
    def test_daytime_window(self) -> None:
        cfg = {"start": "07:00", "end": "23:00"}
        self.assertTrue(common.is_within_active_hours(cfg, datetime(2026, 12, 6, 9, 30)))
        self.assertFalse(common.is_within_active_hours(cfg, datetime(2026, 12, 6, 6, 59)))
        self.assertFalse(common.is_within_active_hours(cfg, datetime(2026, 12, 6, 23, 0)))

    def test_overnight_window(self) -> None:
        cfg = {"start": "22:00", "end": "06:00"}
        self.assertTrue(common.is_within_active_hours(cfg, datetime(2026, 12, 6, 23, 15)))
        self.assertTrue(common.is_within_active_hours(cfg, datetime(2026, 12, 6, 3, 0)))
        self.assertFalse(common.is_within_active_hours(cfg, datetime(2026, 12, 6, 12, 0)))

    def test_none_always_active(self) -> None:
        self.assertTrue(common.is_within_active_hours(None, datetime(2026, 12, 6, 3, 0)))


class TestLogRotation(unittest.TestCase):
    def test_log_file_enforces_size_and_backup_limit(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            state_dir = Path(tmp)
            # Passing 0 should be clamped to 4096 so logs can never grow unbounded
            with contextlib.redirect_stdout(io.StringIO()):
                common.setup_logging(
                    state_dir, max_bytes=0, backup_count=2, log_filename="claude.log"
                )
                try:
                    for i in range(200):
                        common.logger.info("log-entry-%03d %s", i, "x" * 100)
                finally:
                    for h in list(common.logger.handlers):
                        h.close()
                    common.logger.handlers.clear()

            log_files = sorted(state_dir.glob("claude.log*"))
            # Active file + at most 2 rotated backups = 3 files max
            self.assertLessEqual(len(log_files), 3)
            self.assertGreaterEqual(len(log_files), 2)
            for lf in log_files:
                self.assertLessEqual(lf.stat().st_size, 4096 + 256)


class TestConfigAndLocks(unittest.TestCase):
    def test_load_config_falls_back_to_legacy_path(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            tmp_path = Path(tmp)
            new_cfg = tmp_path / "new" / "config.json"
            legacy_cfg = tmp_path / "legacy" / "config.json"
            legacy_cfg.parent.mkdir(parents=True)
            legacy_cfg.write_text(json.dumps({"model": "custom-haiku"}), encoding="utf-8")

            with (
                mock.patch.object(common, "DEFAULT_CONFIG_PATH", new_cfg),
                mock.patch.object(common, "LEGACY_CONFIG_PATH", legacy_cfg),
            ):
                loaded = common.load_config(new_cfg)
            self.assertEqual(loaded["model"], "custom-haiku")

    def test_separate_lockfiles_do_not_block_each_other(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            state_dir = Path(tmp)
            with common.acquire_lock(state_dir, "claude.lock") as got_claude:
                self.assertTrue(got_claude)
                with common.acquire_lock(state_dir, "gemini.lock") as got_gemini:
                    self.assertTrue(got_gemini)
                with common.acquire_lock(state_dir, "claude.lock") as got_claude_again:
                    self.assertFalse(got_claude_again)


class TestPrintQuotaBlock(unittest.TestCase):
    def test_stale_expired_cache_and_last_error_at_formatting(self) -> None:
        quota = {
            "session_active": True,
            "session_quota_left_pct": 100.0,
            "session_utilization_pct": 0.0,
            "session_resets_at": "2020-01-01T10:00:00+00:00",
            "weekly_quota_left_pct": 50.0,
            "weekly_resets_at": "2099-01-01T00:00:00+00:00",
            "checked_at": "2020-01-01T09:00:00+00:00",
        }
        state = {
            "last_action": "none",
            "last_error": "OAuth token refresh failed (HTTP 429)",
            "last_error_at": "2020-01-01T11:00:00+00:00",
        }
        buf = io.StringIO()
        with contextlib.redirect_stdout(buf):
            common.print_quota_block("Claude", quota, state)
        out = buf.getvalue()
        self.assertIn("Claude Session Window : EXPIRED (stale cache)", out)
        self.assertIn("Next Session Reset    : expired (", out)
        self.assertIn("Last Error At         :", out)
        self.assertIn("Last Error            : OAuth token refresh failed (HTTP 429)", out)


if __name__ == "__main__":
    unittest.main()
