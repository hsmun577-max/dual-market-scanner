from datetime import date,datetime,timedelta
from pathlib import Path

import pandas as pd

from kr_theme_refresh import KST, rank, tape_metrics, handoff, store_result, scheduled_slots
from kis_intraday import CLINICAL_FAILURE_HEADLINE

AT=datetime(2026,12,9,9,25,tzinfo=KST)
HISTORY=[date(2026,12,d) for d in (1,2,3,4,7,8)]


def ticker(price, qty, *, history=HISTORY):
    idx=[]; rows=[]
    for day in [*history,AT.date()]:
        for i in range(5):
            idx.append(datetime(day.year,day.month,day.day,9,0,tzinfo=KST)+timedelta(minutes=5*i))
            rows.append((price,qty if day==AT.date() else 100,price))
    idx.append(AT+timedelta(minutes=5))
    rows.append((13000,999999,10000))
    return pd.DataFrame(rows,index=idx,columns=['Close','Volume','Low'])


def row(name, **extra):
    return dict(name=name,close=10000,themes=('로봇',),risk=None,breakdown=False,
                prior_day_turnover=8e9,**extra)


def test_cohort_and_handoff_preserve_hard_risk_and_cap(tmp_path):
    names=['123450.KS','123451.KQ','123452.KS','123453.KQ','123454.KQ']
    membership={n:row(n) for n in names}
    membership[names[3]]['breakdown']=True
    frames={n:ticker(10500+i*200,160) for i,n in enumerate(names)}
    frames[names[-1]]=ticker(11200,200)
    result=rank(membership,frames,AT,HISTORY)
    by_name={x['symbol']:x for x in result['review']}
    assert by_name[names[-1]]['status']=='continuation_review_only'
    assert by_name[names[3]]['status']=='prior_risk_or_liquidity_recheck'
    assert by_name[names[0]]['peers_up']==4
    assert result['confirmed_buys']==0
    p=tmp_path/'refresh.json';store_result(p,result)
    assert len(handoff(p,'2026-12-09',AT+timedelta(minutes=3),[]))==2
    assert not handoff(p,'2026-12-09',AT+timedelta(minutes=18),[])
    assert not handoff(p,'2026-12-08',AT+timedelta(minutes=3),[])


def test_time_cutoff_and_same_clock_history():
    m=tape_metrics(ticker(10500,160),AT,HISTORY)
    assert m['price']==10500 and m['relative_volume']==1.6
    assert tape_metrics(ticker(10500,160).drop(AT-timedelta(minutes=10)), AT,HISTORY) is None
    assert tape_metrics(ticker(10500,160,history=HISTORY[:2]),AT,HISTORY)['relative_volume'] is None
    slots=list(scheduled_slots(AT))
    assert all(b-a==timedelta(minutes=15) for a,b in zip(slots, slots[1:]))


def test_adverse_clinical_headline_is_risk_not_positive():
    assert CLINICAL_FAILURE_HEADLINE.search('코오롱티슈진 임상 3상 1차 평가변수 달성 실패')
    assert CLINICAL_FAILURE_HEADLINE.search('Phase 3 clinical trial failed to meet the primary endpoint')
    assert not CLINICAL_FAILURE_HEADLINE.search('코오롱티슈진 임상 3상 결과 발표 예정')


def test_delayed_public_bars_need_fresh_cross_check_before_handoff(tmp_path):
    from kr_theme_refresh import public_cutoff
    public_frame = ticker(10500,160)
    requested = AT+timedelta(minutes=20)
    trimmed = public_frame[public_frame.index<AT]
    assert public_cutoff({'x':trimmed},requested)==AT
    p=tmp_path/'refresh.json'
    base=dict(symbol='123450.KS',source='intraday_theme_refresh',status='opening_research_only')
    store_result(p,dict(as_of=AT.isoformat(),watch=[base]))
    assert not handoff(p,'2026-12-09',requested,[])
    base['live_crosscheck']=dict(gain=5.,price=10500,live_at=requested.isoformat())
    store_result(p,dict(as_of=AT.isoformat(),watch=[base]))
    assert list(handoff(p,'2026-12-09',requested,[]))==['123450']
