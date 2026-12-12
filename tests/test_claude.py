"""Unit tests for auto_session.claude."""

from __future__ import annotations

import io
import json
import os
import stat
import tempfile
import time
import unittest
import urllib.error
from datetime import datetime, timezone
from pathlib import Path
from unittest import mock

from auto_session import claude, common


class TestClaudeUsageParsing(unittest.TestCase):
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

        status = claude.parse_usage_status(payload, now=now)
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
        status = claude.parse_usage_status(payload, now=now)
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

        status = claude.parse_usage_status(payload, now=now)
        self.assertTrue(status.session_active)
        self.assertAlmostEqual(status.session_quota_left_pct, 87.5)
        self.assertEqual(status.seconds_until_session_reset, 3.5 * 3600)
        self.assertEqual(common.format_duration(status.seconds_until_session_reset), "3h 30m 0s")

    def test_fallback_without_limits_array(self) -> None:
        now = datetime(2026, 12, 6, 10, 0, 0, tzinfo=timezone.utc)
        inactive_payload = {
            "five_hour": {"utilization": 0.0, "resets_at": None},
            "seven_day": {"utilization": 20.0, "resets_at": "2026-12-10T00:00:00+00:00"},
        }
        status_inactive = claude.parse_usage_status(inactive_payload, now=now)
        self.assertFalse(status_inactive.session_active)
        self.assertEqual(status_inactive.raw_source, "five_hour_fallback")

        active_payload = {
            "five_hour": {"utilization": 5.0, "resets_at": "2026-12-06T14:00:00+00:00"},
        }
        status_active = claude.parse_usage_status(active_payload, now=now)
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
        status = claude.parse_usage_status(payload, now=now)
        self.assertFalse(status.session_active)


class TestClaudeCycle(unittest.TestCase):
    def _make_config(self, creds_path: Path, **overrides) -> dict:
        cfg = dict(common.DEFAULT_CONFIG)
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

            inactive_status = claude.QuotaStatus(
                checked_at=datetime(2026, 12, 6, 9, 0, tzinfo=timezone.utc),
                session_active=False,
                session_utilization_pct=0.0,
                session_quota_left_pct=100.0,
                session_resets_at=None,
                weekly_utilization_pct=20.0,
                weekly_quota_left_pct=80.0,
                weekly_resets_at=datetime(2026, 12, 10, 0, 0, tzinfo=timezone.utc),
            )
            active_status = claude.QuotaStatus(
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
                mock.patch.object(claude, "wait_for_network", return_value=True),
                mock.patch.object(claude, "find_claude_binary", return_value="/fake/claude"),
                mock.patch.object(claude, "detect_claude_version", return_value="2.1.337"),
                mock.patch.object(
                    claude,
                    "query_quota_with_refresh",
                    side_effect=[inactive_status, active_status],
                ),
                mock.patch.object(claude, "send_haiku_ping", return_value=(True, "Hello!")) as ping_mock,
                mock.patch.object(claude.time, "sleep"),
            ):
                rc = claude.run_claude_cycle(self._make_config(creds), state_dir)

            self.assertEqual(rc, 0)
            ping_mock.assert_called_once_with(
                claude_bin="/fake/claude",
                model="haiku",
                prompt="hi",
                timeout_seconds=90,
                cwd=str(state_dir),
            )
            saved = claude.load_claude_state(state_dir)
            assert saved is not None
            self.assertEqual(saved["last_action"], "pinged_session_started")
            self.assertTrue(saved["quota"]["session_active"])

    def test_active_session_does_not_ping(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            tmp_path = Path(tmp)
            state_dir = tmp_path / "state"
            creds = tmp_path / "creds.json"
            creds.write_text(json.dumps({"claudeAiOauth": {"accessToken": "tok"}}), encoding="utf-8")

            active_status = claude.QuotaStatus(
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
                mock.patch.object(claude, "wait_for_network", return_value=True),
                mock.patch.object(claude, "find_claude_binary", return_value="/fake/claude"),
                mock.patch.object(claude, "detect_claude_version", return_value="2.1.337"),
                mock.patch.object(claude, "query_quota_with_refresh", return_value=active_status),
                mock.patch.object(claude, "send_haiku_ping") as ping_mock,
            ):
                rc = claude.run_claude_cycle(self._make_config(creds), state_dir)

            self.assertEqual(rc, 0)
            ping_mock.assert_not_called()
            saved = claude.load_claude_state(state_dir)
            assert saved is not None
            self.assertEqual(saved["last_action"], "none")

    def test_weekly_exhausted_skips_ping(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            tmp_path = Path(tmp)
            state_dir = tmp_path / "state"
            creds = tmp_path / "creds.json"
            creds.write_text(json.dumps({"claudeAiOauth": {"accessToken": "tok"}}), encoding="utf-8")

            exhausted_status = claude.QuotaStatus(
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
                mock.patch.object(claude, "wait_for_network", return_value=True),
                mock.patch.object(claude, "find_claude_binary", return_value="/fake/claude"),
                mock.patch.object(claude, "detect_claude_version", return_value="2.1.337"),
                mock.patch.object(claude, "query_quota_with_refresh", return_value=exhausted_status),
                mock.patch.object(claude, "send_haiku_ping") as ping_mock,
            ):
                rc = claude.run_claude_cycle(self._make_config(creds), state_dir)

            self.assertEqual(rc, 0)
            ping_mock.assert_not_called()
            saved = claude.load_claude_state(state_dir)
            assert saved is not None
            self.assertEqual(saved["last_action"], "skipped_weekly_limit")

    def test_post_ping_retries_until_session_active(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            tmp_path = Path(tmp)
            state_dir = tmp_path / "state"
            creds = tmp_path / "creds.json"
            creds.write_text(json.dumps({"claudeAiOauth": {"accessToken": "tok"}}), encoding="utf-8")

            inactive_status = claude.QuotaStatus(
                checked_at=datetime(2026, 12, 6, 9, 0, tzinfo=timezone.utc),
                session_active=False,
                session_utilization_pct=0.0,
                session_quota_left_pct=100.0,
                session_resets_at=None,
                weekly_utilization_pct=20.0,
                weekly_quota_left_pct=80.0,
                weekly_resets_at=datetime(2026, 12, 10, 0, 0, tzinfo=timezone.utc),
            )
            active_status = claude.QuotaStatus(
                checked_at=datetime(2026, 12, 6, 9, 0, 6, tzinfo=timezone.utc),
                session_active=True,
                session_utilization_pct=0.0,
                session_quota_left_pct=100.0,
                session_resets_at=datetime(2026, 12, 6, 14, 0, tzinfo=timezone.utc),
                weekly_utilization_pct=20.0,
                weekly_quota_left_pct=80.0,
                weekly_resets_at=datetime(2026, 12, 10, 0, 0, tzinfo=timezone.utc),
            )

            with (
                mock.patch.object(claude, "wait_for_network", return_value=True),
                mock.patch.object(claude, "find_claude_binary", return_value="/fake/claude"),
                mock.patch.object(claude, "detect_claude_version", return_value="2.1.337"),
                mock.patch.object(
                    claude,
                    "query_quota_with_refresh",
                    side_effect=[inactive_status, inactive_status, active_status],
                ) as query_mock,
                mock.patch.object(claude, "send_haiku_ping", return_value=(True, "Hi!")),
                mock.patch.object(claude.time, "sleep") as sleep_mock,
            ):
                rc = claude.run_claude_cycle(self._make_config(creds), state_dir)

            self.assertEqual(rc, 0)
            self.assertEqual(query_mock.call_count, 3)
            self.assertEqual(sleep_mock.call_count, 2)
            saved = claude.load_claude_state(state_dir)
            assert saved is not None
            self.assertTrue(saved["quota"]["session_active"])


class TestClaudeOAuthRefresh(unittest.TestCase):
    def _mock_urlopen_response(self, payload: dict) -> mock.MagicMock:
        raw = json.dumps(payload).encode("utf-8")
        resp = mock.MagicMock()
        resp.read.return_value = raw
        resp.__enter__.return_value = resp
        resp.__exit__.return_value = False
        return resp

    def test_refresh_oauth_token_updates_credentials_atomically(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            creds = Path(tmp) / ".credentials.json"
            original = {
                "claudeAiOauth": {
                    "accessToken": "old-access",
                    "refreshToken": "old-refresh",
                    "expiresAt": 1000,
                    "scopes": ["user:inference", "user:profile"],
                    "subscriptionType": "pro",
                },
                "otherKey": "keep-me",
            }
            creds.write_text(json.dumps(original), encoding="utf-8")

            resp = self._mock_urlopen_response(
                {
                    "access_token": "new-access",
                    "refresh_token": "new-refresh",
                    "expires_in": 28800,
                }
            )
            with mock.patch.object(claude.urllib.request, "urlopen", return_value=resp) as urlopen_mock:
                before = time.time()
                token = claude.refresh_oauth_token(creds, claude_version="2.1.337")

            self.assertEqual(token, "new-access")
            req = urlopen_mock.call_args.args[0]
            self.assertEqual(req.full_url, claude.OAUTH_TOKEN_URL)
            self.assertEqual(req.get_method(), "POST")
            sent = json.loads(req.data.decode("utf-8"))
            self.assertEqual(sent["grant_type"], "refresh_token")
            self.assertEqual(sent["refresh_token"], "old-refresh")
            self.assertEqual(sent["client_id"], claude.OAUTH_CLIENT_ID)

            updated = json.loads(creds.read_text(encoding="utf-8"))
            self.assertEqual(updated["otherKey"], "keep-me")
            self.assertEqual(updated["claudeAiOauth"]["accessToken"], "new-access")
            self.assertEqual(updated["claudeAiOauth"]["refreshToken"], "new-refresh")
            self.assertEqual(updated["claudeAiOauth"]["scopes"], ["user:inference", "user:profile"])
            self.assertEqual(updated["claudeAiOauth"]["subscriptionType"], "pro")
            self.assertGreaterEqual(
                updated["claudeAiOauth"]["expiresAt"], int((before + 28790) * 1000)
            )
            mode = stat.S_IMODE(os.stat(creds).st_mode)
            self.assertEqual(mode, 0o600)

    def test_query_quota_refreshes_expired_token_proactively(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            creds = Path(tmp) / ".credentials.json"
            creds.write_text(
                json.dumps(
                    {
                        "claudeAiOauth": {
                            "accessToken": "expired-token",
                            "refreshToken": "rt-1",
                            "expiresAt": int((time.time() - 60) * 1000),
                        }
                    }
                ),
                encoding="utf-8",
            )
            usage_payload = {
                "five_hour": {"utilization": 10.0, "resets_at": "2099-01-01T00:00:00+00:00"}
            }
            with (
                mock.patch.object(claude, "refresh_oauth_token", return_value="fresh-token") as refresh_mock,
                mock.patch.object(claude, "fetch_usage_payload", return_value=usage_payload) as fetch_mock,
            ):
                status = claude.query_quota_with_refresh(creds, claude_version="2.1.337")

            self.assertTrue(status.session_active)
            refresh_mock.assert_called_once_with(creds, claude_version="2.1.337")
            fetch_mock.assert_called_once_with("fresh-token", claude_version="2.1.337")

    def test_query_quota_refreshes_once_on_401(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            creds = Path(tmp) / ".credentials.json"
            creds.write_text(
                json.dumps(
                    {
                        "claudeAiOauth": {
                            "accessToken": "stale-token",
                            "refreshToken": "rt-1",
                            "expiresAt": int((time.time() + 3600) * 1000),
                        }
                    }
                ),
                encoding="utf-8",
            )
            http_401 = urllib.error.HTTPError(
                claude.USAGE_API_URL, 401, "Unauthorized", {}, io.BytesIO(b"unauthorized")
            )
            usage_payload = {
                "five_hour": {"utilization": 5.0, "resets_at": "2099-01-01T00:00:00+00:00"}
            }
            with (
                mock.patch.object(claude, "refresh_oauth_token", return_value="fresh-token") as refresh_mock,
                mock.patch.object(
                    claude, "fetch_usage_payload", side_effect=[http_401, usage_payload]
                ) as fetch_mock,
            ):
                status = claude.query_quota_with_refresh(creds, claude_version="2.1.337")

            self.assertTrue(status.session_active)
            refresh_mock.assert_called_once_with(creds, claude_version="2.1.337")
            self.assertEqual(fetch_mock.call_count, 2)
            self.assertEqual(fetch_mock.call_args_list[0].args[0], "stale-token")
            self.assertEqual(fetch_mock.call_args_list[1].args[0], "fresh-token")

    def test_query_quota_on_401_uses_disk_token_if_another_process_refreshed(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            creds = Path(tmp) / ".credentials.json"
            creds.write_text(
                json.dumps(
                    {
                        "claudeAiOauth": {
                            "accessToken": "old-token",
                            "refreshToken": "rt-1",
                            "expiresAt": int((time.time() + 3600) * 1000),
                        }
                    }
                ),
                encoding="utf-8",
            )
            usage_payload = {
                "five_hour": {"utilization": 5.0, "resets_at": "2099-01-01T00:00:00+00:00"}
            }

            def fake_fetch(token: str, claude_version: str = "2.1.0") -> dict:
                if token == "old-token":
                    # Simulate another Claude process refreshing the file on disk concurrently
                    creds.write_text(
                        json.dumps({"claudeAiOauth": {"accessToken": "disk-fresh-token"}}),
                        encoding="utf-8",
                    )
                    raise urllib.error.HTTPError(
                        claude.USAGE_API_URL, 401, "Unauthorized", {}, io.BytesIO(b"unauthorized")
                    )
                return usage_payload

            with (
                mock.patch.object(claude, "refresh_oauth_token") as refresh_mock,
                mock.patch.object(claude, "fetch_usage_payload", side_effect=fake_fetch),
            ):
                status = claude.query_quota_with_refresh(creds, claude_version="2.1.337")

            self.assertTrue(status.session_active)
            refresh_mock.assert_not_called()

    def _write_creds(self, path: Path, access: str, expires_in_s: float, **extra) -> None:
        oauth = {
            "accessToken": access,
            "refreshToken": "rt-1",
            "expiresAt": int((time.time() + expires_in_s) * 1000),
        }
        oauth.update(extra)
        path.write_text(json.dumps({"claudeAiOauth": oauth}), encoding="utf-8")

    def test_refresh_oauth_token_sends_scopes_like_claude_cli(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            creds = Path(tmp) / ".credentials.json"
            self._write_creds(
                creds, "old", -60, scopes=["user:inference", "user:profile"]
            )
            resp = self._mock_urlopen_response({"access_token": "new", "expires_in": 3600})
            with mock.patch.object(claude.urllib.request, "urlopen", return_value=resp) as urlopen_mock:
                claude.refresh_oauth_token(creds, claude_version="2.1.337")

            sent = json.loads(urlopen_mock.call_args.args[0].data.decode("utf-8"))
            self.assertEqual(sent["scope"], "user:inference user:profile")

    def test_refresh_oauth_token_does_not_retry_429_in_process(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            creds = Path(tmp) / ".credentials.json"
            self._write_creds(creds, "old", -60)
            http_429 = urllib.error.HTTPError(
                claude.OAUTH_TOKEN_URL,
                429,
                "Too Many Requests",
                {"Retry-After": "120"},
                io.BytesIO(b'{"error":{"type":"rate_limit_error"}}'),
            )
            with (
                mock.patch.object(claude.urllib.request, "urlopen", side_effect=[http_429]) as urlopen_mock,
                mock.patch.object(claude.time, "sleep") as sleep_mock,
            ):
                with self.assertRaises(claude.OAuthRefreshError) as ctx:
                    claude.refresh_oauth_token(creds, claude_version="2.1.337")

            self.assertEqual(urlopen_mock.call_count, 1)
            sleep_mock.assert_not_called()
            self.assertEqual(ctx.exception.status, 429)
            self.assertEqual(ctx.exception.retry_after, 120.0)

    def test_refresh_oauth_token_retries_5xx_and_succeeds(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            creds = Path(tmp) / ".credentials.json"
            self._write_creds(creds, "old", -60)
            http_503 = urllib.error.HTTPError(
                claude.OAUTH_TOKEN_URL, 503, "Unavailable", {}, io.BytesIO(b"down")
            )
            ok_resp = self._mock_urlopen_response({"access_token": "retried", "expires_in": 3600})
            with (
                mock.patch.object(claude.urllib.request, "urlopen", side_effect=[http_503, ok_resp]),
                mock.patch.object(claude.time, "sleep") as sleep_mock,
            ):
                token = claude.refresh_oauth_token(creds, claude_version="2.1.337")

            self.assertEqual(token, "retried")
            sleep_mock.assert_called_once_with(claude.OAUTH_REFRESH_5XX_RETRY_DELAYS[0])

    def test_rate_limited_refresh_backs_off_across_runs(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            creds = Path(tmp) / ".credentials.json"
            state_dir = Path(tmp) / "state"
            self._write_creds(creds, "expired", -60)
            err = claude.OAuthRefreshError("HTTP 429", status=429, retry_after=None)

            with mock.patch.object(claude, "refresh_oauth_token", side_effect=err) as refresh_mock:
                with self.assertRaises(claude.OAuthRefreshError):
                    claude.query_quota_with_refresh(creds, "2.1.337", state_dir=state_dir)
                # Second run within the backoff window must not touch the endpoint.
                with self.assertRaises(claude.OAuthRefreshError) as ctx:
                    claude.query_quota_with_refresh(creds, "2.1.337", state_dir=state_dir)

            refresh_mock.assert_called_once()
            self.assertIn("backing off", str(ctx.exception))
            until = claude.get_refresh_backoff_until(state_dir)
            assert until is not None
            remaining = (until - datetime.now(timezone.utc)).total_seconds()
            self.assertGreater(remaining, claude.OAUTH_REFRESH_BACKOFF_BASE_SECONDS - 60)

    def test_backoff_still_uses_token_refreshed_on_disk(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            creds = Path(tmp) / ".credentials.json"
            state_dir = Path(tmp) / "state"
            self._write_creds(creds, "expired", -60)
            err = claude.OAuthRefreshError("HTTP 429", status=429)
            with mock.patch.object(claude, "refresh_oauth_token", side_effect=err):
                with self.assertRaises(claude.OAuthRefreshError):
                    claude.query_quota_with_refresh(creds, "2.1.337", state_dir=state_dir)

            # Claude Code refreshes the credentials on its own in the meantime.
            self._write_creds(creds, "cli-fresh", 3600)
            usage_payload = {
                "five_hour": {"utilization": 0.0, "resets_at": "2099-01-01T00:00:00+00:00"}
            }
            with (
                mock.patch.object(claude, "refresh_oauth_token") as refresh_mock,
                mock.patch.object(claude, "fetch_usage_payload", return_value=usage_payload) as fetch_mock,
            ):
                status = claude.query_quota_with_refresh(creds, "2.1.337", state_dir=state_dir)

            self.assertTrue(status.session_active)
            refresh_mock.assert_not_called()
            fetch_mock.assert_called_once_with("cli-fresh", claude_version="2.1.337")

    def test_successful_refresh_clears_backoff(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            creds = Path(tmp) / ".credentials.json"
            state_dir = Path(tmp) / "state"
            self._write_creds(creds, "expired", -60)
            # An expired backoff from an earlier failure.
            common.save_state(
                state_dir,
                {"consecutive_failures": 1, "blocked_until": "2000-01-01T00:00:00+00:00"},
                claude.OAUTH_REFRESH_STATE_FILE,
            )
            usage_payload = {
                "five_hour": {"utilization": 0.0, "resets_at": "2099-01-01T00:00:00+00:00"}
            }
            with (
                mock.patch.object(claude, "refresh_oauth_token", return_value="fresh"),
                mock.patch.object(claude, "fetch_usage_payload", return_value=usage_payload),
            ):
                claude.query_quota_with_refresh(creds, "2.1.337", state_dir=state_dir)

            self.assertFalse(common.load_state(state_dir, claude.OAUTH_REFRESH_STATE_FILE))


class TestClaudeTokenRenewalViaCli(unittest.TestCase):
    def _make_config(self, creds_path: Path, **overrides) -> dict:
        cfg = dict(common.DEFAULT_CONFIG)
        cfg["credentials_path"] = str(creds_path)
        cfg["network_timeout_seconds"] = 2
        cfg.update(overrides)
        return cfg

    def _active_status(self) -> claude.QuotaStatus:
        return claude.QuotaStatus(
            checked_at=datetime.now(timezone.utc),
            session_active=True,
            session_utilization_pct=0.0,
            session_quota_left_pct=100.0,
            session_resets_at=datetime(2099, 1, 1, tzinfo=timezone.utc),
            weekly_utilization_pct=20.0,
            weekly_quota_left_pct=80.0,
            weekly_resets_at=datetime(2099, 1, 1, tzinfo=timezone.utc),
        )

    def test_refresh_failure_delegates_token_renewal_to_cli_ping(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            tmp_path = Path(tmp)
            state_dir = tmp_path / "state"
            creds = tmp_path / "creds.json"
            creds.write_text(json.dumps({"claudeAiOauth": {"accessToken": "tok"}}), encoding="utf-8")
            with (
                mock.patch.object(claude, "wait_for_network", return_value=True),
                mock.patch.object(claude, "find_claude_binary", return_value="/fake/claude"),
                mock.patch.object(claude, "detect_claude_version", return_value="2.1.337"),
                mock.patch.object(
                    claude,
                    "query_quota_with_refresh",
                    side_effect=[
                        claude.OAuthRefreshError("HTTP 429", status=429),
                        self._active_status(),
                    ],
                ),
                mock.patch.object(claude, "send_haiku_ping", return_value=(True, "Hi!")) as ping_mock,
            ):
                rc = claude.run_claude_cycle(self._make_config(creds), state_dir)

            self.assertEqual(rc, 0)
            ping_mock.assert_called_once()
            saved = claude.load_claude_state(state_dir)
            assert saved is not None
            self.assertEqual(saved["last_action"], "pinged_token_renewal")
            self.assertIsNone(saved["last_error"])
            self.assertIsNotNone(saved["last_ping_at"])

    def test_refresh_failure_outside_active_hours_does_not_ping(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            tmp_path = Path(tmp)
            state_dir = tmp_path / "state"
            creds = tmp_path / "creds.json"
            creds.write_text(json.dumps({"claudeAiOauth": {"accessToken": "tok"}}), encoding="utf-8")
            with (
                mock.patch.object(claude, "wait_for_network", return_value=True),
                mock.patch.object(claude, "find_claude_binary", return_value="/fake/claude"),
                mock.patch.object(claude, "detect_claude_version", return_value="2.1.337"),
                mock.patch.object(
                    claude,
                    "query_quota_with_refresh",
                    side_effect=claude.OAuthRefreshError("HTTP 429", status=429),
                ),
                mock.patch.object(claude, "is_within_active_hours", return_value=False),
                mock.patch.object(claude, "send_haiku_ping") as ping_mock,
            ):
                rc = claude.run_claude_cycle(self._make_config(creds), state_dir)

            self.assertEqual(rc, 1)
            ping_mock.assert_not_called()
            saved = claude.load_claude_state(state_dir)
            assert saved is not None
            self.assertIn("HTTP 429", saved["last_error"])

if __name__ == "__main__":
    unittest.main()
