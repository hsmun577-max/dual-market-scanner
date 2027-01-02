"""Retain previously observed, dated screening features without inventing OHLCV."""
from copy import deepcopy
from datetime import datetime
import json
import math
from pathlib import Path


FIELDS = ("market", "symbol", "name", "asset_type", "indicators", "signal",
          "data_checked_at", "risk_plan", "selection_filter", "impulse_retest", "recovery_retest")
# JSON includes no publisher body/ticker credentials; read only the prior trusted scan file.
MAX_BYTES = 140_000_000


def _time(value):
    try:
        at = datetime.fromisoformat(value)
        return at if at.utcoffset() is not None else None
    except (TypeError, ValueError):
        return None


def recover(archives, market, expected, now, gap_codes):
    from exchange_calendars import get_calendar
    cal = get_calendar("XNYS" if market == "US" else "XKRX")
    close = cal.session_close(expected).to_pydatetime()
    pending = set(gap_codes)
    recovered = {}
    for archive in archives:
        generated = _time(archive.get("generated_at"))
        if (not archive.get("full_market_scan") or not generated or not close <= generated <= now
                or (archive.get("price_freshness") or {}).get(market, {}).get("expected_session") != expected):
            continue
        for row in archive.get("results") or ():
            code = row.get("symbol")
            if code not in pending or row.get("market") != market:
                continue
            values = row.get("indicators") or {}
            price = values.get("price")
            stamp = _time(row.get("data_checked_at"))
            if (values.get("data_date") != expected or not stamp or not close <= stamp <= generated
                    or not isinstance(price,(float,int)) or not math.isfinite(price) or price <= 0):
                continue
            reused = deepcopy({k: row[k] for k in FIELDS if k in row})
            if values.get("market_ma20_date") != expected or values.get("market_lag_sessions") != 0:
                reused["screen_context_unverified"] = True
                for key in ("relative_strength", "market_return_1d", "market_return_5d", "market_return_20d",
                            "market_above_ma20", "market_ma20", "market_ma20_date", "early_surge"):
                    reused["indicators"][key] = None
            reused["price_source"] = "same_session_screen_reuse"
            reused["screen_reused_at"] = now.isoformat()
            recovered[code] = reused
            pending.remove(code)
    return recovered


def load(root=Path("prior-daily")):
    for path in sorted(root.glob("*/latest.json")):
        try:
            if path.stat().st_size <= MAX_BYTES:
                yield json.loads(path.read_text(encoding="utf-8-sig"))
        except (OSError, ValueError, TypeError):
            continue


def prior_liquidity(archives, market, expected, now, gap_codes):
    """Previous completed-session turnover is queue priority, never a replacement price."""
    from exchange_calendars import get_calendar
    from candidate_selection import MIN_AVERAGE_TURNOVER, meets_price_floor, instrument_rejection_reason
    cal = get_calendar("XNYS" if market == "US" else "XKRX")
    prior = cal.previous_session(expected).date().isoformat()
    close = cal.session_close(prior).to_pydatetime()
    candidates = set(gap_codes)
    latest = {}
    for archive in archives:
        generated = _time(archive.get("generated_at"))
        if (not archive.get("full_market_scan") or not generated or not close <= generated <= now
                or (archive.get("price_freshness") or {}).get(market, {}).get("expected_session") != prior):
            continue
        for row in archive.get("results") or ():
            symbol = row.get("symbol")
            values = row.get("indicators") or {}
            observed = _time(row.get("data_checked_at"))
            if (symbol not in candidates or row.get("market") != market
                    or values.get("data_date") != prior or not observed or not close <= observed <= generated):
                continue
            price = values.get("price")
            turnover = values.get("average_turnover_20d")
            if (not isinstance(turnover, (int, float)) or isinstance(turnover, bool)
                    or not math.isfinite(turnover) or turnover < 0
                    or not isinstance(price, (int, float)) or isinstance(price, bool)
                    or not math.isfinite(price) or price <= 0):
                continue
            previous = latest.get(symbol)
            if previous is None or generated > previous[0]:
                latest[symbol] = (generated, turnover, price, row.get("name"), row.get("asset_type", ""))
    return {symbol: turnover for symbol, (_, turnover, price, name, asset) in latest.items()
            if turnover >= MIN_AVERAGE_TURNOVER[market] and meets_price_floor(symbol, market, price)
            and not instrument_rejection_reason(symbol, name, asset)}
