#!/usr/bin/env python3
"""Claude Auto-Session Daemon & CLI.

Checks Claude subscription quota and 5-hour session window status every 30 minutes
(including waking from Linux sleep mode via a systemd system timer with WakeSystem=true).
When the 5-hour session window has not started yet, sends a minimal request through the
Claude CLI using the Haiku model to start the 5-hour countdown window early.
"""

from __future__ import annotations

import argparse
import dataclasses
import fcntl
import glob
import json
import logging
import logging.handlers
import os
import re
import shutil
import signal
import socket
import subprocess
import sys
import time
import urllib.error
import urllib.request
from datetime import datetime, timezone
from pathlib import Path
from typing import Any

USAGE_API_URL = "https://api.anthropic.com/api/oauth/usage"
USAGE_API_HOST = "api.anthropic.com"
USAGE_API_PORT = 443
OAUTH_BETA_HEADER = "oauth-2025-04-20"

DEFAULT_CONFIG_PATH = Path.home() / ".config" / "claude-auto-session" / "config.json"
DEFAULT_STATE_DIR = Path.home() / ".local" / "state" / "claude-auto-session"
DEFAULT_CREDENTIALS_PATH = Path.home() / ".claude" / ".credentials.json"

DEFAULT_CONFIG: dict[str, Any] = {
    "interval_minutes": 30,
    "model": "haiku",
    "prompt": "hi",
    "claude_bin": None,
    "credentials_path": str(DEFAULT_CREDENTIALS_PATH),
    "network_timeout_seconds": 60,
    "cli_timeout_seconds": 90,
    "skip_if_weekly_percent_gte": 100.0,
    "active_hours": None,  # Optional: {"start": "07:00", "end": "23:00"}
    "dry_run": False,
    "log_max_bytes": 1 * 1024 * 1024,  # 1 MiB per log file
    "log_backup_count": 2,  # Keep at most 2 rotated backups (~3 MiB total max)
}

logger = logging.getLogger("claude_auto_session")


@dataclasses.dataclass
class QuotaStatus:
    """Parsed quota and session window status from Anthropic's OAuth usage API."""

    checked_at: datetime
    session_active: bool
    session_utilization_pct: float
    session_quota_left_pct: float
    session_resets_at: datetime | None
    weekly_utilization_pct: float | None
    weekly_quota_left_pct: float | None
    weekly_resets_at: datetime | None
    raw_source: str = "limits"

    @property
    def seconds_until_session_reset(self) -> float | None:
        if self.session_resets_at is None:
            return None
        return (self.session_resets_at - self.checked_at).total_seconds()

    @property
    def seconds_until_weekly_reset(self) -> float | None:
        if self.weekly_resets_at is None:
            return None
        return (self.weekly_resets_at - self.checked_at).total_seconds()

    def to_dict(self) -> dict[str, Any]:
        return {
            "checked_at": self.checked_at.isoformat(),
            "session_active": self.session_active,
            "session_utilization_pct": round(self.session_utilization_pct, 2),
            "session_quota_left_pct": round(self.session_quota_left_pct, 2),
            "session_resets_at": (
                self.session_resets_at.isoformat() if self.session_resets_at else None
            ),
            "time_until_session_reset": (
                format_duration(self.seconds_until_session_reset)
                if self.session_active and self.seconds_until_session_reset is not None
                else "not started"
            ),
            "weekly_utilization_pct": (
                round(self.weekly_utilization_pct, 2)
                if self.weekly_utilization_pct is not None
                else None
            ),
            "weekly_quota_left_pct": (
                round(self.weekly_quota_left_pct, 2)
                if self.weekly_quota_left_pct is not None
                else None
            ),
            "weekly_resets_at": (
                self.weekly_resets_at.isoformat() if self.weekly_resets_at else None
            ),
            "time_until_weekly_reset": (
                format_duration(self.seconds_until_weekly_reset)
                if self.seconds_until_weekly_reset is not None
                else None
            ),
            "raw_source": self.raw_source,
        }


def setup_logging(
    state_dir: Path,
    verbose: bool = False,
    max_bytes: int = 1 * 1024 * 1024,
    backup_count: int = 2,
) -> None:
    state_dir.mkdir(parents=True, exist_ok=True)
    log_path = state_dir / "daemon.log"

    # Enforce a hard non-zero size cap (RotatingFileHandler treats maxBytes=0 as unlimited).
    safe_max_bytes = max(4096, int(max_bytes))
    safe_backup_count = max(0, int(backup_count))

    level = logging.DEBUG if verbose else logging.INFO
    logger.setLevel(level)
    logger.handlers.clear()

    fmt = logging.Formatter(
        "%(asctime)s [%(levelname)s] %(message)s", datefmt="%Y-%m-%d %H:%M:%S"
    )

    stream_handler = logging.StreamHandler(sys.stdout)
    stream_handler.setFormatter(fmt)
    logger.addHandler(stream_handler)

    file_handler = logging.handlers.RotatingFileHandler(
        log_path,
        maxBytes=safe_max_bytes,
        backupCount=safe_backup_count,
        encoding="utf-8",
    )
    file_handler.setFormatter(fmt)
    logger.addHandler(file_handler)


def load_config(config_path: Path) -> dict[str, Any]:
    config = dict(DEFAULT_CONFIG)
    if config_path.exists():
        with config_path.open("r", encoding="utf-8") as f:
            user_cfg = json.load(f)
        if isinstance(user_cfg, dict):
            config.update(user_cfg)
    return config


def parse_iso_timestamp(value: str | None) -> datetime | None:
    if not value:
        return None
    normalized = value.replace("Z", "+00:00")
    dt = datetime.fromisoformat(normalized)
    if dt.tzinfo is None:
        dt = dt.replace(tzinfo=timezone.utc)
    return dt


def format_duration(seconds: float | None) -> str:
    if seconds is None:
        return "unknown"
    total = int(max(0, round(seconds)))
    days, rem = divmod(total, 86400)
    hours, rem = divmod(rem, 3600)
    minutes, secs = divmod(rem, 60)
    parts: list[str] = []
    if days:
        parts.append(f"{days}d")
    if hours or days:
        parts.append(f"{hours}h")
    if minutes or hours or days:
        parts.append(f"{minutes}m")
    parts.append(f"{secs}s")
    return " ".join(parts)


def format_local_time(dt: datetime | None) -> str:
    if dt is None:
        return "n/a"
    return dt.astimezone().strftime("%Y-%m-%d %H:%M:%S %Z")


def _version_sort_key(path_str: str) -> tuple[tuple[int, ...], float]:
    match = re.search(r"claude-code-(\d+(?:\.\d+)*)", path_str)
    version_tuple: tuple[int, ...] = ()
    if match:
        version_tuple = tuple(int(p) for p in match.group(1).split("."))
    try:
        mtime = os.path.getmtime(path_str)
    except OSError:
        mtime = 0.0
    return (version_tuple, mtime)


def find_claude_binary(explicit_path: str | None = None) -> str | None:
    """Locate the Claude Code CLI binary across PATH, standard dirs, and IDE extensions."""
    candidates_to_check: list[str] = []

    if explicit_path:
        candidates_to_check.append(os.path.expanduser(explicit_path))

    env_bin = os.environ.get("CLAUDE_BIN")
    if env_bin:
        candidates_to_check.append(os.path.expanduser(env_bin))

    which_bin = shutil.which("claude")
    if which_bin:
        candidates_to_check.append(which_bin)

    home = Path.home()
    candidates_to_check.extend(
        [
            str(home / ".local" / "bin" / "claude"),
            str(home / ".claude" / "local" / "claude"),
            "/usr/local/bin/claude",
            "/usr/bin/claude",
        ]
    )

    for path in candidates_to_check:
        if path and os.path.isfile(path) and os.access(path, os.X_OK):
            return path

    # Search IDE extension native binaries (Cursor, VS Code, Antigravity)
    extension_globs = [
        str(home / ".cursor" / "extensions" / "anthropic.claude-code-*" / "resources" / "native-binary" / "claude"),
        str(home / ".vscode" / "extensions" / "anthropic.claude-code-*" / "resources" / "native-binary" / "claude"),
        str(home / ".antigravity" / "extensions" / "anthropic.claude-code-*" / "resources" / "native-binary" / "claude"),
    ]
    found: list[str] = []
    for pattern in extension_globs:
        for match in glob.glob(pattern):
            if os.path.isfile(match) and os.access(match, os.X_OK):
                found.append(match)

    if found:
        found.sort(key=_version_sort_key, reverse=True)
        return found[0]

    return None


def detect_claude_version(claude_bin: str | None) -> str:
    """Return Claude CLI version string for the User-Agent header."""
    if not claude_bin:
        return "2.1.0"
    try:
        proc = subprocess.run(
            [claude_bin, "--version"],
            capture_output=True,
            text=True,
            timeout=10,
            check=False,
        )
        match = re.search(r"(\d+\.\d+\.\d+)", proc.stdout or "")
        if match:
            return match.group(1)
    except (OSError, subprocess.SubprocessError):
        pass
    return "2.1.0"


def wait_for_network(
    host: str = USAGE_API_HOST,
    port: int = USAGE_API_PORT,
    timeout_seconds: int = 60,
) -> bool:
    """Wait until TCP connectivity to Anthropic API is available (important after sleep wake)."""
    deadline = time.monotonic() + max(1, timeout_seconds)
    attempt = 0
    while True:
        attempt += 1
        try:
            with socket.create_connection((host, port), timeout=5):
                if attempt > 1:
                    logger.info("Network became reachable after %d attempts.", attempt)
                return True
        except OSError as exc:
            remaining = deadline - time.monotonic()
            if remaining <= 0:
                logger.error(
                    "Network unreachable (%s:%d) after %ds: %s",
                    host,
                    port,
                    timeout_seconds,
                    exc,
                )
                return False
            sleep_for = min(remaining, min(2.0 * attempt, 5.0))
            logger.debug("Waiting for network (%s); retrying in %.1fs...", exc, sleep_for)
            time.sleep(sleep_for)


def load_oauth_token(credentials_path: Path) -> tuple[str, int | None]:
    """Read Claude OAuth access token and expiresAt (epoch ms) from credentials file."""
    if not credentials_path.exists():
        raise FileNotFoundError(
            f"Claude credentials not found at {credentials_path}. Run 'claude auth login' first."
        )
    with credentials_path.open("r", encoding="utf-8") as f:
        data = json.load(f)
    oauth = data.get("claudeAiOauth")
    if not isinstance(oauth, dict) or not oauth.get("accessToken"):
        raise ValueError(f"Missing claudeAiOauth.accessToken in {credentials_path}")
    return str(oauth["accessToken"]), oauth.get("expiresAt")


def refresh_token_via_cli(claude_bin: str) -> None:
    """Invoke `claude auth status` to let Claude CLI refresh OAuth tokens if needed."""
    logger.info("Attempting to refresh OAuth token via Claude CLI...")
    try:
        subprocess.run(
            [claude_bin, "auth", "status"],
            capture_output=True,
            text=True,
            timeout=30,
            check=False,
        )
    except (OSError, subprocess.SubprocessError) as exc:
        logger.warning("Token refresh check via CLI failed: %s", exc)


def fetch_usage_payload(
    access_token: str,
    claude_version: str = "2.1.0",
    timeout: int = 20,
) -> dict[str, Any]:
    """Query Anthropic's OAuth usage endpoint and return decoded JSON."""
    req = urllib.request.Request(
        USAGE_API_URL,
        headers={
            "Authorization": f"Bearer {access_token}",
            "anthropic-beta": OAUTH_BETA_HEADER,
            "User-Agent": f"claude-code/{claude_version}",
            "Accept": "application/json",
            "Content-Type": "application/json",
        },
        method="GET",
    )
    with urllib.request.urlopen(req, timeout=timeout) as resp:
        return json.loads(resp.read().decode("utf-8"))


def parse_usage_status(
    payload: dict[str, Any], now: datetime | None = None
) -> QuotaStatus:
    """Parse session window active state, quota left, and reset timestamps."""
    checked_at = now or datetime.now(timezone.utc)
    if checked_at.tzinfo is None:
        checked_at = checked_at.replace(tzinfo=timezone.utc)

    five_hour = payload.get("five_hour") or {}
    seven_day = payload.get("seven_day") or {}
    limits = payload.get("limits")

    session_limit = None
    weekly_limit = None
    if isinstance(limits, list):
        for item in limits:
            if not isinstance(item, dict):
                continue
            if item.get("kind") == "session" or item.get("group") == "session":
                session_limit = item
            elif item.get("kind") == "weekly_all" or item.get("group") == "weekly":
                if weekly_limit is None:
                    weekly_limit = item

    # Determine session window state & utilization
    if session_limit is not None:
        raw_util = session_limit.get("percent_precise")
        if raw_util is None:
            raw_util = session_limit.get("percent")
        if raw_util is None:
            raw_util = five_hour.get("utilization_precise", five_hour.get("utilization", 0.0))
        session_util = float(raw_util or 0.0)
        session_resets_at = parse_iso_timestamp(
            session_limit.get("resets_at") or five_hour.get("resets_at")
        )
        raw_source = "limits"
    else:
        raw_util = five_hour.get("utilization_precise")
        if raw_util is None:
            raw_util = five_hour.get("utilization", 0.0)
        session_util = float(raw_util or 0.0)
        session_resets_at = parse_iso_timestamp(five_hour.get("resets_at"))
        raw_source = "five_hour_fallback"

    # A 5-hour session window is active whenever resets_at is present and in the future.
    # Note: Anthropic's `limits[].is_active` can remain `false` when utilization rounds to
    # 0.0% (e.g. right after a tiny Haiku ping), even though the 5-hour window is already
    # running with a fixed `resets_at` timestamp. When no window has started, `resets_at`
    # is null (or already in the past).
    session_active = session_resets_at is not None and session_resets_at > checked_at

    session_quota_left = max(0.0, 100.0 - session_util)

    # Determine weekly quota state
    weekly_util: float | None = None
    weekly_resets_at: datetime | None = None
    if weekly_limit is not None:
        raw_weekly = weekly_limit.get("percent_precise")
        if raw_weekly is None:
            raw_weekly = weekly_limit.get("percent")
        if raw_weekly is not None:
            weekly_util = float(raw_weekly)
        weekly_resets_at = parse_iso_timestamp(
            weekly_limit.get("resets_at") or seven_day.get("resets_at")
        )
    elif isinstance(seven_day, dict) and (
        seven_day.get("utilization_precise") is not None
        or seven_day.get("utilization") is not None
    ):
        raw_weekly = seven_day.get("utilization_precise")
        if raw_weekly is None:
            raw_weekly = seven_day.get("utilization")
        weekly_util = float(raw_weekly)
        weekly_resets_at = parse_iso_timestamp(seven_day.get("resets_at"))

    weekly_quota_left = (
        max(0.0, 100.0 - weekly_util) if weekly_util is not None else None
    )

    return QuotaStatus(
        checked_at=checked_at,
        session_active=session_active,
        session_utilization_pct=session_util,
        session_quota_left_pct=session_quota_left,
        session_resets_at=session_resets_at,
        weekly_utilization_pct=weekly_util,
        weekly_quota_left_pct=weekly_quota_left,
        weekly_resets_at=weekly_resets_at,
        raw_source=raw_source,
    )


def is_within_active_hours(
    active_hours: dict[str, str] | None, now_local: datetime | None = None
) -> bool:
    """Check whether current local time falls inside optional active_hours config."""
    if not active_hours:
        return True
    start_str = active_hours.get("start")
    end_str = active_hours.get("end")
    if not start_str or not end_str:
        return True

    now_dt = now_local or datetime.now().astimezone()
    start_h, start_m = (int(x) for x in start_str.split(":"))
    end_h, end_m = (int(x) for x in end_str.split(":"))
    now_mins = now_dt.hour * 60 + now_dt.minute
    start_mins = start_h * 60 + start_m
    end_mins = end_h * 60 + end_m

    if start_mins <= end_mins:
        return start_mins <= now_mins < end_mins
    # Overnight range, e.g. 22:00 -> 06:00
    return now_mins >= start_mins or now_mins < end_mins


def send_haiku_ping(
    claude_bin: str,
    model: str = "haiku",
    prompt: str = "hi",
    timeout_seconds: int = 90,
) -> tuple[bool, str]:
    """Send a minimal non-interactive request via Claude CLI using the Haiku model."""
    cmd = [
        claude_bin,
        "-p",
        prompt,
        "--model",
        model,
        "--no-session-persistence",
        "--tools",
        "",
        "--permission-prompts",
        "none",
        "--output-format",
        "text",
    ]
    logger.info("Starting Claude session window via CLI (%s, model=%s)...", claude_bin, model)
    try:
        proc = subprocess.run(
            cmd,
            capture_output=True,
            text=True,
            timeout=timeout_seconds,
            check=False,
        )
    except subprocess.TimeoutExpired:
        return False, f"Claude CLI timed out after {timeout_seconds}s"
    except OSError as exc:
        return False, f"Failed to execute Claude CLI: {exc}"

    stdout = (proc.stdout or "").strip()
    stderr = (proc.stderr or "").strip()
    if proc.returncode != 0:
        detail = stderr or stdout or f"exit code {proc.returncode}"
        return False, f"Claude CLI failed (rc={proc.returncode}): {detail[:300]}"

    snippet = stdout.splitlines()[0][:120] if stdout else "(empty response)"
    return True, snippet


def save_state(state_dir: Path, record: dict[str, Any]) -> None:
    state_dir.mkdir(parents=True, exist_ok=True)
    status_path = state_dir / "status.json"
    tmp_path = state_dir / "status.json.tmp"
    with tmp_path.open("w", encoding="utf-8") as f:
        json.dump(record, f, indent=2)
    tmp_path.replace(status_path)


def load_state(state_dir: Path) -> dict[str, Any] | None:
    status_path = state_dir / "status.json"
    if not status_path.exists():
        return None
    with status_path.open("r", encoding="utf-8") as f:
        return json.load(f)


def query_quota_with_refresh(
    credentials_path: Path,
    claude_bin: str | None,
    claude_version: str,
) -> QuotaStatus:
    """Fetch usage status; if token is expired or returns 401, refresh via CLI and retry once."""
    token, expires_at_ms = load_oauth_token(credentials_path)
    if expires_at_ms and time.time() * 1000 >= expires_at_ms and claude_bin:
        refresh_token_via_cli(claude_bin)
        token, _ = load_oauth_token(credentials_path)

    try:
        payload = fetch_usage_payload(token, claude_version=claude_version)
    except urllib.error.HTTPError as exc:
        if exc.code == 401 and claude_bin:
            logger.warning("Usage API returned 401; refreshing token and retrying...")
            refresh_token_via_cli(claude_bin)
            token, _ = load_oauth_token(credentials_path)
            payload = fetch_usage_payload(token, claude_version=claude_version)
        else:
            body = exc.read().decode("utf-8", errors="replace")[:300]
            raise RuntimeError(f"Usage API HTTP {exc.code}: {body}") from exc

    return parse_usage_status(payload)


def run_check_cycle(
    config: dict[str, Any],
    state_dir: Path,
    dry_run_override: bool = False,
) -> int:
    """Execute one full quota-check and optional session-start cycle."""
    state_dir.mkdir(parents=True, exist_ok=True)
    lock_path = state_dir / "run.lock"

    with lock_path.open("w", encoding="utf-8") as lock_file:
        try:
            fcntl.flock(lock_file.fileno(), fcntl.LOCK_EX | fcntl.LOCK_NB)
        except BlockingIOError:
            logger.info("Another claude-auto-session check is already running; skipping.")
            return 0

        if not wait_for_network(timeout_seconds=int(config["network_timeout_seconds"])):
            prev = load_state(state_dir) or {}
            prev["last_error"] = "Network unreachable after wake/check"
            prev["last_error_at"] = datetime.now(timezone.utc).isoformat()
            save_state(state_dir, prev)
            return 1

        claude_bin = find_claude_binary(config.get("claude_bin"))
        claude_version = detect_claude_version(claude_bin)
        credentials_path = Path(os.path.expanduser(str(config["credentials_path"])))

        try:
            status = query_quota_with_refresh(credentials_path, claude_bin, claude_version)
        except Exception as exc:
            logger.error("Failed to query Claude quota: %s", exc)
            prev = load_state(state_dir) or {}
            prev["last_error"] = str(exc)
            prev["last_error_at"] = datetime.now(timezone.utc).isoformat()
            save_state(state_dir, prev)
            return 1

        # Log current quota and reset countdown
        if status.session_active:
            logger.info(
                "Session window ACTIVE | Session quota left: %.1f%% (used %.1f%%) | "
                "Next reset in %s (%s) | Weekly quota left: %s",
                status.session_quota_left_pct,
                status.session_utilization_pct,
                format_duration(status.seconds_until_session_reset),
                format_local_time(status.session_resets_at),
                (
                    f"{status.weekly_quota_left_pct:.1f}%"
                    if status.weekly_quota_left_pct is not None
                    else "n/a"
                ),
            )
        else:
            logger.info(
                "Session window NOT STARTED | Session quota left: %.1f%% | "
                "Weekly quota left: %s (resets in %s)",
                status.session_quota_left_pct,
                (
                    f"{status.weekly_quota_left_pct:.1f}%"
                    if status.weekly_quota_left_pct is not None
                    else "n/a"
                ),
                format_duration(status.seconds_until_weekly_reset),
            )

        prev = load_state(state_dir) or {}
        action_taken = "none"
        ping_detail: str | None = None
        last_ping_at = prev.get("last_ping_at")
        dry_run = bool(dry_run_override or config.get("dry_run"))

        if not status.session_active:
            weekly_cap = float(config.get("skip_if_weekly_percent_gte", 100.0))
            if (
                status.weekly_utilization_pct is not None
                and status.weekly_utilization_pct >= weekly_cap
            ):
                action_taken = "skipped_weekly_limit"
                logger.warning(
                    "Weekly quota is %.1f%% (>= %.1f%%); skipping session ping.",
                    status.weekly_utilization_pct,
                    weekly_cap,
                )
            elif not is_within_active_hours(config.get("active_hours")):
                action_taken = "skipped_quiet_hours"
                logger.info("Outside configured active_hours; skipping session ping.")
            elif dry_run:
                action_taken = "dry_run_would_ping"
                logger.info(
                    "[DRY RUN] Would invoke '%s -p %r --model %s' to start session window.",
                    claude_bin or "claude",
                    config["prompt"],
                    config["model"],
                )
            elif not claude_bin:
                action_taken = "error_no_claude_cli"
                logger.error(
                    "Claude CLI binary not found! Install Claude Code CLI or set 'claude_bin' in %s.",
                    DEFAULT_CONFIG_PATH,
                )
                return 1
            else:
                ok, detail = send_haiku_ping(
                    claude_bin=claude_bin,
                    model=str(config["model"]),
                    prompt=str(config["prompt"]),
                    timeout_seconds=int(config["cli_timeout_seconds"]),
                )
                ping_detail = detail
                if not ok:
                    action_taken = "ping_failed"
                    logger.error("Session ping failed: %s", detail)
                    prev["last_error"] = detail
                    prev["last_error_at"] = datetime.now(timezone.utc).isoformat()
                    prev["last_action"] = action_taken
                    prev["quota"] = status.to_dict()
                    save_state(state_dir, prev)
                    return 1

                action_taken = "pinged_session_started"
                last_ping_at = datetime.now(timezone.utc).isoformat()
                logger.info("Haiku ping succeeded: %s", detail)

                # Re-query usage after a brief delay to record the new reset timestamp
                time.sleep(2)
                try:
                    status = query_quota_with_refresh(
                        credentials_path, claude_bin, claude_version
                    )
                    logger.info(
                        "Confirmed session window | Active: %s | Quota left: %.1f%% | "
                        "Resets in %s (%s)",
                        status.session_active,
                        status.session_quota_left_pct,
                        format_duration(status.seconds_until_session_reset),
                        format_local_time(status.session_resets_at),
                    )
                except Exception as exc:
                    logger.warning("Post-ping quota verification failed: %s", exc)

        record = {
            "quota": status.to_dict(),
            "last_action": action_taken,
            "last_ping_at": last_ping_at,
            "last_ping_detail": ping_detail,
            "claude_bin": claude_bin,
            "claude_version": claude_version,
            "last_error": None,
            "last_error_at": None,
        }
        save_state(state_dir, record)
        return 0


def print_status(config: dict[str, Any], state_dir: Path, live: bool = False) -> int:
    """Display human-readable status (either cached or live-queried) and systemd timer state."""
    if live:
        claude_bin = find_claude_binary(config.get("claude_bin"))
        claude_version = detect_claude_version(claude_bin)
        credentials_path = Path(os.path.expanduser(str(config["credentials_path"])))
        status = query_quota_with_refresh(credentials_path, claude_bin, claude_version)
        quota = status.to_dict()
        state = load_state(state_dir) or {}
    else:
        state = load_state(state_dir)
        if not state or "quota" not in state:
            print("No cached status yet. Run 'claude-auto-session status --live' or 'claude-auto-session check --dry-run'.")
            return 0
        quota = state["quota"]

    active_str = "ACTIVE" if quota.get("session_active") else "NOT STARTED"
    print(f"Claude Session Window : {active_str}")
    print(
        f"5-Hour Quota Left     : {quota.get('session_quota_left_pct')}% "
        f"(used {quota.get('session_utilization_pct')}%)"
    )
    if quota.get("session_active"):
        reset_dt = parse_iso_timestamp(quota.get("session_resets_at"))
        remaining = (
            (reset_dt - datetime.now(timezone.utc)).total_seconds() if reset_dt else None
        )
        print(
            f"Next Session Reset    : in {format_duration(remaining)} "
            f"({format_local_time(reset_dt)})"
        )
    else:
        print("Next Session Reset    : window not started yet (will start on next ping)")

    if quota.get("weekly_quota_left_pct") is not None:
        w_dt = parse_iso_timestamp(quota.get("weekly_resets_at"))
        w_rem = (w_dt - datetime.now(timezone.utc)).total_seconds() if w_dt else None
        print(
            f"7-Day Quota Left      : {quota.get('weekly_quota_left_pct')}% "
            f"(resets in {format_duration(w_rem)})"
        )

    print(f"Last Checked          : {format_local_time(parse_iso_timestamp(quota.get('checked_at')))}")
    if state.get("last_action"):
        print(f"Last Action           : {state['last_action']}")
    if state.get("last_ping_at"):
        print(f"Last Ping Sent        : {format_local_time(parse_iso_timestamp(state['last_ping_at']))}")
    if state.get("last_error"):
        print(f"Last Error            : {state['last_error']}")

    # Show systemd timer info if installed
    for scope_flag, label in [([], "system (WakeSystem)"), (["--user"], "user")]:
        proc = subprocess.run(
            ["systemctl", *scope_flag, "is-enabled", "claude-auto-session.timer"],
            capture_output=True,
            text=True,
            check=False,
        )
        if proc.returncode == 0:
            next_proc = subprocess.run(
                [
                    "systemctl",
                    *scope_flag,
                    "show",
                    "claude-auto-session.timer",
                    "-p",
                    "NextElapseUSecRealtime",
                    "-p",
                    "WakeSystem",
                    "--value",
                ],
                capture_output=True,
                text=True,
                check=False,
            )
            lines = [ln.strip() for ln in next_proc.stdout.splitlines() if ln.strip()]
            print(f"Systemd Timer         : enabled [{label}] ({', '.join(lines)})")
            break
    return 0


def run_daemon_loop(config: dict[str, Any], state_dir: Path, dry_run: bool) -> int:
    """Foreground daemon loop fallback (runs check every interval_minutes)."""
    stop = False

    def _handle_signal(signum: int, _frame: Any) -> None:
        nonlocal stop
        logger.info("Received signal %d; shutting down daemon loop.", signum)
        stop = True

    signal.signal(signal.SIGTERM, _handle_signal)
    signal.signal(signal.SIGINT, _handle_signal)

    interval_sec = max(60, int(config["interval_minutes"]) * 60)
    logger.info("Starting foreground daemon loop (interval=%ds).", interval_sec)
    while not stop:
        run_check_cycle(config, state_dir, dry_run_override=dry_run)
        slept = 0
        while not stop and slept < interval_sec:
            time.sleep(min(5, interval_sec - slept))
            slept += 5
    return 0


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        prog="claude-auto-session",
        description="Check Claude quota every 30m and start the 5h session window with Haiku when inactive.",
    )
    parser.add_argument(
        "--config",
        type=Path,
        default=DEFAULT_CONFIG_PATH,
        help=f"Path to JSON config file (default: {DEFAULT_CONFIG_PATH})",
    )
    parser.add_argument(
        "--state-dir",
        type=Path,
        default=DEFAULT_STATE_DIR,
        help=f"Directory for logs and status.json (default: {DEFAULT_STATE_DIR})",
    )
    parser.add_argument("-v", "--verbose", action="store_true", help="Enable debug logging")

    sub = parser.add_subparsers(dest="command")

    p_check = sub.add_parser("check", help="Run a single quota check and start session if inactive")
    p_check.add_argument("--dry-run", action="store_true", help="Check quota without sending a Haiku ping")

    p_status = sub.add_parser("status", help="Show quota, reset countdown, and timer status")
    p_status.add_argument("--live", action="store_true", help="Query live API instead of cached status")

    p_daemon = sub.add_parser("daemon", help="Run continuously in a foreground loop")
    p_daemon.add_argument("--dry-run", action="store_true", help="Never send real pings")

    return parser


def main(argv: list[str] | None = None) -> int:
    parser = build_parser()
    args = parser.parse_args(argv)
    config = load_config(args.config)
    cmd = args.command or "check"

    if cmd == "status":
        return print_status(config, args.state_dir, live=bool(args.live))

    setup_logging(
        args.state_dir,
        verbose=bool(args.verbose),
        max_bytes=int(config.get("log_max_bytes", 1 * 1024 * 1024)),
        backup_count=int(config.get("log_backup_count", 2)),
    )
    if cmd == "daemon":
        return run_daemon_loop(config, args.state_dir, dry_run=bool(args.dry_run))
    return run_check_cycle(config, args.state_dir, dry_run_override=bool(getattr(args, "dry_run", False)))


if __name__ == "__main__":
    sys.exit(main())
