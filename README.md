# claude-gemini-auto-session

A lightweight Linux daemon/timer that checks your **Claude** and/or **Gemini (Google Antigravity)** subscription quotas and 5-hour session windows every 30 minutes — **including waking from sleep mode** — and sends a minimal request (Claude Haiku via the Claude CLI, or the cheapest Gemini model via the Antigravity CLI `agy`) whenever a 5-hour session window has not started yet.

You can install, uninstall, configure, and run **Claude only**, **Gemini only**, or **both independently**.

## Why?

Claude's and Antigravity's 5-hour usage limits only start counting down once you send your first message. If your window resets at 08:00 and you start working at 10:00, your next reset isn't until 15:00. With `claude-gemini-auto-session`, the daemon starts the window right after a reset using a tiny ping, so by the time you sit down at 10:00 you already have a fresh session with only ~3 hours left until the next reset.

## Architecture

Claude and Gemini logic, state, locks, logs, CLI commands, and systemd units are cleanly separated:

```
auto_session/
├── common.py                 # Shared config, logging, locking, network wait, formatting
├── claude.py                 # Claude OAuth usage check + Haiku ping
├── gemini.py                 # Gemini/Antigravity `/usage` check + minimal `agy` ping
└── cli.py                    # Combined + per-provider CLI entrypoints

claude_gemini_auto_session.py # Combined CLI (`claude-gemini-auto-session`)
claude_auto_session.py        # Claude-only CLI (`claude-auto-session`)
gemini_auto_session.py        # Gemini-only CLI (`gemini-auto-session`)
```

Each provider runs with its own systemd service/timer (`claude-auto-session.{service,timer}` and `gemini-auto-session.{service,timer}`), lockfile (`claude.lock` / `gemini.lock`), state file (`claude_status.json` / `gemini_status.json`), and rotating log (`claude.log` / `gemini.log`).

## How it works

1. **Every 30 minutes** (`*:00/30:00`), independent `systemd` timers run `claude_auto_session.py check` and/or `gemini_auto_session.py check`.
2. **Sleep-mode support (`--system` mode)**:
   - Uses `WakeSystem=true` in `/etc/systemd/system/<provider>-auto-session.timer` to program the hardware RTC (`/sys/class/rtc/rtc0/wakealarm`) and wake the laptop from suspend (`deep` / `s2idle`).
   - Wraps execution in `systemd-inhibit --what=sleep --mode=block` so the system cannot re-suspend mid-check, then immediately drops privileges to your user account via `runuser`.
   - Waits up to 60 seconds for Wi-Fi / network connectivity to come back after waking.
3. **Claude quota & minimal Haiku ping**:
   - Reads your existing Claude Code OAuth credentials from `~/.claude/.credentials.json` (when the token has expired it reuses a token Claude Code already refreshed on disk, otherwise refreshes it once and backs off after failures such as HTTP 429; if that fails it lets the Claude CLI renew the token with the regular Haiku ping) and queries `https://api.anthropic.com/api/oauth/usage`.
   - Only when the 5-hour session window is **not started** (and weekly quota is below 100%), runs:
     ```bash
     claude -p "hi" --model haiku --no-session-persistence --tools "" --permission-prompts none --output-format text
     ```
   - Re-queries the usage endpoint to confirm and saves state to `~/.local/state/claude-gemini-auto-session/claude_status.json`.
4. **Gemini / Antigravity quota & minimal `agy` ping**:
   - Runs `agy -p /usage --output-format json` — a local slash command that makes **no model call and uses no tokens** — and reads every quota group (e.g. `Gemini Models`, `Claude and GPT models`).
   - A group's 5-hour window counts as **not started** when its `reset_time` is missing or in the past, or when the bucket is 100% full and its reset time just floats at now + 5h.
   - For every group listed in `gemini_groups` (default: only `gemini`) whose window is not started, runs:
     ```bash
     agy -p "hi" --model gemini-4-hydrogen-low --disable-slash-commands --output-format json
     ```
     (`agy` runs inside the state directory as its workspace.)
   - Re-queries `/usage` to confirm and saves state to `~/.local/state/claude-gemini-auto-session/gemini_status.json`.

## Installation

Install **both** providers, or pass `--claude` / `--gemini` to install just one.

### Recommended: System timer(s) (runs even in sleep mode)

Requires `sudo` once to install `/etc/systemd/system/<provider>-auto-session.{service,timer}` with `WakeSystem=true`:

```bash
# Both Claude and Gemini (default)
sudo ./install.sh --system --both    # or: make install

# Claude only
sudo ./install.sh --system --claude  # or: make install-claude

# Gemini only
sudo ./install.sh --system --gemini  # or: make install-gemini
```

### Alternative: User timer(s) (no sudo, catch-up on wake)

Runs every 30 minutes while awake or logged out (via `loginctl enable-linger`) and catches up immediately on wake (`Persistent=true`), but cannot actively wake a suspended machine from deep sleep:

```bash
./install.sh --user --both    # or: make install-user
./install.sh --user --claude  # or: make install-user-claude
./install.sh --user --gemini  # or: make install-user-gemini
```

## Usage

After installing, symlinks are placed in `~/.local/bin/`:
- `claude-gemini-auto-session` — operates on both providers (or `--provider claude|gemini|all`)
- `claude-auto-session` — operates on Claude only
- `gemini-auto-session` — operates on Gemini only

```bash
# Show cached quota, reset countdown, last ping, and systemd timer status
claude-gemini-auto-session status
claude-auto-session status
gemini-auto-session status

# Query live quota right now (read-only)
claude-gemini-auto-session status --live
claude-auto-session status --live
gemini-auto-session status --live

# Run a single check without sending any ping
claude-gemini-auto-session check --dry-run
claude-auto-session check --dry-run
gemini-auto-session check --dry-run

# Run a real check right now (pings inactive 5h window)
claude-gemini-auto-session check
claude-auto-session check
gemini-auto-session check

# Equivalent Makefile targets
make status            # or: make status-claude / make status-gemini
make status-live       # or: make status-live-claude / make status-live-gemini
make dry-run           # or: make dry-run-claude / make dry-run-gemini
make check             # or: make check-claude / make check-gemini
make journal           # or: make journal-claude / make journal-gemini
make timer             # or: make timer-claude / make timer-gemini
```

## Optional Configuration

Copy `config.example.json` to `~/.config/claude-gemini-auto-session/config.json` (or run `make config`; existing `~/.config/claude-auto-session/config.json` is also read automatically as a fallback):

```json
{
  "interval_minutes": 30,
  "providers": "auto",
  "model": "haiku",
  "prompt": "hi",
  "claude_bin": null,
  "credentials_path": "~/.claude/.credentials.json",
  "gemini_bin": null,
  "gemini_prompt": "hi",
  "gemini_groups": {
    "gemini": "gemini-4-hydrogen-low"
  },
  "network_timeout_seconds": 60,
  "cli_timeout_seconds": 90,
  "skip_if_weekly_percent_gte": 100.0,
  "active_hours": null,
  "dry_run": false,
  "log_max_bytes": 1048576,
  "log_backup_count": 2
}
```

- `"providers"`: applies to the combined CLI (`claude-gemini-auto-session`). `"auto"` (default) manages every detected provider; set `["claude"]`, `["gemini"]`, or `["claude", "gemini"]` to pin it.
- `"gemini_bin"`: path to the Antigravity CLI; otherwise `$AGY_BIN`, `PATH`, `~/.local/bin/agy`, and `~/.gemini/bin/agy` are searched.
- `"gemini_groups"`: maps an Antigravity quota group (bucket-id prefix shown by `status`, e.g. `gemini` or `3p`) to the model used to start that group's 5-hour window. Groups not listed are monitored only. Add `"3p": "claude-sonnet-5-5-low"` to also auto-start the "Claude and GPT models" window inside Antigravity. Run `agy models` to list model ids.
- `"model"` / `"prompt"` / `"claude_bin"` / `"credentials_path"` apply to Claude; `skip_if_weekly_percent_gte`, `active_hours`, `cli_timeout_seconds`, and `dry_run` apply to both providers.
- Set `"active_hours": {"start": "07:00", "end": "23:00"}` if you only want sessions auto-started during waking hours.
- Log rotation is enforced via `RotatingFileHandler` (1 MiB × up to 2 rotated backups per log file; `log_max_bytes` is clamped to at least 4096 bytes so logs can never grow unbounded).

> **Gemini prerequisites:** install the Antigravity CLI and sign in once interactively (`agy`). The daemon only uses the CLI's own sanctioned commands (`/usage` and a print-mode prompt); it never reads Google credentials directly.

## Uninstall

Uninstall both or just one provider:

```bash
./uninstall.sh           # both (or: make uninstall)
./uninstall.sh --claude  # Claude only (or: make uninstall-claude)
./uninstall.sh --gemini  # Gemini only (or: make uninstall-gemini)
```

## Tests

```bash
make test
# or directly:
/usr/bin/python3 -m unittest discover -s tests -v
```
