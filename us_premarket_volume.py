"""KIS same-clock US premarket volume, independent of the regular-market feed."""
from datetime import datetime, time, timedelta
import math
from threading import Thread
import time as wall_time
from zoneinfo import ZoneInfo

import requests

from rest_fallback import BASE

NY = ZoneInfo("America/New_York")
VENUES = {"DNAS": "NAS", "DNYS": "NYS", "DAMS": "AMS"}
PATH = "/uapi/overseas-price/v1/quotations/inquire-time-itemchartprice"


class RetryableVolumeError(requests.RequestException):
    """Transient KIS throttling or server error, not an empty trading window."""


def same_slot_shares(rows, start):
    """Use exact New York event time and one record per minute, never a missing zero."""
    end = start + timedelta(minutes=5)
    observed = {}
    reached_start = False
    for row in rows:
        try:
            date, clock = row["xymd"], row["xhms"]
            if not (len(date) == 8 and len(clock) == 6):
                continue
            at = datetime.strptime(date + clock, "%Y%m%d%H%M%S").replace(tzinfo=NY)
        except (KeyError, TypeError, ValueError):
            continue
        if at <= start and at.date() == start.date() and at.time() >= time(4):
            reached_start = True
        if not start <= at < end:
            continue
        try:
            value = float(str(row["evol"]).replace(",", ""))
        except (KeyError, TypeError, ValueError):
            return None
        if not math.isfinite(value) or value < 0 or (at in observed and observed[at] != value):
            return None
        observed[at] = value
    shares = sum(observed.values())
    return shares if reached_start and shares > 0 else None


def valid_clock_window(start, *, regular=False):
    earliest, latest = (time(9,30), time(16)) if regular else (time(4), time(9,30))
    end = start + timedelta(minutes=5)
    return end.date()==start.date() and earliest <= start.time() < end.time() <= latest


def fetch_slot(client, feed_symbol, start, *, get=requests.get, regular=False):
    venue = VENUES.get(feed_symbol[:4])
    if not venue or not feed_symbol[4:]:
        return None
    if start.tzinfo is None:
        raise ValueError("premarket timestamp needs a timezone")
    start = start.astimezone(NY)
    end = start + timedelta(minutes=5)
    if not valid_clock_window(start,regular=regular):
        return None
    response = get(
        BASE + PATH,
        headers=dict(client.headers, tr_id="HHDFS76950200", tr_cont="N"),
        params=dict(AUTH="", EXCD=venue, SYMB=feed_symbol[4:], NMIN="1",
                    PINC="1", NEXT="1", NREC="120", FILL="", KEYB=end.strftime("%Y%m%d%H%M%S")),
        timeout=5,
    )
    if response.status_code == 429 or 500 <= response.status_code < 600:
        raise RetryableVolumeError(f"KIS volume HTTP {response.status_code}")
    if response.status_code != 200:
        return None
    body = response.json()
    if not isinstance(body, dict) or body.get("rt_cd") != "0" or not isinstance(body.get("output2"), list):
        return None
    return same_slot_shares(body["output2"], start)


def load_baselines(client, symbols, opens, prior_days, destination, *, minimum=3,
                   fetch=fetch_slot, budget_seconds=240, clock=wall_time.monotonic, regular=False):
    """Sequential, bounded read-only requests; live subscriptions proceed independently."""
    start = opens.astimezone(NY) + timedelta(minutes=10)
    if not valid_clock_window(start,regular=regular):
        return
    days = sorted({day for day in prior_days if day < start.date()}, reverse=True)
    deadline = clock() + budget_seconds
    pending = {}
    options = {"regular": True} if regular else {}
    for symbol in symbols:
        volumes, failed = {}, []
        for day in days:
            if clock() >= deadline:
                return
            at = datetime.combine(day, start.time(), tzinfo=NY)
            try:
                value = fetch(client, symbol, at, **options)
            except (RetryableVolumeError, requests.Timeout, requests.ConnectionError):
                failed.append(at)
                continue
            except (requests.RequestException, ValueError, TypeError):
                continue
            if value is not None and math.isfinite(value) and value > 0:
                volumes[at] = value
        if len(volumes) >= minimum:
            destination[symbol] = sum(volumes.values()) / len(volumes)
        elif failed and len(volumes) + len(failed) >= minimum:
            pending[symbol] = volumes, failed

    # Retry only actual transport failures, after giving every symbol a first pass.
    # Known empty or invalid bars are not replaced by zero or an older session.
    for symbol, (volumes, failed) in pending.items():
        for at in failed:
            if clock() >= deadline:
                return
            try:
                value = fetch(client, symbol, at, **options)
            except (requests.RequestException, ValueError, TypeError):
                continue
            if value is not None and math.isfinite(value) and value > 0:
                volumes[at] = value
        if len(volumes) >= minimum:
            destination[symbol] = sum(volumes.values()) / len(volumes)


def start_history(symbols, opens, calendar, previous_session, destination, *, sessions=5, minimum=3, regular=False):
    label = "US regular" if regular else "US premarket"
    def load():
        from industry_flow import Client

        try:
            days = []
            session = previous_session
            for idx in range(sessions):
                if idx:
                    session = calendar.previous_session(session)
                session = calendar.date_to_session(session)
                candidate = session.date()
                if regular:
                    end = datetime.combine(candidate, (opens.astimezone(NY)+timedelta(minutes=15)).time(), NY)
                    if calendar.session_close(session).to_pydatetime() < end:
                        continue
                days.append(candidate)
            load_baselines(Client(), symbols, opens, days, destination, minimum=minimum,regular=regular)
        except (ValueError, RuntimeError, requests.RequestException) as exc:
            print(f"{label} KIS volume lookup failed ({type(exc).__name__})", flush=True)
        finally:
            print(f"{label} KIS same-slot volume: {len(destination)}/{len(symbols)} symbols", flush=True)

    worker = Thread(target=load, name="us-premarket-same-slot-volume", daemon=True)
    worker.start()
    return worker
