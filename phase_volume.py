"""Read-only exact-phase historic baselines for the live volume pilot."""
from datetime import datetime, timedelta
from math import isfinite
from threading import Thread
from time import monotonic
import requests

DIP, RESUME = 3, 4
MIN_SESSIONS = 3
CAP = 6


def finite(value):
    return type(value) in (float, int) and isfinite(value) and value > 0


def exact_shares(by_minute, start):
    values = [by_minute.get(start + timedelta(minutes=i)) for i in range(5)]
    if any(type(x) not in (float, int) or not isfinite(x) or x < 0 for x in values):
        return None
    total = sum(values)
    return total if total > 0 else None


def numeric(value):
    if isinstance(value, bool):
        return None
    try:
        result = float(str(value).replace(",", ""))
        return result if isfinite(result) and result >= 0 else None
    except (TypeError, ValueError):
        return None


def rows_by_clock(rows, *, fields, zone):
    date, clock, shares = fields
    out = {}
    for row in rows:
        try:
            stamp = datetime.strptime(str(row[date]) + str(row[clock]), "%Y%m%d%H%M%S").replace(tzinfo=zone)
            if stamp.second:
                continue
            v = numeric(row[shares])
            if stamp in out and out[stamp] != v:
                return {}  # Provider conflict, never choose a favorite row.
            out[stamp] = v
        except (KeyError, TypeError, ValueError):
            continue
    return out


def fetch(client, window, symbol, opens):
    from execution_quotes import raw_get
    from us_premarket_volume import VENUES, PATH, valid_clock_window
    start, end = opens + timedelta(minutes=15), opens + timedelta(minutes=25)
    if window.startswith("US-"):
        venue = VENUES.get(symbol[:4])
        if not venue or not all(valid_clock_window(start + timedelta(minutes=i), regular=window == "US-open")
                                for i in (0, 5)):
            return (None, None)
        from rest_fallback import BASE
        response = requests.get(BASE + PATH, headers=dict(client.headers, tr_id="HHDFS76950200", tr_cont="N"),
                                params=dict(AUTH="", EXCD=venue, SYMB=symbol[4:], NMIN="1", PINC="1",
                                            NEXT="1", NREC="120", FILL="", KEYB=end.strftime("%Y%m%d%H%M%S")),
                                timeout=5)
        if response.status_code != 200:
            return (None, None)
        payload = response.json()
        if not isinstance(payload, dict) or payload.get("rt_cd") != "0":
            return (None, None)
        fields = ("xymd", "xhms", "evol")
    else:
        if window not in {"NXT", "KRX"}:
            return (None, None)
        if window == "NXT":
            from kr_premarket import session_of
            if not all(session_of(at) == "nxt_premarket" for at in (start, end-timedelta(minutes=1))):
                return (None, None)
        payload = raw_get(client, "/uapi/domestic-stock/v1/quotations/inquire-time-dailychartprice", "FHKST03010230",
                          dict(FID_COND_MRKT_DIV_CODE="NX" if window == "NXT" else "J", FID_INPUT_ISCD=symbol,
                               FID_INPUT_HOUR_1=end.strftime("%H%M%S"), FID_INPUT_DATE_1=start.strftime("%Y%m%d"),
                               FID_PW_DATA_INCU_YN="N", FID_FAKE_TICK_INCU_YN=""))
        fields = ("stck_bsop_date", "stck_cntg_hour", "cntg_vol")
    rows = rows_by_clock(payload.get("output2") or (), fields=fields, zone=opens.tzinfo)
    return tuple(exact_shares(rows, start + timedelta(minutes=i)) for i in (0, 5))


def start_history(window, symbols, opens, calendar, destination, *, budget=180):
    """Separate bounded worker: never waits for the live stream nor modifies baseline."""
    def load():
        from industry_flow import Client
        try:
            client = Client()
            date = opens.date().isoformat()
            days = [calendar.previous_session(date)]
            for _ in range(MIN_SESSIONS - 1):
                days.append(calendar.previous_session(days[-1]))
        except (requests.RequestException, RuntimeError, ValueError):
            return
        deadline = monotonic() + budget
        for symbol in list(dict.fromkeys(symbols))[:CAP]:
            samples = []
            for day in days:
                if monotonic() >= deadline:
                    return
                start = datetime.combine(day.date(), opens.time(), opens.tzinfo)
                if window in {"KRX", "US-open"} and not (
                    calendar.session_open(day).to_pydatetime() <= start
                    and start + timedelta(minutes=25) <= calendar.session_close(day).to_pydatetime()
                ):
                    break
                try:
                    dip, resume = fetch(client, window, symbol, start)
                except (requests.RequestException, RuntimeError, ValueError, TypeError):
                    break
                if not (finite(dip) and finite(resume)):
                    break
                samples.append((dip, resume))
            if len(samples) == MIN_SESSIONS:
                destination[symbol] = {slot: sum(pair[i] for pair in samples) / MIN_SESSIONS
                                       for i, slot in enumerate((DIP, RESUME))}
    thread = Thread(target=load, daemon=True, name="volume-phase-baselines")
    thread.start()
    return thread


def ratios(bars, history):
    result = {}
    for slot, key in ((DIP, "pullback"), (RESUME, "resumption")):
        base = (history or {}).get(slot)
        amount = (bars.get(slot) or {}).get("volume")
        if finite(base) and finite(amount):
            result[key] = amount / base
    return result


def matches(reading):
    dip, rise = reading.get("pullback"), reading.get("resumption")
    return (finite(dip) and finite(rise) and .5 <= dip <= 1.0 and 1.2 <= rise <= 1.6)
