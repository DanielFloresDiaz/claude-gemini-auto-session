PYTHON ?= /usr/bin/python3
SCRIPT := ./claude_auto_session.py
CONFIG_DIR := $(HOME)/.config/claude-auto-session
CONFIG_FILE := $(CONFIG_DIR)/config.json
LOG_FILE := $(HOME)/.local/state/claude-auto-session/daemon.log

.PHONY: help install install-user uninstall status status-live check dry-run daemon logs journal timer test config

help: ## Show available make targets
	@grep -E '^[a-zA-Z_-]+:.*?## .*$$' $(MAKEFILE_LIST) | \
		awk 'BEGIN {FS = ":.*?## "}; {printf "  \033[36m%-15s\033[0m %s\n", $$1, $$2}'

install: ## Install system-level systemd timer with WakeSystem=true (runs in sleep mode, uses sudo)
	sudo ./install.sh --system

install-user: ## Install user-level systemd timer (no sudo, catches up on wake)
	./install.sh --user

uninstall: ## Stop, disable, and remove systemd units and CLI symlink
	./uninstall.sh

status: ## Show cached quota, reset countdown, and timer status
	$(PYTHON) $(SCRIPT) status

status-live: ## Query live Claude quota and reset countdown (read-only)
	$(PYTHON) $(SCRIPT) status --live

check: ## Run one check now (sends Haiku ping if session window has not started)
	$(PYTHON) $(SCRIPT) check

dry-run: ## Run one check now without sending a Haiku ping
	$(PYTHON) $(SCRIPT) check --dry-run

daemon: ## Run foreground loop mode (every 30m)
	$(PYTHON) $(SCRIPT) daemon

logs: ## Tail the local daemon log file
	tail -n 50 -f "$(LOG_FILE)"

journal: ## Show recent systemd journal logs for the service
	journalctl -u claude-auto-session.service -n 50 --no-pager

timer: ## Show systemd timer schedule and next trigger time
	systemctl list-timers claude-auto-session.timer --all --no-pager || \
		systemctl --user list-timers claude-auto-session.timer --all --no-pager

config: ## Copy config.example.json to ~/.config/claude-auto-session/config.json if missing
	@mkdir -p "$(CONFIG_DIR)"
	@if [ -f "$(CONFIG_FILE)" ]; then \
		echo "Config already exists at $(CONFIG_FILE)"; \
	else \
		cp config.example.json "$(CONFIG_FILE)"; \
		echo "Created $(CONFIG_FILE)"; \
	fi

test: ## Run unit tests and shell syntax checks
	bash -n install.sh uninstall.sh
	$(PYTHON) -m unittest discover -v
