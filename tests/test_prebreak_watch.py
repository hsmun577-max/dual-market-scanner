from datetime import datetime, timedelta
from zoneinfo import ZoneInfo

import pandas as pd

from prebreak_watch import assess, completed_hour, daily_structure, lines, net_reward_risk
from scanner import domestic_observation_lines

KST = ZoneInfo("Asia/Seoul")
AT = datetime(2026,12,9,10,25,tzinfo=KST)
SETUP = dict(kind="compression", support=9700,local_trigger=9800,pivot=10350,base_range=.03)


def test_daily_only_watch_carries_levels_without_buy():
    base = [(9750,9850,9600,9730,80), (9730,9820,9650,9760,130),
            (9760,9820,9720,9770,150),(9770,9830,9730,9760,60),
            (9760,9840,9750,9810,130)]
    earlier = [(10000,10350,9100,9800,100)] * 15
    setup = daily_structure(earlier + base)
    assert setup and setup["pivot"] == 10350 and setup["local_trigger"] == 9840
    assert daily_structure(earlier + [*base[:-1],(9760,10400,9750,9810,130)]) is None
    report = dict(results=[dict(symbol="018260.KS",market="KR",name="삼성SDS", indicators=dict(
        data_date="2026-12-08", price=9810, market_lag_sessions=0, relative_strength=.025,
        average_turnover_20d=4e9, prebreak_watch=setup))], buy_evaluation_by_market={
            "KR":{"previous_session":"2026-12-08"}})
    assert "매수 아님" in "".join(domestic_observation_lines(report))
    assert "삼성SDS" in "".join(lines(report,"2026-12-08"))
    assert not lines(report,"2026-12-09")
    report["results"][0]["indicators"]["market_lag_sessions"] = 1
    assert not lines(report,"2026-12-08")


def test_same_hour_uses_complete_market_aligned_windows():
    start = AT.replace(hour=9,minute=0)
    days = [start-timedelta(days=i) for i in (7,6,5,0)]
    clocks = [day+timedelta(minutes=5*i) for day in days for i in range(12)]
    frame = pd.DataFrame(dict(Open=9850,High=9900,Low=9820,Close=9880,
                              Volume=[100]*36+[190]*12),index=clocks)
    hour = completed_hour(frame,start,AT)
    assert hour["close"] == 9880 and hour["volume_ratio"] == 1.9
    assert completed_hour(frame.iloc[:-1],start,AT) is None
    assert completed_hour(frame,start,start+timedelta(minutes=59)) is None
    assert completed_hour(frame.drop(clocks[0]),start,AT) is None


def test_shadow_respects_quote_volume_and_resistance():
    hour=dict(open=9810,low=9770,high=9990,close=9840,volume_ratio=2,end=AT.replace(minute=0).isoformat())
    quote=dict(bid=9830,ask=9840,event_time=AT.isoformat())
    options=dict(relative_ok=True,catalyst=True,context_ok=True)
    status, plan=assess(SETUP,hour,quote,AT,9680,**options)
    assert status == "shadow_only" and plan["entry"] == 9840
    assert assess(SETUP,dict(hour,volume_ratio=.5),quote,AT,9680,**options)[0] == "weak_same_hour_volume"
    assert assess(SETUP,hour,quote,AT,8800,**options)[0] == "price_not_in_prebreak_window"
    assert assess(SETUP,hour,quote,AT,9680,**dict(options,catalyst=False))[0] == "context_unverified"
    assert assess(SETUP,hour,quote,AT,9680,**dict(options,relative_ok=False))[0] == "context_unverified"
    assert assess(dict(SETUP,pivot=10000),hour,quote,AT,9680,**options)[0] == "insufficient_reward_to_first_resistance"
    assert assess(SETUP,dict(hour,high=10351),quote,AT,9680,**options)[0] == "no_prebreak_reclaim"
    assert assess(SETUP,hour,dict(quote,event_time=(AT-timedelta(seconds=31)).isoformat()),AT,9680,**options)[0] == "unusable_quote"
    assert assess(SETUP,hour,dict(quote,ask=9890),AT,9680,**options)[0] == "unusable_quote"
    assert net_reward_risk(9900,9700,10300,.003) < 2


def test_zero_open_volume_compares_exact_same_55_minutes_without_filling():
    start=AT.replace(hour=9,minute=0)
    days=[start-timedelta(days=i) for i in (7,6,5,0)]
    clocks=[day+timedelta(minutes=5*i) for day in days for i in range(12)]
    frame=pd.DataFrame(dict(Open=9800,High=9900,Low=9770,Close=9880,
                            Volume=([500]+[100]*11)*3+[0]+[200]*11),index=clocks)
    hour=completed_hour(frame,start,AT)
    assert hour["volume_ratio"]==2 and hour["volume_minutes"]==55
    frame.loc[clocks[-1],"Volume"]=0
    assert completed_hour(frame,start,AT) is None


def test_standalone_demand_does_not_need_positive_news_or_filing_event():
    hour=dict(open=9820,low=9770,high=9880,close=9860,volume_ratio=2.6,end=AT.replace(minute=0).isoformat())
    quote=dict(bid=9840,ask=9850,event_time=AT.isoformat())
    kwargs=dict(relative_ok=True,technical_ok=True,context_ok=True)
    status,plan=assess(SETUP,hour,quote,AT,9680,**kwargs)
    assert status=="shadow_only" and plan["evidence"]=="standalone_demand"
    assert assess(SETUP,dict(hour,volume_ratio=2.4),quote,AT,9680,**kwargs)[0]=="standalone_demand_unconfirmed"
    assert assess(SETUP,hour,quote,AT,9680,**dict(kwargs,context_ok=False))[1] is None


def test_missing_hour_only_is_retried_after_publish_window(monkeypatch):
    import prebreak_watch as m
    start=AT.replace(hour=9,minute=0)
    clock=[start+timedelta(hours=1)]
    state={"ready":{"volume":10},"late":None}
    times=[]
    def now(): return clock[0]
    def wait(seconds): clock[0]+=timedelta(seconds=seconds)
    def fetch(codes):
        assert codes==["late"]
        times.append(now().minute)
        return {} if len(times)==1 else {"L":"fresh"}
    monkeypatch.setattr(m,"completed_hour",lambda *args: {"source":"verified"})
    m.hour_recovery(fetch,{"ready":"R","late":"L"},start,AT,state,now=now,wait=wait)
    assert times==[2,10]
    assert state=={"ready":{"volume":10},"late":{"source":"verified"}}


def test_recent_ranked_kosdaq_symbol_uses_own_venue(tmp_path):
    import json
    from kis_intraday import domestic_leader_listing
    report=tmp_path/"prior.json"
    report.write_text(json.dumps({"results":[
        {"market":"KR","symbol":"211270.KQ","indicators":{"data_date":"2026-12-08"}},
        {"market":"KR","symbol":"466100.KQ","indicators":{"data_date":"2026-12-07"}}
    ]}))
    assert domestic_leader_listing({"211270":"AP","466100":"Clobot"},"2026-12-08",report)=={"211270":"211270.KQ"}
