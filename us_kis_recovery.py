"""Recover missing US decision inputs from KIS, without minting minutes or timestamps."""

import asyncio
from datetime import datetime, timedelta

import requests

from rest_fallback import NY, US_EXCHANGES, _get, _number, overseas_quote
from us_premarket_books import latest, verified

SLOTS = frozenset(range(5))
GRACE = timedelta(seconds=9)
ERRORS = (requests.RequestException, ValueError, RuntimeError, TypeError, KeyError, OSError)


def complete_bars(bars):
    return set(bars) == SLOTS and all(b.get("trade_value", 0) and b["volume"] > 0
                                      for b in bars.values())


def verified_bars(payload, opens, closes):
    """Only complete provider minutes with provider turnover, not close×volume."""
    minute = timedelta(minutes=1)
    if opens.utcoffset() is None or closes.utcoffset() is None:
        return {}
    opens, closes = opens.astimezone(NY), closes.astimezone(NY)
    if opens.second or opens.microsecond or closes-opens != 25*minute:
        return {}
    rows = {}
    for row in payload.get("output2") or ():
        if not isinstance(row, dict):
            continue
        try:
            at = datetime.strptime(str(row["xymd"])+str(row["xhms"]), "%Y%m%d%H%M%S").replace(tzinfo=NY)
        except (KeyError, TypeError, ValueError):
            continue
        if not opens <= at < closes or at.second:
            continue
        values = tuple(_number(row.get(k)) for k in ("open","high","low","last","evol","eamt"))
        if None in values:
            return {}
        o,h,l,c,v,cash = values
        if not (0 < l <= min(o,c) <= max(o,c) <= h and v >= 0
                and l*v-.005 <= cash <= h*v+.005 and (cash == 0 if v == 0 else cash > 0)):
            return {}
        if at in rows and rows[at] != values:
            return {}
        rows[at] = values
    if len(rows) != 25:
        return {}
    bars = {}
    for i in range(25):
        at = opens + i*minute
        o,h,l,c,v,cash = rows[at]
        b = bars.setdefault(i//5, dict(open=o, high=h, low=l, volume=0., trade_value=0.))
        b.update(high=max(h,b["high"]), low=min(l,b["low"]), close=c, last=at,
                 volume=b["volume"]+v, trade_value=b["trade_value"]+cash)
    return bars if complete_bars(bars) else {}


def read_bars(client, code, opens, closes, *, anchored=False):
    if code[1:4] not in US_EXCHANGES or not code[4:] or not code.startswith("D"):
        return {}
    # First read the latest page. On retry request the actual decision window
    # instead of repeatedly reading a rolling page which may omit the window.
    payload = _get(client, "/uapi/overseas-price/v1/quotations/inquire-time-itemchartprice",
                   "HHDFS76950200", dict(AUTH="", EXCD=code[1:4], SYMB=code[4:],
                    NMIN="1", PINC="1" if anchored else "0", NEXT="1" if anchored else "",
                    NREC="120", FILL="",
                    KEYB=closes.astimezone(NY).strftime("%Y%m%d%H%M%S") if anchored else ""),
                   timeout=3, **({"tr_cont": "N"} if anchored else {}))
    return verified_bars(payload, opens, closes)


def read_anchored_bars(client, code, opens, closes):
    return read_bars(client, code, opens, closes, anchored=True)


def late_stream_book_ok(book, code, received, opens):
    """A valid book can arrive during REST repair with a pre-cutoff event time."""
    from us_premarket_books import event_time
    return verified(book, code, received) and event_time(book) >= opens


def read_quote(client, symbol, exchange):
    return overseas_quote(client, symbol, exchange, timeout=2.5)


async def repair(client, symbols, bars, quotes, fallback, rejected, incomplete, opens, closes, now,
                 *, fetch_bars=read_bars, fetch_quote=read_quote, retry_bars=None,
                 pause=asyncio.sleep, parallel=4):
    """Up to two reads per gap, capped in wall clock. Mutate only from verified responses."""
    if client is None or not closes <= now() < closes+GRACE:
        return {}
    deadline = closes+GRACE
    if retry_bars is None:
        retry_bars = read_anchored_bars if fetch_bars is read_bars else fetch_bars
    diag = {}
    throttle = asyncio.Semaphore(parallel)
    timings = {}
    planned = set()

    async def query(code, kind):
        state = diag.setdefault(code, {})
        planned.add((code,kind))
        async with throttle:
            # While waiting for a REST worker, a valid streaming quote may
            # already have arrived. Do not spend a worker on a book that will
            # remain usable for the entire remaining verification window.
            if kind == "quote" and latest(quotes.get(code),fallback.get(code),code,deadline):
                state[kind] = "fresh_book_available"
                return
            while now() < deadline and state.get(kind+"_attempts",0) < 2:
                attempts = state.get(kind+"_attempts", 0)
                if kind == "quote" and attempts:
                    # Avoid reading the same stale snapshot twice in rapid succession.
                    await pause(min(1.0, max(0., (deadline-now()).total_seconds()-2.5)))
                    if now() >= deadline:
                        state[kind] = "deadline"
                        return
                    if latest(quotes.get(code), fallback.get(code), code, now()):
                        state[kind] = "fresh_book_available"
                        return
                state[kind+"_attempts"] = attempts + 1
                state[kind] = "pending"
                try:
                    if kind == "bars":
                        reader = retry_bars if attempts else fetch_bars
                        if attempts and reader is read_anchored_bars:
                            state["chart_retry"] = "window_cursor"
                        found = await asyncio.to_thread(reader,client,code,opens,closes)
                    else:
                        found = await asyncio.to_thread(fetch_quote,client,code[4:],code[1:4])
                    checked = now()
                    if checked >= deadline:
                        state[kind] = "deadline"
                        return
                    if (complete_bars(found or {}) if kind == "bars" else verified(found,code,checked)):
                        state[kind] = "recovered"
                        if kind == "bars":
                            bars[code] = found
                            incomplete.discard(code)
                            timings[code] = checked
                        else:
                            fallback[code] = latest(fallback.get(code),found,code,checked)
                        return
                    state[kind] = "unconfirmed"
                except ERRORS:
                    state[kind] = "provider_error"
                if state[kind+"_attempts"] < 2:
                    # Give other tickers their first request before this retry.
                    break

    chart_codes = [c for c in symbols if c in rejected or c in incomplete or not complete_bars(bars[c])]
    started_at = now()
    quote_codes = [c for c in symbols if latest(quotes.get(c),fallback.get(c),c,started_at) is None]
    if not chart_codes and not quote_codes:
        return {}
    ranks = {code: rank for rank, code in enumerate(symbols)}
    first = [(c,kind) for kind,codes in (("bars",chart_codes),("quote",quote_codes)) for c in codes]
    first.sort(key=lambda job:(ranks[job[0]], job[1]))
    planned.update(first)

    async def batches():
        # A still-usable book does not take a worker from an actual chart or
        # book gap. Re-evaluate the remaining books from the live stream
        # after this pass, rather than blindly using the old snapshots.
        await asyncio.gather(*(query(c,k) for c,k in first))
        at = now()
        missing = [(c,"quote") for c in symbols if not latest(quotes.get(c),fallback.get(c),c,at)]
        missing_set = set(missing)
        retries = [(c,k) for c,k in first if k == "bars" and diag.get(c,{}).get(k)!="recovered"]
        endangered = [(c,"quote") for c in symbols if
                      (c,"quote") not in missing_set and diag.get(c,{}).get("quote") != "recovered"
                      and latest(quotes.get(c),fallback.get(c),c,deadline) is None]
        essential = sorted([*missing,*retries],
                           key=lambda job:(diag.get(job[0],{}).get(job[1]+"_attempts",0), ranks[job[0]], job[1]))
        next_jobs = [*essential,*endangered]
        planned.update(next_jobs)
        await asyncio.gather(*(query(c,k) for c,k in next_jobs))

    try:
        await asyncio.wait_for(batches(),max(0,(deadline-now()).total_seconds()))
    except TimeoutError:
        pass
    for code, kind in sorted(planned):
        state = diag.setdefault(code,{})
        attempts = state.get(kind+"_attempts",0)
        if not attempts and kind not in state:
            state[kind+"_attempts"] = 0
            state[kind] = "budget_not_started"
        elif state.get(kind) == "pending":
            state[kind] = "deadline"
    at = now()
    for c in symbols:
        if c in timings and latest(quotes.get(c),fallback.get(c),c,at):
            rejected.discard(c)
    return diag
