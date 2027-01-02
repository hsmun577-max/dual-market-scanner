"""KRX pre-close continuation research; no orders or executable alerts."""
from collections import Counter
from datetime import datetime, timedelta, time
from pathlib import Path
from statistics import mean, median
from zoneinfo import ZoneInfo
import json
import math

import requests

from candidate_selection import MIN_AVERAGE_TURNOVER

KST = ZoneInfo("Asia/Seoul")
FLOOR_KR = MIN_AVERAGE_TURNOVER["KR"]   # the scanner's domestic 20-day average turnover floor (37억)
SPAN = timedelta(minutes=20)
MIN_BASELINE = 3
MAX_NAMES = 12
MAX_GAIN = 10.0
MAX_SPREAD = 0.35
ERRORS = (requests.RequestException, RuntimeError, ValueError, TypeError, KeyError)


def trade_clock(opened, closed):
    """Derive from exchange session; unsupported shifted/short sessions stay off."""
    opened, closed = opened.astimezone(KST), closed.astimezone(KST)
    if opened.date() != closed.date() or (opened.time(), closed.time()) != (time(9), time(15, 30)):
        return None
    return closed - timedelta(minutes=20), closed - timedelta(minutes=13)


def evaluate(current, baselines, *, prior, benchmark, book, as_of):
    """Price/volume observations are strictly pre-decision. No eventual close is an input."""
    if len(current) != 20 or any(v < 0 or not lo <= px <= hi or lo <= 0
                                 for px, v, hi, lo in current):
        return {"status": "minutes_unverified"}
    if len(baselines) < MIN_BASELINE or not all(v > 0 for v in baselines):
        return {"status": "same_clock_baseline_unverified"}
    if not prior > 0 or not math.isfinite(benchmark):
        return {"status": "market_context_unverified"}
    px = current[-1][0]
    gain = 100 * (px/prior - 1)
    if not 0 < gain <= MAX_GAIN + 1e-9:
        return {"status": "trend_or_gain_limit"}
    volume = sum(row[1] for row in current)
    if volume <= 0:
        return {"status": "minutes_unverified"}
    weighted = sum(row[0]*row[1] for row in current)/volume
    high, low = max(row[2] for row in current), min(row[3] for row in current)
    location = (px-low)/(high-low) if high > low else 0
    excess, ratio = gain-benchmark, volume/median(baselines)
    info = dict(gain_pct=round(gain, 4), market_excess_pp=round(excess, 4),
                same_clock_volume_ratio=round(ratio, 4), baseline_sessions=len(baselines),
                range_location=round(location, 4), late_vwap_proxy=round(weighted, 2))
    if (ratio < 1.5 or location < .75 or px < weighted or excess < 1.0
            or px <= current[0][0] or benchmark < -1.0):
        return {"status": "continuation_conditions_unmet", **info}
    try:
        event = datetime.fromisoformat(book["event_time"])
        fresh = event.tzinfo is not None and 0 <= (as_of-event).total_seconds() <= 10
        ask, bid = book["ask"], book["bid"]
        valid_book = (book["normal"] and book["venue"] == "KRX" and fresh
                      and 0 < bid < ask and min(book["ask_size"],book["bid_size"]) > 0
                      and (ask-bid)*200/(ask+bid) <= MAX_SPREAD)
    except (TypeError, ValueError, KeyError):
        valid_book = False
    if not valid_book:
        return {"status": "fresh_book_unverified", **info}
    if ask < weighted or ask/prior > 1+MAX_GAIN/100+1e-12 or ask > high*1.0035:
        return {"status": "quote_outside_range", **info}
    return {"status": "observe", **info, "indicative_ask": ask, "book_at": event.isoformat()}


def completed_rows(body, cutoff):
    """Require exact KRX minutes [14:50,15:10); never use the rolling current bar."""
    start = cutoff - SPAN
    needed = [start + timedelta(minutes=i) for i in range(20)]
    valid = set(needed)
    rows = {}
    duplicates = set()
    for row in (body or {}).get("output2") or []:
        try:
            tick = datetime.strptime(str(row["stck_bsop_date"])+str(row["stck_cntg_hour"]),
                                     "%Y%m%d%H%M%S").replace(tzinfo=KST)
            if tick not in valid:
                continue
            values = tuple(float(row[k]) for k in ("stck_prpr", "cntg_vol", "stck_hgpr", "stck_lwpr"))
            if not all(math.isfinite(x) for x in values):
                continue
            if tick in rows and rows[tick] != values:
                duplicates.add(tick)
            rows[tick] = values
        except (TypeError, ValueError, KeyError):
            continue
    return [rows[stamp] for stamp in needed] if not duplicates and all(stamp in rows for stamp in needed) else []


def rank(client):
    response = client.get_body("/uapi/domestic-stock/v1/quotations/volume-rank",
                "FHPST01710000", dict(FID_COND_MRKT_DIV_CODE="J", FID_COND_SCR_DIV_CODE="20171",
                FID_INPUT_ISCD="0000", FID_DIV_CLS_CODE="1", FID_BLNG_CLS_CODE="3",
                FID_TRGT_CLS_CODE="111111111", FID_TRGT_EXLS_CLS_CODE="0000000000",
                FID_INPUT_PRICE_1="", FID_INPUT_PRICE_2="", FID_VOL_CNT="", FID_INPUT_DATE_1=""))
    rows = (response or {}).get("output")
    if not isinstance(rows,list) or not rows:
        raise RuntimeError("KIS rank unavailable")
    return rows


def daily_reference(client, code, expected):
    """KIS completed daily candles, with the same 37억 liquidity floor."""
    body = client.get_body("/uapi/domestic-stock/v1/quotations/inquire-daily-itemchartprice",
           "FHKST03010100", dict(FID_COND_MRKT_DIV_CODE="J",FID_INPUT_ISCD=code,
           FID_INPUT_DATE_1=expected[0],FID_INPUT_DATE_2=expected[-1],
           FID_PERIOD_DIV_CODE="D",FID_ORG_ADJ_PRC="0"))
    rows = {str(row.get("stck_bsop_date")): row for row in (body or {}).get("output2") or []}
    if len(expected) != 20 or any(day not in rows for day in expected):
        return None
    turnover = [float(rows[day]["acml_tr_pbmn"]) for day in expected]
    prior = float(rows[expected[-1]]["stck_clpr"])
    if not all(math.isfinite(x) and x > 0 for x in (*turnover,prior)):
        return None
    return prior, mean(turnover)


def prepare(client, universe, cut, days, expected, deadline, clock):
    from execution_quotes import historical_kr_slot_volume
    ranked = list(dict.fromkeys(str(row.get("mksc_shrn_iscd") or "") for row in rank(client)))
    names = [code for code in ranked if code in universe][:MAX_NAMES]
    histories = {}
    references = {}
    for code in names:
        if clock() >= deadline:
            break
        try:
            references[code] = daily_reference(client,code,expected)
        except ERRORS:
            references[code] = None
        if not references[code] or references[code][1] < FLOOR_KR:
            continue
        vols = []
        for day in days:
            if clock() >= deadline:
                return ranked, names, histories, references
            try:
                vol = historical_kr_slot_volume(client, code,
                      cut.replace(year=day.year, month=day.month, day=day.day)-SPAN, venue="KRX", minutes=20)
                if vol is not None and math.isfinite(vol) and vol > 0:
                    vols.append(vol)
            except ERRORS:
                pass
        histories[code] = vols
    return ranked, names, histories, references


def run(path, *, clock=lambda: datetime.now(KST), wait=None):
    import time as wall
    import exchange_calendars
    from execution_quotes import parse_swing_book
    from industry_flow import Client
    from swing_entry import universe
    wait = wait or wall.sleep
    now = clock().astimezone(KST)
    day = now.date().isoformat()
    cal = exchange_calendars.get_calendar("XKRX")
    report = dict(session=day, source="KIS", mode="shadow", results=[], order_sent=False,
                  telegram_sent=False)
    if not cal.is_session(day):
        return dict(report,status="closed")
    windows = trade_clock(cal.session_open(day).to_pydatetime(), cal.session_close(day).to_pydatetime())
    if not windows:
        return dict(report,status="unsupported_session")
    cut, end = windows
    if not cut-timedelta(minutes=38) <= now < end:
        return dict(report,status="outside_window")
    previous = cal.previous_session(day)
    names = universe(path, previous.date().isoformat(), now)
    if not names:
        return dict(report,status="reference_unverified")
    client = Client()
    history = cal.sessions_in_range(previous-timedelta(days=45), previous)
    days = history[-5:]
    expected = [d.strftime("%Y%m%d") for d in history[-20:]]
    ranked, selected, histories, references = prepare(client,names,cut,days,expected,end,clock)
    report.update(ranked=len(ranked), eligible_in_rank=sum(code in names for code in ranked),
                  selected=len(selected), feature_cutoff=cut.isoformat(), deadline=end.isoformat())
    if not selected:
        return dict(report,status="no_ranked_liquid_names")
    delay = (cut + timedelta(seconds=5) - clock()).total_seconds()
    if delay > 0:
        wait(delay)
    indexes = {}
    for venue, index in (("KS","0001"), ("KQ","1001")):
        try:
            indexes[venue] = float(client.price(index)["bstp_nmix_prdy_ctrt"])
        except ERRORS:
            indexes[venue] = math.nan
    for code in selected:
        if clock() >= end:
            break
        name = names[code]
        ref = references.get(code)
        if ref is None or ref[1] < FLOOR_KR:
            report["results"].append(dict(symbol=name["symbol"],observed_at=clock().isoformat(),
                status="daily_reference_unverified" if ref is None else "turnover_below_floor"))
            continue
        if code not in histories:
            break
        try:
            chart = client.get_body("/uapi/domestic-stock/v1/quotations/inquire-time-itemchartprice",
                          "FHKST03010200", dict(FID_COND_MRKT_DIV_CODE="J",FID_INPUT_ISCD=code,
                          FID_INPUT_HOUR_1=cut.strftime("%H%M%S"),FID_ETC_CLS_CODE="",FID_PW_DATA_INCU_YN="N"))
            current = completed_rows(chart,cut)
            venue = name["symbol"][-2:]
            inputs = dict(prior=ref[0],benchmark=indexes[venue])
            result = evaluate(current,histories[code],**inputs,book=None,as_of=clock())
            if result["status"] == "fresh_book_unverified" and clock() < end:
                raw = client.get_body("/uapi/domestic-stock/v1/quotations/inquire-asking-price-exp-ccn",
                                   "FHKST01010200", dict(FID_COND_MRKT_DIV_CODE="J",FID_INPUT_ISCD=code))
                at = clock()
                result = (evaluate(current,histories[code],**inputs,
                                   book=parse_swing_book(raw or {},"KRX",at),as_of=at)
                          if at < end else {"status":"deadline"})
        except ERRORS:
            result = {"status":"provider_unverified"}
        at = clock()
        if at >= end:
            break
        report["results"].append(dict(result,symbol=name["symbol"],observed_at=at.isoformat(),
                                      average_turnover_20d=round(ref[1])))
    report["counts"] = dict(Counter(x["status"] for x in report["results"]))
    if len(report["results"]) != len(selected):
        state = "partial"
    elif all("unverified" in row["status"] for row in report["results"]):
        state = "inputs_unverified"
    else:
        state = "evaluated"
    return dict(report,status=state)


if __name__ == "__main__":
    target = Path("closing-watch-audit.json")
    try:
        result = run(Path("opening-scan/latest.json"))
    except ERRORS as exc:
        result = dict(status="provider_unverified", error_type=type(exc).__name__, mode="shadow",
                      order_sent=False, telegram_sent=False)
    target.write_text(json.dumps(result,ensure_ascii=False,indent=2)+"\n",encoding="utf-8")
    print(json.dumps({k:v for k,v in result.items() if k!="results"},ensure_ascii=False),flush=True)
