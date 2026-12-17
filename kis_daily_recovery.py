"""Bounded independent KIS source for KRX and US completed daily histories."""
from collections import Counter
from datetime import timedelta
import re
from concurrent.futures import ThreadPoolExecutor
from time import monotonic

import pandas as pd
import requests

from rest_fallback import _client, _get, _number

PATH = "/uapi/overseas-price/v1/quotations/dailyprice"
LIMIT = 200
BUDGET = 105
VENUES = {"NAS", "NYS", "AMS"}
FIELDS = ("open", "high", "low", "clos", "tvol")
ERRORS = (requests.RequestException, RuntimeError, ValueError, TypeError, KeyError, OSError)


def history(client, route, session, *, get=_get):
    venue, symbol = route
    if venue == "KRX":
        if not re.fullmatch(r"[0-9]{6}", symbol or ""):
            return None, "route_unverified"
        payload = get(client, "/uapi/domestic-stock/v1/quotations/inquire-daily-itemchartprice",
                      "FHKST03010100", {
                          "FID_COND_MRKT_DIV_CODE": "J", "FID_INPUT_ISCD": symbol,
                          "FID_INPUT_DATE_1": (session - timedelta(days=160)).strftime("%Y%m%d"),
                          "FID_INPUT_DATE_2": session.strftime("%Y%m%d"),
                          "FID_PERIOD_DIV_CODE": "D", "FID_ORG_ADJ_PRC": "0",
                      }, timeout=4)
        return parse_history(payload, session, "stck_bsop_date",
                             ("stck_oprc", "stck_hgpr", "stck_lwpr", "stck_clpr", "acml_vol"))
    return us_history(client, route, session, get=get)


def us_history(client, route, session, *, get=_get):
    venue, symbol = route
    if venue not in VENUES or not symbol:
        return None, "route_unverified"
    payload = get(client, PATH, "HHDFS76240000", {
        "AUTH": "", "EXCD": venue, "SYMB": symbol, "GUBN": "0",
        "BYMD": session.strftime("%Y%m%d"), "MODP": "1",
    }, timeout=4)
    return parse_history(payload, session, "xymd", FIELDS)


def parse_history(payload, session, date_field, fields):
    if not payload:
        return None, "provider_unavailable"
    source = payload.get("output2") or ()
    data = {}
    for row in source:
        if not isinstance(row, dict):
            continue
        raw_date = str(row.get(date_field) or "")
        try:
            at = pd.to_datetime(raw_date, format="%Y%m%d", errors="raise")
        except (ValueError, OverflowError):
            continue
        if pd.isna(at) or at.date() > session:
            continue
        values = tuple(_number(row.get(key)) for key in fields)
        if None in values:
            continue
        opening, high, low, closing, volume = values
        if not 0 < low <= min(opening, closing) <= max(opening, closing) <= high or volume < 0:
            continue
        if at in data and data[at] != values:
            return None, "conflicting_rows"
        data[at] = values
    if pd.Timestamp(session) not in data:
        return None, "target_bar_missing"
    if len(data) < 65:
        return None, "history_too_short"
    return pd.DataFrame.from_dict(data, orient="index",
        columns=["Open", "High", "Low", "Close", "Volume"]).sort_index(), "restored"


def choose(stale, failed, expected, *, limit=LIMIT):
    """Use prior liquidity only to order a bounded repair, not to prove eligibility."""
    eligible = sorted(stale, key=lambda r: (-(r["indicators"].get("average_turnover_20d") or 0), r["symbol"]))
    priority = [r["symbol"] for r in eligible[:limit * 3 // 4]]
    from daily_price_retry import choose as rotate
    reserve = rotate([r["symbol"] for r in eligible if r["symbol"] not in priority],
                     failed, expected, limit=limit-len(priority))
    return list(dict.fromkeys([*priority, *reserve]))


def recover(stale, failed, routes, session, *, load_client=_client, read=history,
            clock=monotonic, budget=BUDGET):
    gaps = {r["symbol"] for r in stale} | set(failed)
    targets = choose([r for r in stale if r["symbol"] in routes],
                     [c for c in failed if c in routes], session)
    report = dict(target_session=session.isoformat(), gaps=len(gaps),
                  no_verified_venue=len(gaps - routes.keys()), queued=len(targets),
                  attempted=0, restored=0, outcomes={})
    if not targets:
        return {}, report
    deadline = clock() + budget
    try:
        client = load_client()
    except ERRORS:
        report["status"] = "authentication_or_provider_unavailable"
        return {}, report

    def collect(symbol):
        if clock() >= deadline:
            return symbol, None, "budget_not_attempted"
        try:
            frame, reason = read(client, routes[symbol], session)
        except ERRORS:
            frame, reason = None, "provider_error"
        return symbol, frame, reason

    frames, outcomes = {}, Counter()
    with ThreadPoolExecutor(max_workers=3) as executor:
        for symbol, frame, reason in executor.map(collect, targets):
            outcomes[reason] += 1
            if frame is not None:
                frames[symbol] = frame
    report.update(status="sampled", attempted=sum(outcomes.values())-outcomes["budget_not_attempted"],
                  restored=len(frames), outcomes=dict(outcomes))
    return frames, report


def benchmark(session, *, load_client=_client, read=history):
    """The configured broad US benchmark is SPY, not a substituted different index."""
    try:
        frame, reason = read(load_client(), ("AMS", "SPY"), session)
        return frame, ("kis_spy" if frame is not None else reason)
    except ERRORS:
        return None, "kis_spy_unavailable"
