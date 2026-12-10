"""Bounded KRX session refresh. Public minute bars rank watch candidates, never confirm a buy."""
import argparse
from collections import defaultdict
from datetime import datetime, time, timedelta
import json
from pathlib import Path
import re
from statistics import median
from time import sleep
from zoneinfo import ZoneInfo

import pandas as pd

from candidate_selection import average_turnover, instrument_rejection_reason, meets_price_floor
from kr_opening_context import number
from research_asset import is_fund
from surge_continuation import GAIN_CAP

KST = ZoneInfo('Asia/Seoul')
MIN_TURNOVER = 4_000_000_000
MIN_SESSIONS = 5
UNIVERSE_LIMIT = 72
SOURCE = 'intraday_theme_refresh'
LIVE_SLOTS = 2
MAX_PUBLIC_LAG = timedelta(minutes=25)


def roster(report, previous, at, limit=UNIVERSE_LIMIT):
    from theme_sectors import theme_membership
    from thematic_evidence import valid
    memberships = theme_membership('KR', valid((report.get('business_theme_links') or {}).get('verified'), at))
    selected = {}
    for row in report.get('results', []):
        symbol = row.get('symbol') or ''
        v = row.get('indicators') or {}
        if (row.get('market') != 'KR' or not re.fullmatch(r'[0-9A-Z]{6}\.K[QS]', symbol)
                or v.get('data_date') != previous or is_fund(row)
                or instrument_rejection_reason(symbol,row.get('name'),row.get('asset_type'))):
            continue
        close, vol = number(v.get('price')), number(v.get('volume'))
        if close is None or vol is None or not meets_price_floor(symbol,'KR',close):
            continue
        turnover = number(average_turnover(v))
        if turnover is None or turnover < MIN_TURNOVER:
            continue
        selected[symbol] = dict(symbol=symbol,name=row.get('name') or symbol, close=close,
                                turnover=turnover, prior_day_turnover=close*vol,
                                themes=memberships.get(symbol, ()), risk=(row.get('nonchart_risk') or {}).get('kind'),
                                breakdown=bool(v.get('breakdown')), rebound=bool(v.get('rebound')))
    ordered = sorted(selected, key=lambda s:(-selected[s]['turnover'],s))
    groups = defaultdict(list)
    for symbol in ordered:
        for theme in selected[symbol]['themes']:
            groups[theme].append(symbol)
    # Cover independent peers before filling by liquidity. No case-study pins.
    result = dict.fromkeys(ordered[:min(12,limit)])
    by_depth = sorted(groups, key=lambda k:(-len(groups[k]),k))
    for depth in range(3):
        for theme in by_depth:
            if len(result)>=limit:
                break
            if len(groups[theme])>depth:
                result.setdefault(groups[theme][depth],None)
    for symbol in ordered:
        if len(result)>=limit:
            break
        result.setdefault(symbol,None)
    return {s:selected[s] for s in result}


def tape_metrics(frame, at, valid_days):
    """Require every completed 5m bucket since regular open, same mask in history."""
    if frame is None or frame.empty or not {'Close','Volume','Low'} <= set(frame):
        return None
    idx = pd.DatetimeIndex(frame.index)
    if idx.tz is None or idx.has_duplicates:
        return None
    frame = frame.copy()
    frame.index = idx.tz_convert(KST)
    at = at.astimezone(KST)
    slots = pd.date_range(at.replace(hour=9,minute=0,second=0,microsecond=0),
                          at.replace(minute=at.minute//5*5,second=0,microsecond=0),
                          freq='5min', inclusive='left')
    if len(slots)<3:
        return None
    def complete(window):
        q=frame.reindex(window)
        if (q[['Close','Volume','Low']].isna().any().any() or
                (q.Close<=0).any() or (q.Low<=0).any() or (q.Volume<0).any() or q.Volume.sum()<=0):
            return None
        return q
    today=complete(slots)
    if today is None or today.Volume.iloc[-1]<=0:
        return None
    baselines=[]
    for day in valid_days:
        if day>=at.date():
            continue
        q=complete(slots + pd.Timedelta(days=(day-at.date()).days))
        if q is not None:
            baselines.append(float(q.Volume.sum()))
    return dict(price=float(today.Close.iloc[-1]), volume=float(today.Volume.sum()),
                observed_at=(slots[-1]+pd.Timedelta(minutes=5)).isoformat(),
                historical_sessions=len(baselines),
                relative_volume=float(today.Volume.sum()/median(baselines)) if len(baselines)>=MIN_SESSIONS else None)


def rank(rows, frames, at, valid_days):
    metrics={}
    for symbol,row in rows.items():
        m=tape_metrics(frames.get(symbol),at,valid_days)
        if m:
            gain=(m['price']/row['close']-1)*100
            if -30.01<=gain<=30.01:
                metrics[symbol]={**m,'gain':gain}
    groups=defaultdict(list)
    for symbol,m in metrics.items():
        for theme in rows[symbol]['themes']:
            groups[theme].append((symbol,m['gain']))
    review=[]
    watch=[]
    for symbol,m in metrics.items():
        rv=m['relative_volume']; gain=m['gain']; row=rows[symbol]
        if gain<1.5 or rv is None:
            continue
        themes=[]
        for theme in row['themes']:
            peers=[g for other,g in groups[theme] if other!=symbol]
            up=sum(x>=1 for x in peers)
            if up>=2 and up*2>=len(peers):
                themes.append((up,len(peers),theme))
        themes.sort(key=lambda t:(-t[0],t[1],t[2]))
        if not themes and rv<2.5:
            continue
        if themes and rv<1.2:
            continue
        item=dict(symbol=symbol,name=row['name'],source=SOURCE,theme=themes[0][2] if themes else None,
                  peers_up=themes[0][0] if themes else 0,peers_covered=themes[0][1] if themes else 0,
                  gain_pct=round(gain,2), **m)
        if row['risk'] or row['breakdown'] or row['prior_day_turnover']<MIN_TURNOVER:
            item['status']='prior_risk_or_liquidity_recheck'
        elif gain>GAIN_CAP+1e-9:
            item['status']='continuation_review_only'
        else:
            item['status']='opening_research_only'
            watch.append(item)
        review.append(item)
    order=lambda x:(-x['peers_up'],-x['relative_volume'],-x['gain_pct'],x['symbol'])
    return dict(requested=len(rows),priced=len(metrics),
                volume_covered=sum(m['relative_volume'] is not None for m in metrics.values()),
                watch=sorted(watch,key=order),review=sorted(review,key=order),confirmed_buys=0,
                decision='research_only_no_broker_book' if metrics else 'no_complete_tape',as_of=at.isoformat())



def public_cutoff(frames, requested):
    """Align delayed public tape to one completed timestamp, not the wall clock."""
    closes = []
    cutoff=requested.replace(minute=requested.minute//5*5,second=0,microsecond=0)
    for frame in frames.values():
        if frame is None or frame.empty or not {'Close','Volume'} <= set(frame):
            continue
        idx = frame.index[frame.Close.notna() & frame.Volume.gt(0)]
        if idx.tz is None:
            continue
        now = idx.tz_convert(KST)
        relevant = now[(now.date == requested.date()) & (now<cutoff)]
        if len(relevant):
            closes.append(relevant.max()+timedelta(minutes=5))
    if not closes:
        return cutoff
    # Typical latest time avoids promoting a single very recent print to a portfolio-wide clock.
    seen=sorted(closes)[len(closes)//2]
    return seen if timedelta(0)<=cutoff-seen<=MAX_PUBLIC_LAG else cutoff


def broker_refresh(report, at, previous, limit, *, client=None, clock=None):
    """Bound the live shortlist; verify charts and books only against KIS."""
    from collections import Counter
    from concurrent.futures import ThreadPoolExecutor
    from exchange_calendars import get_calendar
    from execution_quotes import _minute_rows, read_domestic_book
    from kis_daily_prices import daily, new_client
    import requests

    def result(decision, *, watch=(), review=(), requested=0, priced=0, covered=0, counts=None):
        return dict(decision=decision, as_of=at.isoformat(), source='KIS',
                    watch=list(watch), review=list(review), requested=requested,
                    priced=priced, volume_covered=covered, book_status=counts or {}, confirmed_buys=0)

    clock=clock or (lambda: datetime.now(KST))
    if not timedelta(0)<=clock()-at<=timedelta(minutes=5):
        return result('kis_live_window_unavailable')
    try:
        client=client or new_client()
        leaders=client.get_body('/uapi/domestic-stock/v1/quotations/volume-rank','FHPST01710000',
            dict(FID_COND_MRKT_DIV_CODE='J', FID_COND_SCR_DIV_CODE='20171', FID_INPUT_ISCD='0000',
                 FID_DIV_CLS_CODE='1', FID_BLNG_CLS_CODE='3', FID_TRGT_CLS_CODE='111111111',
                 FID_TRGT_EXLS_CLS_CODE='0000000000', FID_INPUT_PRICE_1='', FID_INPUT_PRICE_2='',
                 FID_VOL_CNT='', FID_INPUT_DATE_1=''))
    except (RuntimeError, requests.RequestException, ValueError) as exc:
        return result('kis_credentials_or_rank_unavailable', counts={type(exc).__name__: 1})
    if not isinstance((leaders or {}).get('output'),list):
        return result('kis_rank_unavailable')

    universe=roster(report,previous,at,10_000)
    by_code={symbol[:6]:row for symbol,row in universe.items()}
    probes={}
    for row in leaders['output']:
        code=str(row.get('mksc_shrn_iscd') or '')
        move=number(row.get('prdy_ctrt'))
        if code in by_code and move is not None and move>=1.5:
            probes.setdefault(code,by_code[code])
        if len(probes)>=min(limit,8):
            break
    if not probes:
        return result('kis_no_ranked_candidate')

    sessions=get_calendar('XKRX').sessions_in_range(at.date()-timedelta(days=14),previous)
    samples=[s.date() for s in sessions[-5:]]
    end=at.replace(minute=at.minute//5*5,second=0,microsecond=0)
    first=max(end-timedelta(minutes=15),at.replace(hour=9,minute=0,second=0,microsecond=0))
    offsets=[first+timedelta(minutes=i) for i in range(int((end-first).total_seconds()/60))]
    chart_root='/uapi/domestic-stock/v1/quotations/'
    def read(code, when, historical):
        today_params=dict(FID_COND_MRKT_DIV_CODE='J',FID_INPUT_ISCD=code,
                          FID_INPUT_HOUR_1=end.strftime('%H%M%S'),FID_PW_DATA_INCU_YN='N')
        if historical:
            body=client.get_body(chart_root+'inquire-time-dailychartprice','FHKST03010230',
                dict(today_params,FID_INPUT_DATE_1=when.strftime('%Y%m%d'),FID_FAKE_TICK_INCU_YN=''))
        else:
            body=client.get_body(chart_root+'inquire-time-itemchartprice','FHKST03010200',
                                 dict(today_params,FID_ETC_CLS_CODE=''))
        translated=[datetime.combine(when,t.time(),tzinfo=KST) for t in offsets]
        minute=_minute_rows(body or {},KST)
        if not translated or any(t not in minute for t in translated):
            return None
        qty=sum(minute[t][0] for t in translated)
        return (qty,minute[translated[-1]][1]) if qty>0 else None

    def inspect(pair):
        code,row=pair
        try:
            hist=daily(row['symbol'],at.date()-timedelta(days=43),samples[-1],client)
            if len(hist)<20 or hist.index[-1].date()!=samples[-1]:
                return None
            reference=float(hist.Close.iloc[-1])
            liquidity=float((hist.Close*hist.Volume).iloc[-20:].mean())
            prior_turnover=float(reference*hist.Volume.iloc[-1])
            tape=read(code,at.date(),False)
            if not tape or not tape[1] or tape[1]<=0:
                return None
            bases=[read(code,day,True) for day in samples]
            vol=tape[0]/median([b[0] for b in bases]) if len(samples)==5 and all(bases) else None
            return dict(**{k:row[k] for k in ('symbol','name','themes','risk','breakdown')},
                        source=SOURCE, reference=reference, price=tape[1], relative_volume=vol,
                        prior_day_turnover=prior_turnover, turnover=liquidity,
                        observed_at=end.isoformat(), gain_pct=round((tape[1]/reference-1)*100,2))
        except (requests.RequestException,RuntimeError,ValueError,KeyError,IndexError,TypeError):
            return None

    with ThreadPoolExecutor(max_workers=3) as pool:
        measured=[row for row in pool.map(inspect,probes.items()) if row]
    watch,review=[],[]
    counts=Counter()
    for row in sorted(measured,key=lambda r:-(r['relative_volume'] or 0)):
        if row['gain_pct']<1.5:
            continue
        peers=[peer for peer in measured if peer is not row and set(row['themes']) & set(peer['themes'])]
        up=sum(peer['gain_pct']>=1 for peer in peers)
        relative=row['relative_volume']
        row['peers_up'],row['peers_covered']=up,len(peers)
        row['status']='opening_research_only'
        if row['risk'] or row['breakdown'] or min(row['turnover'],row['prior_day_turnover'])<MIN_TURNOVER:
            row['status']='prior_risk_or_liquidity_recheck'
        elif row['gain_pct']>GAIN_CAP:
            row['status']='continuation_review_only'
        elif relative is None or relative<(1.2 if up>=2 and up*2>=len(peers) else 2.5):
            row['status']='same_time_volume_unconfirmed'
        elif counts.total()>=4:
            row['status']='kis_book_not_sampled'
        else:
            try:
                book=read_domestic_book(client,row['symbol'],clock=clock)
                if book['ask']<=row['reference']*(1+GAIN_CAP/100) and book['bid']>row['reference']:
                    row['book_check']=dict(status='verified',at=book['event_time'],source='KIS')
                    counts['verified']+=1
                    watch.append(row)
                else:
                    row['status']='current_kis_price_outside_entry_review'
                    counts['outside_range']+=1
            except (requests.RequestException,RuntimeError,ValueError,KeyError,TypeError):
                row['status']='kis_book_unconfirmed'
                counts['unconfirmed']+=1
        review.append(row)
    return result('kis_research_only' if measured else 'kis_chart_unavailable',watch=watch,review=review,
                  requested=len(probes),priced=len(measured),
                  covered=sum(r['relative_volume'] is not None for r in measured),counts=dict(counts))


def refresh(report, at, previous, limit=UNIVERSE_LIMIT, downloader=None):
    import exchange_calendars
    cal=exchange_calendars.get_calendar('XKRX')
    at=at.astimezone(KST)
    session=at.date().isoformat()
    if (not cal.is_session(session) or not time(9,15)<=at.time()<time(15,25)
            or cal.previous_session(session).date().isoformat()!=previous
            or cal.session_open(session).tz_convert(KST).time()!=time(9)):
        return dict(decision='closed_or_stale_source',watch=[],review=[])
    if downloader is None:
        return broker_refresh(report,at,previous,limit)
    # Historical/test replay may inject a provider, but it is not an executable route.
    rows=roster(report,previous,at,limit)
    if not rows:
        return rank({}, {}, at,[])
    dates=[d.date() for d in cal.sessions_in_range(at.date()-timedelta(days=18),at.date())]
    raw=downloader(list(rows),start=dates[0].isoformat(),end=(at.date()+timedelta(days=1)).isoformat(),
                   interval='5m',auto_adjust=False,group_by='ticker',progress=False,threads=8,timeout=5)
    if raw is None or raw.empty:
        return rank(rows,{},at,dates)
    frames={s:(raw[s] if isinstance(raw.columns,pd.MultiIndex) and s in raw.columns.levels[0]
               else raw if len(rows)==1 and not isinstance(raw.columns,pd.MultiIndex) else None) for s in rows}
    effective=public_cutoff(frames,at)
    result=rank(rows,frames,effective,dates)
    result['requested_at']=at.isoformat()
    result['public_delay_mins']=round((at-effective).total_seconds()/60,1)
    return result



def handoff(path, session, at, existing, limit=LIVE_SLOTS, *, require_broker=False):
    """Never use the public feed for execution; hand off only fresh queue slots."""
    try:
        archived = json.loads(path.read_text(encoding='utf-8-sig'))
        checked = datetime.fromisoformat(archived['as_of'])
        if (checked.astimezone(KST).date().isoformat()!=session
                or not timedelta(0)<=at-checked<=MAX_PUBLIC_LAG):
            return {}
    except (OSError,ValueError,TypeError,KeyError,AttributeError):
        return {}
    rows = {}
    if require_broker and archived.get('source')!='KIS':
        return {}
    if archived.get('source')=='KIS' and at-checked>timedelta(minutes=16):
        return {}
    for row in archived.get('watch',[]):
        symbol = str(row.get('symbol') or '')
        if (row.get('source')!=SOURCE or row.get('status')!='opening_research_only'
                or not re.fullmatch(r'[0-9A-Z]{6}\.K[QS]',symbol)):
            continue
        if archived.get('source')=='KIS':
            check=row.get('book_check') or {}
            try:
                stamp=datetime.fromisoformat(check['at'])
                if (check.get('status')!='verified' or check.get('source')!='KIS' or
                        not checked-timedelta(seconds=10)<=stamp<=at or
                        at-stamp>timedelta(minutes=16)):
                    continue
            except (TypeError,ValueError,KeyError):
                continue
        elif at-checked>timedelta(minutes=10):
            live=row.get('live_crosscheck') or {}
            try:
                if (not 0<(live.get('gain') or 0)<=GAIN_CAP or
                        not timedelta(0)<=at-datetime.fromisoformat(live['live_at'])<=timedelta(minutes=16)):
                    continue
            except (ValueError,TypeError,KeyError):
                continue
        code = symbol[:6]
        if code not in existing:
            rows.setdefault(code,row)
        if len(rows)>=limit:
            break
    return rows


def store_result(path, result):
    tmp = path.with_suffix('.tmp')
    tmp.write_text(json.dumps(result,ensure_ascii=False,indent=2),encoding='utf-8')
    tmp.replace(path)


def scheduled_slots(at):
    base = at.astimezone(KST).replace(hour=9,minute=25,second=0,microsecond=0)
    for i in range(24):
        slot = base+timedelta(minutes=15*i)
        if slot.time()<=time(15,10):
            yield slot


def run_periodic(report, previous, output, limit):
    from exchange_calendars import get_calendar
    cal=get_calendar('XKRX')
    now=datetime.now(KST)
    today=now.date().isoformat()
    if not cal.is_session(today) or cal.previous_session(today).date().isoformat()!=previous:
        return
    for slot in scheduled_slots(now):
        # Wait briefly for the completed public bar, without shifting the decision clock.
        due=slot+timedelta(minutes=2)
        current=datetime.now(KST)
        if current>due+timedelta(minutes=5):
            continue
        if current<due:
            sleep((due-current).total_seconds())
        try:
            result=refresh(report,slot,previous,limit)
            store_result(output,result)
            print(json.dumps(dict(as_of=result.get('as_of'), requested=result.get('requested'),
                      priced=result.get('priced'), review=len(result.get('review',[]))),ensure_ascii=False),flush=True)
        except Exception as exc:
            print('KRX theme refresh unavailable: '+type(exc).__name__,flush=True)

def main():
    parser=argparse.ArgumentParser(description=__doc__)
    parser.add_argument('input',type=Path)
    parser.add_argument('--at',type=datetime.fromisoformat)
    parser.add_argument('--previous')
    parser.add_argument('--periodic',action='store_true')
    parser.add_argument('--out',type=Path,default=Path('kr-theme-refresh.json'))
    parser.add_argument('--limit',type=int,default=UNIVERSE_LIMIT)
    a=parser.parse_args()
    at=a.at or datetime.now(KST)
    if at.utcoffset() is None:
        parser.error('--at needs a timezone')
    from scanner import last_completed_session
    previous=a.previous or last_completed_session('KR',at).isoformat()
    report=json.loads(a.input.read_text(encoding='utf-8-sig'))
    if a.periodic:
        return run_periodic(report,previous,a.out,a.limit)
    result=refresh(report,at,previous,a.limit)
    store_result(a.out,result)
    print(json.dumps({**result,'watch':result['watch'][:10],'review':result['review'][:10]},ensure_ascii=False))


if __name__=='__main__':
    main()
