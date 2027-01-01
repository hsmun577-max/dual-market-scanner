"""사후 성적표 기록기 — 발굴·매수 계획 픽의 포착 후 수익률을 나중에 채점한다.

2027-01-01 사용자 지시("스캐너는 상승할종목 골라내는것에 집중", 1단계 PR2). 이 모듈은
**기록과 채점만** 한다: 주문·매수 판단을 만들지 않고, `preopen_signals`·`exit_watch`·
매매 규칙을 바꾸지 않는다.

흐름:
1. `build_picks(report, market, captured_at)` — 장전 보고서의 `discovery_ranking`(⑦)과
   `conditional_buy` 행에서 `pick` 레코드를 만든다.
2. `evaluate_picks(picks, price_history, horizons=(3,5,10,20), benchmark_history=None)` —
   포착 시점 종가 `close[t]`를 기준가로 +3/+5/+10/+20거래일의 수익률·초과수익·MFE/MAE·
   +6%/−3%(펀드 −2%) 선터치 여부를 계산한다. 아직 모자란 기간은 `pending`으로 남긴다.
3. `summarize_scorecard(picks, outcomes)` — (track, tag, above_ma20, market, horizon)과
   coverage 버킷별로 n·완료율·평균/중앙 수익률·초과수익·승률·MFE/MAE·선터치율을 집계하고
   JSON + 10줄 내외 한국어 요약을 만든다.
4. `save_scorecard(...)` — `scorecard/YYYY-MM-DD-<MARKET>.json`에 날짜·시장당 1회
   멱등 저장한다. 원격 데이터 브랜치 push는 `SCORECARD_PUSH_DATA_BRANCH=1`(또는
   `push=True`)을 준 opt-in에서만 시도하고, 실패해도 예외를 밖으로 던지지 않는다.

MFE/MAE는 일봉 high/low 기준 "터치 가능 상한"이지 체결가가 아니다. 같은 날 +6%와
손절선을 둘 다 터치한 봉은 어느 쪽이 먼저인지 알 수 없으므로 둘 다 도달로 세고
`ambiguous`를 true로 표시한다.
"""
from __future__ import annotations

import argparse
import base64
import json
import math
import os
import statistics
import subprocess
import tempfile
from datetime import datetime, timezone
from pathlib import Path

import discovery_rank
from exit_policy import DEFAULT_TAKE_PROFIT_PCT, FUND_STOP_PCT, STOCK_STOP_PCT, classify_asset
from candidate_selection import index_symbol_for

PICK_SCHEMA = "pick_scorecard_v1"
CAPTURE_SCHEMA = "pick_scorecard_capture_v1"
SUMMARY_SCHEMA = "pick_scorecard_summary_v1"
DEFAULT_HORIZONS = (3, 5, 10, 20)
DATA_BRANCH = "scorecard-data"
PUSH_ENV = "SCORECARD_PUSH_DATA_BRANCH"
LOCAL_ARTIFACT_PREFIX = "scorecard-"

COVERAGE_BUCKETS = (
    ("ge_0.9", 0.9, None),
    ("0.8-0.9", 0.8, 0.9),
    ("lt_0.8", None, 0.8),
)


def _number(value):
    if isinstance(value, bool):
        return None
    try:
        result = float(value)
    except (TypeError, ValueError):
        return None
    return result if math.isfinite(result) else None


def _round(value, digits=4):
    number = _number(value)
    return round(number, digits) if number is not None else None


def _iso(value):
    if value is None:
        return None
    if hasattr(value, "isoformat"):
        return value.isoformat()
    return str(value)


def _date_text(value):
    """YYYY-MM-DD (or '' for None). Accepts date/datetime/Timestamp/'YYYY-MM-DD…'."""
    if value is None:
        return None
    if not isinstance(value, str):
        inner = getattr(value, "date", None)
        if callable(inner):
            try:
                value = inner()
            except Exception:
                pass
        value = getattr(value, "date", value)
        value = str(value)
    text = str(value).strip()[:10]
    if len(text) == 10 and text[4] == "-" and text[7] == "-":
        return text
    return None


def theme_map(report, market):
    themes = {}
    for item in ((report.get("theme_research_priority") or {}).get(market) or []):
        if isinstance(item, dict) and item.get("symbol") and item.get("theme"):
            themes[str(item["symbol"])] = item["theme"]
    for snap in report.get("theme_sectors") or []:
        if not isinstance(snap, dict) or snap.get("market") not in (None, market):
            continue
        for row in snap.get("rows") or []:
            if not isinstance(row, dict):
                continue
            for symbol in row.get("symbols") or []:
                themes.setdefault(str(symbol), row.get("name"))
    return {key: value for key, value in themes.items() if key and value}


def _theme_for(report, market, symbol, themes=None):
    themes = themes if themes is not None else theme_map(report, market)
    symbol = str(symbol or "")
    return themes.get(symbol) or themes.get(symbol.split(".")[0])


def _sector(row):
    company = (row or {}).get("company_analysis") or {}
    for key in ("domestic_industry_name", "sector", "industry"):
        if company.get(key):
            return company[key]
    return None


def _market_regime(row, market):
    values = (row or {}).get("indicators") or {}
    above = values.get("market_above_ma20")
    return {"above_ma20": above if isinstance(above, bool) else None,
            "index_symbol": index_symbol_for((row or {}).get("symbol"), market)}


def as_of_session_for(report, market, picks=None):
    report = report or {}
    ranking = (report.get("discovery_ranking") or {}).get(market) or {}
    if ranking.get("as_of_session"):
        return str(ranking["as_of_session"])
    if picks:
        dates = sorted({p.get("as_of_session") for p in picks if p.get("as_of_session")})
        if dates:
            return dates[0]
    sessions = report.get("preopen_sessions") or {}
    if isinstance(sessions, dict) and sessions.get(market):
        return str(sessions[market])
    part = (report.get("buy_evaluation_by_market") or {}).get(market) or {}
    if isinstance(part, dict) and part.get("previous_session"):
        return str(part["previous_session"])
    dates = sorted({_date_text((row.get("indicators") or {}).get("data_date"))
                    for row in report.get("results") or []
                    if isinstance(row, dict) and row.get("market") == market
                    and _date_text((row.get("indicators") or {}).get("data_date"))})
    return dates[0] if dates else None


def _plan_tracks(row, item):
    tracks = []
    if item:
        tracks.append("discovery_top10")
    plan = (row or {}).get("preopen_signal") or {}
    if plan.get("status") == "conditional_buy":
        if "conditional_buy" not in tracks:
            tracks.append("conditional_buy")
        track = plan.get("track") or plan.get("strategy") or "trend"
        if track not in tracks:
            tracks.append(track)
    return tracks


def _pick_from_row(row, item, *, market, captured, default_as_of, report, themes):
    symbol = str(row.get("symbol"))
    forecast = row.get("company_forecast") or {}
    values = row.get("indicators") or {}
    as_of = (_date_text(values.get("data_date")) or (item or {}).get("as_of_session")
             or default_as_of)
    theme = (item or {}).get("theme") or _theme_for(report, market, symbol, themes)
    sector = (item or {}).get("sector") or _sector(row)
    tags = list((item or {}).get("factor_tags") or
                discovery_rank.factor_tags(row, theme=theme))
    missing_src = ((item or {}).get("missing_keys") if item else None)
    if missing_src is None:
        missing_src = forecast.get("missing_dimensions") or []
    plan = row.get("preopen_signal") or {}
    asset_class = ((item or {}).get("asset_class")
                   or classify_asset(row)[0])
    regime = ((item or {}).get("market_regime") or _market_regime(row, market))
    return {
        "schema": PICK_SCHEMA,
        "pick_id": f"{market}:{symbol}:{as_of}",
        "captured_at": captured,
        "as_of_session": as_of,
        "market": market,
        "symbol": symbol,
        "name": (item or {}).get("name") or row.get("name") or symbol,
        "close": _round((item or {}).get("close") if (item or {}).get("close") is not None
                        else values.get("price")),
        "asset_class": asset_class,
        "instrument": ((item or {}).get("instrument") or forecast.get("instrument")
                       or ("listed_fund" if asset_class == "fund" else "operating_company")),
        "discovery_rank": (item or {}).get("rank"),
        "composite_score": _round((item or {}).get("composite_score")
                                  if (item or {}).get("composite_score") is not None
                                  else forecast.get("composite_score")),
        "direction_score": _round(forecast.get("direction_score"), 6),
        "data_coverage": _round((item or {}).get("data_coverage")
                                if (item or {}).get("data_coverage") is not None
                                else forecast.get("data_coverage")),
        "components": dict(forecast.get("components") or {}),
        "missing_dimensions": list(missing_src or []),
        "tracks": _plan_tracks(row, item),
        "preopen_decision": row.get("preopen_decision") or (item or {}).get("preopen_decision"),
        "buy_blocked": (bool((item or {}).get("buy_blocked"))
                        if (item or {}).get("buy_blocked") is not None
                        else discovery_rank.buy_blocked(row)),
        "tags": tags,
        "sector": sector,
        "theme": theme,
        "market_regime": dict(regime or {"above_ma20": None,
                                         "index_symbol": index_symbol_for(symbol, market)}),
        "strategy": plan.get("strategy") if plan.get("status") == "conditional_buy" else
                    (item or {}).get("strategy"),
        "quality_grade": forecast.get("quality_grade") or (item or {}).get("quality_grade"),
    }


def _pick_from_item(item, *, market, captured, default_as_of):
    symbol = str(item.get("symbol") or "")
    as_of = item.get("as_of_session") or default_as_of
    return {
        "schema": PICK_SCHEMA,
        "pick_id": f"{market}:{symbol}:{as_of}",
        "captured_at": captured,
        "as_of_session": as_of,
        "market": market,
        "symbol": symbol,
        "name": item.get("name") or symbol,
        "close": _round(item.get("close")),
        "asset_class": item.get("asset_class") or "stock",
        "instrument": item.get("instrument") or "operating_company",
        "discovery_rank": item.get("rank"),
        "composite_score": _round(item.get("composite_score")),
        "direction_score": None,
        "data_coverage": _round(item.get("data_coverage")),
        "components": {},
        "missing_dimensions": list(item.get("missing_keys") or []),
        "tracks": ["discovery_top10"],
        "preopen_decision": item.get("preopen_decision"),
        "buy_blocked": bool(item.get("buy_blocked")),
        "tags": list(item.get("factor_tags") or []),
        "sector": item.get("sector"),
        "theme": item.get("theme"),
        "market_regime": dict(item.get("market_regime") or {"above_ma20": None,
                                                            "index_symbol": index_symbol_for(symbol, market)}),
        "strategy": item.get("strategy"),
        "quality_grade": item.get("quality_grade"),
    }


def build_picks(report, market, captured_at):
    """`discovery_ranking` 항목과 `conditional_buy` 계획에서 픽 레코드를 만든다."""
    report = report or {}
    market = market or "KR"
    captured = _iso(captured_at) or datetime.now(timezone.utc).isoformat()
    ranking = (report.get("discovery_ranking") or {}).get(market) or {}
    items = [item for item in (ranking.get("items") or []) if isinstance(item, dict)]
    default_as_of = (ranking.get("as_of_session") or as_of_session_for(report, market)
                     or captured[:10])
    rows = {}
    for row in report.get("results") or []:
        if isinstance(row, dict) and row.get("market") == market and row.get("symbol"):
            rows[str(row["symbol"])] = row
    themes = theme_map(report, market)
    picks = {}
    ranked_symbols = set()
    for item in items:
        symbol = str(item.get("symbol") or "")
        if not symbol:
            continue
        ranked_symbols.add(symbol)
        row = rows.get(symbol)
        if row is not None:
            pick = _pick_from_row(row, item, market=market, captured=captured,
                                  default_as_of=default_as_of, report=report, themes=themes)
        else:
            pick = _pick_from_item(item, market=market, captured=captured,
                                   default_as_of=default_as_of)
        picks[pick["pick_id"]] = pick
    # ④ 매수 계획이 있지만 발굴 TOP 10 밖인 종목도 추적한다(계획의 성적도 봐야 하므로).
    for symbol, row in rows.items():
        if symbol in ranked_symbols:
            continue
        plan = row.get("preopen_signal") or {}
        if plan.get("status") != "conditional_buy":
            continue
        pick = _pick_from_row(row, None, market=market, captured=captured,
                              default_as_of=default_as_of, report=report, themes=themes)
        picks[pick["pick_id"]] = pick
    return sorted(picks.values(), key=lambda pick: (
        pick.get("discovery_rank") is None, pick.get("discovery_rank") or 0,
        str(pick.get("symbol"))))


# --------------------------------------------------------------------------- evaluation

_DATE_KEYS = ("date", "data_date", "session", "day", "Date", "index", "datetime")
_CLOSE_KEYS = ("close", "Close", "adj_close", "Adj Close")
_HIGH_KEYS = ("high", "High")
_LOW_KEYS = ("low", "Low")


def _first_value(mapping, keys):
    for key in keys:
        if key in mapping and mapping[key] is not None:
            return mapping[key]
    lowered = {str(k).lower(): v for k, v in mapping.items()}
    for key in keys:
        value = lowered.get(key.lower())
        if value is not None:
            return value
    return None


def normalize_bars(history):
    """일봉 시리즈를 `[{date, close, high, low}]`로 정규화한다(날짜 오름차순)."""
    bars = []
    if history is None:
        return bars
    if hasattr(history, "iterrows") and hasattr(history, "columns"):
        for index, row in history.iterrows():
            mapping = dict(row)
            mapping["__date__"] = index
            date = _date_text(mapping["__date__"])
            close = _number(_first_value(mapping, _CLOSE_KEYS))
            high = _number(_first_value(mapping, _HIGH_KEYS))
            low = _number(_first_value(mapping, _LOW_KEYS))
            if date and close is not None:
                bars.append({"date": date, "close": close, "high": high, "low": low})
    elif isinstance(history, dict):
        # column dict: {'date': [...], 'close': [...], ...}
        dates = _first_value(history, _DATE_KEYS + ("dates",))
        closes = _first_value(history, _CLOSE_KEYS + ("closes",))
        if isinstance(dates, (list, tuple)) and isinstance(closes, (list, tuple)):
            highs = _first_value(history, _HIGH_KEYS + ("highs",)) or [None] * len(dates)
            lows = _first_value(history, _LOW_KEYS + ("lows",)) or [None] * len(dates)
            for i, (day, close) in enumerate(zip(dates, closes)):
                date = _date_text(day)
                value = _number(close)
                if date and value is not None:
                    bars.append({"date": date, "close": value,
                                 "high": _number(highs[i]) if i < len(highs) else None,
                                 "low": _number(lows[i]) if i < len(lows) else None})
    else:
        for entry in history:
            if isinstance(entry, dict):
                mapping = dict(entry)
                date = _date_text(_first_value(mapping, _DATE_KEYS))
                close = _number(_first_value(mapping, _CLOSE_KEYS))
                high = _number(_first_value(mapping, _HIGH_KEYS))
                low = _number(_first_value(mapping, _LOW_KEYS))
            elif isinstance(entry, (list, tuple)) and len(entry) >= 2:
                date = _date_text(entry[0])
                close = _number(entry[1])
                high = _number(entry[2]) if len(entry) > 2 else None
                low = _number(entry[3]) if len(entry) > 3 else None
            else:
                continue
            if date and close is not None:
                bars.append({"date": date, "close": close, "high": high, "low": low})
    bars = [bar for bar in bars if bar["date"]]
    # 중복 날짜는 마지막 것을 쓴다(소스가 같은 날 봉을 두 번 담는 경우).
    dedup = {}
    for bar in bars:
        dedup[bar["date"]] = bar
    return [dedup[date] for date in sorted(dedup)]


def _benchmark_closes(history):
    if history is None:
        return {}
    if isinstance(history, dict) and not any(
            isinstance(v, (list, tuple)) for v in history.values()):
        closes = {}
        for day, close in history.items():
            date = _date_text(day)
            value = _number(close)
            if date and value is not None:
                closes[date] = value
        return closes
    return {bar["date"]: bar["close"] for bar in normalize_bars(history)}


def _lookup_prices(price_history, pick):
    if not isinstance(price_history, dict):
        return normalize_bars(price_history) if price_history is not None else None
    symbol = str(pick.get("symbol") or "")
    candidates = [pick.get("pick_id"), symbol,
                  symbol.split(".")[0] if symbol else None]
    if symbol and "." not in symbol and symbol:
        candidates.extend([symbol + ".KS", symbol + ".KQ"])
    for key in candidates:
        if key and key in price_history:
            return normalize_bars(price_history[key])
    return None


def _on_or_before(closes, day):
    if not closes or not day:
        return None
    if day in closes:
        return closes[day]
    earlier = [key for key in closes if key <= day]
    return closes[max(earlier)] if earlier else None


def _horizon_record(pick, bars, benchmark, horizon, base_date, base_close):
    stop_pct = FUND_STOP_PCT if pick.get("asset_class") == "fund" else STOCK_STOP_PCT
    tp_pct = DEFAULT_TAKE_PROFIT_PCT
    future = [bar for bar in bars if bar["date"] > base_date]
    window = future[:horizon]
    observed = len(window)
    complete = observed >= horizon
    if observed == 0:
        return {
            "pick_id": pick.get("pick_id"), "symbol": pick.get("symbol"),
            "market": pick.get("market"), "horizon": horizon,
            "base_date": base_date, "base_close": base_close,
            "sessions_observed": 0, "complete": False, "status": "pending",
            "last_date": None, "last_close": None,
            "close_return_pct": None, "excess_return_pct": None,
            "mfe_pct": None, "mae_pct": None,
            "mfe_close_pct": None, "mae_close_pct": None,
            "range_source": None,
            "reached_tp6_pct": None, "reached_sl3_pct": None,
            "stop_pct_used": round(stop_pct * 100, 4),
            "take_profit_pct": round(tp_pct * 100, 4),
            "ambiguous": False,
        }
    closes = [bar["close"] for bar in window if bar.get("close") is not None]
    highs = [bar["high"] for bar in window if bar.get("high") is not None]
    lows = [bar["low"] for bar in window if bar.get("low") is not None]
    last = window[-1]
    close_return = ((last["close"] / base_close) - 1) * 100 if last.get("close") is not None else None
    excess = None
    if benchmark and base_date in benchmark:
        bench_end = _on_or_before(benchmark, last["date"])
        bench_start = _on_or_before(benchmark, base_date)
        if bench_end and bench_start and last["date"] > base_date:
            bench_return = (bench_end / bench_start - 1) * 100
            if close_return is not None:
                excess = close_return - bench_return
    mfe_close = ((max(closes) / base_close) - 1) * 100 if closes else None
    mae_close = ((min(closes) / base_close) - 1) * 100 if closes else None
    high_low = bool(highs) and bool(lows) and len(highs) == observed and len(lows) == observed
    if high_low:
        mfe = ((max(highs) / base_close) - 1) * 100
        mae = ((min(lows) / base_close) - 1) * 100
        range_source = "high_low"
    else:
        mfe, mae = mfe_close, mae_close
        range_source = "close_only"
    tp_price = base_close * (1 + tp_pct)
    sl_price = base_close * (1 - stop_pct)
    reached_tp = bool(mfe is not None and mfe >= tp_pct * 100 - 1e-9)
    reached_sl = bool(mae is not None and mae <= -stop_pct * 100 + 1e-9)
    ambiguous = False
    if range_source == "high_low":
        for bar in window:
            high, low = bar.get("high"), bar.get("low")
            if high is not None and low is not None and high >= tp_price - 1e-9 and low <= sl_price + 1e-9:
                ambiguous = True
                break
    return {
        "pick_id": pick.get("pick_id"), "symbol": pick.get("symbol"),
        "market": pick.get("market"), "horizon": horizon,
        "base_date": base_date, "base_close": base_close,
        "sessions_observed": observed, "complete": complete,
        "status": "complete" if complete else "pending",
        "last_date": last["date"], "last_close": _round(last.get("close")),
        "close_return_pct": _round(close_return),
        "excess_return_pct": _round(excess),
        "mfe_pct": _round(mfe), "mae_pct": _round(mae),
        "mfe_close_pct": _round(mfe_close), "mae_close_pct": _round(mae_close),
        "range_source": range_source,
        "reached_tp6_pct": reached_tp,
        "reached_sl3_pct": reached_sl,
        "stop_pct_used": round(stop_pct * 100, 4),
        "take_profit_pct": round(tp_pct * 100, 4),
        "ambiguous": ambiguous,
    }


def evaluate_picks(picks, price_history, horizons=DEFAULT_HORIZONS, benchmark_history=None):
    """포착 후 각 목표 거래일까지의 성적을 계산한다(모자란 기간은 pending)."""
    benchmark = _benchmark_closes(benchmark_history)
    horizons = tuple(int(h) for h in (horizons or DEFAULT_HORIZONS))
    outcomes = []
    for pick in picks or []:
        if not isinstance(pick, dict):
            continue
        base_date = _date_text(pick.get("as_of_session"))
        bars = _lookup_prices(price_history, pick)
        base_close = _number(pick.get("close"))
        if base_close is None and bars and base_date:
            base_close = next((bar["close"] for bar in bars if bar["date"] == base_date), None)
        for horizon in horizons:
            if bars is None or base_date is None or base_close is None or base_close <= 0:
                outcomes.append({
                    "pick_id": pick.get("pick_id"), "symbol": pick.get("symbol"),
                    "market": pick.get("market"), "horizon": horizon,
                    "base_date": base_date, "base_close": _round(base_close),
                    "sessions_observed": 0, "complete": False, "status": "no_data",
                    "last_date": None, "last_close": None,
                    "close_return_pct": None, "excess_return_pct": None,
                    "mfe_pct": None, "mae_pct": None,
                    "mfe_close_pct": None, "mae_close_pct": None,
                    "range_source": None,
                    "reached_tp6_pct": None, "reached_sl3_pct": None,
                    "stop_pct_used": round((FUND_STOP_PCT if pick.get("asset_class") == "fund"
                                            else STOCK_STOP_PCT) * 100, 4),
                    "take_profit_pct": round(DEFAULT_TAKE_PROFIT_PCT * 100, 4),
                    "ambiguous": False,
                })
                continue
            outcomes.append(_horizon_record(pick, bars, benchmark, horizon,
                                            base_date, base_close))
    return outcomes


# --------------------------------------------------------------------------- summary

def coverage_bucket(value):
    number = _number(value)
    if number is None:
        return "unknown"
    if number >= 0.9:
        return "ge_0.9"
    if number >= 0.8:
        return "0.8-0.9"
    return "lt_0.8"


def _mean(values):
    values = [v for v in values if v is not None]
    return round(sum(values) / len(values), 4) if values else None


def _median(values):
    values = [v for v in values if v is not None]
    return round(statistics.median(values), 4) if values else None


def _group_stats(records):
    n = len(records)
    outcomes = [outcome for _, outcome in records]
    completed = [o for o in outcomes if o.get("complete") is True]
    pending = sum(1 for o in outcomes if o.get("status") == "pending")
    no_data = sum(1 for o in outcomes if o.get("status") == "no_data")
    returns = [_number(o.get("close_return_pct")) for o in completed]
    returns = [v for v in returns if v is not None]
    excess = [_number(o.get("excess_return_pct")) for o in completed]
    excess = [v for v in excess if v is not None]
    mfe = [v for v in (_number(o.get("mfe_pct")) for o in completed) if v is not None]
    mae = [v for v in (_number(o.get("mae_pct")) for o in completed) if v is not None]
    completed_n = len(completed)
    tp_hits = sum(1 for o in completed if o.get("reached_tp6_pct") is True)
    sl_hits = sum(1 for o in completed if o.get("reached_sl3_pct") is True)
    wins = sum(1 for value in returns if value > 0)
    return {
        "n": n,
        "completed": completed_n,
        "pending": pending,
        "no_data": no_data,
        "completion_rate": round(completed_n / n, 4) if n else None,
        "mean_return_pct": _mean(returns),
        "median_return_pct": _median(returns),
        "mean_excess_return_pct": _mean(excess),
        "win_rate": round(wins / len(returns), 4) if returns else None,
        "mean_mfe_pct": _mean(mfe),
        "mean_mae_pct": _mean(mae),
        "tp6_touch_rate": round(tp_hits / completed_n, 4) if completed_n else None,
        "sl_touch_rate": round(sl_hits / completed_n, 4) if completed_n else None,
        "ambiguous_count": sum(1 for o in completed if o.get("ambiguous") is True),
    }


def _group_key(group):
    return (group.get("group_by"), group.get("track"), group.get("tag"),
            group.get("above_ma20"), group.get("market"), group.get("coverage_bucket"),
            group.get("horizon"))


def summarize_scorecard(picks, outcomes):
    """(track, tag, above_ma20, market, horizon)·coverage 버킷별 집계와 요약 텍스트."""
    picks = [p for p in (picks or []) if isinstance(p, dict)]
    outcome_map = {}
    for outcome in outcomes or []:
        if isinstance(outcome, dict) and outcome.get("pick_id") and outcome.get("horizon") is not None:
            outcome_map[(outcome["pick_id"], int(outcome["horizon"]))] = outcome
    horizons = sorted({int(o["horizon"]) for o in outcomes or []
                       if isinstance(o, dict) and o.get("horizon") is not None})
    buckets = {}

    def add(key, pick, outcome):
        buckets.setdefault(key, []).append((pick, outcome))

    for pick in picks:
        market = pick.get("market")
        regime = (pick.get("market_regime") or {}).get("above_ma20")
        tracks = list(pick.get("tracks") or [])
        tags = list(pick.get("tags") or [])
        bucket = coverage_bucket(pick.get("data_coverage"))
        for horizon in horizons:
            outcome = outcome_map.get((pick.get("pick_id"), horizon))
            if outcome is None:
                continue
            for track in tracks:
                add(("track", track, None, regime, market, None, horizon), pick, outcome)
            for tag in tags:
                add(("tag", None, tag, regime, market, None, horizon), pick, outcome)
            add(("coverage", None, None, None, market, bucket, horizon), pick, outcome)
            add(("market", None, None, regime, market, None, horizon), pick, outcome)
            add(("overall", None, None, None, None, None, horizon), pick, outcome)

    order = {"track": 0, "tag": 1, "coverage": 2, "market": 3, "overall": 4}
    groups = []
    for key in sorted(buckets, key=lambda k: (order.get(k[0], 9), k[6],
                                               -len(buckets[k]), str(k[1:] or k))):
        group_by, track, tag, above_ma20, market, bucket, horizon = key
        entry = {
            "group_by": group_by, "track": track, "tag": tag,
            "above_ma20": above_ma20, "market": market,
            "coverage_bucket": bucket, "horizon": horizon,
        }
        entry.update(_group_stats(buckets[key]))
        groups.append(entry)

    summary = {
        "schema": SUMMARY_SCHEMA,
        "picks": len(picks),
        "outcomes": len(outcomes or []),
        "horizons": horizons,
        "groups": groups,
    }
    summary["text"] = format_summary(summary)
    return summary


def _fmt(value, suffix="%", digits=1, sign=False):
    number = _number(value)
    if number is None:
        return "-"
    return f"{number:+.{digits}f}{suffix}" if sign else f"{number:.{digits}f}{suffix}"


def _pct_rate(value):
    number = _number(value)
    return "-" if number is None else f"{number * 100:.0f}%"


def _group_line(group):
    label = group.get("group_by")
    if label == "track":
        name = f"트랙 {group.get('track')}"
    elif label == "tag":
        name = f"태그 {group.get('tag')}"
    elif label == "coverage":
        name = f"커버리지 {group.get('coverage_bucket')}"
    elif label == "market":
        regime = {True: "지수>20일선", False: "지수<20일선", None: "국면 미확인"}.get(
            group.get("above_ma20"), "국면 미확인")
        name = f"{group.get('market')} · {regime}"
    else:
        name = "전체"
    return (f"· {name} · {group.get('horizon')}일: n={group.get('n')} "
            f"완료 {_pct_rate(group.get('completion_rate'))} "
            f"평균 {_fmt(group.get('mean_return_pct'), sign=True)} "
            f"중앙 {_fmt(group.get('median_return_pct'), sign=True)} "
            f"초과 {_fmt(group.get('mean_excess_return_pct'), suffix='%p', sign=True)} "
            f"승률 {_pct_rate(group.get('win_rate'))} "
            f"MFE {_fmt(group.get('mean_mfe_pct'), sign=True)} "
            f"MAE {_fmt(group.get('mean_mae_pct'), sign=True)} "
            f"+6% {_pct_rate(group.get('tp6_touch_rate'))} "
            f"손절 {_pct_rate(group.get('sl_touch_rate'))}")


def format_summary(summary, max_lines=10):
    """성적표를 10줄 내외 한국어로 요약한다."""
    summary = summary or {}
    groups = summary.get("groups") or []
    lines = [f"📊 픽 성적표 요약 · 픽 {summary.get('picks', 0)}개 "
             f"· 관측 {summary.get('outcomes', 0)}건 "
             f"· 기간 {','.join(str(h) for h in summary.get('horizons') or []) or '-'}일"]
    lines.append("기준: 포착 종가 대비 · MFE/MAE는 일봉 고저(없으면 종가) · 체결가 아님")
    overall = [g for g in groups if g.get("group_by") == "overall"]
    for group in overall:
        if len(lines) >= max_lines:
            break
        lines.append(_group_line(group))
    ranked = sorted((g for g in groups if g.get("group_by") in ("track", "tag")),
                    key=lambda g: (-(g.get("n") or 0), -int(bool(g.get("completed"))),))
    shown = 0
    for group in ranked:
        if len(lines) >= max_lines or shown >= 4:
            break
        if not group.get("completed"):
            continue
        lines.append(_group_line(group))
        shown += 1
    if len(lines) < max_lines and not any(g.get("completed") for g in groups):
        lines.append("· 아직 완료된 관측 기간이 없습니다(모두 pending/ no_data).")
    return "\n".join(lines[:max_lines])


# --------------------------------------------------------------------------- storage

def scorecard_filename(as_of_session, market, prefix=""):
    return f"{prefix}{as_of_session}-{market}.json"


def _payload_text(payload):
    return json.dumps(payload, ensure_ascii=False, indent=1, sort_keys=True) + "\n"


def _write_idempotent(path, text):
    path = Path(path)
    path.parent.mkdir(parents=True, exist_ok=True)
    if path.is_file():
        try:
            if path.read_text(encoding="utf-8") == text:
                return False
        except OSError:
            pass
    tmp = path.with_name(path.name + ".tmp")
    tmp.write_text(text, encoding="utf-8")
    tmp.replace(path)
    return True


def _push_enabled(enabled=None):
    if enabled is not None:
        return bool(enabled)
    return os.getenv(PUSH_ENV, "").strip().lower() in {"1", "true", "yes", "on"}


def maybe_push_data_branch(paths, *, branch=DATA_BRANCH, enabled=None, runner=None,
                           repo=None, token=None):
    """opt-in일 때만 `scorecard-data` 브랜치에 파일을 커밋·푸시한다.

    기본값은 꺼짐이다(`SCORECARD_PUSH_DATA_BRANCH=1` 또는 `enabled=True`에서만 동작).
    어떤 실패도 예외로 던지지 않고 `{'pushed': False, 'push_reason': ...}`로 돌려준다.
    """
    if not _push_enabled(enabled):
        return {"pushed": False, "push_reason": "disabled"}
    files = [Path(p) for p in (paths or [])]
    if not files or not all(p.is_file() for p in files):
        return {"pushed": False, "push_reason": "no_files"}
    repo = repo or os.getenv("GITHUB_REPOSITORY")
    token = token or os.getenv("GH_TOKEN")
    if not repo or not token:
        return {"pushed": False, "push_reason": "missing_repository_or_token"}
    run = runner or subprocess.run
    header = base64.b64encode(f"x-access-token:{token}".encode()).decode()
    env = dict(os.environ)
    env.update({
        "GIT_CONFIG_COUNT": "1",
        "GIT_CONFIG_KEY_0": "http.extraheader",
        "GIT_CONFIG_VALUE_0": f"AUTHORIZATION: basic {header}",
    })
    try:
        with tempfile.TemporaryDirectory(prefix="scorecard-push-") as tmp:
            target = Path(tmp) / "data"
            remote = f"https://github.com/{repo}.git"
            clone = run(["git", "clone", "--depth", "1", "--branch", branch, remote, str(target)],
                        env=env, capture_output=True)
            if getattr(clone, "returncode", 1) != 0:
                init = run(["git", "init", str(target)], env=env, capture_output=True)
                if getattr(init, "returncode", 1) != 0:
                    return {"pushed": False, "push_reason": "clone_or_init_failed"}
                run(["git", "-C", str(target), "remote", "add", "origin", remote],
                    env=env, capture_output=True)
                run(["git", "-C", str(target), "checkout", "--orphan", branch],
                    env=env, capture_output=True)
            target.mkdir(parents=True, exist_ok=True)
            for source in files:
                destination = target / source.name
                destination.write_text(source.read_text(encoding="utf-8"), encoding="utf-8")
            run(["git", "-C", str(target), "add", "--", *[p.name for p in files]],
                env=env, capture_output=True)
            status = run(["git", "-C", str(target), "status", "--porcelain"],
                         env=env, capture_output=True, text=True)
            if not (getattr(status, "stdout", "") or "").strip():
                return {"pushed": False, "push_reason": "no_changes"}
            run(["git", "-C", str(target), "-c", "user.name=scorecard-recorder",
                 "-c", "user.email=scorecard-recorder@users.noreply.github.com",
                 "commit", "-m", f"Record pick scorecard ({len(files)} file(s))"],
                env=env, capture_output=True)
            push = run(["git", "-C", str(target), "push", "origin", f"HEAD:{branch}"],
                       env=env, capture_output=True)
            if getattr(push, "returncode", 1) != 0:
                return {"pushed": False, "push_reason": "push_failed"}
            return {"pushed": True, "push_reason": "pushed", "branch": branch}
    except Exception as exc:  # 원격 push 실패가 기록 자체를 막지 않는다
        return {"pushed": False, "push_reason": type(exc).__name__}


def save_scorecard(picks, *, as_of_session, market, captured_at=None, out_dir="scorecard",
                   push=None, runner=None):
    """`<out_dir>/YYYY-MM-DD-<MARKET>.json`에 날짜·시장당 1회 멱등 저장한다."""
    captured = _iso(captured_at) or datetime.now(timezone.utc).isoformat()
    payload = {
        "schema": CAPTURE_SCHEMA,
        "as_of_session": as_of_session,
        "market": market,
        "captured_at": captured,
        "pick_count": len(picks),
        "read_only": True,
        "picks": picks,
    }
    path = Path(out_dir) / scorecard_filename(as_of_session, market)
    written = _write_idempotent(path, _payload_text(payload))
    pushed = maybe_push_data_branch([path], enabled=push, runner=runner) if written else {
        "pushed": False, "push_reason": "unchanged"}
    return {"path": str(path), "written": written, "pick_count": len(picks), **pushed}


def capture_local(report, market, captured_at, *, out_dir=".", prefix=LOCAL_ARTIFACT_PREFIX):
    """장전 발송 뒤 로컬 산출물 `scorecard-YYYY-MM-DD-<MARKET>.json`만 저장한다."""
    captured = _iso(captured_at) or datetime.now(timezone.utc).isoformat()
    picks = build_picks(report, market, captured)
    as_of = as_of_session_for(report, market, picks) or captured[:10]
    payload = {
        "schema": CAPTURE_SCHEMA,
        "as_of_session": as_of,
        "market": market,
        "captured_at": captured,
        "pick_count": len(picks),
        "read_only": True,
        "picks": picks,
    }
    path = Path(out_dir) / f"{prefix}{as_of}-{market}.json"
    _write_idempotent(path, _payload_text(payload))
    return {"path": str(path), "as_of_session": as_of, "pick_count": len(picks)}


# --------------------------------------------------------------------------- CLI

def _load_json(path):
    return json.loads(Path(path).read_text(encoding="utf-8-sig"))


def main(argv=None):
    parser = argparse.ArgumentParser(description=__doc__)
    sub = parser.add_subparsers(dest="command", required=True)

    capture = sub.add_parser("capture", help="장전 보고서에서 픽을 기록한다")
    capture.add_argument("--report", type=Path, default=Path("preopen-analysis.json"))
    capture.add_argument("--market", required=True)
    capture.add_argument("--captured-at", default=None)
    capture.add_argument("--out-dir", type=Path, default=Path("scorecard"))
    capture.add_argument("--push", action="store_true", help="scorecard-data 브랜치에 커밋·푸시")

    evaluate = sub.add_parser("evaluate", help="기록한 픽의 사후 성적을 계산한다")
    evaluate.add_argument("--capture", type=Path, required=True)
    evaluate.add_argument("--prices", type=Path, required=True,
                          help="JSON: {symbol: [{date, close, high, low}, ...]}")
    evaluate.add_argument("--benchmark", type=Path, default=None,
                          help="JSON: [{date, close}] 또는 {date: close}")
    evaluate.add_argument("--out", type=Path, default=None)

    report = sub.add_parser("report", help="저장된 픽·성적을 집계한다")
    report.add_argument("inputs", nargs="+", type=Path)
    report.add_argument("--out", type=Path, default=None)

    args = parser.parse_args(argv)
    if args.command == "capture":
        data = _load_json(args.report)
        captured = args.captured_at or datetime.now(timezone.utc).isoformat()
        picks = build_picks(data, args.market, captured)
        as_of = as_of_session_for(data, args.market, picks) or captured[:10]
        result = save_scorecard(picks, as_of_session=as_of, market=args.market,
                                captured_at=captured, out_dir=args.out_dir,
                                push=True if args.push else None)
        print(json.dumps(result, ensure_ascii=False))
        return result
    if args.command == "evaluate":
        data = _load_json(args.capture)
        prices = _load_json(args.prices)
        benchmark = _load_json(args.benchmark) if args.benchmark else None
        outcomes = evaluate_picks(data.get("picks") or [], prices, benchmark_history=benchmark)
        summary = summarize_scorecard(data.get("picks") or [], outcomes)
        payload = {"schema": "pick_scorecard_evaluation_v1", "outcomes": outcomes,
                   "summary": summary}
        if args.out:
            _write_idempotent(args.out, _payload_text(payload))
        print(summary["text"])
        return payload
    inputs = []
    for path in args.inputs:
        inputs.append(_load_json(path))
    picks, outcomes = [], []
    for data in inputs:
        picks.extend(data.get("picks") or [])
        outcomes.extend(data.get("outcomes") or [])
        if data.get("summary") and data["summary"].get("outcomes"):
            outcomes.extend(data["summary"]["outcomes"])
    summary = summarize_scorecard(picks, outcomes)
    if args.out:
        _write_idempotent(args.out, _payload_text(summary))
    print(summary["text"])
    return summary


if __name__ == "__main__":
    main()
