"""Bounded read-only KIS sampling after a US production run; never a signal."""
import argparse
from collections import Counter
from datetime import datetime, timedelta, time
import json
import math
from pathlib import Path
import re
from time import sleep

import requests
from live_quote import NY, session_state
from rest_fallback import _client, overseas_quote
from us_market_watch import EXCHANGES, LIMIT, STREAM_SYMBOLS
from us_premarket_books import verified

PER_VENUE = 4
MAX_CALLS = 12
MAX_RANK_AGE = timedelta(minutes=100)
MAX_SAMPLE_TIME = timedelta(seconds=28)
FAILURES = (requests.RequestException, ValueError, RuntimeError, TypeError, KeyError, OSError)
CODE = re.compile(r"D(?:NAS|NYS|AMS)[A-Z][A-Z0-9]{0,5}")


def number(value):
    return (value if isinstance(value, (int, float)) and not isinstance(value, bool)
            and math.isfinite(value) else None)


def read_time(value):
    try:
        at = datetime.fromisoformat(value)
        return at if at.utcoffset() is not None else None
    except (TypeError, ValueError):
        return None


def market_matches(window, now, state=session_state):
    session = state("US", now)
    if window == "US-open":
        return session == "open"
    return (window in {"US-early", "US-late"} and session == "preopen"
            and now.astimezone(NY).time() >= time(4))


def sample(rows, assigned, date, window):
    """Interleave venues; advance through lower-ranked symbols on later sessions."""
    used = {code[4:] for code in assigned}
    pools = {v: [] for v in EXCHANGES}
    for position, row in enumerate(rows[:LIMIT], 1):
        if not isinstance(row, dict):
            continue
        venue, ticker = row.get("venue"), row.get("symbol")
        if not isinstance(ticker, str) or venue not in EXCHANGES:
            continue
        code = f"D{venue}{ticker}"
        if not CODE.fullmatch(code) or ticker in used:
            continue
        used.add(ticker)
        pools[venue].append((code, position))
    offsets = {"US-early": 0, "US-late": PER_VENUE, "US-open": 2 * PER_VENUE}
    rotated = {}
    for venue, pool in pools.items():
        if pool:
            offset = (date.toordinal()*PER_VENUE + offsets[window]) % len(pool)
            rotated[venue] = pool[offset:] + pool[:offset]
        else:
            rotated[venue] = []
    chosen = []
    for slot in range(PER_VENUE):
        chosen.extend(pool[slot] for pool in rotated.values() if slot < len(pool))
    remaining = [entry for pool in rotated.values() for entry in pool[PER_VENUE:]]
    return sum(map(len, pools.values())), (chosen + remaining)[:MAX_CALLS]


def audit(raw, window, *, clock, load_client, quote, wait=sleep, state=session_state):
    started = clock()
    report = dict(window=window, checked_at=started.isoformat(), ranked=0, stream_assigned=0,
                  overflow=0, not_sampled=0, attempted=0, fresh=0, rows=[],
                  observation_only=True, no_subscriptions=True, no_telegram=True)
    if not market_matches(window, started, state):
        return dict(report, status="outside_matching_session")
    ranked_at = read_time(raw.get("completed_at"))
    local = started.astimezone(NY)
    if (ranked_at is None or ranked_at.astimezone(NY).date() != local.date()
            or not timedelta(0) <= started-ranked_at <= MAX_RANK_AGE):
        return dict(report, status="rank_snapshot_missing_or_stale")
    assigned, rows = raw.get("stream_ids"), raw.get("rows")
    if (not isinstance(rows, list) or not isinstance(assigned, list) or
            not 0 < len(assigned) <= STREAM_SYMBOLS or len(rows) > LIMIT or
            any(not isinstance(code, str) or not CODE.fullmatch(code) for code in assigned)
            or len(set(assigned)) != len(assigned)):
        return dict(report, status="invalid_rank_or_stream_snapshot")
    overflow, targets = sample(rows, assigned, local.date(), window)
    report.update(ranked=len(rows), stream_assigned=len(assigned),
                  overflow=overflow, not_sampled=overflow)
    if not targets:
        return dict(report, status="no_overflow")
    try:
        client = load_client()
    except FAILURES:
        return dict(report, status="client_unavailable")
    deadline = started + MAX_SAMPLE_TIME
    outcomes = Counter()
    consecutive_failures = 0
    for code, rank in targets:
        now = clock()
        if now >= deadline - timedelta(seconds=2) or not market_matches(window, now, state):
            break
        try:
            book = quote(client, code[4:], code[1:4], timeout=2)
            checked = clock()
            if checked >= deadline or not market_matches(window, checked, state):
                result = "received_outside_window"
            elif verified(book, code, checked) and (book or {}).get("exchange") == code[1:4]:
                bid, ask = number(book.get("bid")), number(book.get("ask"))
                result = ("fresh_tight_book" if bid is not None and ask is not None
                          and (ask-bid)/ask <= .005 else "fresh_wide_book")
            else:
                result = "empty_stale_or_wrong_venue"
            consecutive_failures = 0
        except FAILURES:
            result = "provider_error"
            consecutive_failures += 1
        outcomes[result] += 1
        report["rows"].append(dict(code=code, original_rank=rank, status=result))
        if consecutive_failures >= 2:
            break
        wait(.65)
    report.update(attempted=len(report["rows"]), outcomes=dict(outcomes),
                  fresh=outcomes["fresh_tight_book"]+outcomes["fresh_wide_book"],
                  next_analysis_only=[x["code"] for x in report["rows"]
                                      if x["status"]=="fresh_tight_book"],
                  not_sampled=overflow-len(report["rows"]))
    return dict(report, status="sampled" if report["attempted"] else "not_sampled")


def main(root):
    sources = [(w, root / f"{w}-discovery.json") for w in ("US-open","US-late","US-early")]
    found = [(w,path) for w,path in sources if path.is_file() and path.stat().st_size <= 500_000]
    if len(found) != 1:
        result = {"status":"one_discovery_artifact_required", "attempted":0,
                  "observation_only":True, "no_subscriptions":True, "no_telegram":True}
    else:
        w,path = found[0]
        try:
            raw = json.loads(path.read_text(encoding="utf-8"))
            if not isinstance(raw, dict):
                raise ValueError("invalid discovery")
        except (OSError, ValueError):
            raw = {}
        result = audit(raw, w, clock=lambda:datetime.now(NY),
                       load_client=_client, quote=overseas_quote)
    Path("us-overflow-watch.json").write_text(json.dumps(result,indent=2)+"\n",encoding="utf-8")
    print(json.dumps({k:v for k,v in result.items() if k not in {"rows","next_analysis_only"}}))


if __name__ == "__main__":
    p = argparse.ArgumentParser(description=__doc__)
    p.add_argument("artifact_directory", type=Path)
    main(p.parse_args().artifact_directory)
