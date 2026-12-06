PYTHON ?= /usr/bin/python3
BOTH_SCRIPT := ./claude_gemini_auto_session.py
CLAUDE_SCRIPT := ./claude_auto_session.py
GEMINI_SCRIPT := ./gemini_auto_session.py
CONFIG_DIR := $(HOME)/.config/claude-gemini-auto-session
CONFIG_FILE := $(CONFIG_DIR)/config.json
STATE_DIR := $(HOME)/.local/state/claude-gemini-auto-session
# Optional: restrict generic targets to one provider, e.g. `make dry-run PROVIDER=gemini`
PROVIDER ?=
PROVIDER_FLAG := $(if $(PROVIDER),--provider $(PROVIDER),)

.PHONY: help \
	install install-claude install-gemini \
	install-user install-user-claude install-user-gemini \
	uninstall uninstall-claude uninstall-gemini \
	status status-claude status-gemini \
	status-live status-live-claude status-live-gemini \
	check check-claude check-gemini \
	dry-run dry-run-claude dry-run-gemini \
	daemon daemon-claude daemon-gemini \
	logs logs-claude logs-gemini \
	journal journal-claude journal-gemini \
	timer timer-claude timer-gemini \
	config test

help: ## Show available make targets
	@grep -E '^[a-zA-Z_-]+:.*?## .*$$' $(MAKEFILE_LIST) | \
		awk 'BEGIN {FS = ":.*?## "}; {printf "  \033[36m%-20s\033[0m %s\n", $$1, $$2}'

install: ## Install system-level timers (WakeSystem=true) for both Claude and Gemini
	sudo ./install.sh --system --both

install-claude: ## Install system-level timer (WakeSystem=true) for Claude only
	sudo ./install.sh --system --claude

install-gemini: ## Install system-level timer (WakeSystem=true) for Gemini only
	sudo ./install.sh --system --gemini

install-user: ## Install user-level timers (no sudo) for both Claude and Gemini
	./install.sh --user --both

install-user-claude: ## Install user-level timer (no sudo) for Claude only
	./install.sh --user --claude

install-user-gemini: ## Install user-level timer (no sudo) for Gemini only
	./install.sh --user --gemini

uninstall: ## Remove systemd units and CLI symlinks for both Claude and Gemini
	./uninstall.sh --both

uninstall-claude: ## Remove systemd units and CLI symlink for Claude only
	./uninstall.sh --claude

uninstall-gemini: ## Remove systemd units and CLI symlink for Gemini only
	./uninstall.sh --gemini

status: ## Show cached quota, reset countdown, and timer status (both or PROVIDER=...)
	$(PYTHON) $(BOTH_SCRIPT) $(PROVIDER_FLAG) status

status-claude: ## Show cached Claude status and timer
	$(PYTHON) $(CLAUDE_SCRIPT) status

status-gemini: ## Show cached Gemini status and timer
	$(PYTHON) $(GEMINI_SCRIPT) status

status-live: ## Query live Claude & Gemini quotas (read-only)
	$(PYTHON) $(BOTH_SCRIPT) $(PROVIDER_FLAG) status --live

status-live-claude: ## Query live Claude quota (read-only)
	$(PYTHON) $(CLAUDE_SCRIPT) status --live

status-live-gemini: ## Query live Gemini quota (read-only)
	$(PYTHON) $(GEMINI_SCRIPT) status --live

check: ## Run one check now for both (pings inactive 5h windows)
	$(PYTHON) $(BOTH_SCRIPT) $(PROVIDER_FLAG) check

check-claude: ## Run one Claude check now
	$(PYTHON) $(CLAUDE_SCRIPT) check

check-gemini: ## Run one Gemini check now
	$(PYTHON) $(GEMINI_SCRIPT) check

dry-run: ## Run one dry-run check for both (no pings)
	$(PYTHON) $(BOTH_SCRIPT) $(PROVIDER_FLAG) check --dry-run

dry-run-claude: ## Run one Claude dry-run check (no pings)
	$(PYTHON) $(CLAUDE_SCRIPT) check --dry-run

dry-run-gemini: ## Run one Gemini dry-run check (no pings)
	$(PYTHON) $(GEMINI_SCRIPT) check --dry-run

daemon: ## Run foreground loop mode for both (every 30m)
	$(PYTHON) $(BOTH_SCRIPT) $(PROVIDER_FLAG) daemon

daemon-claude: ## Run foreground loop mode for Claude only
	$(PYTHON) $(CLAUDE_SCRIPT) daemon

daemon-gemini: ## Run foreground loop mode for Gemini only
	$(PYTHON) $(GEMINI_SCRIPT) daemon

logs: ## Tail local log files
	tail -n 50 -f "$(STATE_DIR)"/*.log

logs-claude: ## Tail Claude log file
	tail -n 50 -f "$(STATE_DIR)/claude.log"

logs-gemini: ## Tail Gemini log file
	tail -n 50 -f "$(STATE_DIR)/gemini.log"

journal: ## Show recent systemd journal logs for both services
	journalctl -u claude-auto-session.service -u gemini-auto-session.service -n 50 --no-pager

journal-claude: ## Show recent systemd journal logs for Claude
	journalctl -u claude-auto-session.service -n 50 --no-pager

journal-gemini: ## Show recent systemd journal logs for Gemini
	journalctl -u gemini-auto-session.service -n 50 --no-pager

timer: ## Show systemd timer schedule for both timers
	systemctl list-timers claude-auto-session.timer gemini-auto-session.timer --all --no-pager || \
		systemctl --user list-timers claude-auto-session.timer gemini-auto-session.timer --all --no-pager

timer-claude: ## Show systemd timer schedule for Claude
	systemctl list-timers claude-auto-session.timer --all --no-pager || \
		systemctl --user list-timers claude-auto-session.timer --all --no-pager

timer-gemini: ## Show systemd timer schedule for Gemini
	systemctl list-timers gemini-auto-session.timer --all --no-pager || \
		systemctl --user list-timers gemini-auto-session.timer --all --no-pager

config: ## Copy config.example.json to ~/.config/claude-gemini-auto-session/config.json if missing
	@mkdir -p "$(CONFIG_DIR)"
	@if [ -f "$(CONFIG_FILE)" ]; then \
		echo "Config already exists at $(CONFIG_FILE)"; \
	else \
		cp config.example.json "$(CONFIG_FILE)"; \
		echo "Created $(CONFIG_FILE)"; \
	fi

test: ## Run unit tests and shell syntax checks
	bash -n install.sh uninstall.sh
	$(PYTHON) -m unittest discover -s tests -v
