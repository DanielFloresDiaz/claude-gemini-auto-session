"""Unit tests for auto_session.gemini."""

from __future__ import annotations

import json
import tempfile
import unittest
from datetime import datetime, timedelta, timezone
from pathlib import Path
from unittest import mock

from auto_session import common, gemini


def _agy_usage_data(
    gemini_frac: float = 0.75,
    gemini_reset: str | None = "2026-12-06T12:15:41Z",
    gemini_weekly_frac: float = 0.75,
) -> dict:
    """Shape of `agy -p /usage --output-format json` -> command.data."""
    return {
        "description": "Within each group, models share a weekly limit and a 5-hour limit.",
        "groups": [
            {
                "name": "Gemini Models",
                "buckets": [
                    {
                        "id": "gemini-weekly",
                        "name": "Weekly Limit Remaining",
                        "window": "weekly",
                        "remaining_fraction": gemini_weekly_frac,
                        "reset_time": "2026-12-13T07:15:41Z",
                    },
                    {
                        "id": "gemini-5h",
                        "name": "Five Hour Limit Remaining",
                        "window": "5h",
                        "remaining_fraction": gemini_frac,
                        "reset_time": gemini_reset,
                    },
                ],
            },
            {
                "name": "Claude and GPT models",
                "buckets": [
                    {
                        "id": "3p-weekly",
                        "name": "Weekly Limit Remaining",
                        "window": "weekly",
                        "remaining_fraction": 0.8,
                        "reset_time": "2026-12-13T09:15:44Z",
                    },
                    {
                        "id": "3p-5h",
                        "name": "Five Hour Limit Remaining",
                        "window": "5h",
                        "remaining_fraction": 0.6,
                        "reset_time": "2026-12-06T14:15:44Z",
                    },
                ],
            },
        ],
    }


NOW = datetime(2026, 12, 6, 10, 0, tzinfo=timezone.utc)


class TestGeminiUsageParsing(unittest.TestCase):
    def test_parses_groups_and_active_window(self) -> None:
        groups = gemini.parse_agy_usage(_agy_usage_data(), now=NOW)
        self.assertEqual(set(groups), {"gemini", "3p"})
        g = groups["gemini"]
        self.assertEqual(g.name, "Gemini Models")
        self.assertTrue(g.session_active)
        assert g.five_hour is not None and g.weekly is not None
        self.assertAlmostEqual(g.five_hour.remaining_pct, 75.0)
        self.assertAlmostEqual(g.weekly.used_pct, 25.0)
        self.assertEqual(g.seconds_until_session_reset, 2 * 3600 + 15 * 60 + 41)
        d = g.to_dict()
        self.assertEqual(d["session_quota_left_pct"], 75.0)
        self.assertEqual(d["group"], "Gemini Models")

    def test_missing_or_past_reset_is_not_started(self) -> None:
        groups = gemini.parse_agy_usage(
            _agy_usage_data(gemini_frac=1.0, gemini_reset=None), now=NOW
        )
        self.assertFalse(groups["gemini"].session_active)
        groups = gemini.parse_agy_usage(
            _agy_usage_data(gemini_frac=1.0, gemini_reset="2026-12-06T09:00:00Z"),
            now=NOW,
        )
        self.assertFalse(groups["gemini"].session_active)

    def test_full_bucket_with_floating_reset_is_not_started(self) -> None:
        groups = gemini.parse_agy_usage(
            _agy_usage_data(gemini_frac=1.0, gemini_reset="2026-12-06T15:00:00Z"),
            now=NOW,
        )
        self.assertFalse(groups["gemini"].session_active)

    def test_full_floating_bucket_right_after_ping_is_active(self) -> None:
        groups = gemini.parse_agy_usage(
            _agy_usage_data(gemini_frac=1.0, gemini_reset="2026-12-06T14:59:58Z"),
            now=NOW,
            last_pings={"gemini": datetime(2026, 12, 6, 9, 59, 55, tzinfo=timezone.utc)},
        )
        self.assertTrue(groups["gemini"].session_active)

    def test_full_bucket_with_fixed_countdown_is_active(self) -> None:
        groups = gemini.parse_agy_usage(
            _agy_usage_data(gemini_frac=1.0, gemini_reset="2026-12-06T13:00:00Z"),
            now=NOW,
        )
        self.assertTrue(groups["gemini"].session_active)

    def test_previous_window_ping_does_not_keep_new_floating_window_active(self) -> None:
        # Mirrors Dec 12 09:00:50: previous window pinged at 04:00:53 (4h 59m 57s ago),
        # expired at 09:00:17, and backend rolled reset_time to 14:00:17 (4h 59m 27s away).
        now = datetime(2026, 12, 12, 8, 0, 50, tzinfo=timezone.utc)
        groups = gemini.parse_agy_usage(
            _agy_usage_data(gemini_frac=1.0, gemini_reset="2026-12-12T13:00:17Z"),
            now=now,
            last_pings={"gemini": datetime(2026, 12, 12, 3, 0, 53, tzinfo=timezone.utc)},
            prev_quotas={
                "gemini": {
                    "session_active": True,
                    "session_resets_at": "2026-12-12T08:00:17+00:00",
                }
            },
        )
        self.assertFalse(groups["gemini"].session_active)

    def test_rolled_over_full_bucket_after_prev_reset_is_not_started(self) -> None:
        # Mirrors Dec 12 15:30:28: previous window expired at 15:01:07, and 29m later
        # backend still holds phantom reset_time = 20:01:07 (4h 30m 38s away) at 100%.
        now = datetime(2026, 12, 12, 14, 30, 28, tzinfo=timezone.utc)
        groups = gemini.parse_agy_usage(
            _agy_usage_data(gemini_frac=1.0, gemini_reset="2026-12-12T19:01:07Z"),
            now=now,
            last_pings={"gemini": datetime(2026, 12, 12, 9, 0, 55, tzinfo=timezone.utc)},
            prev_quotas={
                "gemini": {
                    "session_active": True,
                    "session_resets_at": "2026-12-12T14:01:07+00:00",
                }
            },
        )
        self.assertFalse(groups["gemini"].session_active)

    def test_rolled_over_bucket_with_usage_is_active(self) -> None:
        now = datetime(2026, 12, 12, 14, 30, 28, tzinfo=timezone.utc)
        groups = gemini.parse_agy_usage(
            _agy_usage_data(gemini_frac=0.95, gemini_reset="2026-12-12T19:01:07Z"),
            now=now,
            last_pings={"gemini": datetime(2026, 12, 12, 9, 0, 55, tzinfo=timezone.utc)},
            prev_quotas={
                "gemini": {
                    "session_active": True,
                    "session_resets_at": "2026-12-12T14:01:07+00:00",
                }
            },
        )
        self.assertTrue(groups["gemini"].session_active)

    def test_prev_inactive_rolled_over_reset_stays_inactive_without_ping(self) -> None:
        # After a dry-run or failed ping saved session_active=False with the phantom reset,
        # the next check still treats that same 100%-full reset as not started.
        now = datetime(2026, 12, 12, 14, 35, 0, tzinfo=timezone.utc)
        groups = gemini.parse_agy_usage(
            _agy_usage_data(gemini_frac=1.0, gemini_reset="2026-12-12T19:01:07Z"),
            now=now,
            last_pings={"gemini": datetime(2026, 12, 12, 9, 0, 55, tzinfo=timezone.utc)},
            prev_quotas={
                "gemini": {
                    "session_active": False,
                    "session_resets_at": "2026-12-12T19:01:07+00:00",
                }
            },
        )
        self.assertFalse(groups["gemini"].session_active)

    def test_ongoing_active_window_rounding_back_to_full_stays_active(self) -> None:
        # Mid-window (before prev_reset_time), tiny ping usage can round back to 100%.
        now = datetime(2026, 12, 12, 10, 30, 50, tzinfo=timezone.utc)
        groups = gemini.parse_agy_usage(
            _agy_usage_data(gemini_frac=1.0, gemini_reset="2026-12-12T14:01:07Z"),
            now=now,
            last_pings={"gemini": datetime(2026, 12, 12, 9, 0, 55, tzinfo=timezone.utc)},
            prev_quotas={
                "gemini": {
                    "session_active": True,
                    "session_resets_at": "2026-12-12T14:01:07+00:00",
                }
            },
        )
        self.assertTrue(groups["gemini"].session_active)

    def test_tsv_fallback_parser(self) -> None:
        text = (
            "Gemini Models\tWeekly Limit Remaining\t75%\t2026-12-13T07:15:41Z\n"
            "Gemini Models\tFive Hour Limit Remaining\t0%\t2026-12-06T12:15:41Z\n"
            "Claude and GPT models\tFive Hour Limit Remaining\t62%\t2026-12-06T14:15:44Z\n"
        )
        groups = gemini.parse_agy_usage(gemini.parse_agy_usage_tsv(text), now=NOW)
        self.assertEqual(set(groups), {"gemini", "3p"})
        assert groups["gemini"].five_hour is not None
        self.assertEqual(groups["gemini"].five_hour.remaining_pct, 0.0)
        self.assertTrue(groups["gemini"].session_active)

    def test_fetch_agy_usage_parses_json_output(self) -> None:
        payload = {
            "status": "SUCCESS",
            "response": "...",
            "command": {"name": "usage", "data": _agy_usage_data()},
        }
        proc = mock.Mock(
            returncode=0, stdout="some log line\n" + json.dumps(payload) + "\n", stderr=""
        )
        with mock.patch.object(gemini.subprocess, "run", return_value=proc) as run_mock:
            data = gemini.fetch_agy_usage("/fake/agy", cwd="/tmp", timeout_seconds=30)
        self.assertEqual(len(data["groups"]), 2)
        cmd = run_mock.call_args.args[0]
        self.assertEqual(cmd[:3], ["/fake/agy", "-p", "/usage"])


class TestGeminiCycle(unittest.TestCase):
    def _config(self, **overrides) -> dict:
        cfg = dict(common.DEFAULT_CONFIG)
        cfg["network_timeout_seconds"] = 2
        cfg.update(overrides)
        return cfg

    def _run(self, usage_side_effect, ping_result=(True, "Hi!"), **cfg_overrides):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        state_dir = Path(tmp.name) / "state"
        with (
            mock.patch.object(gemini, "wait_for_network", return_value=True),
            mock.patch.object(gemini, "find_agy_binary", return_value="/fake/agy"),
            mock.patch.object(gemini, "fetch_agy_usage", side_effect=usage_side_effect),
            mock.patch.object(gemini, "send_agy_ping", return_value=ping_result) as ping_mock,
            mock.patch.object(gemini.time, "sleep"),
            mock.patch.object(gemini, "is_within_active_hours", return_value=True),
        ):
            rc = gemini.run_gemini_cycle(self._config(**cfg_overrides), state_dir)
        return rc, ping_mock, gemini.load_gemini_state(state_dir)

    def test_not_started_gemini_window_triggers_ping(self) -> None:
        now = datetime.now(timezone.utc)
        fresh = _agy_usage_data(gemini_frac=1.0, gemini_reset=None)
        started = _agy_usage_data(
            gemini_frac=0.999,
            gemini_reset=(now.replace(microsecond=0) + timedelta(hours=5)).isoformat(),
        )
        rc, ping_mock, saved = self._run([fresh, started])
        self.assertEqual(rc, 0)
        ping_mock.assert_called_once()
        self.assertEqual(ping_mock.call_args.kwargs["model"], "gemini-4-hydrogen-low")
        assert saved is not None
        self.assertEqual(saved["groups"]["gemini"]["last_action"], "pinged_session_started")
        self.assertTrue(saved["groups"]["gemini"]["quota"]["session_active"])
        self.assertIsNotNone(saved["groups"]["gemini"]["last_ping_at"])
        # Unmanaged third-party group is only monitored, never pinged.
        self.assertIsNone(saved["groups"]["3p"]["managed_model"])

    def test_active_gemini_window_does_not_ping(self) -> None:
        future = (datetime.now(timezone.utc) + timedelta(hours=2)).isoformat()
        rc, ping_mock, saved = self._run([_agy_usage_data(gemini_reset=future)])
        self.assertEqual(rc, 0)
        ping_mock.assert_not_called()
        assert saved is not None
        self.assertEqual(saved["groups"]["gemini"]["last_action"], "none")

    def test_rolled_over_phantom_window_triggers_ping_and_confirms_active(self) -> None:
        now = datetime.now(timezone.utc).replace(microsecond=0)
        prev_reset = now - timedelta(minutes=29)
        rolled_reset = prev_reset + timedelta(hours=5)
        old_ping = prev_reset - timedelta(hours=5)

        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        state_dir = Path(tmp.name) / "state"
        gemini.save_gemini_state(
            state_dir,
            {
                "groups": {
                    "gemini": {
                        "quota": {
                            "group": "Gemini Models",
                            "checked_at": (now - timedelta(minutes=30)).isoformat(),
                            "session_active": True,
                            "session_resets_at": prev_reset.isoformat(),
                        },
                        "managed_model": "gemini-4-hydrogen-low",
                        "last_action": "none",
                        "last_ping_at": old_ping.isoformat(),
                    }
                }
            },
        )
        rolled_usage = _agy_usage_data(
            gemini_frac=1.0, gemini_reset=rolled_reset.isoformat()
        )
        # Even if post-ping usage rounds to 100.0% and keeps the rolled reset_time,
        # confirmation must recognize the window as active because we just pinged.
        with (
            mock.patch.object(gemini, "wait_for_network", return_value=True),
            mock.patch.object(gemini, "find_agy_binary", return_value="/fake/agy"),
            mock.patch.object(
                gemini, "fetch_agy_usage", side_effect=[rolled_usage, rolled_usage]
            ),
            mock.patch.object(
                gemini, "send_agy_ping", return_value=(True, "Hi!")
            ) as ping_mock,
            mock.patch.object(gemini.time, "sleep"),
            mock.patch.object(gemini, "is_within_active_hours", return_value=True),
        ):
            rc = gemini.run_gemini_cycle(self._config(), state_dir)
        self.assertEqual(rc, 0)
        ping_mock.assert_called_once()
        saved = gemini.load_gemini_state(state_dir)
        assert saved is not None
        self.assertEqual(
            saved["groups"]["gemini"]["last_action"], "pinged_session_started"
        )
        self.assertTrue(saved["groups"]["gemini"]["quota"]["session_active"])

    def test_gemini_weekly_exhausted_skips_ping(self) -> None:
        rc, ping_mock, saved = self._run(
            [_agy_usage_data(gemini_frac=1.0, gemini_reset=None, gemini_weekly_frac=0.0)]
        )
        self.assertEqual(rc, 0)
        ping_mock.assert_not_called()
        assert saved is not None
        self.assertEqual(saved["groups"]["gemini"]["last_action"], "skipped_weekly_limit")

    def test_gemini_ping_failure_returns_error(self) -> None:
        rc, _ping_mock, saved = self._run(
            [_agy_usage_data(gemini_frac=1.0, gemini_reset=None)],
            ping_result=(False, "agy failed (rc=1): boom"),
        )
        self.assertEqual(rc, 1)
        assert saved is not None
        self.assertEqual(saved["groups"]["gemini"]["last_action"], "ping_failed")
        self.assertIn("boom", saved["last_error"])

    def test_print_gemini_status_separates_provider_level_error(self) -> None:
        import contextlib
        import io

        with tempfile.TemporaryDirectory() as tmp:
            state_dir = Path(tmp)
            gemini.save_gemini_state(
                state_dir,
                {
                    "groups": {
                        "gemini": {
                            "quota": {
                                "group": "Gemini Models",
                                "checked_at": "2026-12-07T14:30:39+00:00",
                                "session_active": False,
                                "session_utilization_pct": 0.0,
                                "session_quota_left_pct": 100.0,
                            },
                            "last_action": "none",
                        }
                    },
                    "last_error": "agy /usage failed (rc=1): Authentication required",
                    "last_error_at": "2026-12-07T17:36:46+00:00",
                },
            )
            buf = io.StringIO()
            with contextlib.redirect_stdout(buf):
                rc = gemini.print_gemini_status(self._config(), state_dir, live=False)
            self.assertEqual(rc, 0)
            out = buf.getvalue()
            self.assertIn("\n\nGemini Last Error At  :", out)
            self.assertIn("Gemini Last Error     : agy /usage failed", out)


if __name__ == "__main__":
    unittest.main()
