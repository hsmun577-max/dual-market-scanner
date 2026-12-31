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

# Bounded fresh regular-session window after a scheduled collection is missed:
# (earliest, latest) offsets from the market's collection target. Only venues whose
# collector can start a complete new window in the middle of the regular session.
FRESH_WINDOWS = {
    "US-open": (timedelta(minutes=15), timedelta(minutes=120)),
    "KRX": (timedelta(minutes=15), timedelta(minutes=120)),
    "KRX-leaders": (timedelta(minutes=15), timedelta(minutes=110)),
    "KRX-afternoon": (timedelta(minutes=15), timedelta(minutes=60)),
}
KR_LEADERS_FRESH_AFTER, KR_LEADERS_FRESH_UNTIL = FRESH_WINDOWS["KRX-leaders"]

# Windows timed from the regular open. On a late-open session (the first session of the year
# opens at 10:00) they move with it; the 13:15 afternoon window and NXT do not.
LATE_OPEN_WINDOWS = ("KRX", "KRX-leaders")


def late_open_delay(day) -> timedelta:
    """How much later than 09:00 KRX opens on ``day`` (offline calendar); 0 when on time or unknown."""
    try:
        import exchange_calendars
        cal = exchange_calendars.get_calendar("XKRX")
        if not cal.is_session(day.isoformat()):
            return timedelta(0)
        opens = cal.session_open(day.isoformat()).tz_convert("Asia/Seoul")
    except Exception:
        return timedelta(0)
    delay = timedelta(hours=opens.hour - 9, minutes=opens.minute)
    return delay if delay > timedelta(0) else timedelta(0)


def plan(window: str, now: datetime) -> dict:
    zone = ZoneInfo("America/New_York" if window.startswith("US-") else "Asia/Seoul")
    local = now.astimezone(zone)
    hour, minute, lead = WINDOWS[window]
    usual = local.replace(hour=hour, minute=minute, second=0, microsecond=0)
    late = late_open_delay(local.date()) if window in LATE_OPEN_WINDOWS else timedelta(0)
    opens = usual + late
    start = opens - timedelta(minutes=lead)
    reason = (
        "weekend" if local.weekday() >= 5 else
        # The usual crons still start the preparation on a late-open day.
        "outside_prep_window" if local < usual - timedelta(minutes=lead + 75) else
        "collection_window_already_started" if local >= opens else
        "ready"
    )
    return {
        "market": window, "checked_at": local.isoformat(), "session": local.date().isoformat(),
        "collection_at": opens.isoformat(), "collector_not_before": start.isoformat(),
        "eligible": reason == "ready", "reason": reason,
    }



def exchange_session(window: str, day: str):
    """True or False from the exchange calendar for the window's venue; None if unavailable.

    The calendar is offline data (no network), read only when a window was missed.
    """
    try:
        import exchange_calendars
    except ImportError:
        return None
    venue = "XNYS" if window.startswith("US-") else "XKRX"
    return bool(exchange_calendars.get_calendar(venue).is_session(day))


def missed_window(window: str, records) -> str | None:
    """The error to raise for a missed window, or None.

    A window that "already started" on a market holiday (Christmas, Lunar New Year, ...)
    missed nothing: there was no session to collect. Only a missed trading session, or one
    whose calendar cannot be read, stays an error.
    """
    for row in records:
        if row.get("eligible") is False and row.get("reason") == "collection_window_already_started":
            if exchange_session(window, row.get("session", "")) is False:
                print(f"::notice::{window} {row.get('session')}: market holiday, no collection needed.")
                return None
            return "Trading window missed; collector and Telegram were not run."
    return None


def fresh_ready(window: str, now: datetime, created: datetime) -> bool:
    """A first-attempt fresh request created inside its bounded regular-session window."""
    if now.utcoffset() is None or created.utcoffset() is None or window not in FRESH_WINDOWS:
        return False
    record = plan(window, now)
    target = datetime.fromisoformat(record["collection_at"])
    after, until = FRESH_WINDOWS[window]
    return (target.weekday() < 5
            and target + after <= created <= now <= target + until
            and now - created <= timedelta(minutes=15))


def kr_leaders_fresh_ready(now: datetime, created: datetime) -> bool:
    return fresh_ready("KRX-leaders", now, created)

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
    parser.add_argument("phase", choices=("prep", "collect", "fresh", "missed"))
    parser.add_argument("created", nargs="?")
    args = parser.parse_args()
    if args.phase == "missed":
        records = [json.loads(p.read_text()) for p in
                   (Path(f"{args.window}-launch-{phase}.json") for phase in ("prep", "collect")) if p.exists()]
        error = missed_window(args.window, records)
        if error:
            print(f"::error::{error}")
            raise SystemExit(1)
    elif args.phase == "fresh":
        if args.created is None or args.window not in FRESH_WINDOWS or not fresh_ready(
            args.window,
            datetime.now(ZoneInfo("UTC")),
            datetime.fromisoformat(args.created.replace("Z", "+00:00")),
        ):
            raise SystemExit(f"Fresh {args.window} request is outside its bounded recovery window")
    else:
        run(args.window, args.phase)
