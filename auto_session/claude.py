"""Claude provider: quota check via Anthropic OAuth usage API and Haiku session ping."""

from __future__ import annotations

import dataclasses
import glob
import json
import os
import re
import shutil
import subprocess
import time
import urllib.error
import urllib.request
from datetime import datetime, timezone
from pathlib import Path
from typing import Any

from .common import (
    CLAUDE_STATE_FILE,
    DEFAULT_CONFIG_PATH,
    DEFAULT_CREDENTIALS_PATH,
    LEGACY_CLAUDE_STATE_FILE,
    acquire_lock,
    format_duration,
    format_local_time,
    is_within_active_hours,
    load_state,
    logger,
    parse_iso_timestamp,
    print_quota_block,
    save_state,
    wait_for_network,
)

USAGE_API_URL = "https://api.anthropic.com/api/oauth/usage"
USAGE_API_HOST = "api.anthropic.com"
USAGE_API_PORT = 443
OAUTH_BETA_HEADER = "oauth-2025-04-20"
OAUTH_TOKEN_URL = "https://platform.claude.com/v1/oauth/token"
OAUTH_CLIENT_ID = "9d1c250a-e61b-44d9-88ed-5944d1962f5e"
# Only refresh once the token is (about to be) expired: every refresh call counts
# against the token endpoint's rate limit and rotates the refresh token.
TOKEN_EXPIRY_BUFFER_MS = 60 * 1000
OAUTH_REFRESH_5XX_RETRY_DELAYS = (2.0, 5.0)
OAUTH_REFRESH_MAX_INLINE_RETRY_AFTER = 15.0
# After a failed refresh (e.g. HTTP 429) wait before calling the token endpoint again.
# The timer fires every 30 min, so the base backoff skips at least one run.
OAUTH_REFRESH_BACKOFF_BASE_SECONDS = 50 * 60
OAUTH_REFRESH_BACKOFF_MAX_SECONDS = 6 * 60 * 60
OAUTH_REFRESH_STATE_FILE = "claude_oauth_refresh.json"
POST_PING_RETRY_DELAYS = (2.0, 4.0, 6.0)
CLAUDE_LOCK_FILE = "claude.lock"
CLAUDE_TIMER_UNIT = "claude-auto-session.timer"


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


def is_claude_available(config: dict[str, Any]) -> bool:
    creds = Path(
        os.path.expanduser(str(config.get("credentials_path") or DEFAULT_CREDENTIALS_PATH))
    )
    return creds.exists() or find_claude_binary(config.get("claude_bin")) is not None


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


def save_oauth_credentials(credentials_path: Path, data: dict[str, Any]) -> None:
    """Atomically write Claude credentials file while preserving 0600 permissions."""
    credentials_path.parent.mkdir(parents=True, exist_ok=True)
    tmp_path = credentials_path.with_name(f"{credentials_path.name}.tmp.{os.getpid()}")
    fd = os.open(tmp_path, os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600)
    try:
        with os.fdopen(fd, "w", encoding="utf-8") as f:
            json.dump(data, f)
        os.chmod(tmp_path, 0o600)
        os.replace(tmp_path, credentials_path)
    except Exception:
        try:
            tmp_path.unlink(missing_ok=True)
        except OSError:
            pass
        raise


class OAuthRefreshError(RuntimeError):
    """The stored OAuth access token is unusable and could not be refreshed."""

    def __init__(
        self,
        message: str,
        status: int | None = None,
        retry_after: float | None = None,
    ) -> None:
        super().__init__(message)
        self.status = status
        self.retry_after = retry_after


def _parse_retry_after(headers: Any) -> float | None:
    """Return the numeric Retry-After header in seconds, or None if absent/unparseable."""
    if headers is None or not hasattr(headers, "get"):
        return None
    raw = headers.get("Retry-After")
    if not raw:
        return None
    try:
        return max(0.0, float(str(raw).strip()))
    except ValueError:
        return None


def _disk_token_is_fresh(
    credentials_path: Path, previous_token: str | None
) -> str | None:
    """Return updated accessToken from disk if another process already refreshed it."""
    try:
        disk_token, disk_expires_ms = load_oauth_token(credentials_path)
    except Exception:
        return None
    now_ms = time.time() * 1000
    if disk_token != previous_token and (
        disk_expires_ms is None or disk_expires_ms > now_ms
    ):
        return disk_token
    return None


def refresh_oauth_token(
    credentials_path: Path,
    claude_version: str = "2.1.0",
    timeout: int = 20,
) -> str:
    """Exchange the stored OAuth refreshToken for a new accessToken and persist it.

    The request mirrors Claude Code's own refresh call (JSON body with grant_type,
    refresh_token, client_id and the granted scopes). HTTP 429 is never retried
    in-process: hammering the token endpoint only extends the rate limit. Callers
    are expected to back off across runs (see _refresh_with_fallback).
    """
    if not credentials_path.exists():
        raise FileNotFoundError(
            f"Claude credentials not found at {credentials_path}. Run 'claude auth login' first."
        )
    with credentials_path.open("r", encoding="utf-8") as f:
        data = json.load(f)
    oauth = data.get("claudeAiOauth")
    if not isinstance(oauth, dict) or not oauth.get("refreshToken"):
        raise OAuthRefreshError(
            f"Missing claudeAiOauth.refreshToken in {credentials_path}. Run 'claude auth login'."
        )

    previous_token = str(oauth.get("accessToken") or "")
    request_body: dict[str, Any] = {
        "grant_type": "refresh_token",
        "refresh_token": str(oauth["refreshToken"]),
        "client_id": OAUTH_CLIENT_ID,
    }
    scopes = oauth.get("scopes")
    if isinstance(scopes, list) and scopes:
        request_body["scope"] = " ".join(str(s) for s in scopes)
    body = json.dumps(request_body).encode("utf-8")

    token_data: dict[str, Any] | None = None
    total_attempts = 1 + len(OAUTH_REFRESH_5XX_RETRY_DELAYS)
    logger.info("[claude] Refreshing OAuth access token via %s...", OAUTH_TOKEN_URL)
    for attempt in range(total_attempts):
        req = urllib.request.Request(
            OAUTH_TOKEN_URL,
            data=body,
            headers={
                "Content-Type": "application/json",
                "Accept": "application/json",
                "User-Agent": f"claude-code/{claude_version}",
            },
            method="POST",
        )
        try:
            with urllib.request.urlopen(req, timeout=timeout) as resp:
                token_data = json.loads(resp.read().decode("utf-8"))
            break
        except urllib.error.HTTPError as exc:
            err_body = exc.read().decode("utf-8", errors="replace")[:300]
            retry_after = _parse_retry_after(getattr(exc, "headers", None))
            if 500 <= exc.code < 600 and attempt < len(OAUTH_REFRESH_5XX_RETRY_DELAYS):
                fresh = _disk_token_is_fresh(credentials_path, previous_token)
                if fresh:
                    logger.info(
                        "[claude] Credentials were refreshed externally during retry; using disk token."
                    )
                    return fresh
                delay = OAUTH_REFRESH_5XX_RETRY_DELAYS[attempt]
                if retry_after is not None:
                    delay = max(1.0, min(OAUTH_REFRESH_MAX_INLINE_RETRY_AFTER, retry_after))
                logger.warning(
                    "[claude] OAuth token refresh returned HTTP %d (attempt %d/%d); retrying in %.1fs...",
                    exc.code,
                    attempt + 1,
                    total_attempts,
                    delay,
                )
                time.sleep(delay)
                continue
            raise OAuthRefreshError(
                f"OAuth token refresh failed (HTTP {exc.code}): {err_body}",
                status=exc.code,
                retry_after=retry_after,
            ) from exc
        except (urllib.error.URLError, OSError) as exc:
            raise OAuthRefreshError(f"OAuth token refresh request failed: {exc}") from exc

    assert token_data is not None
    new_access_token = token_data.get("access_token")
    if not new_access_token:
        raise OAuthRefreshError("OAuth token refresh response did not contain access_token")

    oauth["accessToken"] = str(new_access_token)
    if token_data.get("refresh_token"):
        oauth["refreshToken"] = str(token_data["refresh_token"])
    if token_data.get("expires_in") is not None:
        expires_at_ms = int((time.time() + float(token_data["expires_in"])) * 1000)
        oauth["expiresAt"] = expires_at_ms
        expires_dt = datetime.fromtimestamp(expires_at_ms / 1000.0, tz=timezone.utc)
        logger.info(
            "[claude] OAuth token refreshed successfully (expires at %s).",
            format_local_time(expires_dt),
        )
    else:
        logger.info("[claude] OAuth token refreshed successfully.")

    # Persist rotated refreshToken and new accessToken atomically before using them.
    save_oauth_credentials(credentials_path, data)
    return str(new_access_token)


def get_refresh_backoff_until(state_dir: Path) -> datetime | None:
    """Return when the next direct OAuth refresh may be attempted, if backing off."""
    state = load_state(state_dir, OAUTH_REFRESH_STATE_FILE) or {}
    until = parse_iso_timestamp(state.get("blocked_until"))
    if until is not None and until > datetime.now(timezone.utc):
        return until
    return None


def _record_refresh_failure(state_dir: Path, exc: OAuthRefreshError) -> datetime:
    """Persist an exponential backoff (honouring Retry-After) after a failed refresh."""
    state = load_state(state_dir, OAUTH_REFRESH_STATE_FILE) or {}
    failures = int(state.get("consecutive_failures") or 0) + 1
    backoff = min(
        OAUTH_REFRESH_BACKOFF_MAX_SECONDS,
        OAUTH_REFRESH_BACKOFF_BASE_SECONDS * (2 ** (failures - 1)),
    )
    if exc.retry_after is not None:
        backoff = max(backoff, exc.retry_after)
    now = datetime.now(timezone.utc)
    until = datetime.fromtimestamp(now.timestamp() + backoff, tz=timezone.utc)
    save_state(
        state_dir,
        {
            "consecutive_failures": failures,
            "last_failure_at": now.isoformat(),
            "last_failure_status": exc.status,
            "last_failure": str(exc)[:300],
            "blocked_until": until.isoformat(),
        },
        OAUTH_REFRESH_STATE_FILE,
    )
    return until


def _clear_refresh_backoff(state_dir: Path) -> None:
    if load_state(state_dir, OAUTH_REFRESH_STATE_FILE):
        save_state(state_dir, {}, OAUTH_REFRESH_STATE_FILE)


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
            raw_util = five_hour.get(
                "utilization_precise", five_hour.get("utilization", 0.0)
            )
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


def send_haiku_ping(
    claude_bin: str,
    model: str = "haiku",
    prompt: str = "hi",
    timeout_seconds: int = 90,
    cwd: str | None = None,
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
    logger.info(
        "[claude] Starting session window via CLI (%s, model=%s)...",
        claude_bin,
        model,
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


def _refresh_with_fallback(
    credentials_path: Path,
    claude_version: str,
    current_token: str,
    state_dir: Path | None = None,
) -> str:
    """Get a usable access token: disk (refreshed by Claude Code) first, then the endpoint.

    When state_dir is given, a failed endpoint refresh is persisted as a backoff so the
    next timer runs do not call the token endpoint again until it expires.
    """
    fresh = _disk_token_is_fresh(credentials_path, current_token)
    if fresh:
        logger.info("[claude] Using OAuth token refreshed on disk by another Claude process.")
        return fresh

    if state_dir is not None:
        blocked_until = get_refresh_backoff_until(state_dir)
        if blocked_until is not None:
            raise OAuthRefreshError(
                "OAuth token expired; direct refresh is backing off after an earlier failure "
                f"(next attempt after {format_local_time(blocked_until)})"
            )

    try:
        token = refresh_oauth_token(credentials_path, claude_version=claude_version)
    except OAuthRefreshError as exc:
        fresh = _disk_token_is_fresh(credentials_path, current_token)
        if fresh:
            logger.info("[claude] Recovered OAuth token refreshed on disk after: %s", exc)
            return fresh
        if state_dir is not None and exc.status is not None:
            blocked_until = _record_refresh_failure(state_dir, exc)
            logger.warning(
                "[claude] OAuth refresh failed (HTTP %d); not calling the token endpoint again "
                "before %s.",
                exc.status,
                format_local_time(blocked_until),
            )
        raise

    if state_dir is not None:
        _clear_refresh_backoff(state_dir)
    return token


def query_quota_with_refresh(
    credentials_path: Path,
    claude_version: str = "2.1.0",
    state_dir: Path | None = None,
) -> QuotaStatus:
    """Fetch usage status; if token is expired or returns 401, refresh OAuth token and retry once.

    Raises OAuthRefreshError when no usable token can be obtained.
    """
    token, expires_at_ms = load_oauth_token(credentials_path)
    refreshed = False

    now_ms = time.time() * 1000
    if expires_at_ms is not None and now_ms >= (expires_at_ms - TOKEN_EXPIRY_BUFFER_MS):
        try:
            token = _refresh_with_fallback(
                credentials_path, claude_version, token, state_dir
            )
            refreshed = True
        except OAuthRefreshError as exc:
            if now_ms < expires_at_ms:
                logger.warning(
                    "[claude] Proactive OAuth refresh failed (%s); trying current token...",
                    exc,
                )
            else:
                raise

    try:
        payload = fetch_usage_payload(token, claude_version=claude_version)
    except urllib.error.HTTPError as exc:
        if exc.code == 401 and not refreshed:
            logger.warning(
                "[claude] Usage API returned 401; obtaining a fresh OAuth token and retrying..."
            )
            token = _refresh_with_fallback(
                credentials_path, claude_version, token, state_dir
            )
            payload = fetch_usage_payload(token, claude_version=claude_version)
        else:
            body = exc.read().decode("utf-8", errors="replace")[:300]
            raise RuntimeError(f"Usage API HTTP {exc.code}: {body}") from exc

    return parse_usage_status(payload)


def load_claude_state(state_dir: Path) -> dict[str, Any] | None:
    state = load_state(state_dir, CLAUDE_STATE_FILE)
    if state is None:
        state = load_state(state_dir, LEGACY_CLAUDE_STATE_FILE)
    return state


def save_claude_state(state_dir: Path, record: dict[str, Any]) -> None:
    save_state(state_dir, record, CLAUDE_STATE_FILE)


def _record_cycle_error(state_dir: Path, message: str, **extra: Any) -> None:
    prev = load_claude_state(state_dir) or {}
    prev.update(extra)
    prev["last_error"] = message
    prev["last_error_at"] = datetime.now(timezone.utc).isoformat()
    save_claude_state(state_dir, prev)


def _ping_allowed_by_cached_state(
    config: dict[str, Any], prev: dict[str, Any]
) -> tuple[bool, str]:
    """Decide whether a session ping is allowed when live quota cannot be queried."""
    if not is_within_active_hours(config.get("active_hours")):
        return False, "outside configured active_hours"
    quota = prev.get("quota") or {}
    weekly_util = quota.get("weekly_utilization_pct")
    weekly_cap = float(config.get("skip_if_weekly_percent_gte", 100.0))
    if weekly_util is not None and float(weekly_util) >= weekly_cap:
        weekly_resets_at = parse_iso_timestamp(quota.get("weekly_resets_at"))
        if weekly_resets_at is None or weekly_resets_at > datetime.now(timezone.utc):
            return False, f"cached weekly usage {float(weekly_util):.1f}% >= {weekly_cap:.1f}%"
    return True, ""


def _confirm_session_after_ping(
    status: QuotaStatus,
    credentials_path: Path,
    claude_version: str,
    state_dir: Path,
) -> QuotaStatus:
    """Re-query usage with short backoff until the newly started window propagates."""
    confirmed = False
    for delay in POST_PING_RETRY_DELAYS:
        time.sleep(delay)
        try:
            status = query_quota_with_refresh(
                credentials_path, claude_version, state_dir=state_dir
            )
            confirmed = True
            if status.session_active:
                break
        except Exception as exc:
            logger.warning("[claude] Post-ping quota verification failed: %s", exc)
            break
    if confirmed:
        logger.info(
            "[claude] Confirmed session window | Active: %s | Quota left: %.1f%% | "
            "Resets in %s (%s)",
            status.session_active,
            status.session_quota_left_pct,
            format_duration(status.seconds_until_session_reset),
            format_local_time(status.session_resets_at),
        )
    return status


def run_claude_cycle(
    config: dict[str, Any],
    state_dir: Path,
    dry_run: bool = False,
) -> int:
    """Execute one Claude quota-check and optional session-start cycle."""
    with acquire_lock(state_dir, CLAUDE_LOCK_FILE) as acquired:
        if not acquired:
            logger.info("[claude] Another check is already running; skipping.")
            return 0

        if not wait_for_network(
            host=USAGE_API_HOST,
            port=USAGE_API_PORT,
            timeout_seconds=int(config["network_timeout_seconds"]),
        ):
            _record_cycle_error(state_dir, "Network unreachable after wake/check")
            return 1

        claude_bin = find_claude_binary(config.get("claude_bin"))
        claude_version = detect_claude_version(claude_bin)
        credentials_path = Path(os.path.expanduser(str(config["credentials_path"])))
        prev = load_claude_state(state_dir) or {}

        # Set when the OAuth token had to be renewed by the Claude CLI itself.
        recovery_ping_detail: str | None = None
        recovery_ping_at: str | None = None

        try:
            status = query_quota_with_refresh(
                credentials_path, claude_version, state_dir=state_dir
            )
        except OAuthRefreshError as exc:
            # The token is expired and this script could not refresh it. Claude Code
            # refreshes its own credentials before any API call, so a minimal CLI ping
            # renews the token on disk (and starts the window if none is running).
            allowed, reason = _ping_allowed_by_cached_state(config, prev)
            if dry_run or not claude_bin or not allowed:
                why = (
                    "dry run"
                    if dry_run
                    else "Claude CLI not found" if not claude_bin else reason
                )
                logger.error(
                    "[claude] Failed to query Claude quota: %s (not delegating refresh to "
                    "Claude CLI: %s)",
                    exc,
                    why,
                )
                _record_cycle_error(state_dir, str(exc))
                return 1

            logger.warning(
                "[claude] %s. Letting Claude CLI renew the OAuth token via a session ping...",
                exc,
            )
            state_dir.mkdir(parents=True, exist_ok=True)
            ok, detail = send_haiku_ping(
                claude_bin=claude_bin,
                model=str(config["model"]),
                prompt=str(config["prompt"]),
                timeout_seconds=int(config["cli_timeout_seconds"]),
                cwd=str(state_dir),
            )
            if not ok:
                logger.error("[claude] Session ping for token renewal failed: %s", detail)
                _record_cycle_error(
                    state_dir, f"{exc}; Claude CLI ping also failed: {detail}"
                )
                return 1
            recovery_ping_detail = detail
            recovery_ping_at = datetime.now(timezone.utc).isoformat()
            logger.info("[claude] Haiku ping succeeded: %s", detail)
            try:
                status = query_quota_with_refresh(
                    credentials_path, claude_version, state_dir=state_dir
                )
            except Exception as exc2:
                logger.error(
                    "[claude] Failed to query Claude quota after CLI token renewal: %s", exc2
                )
                _record_cycle_error(
                    state_dir,
                    str(exc2),
                    last_action="pinged_token_renewal",
                    last_ping_at=recovery_ping_at,
                    last_ping_detail=detail,
                )
                return 1
            if get_refresh_backoff_until(state_dir) is not None:
                # The CLI rotated the credentials; a stale backoff must not block a
                # future refresh once this new token expires.
                _clear_refresh_backoff(state_dir)
        except Exception as exc:
            logger.error("[claude] Failed to query Claude quota: %s", exc)
            _record_cycle_error(state_dir, str(exc))
            return 1

        # Log current quota and reset countdown
        if status.session_active:
            logger.info(
                "[claude] Session window ACTIVE | Session quota left: %.1f%% (used %.1f%%) | "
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
                "[claude] Session window NOT STARTED | Session quota left: %.1f%% | "
                "Weekly quota left: %s (resets in %s)",
                status.session_quota_left_pct,
                (
                    f"{status.weekly_quota_left_pct:.1f}%"
                    if status.weekly_quota_left_pct is not None
                    else "n/a"
                ),
                format_duration(status.seconds_until_weekly_reset),
            )

        action_taken = "none"
        ping_detail: str | None = None
        last_ping_at = prev.get("last_ping_at")

        if recovery_ping_at is not None:
            action_taken = "pinged_token_renewal"
            ping_detail = recovery_ping_detail
            last_ping_at = recovery_ping_at
            if not status.session_active:
                # The ping already started a window; wait for it to show up instead of
                # sending a second ping.
                status = _confirm_session_after_ping(
                    status, credentials_path, claude_version, state_dir
                )
        elif not status.session_active:
            weekly_cap = float(config.get("skip_if_weekly_percent_gte", 100.0))
            if (
                status.weekly_utilization_pct is not None
                and status.weekly_utilization_pct >= weekly_cap
            ):
                action_taken = "skipped_weekly_limit"
                logger.warning(
                    "[claude] Weekly quota is %.1f%% (>= %.1f%%); skipping session ping.",
                    status.weekly_utilization_pct,
                    weekly_cap,
                )
            elif not is_within_active_hours(config.get("active_hours")):
                action_taken = "skipped_quiet_hours"
                logger.info(
                    "[claude] Outside configured active_hours; skipping session ping."
                )
            elif dry_run:
                action_taken = "dry_run_would_ping"
                logger.info(
                    "[claude] [DRY RUN] Would invoke '%s -p %r --model %s' to start session window.",
                    claude_bin or "claude",
                    config["prompt"],
                    config["model"],
                )
            elif not claude_bin:
                action_taken = "error_no_claude_cli"
                logger.error(
                    "[claude] Claude CLI binary not found! Install Claude Code CLI or set 'claude_bin' in %s.",
                    DEFAULT_CONFIG_PATH,
                )
                return 1
            else:
                state_dir.mkdir(parents=True, exist_ok=True)
                ok, detail = send_haiku_ping(
                    claude_bin=claude_bin,
                    model=str(config["model"]),
                    prompt=str(config["prompt"]),
                    timeout_seconds=int(config["cli_timeout_seconds"]),
                    cwd=str(state_dir),
                )
                ping_detail = detail
                if not ok:
                    action_taken = "ping_failed"
                    logger.error("[claude] Session ping failed: %s", detail)
                    _record_cycle_error(
                        state_dir,
                        detail,
                        last_action=action_taken,
                        quota=status.to_dict(),
                    )
                    return 1

                action_taken = "pinged_session_started"
                last_ping_at = datetime.now(timezone.utc).isoformat()
                logger.info("[claude] Haiku ping succeeded: %s", detail)
                status = _confirm_session_after_ping(
                    status, credentials_path, claude_version, state_dir
                )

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
        save_claude_state(state_dir, record)
        return 0


def print_claude_status(
    config: dict[str, Any], state_dir: Path, live: bool = False
) -> int:
    if live:
        claude_bin = find_claude_binary(config.get("claude_bin"))
        claude_version = detect_claude_version(claude_bin)
        credentials_path = Path(os.path.expanduser(str(config["credentials_path"])))
        status = query_quota_with_refresh(
            credentials_path, claude_version, state_dir=state_dir
        )
        quota = status.to_dict()
        state = dict(load_claude_state(state_dir) or {})
        state.pop("last_error", None)
        state.pop("last_error_at", None)
    else:
        state = load_claude_state(state_dir)
        if not state or "quota" not in state:
            print(
                "Claude: no cached status yet. Run 'claude-auto-session status --live' "
                "or 'claude-auto-session check --dry-run'."
            )
            return 0
        quota = state["quota"]
    print_quota_block("Claude", quota, state)
    return 0
