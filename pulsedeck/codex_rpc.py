"""Read only Reset Credits from the Codex app-server."""
from __future__ import annotations

import json
import os
import queue
import shutil
import subprocess
import threading
import time
from datetime import datetime, timezone
from pathlib import Path
from typing import Any

from . import __version__
from .local_quota import number
from .local_usage import timestamp


def find_binary() -> Path | None:
    candidates = [os.environ.get("CODEX_BIN"), shutil.which("codex")]
    local = Path(os.environ.get("LOCALAPPDATA", Path.home() / "AppData/Local"))
    installed = list((local / "OpenAI/Codex/bin").glob("*/codex.exe"))
    candidates.extend(sorted(installed, key=lambda p: p.stat().st_mtime, reverse=True))
    for candidate in candidates:
        if candidate and Path(candidate).is_file():
            return Path(candidate)
    return None


def read_account(binary: Path, *, reset_credits_only: bool = False) -> dict:
    """Reject general account reads even if the credit lookup is enabled."""
    from .privacy import RESET_CREDITS_NETWORK_ENABLED
    if not reset_credits_only or not RESET_CREDITS_NETWORK_ENABLED:
        raise RuntimeError("Account network access is disabled in local-only mode.")
    flags = subprocess.CREATE_NO_WINDOW if os.name == "nt" else 0
    process = subprocess.Popen(
        [str(binary), "app-server", "--listen", "stdio://"],
        stdin=subprocess.PIPE, stdout=subprocess.PIPE, stderr=subprocess.DEVNULL,
        text=True, encoding="utf-8", creationflags=flags,
    )
    messages = queue.Queue(maxsize=64)
    def receive():
        try:
            for line in process.stdout:
                try:
                    value = json.loads(line)
                    if isinstance(value, dict):
                        messages.put_nowait(value)
                except (ValueError, queue.Full):
                    continue
        finally:
            try:
                messages.put_nowait(None)
            except queue.Full:
                pass
    reader = threading.Thread(target=receive, daemon=True)
    reader.start()
    deadline = time.monotonic() + 20
    sequence = 0
    def send(value):
        process.stdin.write(json.dumps(value) + "\n")
        process.stdin.flush()
    def request(method, params=None):
        nonlocal sequence
        if method not in {"initialize", "account/rateLimits/read"}:
            raise ValueError("Account method is outside the permitted read scope.")
        sequence += 1
        send({"id": sequence, "method": method, "params": params or {}})
        while True:
            remaining = deadline - time.monotonic()
            if remaining <= 0:
                raise TimeoutError("Codex account query timed out.")
            try:
                value = messages.get(timeout=remaining)
            except queue.Empty:
                raise TimeoutError("Codex account query timed out.") from None
            if value is None:
                raise OSError("Codex app-server exited before replying.")
            if value.get("id") != sequence:
                continue
            if "error" in value:
                # Do not propagate provider error bodies that might contain account data.
                raise OSError(f"Codex does not currently support {method}.")
            result = value.get("result")
            if not isinstance(result, dict):
                raise ValueError("Invalid Codex account response.")
            return result
    try:
        request("initialize", {"clientInfo": {"name": "pulsedeck", "title": "PulseDeck",
                                             "version": __version__}})
        send({"method": "initialized"})
        limits = request("account/rateLimits/read")
        return {"limits": {"rateLimitResetCredits": limits.get("rateLimitResetCredits")}}
    finally:
        try:
            process.stdin.close()
        except OSError:
            pass
        try:
            process.wait(timeout=1)
        except subprocess.TimeoutExpired:
            process.terminate()
            try:
                process.wait(timeout=2)
            except subprocess.TimeoutExpired:
                process.kill()
                process.wait(timeout=2)
        reader.join(timeout=1)
        process.stdout.close()


def account_snapshot() -> dict | None:
    """Compatibility entry point for the retired general account reader."""
    return None


def window(value, now):
    if not isinstance(value, dict):
        return None
    used, reset, minutes = (number(value.get(k)) for k in ("usedPercent", "resetsAt", "windowDurationMins"))
    if used is None and reset is None:
        return None
    return {"used_percent": used, "reset_at": reset,
            "reset_after_seconds": max(0, reset - now) if reset is not None else None,
            "limit_window_seconds": minutes * 60 if minutes is not None else None}


def online_report(snapshot: dict) -> dict:
    """Format an existing snapshot for legacy callers without querying the client."""
    now = time.time()
    limits = snapshot.get("limits", {})
    buckets = limits.get("rateLimitsByLimitId") or {}
    # Never silently label a different metered bucket as Codex.
    rate = buckets.get("codex") or limits.get("rateLimits") or {}
    if rate.get("limitId") not in (None, "codex"):
        rate = {}
    primary, secondary = window(rate.get("primary"), now), window(rate.get("secondary"), now)
    used = [w["used_percent"] for w in (primary, secondary) if w and w["used_percent"] is not None]
    reached = True if rate.get("rateLimitReachedType") else (any(p >= 100 for p in used) if used else None)
    credits = rate.get("credits") or {}
    summary = snapshot.get("usage", {}).get("summary") or {}
    stats = {target: summary.get(source) for source, target in (
        ("lifetimeTokens", "lifetime_tokens"), ("peakDailyTokens", "peak_daily_tokens"),
        ("longestRunningTurnSec", "longest_running_turn_sec"),
        ("currentStreakDays", "current_streak_days"))}
    data = {"plan_type": rate.get("planType"),
            "rate_limit": {"primary_window": primary, "secondary_window": secondary,
                           "limit_reached": reached},
            "credits": {"balance": credits.get("balance"), "has_credits": credits.get("hasCredits"),
                        "unlimited": credits.get("unlimited")}}
    return {"retrieved_at_unix_ms": round(now * 1000),
            "retrieved_at_local": datetime.fromtimestamp(now).astimezone().isoformat(),
            "source": "codex_app_server",
            "endpoints": {
                "rate_limit_status": {"ok": True, "path": "account/rateLimits/read", "data": data},
                "profile": {"ok": bool(summary), "path": "account/usage/read", "data": {"stats": stats}},
            }}


def fmt_dt(dt: datetime | None) -> tuple[str, str, str, float | None]:
    if dt is None:
        return ("—", "—", "—", None)

    utc_dt = dt.astimezone(timezone.utc)
    local_dt = dt.astimezone()
    now = datetime.now(timezone.utc)
    delta = utc_dt - now
    days_remaining = delta.total_seconds() / 86400

    if delta.total_seconds() < 0:
        remaining = "expired"
    else:
        remaining = "in " + fmt_duration_seconds(delta.total_seconds())

    utc_text = utc_dt.strftime("%Y-%m-%d %H:%M:%S UTC")
    local_text = local_dt.strftime("%Y-%m-%d %H:%M:%S %Z %z")
    return local_text, utc_text, remaining, days_remaining


def fmt_duration_seconds(value: Any) -> str:
    try:
        seconds = int(float(value))
    except (TypeError, ValueError):
        return "—"
    if seconds < 0:
        return "expired"
    days, rem = divmod(seconds, 86400)
    hours, rem = divmod(rem, 3600)
    minutes, seconds = divmod(rem, 60)
    parts: list[str] = []
    if days:
        parts.append(f"{days} day{'s' if days != 1 else ''}")
    if hours:
        parts.append(f"{hours} hr{'s' if hours != 1 else ''}")
    if minutes and len(parts) < 2:
        parts.append(f"{minutes} min{'s' if minutes != 1 else ''}")
    if not parts:
        parts.append(f"{seconds} sec{'s' if seconds != 1 else ''}")
    return ", ".join(parts[:2])


def normalise_credit_for_json(credit: dict[str, Any]) -> dict[str, Any]:
    expiry = timestamp(credit.get("expires_at"))
    granted = timestamp(credit.get("granted_at"))
    local_expiry, utc_expiry, remaining, days_remaining = fmt_dt(expiry)
    local_granted, utc_granted, _, _ = fmt_dt(granted)
    return {
        "reset_type": credit.get("reset_type"),
        "status": credit.get("status"),
        "granted_at": granted.isoformat() if granted else None,
        "granted_at_local": local_granted,
        "granted_at_utc": utc_granted,
        "expires_at": expiry.isoformat() if expiry else None,
        "expires_at_local": local_expiry,
        "expires_at_utc": utc_expiry,
        "time_remaining": remaining,
        "days_remaining": days_remaining,
        "redeem_started_at": credit.get("redeem_started_at"),
        "redeemed_at": credit.get("redeemed_at"),
    }


def resets_report(snapshot: dict) -> dict | None:
    credits = snapshot.get("limits", {}).get("rateLimitResetCredits")
    if not isinstance(credits, dict):
        return None
    rows = []
    details = credits.get("credits")
    for row in details if isinstance(details, list) else []:
        if not isinstance(row, dict):
            continue
        mapped = {target: row.get(source) for source, target in (
            ("resetType", "reset_type"), ("status", "status"),
            ("grantedAt", "granted_at"), ("expiresAt", "expires_at"))}
        for field in ("reset_type", "status"):
            if not isinstance(mapped[field], str):
                mapped[field] = None
        rows.append(normalise_credit_for_json(mapped))
    count = credits.get("availableCount")
    if isinstance(count, bool) or not isinstance(count, int) or not 0 <= count <= 2**53 - 1:
        count = None
    return {"ok": True, "source": "codex_app_server",
            "retrieved_at_unix_ms": round(time.time() * 1000),
            "available_count": count, "credits_returned": len(rows) if isinstance(details, list) else None,
            "details_available": isinstance(details, list),
            "total_earned_count": None, "credits": rows}
