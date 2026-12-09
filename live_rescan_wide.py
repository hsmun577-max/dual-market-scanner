"""One requested scanner alert; read-only KIS data, no order endpoints."""
from collections import Counter
from concurrent.futures import ThreadPoolExecutor
from datetime import datetime, timedelta, time
from pathlib import Path
import http.client
import json
import os

import asset_regime
import exchange_calendars as xc
import kis_intraday as k
import rest_fallback as rest
from candidate_selection import liquidity_rejection_reason
from industry_flow import Client
from supply_flow import number

DAY = '2026-12-09'
CHART = '/uapi/domestic-stock/v1/quotations/inquire-time-itemchartprice'
BBO = '/uapi/domestic-stock/v1/quotations/inquire-asking-price-exp-ccn'


def now():
    return datetime.now(k.KST)


def minute(v):
    return datetime.combine(now().date(), time.fromisoformat(
        f'{v[:2]}:{v[2:4]}:{v[4:6]}'), k.KST)


def read_bars(client, symbol, start, end):
    raw = rest._get(client, CHART, 'FHKST03010200', dict(
        FID_COND_MRKT_DIV_CODE='J', FID_ETC_CLS_CODE='', FID_INPUT_ISCD=symbol,
        FID_INPUT_HOUR_1=end.strftime('%H%M%S'), FID_PW_DATA_INCU_YN='N'))
    rows = {}
    for r in raw.get('output2') or []:
        clock = str(r.get('stck_cntg_hour') or '')
        if r.get('stck_bsop_date') != start.strftime('%Y%m%d') or len(clock) != 6:
            continue
        at = minute(clock).replace(second=0)
        if start-timedelta(minutes=1) <= at < end:
            rows.setdefault(at, r)
    bars = {}
    for i in range(25):
        at = start + timedelta(minutes=i)
        r, prev = rows.get(at), rows.get(at-timedelta(minutes=1))
        if r is None or prev is None:
            return {}, 'missing_pullback_bars'
        o,h,l,c,v,cumulative,last_cumulative = [
            number(r.get(key)) for key in ('stck_oprc','stck_hgpr','stck_lwpr','stck_prpr',
                                          'cntg_vol','acml_tr_pbmn')] + [number(prev.get('acml_tr_pbmn'))]
        if None in (o,h,l,c,v,cumulative,last_cumulative) or v < 0 or not (0 < l <= min(o,c) <= max(o,c) <= h):
            return {}, 'vwap_unverified'
        actual_value = cumulative-last_cumulative
        # A valid delta must match this exact minute's volume times a price inside its OHLC.
        # Never substitute last-price × volume for the exchange trade amount.
        if not l*v <= actual_value <= h*v:
            return {}, 'vwap_unverified'
        idx = i//5
        b = bars.setdefault(idx,dict(open=o,high=h,low=l,close=c,volume=0,trade_value=0))
        b.update(high=max(b['high'],h),low=min(b['low'],l),close=c,
                 volume=b['volume']+v,trade_value=b['trade_value']+actual_value)
    return bars, None


def read_quote(client, symbol):
    q = (rest._get(client, BBO, 'FHKST01010200', dict(
        FID_COND_MRKT_DIV_CODE='J', FID_INPUT_ISCD=symbol)).get('output1') or {})
    clock = str(q.get('aspr_acpt_hour') or '')
    ask,bid = number(q.get('askp1')),number(q.get('bidp1'))
    if len(clock)!=6 or not ask or not bid or not 0<bid<=ask:
        return None
    stamp=minute(clock)
    return dict(ask=ask,bid=bid,spread_pct=(ask-bid)*200/(ask+bid),
                event_time=stamp.isoformat(),source='KIS KRX official BBO')


def collect_prefilter(client, symbol, start, end, history):
    try:
        b,reason=read_bars(client,symbol,start,end)
        if reason:
            return symbol,b,None,reason
        q=read_quote(client,symbol)
        baseline=history.get(symbol)
        for verify in (k.evaluate_first_pullback,k.evaluate_resistance_hold):
            status, met, _limit = verify(b,q,now(),baseline)
            if met:
                return symbol,b,q,('technical_pass' if baseline else 'historical_volume_unverified')
        primary = k.evaluate_first_pullback(b,q,now(),baseline)[0]
        return symbol,b,q,primary
    except Exception as exc:
        print(f'{symbol} quote data unavailable: {type(exc).__name__}',flush=True)
        return symbol,{},None,'quote_provider_unavailable'


def telegram(text):
    conn=http.client.HTTPSConnection('api.telegram.org',timeout=12)
    conn.request('POST','/bot'+os.environ['TELEGRAM_BOT_TOKEN']+'/sendMessage',
                 json.dumps(dict(chat_id=os.environ['TELEGRAM_CHAT_ID'],text=text,
                                 disable_web_page_preview=True)).encode(),
                 {'Content-Type':'application/json'})
    resp=conn.getresponse()
    reply=json.loads(resp.read())
    return resp.status==200 and reply.get('ok') is True


def main():
    k.isolate_yfinance_cache()
    at=now()
    if at.date().isoformat()!=DAY or not time(13,30)<at.time()<time(15,23):
        raise SystemExit('Requested regular-session scan is outside its valid window')
    cal=xc.get_calendar('XKRX')
    prev=cal.previous_session(DAY).date()
    report=json.loads(Path('opening-scan/latest.json').read_text())
    names={r['symbol'][:6]:(r['symbol'],r.get('name') or r['symbol'][:6])
           for r in report['results'] if r.get('market')=='KR' and r['symbol'].endswith(('.KS','.KQ'))}
    client=Client()
    watch={}
    def read_rank(index):
        ranks = client.get_body('/uapi/domestic-stock/v1/quotations/volume-rank',
                    'FHPST01710000', dict(FID_COND_MRKT_DIV_CODE='J',
                    FID_COND_SCR_DIV_CODE='20171', FID_INPUT_ISCD=index, FID_DIV_CLS_CODE='1',
                    FID_BLNG_CLS_CODE='3', FID_TRGT_CLS_CODE='111111111',
                    FID_TRGT_EXLS_CLS_CODE='0000000000', FID_INPUT_PRICE_1='',
                    FID_INPUT_PRICE_2='', FID_VOL_CNT='', FID_INPUT_DATE_1=''))
        return (ranks or {}).get('output') or []

    pages={label:read_rank(index) for label,index in [('KS','0001'),('KQ','1001')]}
    raw_ranks = list({r.get('mksc_shrn_iscd'):r for page in pages.values() for r in page}.values())
    if not raw_ranks:
        raise SystemExit('Authenticated KIS ranks unavailable; no alert sent')
    excluded = {'114800','252670','263860','012330','0035S0','158430','064400','251340','950160','004310'}
    lists={}
    for venue,page in pages.items():
        fresh=[r for r in page if r.get('mksc_shrn_iscd') in names
               and names[r['mksc_shrn_iscd']][0].endswith('.'+venue)
               and r['mksc_shrn_iscd'] not in excluded]
        lists[venue]=list(k.select_intraday_leaders(fresh,limit=30))
        watch.update(k.theme_watch.rank_continuation_watch(fresh,fund_name=k.FUND_NAME,
                         listings={c:t for c,(t,_n) in names.items()},exclude=excluded))
    leaders={c:names[c][1] for codes in lists.values() for c in codes}
    over=list(watch)
    from itertools import zip_longest
    interleaved=[c for pair in zip_longest(*lists.values()) for c in pair if c]
    symbols=list(dict.fromkeys([*interleaved[:16],*over,*interleaved]))[:18]
    for code in symbols:
        s,name=names.get(code,(code+'.KS',leaders.get(code) or watch.get(code,{}).get('name') or code))
        k.KR_SYMBOL_NAMES[s]=name
        if s.endswith('.KQ'): k.KR_SYMBOL_NAMES[code+'.KQ']=name
    print(f'KIS_DAILY_RESCAN_START {at.isoformat()} cap={k.surge_continuation.GAIN_CAP} ranked={len(leaders)} over={len(over)} selected={len(symbols)}',flush=True)
    history_data=k.volume_history(symbols,False) if symbols else None
    rank_at=now()
    # All 25 source minutes must be complete; avoid the REST response's live first row.
    end=rank_at.replace(minute=(rank_at.minute//5)*5,second=0,microsecond=0)
    start=end-timedelta(minutes=25)
    bases=k.volume_baselines(history_data,symbols,False,start)
    with ThreadPoolExecutor(max_workers=4) as pool:
        rows=list(pool.map(lambda c:collect_prefilter(client,c,start,end,bases),symbols))
    statuses={c:s for c,_b,_q,s in rows}
    tech=[c for c,_b,_q,s in rows if s=='technical_pass']
    context={}
    candidates=[]
    if tech:
        checked=now()
        try:
            records=json.loads(os.getenv('SIGNAL_CONTEXT_JSON') or '[]')
            if not isinstance(records,list):
                records=[]
        except ValueError:
            records=[]
        records.extend(k.market_evidence('KRX',prev,checked))
        records.extend(k.research_evidence('KRX',tech,checked))
        context,risks=k.company_context('KRX',tech,checked)
        records.extend(risks)
        records.extend(k.confirmed_contract_events(context,'KRX',now()))
        records.extend(k.scheduled_event_evidence('KRX',now(),now()))
        market=k.sector_flow_snapshot('KR',now())
        macro=asset_regime.cached_block(now())
        resistance=k.prior_resistance(tech,prev,False)
        for code,b,q,s in rows:
            if s!='technical_pass':
                continue
            c=context.get(code,{})
            c['strategy_market_context']=macro
            if not c or c.get('filing_status')!='checked':
                statuses[code]='company_filing_unverified'
                continue
            ins=k.intraday_instrument(code,False,c)
            if liquidity_rejection_reason(dict(ins,indicators=c.get('price_indicators') or {}),'KR'):
                statuses[code]='continuation_liquidity'
                continue
            if now()-end>timedelta(minutes=5):
                statuses[code]='observation_window_expired'
                continue
            q=read_quote(client,code)
            stamp=now()
            status,pick=k.evaluate_candidate(b,q,stamp,'KRX',code,records,False,
                            company=c,sectors=market,prior_highs=resistance.get(code,()),
                            volume_baseline=bases.get(code),enforce_gain_cap=True,
                            require_pullback=True,allow_resistance_hold=True,
                            continuation_watch=watch.get(code,{}).get('source')=='rank_continuation')
            statuses[code]=status
            if status=='buy_signal' and pick:
                candidates.append((stamp,pick))
    checked=now()
    ready=[p for stamp,p in candidates if 0 <= (checked-stamp).total_seconds()<=25
           and (checked-end)<=timedelta(minutes=5)]
    for _stamp,p in candidates:
        if p not in ready:
            statuses[p[0]]='observation_window_expired'
    counts=dict(Counter(statuses.values()))
    labels={**k.NO_SIGNAL_REASONS,'quote_provider_unavailable':'시세 조회 오류',
            'company_filing_unverified':'기업 공시 미확인','observation_window_expired':'판정 유효시간 경과'}
    summary=dict(source_rank_rows=len(raw_ranks),market_pages={v:len(p) for v,p in pages.items()},checked_at=checked.isoformat(),bar_from=start.isoformat(),bar_to=end.isoformat(),
                 gain_cap=k.surge_continuation.GAIN_CAP,regular_ranked=len(leaders),
                 continuation_ranked=len(over),scanned=len(symbols),bars_with_value=sum(bool(b) for _,b,_,_ in rows),
                 quotes_seen=sum(bool(q) for _,_,q,_ in rows),same_slot_baseline=len(bases),technical_pass=tech,
                 actionable=len(ready),status=statuses,counts=counts,sent=False)
    Path('requested-scan-result.json').write_text(json.dumps(summary,ensure_ascii=False,indent=2))
    headline=f'📌 12월 9일 국내장 재스캔 · {checked:%H:%M} 한국'
    coverage=(f'거래대금 순위 {len(raw_ranks)}개 중 {len(symbols)}종목 검토 · {start:%H:%M}~{end:%H:%M} 체결봉\n'
              f'동시간 거래량 자료 {len(bases)}/{len(symbols)}종목 · 일반 검토 +{k.surge_continuation.GAIN_CAP}%까지')
    if ready:
        text=headline+'\n\n'+k.brief_intraday_message('KRX',ready,checked,context,counts)+'\n\n'+coverage
    else:
        reasons=' · '.join(f'{labels.get(s,"기타 조건 미충족")} {n}종목'
                           for s,n in sorted(counts.items(),key=lambda x:(-x[1],x[0]))[:3])
        text=headline+'\n\n확정 매수 0건\n'+coverage+('\n'+reasons if reasons else '\n판정할 감시 종목 없음')
    if not time(9)<now().time()<time(15,30):
        raise SystemExit('No live alert outside the regular market')
    if ready:
        try:
            summary['sent']=telegram(text)
        except Exception:
            summary['delivery_uncertain']=True
    Path('requested-scan-result.json').write_text(json.dumps(summary,ensure_ascii=False,indent=2))
    print('KIS_DAILY_RESCAN_RESULT='+json.dumps(summary,ensure_ascii=False),flush=True)
    if summary['sent'] and ready:
        from exit_watch import save_intraday_watch
        save_intraday_watch('KRX',checked,ready[:5],context)


if __name__=='__main__':
    main()
