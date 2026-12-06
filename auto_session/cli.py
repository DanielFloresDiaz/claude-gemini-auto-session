"""Unified and per-provider CLI entrypoints for Claude and Gemini auto-session."""

from __future__ import annotations

import argparse
import signal
import time
from pathlib import Path
from typing import Any

from .claude import (
    CLAUDE_TIMER_UNIT,
    is_claude_available,
    print_claude_status,
    run_claude_cycle,
)
from .common import (
    DEFAULT_CONFIG_PATH,
    DEFAULT_STATE_DIR,
    KNOWN_PROVIDERS,
    load_config,
    logger,
    print_timer_status,
    setup_logging,
)
from .gemini import (
    GEMINI_TIMER_UNIT,
    is_gemini_available,
    print_gemini_status,
    run_gemini_cycle,
)

PROVIDER_TIMERS = {
    "claude": CLAUDE_TIMER_UNIT,
    "gemini": GEMINI_TIMER_UNIT,
}


def resolve_providers(config: dict[str, Any], override: str | None = None) -> list[str]:
    """Return the ordered list of providers to manage for this run."""
    if override and override != "all":
        return [override]
    if override == "all":
        return list(KNOWN_PROVIDERS)
    raw = config.get("providers", "auto")
    if raw in (None, "auto"):
        selected: list[str] = []
        if is_claude_available(config):
            selected.append("claude")
        if is_gemini_available(config):
            selected.append("gemini")
        return selected
    if isinstance(raw, str):
        raw = [raw]
    return [str(p).strip().lower() for p in raw if str(p).strip()]


def run_check_cycle(
    config: dict[str, Any],
    state_dir: Path,
    dry_run_override: bool = False,
    providers: list[str] | None = None,
) -> int:
    """Execute one quota-check and optional session-start cycle for the selected providers."""
    dry_run = bool(dry_run_override or config.get("dry_run"))
    selected = providers if providers is not None else resolve_providers(config)
    if not selected:
        logger.warning("No providers enabled/detected; nothing to do.")
        return 0

    rc = 0
    for provider in selected:
        try:
            if provider == "claude":
                rc = max(rc, run_claude_cycle(config, state_dir, dry_run=dry_run))
            elif provider == "gemini":
                rc = max(rc, run_gemini_cycle(config, state_dir, dry_run=dry_run))
            else:
                logger.error(
                    "Unknown provider %r (known: %s)",
                    provider,
                    ", ".join(KNOWN_PROVIDERS),
                )
                rc = max(rc, 1)
        except Exception as exc:  # one provider must never break the other
            logger.exception("Unexpected error in %s cycle: %s", provider, exc)
            rc = max(rc, 1)
    return rc


def print_status(
    config: dict[str, Any],
    state_dir: Path,
    live: bool = False,
    providers: list[str] | None = None,
) -> int:
    """Display human-readable quota status and systemd timer state."""
    selected = providers if providers is not None else resolve_providers(config)
    if not selected:
        selected = list(KNOWN_PROVIDERS)

    rc = 0
    for i, provider in enumerate(selected):
        if i:
            print()
        try:
            if provider == "claude":
                rc = max(rc, print_claude_status(config, state_dir, live=live))
            elif provider == "gemini":
                rc = max(rc, print_gemini_status(config, state_dir, live=live))
            else:
                print(f"Unknown provider {provider!r}")
                rc = 1
        except Exception as exc:
            print(f"{provider}: failed to query status: {exc}")
            rc = 1

    print()
    timers = [PROVIDER_TIMERS[p] for p in selected if p in PROVIDER_TIMERS]
    print_timer_status(timers)
    return rc


def run_daemon_loop(
    config: dict[str, Any],
    state_dir: Path,
    dry_run: bool = False,
    providers: list[str] | None = None,
) -> int:
    """Foreground daemon loop fallback (runs check every interval_minutes)."""
    stop = False

    def _handle_signal(signum: int, _frame: Any) -> None:
        nonlocal stop
        logger.info("Received signal %d; shutting down daemon loop.", signum)
        stop = True

    signal.signal(signal.SIGTERM, _handle_signal)
    signal.signal(signal.SIGINT, _handle_signal)

    interval_sec = max(60, int(config["interval_minutes"]) * 60)
    logger.info("Starting foreground daemon loop (interval=%ds).", interval_sec)
    while not stop:
        run_check_cycle(
            config, state_dir, dry_run_override=dry_run, providers=providers
        )
        slept = 0
        while not stop and slept < interval_sec:
            time.sleep(min(5, interval_sec - slept))
            slept += 5
    return 0


def build_parser(fixed_provider: str | None = None) -> argparse.ArgumentParser:
    if fixed_provider == "claude":
        prog = "claude-auto-session"
        desc = "Check Claude quota every 30m and start the 5h session window with Haiku when inactive."
    elif fixed_provider == "gemini":
        prog = "gemini-auto-session"
        desc = "Check Gemini (Antigravity) quota every 30m and start the 5h session window when inactive."
    else:
        prog = "claude-gemini-auto-session"
        desc = (
            "Check Claude and Gemini (Antigravity) quotas every 30m and start inactive "
            "5h session windows with a minimal ping."
        )

    parser = argparse.ArgumentParser(prog=prog, description=desc)
    parser.add_argument(
        "--config",
        type=Path,
        default=DEFAULT_CONFIG_PATH,
        help=f"Path to JSON config file (default: {DEFAULT_CONFIG_PATH})",
    )
    parser.add_argument(
        "--state-dir",
        type=Path,
        default=DEFAULT_STATE_DIR,
        help=f"Directory for logs and state files (default: {DEFAULT_STATE_DIR})",
    )
    parser.add_argument("-v", "--verbose", action="store_true", help="Enable debug logging")

    parents: list[argparse.ArgumentParser] = []
    if fixed_provider is None:
        parser.add_argument(
            "--provider",
            choices=[*KNOWN_PROVIDERS, "all"],
            default=None,
            help="Only act on this provider (default: 'providers' from config, 'auto' = all detected)",
        )
        # Allow `--provider` after the subcommand too (e.g. `status --live --provider gemini`).
        provider_parent = argparse.ArgumentParser(add_help=False)
        provider_parent.add_argument(
            "--provider",
            choices=[*KNOWN_PROVIDERS, "all"],
            default=argparse.SUPPRESS,
            help="Only act on this provider",
        )
        parents.append(provider_parent)

    sub = parser.add_subparsers(dest="command")

    p_check = sub.add_parser(
        "check",
        parents=parents,
        help="Run a single quota check and start session if inactive",
    )
    p_check.add_argument(
        "--dry-run", action="store_true", help="Check quota without sending a session ping"
    )

    p_status = sub.add_parser(
        "status",
        parents=parents,
        help="Show quota, reset countdown, and timer status",
    )
    p_status.add_argument(
        "--live", action="store_true", help="Query live API instead of cached status"
    )

    p_daemon = sub.add_parser(
        "daemon",
        parents=parents,
        help="Run continuously in a foreground loop",
    )
    p_daemon.add_argument("--dry-run", action="store_true", help="Never send real pings")

    return parser


def main(
    argv: list[str] | None = None,
    fixed_provider: str | None = None,
) -> int:
    parser = build_parser(fixed_provider=fixed_provider)
    args = parser.parse_args(argv)
    config = load_config(args.config)
    cmd = args.command or "check"

    if fixed_provider is not None:
        providers: list[str] | None = [fixed_provider]
        log_filename = f"{fixed_provider}.log"
    else:
        override = getattr(args, "provider", None)
        providers = resolve_providers(config, override) if override else None
        log_filename = (
            f"{providers[0]}.log"
            if providers and len(providers) == 1
            else "daemon.log"
        )

    if cmd == "status":
        return print_status(
            config, args.state_dir, live=bool(args.live), providers=providers
        )

    setup_logging(
        args.state_dir,
        verbose=bool(args.verbose),
        max_bytes=int(config.get("log_max_bytes", 1 * 1024 * 1024)),
        backup_count=int(config.get("log_backup_count", 2)),
        log_filename=log_filename,
    )
    if cmd == "daemon":
        return run_daemon_loop(
            config,
            args.state_dir,
            dry_run=bool(args.dry_run),
            providers=providers,
        )
    return run_check_cycle(
        config,
        args.state_dir,
        dry_run_override=bool(getattr(args, "dry_run", False)),
        providers=providers,
    )


def claude_main(argv: list[str] | None = None) -> int:
    return main(argv, fixed_provider="claude")


def gemini_main(argv: list[str] | None = None) -> int:
    return main(argv, fixed_provider="gemini")
