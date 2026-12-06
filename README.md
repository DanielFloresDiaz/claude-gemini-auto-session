# claude-auto-session

A lightweight Linux daemon/timer that checks your Claude subscription quota and 5-hour session window every 30 minutes — **including waking from sleep mode** — and sends a minimal Haiku request via the Claude CLI whenever the 5-hour session window has not started yet.

## Why?

Claude's 5-hour usage limit only starts counting down once you send your first message. If your window resets at 08:00 and you start working at 10:00, your next reset isn't until 15:00. With `claude-auto-session`, the daemon starts the window right after a reset using a tiny Haiku ping, so by the time you sit down at 10:00 you already have a fresh session with only ~3 hours left until the next reset.

## How it works

1. **Every 30 minutes** (`*:00/30:00`), a `systemd` timer runs `claude_auto_session.py check`.
2. **Sleep-mode support (`--system` mode)**:
   - Uses `WakeSystem=true` in `/etc/systemd/system/claude-auto-session.timer` to program the hardware RTC (`/sys/class/rtc/rtc0/wakealarm`) and wake the laptop from suspend (`deep` / `s2idle`).
   - Wraps execution in `systemd-inhibit --what=sleep --mode=block` so the system cannot re-suspend mid-check, then immediately drops privileges to your user account via `runuser`.
   - Waits up to 60 seconds for Wi-Fi / network connectivity to come back after waking.
3. **Quota & session check**:
   - Reads your existing Claude Code OAuth credentials from `~/.claude/.credentials.json` (refreshing via `claude auth status` on 401/expiry).
   - Queries `https://api.anthropic.com/api/oauth/usage` and logs:
     - 5-hour session quota left (%) and whether the session window is active (`limits[kind=session].is_active`)
     - Time remaining until the next session reset
     - 7-day weekly quota left (%) and reset time
4. **Minimal Haiku ping**:
   - Only when the 5-hour session window is **not started** (and weekly quota is below 100%), runs:
     ```bash
     claude -p "hi" --model haiku --no-session-persistence --tools "" --permission-prompts none --output-format text
     ```
   - Re-queries the usage endpoint to confirm the session window is now active and records the new reset time in `~/.local/state/claude-auto-session/status.json`.

## Installation

### Recommended: System timer (runs even in sleep mode)

Requires `sudo` once to install the `/etc/systemd/system/claude-auto-session.{service,timer}` units with `WakeSystem=true`:

```bash
sudo ./install.sh --system
```

### Alternative: User timer (no sudo, catch-up on wake)

Runs every 30 minutes while awake or logged out (via `loginctl enable-linger`) and catches up immediately on wake (`Persistent=true`), but cannot actively wake a suspended machine from deep sleep:

```bash
./install.sh --user
```

## Usage

After installing, `claude-auto-session` is symlinked into `~/.local/bin/claude-auto-session`:

```bash
# Show cached quota, reset countdown, last ping, and systemd timer status
claude-auto-session status

# Query live quota from Anthropic right now (read-only)
claude-auto-session status --live

# Run a single check without sending a Haiku ping
claude-auto-session check --dry-run

# Run a real check right now (will ping Haiku if session window hasn't started)
claude-auto-session check

# View logs
tail -f ~/.local/state/claude-auto-session/daemon.log
journalctl -u claude-auto-session.service -n 30 --no-pager
```

## Optional Configuration

Copy `config.example.json` to `~/.config/claude-auto-session/config.json` to customize:

```json
{
  "interval_minutes": 30,
  "model": "haiku",
  "prompt": "hi",
  "claude_bin": null,
  "credentials_path": "~/.claude/.credentials.json",
  "network_timeout_seconds": 60,
  "cli_timeout_seconds": 90,
  "skip_if_weekly_percent_gte": 100.0,
  "active_hours": null,
  "dry_run": false,
  "log_max_bytes": 1048576,
  "log_backup_count": 2
}
```

- Set `"active_hours": {"start": "07:00", "end": "23:00"}` if you only want sessions auto-started during waking hours.
- Log rotation is enforced via `RotatingFileHandler` (`daemon.log` defaults to 1 MiB × up to 2 rotated backups, ~3 MiB max total; `log_max_bytes` is clamped to at least 4096 bytes so it can never grow unbounded). Systemd journal logs are also capped by `journald`'s system retention limits.

## Uninstall

```bash
./uninstall.sh
```

## Tests

```bash
/usr/bin/python3 -m unittest discover -v
```
