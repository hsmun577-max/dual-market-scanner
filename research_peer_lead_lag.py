"""Read-only daily forecast diagnostic (not live fills or portfolio returns).

python research_peer_lead_lag.py --daily-tar archive.tar report1.zip report2.zip ...
Only dated reports prepared before the next KRX open and unconflicted post-close
OHLC paths are used. Compare all eligible routes, not handpicked winners.
"""
import argparse
import gzip
import json
from collections import Counter, defaultdict
from pathlib import Path
from statistics import mean
import tarfile
from tempfile import TemporaryDirectory
import zipfile

import exchange_calendars as xc

from replay_strategy_pairs import price_archive
from swing_entry import discovery_routes, stamp, universe


def retained_reports(paths, cal):
    selected={}
    for path in paths:
        with zipfile.ZipFile(path) as zip_file:
            if "latest.json" not in zip_file.namelist():
                continue
            raw=json.loads(zip_file.read("latest.json"))
        generated=stamp(raw.get("generated_at"))
        if generated is None:
            continue
        # generated_at can be the beginning of the scan. All inputs used by
        # the cohort must have been observed before the next entry session.
        observed=[stamp(row.get("data_checked_at")) for row in raw.get("results",())
                  if row.get("market")=="KR"]
        observed += [stamp(raw.get(key)) for key in ("company_analysis_at","supply_lead_watch_at")]
        at=max([generated,*[x for x in observed if x is not None]])
        day=generated.astimezone(cal.tz).date().isoformat()
        session=cal.date_to_session(day,direction="previous")
        if generated < cal.session_close(session):
            session=cal.previous_session(session)
        if not cal.session_close(session)<=at<cal.session_open(cal.next_session(session)):
            continue
        key=session.date().isoformat()
        if key not in selected or at<selected[key][0]:
            selected[key]=(at,raw)
    return selected


def payloads(path):
    with tarfile.open(path) as archive:
        for member in archive:
            if member.isfile() and member.name.endswith(".json.gz"):
                yield json.loads(gzip.decompress(archive.extractfile(member).read()))



def report_prices(paths, cal):
    """Use retained OHLC verbatim, only if that row was checked after its close."""
    from backtest_rebound_archive import valid_bar
    for path in paths:
        with zipfile.ZipFile(path) as z:
            if "latest.json" not in z.namelist():
                continue
            raw=json.loads(z.read("latest.json"))
        by_time=defaultdict(dict)
        for row in raw.get("results",()):
            if row.get("market")!="KR":
                continue
            v=row.get("indicators") or {}
            checked=stamp(row.get("data_checked_at"))
            day=v.get("data_date")
            bar=[day,*[v.get(k) for k in ("open","high","low","price")]]
            if (not checked or not day or not valid_bar(bar) or not cal.is_session(day)
                    or checked<cal.session_close(day)):
                continue
            by_time[checked.isoformat()][row["symbol"]]=bar
        for checked,rows in by_time.items():
            yield dict(generated_at=checked,prices={"KR":rows})


def compare(reports, daily_tar, horizons=(1,3,5,10)):
    cal=xc.get_calendar("XKRX")
    plans=[]
    required=set()
    by_date=Counter()
    with TemporaryDirectory() as tmp:
        file=Path(tmp)/"latest.json"
        for day,(at,raw) in sorted(retained_reports(reports,cal).items()):
            file.write_text(json.dumps(raw),encoding="utf-8")
            pool=universe(file,day,at)
            start=cal.next_session(day)
            dates=[x.date().isoformat() for x in cal.sessions_in_range(start,cal.session_offset(start,max(horizons)-1))]
            for row in pool.values():
                routes=discovery_routes(row)
                if not routes:
                    continue
                group="peer_lead_lag" if "peer_lead_lag" in routes else "other_discovery"
                strict=bool((row.get("peer_lead_lag") or {}).get("strict_volume"))
                plans.append((day,row["symbol"],group,dates,strict))
                by_date[(day,group)]+=1
                required.update(("KR",row["symbol"],d) for d in dates)
    from itertools import chain
    bars,conflicts=price_archive(chain(payloads(daily_tar),report_prices(reports,cal)),required)
    groups=defaultdict(list)
    exclusions=Counter()
    peer_dates={day for day,group in by_date if group=="peer_lead_lag"}
    peer_details=[]
    for day,symbol,group,dates,strict in plans:
        buckets=[group]
        if strict:
            buckets.append("peer_lead_lag_strict_volume")
        if group=="other_discovery" and day in peer_dates:
            buckets.append("other_on_peer_dates")
        for n in horizons:
            keys=[("KR",symbol,d) for d in dates[:n]]
            reason=("conflict" if any(k in conflicts for k in keys) else
                    "missing_path" if not all(k in bars for k in keys) else None)
            if reason:
                for bucket in buckets:
                    exclusions[(bucket,n,reason)]+=1
                if group=="peer_lead_lag":
                    peer_details.append(dict(signal_day=day,symbol=symbol,horizon=n,status=reason))
                continue
            path=[bars[k] for k in keys]
            # Same hypothetical next-session open and horizon for both cohorts.
            # No orders, fixed stops, fill, or target assumptions are made here.
            gross=path[-1][4]/path[0][1]-1
            for bucket in buckets:
                groups[(bucket,n)].append(gross)
            if group=="peer_lead_lag":
                peer_details.append(dict(signal_day=day,symbol=symbol,horizon=n,status="observed",gross=gross))
    out={}
    for group in ("peer_lead_lag","peer_lead_lag_strict_volume","other_discovery","other_on_peer_dates"):
        out[group]={}
        for n in horizons:
            series=groups[(group,n)]
            out[group][str(n)]=dict(n=len(series),missing_path=exclusions[(group,n,"missing_path")],
                                     conflict=exclusions[(group,n,"conflict")],
                                     costs={str(bps):dict(mean_net=mean(x-bps/10000 for x in series) if series else None,
                                               win_rate=sum(x>bps/10000 for x in series)/len(series) if series else None)
                                            for bps in (30,60)})
    return dict(scope="forecast-only next-open-to-close comparison; overlapping signals; not execution/portfolio/OOS",
                signal_dates=sorted({day for day,_ in by_date}),
                candidates_by_date={f"{day}/{group}":n for (day,group),n in sorted(by_date.items())},
                results=out,peer_details=peer_details)


if __name__=="__main__":
    parser=argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--daily-tar",type=Path,required=True)
    parser.add_argument("reports",nargs="+",type=Path)
    args=parser.parse_args()
    print(json.dumps(compare(args.reports,args.daily_tar),ensure_ascii=False,indent=2))
