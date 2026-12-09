"""Timestamped price/peer context for US extended hours; never a buy trigger."""
from datetime import time, timedelta
from math import isfinite
from statistics import median
from time import monotonic

import requests
from zoneinfo import ZoneInfo

ET = ZoneInfo("America/New_York")
BENCHMARKS = ("SPY", "QQQ")
BAR = timedelta(minutes=5)
MAX_AGE = timedelta(minutes=12)


def _return(frame, previous_close, at):
    try:
        close = frame["Close"].dropna().sort_index()
        if close.index.tz is None:
            return None
        close.index = close.index.tz_convert(ET)
        reference = close.loc[(close.index.date == previous_close.date())
                              & (close.index.time == (previous_close - BAR).time())]
        fresh = close.loc[(close.index.date == at.date()) & (close.index.time >= time(4))
                          & (close.index + BAR <= at) & (close.index + BAR >= at - MAX_AGE)]
        if len(reference) != 1 or fresh.empty:
            return None
        base, last = float(reference.iloc[0]), float(fresh.iloc[-1])
        if not (isfinite(base) and isfinite(last) and min(base, last) > 0):
            return None
        return {"return_pct": 100 * (last / base - 1),
                "observed_at": (fresh.index[-1] + BAR).isoformat()}
    except (AttributeError, KeyError, TypeError, ValueError):
        return None


def theme_readings(themes, quotes, exclude=None):
    readings = []
    for name, members in themes:
        expected = {symbol for symbol, *_ in members if symbol != exclude}
        peers = sorted(expected & quotes.keys())
        if len(peers) < max(3, (len(expected) + 1) // 2):
            continue
        moves = [quotes[s]["return_pct"] for s in peers]
        stamps = [quotes[s].get("observed_at") for s in peers]
        readings.append({"name": name, "return_pct": median(moves), "up": sum(x > 0 for x in moves),
                         "total": len(peers), "expected": len(expected),
                         **({"oldest_observed_at": min(stamps)} if all(stamps) else {})})
    return sorted(readings, key=lambda r: (-r["return_pct"], -r["up"], r["name"]))


def broker_price(client, ticker, venue, previous_close, at):
    from rest_fallback import _get
    from us_premarket_volume import PATH

    minute = _get(client, PATH, "HHDFS76950200", {
        "AUTH": "", "EXCD": venue, "SYMB": ticker, "NMIN": "1",
        "PINC": "1", "NEXT": "", "NREC": "20", "FILL": "", "KEYB": "",
    })
    candidates = []
    for row in minute.get("output2") or ():
        try:
            from datetime import datetime
            observed = datetime.strptime(row["xymd"] + row["xhms"], "%Y%m%d%H%M%S").replace(tzinfo=ET)
            last = float(row["last"])
        except (KeyError, TypeError, ValueError):
            continue
        if (observed.date() == at.date() and observed.time() >= time(4)
                and at - MAX_AGE <= observed < at and isfinite(last) and last > 0):
            candidates.append((observed, last))
    if not candidates:
        return None
    daily = _get(client, "/uapi/overseas-price/v1/quotations/dailyprice", "HHDFS76240000", {
        "AUTH": "", "EXCD": venue, "SYMB": ticker, "GUBN": "0",
        "BYMD": previous_close.strftime("%Y%m%d"), "MODP": "0",
    })
    for row in daily.get("output2") or ():
        if row.get("xymd") != previous_close.strftime("%Y%m%d"):
            continue
        try:
            base = float(row["clos"])
        except (KeyError, TypeError, ValueError):
            return None
        if not isfinite(base) or base <= 0:
            return None
        observed, last = max(candidates)
        return {"return_pct": 100 * (last / base - 1),
                "observed_at": observed.isoformat(), "source": "kis"}
    return None


def snapshot(at, *, focus=(), venues=None, downloader=None):
    from exchange_calendars import get_calendar
    from theme_sectors import themes_for, _frame

    at = at.astimezone(ET)
    result = {"market": "US", "mode": "premarket", "checked_at": at.isoformat(),
              "benchmarks": {}, "rows": [], "symbols": {}, "quoted": 0, "members": 0}
    calendar = get_calendar("XNYS")
    if not time(4) <= at.time() < time(9, 30) or not calendar.is_session(at.date().isoformat()):
        return result
    before = calendar.session_close(calendar.previous_session(at.date().isoformat())).tz_convert(ET)
    provider_run = downloader is None
    if provider_run:
        from scanner import yf_download
        def downloader(batch):
            return yf_download(batch, period="5d", interval="5m", prepost=True, auto_adjust=False,
                               group_by="ticker", multi_level_index=True, progress=False,
                               threads=8, timeout=7)
    themes = themes_for("US")
    members = {symbol for _, group in themes for symbol, *_ in group}
    result["members"] = len(members)
    # Always prioritize the broad benchmarks and shortlisted members. This is the
    # reference universe, not a hard-coded trading watchlist.
    instruments = list(dict.fromkeys([*BENCHMARKS, *focus, *sorted(members)]))
    quotes = {}
    if provider_run:
        from rest_fallback import _client
        known_venues = {"SPY": "AMS", "QQQ": "NAS", **(venues or {})}
        deadline = monotonic() + 32
        try:
            client = _client()
        except (RuntimeError, ValueError, requests.RequestException):
            client = None
        if client is not None:
            for ticker in list(dict.fromkeys([*BENCHMARKS, *focus]))[:8]:
                if monotonic() >= deadline:
                    break
                if ticker not in known_venues:
                    continue
                try:
                    quote = broker_price(client, ticker, known_venues[ticker], before, at)
                except (ValueError, TypeError, requests.RequestException):
                    continue
                if quote:
                    quotes[ticker] = quote
    for i in range(0, len(instruments), 65):
        batch = [ticker for ticker in instruments[i:i + 65] if ticker not in quotes]
        if not batch:
            continue
        try:
            bars = downloader(batch)
        except Exception:
            continue
        if bars is None or bars.empty:
            continue
        for symbol in batch:
            value = _return(_frame(bars, symbol), before, at)
            if value is not None:
                quotes[symbol] = value
    result["quoted"] = len(members & quotes.keys())
    result["benchmarks"] = {s: quotes[s] for s in BENCHMARKS if s in quotes}
    result["rows"] = theme_readings(themes, quotes)
    for symbol in focus:
        own_themes = [item for item in themes if any(member[0] == symbol for member in item[1])]
        result["symbols"][symbol] = {
            "quote": quotes.get(symbol), "benchmarks": result["benchmarks"],
            "peer_themes": theme_readings(own_themes, quotes, exclude=symbol)[:2],
        }
    return result


def lines(snapshot):
    stamp = snapshot["checked_at"][11:16]
    indexes = " · ".join(
        f"{name} {q['return_pct']:+.2f}% ({q['observed_at'][11:16]})"
        for name, q in snapshot.get("benchmarks", {}).items())
    market = f"프리장 시황 · {stamp} 뉴욕 확인 · " + (indexes or "지수 대용 ETF 시세 미확인")
    strong = [row for row in snapshot["rows"] if row["return_pct"] > 0
              and row["up"] > row["total"] / 2]
    status = (f"{snapshot['quoted']}/{snapshot['members']} 구성종목 시세")
    if strong:
        return [market, f"프리장 강세 · 가격 관찰만 ({status})",
                *[f"• {r['name']} {r['return_pct']:+.1f}% · 상승 {r['up']}/{r['total']} 확인"
                  for r in strong[:3]], "프리장 거래대금 상승 조짐 · 비교 자료 미확인"]
    return [market, f"프리장 테마 · {'확인한 테마 중 동반 상승 없음' if snapshot['rows'] else '동반 상승 판정 보류'} ({status})",
            "프리장 거래대금 상승 조짐 · 비교 자료 미확인"]


def symbol_line(context):
    peers = context.get("peer_themes") or []
    benchmarks = context.get("benchmarks") or {}
    broad = benchmarks.get("SPY") or benchmarks.get("QQQ")
    quote = context.get("quote")
    market = ([f"{'SPY' if 'SPY' in benchmarks else 'QQQ'} {broad['return_pct']:+.1f}%"] if broad else [])
    if quote and broad:
        market.append(f"지수 대용 ETF 대비 {quote['return_pct'] - broad['return_pct']:+.1f}%p")
    if peers:
        peer = peers[0]
        market.append(f"{peer['name']} 동종 상승 {peer['up']}/{peer['total']}")
    return " · ".join(market)
