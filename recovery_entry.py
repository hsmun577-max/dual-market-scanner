"""Quiet-base recovery: watch before a major resistance, trade only on confirmed demand."""
from datetime import datetime
import json
from math import isfinite
import re

from candidate_selection import MIN_AVERAGE_TURNOVER, instrument_rejection_reason, meets_price_floor
from prebreak_watch import net_reward_risk
from research_asset import is_fund
from surge_continuation import above_gain_cap

SOURCE = "early_recovery"
MAX_EXTRA = 2


def number(value):
    return float(value) if isinstance(value, (float, int)) and not isinstance(value, bool) and isfinite(value) else None


def candidate(row, date):
    symbol = row.get("symbol") or ""
    v = row.get("indicators") or {}
    if (row.get("market") != "KR" or not re.fullmatch(r"[0-9]{6}\.K[QS]", symbol)
            or is_fund(row) or instrument_rejection_reason(symbol,row.get("name"),row.get("asset_type"))
            or row.get("nonchart_risk") or v.get("data_date") != date
            or v.get("breakdown") or v.get("overheated")):
        return None
    price, low, m5, m20, m60, average, relative, week = (
        number(v.get(k)) for k in ("price","low","ma5","ma20","ma60","average_turnover_20d",
                                   "relative_strength","return_5d"))
    if (None in (price, low, m5, m20, m60, average, relative, week)
            or not 0 < low <= price < min(m20,m60) or not 0 < m5
            or not .89 <= price / m20 <= .985 or price / m5 < .97
            or not -.12 <= week <= .08 or relative <= 0
            or average < MIN_AVERAGE_TURNOVER["KR"] or not meets_price_floor(symbol,"KR",price)):
        return None
    return dict(source=SOURCE, symbol=symbol, name=row.get("name") or symbol,
                session=date, reference_close=price, previous_low=low, pivot=m20,
                average_turnover=average, relative=relative)


def select(path, date, existing, capacity=18, *, live_rank=(), current_session=None):
    """Do not throw away an already-watched name; reserve only spare subscriptions."""
    try:
        report = json.loads(path.read_text(encoding="utf-8"))
        rows = report["results"]
    except (OSError, KeyError, TypeError, ValueError):
        return {}
    matches = {}
    for row in rows:
        setup = candidate(row,date)
        if setup:
            matches.setdefault(setup["symbol"][:6], setup)
    live = {r.get("symbol"): r["turnover"] for r in live_rank if current_session
            and r.get("data_date") == current_session and r.get("intraday") is True
            and (number(r.get("return_pct")) or 0) > 0 and (number(r.get("turnover")) or 0) > 0}
    # A newly observed current-session move outranks old relative strength. The
    # rank only allocates a feed slot; it cannot substitute for a live buy check.
    ranked = sorted(matches, key=lambda k:(-live.get(k,0),-matches[k]["average_turnover"],
                                           -matches[k]["relative"],k))
    new = [k for k in ranked if k not in existing][:min(MAX_EXTRA,max(0,capacity-len(existing)))]
    return {k:matches[k] for k in [*new,*(k for k in ranked if k in existing)]}


def assess(setup, tape, quote, at, baseline, *, spread_limit, quote_age_limit):
    # A lower-volume previous day is allowed in discovery only; current trade
    # volume must come from the exact historical clock slot.
    if not number(baseline) or baseline <= 0:
        return "historical_volume_unverified", None
    if set(tape) != set(range(5)):
        return "early_recovery_incomplete_tape", None
    def bar(item):
        keys = ("open","high","low","close","volume","trade_value")
        values = [number(item.get(k)) for k in keys]
        return (all(v is not None and v > 0 for v in values)
                and values[2] <= min(values[0],values[3]) <= max(values[0],values[3]) <= values[1])
    if not all(bar(row) for row in tape.values()):
        return "early_recovery_incomplete_tape", None
    ratio = tape[2]["volume"] / baseline
    vwap = sum(b["trade_value"] for b in tape.values()) / sum(b["volume"] for b in tape.values())
    previous, lower, pivot = (setup[k] for k in ("reference_close","previous_low","pivot"))
    if ratio < 2.5:
        return "early_recovery_weak_demand", None
    try:
        age = (at - datetime.fromisoformat(quote["event_time"])).total_seconds()
        ask,bid = (number(quote[k]) for k in ("ask","bid"))
    except (KeyError, TypeError, ValueError):
        return "unusable_quote", None
    if (not bid or not ask or not 0 < bid <= ask or not 0 <= age <= quote_age_limit
            or (ask-bid)*200/(ask+bid)>spread_limit):
        return "unusable_quote", None
    support = min(tape[3]["low"],tape[4]["low"])
    if (min(b["low"] for b in tape.values()) < lower
            or not min(tape[0]["low"],tape[1]["low"]) < support
            or tape[4]["close"] <= max(tape[0]["open"],tape[3]["close"],vwap,previous)
            or bid < max(vwap,previous,tape[0]["open"],support)
            or ask > tape[4]["close"] * 1.005
            or max(b["high"] for b in tape.values()) >= pivot or ask >= pivot
            or above_gain_cap(ask,previous)):
        return "early_recovery_not_confirmed", None
    # Existing starter sizing checks tape, verified forecast and spread again.
    # Define stop below the observed pullback, rather than a distant daily low.
    stop = max(ask*.97,support * .998)
    reward = net_reward_risk(ask,stop-(ask-bid),pivot-(ask-bid))
    if reward is None or reward < 2:
        return "early_recovery_insufficient_reward", None
    return "shadow_only", dict(entry=ask,stop=stop,first_resistance=pivot,volume_ratio=ratio,
                               reward_risk=reward,evidence=SOURCE)
