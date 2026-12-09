"""Domestic pre-breakout research/watch; deliberately not an executable entry."""
import math
import json
import re

from candidate_selection import (MIN_AVERAGE_TURNOVER, instrument_rejection_reason,
                                 meets_price_floor)
from research_asset import is_fund

SOURCE = "prebreak_watch"
MAX_ROWS = 3


def positive(value):
    return isinstance(value, (int, float)) and not isinstance(value, bool) and math.isfinite(value) and value > 0


def daily_structure(bars):
    """20 completed (open, high, low, close, volume) rows, oldest first."""
    if len(bars) != 20 or any(len(b) != 5 or not all(positive(v) for v in b)
                              or not b[2] <= min(b[0], b[3]) <= max(b[0], b[3]) <= b[1]
                              for b in bars):
        return None
    base = bars[-5:]
    price = base[-1][3]
    base_high = max(b[1] for b in base)
    low = min(b[2] for b in base[-2:])
    if not min(b[2] for b in base[:2]) < min(b[2] for b in base[2:]) <= low < price:
        return None
    earlier = bars[:-5]
    old_range = max(b[1] for b in earlier) - min(b[2] for b in earlier)
    new_range = base_high - min(b[2] for b in base)
    if not 0 < new_range <= .65 * old_range or new_range > .085 * price:
        return None
    down = [b[4] for prev, b in zip(bars[-6:-1], base) if b[3] < prev[3]]
    up = [b[4] for prev, b in zip(bars[-6:-1], base) if b[3] > prev[3]]
    if not down or not up or sum(down) / len(down) >= sum(up) / len(up):
        return None
    peak = max(b[1] for b in earlier)
    if base_high >= peak:
        return None
    # An early reversal can be far below its old peak. Use its closest verified
    # overhead swing high instead of treating the far-away 20-day peak as reward.
    rebound = price < .92 * peak
    local_highs = [earlier[i][1] for i in range(1, len(earlier)-1)
                   if earlier[i][1] > max(earlier[i-1][1], earlier[i+1][1])]
    resistance = min((h for h in [*local_highs, peak] if h > base_high), default=peak)
    if not .025 <= resistance / price - 1 <= .12:
        return None
    return dict(kind="rebound" if rebound else "compression", pivot=resistance,
                local_trigger=max(b[1] for b in base[-2:]), support=low,
                base_range=new_range / price)


def ranked(report, session):
    picks = {}
    if not session:
        return []
    for row in report.get("results") or ():
        symbol = row.get("symbol") or ""
        v = row.get("indicators") or {}
        setup = v.get(SOURCE) or {}
        avg, price, rs = (v.get(k) for k in ("average_turnover_20d", "price", "relative_strength"))
        if (row.get("market") != "KR" or not re.fullmatch(r"[0-9]{6}\.K[QS]", symbol)
                or is_fund(row) or instrument_rejection_reason(symbol, row.get("name"), row.get("asset_type"))
                or row.get("nonchart_risk") or v.get("breakdown") or v.get("overheated")
                or v.get("data_date") != session or v.get("market_lag_sessions") != 0
                or not positive(avg) or avg < MIN_AVERAGE_TURNOVER["KR"]
                or not positive(price) or not meets_price_floor(symbol, "KR", price)
                or not positive(rs) or not isinstance(setup, dict)):
            continue
        trigger, pivot, support = (setup.get(k) for k in ("local_trigger","pivot","support"))
        if (not all(map(positive, (trigger, pivot, support)))
                or not support < price <= trigger < pivot):
            continue
        picks[symbol] = dict(kind=setup.get("kind"), pivot=pivot, local_trigger=trigger, support=support,
                             base_range=setup.get("base_range") or 0, symbol=symbol,
                             name=row.get("name") or symbol, average_turnover=avg,
                             high_surge=(v.get("early_surge") or {}).get("high") is True)
    return sorted(picks.values(), key=lambda r: (not r["high_surge"],r["base_range"],
                                                 -r["average_turnover"],r["symbol"]))


def lines(report, session):
    rows = ranked(report, session)
    if not rows:
        return []
    result = ["🔎 돌파 전 선행 관찰 · 매수 아님"]
    for r in rows[:MAX_ROWS]:
        label = "반등형" if r["kind"] == "rebound" else "가격 압축형"
        model = " · 3일 내 +10% 모델 상위군(참고)" if r["high_surge"] else ""
        result.append(f"• {r['name']} ({r['symbol'][:6]}) · {label} · 눌림 회복 기준 {r['local_trigger']:,.0f}원"
                      f" / 주요 저항 {r['pivot']:,.0f}원{model}")
    return result


def net_reward_risk(entry, support, resistance, roundtrip=.003):
    """Approximate costs on both sides of the reward/risk comparison."""
    if not all(map(positive, (entry, support, resistance))) or not support < entry < resistance:
        return None
    cost = entry * roundtrip
    return (resistance - entry - cost) / (entry - support + cost)


def completed_hour(frame, opens, at):
    """One exchange-aligned completed hour ending before at; no gap-filled candles."""
    from datetime import timedelta
    import pandas as pd
    if (frame is None or frame.index.tz is None or not frame.index.is_unique
            or opens.tzinfo is None or at.tzinfo is None
            or (at - opens) // timedelta(hours=1) < 1):
        return None
    end = opens + ((at - opens) // timedelta(hours=1)) * timedelta(hours=1)
    start = end - timedelta(hours=1)
    data = frame[["Open","High","Low","Close","Volume"]].copy().sort_index()
    data.index = data.index.tz_convert(opens.tzinfo)

    def window(anchor, exclude_open=None):
        clocks = pd.date_range(anchor, periods=12, freq="5min")
        rows = list(data.reindex(clocks).itertuples(index=False,name=None))
        if not all(all(map(positive,b[:4])) and b[2] <= min(b[0],b[3]) <= max(b[0],b[3]) <= b[1]
                   for b in rows):
            return None
        # One supplier publishes a zero placeholder on the first opening candle.
        # Never infer that volume or include unequal intervals. Keep all price bars,
        # and compare :05–:59 on both sides only for that explicit opening zero.
        skip = (anchor.time() == opens.time() and rows[0][4] == 0) if exclude_open is None else exclude_open
        if not all(positive(b[4]) for b in rows[int(skip):]):
            return None
        return dict(open=rows[0][0], close=rows[-1][3], high=max(b[1] for b in rows),
                    low=min(b[2] for b in rows), volume=sum(b[4] for b in rows[int(skip):]),
                    volume_minutes=55 if skip else 60)

    current = window(start)
    if current is None:
        return None
    dates = sorted({stamp.date() for stamp in data.index if stamp.date() < start.date()})[-5:]
    references = [window(start.replace(year=d.year,month=d.month,day=d.day),
                         current["volume_minutes"] == 55) for d in dates]
    volumes = [r["volume"] for r in references if r is not None]
    if len(volumes) < 3:
        return None
    return dict(**current, volume_ratio=current["volume"]/(sum(volumes)/len(volumes)), end=end.isoformat())


def assess(setup, hour, quote, at, previous_close, *, relative_ok=False, catalyst=False,
           context_ok=False, technical_ok=False, spread_limit=.5, quote_age_limit=30):
    """Record a candidate without producing any buy row, hold, exit, or order."""
    from datetime import datetime, timedelta
    from surge_continuation import above_gain_cap
    if not hour:
        return "missing_completed_hour", None
    try:
        hour_age = at - datetime.fromisoformat(hour["end"])
        if not timedelta(0) <= hour_age < timedelta(hours=1):
            return "missing_completed_hour", None
    except (KeyError, ValueError, TypeError):
        return "missing_completed_hour", None
    if not all(map(positive, (previous_close, setup.get("support"), setup.get("pivot"),
                              setup.get("local_trigger"), hour.get("volume_ratio")))):
        return "unverified_reference", None
    support, trigger, pivot = (setup[k] for k in ("support","local_trigger","pivot"))
    if hour["low"] <= support or not trigger < hour["close"] < pivot or hour["high"] >= pivot:
        return "no_prebreak_reclaim", None
    if hour["volume_ratio"] < 1.8:
        return "weak_same_hour_volume", None
    if not quote:
        return "missing_quote", None
    try:
        age = (at - datetime.fromisoformat(quote["event_time"])).total_seconds()
    except (ValueError, TypeError, KeyError):
        return "missing_quote", None
    ask, bid = quote.get("ask"), quote.get("bid")
    if (not 0 <= age <= quote_age_limit or not all(map(positive,(ask,bid)))
            or not 0 < bid <= ask or (ask-bid) / ((bid+ask)/2) * 100 > spread_limit):
        return "unusable_quote", None
    if not trigger < bid <= ask < pivot or bid < hour["open"] or above_gain_cap(ask, previous_close):
        return "price_not_in_prebreak_window", None
    if not relative_ok or not context_ok:
        return "context_unverified", None
    if not catalyst:
        if not technical_ok:
            return "context_unverified", None
        if (hour["volume_ratio"] < 2.5 or hour["high"] <= hour["low"]
                or (hour["close"]-hour["low"])/(hour["high"]-hour["low"]) < .65):
            return "standalone_demand_unconfirmed", None
    stop = max(support, ask*.97)
    # Cross the spread on entry and account for an equal absolute spread on exit.
    ratio = net_reward_risk(ask, stop-(ask-bid), pivot-(ask-bid))
    if ratio is None or ratio < 2:
        return "insufficient_reward_to_first_resistance", None
    return "shadow_only", dict(entry=ask, stop=stop, first_resistance=pivot,
                               volume_ratio=hour["volume_ratio"], reward_risk=ratio,
                               hour_end=hour["end"], volume_minutes=hour.get("volume_minutes",60), evidence="issuer_catalyst" if catalyst else "standalone_demand")


ENTRY_SOURCE = "prebreak_starter"
RISK_BUDGET_KRW = 10_000
NOTIONAL_LIMIT_KRW = 300_000
COST_RATE = .003


def starter_plan(plan, quote, tape, forecast_price, *, stop_slots=None):
    """Size one unleveraged starter ticket; it is an alert, never an order."""
    from tradable_signal import floor_order_price, round_trigger
    if not plan or not quote or not positive(forecast_price) or set(tape) != set(range(5)):
        return None
    entry = plan["entry"]
    target = floor_order_price(min(plan["first_resistance"], forecast_price, entry*1.06))
    stop = round_trigger(plan["stop"])
    spread = quote["ask"]-quote["bid"]
    # For a recovery, earlier lows existed before its new support was formed.
    # They cannot disprove the later support, but all five bars must still exist.
    if stop_slots is None:
        stop_slots = tape.keys()
    if (not stop < quote["bid"] <= entry < target or not stop_slots
            or not set(stop_slots) <= tape.keys()
            or any(not b.get("trade_value") or not positive(b.get("low")) or not positive(b.get("high"))
                   or (i in stop_slots and b["low"] <= stop) or b["high"] >= plan["first_resistance"]
                   for i, b in tape.items())):
        return None
    ratio = net_reward_risk(entry, stop-spread, target-spread, COST_RATE)
    if ratio is None or ratio < 2:
        return None
    risk_per_share = entry-stop+spread+entry*COST_RATE
    shares = min(int(RISK_BUDGET_KRW//risk_per_share),int(NOTIONAL_LIMIT_KRW//(entry*(1+COST_RATE))))
    if shares < 1:
        return None
    return dict(**plan, target=target, exit_stop=stop, shares=shares, actual_reward_risk=ratio)


def spare_candidates(path, session, exclude, limit):
    if limit <= 0:
        return {}
    try:
        report = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, ValueError, TypeError):
        return {}
    if not isinstance(report,dict):
        return {}
    rows = [r for r in ranked(report,session) if r["symbol"][:6] not in exclude]
    return {r["symbol"][:6]:dict(**r, source=ENTRY_SOURCE) for r in rows[:limit]}


def hour_recovery(fetch, tickers, session_open, deadline, destination, *, now, wait):
    """Refetch only unresolved symbols after the full hour can be published."""
    from datetime import timedelta
    closed_at = session_open + timedelta(hours=1)
    for minutes in (2, 10):
        check_at = closed_at + timedelta(minutes=minutes)
        delay = (check_at-now()).total_seconds()
        if delay > 0:
            wait(delay)
        if now() >= deadline:
            return
        unresolved = [code for code in tickers if destination.get(code) is None]
        if not unresolved:
            return
        try:
            data = fetch(unresolved)
        except (OSError, RuntimeError, ValueError, TypeError):
            continue
        received = now()
        if data is None or received >= deadline:
            continue
        for code in unresolved:
            try:
                result = completed_hour(data[tickers[code]], session_open, received)
            except (KeyError, ValueError, TypeError, AttributeError):
                continue
            if result is not None:
                destination[code] = result
