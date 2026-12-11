"""Scheduled opening launch gate. No market data, credentials or outbound calls."""
from __future__ import annotations

import argparse
import json
import os
import time
from datetime import datetime, timedelta
from pathlib import Path
from zoneinfo import ZoneInfo

# Venue-local clock: (hour, minute, existing collector's maximum advance).
WINDOWS = {
    "NXT": (8, 0, 100),
    "KRX": (9, 0, 100),
    "KRX-leaders": (10, 5, 170),
    "KRX-afternoon": (13, 15, 170),
    "US-early": (4, 0, 230),
    "US-late": (8, 20, 230),
    "US-open": (9, 30, 230),
}


def plan(window: str, now: datetime) -> dict:
    zone = ZoneInfo("America/New_York" if window.startswith("US-") else "Asia/Seoul")
    local = now.astimezone(zone)
    hour, minute, lead = WINDOWS[window]
    opens = local.replace(hour=hour, minute=minute, second=0, microsecond=0)
    start = opens - timedelta(minutes=lead)
    reason = (
        "weekend" if local.weekday() >= 5 else
        "outside_prep_window" if local < start - timedelta(minutes=75) else
        "collection_window_already_started" if local >= opens else
        "ready"
    )
    return {
        "market": window, "checked_at": local.isoformat(), "session": local.date().isoformat(),
        "collection_at": opens.isoformat(), "collector_not_before": start.isoformat(),
        "eligible": reason == "ready", "reason": reason,
    }


def feed_is_silent(now, opened, closes, connected, last_market_frame=None):
    """No global stall before session open, near decision, or for one quiet ticker."""
    alive_since = max(opened, connected, last_market_frame or opened)
    return closes-now > timedelta(seconds=75) and now-alive_since >= timedelta(seconds=90)


def run(window: str, phase: str) -> None:
    now = datetime.now(ZoneInfo("UTC"))
    record = plan(window, now)
    if phase == "collect" and record["eligible"]:
        start = datetime.fromisoformat(record["collector_not_before"])
        delay = (start - now).total_seconds()
        if delay > 0:
            time.sleep(delay + 1)
        record = plan(window, datetime.now(ZoneInfo("UTC")))
    Path(f"{window}-launch-{phase}.json").write_text(json.dumps(record) + "\n", encoding="utf-8")
    with open(os.environ["GITHUB_OUTPUT"], "a", encoding="utf-8") as out:
        print(f"ready={str(record['eligible']).lower()}", file=out)
    if not record["eligible"] and os.environ.get("GITHUB_STEP_SUMMARY"):
        with open(os.environ["GITHUB_STEP_SUMMARY"], "a", encoding="utf-8") as summary:
            print(f"{window}: no scheduled collection ({record['reason']})", file=summary)


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("window", choices=WINDOWS)
    parser.add_argument("phase", choices=("prep", "collect"))
    args = parser.parse_args()
    run(args.window, args.phase)
