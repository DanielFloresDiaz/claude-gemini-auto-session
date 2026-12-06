#!/usr/bin/env bash
set -euo pipefail

TARGET_USER="${SUDO_USER:-$USER}"
TARGET_HOME="$(getent passwd "$TARGET_USER" | cut -d: -f6)"

# Remove system units if present
if [[ -f /etc/systemd/system/claude-auto-session.timer || -f /etc/systemd/system/claude-auto-session.service ]]; then
  if [[ "$EUID" -ne 0 ]]; then
    echo "System units detected; re-running with sudo to remove them..."
    exec sudo "$0" "$@"
  fi
  systemctl disable --now claude-auto-session.timer 2>/dev/null || true
  rm -f /etc/systemd/system/claude-auto-session.timer /etc/systemd/system/claude-auto-session.service
  systemctl daemon-reload
  echo "Removed system systemd units."
fi

# Remove user units if present
USER_UNIT_DIR="${TARGET_HOME}/.config/systemd/user"
if [[ -f "${USER_UNIT_DIR}/claude-auto-session.timer" || -f "${USER_UNIT_DIR}/claude-auto-session.service" ]]; then
  if [[ "$EUID" -eq 0 && "$TARGET_USER" != "root" ]]; then
    runuser -u "$TARGET_USER" -- systemctl --user disable --now claude-auto-session.timer 2>/dev/null || true
  else
    systemctl --user disable --now claude-auto-session.timer 2>/dev/null || true
  fi
  rm -f "${USER_UNIT_DIR}/claude-auto-session.timer" "${USER_UNIT_DIR}/claude-auto-session.service"
  if [[ "$EUID" -eq 0 && "$TARGET_USER" != "root" ]]; then
    runuser -u "$TARGET_USER" -- systemctl --user daemon-reload 2>/dev/null || true
  else
    systemctl --user daemon-reload 2>/dev/null || true
  fi
  echo "Removed user systemd units."
fi

# Remove CLI symlink
if [[ -L "${TARGET_HOME}/.local/bin/claude-auto-session" ]]; then
  rm -f "${TARGET_HOME}/.local/bin/claude-auto-session"
  echo "Removed ${TARGET_HOME}/.local/bin/claude-auto-session"
fi

echo "Uninstall complete. Logs/state in ${TARGET_HOME}/.local/state/claude-auto-session were preserved."
