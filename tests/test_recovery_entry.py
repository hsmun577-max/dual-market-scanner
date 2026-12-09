from datetime import datetime,timedelta,timezone
from copy import deepcopy
import json

import recovery_entry as early
from prebreak_watch import starter_plan


AT = datetime(2026, 12, 9, 0, 25, tzinfo=timezone.utc)
PRIOR = "2026-12-08"


def row(code="123456", day=PRIOR):
    return dict(symbol=code+".KS",market="KR",name="일반 제조업",
                indicators=dict(data_date=day, price=10000,low=9740,ma5=10050,ma20=10800,ma60=11400,
                                average_turnover_20d=8_000_000_000, relative_strength=.09,return_5d=-.03,
                                volume_ratio=.5))


def tape_and_book():
    bars = {i:dict(open=o,high=h,low=l,close=c,volume=v,trade_value=v*float((l+c)/2))
            for i,(o,h,l,c,v) in enumerate([
                (9920,10000,9800,9880,200),(9880,9950,9810,9940,130),
                (9940,10150,9920,10120,260),(10120,10120,10050,10070,95),
                (10070,10190,10060,10160,125)])}
    return bars,dict(ask=10160,bid=10155,event_time=(AT-timedelta(seconds=1)).isoformat())


def test_quiet_day_can_watch_but_never_pass_without_verified_live_demand():
    setup=early.candidate(row(),PRIOR)
    assert setup and setup["pivot"]==10800
    bars,quote=tape_and_book()
    assert early.assess(setup,bars,quote,AT,None,spread_limit=.5,quote_age_limit=10)[1] is None
    assert early.assess(setup,bars,quote,AT,120,spread_limit=.5,quote_age_limit=10)[0]=="early_recovery_weak_demand"
    status,plan=early.assess(setup,bars,quote,AT,100,spread_limit=.5,quote_age_limit=10)
    assert status=="shadow_only" and plan["volume_ratio"]==2.6 and plan["reward_risk"]>=2
    assert starter_plan(plan,quote,bars,10850) is None
    ticket=starter_plan(plan,quote,bars,10850,stop_slots=(3,4))
    assert ticket and ticket["shares"]>0
    broken=deepcopy(bars);broken[3]["low"]=9800
    assert starter_plan(plan,quote,broken,10850,stop_slots=(3,4)) is None


def test_stale_book_and_resistance_break_cannot_use_early_recovery():
    setup=early.candidate(row(),PRIOR)
    bars,quote=tape_and_book()
    stale=dict(quote,event_time=(AT-timedelta(seconds=11)).isoformat())
    assert early.assess(setup,bars,stale,AT,100,spread_limit=.5,quote_age_limit=10)[1] is None
    bars[2]["high"]=10800
    assert early.assess(setup,bars,quote,AT,100,spread_limit=.5,quote_age_limit=10)[1] is None


def test_no_pinned_ticker_no_extra_slot_when_full(tmp_path):
    p=tmp_path/"arbitrary.json"
    p.write_text(json.dumps({"results":[row("987654"),row("456789"),row("234567","2026-12-07")]}))
    assert set(early.select(p,PRIOR,["987654"],capacity=1))=={"987654"}
    assert set(early.select(p,PRIOR,["987654"],capacity=2))=={"987654","456789"}
    illiquid=row();illiquid["indicators"]["average_turnover_20d"]=3_999_999_999
    assert early.candidate(illiquid,PRIOR) is None


def test_current_turnover_rank_prioritizes_only_a_fresh_recovery(tmp_path):
    p=tmp_path/"scan.json"
    p.write_text(json.dumps({"results":[row("111111"),row("222222"),row("333333")]}))
    tape=[dict(symbol="333333",data_date="2026-12-09",intraday=True,return_pct=2,turnover=5e9),
          dict(symbol="222222",data_date=PRIOR,intraday=True,return_pct=7,turnover=9e9)]
    assert list(early.select(p,PRIOR,[],capacity=1,live_rank=tape,current_session="2026-12-09"))==["333333"]
