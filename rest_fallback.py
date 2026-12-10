"""KIS REST fallback for the five-minute decision when the realtime feed is down.

The websocket feed carries the opening bars, but a disconnect before the decision used to
end the whole run. These calls rebuild the same three five-minute bars from KIS REST and
take one live quote, so the rule can still be applied — and when a quote is unavailable
for an issuer, no entry is claimed for it.
"""

import math
from datetime import datetime
from zoneinfo import ZoneInfo

import requests

BASE = "https://openapi.koreainvestment.com:9443"
KST = ZoneInfo("Asia/Seoul")
NY = ZoneInfo("America/New_York")
US_EXCHANGES = ("NAS", "NYS", "AMS")


def _client():
    from industry_flow import Client
    return Client()


def _get(client, path, tr_id, params):
    response = requests.get(BASE + path, headers={**client.headers, "tr_id": tr_id},
                            params=params, timeout=6)
    if response.status_code != 200:
        return {}
    body = response.json()
    return body if body.get("rt_cd") == "0" else {}


def _number(value):
    try:
        if isinstance(value, bool):
            return None
        number = float(str(value).replace(",", ""))
        return number if math.isfinite(number) else None
    except (TypeError, ValueError):
        return None


def bars_from_rows(rows, opens, closes, zone, date_keys=("xymd",), time_keys=("xhms",),
                   price_keys=("last",), volume_keys=("evol",),
                   high_keys=("high",), low_keys=("low",)):
    """Aggregate one-minute rows into the five-minute slots the rule evaluates.

    Rows outside ``[opens, closes)`` are dropped rather than shifted into a slot: a bar the
    market did not trade is not an observation.
    """
    minutes = {}
    for row in rows:
        day = next((str(row.get(key)) for key in date_keys if row.get(key)), "")
        clock = next((str(row.get(key)) for key in time_keys if row.get(key)), "")
        if len(day) != 8 or len(clock) < 6:
            continue
        try:
            at = datetime.strptime(day + clock[:6], "%Y%m%d%H%M%S").replace(tzinfo=zone)
        except ValueError:
            continue
        if not opens <= at < closes:
            continue
        price = next((_number(row.get(key)) for key in price_keys
                      if _number(row.get(key)) is not None), None)
        volume = next((_number(row.get(key)) for key in volume_keys
                       if _number(row.get(key)) is not None), None)
        high = next((_number(row.get(key)) for key in high_keys
                     if _number(row.get(key)) is not None), price)
        low = next((_number(row.get(key)) for key in low_keys
                    if _number(row.get(key)) is not None), price)
        if price is None or volume is None or price <= 0 or volume < 0:
            continue
        minutes.setdefault(at, (price, volume, high, low))
    slots = {}
    for at, (price, volume, high, low) in sorted(minutes.items()):
        slot = int((at - opens).total_seconds()) // 300
        bar = slots.get(slot)
        if bar is None:
            slots[slot] = {"open": price, "high": high, "low": low, "close": price,
                           "volume": volume, "last": at.isoformat()}
            continue
        bar["high"] = max(bar["high"], high)
        bar["low"] = min(bar["low"], low)
        bar["close"], bar["last"] = price, at.isoformat()
        bar["volume"] += volume
    return slots


def domestic_bars(client, symbol, opens, closes, *, market="KRX"):
    body = _get(client, "/uapi/domestic-stock/v1/quotations/inquire-time-itemchartprice",
                "FHKST03010200",
                {"FID_COND_MRKT_DIV_CODE": "NX" if market == "NXT" else "J",
                 "FID_ETC_CLS_CODE": "", "FID_INPUT_ISCD": symbol,
                 "FID_INPUT_HOUR_1": closes.astimezone(KST).strftime("%H%M%S"),
                 "FID_PW_DATA_INCU_YN": "N"})
    rows = body.get("output2") or []
    return bars_from_rows(rows, opens, closes, KST,
                          date_keys=("stck_bsop_date",), time_keys=("stck_cntg_hour",),
                          price_keys=("stck_prpr",), volume_keys=("cntg_vol",),
                          high_keys=("stck_hgpr",), low_keys=("stck_lwpr",))


def domestic_quote(client, symbol, *, market="KRX"):
    body = _get(client, "/uapi/domestic-stock/v1/quotations/inquire-price", "FHKST01010100",
                {"FID_COND_MRKT_DIV_CODE": "NX" if market == "NXT" else "J", "FID_INPUT_ISCD": symbol})
    output = body.get("output") or {}
    ask, bid = _number(output.get("askp1")), _number(output.get("bidp1"))
    if not ask or not bid or ask <= 0 or bid <= 0 or ask < bid:
        return None
    return {"bid": bid, "ask": ask, "spread_pct": round((ask - bid) * 200 / (ask + bid), 4),
            "price": _number(output.get("stck_prpr")), "source": "KIS REST inquire-price"}


def overseas_bars(client, symbol, opens, closes, exchange=None):
    for code in ([exchange] if exchange else US_EXCHANGES):
        body = _get(client, "/uapi/overseas-price/v1/quotations/inquire-time-itemchartprice",
                    "HHDFS76950200",
                    {"AUTH": "", "EXCD": code, "SYMB": symbol, "NMIN": "1",
                     "PINC": "1", "NEXT": "", "NREC": "120", "FILL": "", "KEYB": ""})
        rows = body.get("output2") or []
        bars = bars_from_rows(rows, opens, closes, NY)
        if bars:
            return bars
    return {}


def parse_overseas_quote(body, symbol, exchange, observed):
    """Read provider book sections, without assigning a fetch timestamp to the quote."""
    def rows(key):
        data = body.get(key)
        if isinstance(data, dict):
            return [data]
        return [r for r in data or () if isinstance(r, dict)] if isinstance(data, list) else []

    def matches(row):
        code = str(row.get("rsym") or "").strip().upper()
        return not code or code in {symbol.upper(), "D"+exchange+symbol.upper()}

    meta = [r for r in rows("output1") if matches(r)]
    for row in [*rows("output2"), *meta, *rows("output3")]:
        if not matches(row):
            continue
        bid = _number(row.get("pbid1"))
        ask = _number(row.get("pask1"))
        if bid is None or ask is None or not 0 < bid <= ask:
            continue
        info = meta[0] if len(meta) == 1 else {}
        stamp_row = row if row.get("dymd") or row.get("dhms") else info
        stamp = None
        try:
            date = str(stamp_row.get("dymd") or "").strip()
            clock = str(stamp_row.get("dhms") or "").strip()
            if len(date) == 8 and len(clock) == 6 and date.isdigit() and clock.isdigit():
                tick = datetime.strptime(date+clock,"%Y%m%d%H%M%S")
                # Only use a venue clock that matches actual current time. This
                # discards a trade-session date, zero placeholders and stale books.
                if observed.utcoffset() is not None:
                    matches_now = [tick.replace(tzinfo=z) for z in (NY,KST)
                                   if 0 <= (observed-tick.replace(tzinfo=z)).total_seconds() <= 10]
                    if len(matches_now) == 1:
                        stamp = matches_now[0].isoformat()
        except (ValueError, TypeError):
            pass
        return {"bid": bid,"ask": ask,"spread_pct":round((ask-bid)*200/(ask+bid),4),
                "price": _number(info.get("last") or row.get("last")),
                "exchange": exchange,"source":"KIS REST overseas asking price",
                **({"event_time": stamp} if stamp else {})}
    return None


def overseas_quote(client, symbol, exchange=None):
    for code in ([exchange] if exchange else US_EXCHANGES):
        body = _get(client, "/uapi/overseas-price/v1/quotations/inquire-asking-price",
                    "HHDFS76200100", {"AUTH": "", "EXCD": code, "SYMB": symbol})
        quote = parse_overseas_quote(body,symbol,code,datetime.now(KST))
        if quote:
            return quote
    return None


def fresh_quote(quote, as_of, max_age=10):
    try:
        age = (as_of-datetime.fromisoformat(quote["event_time"])).total_seconds()
        return 0 <= age <= max_age
    except (TypeError, ValueError, KeyError):
        return False


def market_snapshot(market, symbols, opens, closes, client=None):
    """Five-minute bars and one live quote per symbol, or an empty result per symbol."""
    client = client or _client()
    overseas = str(market).startswith("US")
    bars, quotes = {}, {}
    for symbol in symbols:
        code = symbol[4:] if overseas else symbol
        try:
            if overseas:
                venue = symbol[1:4] if symbol[1:4] in US_EXCHANGES else None
                found = overseas_bars(client, code, opens, closes, venue)
                quote = overseas_quote(client, code, venue)
            else:
                found = domestic_bars(client, code, opens, closes, market=market)
                try:
                    from execution_quotes import read_domestic_book
                    quote = read_domestic_book(client, code, market=market)
                except (RuntimeError, requests.RequestException, ValueError, TypeError, KeyError):
                    quote = None
        except (requests.RequestException, ValueError, TypeError, KeyError) as exc:
            print(f"{market} {symbol} REST fallback unavailable ({type(exc).__name__})")
            continue
        if found:
            bars[symbol] = found
        if fresh_quote(quote, datetime.now(KST)):
            quotes[symbol] = quote
    return bars, quotes
