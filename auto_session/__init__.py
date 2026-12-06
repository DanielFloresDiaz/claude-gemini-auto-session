"""Modular Claude & Gemini (Antigravity) auto-session daemon package."""

from .claude import QuotaStatus, print_claude_status, run_claude_cycle
from .cli import claude_main, gemini_main, main, print_status, resolve_providers, run_check_cycle
from .common import DEFAULT_CONFIG, DEFAULT_CONFIG_PATH, DEFAULT_STATE_DIR, KNOWN_PROVIDERS
from .gemini import GeminiBucket, GeminiGroupStatus, print_gemini_status, run_gemini_cycle

__all__ = [
    "DEFAULT_CONFIG",
    "DEFAULT_CONFIG_PATH",
    "DEFAULT_STATE_DIR",
    "KNOWN_PROVIDERS",
    "QuotaStatus",
    "GeminiBucket",
    "GeminiGroupStatus",
    "resolve_providers",
    "run_claude_cycle",
    "run_gemini_cycle",
    "run_check_cycle",
    "print_claude_status",
    "print_gemini_status",
    "print_status",
    "main",
    "claude_main",
    "gemini_main",
]
