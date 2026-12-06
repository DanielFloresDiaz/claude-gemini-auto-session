#!/usr/bin/env bash
set -euo pipefail

ORIG_ARGS=("$@")
SCRIPT_DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
MODE="system"
INSTALL_CLAUDE=0
INSTALL_GEMINI=0
PROVIDER_EXPLICIT=0

usage() {
  cat <<EOF
Usage: $0 [--system | --user] [--claude | --gemini | --both]

Modes:
  --system  (default) Install system-level systemd timer(s) with WakeSystem=true.
            Actively wakes the machine from Linux sleep mode every 30 minutes
            using hardware RTC, holds a sleep inhibitor lock during the check,
            and runs Python + provider CLI as your user account. Requires sudo.

  --user    Install user-level systemd timer(s) (no sudo required).
            Runs every 30 minutes while awake/logged out (with Persistent=true
            to catch up immediately upon wake), but cannot actively wake a
            suspended laptop from deep sleep.

Providers (can be combined, default: --both):
  --claude  Install Claude auto-session (claude-auto-session.timer / CLI)
  --gemini  Install Gemini auto-session (gemini-auto-session.timer / CLI)
  --both    Install both Claude and Gemini auto-session (default)
  --all     Alias for --both
EOF
}

while [[ $# -gt 0 ]]; do
  case "$1" in
    --system) MODE="system"; shift ;;
    --user) MODE="user"; shift ;;
    --claude) INSTALL_CLAUDE=1; PROVIDER_EXPLICIT=1; shift ;;
    --gemini) INSTALL_GEMINI=1; PROVIDER_EXPLICIT=1; shift ;;
    --both|--all) INSTALL_CLAUDE=1; INSTALL_GEMINI=1; PROVIDER_EXPLICIT=1; shift ;;
    -h|--help) usage; exit 0 ;;
    *) echo "Unknown option: $1" >&2; usage; exit 1 ;;
  esac
done

if [[ "$PROVIDER_EXPLICIT" -eq 0 ]]; then
  INSTALL_CLAUDE=1
  INSTALL_GEMINI=1
fi

PROVIDERS=()
[[ "$INSTALL_CLAUDE" -eq 1 ]] && PROVIDERS+=("claude")
[[ "$INSTALL_GEMINI" -eq 1 ]] && PROVIDERS+=("gemini")

TARGET_USER="${SUDO_USER:-$USER}"
TARGET_HOME="$(getent passwd "$TARGET_USER" | cut -d: -f6)"
if [[ -z "$TARGET_HOME" ]]; then
  echo "Could not determine home directory for user '$TARGET_USER'." >&2
  exit 1
fi

if [[ "$MODE" == "system" && "$EUID" -ne 0 ]]; then
  echo "Installing system timer(s) with WakeSystem=true requires sudo. Re-running with sudo..."
  exec sudo "$0" "${ORIG_ARGS[@]}"
fi

if [[ "$MODE" == "user" && "$EUID" -eq 0 ]]; then
  echo "Do not run --user mode with sudo." >&2
  exit 1
fi

chmod +x \
  "${SCRIPT_DIR}/claude_gemini_auto_session.py" \
  "${SCRIPT_DIR}/claude_auto_session.py" \
  "${SCRIPT_DIR}/gemini_auto_session.py"

LOCAL_BIN="${TARGET_HOME}/.local/bin"
mkdir -p "$LOCAL_BIN"

install_symlink() {
  local target="$1"
  local link_name="$2"
  ln -sf "$target" "${LOCAL_BIN}/${link_name}"
  if [[ "$EUID" -eq 0 && "$TARGET_USER" != "root" ]]; then
    chown -h "${TARGET_USER}:${TARGET_USER}" "${LOCAL_BIN}/${link_name}"
  fi
  echo "Installed CLI symlink: ${LOCAL_BIN}/${link_name}"
}

install_symlink "${SCRIPT_DIR}/claude_gemini_auto_session.py" "claude-gemini-auto-session"
for p in "${PROVIDERS[@]}"; do
  install_symlink "${SCRIPT_DIR}/${p}_auto_session.py" "${p}-auto-session"
done

render_template() {
  local src="$1"
  local dst="$2"
  local script_path="$3"
  sed \
    -e "s|{{USER}}|${TARGET_USER}|g" \
    -e "s|{{HOME}}|${TARGET_HOME}|g" \
    -e "s|{{SCRIPT_PATH}}|${script_path}|g" \
    "$src" > "$dst"
}

TIMERS=()

if [[ "$MODE" == "system" ]]; then
  for p in "${PROVIDERS[@]}"; do
    unit="${p}-auto-session"
    script_path="${SCRIPT_DIR}/${p}_auto_session.py"

    # Disable user timer if it was previously installed so both don't run
    if [[ -f "${TARGET_HOME}/.config/systemd/user/${unit}.timer" ]]; then
      runuser -u "$TARGET_USER" -- systemctl --user disable --now "${unit}.timer" 2>/dev/null || true
    fi

    render_template \
      "${SCRIPT_DIR}/systemd/${unit}.service.template" \
      "/etc/systemd/system/${unit}.service" \
      "$script_path"
    render_template \
      "${SCRIPT_DIR}/systemd/${unit}.timer.template" \
      "/etc/systemd/system/${unit}.timer" \
      "$script_path"

    TIMERS+=("${unit}.timer")
  done

  systemctl daemon-reload
  for t in "${TIMERS[@]}"; do
    systemctl enable --now "$t"
  done

  echo ""
  echo "Installed system timer(s) with WakeSystem=true (${PROVIDERS[*]}):"
  systemctl list-timers "${TIMERS[@]}" --no-pager || true
  echo ""
  echo "Useful commands:"
  echo "  claude-gemini-auto-session status --live"
  for p in "${PROVIDERS[@]}"; do
    echo "  ${p}-auto-session status --live"
    echo "  ${p}-auto-session check --dry-run"
    echo "  journalctl -u ${p}-auto-session.service -n 30 --no-pager"
  done
else
  USER_UNIT_DIR="${TARGET_HOME}/.config/systemd/user"
  mkdir -p "$USER_UNIT_DIR"

  for p in "${PROVIDERS[@]}"; do
    unit="${p}-auto-session"
    script_path="${SCRIPT_DIR}/${p}_auto_session.py"

    render_template \
      "${SCRIPT_DIR}/systemd/${unit}.user.service.template" \
      "${USER_UNIT_DIR}/${unit}.service" \
      "$script_path"
    render_template \
      "${SCRIPT_DIR}/systemd/${unit}.user.timer.template" \
      "${USER_UNIT_DIR}/${unit}.timer" \
      "$script_path"

    TIMERS+=("${unit}.timer")
  done

  systemctl --user daemon-reload
  for t in "${TIMERS[@]}"; do
    systemctl --user enable --now "$t"
  done

  # Enable linger so user timers keep running even when logged out
  loginctl enable-linger "$TARGET_USER" 2>/dev/null || true

  echo ""
  echo "Installed user timer(s) (${PROVIDERS[*]}): runs every 30 min while awake; catches up on wake."
  echo "NOTE: To actively wake the laptop from deep sleep, run: sudo $0 --system ${ORIG_ARGS[*]}"
  systemctl --user list-timers "${TIMERS[@]}" --no-pager || true
fi
