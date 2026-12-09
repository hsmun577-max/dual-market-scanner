"""Dated independent evidence for entry timing. Missing data cannot add confidence."""
from concurrent.futures import ThreadPoolExecutor
from datetime import datetime, timedelta
from math import isfinite
import re
from zoneinfo import ZoneInfo

from exchange_calendars import get_calendar

MAX_FLOW_NAMES = 14


def number(v):
    try:
        if isinstance(v,bool):
            return None
        x=float(v)
        return x if isfinite(x) else None
    except (TypeError, ValueError):
        return None


def time_of(value):
    try:
        at=datetime.fromisoformat(str(value).replace("Z","+00:00"))
        return at if at.utcoffset() is not None else None
    except (TypeError,ValueError):
        return None


def sessions(market, at, length=1):
    zone=ZoneInfo("Asia/Seoul" if market=="KR" else "America/New_York")
    calendar=get_calendar("XKRX" if market=="KR" else "XNYS")
    day=calendar.date_to_session(at.astimezone(zone).date().isoformat(),direction="previous")
    if calendar.session_close(day)>at:
        day=calendar.previous_session(day)
    out=[day]
    for _ in range(length-1):
        out.insert(0,calendar.previous_session(out[0]))
    return [d.date().isoformat() for d in out]


def clean_rows(rows, days):
    by={}
    ambiguous=set()
    for row in rows:
        day=row.get("date")
        values=[number(row.get(k)) for k in ("foreign_qty","institution_qty","close")]
        if day not in days or None in values or values[-1]<=0:
            continue
        if day in by and by[day]!=tuple(values):
            ambiguous.add(day)
        by[day]=tuple(values)
    if set(by)!=set(days) or ambiguous:
        return None
    return [by[d] for d in days]


def theme_flow(rows, peers, days, at, sources=None):
    """Independent same-cohort 1/5-session foreign and institution net amounts."""
    clean={s:x for s in peers if (x:=clean_rows(rows.get(s,()),days))}
    if len(clean)<max(3,.60*len(set(peers))):
        return {"status":"unverified","as_of":days[-1],"observed_at":at.isoformat(),
                "peers":len(clean),"expected_peers":len(set(peers))}
    foreign=sum(f*c for bars in clean.values() for f,_,c in bars)
    institution=sum(i*c for bars in clean.values() for _,i,c in bars)
    member_latest=[(bars[-1][0]+bars[-1][1])*bars[-1][2] for bars in clean.values()]
    latest=sum(member_latest)
    seq=[sum((bars[d][0]+bars[d][1])*bars[d][2] for bars in clean.values())
         for d in range(len(days))]
    positive=sum(v>0 for v in member_latest)
    negative=sum(v<0 for v in member_latest)
    inflow=latest>0 and foreign+institution>0 and positive/len(clean)>=.60 and sum(v>0 for v in seq)>=3
    outflow=latest<0 and foreign+institution<0 and negative/len(clean)>=.60 and sum(v<0 for v in seq)>=3
    origins=sorted({(sources or {}).get(s,"Naver Finance investor deal trend") for s in clean})
    return dict(status="measured",basis="peer_foreign_and_institution_net_quantity_x_close",
                source=" + ".join(origins),market="KR",as_of=days[-1],
                observed_at=at.isoformat(),window_sessions=len(days),peers=len(clean),expected_peers=len(set(peers)),
                foreign_5d_estimated_krw=round(foreign),institution_5d_estimated_krw=round(institution),
                latest_estimated_krw=round(latest),positive_peers=positive,negative_peers=negative,
                direction="inflow" if inflow else "outflow" if outflow else "mixed")


def attach_theme_supply(snapshot, at, *, fetch=None, workers=5):
    """Fetch at most fourteen independent KRX stocks, once per completed session."""
    if snapshot.get("market")!="KR" or not snapshot.get("rows"):
        return
    days=sessions("KR",at,5)
    if snapshot.get("session")!=days[-1]:
        return
    production=fetch is None
    if production:
        from supply_flow import naver_trend
        fetch=lambda symbol:naver_trend(symbol.split(".")[0],sessions=10,timeout=3)
    names=[]
    for pair in snapshot["rows"][:2]:
        for group in ("incoming_members","outgoing_members"):
            for s in pair.get(group,()):
                if re.fullmatch(r"[0-9]{6}\.K[QS]",s) and s not in names:
                    names.append(s)

    def read(s):
        try:
            return fetch(s) or []
        except (TypeError,ValueError,KeyError,OSError):
            return []

    chosen=names[:MAX_FLOW_NAMES]
    with ThreadPoolExecutor(max_workers=workers) as pool:
        available=dict(zip(chosen,pool.map(read,chosen)))
    sources = {s:"Naver Finance investor deal trend" for s in available}
    unresolved = [s for s in chosen if clean_rows(available.get(s,()),days) is None]
    if production and unresolved:
        from supply_flow import _kis_client, kis_rows
        client = _kis_client()
        if client is not None:
            def fallback(symbol):
                try:
                    return kis_rows(symbol.split(".")[0],client,sessions=10) or []
                except (OSError, ValueError, KeyError, TypeError):
                    return []
            with ThreadPoolExecutor(max_workers=3) as pool:
                for symbol, rows in zip(unresolved, pool.map(fallback,unresolved)):
                    if clean_rows(rows,days):
                        available[symbol]=rows
                        sources[symbol]="KIS daily investor trades"
    from datetime import timezone
    seen = datetime.now(timezone.utc)
    for pair in snapshot["rows"][:2]:
        for side in ("incoming","outgoing"):
            peers=set(pair.get(side+"_members") or ())
            pair[side+"_flow"]=theme_flow(available,peers,days,seen,sources)
            for s in peers:
                context=(snapshot.get("by_symbol") or {}).get(s) or {}
                if context.get("side")==side and context.get("next_theme")==pair["next_theme"]:
                    context["peer_flow"]=theme_flow(available,peers-{s},days,seen,sources)


def eps_revision(ticker, at):
    """Current observed +1q revisions; never a target-price change or historical replay."""
    from datetime import timezone
    try:
        frame=ticker.get_eps_revisions()
        # Account for execution delay; a late lookup may not time-travel into a decision.
        observed=datetime.now(timezone.utc)
        row=frame.loc["+1q"]
        cols={str(k).casefold():v for k,v in row.items()}
        uu,dd=(number(cols.get(k)) for k in ("uplast7days","downlast7days"))
        if None in (uu,dd) or min(uu,dd)<0 or not all(v.is_integer() for v in (uu,dd)):
            return {}
        return dict(status="measured",source="Yahoo Finance EPS revisions",horizon="+1q",
                    observed_at=observed.isoformat(),up_7d=int(uu),down_7d=int(dd),
                    basis="broker_eps_revision_counts")
    except Exception:
        # Optional provider endpoints can fail without a response body (e.g. yfinance 429).
        return {}


def direction(reading, at, day):
    if not reading or reading.get("status")!="measured" or reading.get("as_of")!=day:
        return "unverified"
    stamp=time_of(reading.get("observed_at"))
    if stamp is None or stamp>at:
        return "unverified"
    flow=reading.get("direction")
    return flow if flow in ("inflow","outflow","mixed","neutral") else "unverified"


def sector_flow(sectors, company, market, day, at):
    if market!="KR":
        return "unverified"
    def norm(v):return re.sub(r"[^0-9a-z가-힣]","",str(v or "").lower())
    name=norm(company.get("domestic_industry_name"))
    symbol=str(company.get("source_symbol") or "")
    exchange="KSQ" if symbol.endswith(".KQ") else "KSP" if symbol.endswith(".KS") else None
    if not name or not exchange:
        return "unverified"
    row=next((row for row in sectors if row.get("sector_kind")=="official_industry"
              and row.get("market")=="KR" and row.get("data_date")==day
              and row.get("exchange")==exchange and norm(row.get("name"))==name
              and (stamp:=time_of(row.get("data_as_of"))) is not None and stamp<=at),None)
    if not row:
        return "unverified"
    f,i=(number(row.get(k)) for k in ("foreign_net","institution_net"))
    if f is None or i is None:
        return "unverified"
    return "inflow" if f+i>0 else "outflow" if f+i<0 else "neutral"


def evidence(company, indicators, sectors, at, *, rotation=None, supply=None, catalyst=None):
    market=company.get("market")
    if market not in {"KR","US"}:
        return {}
    day=sessions(market,at)[-1]
    regime="unverified"
    if indicators.get("market_ma20_date")==day and indicators.get("data_date")==day and indicators.get("market_lag_sessions")==0:
        if indicators.get("market_above_ma20") is True:regime="supportive"
        if indicators.get("market_above_ma20") is False:regime="headwind"
    from strategy_router import route_strategies
    routing = route_strategies(dict(symbol=company.get("source_symbol"), indicators=indicators,
        strategy_market_context=company.get("strategy_market_context"),
        nonchart_risk=company.get("nonchart_risk")), at)
    if routing["market_regime"] == "stress":
        regime = "stress"
    peer=(rotation or {}).get("peer_flow") or {}
    peer_state=direction(peer,at,day) if peer.get("basis")=="peer_foreign_and_institution_net_quantity_x_close" else "unverified"
    issuer=supply or company.get("timing_issuer_flow") or {}
    issuer_state=(direction(issuer,at,day)
        if issuer.get("basis")=="per_issuer_foreign_and_institution_net_purchase_quantity_x_close" else "unverified")
    industry=sector_flow(sectors,company,market,day,at)
    rev=company.get("eps_revision") or {}
    stamp=time_of(rev.get("observed_at"))
    up,down=number(rev.get("up_7d")),number(rev.get("down_7d"))
    revision="unverified"
    if (market=="US" and rev.get("basis")=="broker_eps_revision_counts" and rev.get("horizon")=="+1q"
            and stamp is not None and at-timedelta(hours=30)<=stamp<=at
            and None not in (up,down) and min(up,down)>=0):
        revision="up" if up>=2 and up>down else "down" if down>=2 and down>up else "mixed"
    cat=catalyst or {}
    verified_business=(cat.get("eligible") is True and cat.get("kind") in {"earnings_surprise","confirmed_contract"}
                       and (published:=time_of(cat.get("observed_at"))) is not None and published<=at)
    return dict(session=day,market_regime=regime,market_headwinds=routing["macro_headwinds"],
                peer_flow=peer_state,industry_flow=industry,
                issuer_flow=issuer_state,earnings_revision=revision,
                confirmed_business_catalyst=cat.get("kind") if verified_business else None)


def adjust(raw_rotation, context, *, own_demand):
    # No new buy condition is satisfied by this evidence by itself. Rotation based
    # only on price is watch-only; verified downgrades can cancel the bonus.
    if not context:
        return 0.
    flow=context["peer_flow"]=="inflow" or (context["industry_flow"]=="inflow" and context["issuer_flow"]=="inflow")
    good=(context["earnings_revision"]=="up" or bool(context["confirmed_business_catalyst"]))
    opposed=context["peer_flow"]=="outflow" or context["earnings_revision"]=="down"
    if raw_rotation<0 and context["peer_flow"]=="outflow":
        return -.75
    if context["market_regime"]!="supportive" or not own_demand or opposed:
        return 0.
    if raw_rotation>0:
        return 1.25 if flow and good else .75 if flow or good else 0.
    return .5 if raw_rotation==0 and good and context["industry_flow"]=="inflow" and context["issuer_flow"]=="inflow" else 0.
