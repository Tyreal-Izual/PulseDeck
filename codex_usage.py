#!/usr/bin/env python3
"""
Codex Usage
===========

Repository: https://github.com/MacSteini/Codex-Usage
Author: MacSteini
Licence: MIT

PulseDeck CLI for local usage, read-only Reset Credits and report exports.
Legacy online and Admin commands report their disabled status.
"""

from __future__ import annotations

import argparse
import contextlib
import csv
import io
import json
import os
import re
import shutil
import sys
import textwrap
import unicodedata
from datetime import datetime
from pathlib import Path
from typing import Any, Callable

from usage_common import CollectionError, export_directory, local_now_text, non_negative_int, positive_int
# Re-export the original collector entry points for CLI integrators.
from pulsedeck.codex_reports import (
    CODEX_HOME, RESET_CREDITS_REFRESH_SECONDS, admin_api_key, collect_api_usage,
    collect_local_usage, collect_online_usage, collect_resets, fetch_admin_json,
    fetch_json, load_auth, resolve_codex_home, scan_sessions_metadata,
)
from pulsedeck.codex_rpc import normalise_credit_for_json


EXPORT_DIR = export_directory()
USAGE_FIELDS = [
    "input_tokens",
    "cached_input_tokens",
    "output_tokens",
    "reasoning_output_tokens",
    "total_tokens",
]
ADMIN_USAGE_GROUP_FIELDS = {
    "project_id",
    "user_id",
    "api_key_id",
    "model",
    "batch",
    "service_tier",
}
ADMIN_COST_GROUP_FIELDS = {"project_id", "line_item", "api_key_id"}
ANSI = {
    "red": "\033[31m",
    "green": "\033[32m",
    "yellow": "\033[33m",
    "blue": "\033[34m",
    "magenta": "\033[35m",
    "cyan": "\033[36m",
    "bold": "\033[1m",
    "dim": "\033[2m",
    "reset": "\033[0m",
}
COLOR_ENABLED = bool(sys.stdout and sys.stdout.isatty()) and os.environ.get("NO_COLOR") is None


def die(message: str, exit_code: int = 1) -> None:
    raise CollectionError(message, exit_code)


def set_colour_mode(mode: str | None) -> None:
    global COLOR_ENABLED
    if mode == "always":
        COLOR_ENABLED = True
    elif mode == "never":
        COLOR_ENABLED = False
    else:
        COLOR_ENABLED = bool(sys.stdout and sys.stdout.isatty()) and os.environ.get("NO_COLOR") is None


def colour(text: str, name: str) -> str:
    if not COLOR_ENABLED:
        return text
    return f"{ANSI.get(name, '')}{text}{ANSI['reset']}"


def fmt_int(value: int | float | None) -> str:
    if value is None:
        return "—"
    return f"{int(value):,}"


def fmt_percent(value: float | None) -> str:
    if value is None:
        return "—"
    return f"{value:.1f}%"


def print_kv(label: str, value: Any, width: int = 28) -> None:
    print(f"{label + ':':<{width}} {value}")


def print_json(data: Any) -> None:
    print(json.dumps(data, indent=2, ensure_ascii=False))


def display_width(value: str) -> int:
    width = 0
    for char in strip_ansi(value):
        category = unicodedata.category(char)
        if category in {"Mn", "Me", "Cf"}:
            continue
        width += 2 if unicodedata.east_asian_width(char) in {"F", "W"} else 1
    return width


def strip_ansi(value: str) -> str:
    return re.sub(r"\x1b\[[0-9;]*m", "", value)


def pad_display(value: str, width: int) -> str:
    return value + " " * max(0, width - display_width(value))


def truncate_display(value: str, width: int) -> str:
    if display_width(value) <= width:
        return value
    if width <= 1:
        return "…"[:width]
    out = ""
    used = 0
    for char in value:
        if unicodedata.category(char) in {"Mn", "Me", "Cf"}:
            out += char
            continue
        char_width = 2 if unicodedata.east_asian_width(char) in {"F", "W"} else 1
        if used + char_width > width - 1:
            break
        out += char
        used += char_width
    return out + "…"


def terminal_width() -> int:
    return shutil.get_terminal_size((140, 24)).columns


def make_table(
    headers: list[str], rows: list[list[str]], max_width: int | None = None
) -> str:
    max_width = max_width or min(max(80, terminal_width()), 180)
    clean_rows = [[str(cell) for cell in row] for row in rows]
    widths = [display_width(h) for h in headers]
    for row in clean_rows:
        for i, cell in enumerate(row):
            widths[i] = max(widths[i], display_width(cell))

    min_widths = [
        min(max(display_width(headers[i]), 8), widths[i]) for i in range(len(widths))
    ]

    def total_table_width() -> int:
        return sum(widths) + (3 * len(widths)) + 1

    while widths and total_table_width() > max_width:
        candidates = [i for i, w in enumerate(widths) if w > min_widths[i]]
        if not candidates:
            break
        i = max(candidates, key=lambda idx: widths[idx])
        widths[i] -= 1

    def line(left: str, sep: str, right: str, fill: str = "─") -> str:
        return left + sep.join(fill * (w + 2) for w in widths) + right

    def row(cells: list[str]) -> str:
        truncated = [truncate_display(cells[i], widths[i]) for i in range(len(widths))]
        return (
            "│ "
            + " │ ".join(
                pad_display(truncated[i], widths[i]) for i in range(len(widths))
            )
            + " │"
        )

    out = [line("┌", "┬", "┐"), row(headers), line("├", "┼", "┤")]
    out.extend(row(r) for r in clean_rows)
    out.append(line("└", "┴", "┘"))
    return "\n".join(out)


def print_counter_table(title: str, headers: list[str], rows: list[list[str]]) -> None:
    print(colour(title, "bold"))
    print("-" * len(title))
    if rows:
        print(make_table(headers, rows))
    else:
        print("No data found.")
    print()


def section(title: str) -> None:
    print(colour(title, "bold"))
    print("=" * display_width(title))


def explain(text: str) -> None:
    width = min(max(72, terminal_width() - 4), 110)
    for paragraph in text.split("\n"):
        paragraph = paragraph.strip()
        if paragraph:
            print(textwrap.fill(paragraph, width=width))
        else:
            print()
    print()


def reset_warnings(reset_data: dict[str, Any], warn_days: int) -> list[str]:
    warnings: list[str] = []
    if not reset_data.get("ok", True):
        warnings.append("Could not fetch reset credits.")
        return warnings
    for i, credit in enumerate(reset_data.get("credits", []), start=1):
        status = str(credit.get("status") or "unknown")
        days = credit.get("days_remaining")
        if status == "available" and isinstance(days, (int, float)):
            if days < 0:
                warnings.append(f"Reset #{i} has expired.")
            elif days <= warn_days:
                warnings.append(
                    f"Reset #{i} expires soon: {credit.get('time_remaining')} ({credit.get('expires_at_local')})."
                )
    return warnings


def print_resets(reset_data: dict[str, Any], warn_days: int = 7) -> None:
    section("Codex Rate-Limit Reset Credits")
    explain(
        "Reset credits are spare one-use allowances for Codex rate limits. This report shows how many are available and when each one expires in your local timezone."
    )
    if reset_data.get("disabled"):
        explain(reset_data["reason"])
        return
    if not reset_data.get("ok", True):
        print_counter_table(
            "Reset credit overview",
            ["Metric", "Value"],
            [
                ["Retrieved", reset_data.get("retrieved_at_local", local_now_text())],
                ["Status", colour("error", "red")],
            ],
        )
        print(json.dumps(reset_data.get("error"), indent=2, ensure_ascii=False))
        return
    overview_rows = [
        ["Retrieved", reset_data.get("retrieved_at_local", local_now_text())],
        ["Available resets", reset_data.get("available_count", "—")],
        ["Credits returned", reset_data.get("credits_returned", "—")],
        ["Total earned count", reset_data.get("total_earned_count", "—")],
        ["Expiry warning window", f"{warn_days} day{'s' if warn_days != 1 else ''}"],
    ]
    print_counter_table("Reset credit overview", ["Metric", "Value"], overview_rows)

    warnings = reset_warnings(reset_data, warn_days)
    if warnings:
        print(colour("Warnings", "yellow"))
        for item in warnings:
            print(f"  ⚠️  {item}")
        print()

    credits = reset_data.get("credits", [])
    if not credits:
        print("No reset-credit detail rows were returned; use the available count above.")
        return

    rows: list[list[str]] = []
    for index, credit in enumerate(credits, start=1):
        status = str(credit.get("status", "unknown"))
        status_text = status
        if status == "available":
            status_text = colour(status_text, "green")
        rows.append(
            [
                str(index),
                status_text,
                str(credit.get("expires_at_local") or "—"),
                str(credit.get("time_remaining") or "—"),
                str(credit.get("granted_at_local") or "—"),
            ]
        )
    print_counter_table(
        "Reset credits",
        ["#", "Status", "Expires locally", "Time remaining", "Granted locally"],
        rows,
    )
    print(colour("Technical details", "bold"))
    print("-" * 17)
    explain(
        "These details explain where the values came from. They are shown for transparency and are not needed for normal reading of the report."
    )
    print_counter_table(
        "Reset endpoint details",
        ["Metric", "Value"],
        [
            ["Endpoint", "Codex account/rateLimits/read"],
            ["Method", "Read-only Codex app-server RPC"],
            ["Authentication", "Existing Codex client sign-in"],
            ["Reset consumption", "Not supported by PulseDeck"],
        ],
    )


def cmd_resets(args: argparse.Namespace) -> None:
    set_colour_mode(getattr(args, "colour", None))
    data = collect_resets()
    if args.json:
        print_json(data)
    else:
        print_resets(data, warn_days=args.warn_days)


def local_hints(
    local_data: dict[str, Any], high_session_threshold: int = 500_000_000
) -> list[str]:
    hints: list[str] = []
    sessions = local_data.get("sessions", {})
    totals = (
        sessions.get("final_token_totals_sum", {}) if isinstance(sessions, dict) else {}
    )
    input_tokens = int(totals.get("input_tokens") or 0)
    cached = int(totals.get("cached_input_tokens") or 0)
    if input_tokens:
        cached_ratio = cached / input_tokens * 100
        if cached_ratio >= 80:
            hints.append(
                f"Cached input is high: {cached_ratio:.1f}% of input tokens were cached locally."
            )
    top_sessions = (
        sessions.get("top_sessions_by_total_tokens", [])
        if isinstance(sessions, dict)
        else []
    )
    high_sessions = [
        s
        for s in top_sessions
        if s.get("usage", {}).get("total_tokens", 0) >= high_session_threshold
    ]
    if high_sessions:
        hints.append(
            f"{len(high_sessions)} top session(s) are above {fmt_int(high_session_threshold)} total tokens."
        )
    models = local_data.get("usage", {}).get("by_model", [])
    if models and models[0].get("model") not in {"(unknown)", "__other__"}:
        share = models[0].get("share", 0)
        if share >= 90:
            hints.append(f"Model {models[0]['model']} accounts for {share:.1f}% of recorded local tokens.")
    errors = (
        int(sessions.get("parse_or_read_errors") or 0)
        if isinstance(sessions, dict)
        else 0
    )
    if errors:
        hints.append(f"{errors} local session parse/read error(s) were encountered.")
    return hints


def print_local_usage(data: dict[str, Any], top: int, days: int) -> None:
    sessions = data["sessions"]
    section("Codex Local Usage Summary")
    explain(
        "This section reads Codex data already stored on this machine. It is useful for spotting usage patterns and unusually large sessions; it is not a billing statement."
    )
    print_counter_table(
        "Local report overview",
        ["Metric", "Value"],
        [
            ["Retrieved", data["retrieved_at_local"]],
            ["Codex home", data["codex_home"]],
            ["Network calls made", data["network_calls_made"]],
            ["Privacy", "metadata only; no prompts or transcripts printed"],
        ],
    )

    hints = local_hints(data)
    if hints:
        print(colour("Highlights", "cyan"))
        for item in hints:
            print(f"  • {item}")
        print()

    print(colour("Session JSONL metadata", "bold"))
    print("-" * 22)
    explain(
        "Codex also writes session files in JSONL format, one JSON record per line. This script scans metadata and token counters from those files, not prompt or transcript text."
    )
    session_meta_rows = [
        ["Session files", fmt_int(sessions.get("session_files"))],
        [
            "Files with token totals",
            fmt_int(sessions.get("files_with_final_token_totals")),
        ],
        ["JSONL lines scanned", fmt_int(sessions.get("jsonl_lines_scanned"))],
        ["Parse/read errors", fmt_int(sessions.get("parse_or_read_errors"))],
        [
            "File mtime range",
            f"{sessions.get('file_mtime_start_local') or '—'} → {sessions.get('file_mtime_end_local') or '—'}",
        ],
    ]
    print_counter_table(
        "Session JSONL metadata details", ["Metric", "Value"], session_meta_rows
    )

    totals = sessions.get("final_token_totals_sum", {})
    token_rows = [
        [field.replace("_", " ").title(), fmt_int(totals.get(field))]
        for field in USAGE_FIELDS
    ]
    explain(
        "Totals merge per-response usage and deduplicated cumulative snapshots. Records without a known date are included only in all-history totals; this is not official billing data."
    )
    print_counter_table(
        "Local token totals, from usage events",
        ["Field", "Total"],
        token_rows,
    )

    daily = sessions.get("daily_usage", [])
    recent_daily = daily[-days:] if days > 0 else daily
    daily_rows = [
        [
            str(row.get("date")),
            fmt_int(row.get("sessions")),
            fmt_int(row.get("total_tokens")),
            fmt_int(row.get("output_tokens")),
        ]
        for row in recent_daily
    ]
    explain(
        "Daily totals use event timestamps in the local timezone. The legacy --days option limits this chart only; the dashboard time range filters every breakdown."
    )
    print_counter_table(
        f"Daily local token totals, last {len(recent_daily)} days",
        ["Date", "Sessions", "Total tokens", "Output tokens"],
        daily_rows,
    )

    model_token_totals = sessions.get("model_token_totals", {})
    model_rows = []
    total_session_tokens = max(1, int(totals.get("total_tokens") or 0))
    for model, count in sessions.get("models_by_session", [])[:top]:
        model_total = int(model_token_totals.get(model, {}).get("total_tokens", 0))
        model_rows.append(
            [
                str(model or "—"),
                fmt_int(count),
                fmt_int(model_total),
                fmt_percent(model_total / total_session_tokens * 100),
            ]
        )
    explain(
        "Models are attributed from usage events and their turn context. Unattributable usage remains in the unknown model bucket."
    )
    print_counter_table(
        "Models seen in session metadata",
        ["Model", "Sessions", "Final tokens", "Share"],
        model_rows,
    )

    top_rows = []
    for item in sessions.get("top_sessions_by_total_tokens", [])[:top]:
        usage = item.get("usage", {})
        top_rows.append(
            [
                str(item.get("date", "—")),
                str(item.get("model", "—")),
                fmt_int(usage.get("total_tokens")),
                fmt_int(usage.get("output_tokens")),
                str(item.get("project", "—")),
                str(item.get("session_file", "—")),
            ]
        )
    explain(
        "Top sessions are the largest local sessions by total token counter. Use this to find projects or conversations that dominate local usage."
    )
    print_counter_table(
        "Top sessions by total tokens",
        ["Date", "Model", "Total", "Output", "Project", "Session file"],
        top_rows,
    )

    print("Notes")
    print("-----")
    print("• This mode is local-only and made no network calls.")
    print(
        "• Model totals use event metadata, not a thread's latest SQLite model label."
    )
    print(
        "• Direct request usage is preferred. Repeated cumulative snapshots are not counted again."
    )


def cmd_local_usage(args: argparse.Namespace) -> None:
    set_colour_mode(getattr(args, "colour", None))
    data = collect_local_usage(CODEX_HOME, top_n=args.top)
    if args.json:
        limit_local_usage_days(data, args.days)
        print_json(data)
    else:
        print_local_usage(data, top=args.top, days=args.days)


def collect_quick_summary() -> dict[str, Any]:
    return {
        "retrieved_at_local": local_now_text(),
        "reset_credits": collect_resets(),
        "online_usage": collect_online_usage(),
    }


def quick_summary_lines(summary: dict[str, Any]) -> list[str]:
    lines: list[str] = []
    resets = summary.get("reset_credits", {}) if isinstance(summary, dict) else {}
    if isinstance(resets, dict) and resets.get("disabled"):
        return ["Reset Credits lookup is disabled."]
    if isinstance(resets, dict) and resets.get("ok", True):
        lines.append(f"Available resets: {resets.get('available_count', '—')}")
        credits = resets.get("credits", [])
        available = (
            [
                c
                for c in credits
                if isinstance(c, dict) and c.get("status") == "available"
            ]
            if isinstance(credits, list)
            else []
        )
        if available:
            next_expiry = min(
                available,
                key=lambda c: (
                    c.get("days_remaining")
                    if isinstance(c.get("days_remaining"), (int, float))
                    else 10**9
                ),
            )
            lines.append(f"Next reset expiry: {next_expiry.get('time_remaining', '—')}")
    return lines or ["Quick summary unavailable; choose a report for details."]


def print_online_usage(data: dict[str, Any], top: int = 30) -> None:
    section("Codex Online Usage / Profile")
    explain(data["reason"])


def cmd_online_usage(args: argparse.Namespace) -> None:
    set_colour_mode(getattr(args, "colour", None))
    data = collect_online_usage()
    if args.json:
        print_json(data)
    else:
        print_online_usage(data, top=args.top)


def print_api_usage(data: dict[str, Any], top: int) -> None:
    section("OpenAI API Usage And Costs")
    explain(data["reason"])


def cmd_api_usage(args: argparse.Namespace) -> None:
    set_colour_mode(getattr(args, "colour", None))
    data = collect_api_usage(args)
    if args.json:
        print_json(data)
    else:
        print_api_usage(data, top=args.top)


def collect_all(top_n: int) -> dict[str, Any]:
    return {
        "retrieved_at_local": local_now_text(),
        "reset_credits": collect_resets(),
        "local_usage": collect_local_usage(CODEX_HOME, top_n=top_n),
        "online_usage": collect_online_usage(),
    }


def print_all(data: dict[str, Any], top: int, days: int, warn_days: int) -> None:
    print_resets(data["reset_credits"], warn_days=warn_days)
    print("\n" + "=" * min(terminal_width(), 100) + "\n")
    print_local_usage(data["local_usage"], top=top, days=days)
    print("\n" + "=" * min(terminal_width(), 100) + "\n")
    print_online_usage(data["online_usage"], top=top)


def cmd_all(args: argparse.Namespace) -> None:
    set_colour_mode(getattr(args, "colour", None))
    data = collect_all(args.top)
    if args.json:
        limit_local_usage_days(data.get("local_usage"), args.days)
        print_json(data)
    else:
        print_all(data, top=args.top, days=args.days, warn_days=args.warn_days)


def render_text(
    func: Callable[[argparse.Namespace], None], args: argparse.Namespace
) -> str:
    previous = COLOR_ENABLED
    try:
        set_colour_mode("never")
        buffer = io.StringIO()
        with contextlib.redirect_stdout(buffer):
            func(args)
        return buffer.getvalue()
    finally:
        globals()["COLOR_ENABLED"] = previous


def limit_local_usage_days(local_data: Any, days: int) -> None:
    if not isinstance(local_data, dict) or days < 1:
        return
    sessions = local_data.get("sessions")
    if not isinstance(sessions, dict):
        return
    daily_usage = sessions.get("daily_usage")
    if isinstance(daily_usage, list):
        sessions["daily_usage"] = daily_usage[-days:]
        usage = local_data.get("usage")
        if isinstance(usage, dict) and isinstance(usage.get("daily_usage"), list):
            usage["daily_usage"] = usage["daily_usage"][-days:]


def export_json(
    report: str,
    top: int,
    days: int,
    bucket_width: str = "1d",
    limit: int | None = None,
    group_by: list[str] | None = None,
    no_costs: bool = False,
) -> Any:
    if report == "resets":
        return collect_resets()
    if report == "local-usage":
        data = collect_local_usage(CODEX_HOME, top_n=top)
        limit_local_usage_days(data, days)
        return data
    if report == "online-usage":
        return collect_online_usage()
    if report == "api-usage":
        return collect_api_usage(argparse.Namespace())
    data = collect_all(top)
    limit_local_usage_days(data.get("local_usage"), days)
    return data


def rows_for_csv(report: str, data: Any, top: int = 200) -> list[dict[str, Any]]:
    rows: list[dict[str, Any]] = []
    if report in {"resets", "all"}:
        reset_data = data if report == "resets" else data.get("reset_credits", {})
        for credit in reset_data.get("credits", []):
            rows.append({"section": "reset_credit", **credit})
    if report in {"local-usage", "all"}:
        local = data if report == "local-usage" else data.get("local_usage", {})
        sessions = local.get("sessions", {})
        for row in sessions.get("daily_usage", []):
            rows.append({"section": "daily_local_usage", **row})
        for row in local.get("usage", {}).get("by_model", [])[:top]:
            rows.append({"section": "local_model_usage", **row})
    return rows


def write_csv(path: Path, rows: list[dict[str, Any]]) -> None:
    keys = list(dict.fromkeys(key for row in rows for key in row))
    with path.open("x", encoding="utf-8", newline="") as handle:
        writer = csv.DictWriter(handle, fieldnames=keys or ["section"])
        writer.writeheader()
        writer.writerows(rows)


def export_path(report: str, fmt: str, directory: Path | None = None) -> Path:
    directory = (directory or EXPORT_DIR).expanduser()
    directory.mkdir(parents=True, exist_ok=True)
    timestamp = datetime.now().astimezone().strftime("%Y-%m-%d_%H%M%S_%f")
    path = directory / f"codex_{report}_report_{timestamp}.{fmt}"
    counter = 1
    while path.exists():
        path = directory / f"codex_{report}_report_{timestamp}_{counter}.{fmt}"
        counter += 1
    return path


def export_report(
    report: str,
    fmt: str,
    top: int,
    days: int,
    warn_days: int,
    bucket_width: str = "1d",
    limit: int | None = None,
    group_by: list[str] | None = None,
    no_costs: bool = False,
    output_dir: Path | None = None,
) -> Path:
    path = export_path(report, fmt, output_dir)
    if fmt in {"json", "csv"}:
        data = export_json(report, top, days, bucket_width, limit, group_by, no_costs)
        if fmt == "csv":
            write_csv(path, rows_for_csv(report, data, top=top))
            return path
        with path.open("x", encoding="utf-8") as handle:
            handle.write(json.dumps(data, indent=2, ensure_ascii=False))
            handle.write("\n")
    elif fmt == "txt":
        args = argparse.Namespace(
            json=False,
            top=top,
            days=days,
            warn_days=warn_days,
            colour="never",
            bucket_width=bucket_width,
            limit=limit,
            group_by=group_by or [],
            no_costs=no_costs,
        )
        funcs = {
            "all": cmd_all,
            "resets": cmd_resets,
            "local-usage": cmd_local_usage,
            "online-usage": cmd_online_usage,
            "api-usage": cmd_api_usage,
        }
        text = render_text(funcs[report], args)
        with path.open("x", encoding="utf-8") as handle:
            handle.write(text)
    else:
        die(f"Unsupported export format: {fmt}")
    return path


def cmd_export(args: argparse.Namespace) -> None:
    set_colour_mode(getattr(args, "colour", None))
    path = export_report(
        args.report,
        args.format,
        args.top,
        args.days,
        args.warn_days,
        args.bucket_width,
        args.limit,
        args.group_by,
        args.no_costs,
        output_dir=getattr(args, "output_dir", None),
    )
    print(f"Exported {args.report} report to: {path}")


def menu_clear() -> None:
    if sys.stdout.isatty():
        os.system("cls" if os.name == "nt" else "clear")


def menu_box_width(title: str, lines: list[str]) -> int:
    return max([display_width(title), *(display_width(line) for line in lines), 28]) + 4


def centre_display(value: str, width: int) -> str:
    value_width = display_width(value)
    left = max(0, (width - value_width) // 2)
    right = max(0, width - value_width - left)
    return " " * left + value + " " * right


def menu_box(title: str, lines: list[str], width: int | None = None) -> None:
    width = width or menu_box_width(title, lines)
    print("┌" + "─" * width + "┐")
    print("│" + centre_display(title, width) + "│")
    print("├" + "─" * width + "┤")
    for line in lines:
        print("│  " + pad_display(line, width - 2) + "│")
    print("└" + "─" * width + "┘")


def menu_read_choice(prompt: str = "Choose an option: ") -> str:
    try:
        return input(prompt).strip().lower()
    except EOFError:
        return "q"


def after_report(action: Callable[[], None]) -> str:
    if not sys.stdin.isatty():
        return "menu"
    while True:
        choice = menu_read_choice("\n[r] Refresh  [m] Menu  [q] Quit: ")
        if choice in {"r", "refresh"}:
            menu_clear()
            action()
            continue
        if choice in {"m", "menu", ""}:
            return "menu"
        if choice in {"q", "quit", "exit"}:
            return "quit"
        print("Please choose r, m, or q.")


def menu_show_settings_help(top: int, days: int, warn_days: int) -> None:
    menu_clear()
    section("Display Settings")
    print("These settings only affect how much information the menu shows during this")
    print(
        "run. They do not change Codex, your account, your Codex home directory,"
        " or any server setting."
    )
    print()
    print_kv("Current top", top)
    print("  top controls ranked-table length. Examples:")
    print("    • Top sessions by total tokens")
    print("    • Tokens by model")
    print(
        "  Use a small number such as 5 for compact output, or 20+ for deeper review."
    )
    print()
    print_kv("Current days", days)
    print("  days controls how many recent calendar days appear in local daily-usage")
    print("  tables. It does not delete or ignore older data; it only limits display.")
    print()
    print_kv("Current warn_days", warn_days)
    print(
        "  warn_days controls reset-credit expiry warnings. If a reset expires within"
    )
    print("  this many days, the reset report shows a warning. Use 0 to disable these")
    print(
        "  soon-expiry warnings. Expired credits still show their status if returned."
    )
    print()
    print("Press Enter at a prompt to keep the current value.")


MENU_REPORTS = {
    alias: command
    for command, aliases in (
        (cmd_all, ("1", "a", "all")),
        (cmd_resets, ("2", "r", "resets", "reset")),
        (cmd_local_usage, ("3", "l", "local", "local-usage", "usage")),
        (cmd_online_usage, ("4", "o", "online", "online-usage")),
        (cmd_api_usage, ("5", "api", "api-usage", "admin")),
    )
    for alias in aliases
}


def cmd_menu(args: argparse.Namespace) -> None:
    set_colour_mode(getattr(args, "colour", None))
    top = args.top
    days = args.days
    warn_days = args.warn_days
    quick_summary: dict[str, Any] | None = None
    quick_summary_error: str | None = None
    while True:
        menu_clear()
        if quick_summary is None and quick_summary_error is None:
            try:
                quick_summary = collect_quick_summary()
            except Exception as exc:
                quick_summary_error = (
                    f"Quick summary unavailable: {type(exc).__name__}: {exc}"
                )
        menu_lines = [
            "1) Show reset credits and local usage",
            "2) Show reset credits only",
            "3) Show local usage only (no network calls)",
            "4) Online usage/profile (disabled)",
            "5) API usage/costs (disabled)",
            "6) Export report",
            f"7) Settings (top={top}, days={days}, warn_days={warn_days})",
            "8) Refresh quick summary",
            "q) Quit",
        ]
        quick_lines = (
            quick_summary_lines(quick_summary)
            if quick_summary is not None
            else [quick_summary_error or "Quick summary unavailable"]
        )
        box_width = max(
            menu_box_width("Quick Summary", quick_lines),
            menu_box_width("Codex Usage", menu_lines),
        )
        menu_box("Quick Summary", quick_lines, width=box_width)
        print()
        menu_box("Codex Usage", menu_lines, width=box_width)
        choice = menu_read_choice()
        command = MENU_REPORTS.get(choice)
        if command:
            options = argparse.Namespace(json=False, top=top, days=days, warn_days=warn_days, colour=None)

            def action() -> None:
                command(options)

            menu_clear()
            action()
            if after_report(action) == "quit":
                return
        elif choice in {"6", "e", "export"}:
            report = (
                menu_read_choice(
                    "Report [all/resets/local-usage/online-usage/api-usage] (default all): "
                )
                or "all"
            )
            fmt = menu_read_choice("Format [txt/json/csv] (default txt): ") or "txt"
            if report not in {
                "all",
                "resets",
                "local-usage",
                "online-usage",
                "api-usage",
            } or fmt not in {"txt", "json", "csv"}:
                print("Invalid report or format.")
                quick_summary = None
                quick_summary_error = None
                continue
            path = export_report(report, fmt, top, days, warn_days)
            print(f"Exported to: {path}")
            quick_summary = None
            quick_summary_error = None
            continue
        elif choice in {"7", "s", "settings"}:
            menu_show_settings_help(top, days, warn_days)
            new_top = menu_read_choice("\nNew top row limit (blank keeps current): ")
            new_days = menu_read_choice(
                "New daily-history day count (blank keeps current): "
            )
            new_warn = menu_read_choice(
                "New reset-expiry warning window in days (0 disables; blank keeps current): "
            )
            try:
                if new_top:
                    top = max(1, int(new_top))
                if new_days:
                    days = max(1, int(new_days))
                if new_warn:
                    warn_days = max(0, int(new_warn))
                print()
                print("Updated display settings for this menu session:")
                print_kv("top rows", top)
                print_kv("daily-history days", days)
                print_kv("reset warning days", warn_days)
                if (
                    after_report(lambda: menu_show_settings_help(top, days, warn_days))
                    == "quit"
                ):
                    return
            except ValueError:
                print("Please enter whole numbers, e.g. 10, 30, or 7.")
                after_report(lambda: menu_show_settings_help(top, days, warn_days))
        elif choice in {"8", "refresh-summary", "summary"}:
            quick_summary = None
            quick_summary_error = None
            continue
        elif choice in {"q", "quit", "exit"}:
            print("Bye.")
            return
        else:
            print(f"Unknown option: {choice or '(blank)'}")
            after_report(lambda: None)


def add_common(parser: argparse.ArgumentParser) -> None:
    parser.add_argument(
        "--colour",
        "--color",
        choices=["auto", "always", "never"],
        default="auto",
        help="Colour output: auto, always, never. Default: auto.",
    )
    parser.add_argument(
        "--no-colour",
        "--no-color",
        action="store_const",
        const="never",
        dest="colour",
        help="Disable colour output.",
    )


def add_legacy_options(parser: argparse.ArgumentParser) -> None:
    # Continue accepting old automation arguments without advertising a live API.
    parser.add_argument("--bucket-width", choices=["1d", "1h", "1m"], default="1d", help=argparse.SUPPRESS)
    parser.add_argument("--limit", type=positive_int, help=argparse.SUPPRESS)
    parser.add_argument("--group-by", action="append", default=[], help=argparse.SUPPRESS,
                        choices=sorted(ADMIN_USAGE_GROUP_FIELDS | ADMIN_COST_GROUP_FIELDS))
    parser.add_argument("--no-costs", action="store_true", help=argparse.SUPPRESS)


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        description="View local Codex usage and read-only Reset Credits.",
        formatter_class=argparse.RawDescriptionHelpFormatter,
        epilog=textwrap.dedent("""\
            Examples
              ./codex_usage.py
              ./codex_usage.py resets --warn-days 14
              ./codex_usage.py local-usage --top 20 --days 60
              ./codex_usage.py export --report all --format txt
        """),
    )
    subparsers = parser.add_subparsers(dest="command")

    def command(name, handler, description):
        sub = subparsers.add_parser(name, help=description, description=description)
        sub.set_defaults(func=handler)
        add_common(sub)
        return sub

    combined = command("all", cmd_all, "Show reset credits and local usage.")
    menu = command("menu", cmd_menu, "Open the interactive menu.")
    resets = command("resets", cmd_resets, "Show read-only Codex reset credits.")
    local = command("local-usage", cmd_local_usage, "Show local usage metadata without network calls.")
    online = command("online-usage", cmd_online_usage, "Report that online profile access is disabled.")
    api = command("api-usage", cmd_api_usage, "Report that Admin API access is disabled.")
    export = command("export", cmd_export, "Export a report as TXT, JSON, or CSV.")

    for sub in (combined, resets, local, online, api):
        sub.add_argument("--json", action="store_true", help="Print machine-readable JSON.")
    for sub in (combined, menu, local, export, api):
        help_top = "Maximum ranked rows (default 10)." if sub is not api else argparse.SUPPRESS
        help_days = "Recent daily rows to show (default 30)." if sub is not api else argparse.SUPPRESS
        sub.add_argument("--top", type=positive_int, default=10, help=help_top)
        sub.add_argument("--days", type=positive_int, default=30, help=help_days)
    online.add_argument("--top", type=positive_int, default=30, help=argparse.SUPPRESS)
    for sub in (combined, menu, resets, export):
        sub.add_argument("--warn-days", type=non_negative_int, default=7,
                         help="Warn about credits expiring within this many days (default 7, 0 disables).")
    for sub in (api, export):
        add_legacy_options(sub)
    export.add_argument("--report", choices=["all", "resets", "local-usage", "online-usage", "api-usage"],
                        default="all", help="Report to export (default all).")
    export.add_argument("--format", choices=["txt", "json", "csv"], default="txt",
                        help="Export format (default txt).")
    export.add_argument("--output-dir", type=Path,
                        help="Export directory (defaults to CODEX_USAGE_EXPORT_DIR or ~/Downloads/PulseDeck).")
    return parser


def main(argv: list[str] | None = None) -> None:
    parser = build_parser()
    args = parser.parse_args(argv)
    if args.command is None:
        default_command = (
            "menu" if sys.stdin.isatty() and sys.stdout.isatty() else "all"
        )
        args = parser.parse_args([default_command] + (argv or []))
    try:
        args.func(args)
    except CollectionError as exc:
        print(f"Error: {exc}", file=sys.stderr)
        raise SystemExit(exc.exit_code) from None


if __name__ == "__main__":
    main()
