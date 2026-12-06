#!/usr/bin/env bash
set -euo pipefail

SCRIPT_DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
SCRIPT_PATH="${SCRIPT_DIR}/claude_auto_session.py"
MODE="system"

usage() {
  cat <<EOF
Usage: $0 [--system | --user]

Modes:
  --system  (default) Install system-level systemd timer with WakeSystem=true.
            Actively wakes the machine from Linux sleep mode every 30 minutes
            using hardware RTC, holds a sleep inhibitor lock during the check,
            and runs Python/Claude CLI as your user account. Requires sudo.

  --user    Install user-level systemd timer (no sudo required).
            Runs every 30 minutes while awake/logged out (with Persistent=true
            to catch up immediately upon wake), but cannot actively wake a
            suspended laptop from deep sleep.
EOF
}

while [[ $# -gt 0 ]]; do
  case "$1" in
    --system) MODE="system"; shift ;;
    --user) MODE="user"; shift ;;
    -h|--help) usage; exit 0 ;;
    *) echo "Unknown option: $1" >&2; usage; exit 1 ;;
  esac
done

TARGET_USER="${SUDO_USER:-$USER}"
TARGET_HOME="$(getent passwd "$TARGET_USER" | cut -d: -f6)"
if [[ -z "$TARGET_HOME" ]]; then
  echo "Could not determine home directory for user '$TARGET_USER'." >&2
  exit 1
fi

chmod +x "$SCRIPT_PATH"

# Install convenient CLI symlink in ~/.local/bin
LOCAL_BIN="${TARGET_HOME}/.local/bin"
mkdir -p "$LOCAL_BIN"
ln -sf "$SCRIPT_PATH" "${LOCAL_BIN}/claude-auto-session"
if [[ "$EUID" -eq 0 && "$TARGET_USER" != "root" ]]; then
  chown -h "${TARGET_USER}:${TARGET_USER}" "${LOCAL_BIN}/claude-auto-session"
fi
echo "Installed CLI symlink: ${LOCAL_BIN}/claude-auto-session"

render_template() {
  local src="$1"
  local dst="$2"
  sed \
    -e "s|{{USER}}|${TARGET_USER}|g" \
    -e "s|{{HOME}}|${TARGET_HOME}|g" \
    -e "s|{{SCRIPT_PATH}}|${SCRIPT_PATH}|g" \
    "$src" > "$dst"
}

if [[ "$MODE" == "system" ]]; then
  if [[ "$EUID" -ne 0 ]]; then
    echo "Installing system timer with WakeSystem=true requires sudo. Re-running with sudo..."
    exec sudo "$0" --system
  fi

  # Disable user timer if it was previously installed so both don't run
  if [[ -f "${TARGET_HOME}/.config/systemd/user/claude-auto-session.timer" ]]; then
    runuser -u "$TARGET_USER" -- systemctl --user disable --now claude-auto-session.timer 2>/dev/null || true
  fi

  render_template \
    "${SCRIPT_DIR}/systemd/claude-auto-session.service.template" \
    "/etc/systemd/system/claude-auto-session.service"
  render_template \
    "${SCRIPT_DIR}/systemd/claude-auto-session.timer.template" \
    "/etc/systemd/system/claude-auto-session.timer"

  systemctl daemon-reload
  systemctl enable --now claude-auto-session.timer

  echo ""
  echo "Installed system timer with WakeSystem=true (runs every 30 min, even in sleep mode)."
  systemctl list-timers claude-auto-session.timer --no-pager || true
  echo ""
  echo "Useful commands:"
  echo "  claude-auto-session status --live"
  echo "  claude-auto-session check --dry-run"
  echo "  journalctl -u claude-auto-session.service -n 30 --no-pager"
else
  if [[ "$EUID" -eq 0 ]]; then
    echo "Do not run --user mode with sudo." >&2
    exit 1
  fi

  USER_UNIT_DIR="${TARGET_HOME}/.config/systemd/user"
  mkdir -p "$USER_UNIT_DIR"

  render_template \
    "${SCRIPT_DIR}/systemd/claude-auto-session.user.service.template" \
    "${USER_UNIT_DIR}/claude-auto-session.service"
  render_template \
    "${SCRIPT_DIR}/systemd/claude-auto-session.user.timer.template" \
    "${USER_UNIT_DIR}/claude-auto-session.timer"

  systemctl --user daemon-reload
  systemctl --user enable --now claude-auto-session.timer

  # Enable linger so user timers keep running even when logged out
  loginctl enable-linger "$TARGET_USER" 2>/dev/null || true

  echo ""
  echo "Installed user timer (runs every 30 min while awake; catches up on wake)."
  echo "NOTE: To actively wake the laptop from deep sleep, run: sudo $0 --system"
  systemctl --user list-timers claude-auto-session.timer --no-pager || true
fi
