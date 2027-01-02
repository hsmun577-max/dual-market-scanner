"""Record KIS data that has no history elsewhere, for a later test of pre-move signals.

Storage only: no orders, no Telegram, and nothing here feeds a buy decision. Each phase
writes one JSON file per snapshot under ``kis-log/<session>/``; the workflow commits them
to the ``kis-log-data`` branch so a later session can read them with git alone.

Phases (Seoul time):

* ``premarket``: 08:45 and 08:58 — the opening-auction book (예상체결가·예상체결량, total
  bid/ask residuals), then 09:05 — the first minutes' price, volume and 체결강도.
* ``close``: 15:25 — the closing-auction book and the day's 체결강도.
* ``after``: 16:10 — the day's foreign/institution/individual net buying per symbol, the top five
  brokerage members buying and selling each symbol (증권사 창구별 매매), brokers' opinions and
  target prices published in the last 30 days (증권사 리포트·목표가), the symbol's news headlines
  from the last 72 hours, and the day's DART disclosure list (DART gives the receipt date and
  number, not a minute). 2027-01-01 사용자 "다 시작해": these have no history anywhere we can
  read, so they are saved from now on for a later test.

The symbol list is the 관찰 후 매수 watch list, the latest full scan's KR symbols and the
KIS turnover ranking, capped at ``MAX_SYMBOLS`` to stay inside the KIS call budget.
"""
from __future__ import annotations

import argparse
import json
import os
import time as clock
from datetime import date, datetime, time, timedelta
from pathlib import Path
from zoneinfo import ZoneInfo

SEOUL = ZoneInfo("Asia/Seoul")
MAX_SYMBOLS = 60
MAX_WAIT = timedelta(minutes=340)  # a GitHub job may run six hours; leave room to finish
LATE = timedelta(minutes=20)
# The after-close data (investor totals, brokers, opinions, news, DART) does not change by the
# minute, and GitHub often starts these runs hours late: every after phase from 12/28 to 12/30
# ended "missed" under the 20-minute window. Until 23:30 the same evening still counts.
AFTER_LATE = timedelta(hours=7, minutes=20)
PHASES = {"premarket": (time(8, 45), time(8, 58), time(9, 5)), "close": (time(15, 25),),
          "after": (time(16, 10),)}
BOOK = ("/uapi/domestic-stock/v1/quotations/inquire-asking-price-exp-ccn", "FHKST01010200")
PRICE = ("/uapi/domestic-stock/v1/quotations/inquire-price", "FHKST01010100")
TRADES = ("/uapi/domestic-stock/v1/quotations/inquire-ccnl", "FHKST01010300")  # 체결강도 tday_rltv
INVESTOR = ("/uapi/domestic-stock/v1/quotations/inquire-investor", "FHKST01010900")
MEMBER = ("/uapi/domestic-stock/v1/quotations/inquire-member", "FHKST01010600")        # 회원사(창구) 상위 5
OPINION = ("/uapi/domestic-stock/v1/quotations/invest-opinion", "FHKST663300C0")       # 증권사 투자의견·목표가
OPINION_DAYS = 30
RANK = ("/uapi/domestic-stock/v1/quotations/volume-rank", "FHPST01710000")
RANK_PARAMS = {"FID_COND_MRKT_DIV_CODE": "J", "FID_COND_SCR_DIV_CODE": "20171", "FID_INPUT_ISCD": "0000",
               "FID_DIV_CLS_CODE": "1", "FID_BLNG_CLS_CODE": "3", "FID_TRGT_CLS_CODE": "111111111",
               "FID_TRGT_EXLS_CLS_CODE": "0000000000", "FID_INPUT_PRICE_1": "", "FID_INPUT_PRICE_2": "",
               "FID_VOL_CNT": "", "FID_INPUT_DATE_1": ""}


def plan(phase, now):
    """Snapshot targets of a phase still worth waiting for, or why the run stops."""
    targets = [datetime.combine(now.date(), t, SEOUL) for t in PHASES[phase]]
    if targets[0] - now > MAX_WAIT:
        return "too_early", []
    late = AFTER_LATE if phase == "after" else LATE
    live = [t for t in targets if now <= t + late]
    return ("ready" if live else "missed"), live


def universe(watch_state=None, scan=None, ranked=(), limit=MAX_SYMBOLS):
    codes = []
    for source in (list((watch_state or {}).get("watch", {})), list(ranked),
                   [row["symbol"] for row in (scan or {}).get("results", []) if row.get("market") == "KR"]):
        for symbol in source:
            code = str(symbol).split(".")[0]
            if len(code) == 6 and code not in codes:
                codes.append(code)
    return codes[:limit]


def safe_body(client, path, tr_id, params, attempts=2):
    """One record's request, tried twice. A timeout on one symbol must not end the phase
    (12/28 04:47 and 08:15 KST runs stopped on a single 5-second read timeout)."""
    for attempt in range(attempts):
        try:
            return client.get_body(path, tr_id, params)
        except Exception as error:
            if attempt + 1 == attempts:
                print(f"KIS_LOG {tr_id} {params.get('FID_INPUT_ISCD', '')}: {type(error).__name__}", flush=True)
    return None


def call_params(tr_id, code, at):
    params = {"FID_COND_MRKT_DIV_CODE": "J", "FID_INPUT_ISCD": code}
    if tr_id == OPINION[1]:
        params.update(FID_COND_SCR_DIV_CODE="16633",
                      FID_INPUT_DATE_1=(at - timedelta(days=OPINION_DAYS)).strftime("%Y%m%d"),
                      FID_INPUT_DATE_2=at.strftime("%Y%m%d"))
    return params


def snapshot(client, kind, codes, at):
    rows = {}
    calls = {"premarket": (BOOK, PRICE, TRADES), "close": (BOOK, PRICE, TRADES),
             "after": (INVESTOR, MEMBER, OPINION)}[kind]
    for code in codes:
        row = {}
        for path, tr_id in calls:
            body = safe_body(client, path, tr_id, call_params(tr_id, code, at))
            if body:
                row[tr_id] = {key: body.get(key) for key in ("output", "output1", "output2") if key in body}
        rows[code] = row or {"status": "unavailable"}
    return dict(kind=kind, observed_at=at.isoformat(), symbols=rows)


def names_from(rank_rows, scan):
    names = {}
    for row in rank_rows or ():
        if row.get("mksc_shrn_iscd") and row.get("hts_kor_isnm"):
            names[str(row["mksc_shrn_iscd"])] = str(row["hts_kor_isnm"])
    for row in (scan or {}).get("results", []):
        code = str(row.get("symbol", "")).split(".")[0]
        if row.get("market") == "KR" and len(code) == 6 and row.get("name"):
            names.setdefault(code, str(row["name"]))
    return names


def news_headlines(codes, names, at, fetch=None):
    """Each symbol's recent headlines (title, time, publisher, article link). A failure is kept as a
    status, never as "no news"."""
    if fetch is None:
        from issuer_news import issuer_news_result as fetch
    out = {}
    for code in codes:
        name = names.get(code)
        if not name:
            out[code] = {"status": "no_name"}
            continue
        try:
            result = fetch(code, name, at)
            if isinstance(result, dict) and result.get("status") == "checked" and isinstance(result.get("articles"), list):
                out[code] = {"status": "checked", "news": result["articles"][:20]}
            else:
                out[code] = {"status": "unavailable"}
            if isinstance(result, dict) and isinstance(result.get("attempts"), list):
                out[code]["attempts"] = result["attempts"]
        except Exception as error:
            out[code] = {"status": "unavailable", "error": type(error).__name__}
    return out


def dart_list(day):
    import requests
    key = os.getenv("DART_API_KEY", "").strip()
    if not key:
        return {"status": "no_api_key"}
    filings, page = [], 1
    while page <= 20:
        response = requests.get("https://opendart.fss.or.kr/api/list.json", params={
            "crtfc_key": key, "bgn_de": day.strftime("%Y%m%d"), "end_de": day.strftime("%Y%m%d"),
            "page_no": page, "page_count": 100}, timeout=10)
        body = response.json()
        if body.get("status") not in {"000", "013"}:
            return {"status": "unavailable", "filings": filings}
        filings += [{k: row.get(k) for k in ("stock_code", "corp_name", "report_nm", "rcept_no", "rcept_dt")}
                    for row in body.get("list", []) if row.get("stock_code")]
        if page >= int(body.get("total_page") or 1):
            break
        page += 1
    return {"status": "checked", "filings": filings}


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("phase", choices=PHASES)
    parser.add_argument("--out", type=Path, default=Path("kis-log"))
    parser.add_argument("--watch-state", type=Path, default=Path("watch-confirm-state.json"))
    parser.add_argument("--scan", type=Path, default=Path("opening-scan/latest.json"))
    args = parser.parse_args()
    import exchange_calendars as xcals
    now = datetime.now(SEOUL)
    if not xcals.get_calendar("XKRX").is_session(now.date().isoformat()):
        print(f"KIS_LOG {args.phase}: no KRX session")
        return
    status, targets = plan(args.phase, now)
    folder = args.out / now.date().isoformat()
    folder.mkdir(parents=True, exist_ok=True)
    if status != "ready":
        print(f"KIS_LOG {args.phase}: {status}")
        if status == "missed":
            (folder / f"{args.phase}-missed.json").write_text(json.dumps(dict(
                phase=args.phase, checked_at=now.isoformat(), status="missed")), encoding="utf-8")
        return
    from industry_flow import Client
    client = Client()
    load = lambda p: json.loads(p.read_text(encoding="utf-8-sig")) if p.is_file() else None
    for target in targets:
        wait = (target - datetime.now(SEOUL)).total_seconds()
        if wait > 0:
            clock.sleep(wait)
        at = datetime.now(SEOUL)
        rank = safe_body(client, *RANK, RANK_PARAMS) or {}
        ranked = [row.get("mksc_shrn_iscd") for row in rank.get("output") or []]
        codes = universe(load(args.watch_state), load(args.scan), ranked)
        record = snapshot(client, args.phase, codes, at)
        record["ranking"] = rank.get("output") or []
        if args.phase == "after":
            record["dart"] = dart_list(at.date())
            record["news"] = news_headlines(codes, names_from(rank.get("output"), load(args.scan)), at)
        name = folder / f"{args.phase}-{target.strftime('%H%M')}.json"
        name.write_text(json.dumps(record, ensure_ascii=False), encoding="utf-8")
        print(f"KIS_LOG {args.phase} {target.strftime('%H:%M')}: {len(codes)} symbols at {at.strftime('%H:%M:%S')}")


if __name__ == "__main__":
    main()
