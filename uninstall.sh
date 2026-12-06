#!/usr/bin/env bash
set -euo pipefail

ORIG_ARGS=("$@")
REMOVE_CLAUDE=0
REMOVE_GEMINI=0
PROVIDER_EXPLICIT=0

usage() {
  cat <<EOF
Usage: $0 [--claude | --gemini | --both]

Removes systemd units and ~/.local/bin CLI symlinks for the selected provider(s).
Defaults to --both when no provider flag is given.
EOF
}

while [[ $# -gt 0 ]]; do
  case "$1" in
    --claude) REMOVE_CLAUDE=1; PROVIDER_EXPLICIT=1; shift ;;
    --gemini) REMOVE_GEMINI=1; PROVIDER_EXPLICIT=1; shift ;;
    --both|--all) REMOVE_CLAUDE=1; REMOVE_GEMINI=1; PROVIDER_EXPLICIT=1; shift ;;
    -h|--help) usage; exit 0 ;;
    *) echo "Unknown option: $1" >&2; usage; exit 1 ;;
  esac
done

if [[ "$PROVIDER_EXPLICIT" -eq 0 ]]; then
  REMOVE_CLAUDE=1
  REMOVE_GEMINI=1
fi

PROVIDERS=()
[[ "$REMOVE_CLAUDE" -eq 1 ]] && PROVIDERS+=("claude")
[[ "$REMOVE_GEMINI" -eq 1 ]] && PROVIDERS+=("gemini")

TARGET_USER="${SUDO_USER:-$USER}"
TARGET_HOME="$(getent passwd "$TARGET_USER" | cut -d: -f6)"

# Check if any selected system units exist before removing anything
NEED_SUDO=0
for p in "${PROVIDERS[@]}"; do
  if [[ -f "/etc/systemd/system/${p}-auto-session.timer" || -f "/etc/systemd/system/${p}-auto-session.service" ]]; then
    NEED_SUDO=1
  fi
done

if [[ "$NEED_SUDO" -eq 1 && "$EUID" -ne 0 ]]; then
  echo "System units detected; re-running with sudo to remove them..."
  exec sudo "$0" "${ORIG_ARGS[@]}"
fi

SYSTEM_CHANGED=0
USER_CHANGED=0
USER_UNIT_DIR="${TARGET_HOME}/.config/systemd/user"
LOCAL_BIN="${TARGET_HOME}/.local/bin"

for p in "${PROVIDERS[@]}"; do
  unit="${p}-auto-session"

  # Remove system units if present
  if [[ -f "/etc/systemd/system/${unit}.timer" || -f "/etc/systemd/system/${unit}.service" ]]; then
    systemctl disable --now "${unit}.timer" 2>/dev/null || true
    rm -f "/etc/systemd/system/${unit}.timer" "/etc/systemd/system/${unit}.service"
    SYSTEM_CHANGED=1
    echo "Removed system systemd units for ${p}."
  fi

  # Remove user units if present
  if [[ -f "${USER_UNIT_DIR}/${unit}.timer" || -f "${USER_UNIT_DIR}/${unit}.service" ]]; then
    if [[ "$EUID" -eq 0 && "$TARGET_USER" != "root" ]]; then
      runuser -u "$TARGET_USER" -- systemctl --user disable --now "${unit}.timer" 2>/dev/null || true
    else
      systemctl --user disable --now "${unit}.timer" 2>/dev/null || true
    fi
    rm -f "${USER_UNIT_DIR}/${unit}.timer" "${USER_UNIT_DIR}/${unit}.service"
    USER_CHANGED=1
    echo "Removed user systemd units for ${p}."
  fi

  # Remove per-provider CLI symlink
  if [[ -L "${LOCAL_BIN}/${unit}" ]]; then
    rm -f "${LOCAL_BIN}/${unit}"
    echo "Removed ${LOCAL_BIN}/${unit}"
  fi
done

if [[ "$SYSTEM_CHANGED" -eq 1 ]]; then
  systemctl daemon-reload
fi

if [[ "$USER_CHANGED" -eq 1 ]]; then
  if [[ "$EUID" -eq 0 && "$TARGET_USER" != "root" ]]; then
    runuser -u "$TARGET_USER" -- systemctl --user daemon-reload 2>/dev/null || true
  else
    systemctl --user daemon-reload 2>/dev/null || true
  fi
fi

# Remove combined CLI symlink if neither provider symlink remains
if [[ ! -L "${LOCAL_BIN}/claude-auto-session" && ! -L "${LOCAL_BIN}/gemini-auto-session" ]]; then
  if [[ -L "${LOCAL_BIN}/claude-gemini-auto-session" ]]; then
    rm -f "${LOCAL_BIN}/claude-gemini-auto-session"
    echo "Removed ${LOCAL_BIN}/claude-gemini-auto-session"
  fi
fi

echo "Uninstall complete (${PROVIDERS[*]}). Logs/state in ${TARGET_HOME}/.local/state/claude-gemini-auto-session were preserved."
