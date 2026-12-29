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


def _get(client, path, tr_id, params, *, timeout=6, tr_cont=None):
    headers = {**client.headers, "tr_id": tr_id}
    if tr_cont is not None:
        headers["tr_cont"] = tr_cont
    response = requests.get(BASE + path, headers=headers, params=params, timeout=timeout)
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
    """Top of book and last trade for one Korean listing.

    The order book is `inquire-asking-price-exp-ccn` (FHKST01010200, ``output1`` askp1/bidp1).
    `inquire-price` (FHKST01010100) carries no book fields, so reading askp1/bidp1 from it
    always came back empty and every live quote fell back to the previous close
    (2026-12-29: 한화시스템 '보유' 수익률이 전일 종가 70,100원 기준으로 계산됨).
    The last trade is the book's ``output2.stck_prpr``, else `inquire-price`'s.
    """
    venue = "NX" if market == "NXT" else "J"
    params = {"FID_COND_MRKT_DIV_CODE": venue, "FID_INPUT_ISCD": symbol}
    body = _get(client, "/uapi/domestic-stock/v1/quotations/inquire-asking-price-exp-ccn",
                "FHKST01010200", params)
    book = body.get("output1") or {}
    detail = body.get("output2") or {}
    if not isinstance(book, dict) or not isinstance(detail, dict):
        return None
    ask, bid = _number(book.get("askp1")), _number(book.get("bidp1"))
    if not ask or not bid or ask <= 0 or bid <= 0 or ask < bid:
        return None
    price = _number(detail.get("stck_prpr"))
    if not price or price <= 0:
        output = _get(client, "/uapi/domestic-stock/v1/quotations/inquire-price", "FHKST01010100",
                      params).get("output") or {}
        price = _number(output.get("stck_prpr")) if isinstance(output, dict) else None
    if not price or price <= 0:
        return None
    return {"bid": bid, "ask": ask, "spread_pct": round((ask - bid) * 200 / (ask + bid), 4),
            "price": price, "source": "KIS REST inquire-asking-price"}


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

    header = rows("output1")
    meta = [r for r in header if matches(r)]
    if any(str(r.get("rsym") or "").strip() for r in header) and not meta:
        return None
    candidates = []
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
        candidates.append({"bid": bid,"ask": ask,"spread_pct":round((ask-bid)*200/(ask+bid),4),
                "price": _number(info.get("last") or row.get("last")),
                "exchange": exchange,"source":"KIS REST overseas asking price",
                **({"event_time": stamp} if stamp else {})})
    return max(candidates,key=lambda q: datetime.fromisoformat(q["event_time"]).timestamp()
               if "event_time" in q else float("-inf"),default=None)


def overseas_quote(client, symbol, exchange=None, *, timeout=6):
    untimed = None
    for code in ([exchange] if exchange else US_EXCHANGES):
        body = _get(client, "/uapi/overseas-price/v1/quotations/inquire-asking-price",
                    "HHDFS76200100", {"AUTH": "", "EXCD": code, "SYMB": symbol}, timeout=timeout)
        quote = parse_overseas_quote(body,symbol,code,datetime.now(KST))
        if fresh_quote(quote,datetime.now(KST)):
            return quote
        if quote and untimed is None:
            untimed = quote
    return untimed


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
                quote = domestic_quote(client, code, market=market)
        except (requests.RequestException, ValueError, TypeError, KeyError) as exc:
            print(f"{market} {symbol} REST fallback unavailable ({type(exc).__name__})")
            continue
        if found:
            bars[symbol] = found
        if overseas:
            if fresh_quote(quote,datetime.now(KST)):
                quotes[symbol] = quote
        elif quote:
            quotes[symbol] = dict(quote,event_time=datetime.now(KST).isoformat())
    return bars, quotes


def verified_nxt_bars(body, opens, closes):
    """Recover this exact NXT window, not an imputed candle or last-price×volume."""
    from datetime import timedelta
    rows, conflicts = {}, set()
    minute=timedelta(minutes=1)
    if opens.second or opens.microsecond or closes-opens!=25*minute:
        return {}
    for row in body.get("output2") or ():
        try:
            at=datetime.strptime(str(row["stck_bsop_date"])+str(row["stck_cntg_hour"]),
                                 "%Y%m%d%H%M%S").replace(tzinfo=KST)
        except (KeyError,TypeError,ValueError):
            continue
        if not opens-minute<=at<closes:
            continue
        vals=tuple(_number(row.get(k)) for k in ("stck_oprc","stck_hgpr","stck_lwpr",
                                                "stck_prpr","cntg_vol","acml_tr_pbmn"))
        if None in vals[:5]:
            continue
        o,h,l,c,v,value=vals
        if not (0<l<=min(o,c)<=max(o,c)<=h and v>=0 and (value is None or value>=0)):
            continue
        if at in rows and rows[at]!=vals:
            conflicts.add(at)
        rows[at]=vals
    anchor=opens-minute
    required={opens+i*minute for i in range(25)}
    if not required<=rows.keys() or required&conflicts:
        return {}
    bars={}
    previous=rows.get(anchor,(None,))[-1]
    for i in range(25):
        at=opens+i*minute
        o,h,l,c,v,acc=rows[at]
        cash=acc-previous if acc is not None and previous is not None else None
        previous=acc
        # A contradictory cumulative amount also makes the volume suspect. However a
        # wholly unavailable amount is optional in lanes which never evaluate VWAP.
        if cash is not None and not l*v<=cash<=h*v:
            return {}
        b=bars.setdefault(i//5,dict(open=o,high=h,low=l,close=c,volume=0.,trade_value=0.,last=at))
        total = (b["trade_value"]+cash if b["trade_value"] is not None and cash is not None else None)
        b.update(high=max(h,b["high"]),low=min(l,b["low"]),close=c,
                 volume=b["volume"]+v,trade_value=total,last=at)
    return bars if all(b["volume"]>0 for b in bars.values()) else {}


def nxt_recovery_snapshot(client,symbol,opens,closes,history,*, now=lambda:datetime.now(KST)):
    from execution_quotes import swing_book
    from datetime import timedelta
    from nxt_resubscribe import rolling_window
    request_at=now()
    if rolling_window(request_at)!=(opens,closes):
        return dict(status="window_advanced")
    payload=_get(client,"/uapi/domestic-stock/v1/quotations/inquire-time-itemchartprice",
        "FHKST03010200",dict(FID_COND_MRKT_DIV_CODE="NX",FID_ETC_CLS_CODE="",
                             FID_INPUT_ISCD=symbol,FID_INPUT_HOUR_1=closes.strftime("%H%M%S"),
                             FID_PW_DATA_INCU_YN="N"))
    # A request at the rolling clock can return the latest incomplete row; exclude it.
    from execution_quotes import _minute_rows
    if not any(t>=closes and t<=now() for t in _minute_rows(payload,KST)):
        return dict(status="completed_minute_not_confirmed")
    tape=verified_nxt_bars(payload,opens,closes)
    if not tape:
        return dict(status="trades_not_confirmed")
    swing_baseline=history.read(symbol,opens+timedelta(minutes=10),client)
    if not swing_baseline:
        return dict(status="same_time_volume_not_confirmed",bars=tape)
    book=swing_book(client,symbol,"NXT",now())
    if not fresh_quote(book,now()):
        return dict(status="fresh_book_not_confirmed",bars=tape)
    return dict(status="verified",bars=tape,book=book,swing_baseline=swing_baseline)
