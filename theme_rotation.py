"""Relative turnover rotation from comparable completed sessions, not tracked fund flows."""
from datetime import datetime
from math import isfinite
from statistics import mean, median

from exchange_calendars import get_calendar

MIN_PEERS = 3
MIN_COVERAGE = .60
MAX_PAIRS = 4


def finite(value):
    return isinstance(value, (int, float)) and not isinstance(value, bool) and isfinite(value)


def expected_days(market, session):
    calendar = get_calendar("XKRX" if market == "KR" else "XNYS")
    out = [calendar.date_to_session(session)]
    for _ in range(3):
        out.insert(0, calendar.previous_session(out[0]))
    return [day.date().isoformat() for day in out]


def _demand_symbols(now, cohort):
    return sorted(s for s in cohort if now[s]["return_pct"] > 0
                  and finite(now[s].get("turnover_ratio")) and now[s]["turnover_ratio"] >= 1.2)


def _set_stats(cohort, history, totals, index):
    share = [sum(frame[s]["turnover"] for s in cohort) / total for frame, total in zip(history, totals)]
    mids = [median(frame[s]["return_pct"] for s in cohort) for frame in history]
    breadth = [sum(frame[s]["return_pct"] > 0 for s in cohort) / len(cohort) for frame in history]
    demand = len(_demand_symbols(history[-1], cohort))
    base_share = mean(share[:-1])
    return dict(peers=len(cohort), share=share[-1], prior_share=base_share,
                share_change_pct=100*(share[-1]/base_share-1), breadth=breadth[-1],
                prior_breadth=mean(breadth[:-1]), prior_excess=mean(r-i for r,i in zip(mids[:-1],index[:-1])),
                excess=mids[-1]-index[-1], move=mids[-1], demand=demand)


def build(market, dates, metrics, benchmarks, themes, checked_at):
    """Find rotation in one market using a stable cohort and remove overlap from each pair."""
    checked = checked_at.isoformat()
    out = dict(market=market, session=dates[-1] if dates else None, checked_at=checked, rows=[], by_symbol={},
               status="insufficient", source="relative_turnover_proxy")
    if (len(dates)!=4 or any(not finite(benchmarks.get(d)) for d in dates)
            or dates != expected_days(market, dates[-1])):
        return out
    names = {name: {m[0]: m[1] for m in members} for name, members in themes}
    groups = {name: set(members) for name, members in names.items()}
    universe = set().union(*groups.values()) if groups else set()
    history = [metrics.get(d,{}) for d in dates]
    present = {s for s in universe if all(s in by and finite(by[s].get("turnover")) and by[s]["turnover"]>0
               and finite(by[s].get("return_pct")) for by in history)}
    if not universe or len(present) < MIN_COVERAGE*len(universe):
        out["coverage"] = [len(present),len(universe)]
        return out
    totals = [sum(frame[s]["turnover"] for s in present) for frame in history]
    index = [benchmarks[d] for d in dates]
    cohorts = {n:pool & present for n,pool in groups.items() if len(pool & present)>=max(MIN_PEERS,MIN_COVERAGE*len(pool))}
    stats = {n:_set_stats(pool,history,totals,index) for n,pool in cohorts.items()}
    if not stats:
        return out
    out.update(status="checked",coverage=[len(present),len(universe)])
    # The donor must have been leading in the three completed prior sessions,
    # and must lose relative turnover and breadth today, not just drop in rank.
    donors = sorted(stats,key=lambda n:-stats[n]["prior_share"])[:max(2,(len(stats)+3)//4)]

    def donor(x):
        return x["prior_excess"]>0 and x["prior_breadth"]>=.5 and x["share_change_pct"]<=-12 and x["breadth"]<x["prior_breadth"]

    def recipient(x):
        return (.15<=x["move"]<=4.5 and x["excess"]>0 and x["breadth"]>=.60
                and x["demand"]>=3 and x["share_change_pct"]>=20 and x["breadth"]>=x["prior_breadth"])

    def demand_names(theme, cohort):
        return [names[theme][s] or s for s in _demand_symbols(history[-1], cohort)]

    out["standalone_watch"] = [
        dict(name=name, demand_names=demand_names(name, cohorts[name]), **item) for name,item in sorted(stats.items(),key=lambda x:-x[1]["share_change_pct"])
        if recipient(item)
    ][:5]
    pairs = []
    for former in donors:
        if not donor(stats[former]):
            continue
        for next_theme in cohorts:
            if next_theme==former or not recipient(stats[next_theme]):
                continue
            f = cohorts[former]-groups[next_theme]
            n = cohorts[next_theme]-groups[former]
            if len(f)<MIN_PEERS or len(n)<MIN_PEERS:
                continue
            fdata = _set_stats(f,history,totals,index)
            ndata = _set_stats(n,history,totals,index)
            if donor(fdata) and recipient(ndata):
                pairs.append((former,next_theme,f,n,fdata,ndata))
    pairs.sort(key=lambda p:(-p[5]["share_change_pct"],-p[5]["demand"],p[1],p[0]))
    used = set()
    for former,next_theme,f,n,fdata,ndata in pairs:
        if next_theme in used:
            continue
        used.add(next_theme)
        row=dict(previous_theme=former,next_theme=next_theme,outgoing=fdata,incoming={**ndata, "demand_names": demand_names(next_theme, n)},
                 outgoing_members=sorted(f),incoming_members=sorted(n))
        out["rows"].append(row)
        for side,pool,other in (("incoming",n,fdata),("outgoing",f,ndata)):
            for s in sorted(pool):
                peers=pool-{s}
                if len(peers)<MIN_PEERS:
                    continue
                # Remove the issuer from the whole denominator too, so a giant
                # print by that stock cannot manufacture its own rotation.
                peers_totals=[total-frame[s]["turnover"] for frame,total in zip(history,totals)]
                own=_set_stats(peers,history,peers_totals,index)
                opposite=_set_stats(f if side=="incoming" else n,history,peers_totals,index)
                if ((side=="incoming" and recipient(own) and donor(opposite)) or
                        (side=="outgoing" and donor(own) and recipient(opposite))):
                    item=dict(side=side, symbol=s, session=dates[-1], market=market, checked_at=checked,
                              previous_theme=former,next_theme=next_theme, peer_metrics=own)
                    existing=out["by_symbol"].get(s)
                    if existing and existing.get("side")!=side:
                        out["by_symbol"][s]={"side":"mixed"}
                    elif not existing:
                        out["by_symbol"][s]=item
        if len(out["rows"])>=MAX_PAIRS:
            break
    return out


def from_snapshots(snapshots, market):
    if not isinstance(snapshots, (list, tuple)):
        return {}
    for row in snapshots:
        if not isinstance(row, dict) or row.get("market") != market:
            continue
        view = row.get("theme_rotation")
        if isinstance(view, dict) and view.get("status") == "checked":
            return view
    return {}


def score_delta(context, indicators, market, at, *, fund=False, live_ratio=None):
    """At most ±1.25 points; keep liquidity, execution, filing and risk gates unchanged."""
    from zoneinfo import ZoneInfo
    if (fund or not context or context.get("market") != market or market not in {"KR","US"}
            or context.get("session") != indicators.get("data_date")):
        return 0
    try:
        zone=ZoneInfo("Asia/Seoul" if market=="KR" else "America/New_York")
        calendar=get_calendar("XKRX" if market=="KR" else "XNYS")
        local=at.astimezone(zone)
        completed=calendar.date_to_session(local.date().isoformat(),direction="previous")
        if calendar.session_close(completed)>at:
            completed=calendar.previous_session(completed)
        checked=datetime.fromisoformat(context["checked_at"])
        if checked.utcoffset() is None or not checked<=at or context["session"]!=completed.date().isoformat():
            return 0
    except (KeyError, TypeError, ValueError):
        return 0
    rs=indicators.get("relative_strength")
    if context.get("side")=="incoming":
        ratio=live_ratio if live_ratio is not None else indicators.get("volume_ratio")
        return 1.25 if finite(rs) and rs>0 and finite(ratio) and ratio>=1.2 else 0
    return -1.25 if context.get("side")=="outgoing" else 0


def lines(context, limit=2):
    if context.get("status")!="checked":
        return []
    def names_or_unavailable(row):
        names = row.get("demand_names")
        if not names or len(names) != row["demand"]:
            return "종목명 미기록"
        return ", ".join(dict.fromkeys(names))

    if not context.get("rows"):
        watches = context.get("standalone_watch") or []
        if watches:
            return ["차기 강세 관찰 · 자금 이동은 미확인",
                    *[f"• {r['name']} · 비중 {r['share_change_pct']:+.0f}% · 거래량 동반: {names_or_unavailable(r)}"
                      for r in watches[:limit]]]
        return []
    return [f"차기 강세 후보 · {context['session'][5:]} 마감 기준 · 거래대금 비중 변화 추정",
            *[f"• {row['next_theme']} 비중 {row['incoming']['share_change_pct']:+.0f}% · "
              f"거래량 동반: {names_or_unavailable(row['incoming'])} / {row['previous_theme']} 둔화"
              for row in context["rows"][:limit]]]


def _read_report(path):
    import json
    try:
        stored = json.loads(path.read_text(encoding="utf-8-sig"))
    except (OSError, ValueError, TypeError):
        return {}
    return stored if isinstance(stored,dict) else {}


def _usable_kr_view(view, session, at):
    if (view.get("market") != "KR" or view.get("status") != "checked" or
            view.get("session") != session or not isinstance(view.get("rows"), list) or
            not isinstance(view.get("by_symbol"), dict)):
        return False
    try:
        checked = datetime.fromisoformat(view["checked_at"])
        completed = get_calendar("XKRX").session_close(session).to_pydatetime()
        return (checked.utcoffset() is not None and at.utcoffset() is not None
                and completed <= checked <= at)
    except (KeyError, ValueError, TypeError):
        return False


def stage_kr_rotation(report_path, output_path, at):
    """Collect only the matching previous XKRX session, never replace the latest full scan."""
    import json
    from zoneinfo import ZoneInfo

    cal = get_calendar("XKRX")
    day = at.astimezone(ZoneInfo("Asia/Seoul")).date().isoformat()
    if not cal.is_session(day):
        return False
    previous = cal.previous_session(day).date().isoformat()
    report = _read_report(report_path)
    view = from_snapshots(report.get("theme_sectors"), "KR")
    if not _usable_kr_view(view, previous, at):
        return False
    # This small file cannot carry over quotes, candidates, or stale issuer research.
    payload = {"theme_sectors":[{"market":"KR","theme_rotation":view}]}
    temporary = output_path.with_suffix(".tmp")
    temporary.write_text(json.dumps(payload, ensure_ascii=False), encoding="utf-8")
    temporary.replace(output_path)
    return True


def load_context(path, market, session, *, fallback_path=None, at=None):
    stored = _read_report(path)
    if not stored and fallback_path is None:
        return {}
    view = from_snapshots(stored.get("theme_sectors"), market)
    source = None
    if market == "KR" and fallback_path is not None and at is not None:
        if _usable_kr_view(view, session, at):
            source = "latest_full_scan"
        else:
            prior = from_snapshots(_read_report(fallback_path).get("theme_sectors"), market)
            view = prior if _usable_kr_view(prior, session, at) else {}
            if view:
                source = "previous_session_archive"
    official=[r for r in stored.get("sectors") or ()
              if r.get("market")==market and r.get("data_date")==session and r.get("sector_kind")=="official_industry"]
    research=(stored.get("timing_company_evidence") or {}).get(market,{})
    return {**(view if view.get("session")==session else {"session":session}),
            **({"restore_source":source} if source else {}),
            "official_industry":official, "issuer_research":research}


def _stage_cli():
    from argparse import ArgumentParser
    from pathlib import Path
    from zoneinfo import ZoneInfo
    parser = ArgumentParser(description="Stage only completed KRX rotation context from a scan")
    parser.add_argument("report",type=Path)
    parser.add_argument("output",type=Path)
    args = parser.parse_args()
    return 0 if stage_kr_rotation(args.report,args.output,datetime.now(ZoneInfo("Asia/Seoul"))) else 1


def reading(view, symbol):
    return (view.get("by_symbol") or {}).get(symbol) or {}


def confirm_us_premarket(context, snapshot, ticker, at):
    """Confirm a prior rotation with independently timestamped premarket direction."""
    from datetime import timedelta
    if not context or not snapshot or snapshot.get("mode")!="premarket":
        return False

    def fresh(stamp):
        try:
            observed=datetime.fromisoformat(stamp)
            return observed.utcoffset() is not None and timedelta(0)<=at-observed<=timedelta(minutes=12)
        except (TypeError, ValueError):
            return False

    benchmarks = snapshot.get("benchmarks") or {}
    if not all(fresh((benchmarks.get(k) or {}).get("observed_at"))
               and finite((benchmarks.get(k) or {}).get("return_pct")) for k in ("SPY","QQQ")):
        return False
    incoming=context.get("side")=="incoming"
    theme=context.get("next_theme" if incoming else "previous_theme")
    reading=(snapshot.get("symbols") or {}).get(ticker) or {}
    for row in reading.get("peer_themes") or ():
        if row.get("name")!=theme or not fresh(row.get("oldest_observed_at")):
            continue
        total,up,move=(row.get("total"),row.get("up"),row.get("return_pct"))
        if not all(finite(v) for v in (total,up,move)) or total<3:
            continue
        broad=mean(benchmarks[k]["return_pct"] for k in ("SPY","QQQ"))
        if incoming:
            return bool(move>max(0,broad) and up/total>=.60)
        return bool(move<min(0,broad) and up/total<.5)
    return False


if __name__ == "__main__":
    raise SystemExit(_stage_cli())
