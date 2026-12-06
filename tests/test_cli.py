"""Unit tests for auto_session.cli (combined and per-provider entrypoints)."""

from __future__ import annotations

import tempfile
import unittest
from pathlib import Path
from unittest import mock

from auto_session import cli, common, gemini


class TestProviderResolution(unittest.TestCase):
    def test_explicit_and_override(self) -> None:
        cfg = dict(common.DEFAULT_CONFIG, providers=["Gemini"])
        self.assertEqual(cli.resolve_providers(cfg), ["gemini"])
        self.assertEqual(cli.resolve_providers(cfg, "claude"), ["claude"])
        self.assertEqual(cli.resolve_providers(cfg, "all"), ["claude", "gemini"])

    def test_auto_detects_available(self) -> None:
        cfg = dict(common.DEFAULT_CONFIG, providers="auto")
        with (
            mock.patch.object(cli, "is_claude_available", return_value=False),
            mock.patch.object(cli, "is_gemini_available", return_value=True),
        ):
            self.assertEqual(cli.resolve_providers(cfg), ["gemini"])


class TestMultiProviderOrchestration(unittest.TestCase):
    def test_gemini_query_failure_does_not_break_claude(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            state_dir = Path(tmp)
            cfg = dict(common.DEFAULT_CONFIG, providers=["gemini", "claude"])
            with (
                mock.patch.object(gemini, "wait_for_network", return_value=True),
                mock.patch.object(gemini, "find_agy_binary", return_value="/fake/agy"),
                mock.patch.object(gemini, "fetch_agy_usage", side_effect=RuntimeError("nope")),
                mock.patch.object(cli, "run_claude_cycle", return_value=0) as claude_mock,
            ):
                rc = cli.run_check_cycle(cfg, state_dir)
            self.assertEqual(rc, 1)
            claude_mock.assert_called_once()
            saved = gemini.load_gemini_state(state_dir)
            assert saved is not None
            self.assertIn("nope", saved["last_error"])

    def test_claude_main_runs_only_claude(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            state_dir = Path(tmp)
            with (
                mock.patch.object(cli, "run_claude_cycle", return_value=0) as c_mock,
                mock.patch.object(cli, "run_gemini_cycle", return_value=0) as g_mock,
            ):
                rc = cli.claude_main(["--state-dir", str(state_dir), "check", "--dry-run"])
            self.assertEqual(rc, 0)
            c_mock.assert_called_once()
            g_mock.assert_not_called()
            self.assertTrue((state_dir / "claude.log").exists())

    def test_gemini_main_runs_only_gemini(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            state_dir = Path(tmp)
            with (
                mock.patch.object(cli, "run_claude_cycle", return_value=0) as c_mock,
                mock.patch.object(cli, "run_gemini_cycle", return_value=0) as g_mock,
            ):
                rc = cli.gemini_main(["--state-dir", str(state_dir), "check", "--dry-run"])
            self.assertEqual(rc, 0)
            g_mock.assert_called_once()
            c_mock.assert_not_called()
            self.assertTrue((state_dir / "gemini.log").exists())

    def test_combined_main_respects_provider_flag_after_subcommand(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            state_dir = Path(tmp)
            with (
                mock.patch.object(cli, "run_claude_cycle", return_value=0) as c_mock,
                mock.patch.object(cli, "run_gemini_cycle", return_value=0) as g_mock,
            ):
                rc = cli.main(
                    ["--state-dir", str(state_dir), "check", "--dry-run", "--provider", "gemini"]
                )
            self.assertEqual(rc, 0)
            g_mock.assert_called_once()
            c_mock.assert_not_called()


if __name__ == "__main__":
    unittest.main()
