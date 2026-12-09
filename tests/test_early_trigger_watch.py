from datetime import date
import json

from kis_intraday import OBSERVATION_ONLY_SOURCES
import trigger_watch as w


def stock(code,name,day='2026-12-03',**v):
    return dict(market='KR',symbol=code+'.KS',name=name,selection_filter='unconfirmed_uptrend',
                indicators=dict(data_date=day,**v))


def test_real_early_setups_are_watch_only_and_merge(tmp_path):
    a = stock('244920','에이플러스에셋',price=14490,high=14800,prior_52w_high=14990,volume_ratio=1.1632,
              return_5d=.1285,average_turnover_20d=448294870.5,breakout=True,obv_rising=True)
    c = stock('047050','포스코인터내셔널',price=50800,high=51300,ma20=48340,ma60=52564,
              average_turnover_20d=15767032705,return_5d=.0913,volume_ratio=.7606,
              compression=True,obv_rising=True)
    issuers = [dict(cd='047050',id=i,bnm=name,wdt='20261130',tit='발간 메모')
               for i,name in enumerate(['하나증권','신한투자증권','미래에셋증권'],1)]
    r = {'results': [a,c], 'trigger_broker_research': {'047050': issuers}, 'preopen_session':'2026-12-04'}
    assert w.select(r,'2026-12-03',date(2026,12,4))['244920']['lanes'] == ['near_high']
    assert w.select(r,'2026-12-03',date(2026,12,4))['047050']['lanes'] == ['research_setup','research']
    assert sum('포스코인터내셔널' in line for line in w.lines(r,'2026-12-03')) == 1
    p=tmp_path/'latest.json';p.write_text(json.dumps(r),encoding='utf-8')
    leads = w.opening_leads(p,'2026-12-03',date(2026,12,4))
    assert set(leads) == {'244920','047050'}
    assert all(x['source'] in OBSERVATION_ONLY_SOURCES for x in leads.values())
    assert leads['244920']['symbol'] == '244920.KS'
    assert not w.opening_leads(p,'2026-12-04',date(2026,12,7))
    assert '244920' not in w.opening_leads(p,'2026-12-03',date(2026,12,4),['244920'])
    a['indicators']['volume_ratio'] = .5
    assert '244920' not in w.select(r,'2026-12-03',date(2026,12,4))


def test_selloff_requires_a_completed_selloff_not_hindsight():
    a = stock('457190','이수스페셜티케미컬','2026-12-04',price=75100,high=82800,open=82000,
              return_1d=-.0841,ma20=75955,ma60=74558,volume_ratio=1.6511,relative_strength=.1515,
              average_turnover_20d=23394318695)
    report = {'results':[a]}
    assert not w.select(report,'2026-12-03',date(2026,12,4))
    tag = w.select(report,'2026-12-04',date(2026,12,7))['457190']['tags'][0]
    assert '회복 대기' in tag and '82,800원' in tag
    a['indicators']['ma60'] = 80000
    assert not w.select(report,'2026-12-04',date(2026,12,7))


def test_broker_reserve_keeps_quiet_but_liquid_stocks():
    ordinary = stock('999001','당일 거래',price=10,volume=1000,average_turnover_20d=100)
    quiet = stock('999002','평소 거래',price=10,volume=1,average_turnover_20d=5e9)
    other = stock('999003','다른 종목',price=10,volume=10,average_turnover_20d=4e9)
    assert w.broker_shortlist([ordinary,quiet,other],'2026-12-03',{'KS':1},{'KS':1}) == ['999001','999002']
