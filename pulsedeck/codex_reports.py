"""Codex report data shared by the dashboard and standalone CLI."""
from __future__ import annotations

import argparse
import os
from datetime import datetime
from pathlib import Path
from typing import Any

from usage_common import CollectionError, local_now_text
from .local_usage import aggregate as aggregate_events
from .privacy import unavailable


def resolve_codex_home() -> Path:
    codex_home = os.environ.get("CODEX_HOME")
    if codex_home:
        return Path(codex_home).expanduser()
    return Path.home() / ".codex"


CODEX_HOME = resolve_codex_home()
RESET_CREDITS_REFRESH_SECONDS = 300


def collect_resets() -> dict[str, Any]:
    """Read earned resets through Codex only; no legacy HTTP or account-usage fallback."""
    from .privacy import RESET_CREDITS_NETWORK_ENABLED
    if not RESET_CREDITS_NETWORK_ENABLED:
        return unavailable()
    from .codex_rpc import find_binary, read_account, resets_report
    binary = find_binary()
    if binary is None:
        return {"ok": False, "error": {"message": "Codex client not found; Reset Credits are unavailable."}}
    try:
        report = resets_report(read_account(binary, reset_credits_only=True))
    except (OSError, ValueError, TimeoutError):
        return {"ok": False, "error": {"message": "Reset Credits could not be read. Check Codex sign-in or retry later."}}
    if report is None:
        report = {"ok": True, "source": "codex_app_server", "available_count": None,
                  "credits": [], "details_available": False, "reason": "not_provided",
                  "retrieved_at_unix_ms": round(datetime.now().timestamp() * 1000)}
    return {**report, "refresh_seconds": RESET_CREDITS_REFRESH_SECONDS,
            "note": "Read-only account query. Reset credits are never consumed by PulseDeck."}


def scan_sessions_metadata(codex_home: Path, top_n: int = 10, range_name: str = "all", anchor=None) -> dict[str, Any]:
    usage = aggregate_events(codex_home, "codex", top_n, range_name, anchor)
    return {
        "session_files": usage["files"],
        "jsonl_lines_scanned": usage["jsonl_lines_scanned"],
        "parse_or_read_errors": usage["quality"]["parse_errors"],
        "files_with_final_token_totals": usage["session_count"],
        "final_token_totals_sum": usage["token_totals"] if usage["unique_usage_records"] else {},
        "models_by_session": [(r["model"], r["sessions"]) for r in usage["by_model"]],
        "model_token_totals": {r["model"]: {"total_tokens": r["total_tokens"]} for r in usage["by_model"]},
        "daily_usage": usage["daily_usage"],
        "top_sessions_by_total_tokens": usage["top_sessions"],
        "providers_by_session": [], "context_windows_by_session": [],
        "file_mtime_start_local": None, "file_mtime_end_local": None,
        "scope": usage["scope"], "quality": usage["quality"], "refresh": usage["refresh"],
        "event_usage": usage,
    }


def collect_local_usage(codex_home: Path, top_n: int, range_name: str = "all", anchor=None) -> dict[str, Any]:
    if not codex_home.exists():
        raise CollectionError(f"Codex home not found: {codex_home}")
    sessions = scan_sessions_metadata(codex_home, top_n, range_name, anchor)
    usage = sessions.pop("event_usage")
    rate_limits = usage.pop("rate_limits")
    return {
        "retrieved_at_local": local_now_text(), "codex_home": str(codex_home),
        "network_calls_made": 0,
        "privacy_note": "Local usage events only; no conversation contents retained.",
        "sqlite_threads": {"selected": None, "all": []},  # Older JSON schema compatibility.
        "sessions": sessions, "usage": usage, "rate_limits": rate_limits,
    }


# Keep the original entry points and disabled report shapes for existing callers.
def collect_online_usage() -> dict[str, Any]:
    return unavailable()


def collect_api_usage(args: argparse.Namespace) -> dict[str, Any]:
    return unavailable()


def admin_api_key() -> None:
    return None


def load_auth() -> tuple[str, str]:
    raise CollectionError("Direct credential access is disabled in local-only mode.")


def fetch_json(
    path_or_url: str, access_token: str, account_id: str, timeout: int = 25
) -> dict[str, Any]:
    raise CollectionError("Account network access is disabled in local-only mode.")


def fetch_admin_json(
    path: str, params: dict[str, Any], admin_key: str, timeout: int = 25
) -> dict[str, Any]:
    raise CollectionError("Account network access is disabled in local-only mode.")
