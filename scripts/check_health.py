#!/usr/bin/env python3
"""Fail loudly when the metrics stop updating or a source breaks.

    python3 scripts/check_health.py --sources      after a collection run: every source healthy?
    python3 scripts/check_health.py --fresh        on its own schedule: is the newest snapshot recent?

Exits 1 and prints one line per problem, so a failed GitHub Actions run (and its
notification email) says what broke. Warnings are printed but do not fail the run.
Reads only data/; changes nothing.
"""
from __future__ import annotations

import argparse
import datetime as dt
import json
import sys
from pathlib import Path
from typing import Any

ROOT = Path(__file__).resolve().parents[1]
# Counters that move by hundreds or thousands a day. crates.io is left out: a quiet crate can
# genuinely see no downloads for two days running.
BUSY_COUNTERS = ("ghcr_downloads", "release_downloads")
TRAFFIC_MAX_LAG_DAYS = 3  # GitHub normally trails by about two days
HOMEBREW_WINDOWS = ("30d", "90d", "365d")


def parse_time(value: str) -> dt.datetime:
    return dt.datetime.fromisoformat(value.replace("Z", "+00:00"))


def snapshot_problems(snapshot: dict[str, Any]) -> list[str]:
    problems = []
    for name, block in snapshot.items():
        if isinstance(block, dict) and block.get("ok") is False:
            problems.append(f"source {name} failed: {block.get('error', 'no error recorded')}")
    usage = (snapshot.get("public_inference_usage") or {}).get("data") or {}
    for status in usage.get("source_status") or []:
        if not status.get("ok"):
            problems.append(
                f"public usage source {status.get('source', '?')} failed: {status.get('error', 'no error recorded')}"
            )

    homebrew = snapshot.get("homebrew") or {}
    if homebrew.get("ok"):
        install = (homebrew.get("data") or {}).get("install") or {}
        missing = [window for window in HOMEBREW_WINDOWS if not install.get(window)]
        if missing:
            problems.append(f"homebrew install analytics missing for {', '.join(missing)}: the analytics request failed")

    github = snapshot.get("github_repo") or {}
    traffic = (github.get("data") or {}).get("traffic") or {}
    if github.get("ok") and snapshot.get("generated_at"):
        snapshot_day = parse_time(snapshot["generated_at"]).date()
        for series in ("views_daily", "clones_daily"):
            days = [row["timestamp"][:10] for row in traffic.get(series) or []]
            if not days:
                problems.append(f"GitHub traffic {series} is empty")
                continue
            lag = (snapshot_day - dt.date.fromisoformat(max(days))).days
            if lag > TRAFFIC_MAX_LAG_DAYS:
                problems.append(
                    f"GitHub traffic {series} ends {max(days)}, {lag} days before the snapshot: the traffic window has stalled"
                )
    return problems


def daily_problems(rows: list[dict[str, Any]], latest: dict[str, Any], stalled_days: int) -> list[str]:
    if not rows:
        return ["daily.json has no rows"]
    problems = []
    if latest.get("generated_at"):
        latest_day = parse_time(latest["generated_at"]).date().isoformat()
        if rows[-1]["day"] != latest_day:
            problems.append(f"daily.json ends {rows[-1]['day']} but the newest snapshot is from {latest_day}: the daily series was not rebuilt")
    recent = rows[-stalled_days:]
    if len(recent) == stalled_days:
        for key in BUSY_COUNTERS:
            deltas = [(row.get("deltas") or {}).get(key) for row in recent]
            if all(delta == 0 for delta in deltas):
                problems.append(f"{key} has not moved for {stalled_days} daily snapshots: the counter may be stale")
    return problems


def daily_warnings(rows: list[dict[str, Any]]) -> list[str]:
    warnings = []
    sweep = rows[-1].get("release_sweep") if rows else None
    if sweep:
        kinds = sweep.get("kinds", [])
        moved = {
            "payloads": f"{sweep.get('old_releases_moving')} old releases gained payload downloads at once",
            "install.sh": f"install.sh moved on {sweep.get('install_sh_releases_moving')} of "
            f"{sweep.get('install_sh_releases')} releases that carry it",
        }
        detail = "; ".join(moved[kind] for kind in kinds if kind in moved)
        left_out = (
            "release payload and install.sh figures left out of the daily series and weekly rates"
            if "payloads" in kinds
            else "the install.sh figure left out of the daily series"
        )
        warnings.append(f"release downloads for {rows[-1]['day']} look like an automated sweep ({detail}): {left_out}")
    if len(rows) < 2:
        return warnings
    skipped = (dt.date.fromisoformat(rows[-1]["day"]) - dt.date.fromisoformat(rows[-2]["day"])).days - 1
    if skipped <= 0:
        return warnings
    hours = (parse_time(rows[-1]["snapshot_at"]) - parse_time(rows[-2]["snapshot_at"])).total_seconds() / 3600
    warnings.append(
        f"no snapshot closed {skipped} UTC day(s) between {rows[-2]['day']} and {rows[-1]['day']} "
        f"({hours:.1f} h apart): the next daily change covers the gap; the Actions run history shows why"
    )
    return warnings


def freshness_problems(latest: dict[str, Any], now: dt.datetime, max_age_hours: float) -> list[str]:
    age = (now - parse_time(latest["generated_at"])).total_seconds() / 3600
    if age > max_age_hours:
        return [f"newest snapshot is {age:.1f} h old (generated {latest['generated_at']}): collection has stopped"]
    return []


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    mode = parser.add_mutually_exclusive_group(required=True)
    mode.add_argument("--sources", action="store_true", help="check the newest snapshot and the daily series")
    mode.add_argument("--fresh", action="store_true", help="check only that the newest snapshot is recent")
    parser.add_argument("--max-age-hours", type=float, default=36.0)
    parser.add_argument("--stalled-days", type=int, default=2)
    parser.add_argument("--data", type=Path, default=ROOT / "data")
    args = parser.parse_args(argv)

    latest = json.loads((args.data / "latest.json").read_text())
    warnings: list[str] = []
    if args.fresh:
        problems = freshness_problems(latest, dt.datetime.now(dt.timezone.utc), args.max_age_hours)
    else:
        rows = json.loads((args.data / "daily.json").read_text())["rows"]
        problems = snapshot_problems(latest) + daily_problems(rows, latest, args.stalled_days)
        warnings = daily_warnings(rows)

    for warning in warnings:
        print(f"::warning::{warning}")
    for problem in problems:
        print(f"::error::{problem}")
    if not problems:
        print(f"metrics healthy as of {latest['generated_at']}")
    return 1 if problems else 0


if __name__ == "__main__":
    sys.exit(main())
