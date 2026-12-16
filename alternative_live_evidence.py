"""Join prior conditional alternatives to normalized observations of the existing KIS feed."""
import argparse
from collections import Counter
from datetime import datetime, timedelta
import json
import math
from pathlib import Path
import re
import subprocess
from tempfile import TemporaryDirectory

import exchange_calendars as xc

MARKETS = {"US-open":("US","XNYS"), "KRX":("KR","XKRX")}
MAX_SYMBOLS = 18


def number(value):
    return (float(value) if isinstance(value,(int,float)) and not isinstance(value,bool)
            and math.isfinite(value) else None)


def stamp(value):
    try:
        t=datetime.fromisoformat(value)
        return t if t.utcoffset() is not None else None
    except (ValueError,TypeError):
        return None


def symbol_matches(code, market):
    if market=="US":
        return code[4:] if re.fullmatch(r"D(?:NAS|NYS|AMS)[A-Z][A-Z0-9]{0,5}",code) else None
    if market=="KR":
        return code if re.fullmatch(r"[0-9A-Z]{6}",code) else None
    return None


def feed_observations(*, window, market, opens, at, symbols, bars, quotes, gates, rejected,
                      incomplete, companies, max_quote_age):
    """No extra requests, raw quotes, candles, or size exports; ages and ratios only."""
    if window not in MARKETS:
        return None
    from zoneinfo import ZoneInfo
    country, calendar=MARKETS[window]
    local=at.astimezone(ZoneInfo("America/New_York" if country=="US" else "Asia/Seoul"))
    session=local.date().isoformat()
    cal=xc.get_calendar(calendar)
    if not cal.is_session(session) or not cal.session_open(session)<=at<cal.session_close(session):
        return None
    previous=cal.previous_session(session).date().isoformat()
    official_window_opens=opens==cal.session_open(session)
    entries={}
    for code in symbols[:MAX_SYMBOLS]:
        if symbol_matches(code,country) is None:
            continue
        if code in rejected:
            entries[code]=dict(quote="subscription_failed",volume="unverified")
            continue
        q=quotes.get(code) or {}
        bid,ask=number(q.get("bid")),number(q.get("ask"))
        seen=stamp(q.get("event_time"))
        valid_venue=market!="US" or q.get("exchange",code[1:4])==code[1:4]
        valid_quote=(seen is not None and timedelta(0)<=at-seen<=timedelta(seconds=max_quote_age)
                     and bid is not None and ask is not None and 0<bid<=ask and valid_venue)
        g=gates.get(code) or {}
        ratio=number(g.get("same_slot_volume"))
        fresh_volume=(code not in incomplete and g.get("complete_bars") is True and
                      g.get("same_slot_baseline") is True and ratio is not None and ratio>0)
        item=dict(quote="fresh" if valid_quote else "missing" if not q else "stale_or_unverified",
                  volume="same_slot_verified" if fresh_volume else "unverified")
        if fresh_volume:
            item["same_slot_ratio"]=ratio
        if valid_quote:
            item.update(book_age_s=round((at-seen).total_seconds(),3),
                        spread_bps=round((ask-bid)/ask*10000,2))
            v=((companies.get(code) or {}).get("price_indicators") or {})
            prev=number(v.get("price"))
            if prev is not None and prev>0 and v.get("data_date")==previous:
                item["ask_vs_prior_close_bps"]=round((ask/prev-1)*10000,2)
                item["reference_session"]=previous
            if official_window_opens and fresh_volume:
                first=number((bars.get(code,{}).get(0) or {}).get("open"))
                if first is not None and first>0:
                    item["ask_vs_first_slot_trade_bps"]=round((ask/first-1)*10000,2)
        entries[code]=item
    return dict(session=session,market=country,observed_at=at.isoformat(),collected_from=opens.isoformat(),
                measured_feed_only=True, rows=entries)


def join(observed, archives):
    cut=stamp(observed.get("collected_from"))
    at=stamp(observed.get("observed_at"))
    session,market=observed.get("session"),observed.get("market")
    if cut is None or at is None or cut>at or market not in {"US","KR"}:
        return dict(status="no_verified_decision",observation_only=True)
    eligible=[]
    for run,delivery,report in archives:
        meta=(report.get("buy_evaluation_by_market") or {}).get(market) or report.get("buy_evaluation") or {}
        generated,checked=stamp(meta.get("generated_at")),stamp(delivery.get("checked_at"))
        if (report.get("preopen_session")!=session or delivery.get("session_date")!=session
                or delivery.get("market")!=("US" if market=="US" else "KRX")
                or generated is None or checked is None or not generated<=checked<=cut):
            continue
        if meta.get("strategy_shadow",{}).get("live") is not False:
            continue
        eligible.append((generated,checked,run,report))
    info=dict(market=market,session=session,checked_at=at.isoformat(),observation_only=True,
              no_telegram=True,no_orders=True)
    if not eligible:
        return dict(info,status="same_session_preopen_shadow_missing")
    _,_,run,report=max(eligible,key=lambda x:x[:3])
    rows=observed.get("rows") or {}
    feed_by_ticker={}
    for code,item in rows.items():
        ticker=symbol_matches(code,market)
        if ticker:
            feed_by_ticker.setdefault(ticker,[]).append(item)
    counts=Counter()
    details=[]
    for row in report.get("results") or []:
        alt=(row.get("preopen_shadow") or {}).get("alternatives") or []
        if row.get("market")!=market or not alt:
            continue
        symbol=row["symbol"]
        ticker=symbol.split(".")[0] if market=="KR" else symbol
        matches=feed_by_ticker.get(ticker,[])
        item=matches[0] if len(matches)==1 else {}
        status=("not_in_stream" if not matches else "symbol_ambiguous" if not item else
                "book_and_volume" if item.get("quote")=="fresh" and item.get("volume")=="same_slot_verified"
                else "partial_or_no_feed")
        counts[status]+=1
        details.append(dict(symbol=symbol,alternatives=alt,status=status,**item))
    return dict(info,status="joined" if details else "no_conditional_alternatives",
                preopen_run=run,candidates=len(details),counts=dict(counts),rows=details)


def archived_preopen(market):
    label="US" if market=="US" else "KRX"
    r=subprocess.run(["gh","run","list","--workflow","preopen-delivery.yml","--branch","main",
                      "--status","success","--limit","16","--json","databaseId,displayTitle"],
                     check=True,capture_output=True,text=True,timeout=15)
    upstream=json.loads(r.stdout)
    chosen=[x["databaseId"] for x in upstream if isinstance(x.get("databaseId"),int)
            and x.get("displayTitle","").split()[0:4]==["Preopening","analysis","Telegram",label]][:3]
    for run in chosen:
        with TemporaryDirectory() as tmp:
            try:
                subprocess.run(["gh","run","download",str(run),"--name",f"preopen-delivery-{label}",
                                "--dir",tmp],check=True,capture_output=True,timeout=20)
                directory=Path(tmp)
                yield (run,json.loads((directory/"preopen-delivery.json").read_text(encoding="utf-8")),
                       json.loads((directory/"preopen-analysis.json").read_text(encoding="utf-8")))
            except (subprocess.SubprocessError,OSError,ValueError):
                continue


def main(directory):
    found=list(directory.rglob("*-decisions-replay.json"))
    observed={}
    if len(found)==1:
        try:
            raw=json.loads(found[0].read_text(encoding="utf-8"))
            if isinstance(raw,dict) and isinstance(raw.get("alternative_feed_observation"),dict):
                observed=raw["alternative_feed_observation"]
        except (OSError,ValueError):
            pass
    try:
        result=join(observed,archived_preopen(observed.get("market")))
    except (subprocess.SubprocessError,OSError,ValueError):
        result=dict(status="preopen_lookup_failed",observation_only=True)
    Path("alternative-live-evidence.json").write_text(json.dumps(result,ensure_ascii=False,indent=2)+"\n",
                                                       encoding="utf-8")


if __name__=="__main__":
    parser=argparse.ArgumentParser(description=__doc__)
    parser.add_argument("artifact_directory",type=Path)
    main(parser.parse_args().artifact_directory)
