#!/usr/bin/env python3
"""Unit tests for claude_auto_session.py."""

from __future__ import annotations

import contextlib
import io
import json
import tempfile
import unittest
from datetime import datetime, timezone
from pathlib import Path
from unittest import mock

import claude_auto_session as cas


class TestUsageParsing(unittest.TestCase):
    def test_active_session_with_zero_percent_after_haiku_ping(self) -> None:
        """A tiny Haiku ping starts the 5h window (fixed future resets_at) even if utilization rounds to 0.0%."""
        now = datetime(2026, 12, 6, 9, 0, 0, tzinfo=timezone.utc)
        payload = {
            "five_hour": {
                "utilization": 0.0,
                "utilization_precise": 0.0,
                "resets_at": "2026-12-06T13:50:00+00:00",
            },
            "seven_day": {
                "utilization": 34.0,
                "utilization_precise": 33.4,
                "resets_at": "2026-12-09T19:00:00+00:00",
            },
            "limits": [
                {
                    "kind": "session",
                    "group": "session",
                    "percent": 0,
                    "resets_at": "2026-12-06T13:50:00+00:00",
                    "is_active": False,
                    "percent_precise": 0.0,
                },
                {
                    "kind": "weekly_all",
                    "group": "weekly",
                    "percent": 34,
                    "resets_at": "2026-12-09T19:00:00+00:00",
                    "is_active": True,
                    "percent_precise": 33.4,
                },
            ],
        }

        status = cas.parse_usage_status(payload, now=now)
        self.assertTrue(status.session_active)
        self.assertEqual(status.session_utilization_pct, 0.0)
        self.assertEqual(status.session_quota_left_pct, 100.0)
        self.assertAlmostEqual(status.weekly_utilization_pct or 0.0, 33.4)
        self.assertAlmostEqual(status.weekly_quota_left_pct or 0.0, 66.6)
        self.assertEqual(status.raw_source, "limits")

    def test_inactive_session_when_resets_at_is_null(self) -> None:
        now = datetime(2026, 12, 6, 9, 0, 0, tzinfo=timezone.utc)
        payload = {
            "five_hour": {"utilization": 0.0, "resets_at": None},
            "limits": [
                {
                    "kind": "session",
                    "group": "session",
                    "percent": 0,
                    "resets_at": None,
                    "is_active": False,
                    "percent_precise": 0.0,
                }
            ],
        }
        status = cas.parse_usage_status(payload, now=now)
        self.assertFalse(status.session_active)

    def test_active_session_countdown(self) -> None:
        now = datetime(2026, 12, 6, 10, 0, 0, tzinfo=timezone.utc)
        payload = {
            "five_hour": {
                "utilization": 12.0,
                "utilization_precise": 12.5,
                "resets_at": "2026-12-06T13:30:00+00:00",
            },
            "limits": [
                {
                    "kind": "session",
                    "group": "session",
                    "percent": 12,
                    "percent_precise": 12.5,
                    "resets_at": "2026-12-06T13:30:00+00:00",
                    "is_active": True,
                }
            ],
        }

        status = cas.parse_usage_status(payload, now=now)
        self.assertTrue(status.session_active)
        self.assertAlmostEqual(status.session_quota_left_pct, 87.5)
        self.assertEqual(status.seconds_until_session_reset, 3.5 * 3600)
        self.assertEqual(cas.format_duration(status.seconds_until_session_reset), "3h 30m 0s")

    def test_fallback_without_limits_array(self) -> None:
        now = datetime(2026, 12, 6, 10, 0, 0, tzinfo=timezone.utc)
        inactive_payload = {
            "five_hour": {"utilization": 0.0, "resets_at": None},
            "seven_day": {"utilization": 20.0, "resets_at": "2026-12-10T00:00:00+00:00"},
        }
        status_inactive = cas.parse_usage_status(inactive_payload, now=now)
        self.assertFalse(status_inactive.session_active)
        self.assertEqual(status_inactive.raw_source, "five_hour_fallback")

        active_payload = {
            "five_hour": {"utilization": 5.0, "resets_at": "2026-12-06T14:00:00+00:00"},
        }
        status_active = cas.parse_usage_status(active_payload, now=now)
        self.assertTrue(status_active.session_active)
        self.assertEqual(status_active.session_quota_left_pct, 95.0)

    def test_expired_reset_timestamp_marks_inactive(self) -> None:
        now = datetime(2026, 12, 6, 15, 0, 0, tzinfo=timezone.utc)
        payload = {
            "limits": [
                {
                    "kind": "session",
                    "percent": 50,
                    "resets_at": "2026-12-06T14:00:00+00:00",
                    "is_active": True,
                }
            ]
        }
        status = cas.parse_usage_status(payload, now=now)
        self.assertFalse(status.session_active)


class TestActiveHours(unittest.TestCase):
    def test_daytime_window(self) -> None:
        cfg = {"start": "07:00", "end": "23:00"}
        self.assertTrue(cas.is_within_active_hours(cfg, datetime(2026, 12, 6, 9, 30)))
        self.assertFalse(cas.is_within_active_hours(cfg, datetime(2026, 12, 6, 6, 59)))
        self.assertFalse(cas.is_within_active_hours(cfg, datetime(2026, 12, 6, 23, 0)))

    def test_overnight_window(self) -> None:
        cfg = {"start": "22:00", "end": "06:00"}
        self.assertTrue(cas.is_within_active_hours(cfg, datetime(2026, 12, 6, 23, 15)))
        self.assertTrue(cas.is_within_active_hours(cfg, datetime(2026, 12, 6, 3, 0)))
        self.assertFalse(cas.is_within_active_hours(cfg, datetime(2026, 12, 6, 12, 0)))

    def test_none_always_active(self) -> None:
        self.assertTrue(cas.is_within_active_hours(None, datetime(2026, 12, 6, 3, 0)))


class TestCheckCycle(unittest.TestCase):
    def _make_config(self, creds_path: Path, **overrides) -> dict:
        cfg = dict(cas.DEFAULT_CONFIG)
        cfg["credentials_path"] = str(creds_path)
        cfg["network_timeout_seconds"] = 2
        cfg.update(overrides)
        return cfg

    def test_inactive_session_triggers_haiku_ping(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            tmp_path = Path(tmp)
            state_dir = tmp_path / "state"
            creds = tmp_path / "creds.json"
            creds.write_text(json.dumps({"claudeAiOauth": {"accessToken": "tok"}}), encoding="utf-8")

            inactive_status = cas.QuotaStatus(
                checked_at=datetime(2026, 12, 6, 9, 0, tzinfo=timezone.utc),
                session_active=False,
                session_utilization_pct=0.0,
                session_quota_left_pct=100.0,
                session_resets_at=None,
                weekly_utilization_pct=20.0,
                weekly_quota_left_pct=80.0,
                weekly_resets_at=datetime(2026, 12, 10, 0, 0, tzinfo=timezone.utc),
            )
            active_status = cas.QuotaStatus(
                checked_at=datetime(2026, 12, 6, 9, 0, 3, tzinfo=timezone.utc),
                session_active=True,
                session_utilization_pct=1.0,
                session_quota_left_pct=99.0,
                session_resets_at=datetime(2026, 12, 6, 14, 0, tzinfo=timezone.utc),
                weekly_utilization_pct=20.0,
                weekly_quota_left_pct=80.0,
                weekly_resets_at=datetime(2026, 12, 10, 0, 0, tzinfo=timezone.utc),
            )

            with (
                mock.patch.object(cas, "wait_for_network", return_value=True),
                mock.patch.object(cas, "find_claude_binary", return_value="/fake/claude"),
                mock.patch.object(cas, "detect_claude_version", return_value="2.1.337"),
                mock.patch.object(
                    cas,
                    "query_quota_with_refresh",
                    side_effect=[inactive_status, active_status],
                ),
                mock.patch.object(cas, "send_haiku_ping", return_value=(True, "Hello!")) as ping_mock,
                mock.patch.object(cas.time, "sleep"),
            ):
                rc = cas.run_check_cycle(self._make_config(creds), state_dir)

            self.assertEqual(rc, 0)
            ping_mock.assert_called_once_with(
                claude_bin="/fake/claude",
                model="haiku",
                prompt="hi",
                timeout_seconds=90,
            )
            saved = cas.load_state(state_dir)
            assert saved is not None
            self.assertEqual(saved["last_action"], "pinged_session_started")
            self.assertTrue(saved["quota"]["session_active"])

    def test_active_session_does_not_ping(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            tmp_path = Path(tmp)
            state_dir = tmp_path / "state"
            creds = tmp_path / "creds.json"
            creds.write_text(json.dumps({"claudeAiOauth": {"accessToken": "tok"}}), encoding="utf-8")

            active_status = cas.QuotaStatus(
                checked_at=datetime(2026, 12, 6, 9, 0, tzinfo=timezone.utc),
                session_active=True,
                session_utilization_pct=15.0,
                session_quota_left_pct=85.0,
                session_resets_at=datetime(2026, 12, 6, 12, 0, tzinfo=timezone.utc),
                weekly_utilization_pct=20.0,
                weekly_quota_left_pct=80.0,
                weekly_resets_at=datetime(2026, 12, 10, 0, 0, tzinfo=timezone.utc),
            )

            with (
                mock.patch.object(cas, "wait_for_network", return_value=True),
                mock.patch.object(cas, "find_claude_binary", return_value="/fake/claude"),
                mock.patch.object(cas, "detect_claude_version", return_value="2.1.337"),
                mock.patch.object(cas, "query_quota_with_refresh", return_value=active_status),
                mock.patch.object(cas, "send_haiku_ping") as ping_mock,
            ):
                rc = cas.run_check_cycle(self._make_config(creds), state_dir)

            self.assertEqual(rc, 0)
            ping_mock.assert_not_called()
            saved = cas.load_state(state_dir)
            assert saved is not None
            self.assertEqual(saved["last_action"], "none")

    def test_weekly_exhausted_skips_ping(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            tmp_path = Path(tmp)
            state_dir = tmp_path / "state"
            creds = tmp_path / "creds.json"
            creds.write_text(json.dumps({"claudeAiOauth": {"accessToken": "tok"}}), encoding="utf-8")

            exhausted_status = cas.QuotaStatus(
                checked_at=datetime(2026, 12, 6, 9, 0, tzinfo=timezone.utc),
                session_active=False,
                session_utilization_pct=0.0,
                session_quota_left_pct=100.0,
                session_resets_at=None,
                weekly_utilization_pct=100.0,
                weekly_quota_left_pct=0.0,
                weekly_resets_at=datetime(2026, 12, 10, 0, 0, tzinfo=timezone.utc),
            )

            with (
                mock.patch.object(cas, "wait_for_network", return_value=True),
                mock.patch.object(cas, "find_claude_binary", return_value="/fake/claude"),
                mock.patch.object(cas, "detect_claude_version", return_value="2.1.337"),
                mock.patch.object(cas, "query_quota_with_refresh", return_value=exhausted_status),
                mock.patch.object(cas, "send_haiku_ping") as ping_mock,
            ):
                rc = cas.run_check_cycle(self._make_config(creds), state_dir)

            self.assertEqual(rc, 0)
            ping_mock.assert_not_called()
            saved = cas.load_state(state_dir)
            assert saved is not None
            self.assertEqual(saved["last_action"], "skipped_weekly_limit")


class TestLogRotation(unittest.TestCase):
    def test_log_file_enforces_size_and_backup_limit(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            state_dir = Path(tmp)
            # Passing 0 should be clamped to 4096 so logs can never grow unbounded
            with contextlib.redirect_stdout(io.StringIO()):
                cas.setup_logging(state_dir, max_bytes=0, backup_count=2)
                try:
                    for i in range(200):
                        cas.logger.info("log-entry-%03d %s", i, "x" * 100)
                finally:
                    for h in list(cas.logger.handlers):
                        h.close()
                    cas.logger.handlers.clear()

            log_files = sorted(state_dir.glob("daemon.log*"))
            # Active file + at most 2 rotated backups = 3 files max
            self.assertLessEqual(len(log_files), 3)
            self.assertGreaterEqual(len(log_files), 2)
            for lf in log_files:
                self.assertLessEqual(lf.stat().st_size, 4096 + 256)


if __name__ == "__main__":
    unittest.main()
