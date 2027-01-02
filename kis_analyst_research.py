"""Read-only KIS analyst research snapshots. Never a buy/exit qualification.

Official API: domestic-stock-187 estimate-perform (HHKST668300C0);
domestic-stock-188 invest-opinion (FHKST663300C0). Ambiguous data1..5
layouts or periods are retained as an explicit unavailable outcome.
"""
from collections import defaultdict
from concurrent.futures import ThreadPoolExecutor
from datetime import date, datetime, timedelta, timezone
from math import isfinite
import re
from time import monotonic
from zoneinfo import ZoneInfo

import requests

from rest_fallback import _client, _get
from research_asset import is_fund
from candidate_selection import observation_liquidity_rejection_reason

KST=ZoneInfo("Asia/Seoul")
LIMIT=12
BUDGET=25
ESTIMATE="/uapi/domestic-stock/v1/quotations/estimate-perform"
OPINION="/uapi/domestic-stock/v1/quotations/invest-opinion"
ERRORS=(requests.RequestException,RuntimeError,ValueError,TypeError,KeyError,OSError)


def stamp(value):
    try:
        at=datetime.fromisoformat(value)
        return at if at.utcoffset() is not None else None
    except (TypeError,ValueError):
        return None


def number(value):
    if isinstance(value,bool):
        return None
    try:
        val=float(str(value).replace(",","").strip())
        return val if isfinite(val) else None
    except (ValueError,TypeError):
        return None


def rows(payload,key):
    value=payload.get(key)
    return [value] if isinstance(value,dict) else [x for x in value if isinstance(x,dict)] if isinstance(value,list) else []


def estimate(payload,code,at):
    if not isinstance(payload,dict) or not payload:
        return dict(status="provider_unavailable",forecasts=[])
    shape={key:len(rows(payload,key)) for key in ("output1","output2","output3","output4")}
    result=dict(status="schema_or_period_unverified",forecasts=[],shape=shape)
    summary=rows(payload,"output1")
    if len(summary)!=1 or str(summary[0].get("sht_cd") or "")!=code:
        return result
    periods=[str(x.get("dt") or "").strip().upper() for x in rows(payload,"output4")]
    # Do not map by guessing a column offset: exactly four explicit dated
    # periods must correspond to data2..5; an estimate marker is mandatory.
    if len(periods)==5 and periods[0] in {"결산년월","결산기"}:
        periods=periods[1:]
    if (len(periods)!=4 or any(not re.fullmatch(r"\d{4}(0[1-9]|1[0-2])E?",x) for x in periods)
            or len({p.rstrip("E") for p in periods})!=4):
        return result
    eps_rows=[r for r in rows(payload,"output3")
              if re.sub(r"\s+","",str(r.get("data1") or "")).upper() in {"EPS","EPS(원)","주당순이익","주당순이익(원)"}]
    if len(eps_rows)!=1:
        return result
    forecasts=[]
    for i,period in enumerate(periods,2):
        eps=number(eps_rows[0].get(f"data{i}"))
        if period.endswith("E") and eps is not None:
            forecasts.append(dict(period=period[:-1],eps=eps))
    if forecasts:
        result.update(status="measured",forecasts=forecasts,observed_at=at.isoformat(),
                      symbol=code,basis="official_kis_dated_estimate_snapshot")
    return result


def opinions(payload,at):
    if not isinstance(payload,dict) or not payload:
        return dict(status="provider_unavailable",items=[])
    found={}
    for r in rows(payload,"output"):
        raw=str(r.get("stck_bsop_date") or "")
        try:
            day=datetime.strptime(raw,"%Y%m%d").date()
        except ValueError:
            continue
        target=number(r.get("hts_goal_prc"))
        opinion=str(r.get("invt_opnn") or "").strip()
        previous=str(r.get("rgbf_invt_opnn") or "").strip()
        if not day<=at.astimezone(KST).date() or target is None or target<=0 or not opinion:
            continue
        found[(day,target,opinion,previous)]=dict(date=day.isoformat(),target=target,
                                                opinion=opinion,previous_opinion=previous)
    return dict(status="measured" if found else "no_verified_opinion",items=[found[k] for k in sorted(found,reverse=True)[:12]],
                observed_at=at.isoformat(),basis="dated_kis_opinion_records_not_eps_revisions")


def revisions(current,previous):
    """Same issuer, same fiscal period, two actual snapshots on different days."""
    now=stamp(current.get("observed_at"))
    old=stamp(previous.get("observed_at"))
    if (current.get("status")!="measured" or previous.get("status")!="measured"
            or current.get("basis")!="official_kis_dated_estimate_snapshot"
            or previous.get("basis")!="official_kis_dated_estimate_snapshot"
            or current.get("symbol")!=previous.get("symbol")
            or not now or not old or old>=now or old.astimezone(KST).date()>=now.astimezone(KST).date()
            or now-old>timedelta(days=30)):
        return []
    earlier={x.get("period"):x.get("eps") for x in previous.get("forecasts",())
             if isinstance(x,dict) and re.fullmatch(r"\d{4}(0[1-9]|1[0-2])",str(x.get("period") or ""))}
    out=[]
    for row in current.get("forecasts",()):
        if not isinstance(row,dict) or row.get("period") not in earlier:
            continue
        period=row["period"]
        before=number(earlier.get(period))
        after=number(row.get("eps"))
        if before is None or after is None:
            continue
        out.append(dict(period=period,previous_eps=before,current_eps=after,
                        direction="up" if after>before else "down" if after<before else "unchanged",
                        change_pct=100*(after/before-1) if before>0 else None,
                        previous_observed_at=old.isoformat(),observed_at=now.isoformat(),
                        basis="same_period_kis_estimate_change_not_broker_count"))
    return out


def candidates(report,session,at):
    """Use report titles only to prioritize reads, never infer direction from titles."""
    leads={x.get("symbol"):x for x in (report.get("supply_lead_watch") or {}).get("items",())
           if x.get("status")=="qualified" and x.get("last_session")==session and not x.get("risk")}
    research=report.get("trigger_broker_research") or {}
    priority=[]
    for row in report.get("results",()):
        symbol=row.get("symbol") or ""
        v=row.get("indicators") or {}
        if (row.get("market")!="KR" or not re.fullmatch(r"\d{6}\.K[QS]",symbol)
                or v.get("data_date")!=session or is_fund(row) or row.get("nonchart_risk")
                or observation_liquidity_rejection_reason(row,"KR")):
            continue
        recent=[]
        for r in research.get(symbol[:6],()):
            try:
                day=datetime.strptime(str(r.get("wdt") or ""),"%Y%m%d").date()
            except ValueError:
                continue
            if at.astimezone(KST).date()-timedelta(days=7)<=day<=at.astimezone(KST).date():
                recent.append(day)
        supply=leads.get(symbol) or {}
        net=number(supply.get("net_value")) or 0
        base=v.get("swing_base") or v.get("prebreak_watch") or {}
        early=(not v.get("overheated") and not v.get("breakdown")
               and (number(v.get("relative_strength")) or 0)>0 and
               ((base.get("kind")=="compression" and v.get("obv_rising") is True)
                or v.get("ma20_cross_up") is True))
        if not recent and net<=0 and not early:
            continue
        priority.append(dict(code=symbol[:6],early=bool(early),
                             relative_strength=number(v.get("relative_strength")) or 0,
                             rank=(not bool(recent and net>0),not bool(recent),-net,
                                   -max((x.toordinal() for x in recent),default=0),
                                   -(number(v.get("average_turnover_20d")) or 0),symbol[:6])))
    unique={}
    for item in sorted(priority,key=lambda x:x["rank"]):
        unique.setdefault(item["code"],item)
    return list(unique.values())


def shortlist(report,session,at,limit=LIMIT):
    ranked=candidates(report,session,at)
    codes=[x["code"] for x in ranked]
    if len(codes)<=limit:
        return codes
    # Stable head builds comparable time series. Reserve the remaining third
    # for early chart research independent of existing broker title coverage.
    head=max(0,limit-limit//3)
    chosen=codes[:head]
    rest=ranked[head:]
    early=sorted((x for x in rest if x["early"]),key=lambda x:(-x["relative_strength"],x["code"]))
    for group in (early,rest):
        available=[x["code"] for x in group if x["code"] not in chosen]
        if not available or len(chosen)>=limit:
            continue
        phase=date.fromisoformat(session).toordinal()*8+at.astimezone(KST).hour//3
        start=(phase*(limit-head))%len(available)
        chosen.extend((available[start:]+available[:start])[:limit-len(chosen)])
    return chosen


def restore(archives,at):
    """Keep the latest verified sample per issuer per date, capped at 30 days."""
    by_code=defaultdict(dict)
    for archive in archives:
        block=archive.get("kis_analyst_research") or {}
        for code,history in (block.get("history") or {}).items():
            if not re.fullmatch(r"\d{6}",code):
                continue
            for item in history if isinstance(history,list) else ():
                if not isinstance(item,dict):
                    continue
                observed=stamp(item.get("observed_at"))
                if (item.get("symbol")!=code or item.get("status")!="measured"
                        or item.get("basis")!="official_kis_dated_estimate_snapshot" or not observed
                        or not at-timedelta(days=30)<=observed<=at):
                    continue
                day=observed.astimezone(KST).date().isoformat()
                prior=by_code[code].get(day)
                if prior is None or stamp(prior["observed_at"])<observed:
                    by_code[code][day]=item
    return {code:[days[k] for k in sorted(days)[-10:]] for code,days in by_code.items()}


def collect(report,session,at,archives=(),*,load_client=_client,get=_get,
            clock=monotonic,now=lambda:datetime.now(timezone.utc),budget=BUDGET):
    codes=shortlist(report,session,at)
    history=restore(archives,at)
    result=dict(status="research_only",session=session,eligible=len(candidates(report,session,at)),
                requested=len(codes),attempted=0,
                reads={},history=history)
    if not codes:
        return result
    end=clock()+budget
    try:
        client=load_client()
    except ERRORS:
        result["provider_status"]="authentication_or_provider_unavailable"
        result["reads"]={code:dict(status="provider_unavailable_before_request") for code in codes}
        return result
    def read(code):
        if clock()>=end:
            return code,dict(status="budget_not_attempted")
        try:
            raw=get(client,ESTIMATE,"HHKST668300C0",{"SHT_CD":code},timeout=4)
            sample=estimate(raw,code,now())
        except ERRORS:
            sample=dict(status="provider_error",forecasts=[])
        observed=now().astimezone(KST).date()
        opinion=dict(status="budget_not_attempted",items=[])
        if clock()<end:
            try:
                raw=get(client,OPINION,"FHKST663300C0",{
                    "FID_COND_MRKT_DIV_CODE":"J","FID_COND_SCR_DIV_CODE":"16633",
                    "FID_INPUT_ISCD":code,"FID_INPUT_DATE_1":(observed-timedelta(days=30)).strftime("%Y%m%d"),
                    "FID_INPUT_DATE_2":observed.strftime("%Y%m%d")},timeout=4)
                opinion=opinions(raw,now())
            except ERRORS:
                opinion=dict(status="provider_error",items=[])
        return code,dict(status="attempted",estimate=sample,opinion=opinion)
    with ThreadPoolExecutor(max_workers=2) as pool:
        for code,item in pool.map(read,codes):
            result["reads"][code]=item
            if item["status"]!="attempted":
                continue
            result["attempted"]+=1
            current=item["estimate"]
            if current.get("status")!="measured":
                continue
            earlier=history.get(code,[])
            older=[x for x in earlier if stamp(x["observed_at"]).astimezone(KST).date()
                   < stamp(current["observed_at"]).astimezone(KST).date()]
            item["eps_changes"]=revisions(current,older[-1]) if older else []
            day=stamp(current["observed_at"]).astimezone(KST).date()
            history[code]=[x for x in earlier if stamp(x["observed_at"]).astimezone(KST).date()!=day]+[current]
            history[code]=history[code][-10:]
    result["coverage"]=dict(
        measured_estimates=sum(x.get("estimate",{}).get("status")=="measured" for x in result["reads"].values()),
        measured_opinions=sum(x.get("opinion",{}).get("status")=="measured" for x in result["reads"].values()),
        comparable_eps_snapshots=sum(bool(x.get("eps_changes")) for x in result["reads"].values()))
    return result
