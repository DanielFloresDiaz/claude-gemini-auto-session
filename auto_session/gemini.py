"""Gemini provider: quota check via Antigravity CLI (`agy /usage`) and minimal session ping."""

from __future__ import annotations

import dataclasses
import json
import os
import re
import shutil
import subprocess
import time
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Any

from .common import (
    DEFAULT_CONFIG_PATH,
    GEMINI_STATE_FILE,
    acquire_lock,
    format_duration,
    format_local_time,
    format_pct,
    is_within_active_hours,
    load_state,
    logger,
    parse_iso_timestamp,
    print_quota_block,
    save_state,
    wait_for_network,
)

GEMINI_API_HOST = "cloudcode-pa.googleapis.com"
GEMINI_API_PORT = 443
GEMINI_WINDOW_SECONDS = 5 * 3600
GEMINI_LOCK_FILE = "gemini.lock"
GEMINI_TIMER_UNIT = "gemini-auto-session.timer"


@dataclasses.dataclass
class GeminiBucket:
    """One quota bucket (5-hour or weekly) of an Antigravity quota group."""

    id: str
    name: str
    window: str
    remaining_fraction: float | None
    reset_time: datetime | None

    @property
    def remaining_pct(self) -> float | None:
        if self.remaining_fraction is None:
            return None
        return max(0.0, min(100.0, self.remaining_fraction * 100.0))

    @property
    def used_pct(self) -> float | None:
        left = self.remaining_pct
        return None if left is None else 100.0 - left


@dataclasses.dataclass
class GeminiGroupStatus:
    """Parsed state of one Antigravity quota group (e.g. 'Gemini Models')."""

    key: str
    name: str
    checked_at: datetime
    session_active: bool
    five_hour: GeminiBucket | None
    weekly: GeminiBucket | None

    @property
    def seconds_until_session_reset(self) -> float | None:
        if self.five_hour is None or self.five_hour.reset_time is None:
            return None
        return (self.five_hour.reset_time - self.checked_at).total_seconds()

    @property
    def seconds_until_weekly_reset(self) -> float | None:
        if self.weekly is None or self.weekly.reset_time is None:
            return None
        return (self.weekly.reset_time - self.checked_at).total_seconds()

    def to_dict(self) -> dict[str, Any]:
        def _r(v: float | None) -> float | None:
            return round(v, 2) if v is not None else None

        fh, wk = self.five_hour, self.weekly
        return {
            "group": self.name,
            "checked_at": self.checked_at.isoformat(),
            "session_active": self.session_active,
            "session_utilization_pct": _r(fh.used_pct) if fh else None,
            "session_quota_left_pct": _r(fh.remaining_pct) if fh else None,
            "session_resets_at": (
                fh.reset_time.isoformat() if fh and fh.reset_time else None
            ),
            "time_until_session_reset": (
                format_duration(self.seconds_until_session_reset)
                if self.session_active and self.seconds_until_session_reset is not None
                else "not started"
            ),
            "weekly_utilization_pct": _r(wk.used_pct) if wk else None,
            "weekly_quota_left_pct": _r(wk.remaining_pct) if wk else None,
            "weekly_resets_at": (
                wk.reset_time.isoformat() if wk and wk.reset_time else None
            ),
            "time_until_weekly_reset": (
                format_duration(self.seconds_until_weekly_reset)
                if self.seconds_until_weekly_reset is not None
                else None
            ),
        }


def find_agy_binary(explicit_path: str | None = None) -> str | None:
    """Locate the Antigravity CLI (`agy`) binary."""
    candidates: list[str] = []
    if explicit_path:
        candidates.append(os.path.expanduser(explicit_path))
    env_bin = os.environ.get("AGY_BIN")
    if env_bin:
        candidates.append(os.path.expanduser(env_bin))
    which_bin = shutil.which("agy")
    if which_bin:
        candidates.append(which_bin)
    home = Path.home()
    candidates.extend(
        [
            str(home / ".local" / "bin" / "agy"),
            str(home / ".gemini" / "bin" / "agy"),
            "/usr/local/bin/agy",
            "/usr/bin/agy",
        ]
    )
    for path in candidates:
        if path and os.path.isfile(path) and os.access(path, os.X_OK):
            return path
    return None


def is_gemini_available(config: dict[str, Any]) -> bool:
    return find_agy_binary(config.get("gemini_bin")) is not None


def _agy_cwd(state_dir: Path) -> str:
    # agy treats its cwd as the workspace; use our own (home-owned) state directory so
    # pings never touch an arbitrary directory such as `/` when run from systemd.
    state_dir.mkdir(parents=True, exist_ok=True)
    return str(state_dir)


def _extract_json_object(text: str) -> dict[str, Any] | None:
    """Return the last JSON object found on its own line in `text` (agy may log noise)."""
    for line in reversed([ln.strip() for ln in text.splitlines() if ln.strip()]):
        if line.startswith("{") and line.endswith("}"):
            try:
                obj = json.loads(line)
            except json.JSONDecodeError:
                continue
            if isinstance(obj, dict):
                return obj
    try:
        obj = json.loads(text)
    except json.JSONDecodeError:
        return None
    return obj if isinstance(obj, dict) else None


def parse_agy_usage_tsv(text: str) -> dict[str, Any]:
    """Fallback parser for the plain-text `/usage` table:
    `<group>\\t<bucket name>\\t<NN%>\\t<reset ISO time>`."""
    groups: dict[str, dict[str, Any]] = {}
    for line in text.splitlines():
        parts = [p.strip() for p in line.split("\t")]
        if len(parts) < 3:
            continue
        group_name, bucket_name, pct = parts[0], parts[1], parts[2]
        m = re.match(r"^(\d+(?:\.\d+)?)%$", pct)
        if not m:
            continue
        lname = bucket_name.lower()
        window = (
            "5h"
            if ("five hour" in lname or "5-hour" in lname or "5h" in lname)
            else ("weekly" if "week" in lname else lname)
        )
        grp = groups.setdefault(group_name, {"name": group_name, "buckets": []})
        grp["buckets"].append(
            {
                "name": bucket_name,
                "window": window,
                "remaining_fraction": float(m.group(1)) / 100.0,
                "reset_time": parts[3] if len(parts) > 3 and parts[3] else None,
            }
        )
    return {"groups": list(groups.values())}


def fetch_agy_usage(agy_bin: str, cwd: str, timeout_seconds: int = 60) -> dict[str, Any]:
    """Run `agy -p /usage --output-format json` (no model call, no tokens) and return its data."""
    cmd = [
        agy_bin,
        "-p",
        "/usage",
        "--output-format",
        "json",
        "--print-timeout",
        f"{max(5, timeout_seconds - 5)}s",
    ]
    try:
        proc = subprocess.run(
            cmd,
            capture_output=True,
            text=True,
            timeout=timeout_seconds,
            cwd=cwd,
            check=False,
        )
    except subprocess.TimeoutExpired as exc:
        raise RuntimeError(f"agy /usage timed out after {timeout_seconds}s") from exc

    stdout = proc.stdout or ""
    if proc.returncode != 0:
        detail = (
            (proc.stderr or "").strip()
            or stdout.strip()
            or f"exit code {proc.returncode}"
        )
        raise RuntimeError(f"agy /usage failed (rc={proc.returncode}): {detail[:300]}")

    obj = _extract_json_object(stdout)
    if obj is None:
        data = parse_agy_usage_tsv(stdout)
        if data["groups"]:
            return data
        raise RuntimeError(f"Could not parse agy /usage output: {stdout.strip()[:300]}")
    if obj.get("status") not in (None, "SUCCESS"):
        raise RuntimeError(
            f"agy /usage returned status {obj.get('status')}: {str(obj)[:300]}"
        )
    data = (obj.get("command") or {}).get("data")
    if isinstance(data, dict) and isinstance(data.get("groups"), list):
        return data
    data = parse_agy_usage_tsv(str(obj.get("response") or ""))
    if data["groups"]:
        return data
    raise RuntimeError(f"agy /usage returned no quota groups: {str(obj)[:300]}")


def _group_key(group: dict[str, Any]) -> str:
    """Derive a stable key for a quota group: bucket id prefix ('gemini', '3p') or slug."""
    for bucket in group.get("buckets") or []:
        bid = str(bucket.get("id") or "")
        m = re.match(r"^(.+?)-(5h|weekly|daily)$", bid)
        if m:
            return m.group(1)
    name = str(group.get("name") or "").lower()
    if name.startswith("gemini"):
        return "gemini"
    if "claude" in name or "gpt" in name:
        return "3p"
    return re.sub(r"[^a-z0-9]+", "-", name).strip("-") or "unknown"


def is_gemini_window_active(
    bucket: GeminiBucket | None,
    now: datetime,
    last_ping_at: datetime | None = None,
    window_seconds: int = GEMINI_WINDOW_SECONDS,
    prev_reset_time: datetime | None = None,
    prev_active: bool | None = None,
) -> bool:
    """Decide whether a 5-hour bucket's window is running.

    Observed `agy /usage` semantics:
    - The window (and its fixed `reset_time`) starts with the first request; afterwards
      `reset_time` stays fixed and counts down.
    - An untouched window is "not started" when `reset_time` is missing / in the past, or
      when the bucket is completely full and `reset_time` floats at `now + 5h`.
    - When a previous window expires at `prev_reset_time`, the backend temporarily rolls
      `reset_time` forward to `prev_reset_time + 5h` with 100% quota remaining for ~30–60m
      before clearing it. If `prev_reset_time <= now` and the bucket is still 100% full
      with no ping since `prev_reset_time`, that rolled-over window is not started yet.
    - A full bucket right after our own ping for *this* window (usage rounded to 0) still
      counts as active.
    """
    if bucket is None or bucket.reset_time is None or bucket.reset_time <= now:
        return False
    if bucket.remaining_fraction is not None and bucket.remaining_fraction >= 0.9999:
        until_reset = (bucket.reset_time - now).total_seconds()
        window_start = bucket.reset_time - timedelta(seconds=window_seconds)
        pinged_this_window = (
            last_ping_at is not None
            and last_ping_at <= now
            and last_ping_at >= window_start - timedelta(seconds=120)
            and (
                prev_reset_time is None
                or prev_reset_time > now
                or last_ping_at >= prev_reset_time
            )
        )
        if abs(until_reset - window_seconds) <= 120:
            return pinged_this_window
        if (
            prev_reset_time is not None
            and prev_reset_time <= now
            and bucket.reset_time > prev_reset_time
            and not pinged_this_window
        ):
            return False
        if (
            prev_active is False
            and prev_reset_time is not None
            and abs((bucket.reset_time - prev_reset_time).total_seconds()) <= 120
            and not pinged_this_window
        ):
            return False
    return True


def parse_agy_usage(
    data: dict[str, Any],
    now: datetime | None = None,
    last_pings: dict[str, datetime | None] | None = None,
    prev_quotas: dict[str, dict[str, Any]] | None = None,
) -> dict[str, GeminiGroupStatus]:
    """Parse `agy /usage` data into per-group statuses keyed by group key."""
    checked_at = now or datetime.now(timezone.utc)
    if checked_at.tzinfo is None:
        checked_at = checked_at.replace(tzinfo=timezone.utc)
    last_pings = last_pings or {}
    prev_quotas = prev_quotas or {}
    result: dict[str, GeminiGroupStatus] = {}
    for group in data.get("groups") or []:
        if not isinstance(group, dict):
            continue
        key = _group_key(group)
        five_hour: GeminiBucket | None = None
        weekly: GeminiBucket | None = None
        for raw in group.get("buckets") or []:
            if not isinstance(raw, dict):
                continue
            frac = raw.get("remaining_fraction")
            bucket = GeminiBucket(
                id=str(raw.get("id") or ""),
                name=str(raw.get("name") or ""),
                window=str(raw.get("window") or ""),
                remaining_fraction=float(frac) if frac is not None else None,
                reset_time=parse_iso_timestamp(raw.get("reset_time")),
            )
            if bucket.window == "5h" or bucket.id.endswith("-5h"):
                five_hour = bucket
            elif bucket.window == "weekly" or bucket.id.endswith("-weekly"):
                weekly = bucket
        prev_q = prev_quotas.get(key) or {}
        prev_reset_time = parse_iso_timestamp(prev_q.get("session_resets_at"))
        prev_active = (
            prev_q.get("session_active")
            if isinstance(prev_q.get("session_active"), bool)
            else None
        )
        result[key] = GeminiGroupStatus(
            key=key,
            name=str(group.get("name") or key),
            checked_at=checked_at,
            session_active=is_gemini_window_active(
                five_hour,
                checked_at,
                last_pings.get(key),
                prev_reset_time=prev_reset_time,
                prev_active=prev_active,
            ),
            five_hour=five_hour,
            weekly=weekly,
        )
    return result


def send_agy_ping(
    agy_bin: str,
    model: str,
    prompt: str,
    cwd: str,
    timeout_seconds: int = 90,
) -> tuple[bool, str]:
    """Send a minimal non-interactive request via the Antigravity CLI."""
    cmd = [
        agy_bin,
        "-p",
        prompt,
        "--model",
        model,
        "--disable-slash-commands",
        "--output-format",
        "json",
        "--print-timeout",
        f"{max(5, timeout_seconds - 5)}s",
    ]
    logger.info(
        "[gemini] Starting session window via agy (%s, model=%s)...", agy_bin, model
    )
    try:
        proc = subprocess.run(
            cmd,
            capture_output=True,
            text=True,
            timeout=timeout_seconds,
            cwd=cwd,
            check=False,
        )
    except subprocess.TimeoutExpired:
        return False, f"agy timed out after {timeout_seconds}s"
    except OSError as exc:
        return False, f"Failed to execute agy: {exc}"

    stdout = (proc.stdout or "").strip()
    stderr = (proc.stderr or "").strip()
    if proc.returncode != 0:
        detail = stderr or stdout or f"exit code {proc.returncode}"
        return False, f"agy failed (rc={proc.returncode}): {detail[:300]}"
    obj = _extract_json_object(stdout)
    if obj is not None:
        if obj.get("status") not in (None, "SUCCESS"):
            return False, f"agy returned status {obj.get('status')}: {str(obj)[:300]}"
        response = str(obj.get("response") or "").strip()
    else:
        response = stdout
    snippet = response.splitlines()[0][:120] if response else "(empty response)"
    return True, snippet


def load_gemini_state(state_dir: Path) -> dict[str, Any] | None:
    return load_state(state_dir, GEMINI_STATE_FILE)


def save_gemini_state(state_dir: Path, record: dict[str, Any]) -> None:
    save_state(state_dir, record, GEMINI_STATE_FILE)


def run_gemini_cycle(
    config: dict[str, Any],
    state_dir: Path,
    dry_run: bool = False,
) -> int:
    """Execute one Gemini (Antigravity) quota-check and optional session-start cycle."""
    with acquire_lock(state_dir, GEMINI_LOCK_FILE) as acquired:
        if not acquired:
            logger.info("[gemini] Another check is already running; skipping.")
            return 0

        prev = load_gemini_state(state_dir) or {}
        prev_groups: dict[str, Any] = prev.get("groups") or {}

        def _fail(msg: str) -> int:
            logger.error("[gemini] %s", msg)
            prev["last_error"] = msg
            prev["last_error_at"] = datetime.now(timezone.utc).isoformat()
            save_gemini_state(state_dir, prev)
            return 1

        if not wait_for_network(
            host=GEMINI_API_HOST,
            port=GEMINI_API_PORT,
            timeout_seconds=int(config["network_timeout_seconds"]),
        ):
            return _fail("Network unreachable after wake/check")

        agy_bin = find_agy_binary(config.get("gemini_bin"))
        if not agy_bin:
            return _fail(
                f"Antigravity CLI 'agy' not found. Install it or set 'gemini_bin' in {DEFAULT_CONFIG_PATH}."
            )
        cwd = _agy_cwd(state_dir)
        timeout = int(config["cli_timeout_seconds"])

        def _last_pings() -> dict[str, datetime | None]:
            return {
                k: parse_iso_timestamp((v or {}).get("last_ping_at"))
                for k, v in prev_groups.items()
            }

        def _prev_quotas() -> dict[str, dict[str, Any]]:
            return {
                k: dict((v or {}).get("quota") or {})
                for k, v in prev_groups.items()
            }

        try:
            groups = parse_agy_usage(
                fetch_agy_usage(agy_bin, cwd, timeout),
                last_pings=_last_pings(),
                prev_quotas=_prev_quotas(),
            )
        except Exception as exc:
            return _fail(f"Failed to query Gemini quota: {exc}")

        targets: dict[str, str] = dict(config.get("gemini_groups") or {})
        weekly_cap = float(config.get("skip_if_weekly_percent_gte", 100.0))
        rc = 0
        new_groups: dict[str, Any] = {}
        pinged_any = False

        for key, status in groups.items():
            g_prev = prev_groups.get(key) or {}
            action = "none"
            ping_detail: str | None = None
            last_ping_at = g_prev.get("last_ping_at")
            model = targets.get(key)

            if status.session_active:
                logger.info(
                    "[gemini] %s: window ACTIVE | 5h quota left: %s | Next reset in %s (%s) | "
                    "Weekly quota left: %s",
                    status.name,
                    format_pct(status.five_hour.remaining_pct if status.five_hour else None),
                    format_duration(status.seconds_until_session_reset),
                    format_local_time(
                        status.five_hour.reset_time if status.five_hour else None
                    ),
                    format_pct(status.weekly.remaining_pct if status.weekly else None),
                )
            else:
                logger.info(
                    "[gemini] %s: window NOT STARTED | 5h quota left: %s | Weekly quota left: %s "
                    "(resets in %s)",
                    status.name,
                    format_pct(status.five_hour.remaining_pct if status.five_hour else None),
                    format_pct(status.weekly.remaining_pct if status.weekly else None),
                    format_duration(status.seconds_until_weekly_reset),
                )
                weekly_used = status.weekly.used_pct if status.weekly else None
                if not model:
                    action = "not_managed"
                elif weekly_used is not None and weekly_used >= weekly_cap:
                    action = "skipped_weekly_limit"
                    logger.warning(
                        "[gemini] %s: weekly quota used %.1f%% (>= %.1f%%); skipping ping.",
                        status.name,
                        weekly_used,
                        weekly_cap,
                    )
                elif not is_within_active_hours(config.get("active_hours")):
                    action = "skipped_quiet_hours"
                    logger.info("[gemini] Outside configured active_hours; skipping ping.")
                elif dry_run:
                    action = "dry_run_would_ping"
                    logger.info(
                        "[gemini] [DRY RUN] Would invoke '%s -p %r --model %s' to start the %s window.",
                        agy_bin,
                        config.get("gemini_prompt", "hi"),
                        model,
                        status.name,
                    )
                else:
                    ok, ping_detail = send_agy_ping(
                        agy_bin=agy_bin,
                        model=model,
                        prompt=str(config.get("gemini_prompt", "hi")),
                        cwd=cwd,
                        timeout_seconds=timeout,
                    )
                    if ok:
                        action = "pinged_session_started"
                        last_ping_at = datetime.now(timezone.utc).isoformat()
                        pinged_any = True
                        logger.info(
                            "[gemini] %s ping succeeded: %s", status.name, ping_detail
                        )
                    else:
                        action = "ping_failed"
                        rc = 1
                        logger.error(
                            "[gemini] %s ping failed: %s", status.name, ping_detail
                        )

            new_groups[key] = {
                "quota": status.to_dict(),
                "managed_model": model,
                "last_action": action,
                "last_ping_at": last_ping_at,
                "last_ping_detail": (
                    ping_detail if ping_detail is not None else g_prev.get("last_ping_detail")
                ),
            }

        for key in targets:
            if key not in groups:
                logger.warning(
                    "[gemini] Configured group %r not reported by agy /usage (known: %s).",
                    key,
                    ", ".join(groups) or "none",
                )

        if pinged_any:
            time.sleep(2)
            prev_groups = new_groups
            try:
                confirmed = parse_agy_usage(
                    fetch_agy_usage(agy_bin, cwd, timeout),
                    last_pings=_last_pings(),
                    prev_quotas=_prev_quotas(),
                )
                for key, status in confirmed.items():
                    if key in new_groups:
                        new_groups[key]["quota"] = status.to_dict()
                    if (
                        new_groups.get(key, {}).get("last_action")
                        == "pinged_session_started"
                    ):
                        logger.info(
                            "[gemini] Confirmed %s window | Active: %s | 5h quota left: %s | "
                            "Resets in %s (%s)",
                            status.name,
                            status.session_active,
                            format_pct(
                                status.five_hour.remaining_pct if status.five_hour else None
                            ),
                            format_duration(status.seconds_until_session_reset),
                            format_local_time(
                                status.five_hour.reset_time if status.five_hour else None
                            ),
                        )
            except Exception as exc:
                logger.warning("[gemini] Post-ping quota verification failed: %s", exc)

        record: dict[str, Any] = {
            "groups": new_groups,
            "agy_bin": agy_bin,
            "last_error": None,
            "last_error_at": None,
        }
        if rc:
            failed = [
                k for k, v in new_groups.items() if v["last_action"] == "ping_failed"
            ]
            record["last_error"] = "; ".join(
                f"{k}: {new_groups[k]['last_ping_detail']}" for k in failed
            )
            record["last_error_at"] = datetime.now(timezone.utc).isoformat()
        save_gemini_state(state_dir, record)
        return rc


def print_gemini_status(
    config: dict[str, Any], state_dir: Path, live: bool = False
) -> int:
    state = load_gemini_state(state_dir) or {}
    groups_state: dict[str, Any] = state.get("groups") or {}
    if live:
        agy_bin = find_agy_binary(config.get("gemini_bin"))
        if not agy_bin:
            print("Gemini: Antigravity CLI 'agy' not found.")
            return 1
        last_pings = {
            k: parse_iso_timestamp((v or {}).get("last_ping_at"))
            for k, v in groups_state.items()
        }
        prev_quotas = {
            k: dict((v or {}).get("quota") or {})
            for k, v in groups_state.items()
        }
        live_groups = parse_agy_usage(
            fetch_agy_usage(
                agy_bin, _agy_cwd(state_dir), int(config["cli_timeout_seconds"])
            ),
            last_pings=last_pings,
            prev_quotas=prev_quotas,
        )
        merged: dict[str, Any] = {}
        for key, status in live_groups.items():
            merged[key] = dict(groups_state.get(key) or {})
            merged[key]["quota"] = status.to_dict()
        groups_state = merged
    if not groups_state:
        print(
            "Gemini: no cached status yet. Run 'gemini-auto-session status --live' "
            "or 'gemini-auto-session check --dry-run'."
        )
        return 0
    managed = dict(config.get("gemini_groups") or {})
    first = True
    for key, entry in groups_state.items():
        quota = entry.get("quota") or {}
        if not first:
            print()
        first = False
        model = managed.get(key)
        print(
            f"Antigravity Group     : {quota.get('group') or key} [{key}] "
            f"({'auto-started with ' + model if model else 'monitored only'})"
        )
        print_quota_block("Group", quota, entry)
    if state.get("last_error") and not live:
        print()
        if state.get("last_error_at"):
            print(
                f"Gemini Last Error At  : "
                f"{format_local_time(parse_iso_timestamp(state['last_error_at']))}"
            )
        print(f"Gemini Last Error     : {state['last_error']}")
    return 0
