"""Shared configuration, logging, locking, state I/O, and formatting helpers."""

from __future__ import annotations

import contextlib
import fcntl
import json
import logging
import logging.handlers
import socket
import subprocess
import sys
import time
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Iterator

KNOWN_PROVIDERS = ("claude", "gemini")

DEFAULT_CONFIG_PATH = (
    Path.home() / ".config" / "claude-gemini-auto-session" / "config.json"
)
LEGACY_CONFIG_PATH = Path.home() / ".config" / "claude-auto-session" / "config.json"
DEFAULT_STATE_DIR = (
    Path.home() / ".local" / "state" / "claude-gemini-auto-session"
)
DEFAULT_CREDENTIALS_PATH = Path.home() / ".claude" / ".credentials.json"

CLAUDE_STATE_FILE = "claude_status.json"
LEGACY_CLAUDE_STATE_FILE = "status.json"
GEMINI_STATE_FILE = "gemini_status.json"

DEFAULT_CONFIG: dict[str, Any] = {
    "interval_minutes": 30,
    # Which providers to manage in the combined CLI: "auto" (every detected provider),
    # or an explicit list such as ["claude", "gemini"].
    "providers": "auto",
    # Claude settings
    "model": "haiku",
    "prompt": "hi",
    "claude_bin": None,
    "credentials_path": str(DEFAULT_CREDENTIALS_PATH),
    # Gemini (Antigravity CLI) settings
    "gemini_bin": None,
    "gemini_prompt": "hi",
    # Antigravity quota group key (bucket id prefix from `agy /usage`) -> model used to
    # start that group's 5-hour window. Add e.g. "3p": "claude-sonnet-5-5-low" to also
    # start the "Claude and GPT models" window inside Antigravity.
    "gemini_groups": {"gemini": "gemini-4-hydrogen-low"},
    # Shared settings
    "network_timeout_seconds": 60,
    "cli_timeout_seconds": 90,
    "skip_if_weekly_percent_gte": 100.0,
    "active_hours": None,  # Optional: {"start": "07:00", "end": "23:00"}
    "dry_run": False,
    "log_max_bytes": 1 * 1024 * 1024,  # 1 MiB per log file
    "log_backup_count": 2,  # Keep at most 2 rotated backups (~3 MiB total max)
}

logger = logging.getLogger("auto_session")


def setup_logging(
    state_dir: Path,
    verbose: bool = False,
    max_bytes: int = 1 * 1024 * 1024,
    backup_count: int = 2,
    log_filename: str = "daemon.log",
) -> None:
    state_dir.mkdir(parents=True, exist_ok=True)
    log_path = state_dir / log_filename

    # Enforce a hard non-zero size cap (RotatingFileHandler treats maxBytes=0 as unlimited).
    safe_max_bytes = max(4096, int(max_bytes))
    safe_backup_count = max(0, int(backup_count))

    level = logging.DEBUG if verbose else logging.INFO
    logger.setLevel(level)
    for h in list(logger.handlers):
        h.close()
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
    resolved = config_path
    if not resolved.exists() and config_path == DEFAULT_CONFIG_PATH and LEGACY_CONFIG_PATH.exists():
        resolved = LEGACY_CONFIG_PATH
    if resolved.exists():
        with resolved.open("r", encoding="utf-8") as f:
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


def format_pct(value: float | None) -> str:
    return f"{value:.1f}%" if value is not None else "n/a"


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


def wait_for_network(
    host: str,
    port: int = 443,
    timeout_seconds: int = 60,
) -> bool:
    """Wait until TCP connectivity to `host:port` is available (important after sleep wake)."""
    deadline = time.monotonic() + max(1, timeout_seconds)
    attempt = 0
    while True:
        attempt += 1
        try:
            with socket.create_connection((host, port), timeout=5):
                if attempt > 1:
                    logger.info(
                        "Network became reachable (%s:%d) after %d attempts.",
                        host,
                        port,
                        attempt,
                    )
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


def save_state(state_dir: Path, record: dict[str, Any], filename: str) -> None:
    state_dir.mkdir(parents=True, exist_ok=True)
    status_path = state_dir / filename
    tmp_path = state_dir / f"{filename}.tmp"
    with tmp_path.open("w", encoding="utf-8") as f:
        json.dump(record, f, indent=2)
    tmp_path.replace(status_path)


def load_state(state_dir: Path, filename: str) -> dict[str, Any] | None:
    status_path = state_dir / filename
    if not status_path.exists():
        return None
    with status_path.open("r", encoding="utf-8") as f:
        return json.load(f)


@contextlib.contextmanager
def acquire_lock(state_dir: Path, lock_filename: str) -> Iterator[bool]:
    """Acquire a non-blocking advisory lock; yields True if acquired, False if busy."""
    state_dir.mkdir(parents=True, exist_ok=True)
    lock_path = state_dir / lock_filename
    with lock_path.open("w", encoding="utf-8") as lock_file:
        try:
            fcntl.flock(lock_file.fileno(), fcntl.LOCK_EX | fcntl.LOCK_NB)
        except BlockingIOError:
            yield False
            return
        yield True


def print_quota_block(title: str, quota: dict[str, Any], state: dict[str, Any]) -> None:
    now = datetime.now(timezone.utc)
    reset_dt = (
        parse_iso_timestamp(quota.get("session_resets_at"))
        if quota.get("session_active")
        else None
    )
    remaining = (reset_dt - now).total_seconds() if reset_dt else None
    window_expired = bool(
        quota.get("session_active") and remaining is not None and remaining <= 0
    )

    if window_expired:
        active_str = "EXPIRED (stale cache)"
    elif quota.get("session_active"):
        active_str = "ACTIVE"
    else:
        active_str = "NOT STARTED"

    print(f"{title + ' Session Window':<22}: {active_str}")
    print(
        f"5-Hour Quota Left     : {quota.get('session_quota_left_pct')}% "
        f"(used {quota.get('session_utilization_pct')}%)"
    )
    if window_expired:
        print(f"Next Session Reset    : expired ({format_local_time(reset_dt)})")
    elif quota.get("session_active"):
        print(
            f"Next Session Reset    : in {format_duration(remaining)} "
            f"({format_local_time(reset_dt)})"
        )
    else:
        print("Next Session Reset    : window not started yet (will start on next ping)")

    if quota.get("weekly_quota_left_pct") is not None:
        w_dt = parse_iso_timestamp(quota.get("weekly_resets_at"))
        w_rem = (w_dt - now).total_seconds() if w_dt else None
        if w_rem is not None and w_rem <= 0:
            w_detail = f"reset passed: {format_local_time(w_dt)}"
        else:
            w_detail = f"resets in {format_duration(w_rem)}"
        print(
            f"7-Day Quota Left      : {quota.get('weekly_quota_left_pct')}% "
            f"({w_detail})"
        )

    print(
        f"Last Checked          : "
        f"{format_local_time(parse_iso_timestamp(quota.get('checked_at')))}"
    )
    if state.get("last_action"):
        print(f"Last Action           : {state['last_action']}")
    if state.get("last_ping_at"):
        print(
            f"Last Ping Sent        : "
            f"{format_local_time(parse_iso_timestamp(state['last_ping_at']))}"
        )
    if state.get("last_error"):
        if state.get("last_error_at"):
            print(
                f"Last Error At         : "
                f"{format_local_time(parse_iso_timestamp(state['last_error_at']))}"
            )
        print(f"Last Error            : {state['last_error']}")


def print_timer_status(unit_names: list[str]) -> None:
    """Show systemd timer status for one or more timer unit names."""
    for unit in unit_names:
        for scope_flag, label in [([], "system (WakeSystem)"), (["--user"], "user")]:
            try:
                proc = subprocess.run(
                    ["systemctl", *scope_flag, "is-enabled", unit],
                    capture_output=True,
                    text=True,
                    check=False,
                )
            except OSError:
                return
            if proc.returncode == 0:
                next_proc = subprocess.run(
                    [
                        "systemctl",
                        *scope_flag,
                        "show",
                        unit,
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
                print(f"Systemd Timer ({unit}): enabled [{label}] ({', '.join(lines)})")
                break
