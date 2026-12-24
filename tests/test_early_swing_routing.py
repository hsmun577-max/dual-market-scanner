from datetime import date, datetime
from unittest.mock import patch

import pandas as pd
import swing_entry as swing
from kis_intraday import recover_kr_company_history
from test_swing_entry import AT, DAY, COMPANY, VALUES, bars


def test_pilot_book_request_reaches_the_same_low_volume_path_as_final_assessment():
    co = dict(COMPANY, quote_type="EQUITY",
              price_indicators=dict(VALUES, swing_base={"kind":"compression","pivot":10800}))
    codes = ["A", "B", "C", "D", "E"]
    pool = {s:dict(catalyst=False, setup={"kind":"compression"}, rebound=False) for s in codes}
    companies = {s:co for s in codes}
    tape = {s:bars(scale=1) for s in codes}
    baseline = dict.fromkeys(codes,100)
    baseline["E"] = 230  # 1.304x: in rotation pilot but below the old 1.8x request gate
    instruments = {s:dict(symbol=s,company_analysis=co) for s in codes}
    old, refused = swing.book_request_candidates(codes,pool,companies,tape,baseline,instruments,
                                                   "NXT",DAY,volume_pilot=False)
    assert "E" not in old and refused["E"] == "below_applicable_request_volume"
    new, audit = swing.book_request_candidates(codes,pool,companies,tape,baseline,instruments,
                                                 "NXT",DAY,volume_pilot=True)
    assert len(new) == 4 and "E" in new and audit["E"] == "requested"
    # Fetching a book is not a signal: without the actual book the strategy still cannot buy.
    result = swing.assess("E",instruments["E"],co,[10800],tape["E"],None,baseline["E"],AT,DAY,"NXT",
                          supported=True,peer={"theme":"전력"},volume_pilot=True)
    assert result["paths"]["rotation"]["volume"] and not result["gates"]["book"]
    assert "plan" not in result["paths"]["rotation"]


def test_rebound_pilot_routes_at_1_1_but_not_for_unverified_instrument():
    co = dict(COMPANY,quote_type="EQUITY")
    pool = {"R":dict(catalyst=False,setup={},rebound=True)}
    tape = {"R":bars()}
    base = {"R":265}  # 1.132x
    rows = {"R":co}
    inst = {"R":dict(symbol="R", company_analysis=co)}
    chosen,_ = swing.book_request_candidates(["R"],pool,rows,tape,base,inst,"NXT",DAY,volume_pilot=True)
    assert chosen == ["R"]
    inst["R"]["asset_type"]="etf"
    chosen,_ = swing.book_request_candidates(["R"],pool,rows,tape,base,inst,"NXT",DAY,volume_pilot=True)
    assert chosen == []


def test_distinct_quiet_and_transition_routes_get_slots_and_rotate_without_changing_cap():
    old=[f"OLD{i}" for i in range(18)]
    high = {f"H{i}":dict(catalyst=False,setup={"kind":"compression"},turnover=100e9+i) for i in range(9)}
    pool = dict(high, Q=dict(catalyst=False,setup={"kind":"compression"},quiet=True,rising=True,turnover=6e9,relative_strength=.2),
                Q2=dict(catalyst=False,setup={"kind":"compression"},quiet=True,rising=True,turnover=5e9,relative_strength=.1),
                T=dict(catalyst=False,setup={},transition=True,turnover=5e9),
                X=dict(catalyst=True,setup={},extended=True,turnover=500e9))
    selected,added=swing.reserve_candidates(pool,old,protected=old[:12],wave=0)
    assert len(selected)==18 and set(old[:12])<=set(selected)
    assert "Q" in added and "T" in added and "X" not in added
    _,later=swing.reserve_candidates(pool,old,protected=old[:12],wave=1)
    assert "Q2" in later and "T" in later
    audit=swing.discovery_audit(pool,selected)
    assert audit["Q"]["status"]=="assigned"
    assert audit["Q2"]["status"]=="not_assigned"
    assert "quiet_compression" in audit["Q2"]["routes"]
    assert "X" not in audit


def frame(end):
    days=pd.bdate_range(end=end,periods=70)
    return pd.DataFrame(dict(Open=100,High=102,Low=98,Close=101,Volume=1000),index=days)


def test_intraday_repairs_stale_empty_and_missing_batch_frames_with_kis():
    previous=date(2026,12,23)
    fresh=frame(previous)
    old=frame(date(2026,12,22))
    tickers=["000001.KS","000002.KS","000003.KQ","000004.KQ","^KS11"]
    original=dict(zip(tickers,[fresh,old,pd.DataFrame(),None,old]))
    restored={s:fresh for s in tickers[1:4]}
    with patch("kis_daily_recovery.recover",return_value=(restored,{"restored":3})) as request, \
         patch("kr_index_prices.recover",return_value=(fresh.tail(60),"naver")):
        data,source=recover_kr_company_history(original,tickers,previous)
    assert set(request.call_args.args[1]) == set(tickers[1:4])
    assert source["000001.KS"]=="yahoo_completed" and source["000003.KQ"]=="kis_daily_recovery"
    assert source["^KS11"]=="naver" and len(data["^KS11"])==60
    assert all(data[s].index[-1].date()==previous for s in tickers)


def test_us_source_priority_cannot_preempt_all_high_turnover_discoveries():
    from us_market_watch import Rank, subscriptions, screen
    tiny=[Rank(f"S{i}", "AMS",f"S{i}",10,3,110000+i,11000,.1,"volume_surge") for i in range(30)]
    liquid=[Rank(f"L{i}", "NAS" if i%2 else "NYS",f"L{i}",40,2,10000000+i,250000,.1,"volume") for i in range(30)]
    ranked=screen(tiny+liquid)
    picked=subscriptions(ranked)
    assert len(picked)==18
    assert sum(code[4:].startswith("L") for code in picked)>=12
    assert sum(code[4:].startswith("S") for code in picked)==6


def test_same_date_with_missing_previous_session_is_not_fresh_history():
    previous=date(2026,12,23)
    complete=frame(previous)
    missing=complete.drop(pd.Timestamp("2026-12-22"))
    from kis_intraday import kr_recent_sessions_complete
    assert kr_recent_sessions_complete(complete,previous)
    assert not kr_recent_sessions_complete(missing,previous)
    with patch("kis_daily_recovery.recover",return_value=({"000001.KS":missing},{"restored":1})) as read:
        _,sources=recover_kr_company_history({"000001.KS":missing},["000001.KS"],previous)
    read.assert_called_once()
    assert sources["000001.KS"]=="kis_daily_session_gap"


def test_crossing_above_ma20_with_compression_is_observation_even_without_obv(tmp_path):
    import json
    item=dict(market="KR",symbol="005380.KS",name="테스트",asset_type="stock",
              indicators=dict(VALUES,price=10000,ma20=9900,ma60=10800,ma20_cross_up=True,
                              ma5_above_ma20_days=None,obv_rising=False,
                              swing_base={"kind":"compression","support":9600,"pivot":10800},
                              overheated=False,breakdown=False))
    file=tmp_path/"latest.json"
    file.write_text(json.dumps({"results":[item]}))
    pool=swing.universe(file,DAY,AT)
    assert "transition" in swing.discovery_routes(pool["005380"])
    assert swing.discovery_audit(pool,[])["005380"]["status"]=="not_assigned"


def test_peer_lead_lag_is_independent_shadow_not_a_buy_signal():
    def member(turnover,ret,ratio,**kw):
        return dict(themes=["자동차"],aligned_market=True,turnover=turnover,
                    return_1d=ret,market_return_1d=.005,volume_ratio=ratio,**kw)
    pool={"A":member(20e9,.04,1.5),"B":member(15e9,.03,1.2),
          "C":member(7e9,.005,.8,setup={"kind":"compression"}),
          "D":member(5e9,.01,.9,setup={"kind":"compression"},extended=True),
          "E":member(4e9,.015,.8)}
    obs=swing.peer_lead_lag(pool)
    assert list(obs)==["C"] and obs["C"]["status"]=="research_only"
    assert obs["C"]["leaders"]==["A","B"]
    assert "plan" not in obs["C"]
    pool["B"]["aligned_market"]=False
    assert swing.peer_lead_lag(pool)=={}


def test_verified_completed_kis_history_is_reused_only_for_same_session():
    previous=date(2026,12,23)
    fresh=frame(previous)
    cache={}
    with patch("kis_daily_recovery.recover",return_value=({"000001.KS":fresh},{"restored":1})) as read:
        recover_kr_company_history({},["000001.KS"],previous,cache=cache)
        _,sources=recover_kr_company_history({},["000001.KS"],previous,cache=cache)
    read.assert_called_once()
    assert sources["000001.KS"]=="kis_same_session_completed_history"
    with patch("kis_daily_recovery.recover",return_value=({},{})) as read:
        _,sources=recover_kr_company_history({},["000001.KS"],date(2026,12,24),cache=cache)
    read.assert_called_once()
    assert sources["000001.KS"]=="daily_gap"


def test_research_excludes_reports_whose_inputs_arrived_after_next_open(tmp_path):
    import json
    import zipfile
    import exchange_calendars as xc
    from research_peer_lead_lag import retained_reports
    cal=xc.get_calendar("XKRX")
    file=tmp_path/"report.zip"
    report={"generated_at":"2026-12-18T16:00:00+09:00","results":[
        {"market":"KR","data_checked_at":"2026-12-21T09:01:00+09:00"}]}
    with zipfile.ZipFile(file,"w") as z:z.writestr("latest.json",json.dumps(report))
    assert retained_reports([file],cal)=={}
    report["results"][0]["data_checked_at"]="2026-12-18T16:01:00+09:00"
    with zipfile.ZipFile(file,"w") as z:z.writestr("latest.json",json.dumps(report))
    assert list(retained_reports([file],cal))==["2026-12-18"]


def test_peer_volume_shock_is_an_ablation_not_a_mandatory_common_filter():
    def member(turnover,ret,ratio,**kw):
        return dict(themes=["자동차"],aligned_market=True,turnover=turnover,
                    return_1d=ret,market_return_1d=.005,volume_ratio=ratio,**kw)
    pool={"A":member(20e9,.04,.9),"B":member(15e9,.03,1.1),
          "C":member(7e9,.005,1.2,setup={"kind":"compression"}),
          "D":member(5e9,.01,.9,setup={"kind":"compression"},extended=True)}
    obs=swing.peer_lead_lag(pool)
    assert obs["C"]["status"]=="research_only" and not obs["C"]["strict_volume"]
