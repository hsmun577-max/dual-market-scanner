from copy import deepcopy
from datetime import datetime,timedelta
from zoneinfo import ZoneInfo

from company_forecast import build_company_forecast
from kis_intraday import evaluate_candidate
from theme_rotation import build,expected_days,score_delta
from test_composite_signal import inputs

KST = ZoneInfo("Asia/Seoul")
CLOSE = datetime(2026,12,9,16,30,tzinfo=KST)
DECISION = datetime(2026,12,10,9,25,tzinfo=KST)


def fixture():
    dates = expected_days("KR","2026-12-09")
    f=[f"F{i}" for i in range(5)]
    n=[f"N{i}" for i in range(5)]
    shared="DUAL"
    groups=[("old",[(x,x) for x in f+[shared]]),("next",[(x,x) for x in n+[shared]])]
    history={d:{s:{"turnover":4 if s in f else 1,"return_pct":1 if s in f else 0,"turnover_ratio":1}
             for s in f+n+[shared]} for d in dates}
    for s in f+n+[shared]:
        history[dates[-1]][s]=dict(turnover=2 if s in f else 3,return_pct=-1 if s in f else 2,
                                   turnover_ratio=1 if s in f else 2)
    return dates,history,{d:0 for d in dates},groups


def test_rotation_requires_distinct_peers_and_supporting_volumes():
    days,history,bench,groups=fixture()
    snap=build("KR",days,history,bench,groups,CLOSE)
    assert [(x["previous_theme"],x["next_theme"]) for x in snap["rows"]]==[("old","next")]
    assert snap["by_symbol"]["N1"]["peer_metrics"]["peers"]==4
    assert snap["by_symbol"]["F1"]["side"]=="outgoing"
    assert "DUAL" not in snap["by_symbol"]
    for s in ["N1","N2","N3"]:
        history[days[-1]][s]["turnover_ratio"]=1.1
    assert not build("KR",days,history,bench,groups,CLOSE)["rows"]


def test_missing_benchmark_and_one_hot_issuer_do_not_create_rotation():
    days,history,bench,groups=fixture()
    for s in ["N0","N1","N2","N3"]:
        history[days[-1]][s].update(turnover=1,return_pct=0)
    history[days[-1]]["N4"].update(turnover=40,return_pct=12)
    assert not build("KR",days,history,bench,groups,CLOSE)["rows"]
    del bench[days[0]]
    assert build("KR",days,history,bench,groups,CLOSE)["status"]=="insufficient"


def test_different_live_volume_changes_only_the_bounded_adjustment():
    days,history,bench,groups=fixture()
    rot=build("KR",days,history,bench,groups,CLOSE)["by_symbol"]["N1"]
    values=dict(data_date=days[-1],relative_strength=.05,volume_ratio=3.)
    assert score_delta(rot,values,"KR",DECISION,live_ratio=1.25)==1.25
    assert score_delta(rot,values,"KR",DECISION,live_ratio=.5)==0
    assert score_delta(rot,values,"KR",DECISION,fund=True)==0
    assert score_delta(rot,values,"KR",DECISION+timedelta(days=1))==0
    assert score_delta(dict(rot,checked_at=(DECISION+timedelta(seconds=1)).isoformat()),values,"KR",DECISION)==0


def test_real_forecast_and_entry_verdict_read_theme_before_output(monkeypatch):
    days,history,bench,groups=fixture()
    context=build("KR",days,history,bench,groups,CLOSE)["by_symbol"]["N1"]
    context["peer_flow"]=dict(status="measured",basis="peer_foreign_and_institution_net_quantity_x_close",
                              as_of=days[-1],observed_at=CLOSE.isoformat(),direction="inflow")
    monkeypatch.setattr("company_forecast.confirmed_catalyst",lambda *_:dict(eligible=True,
        kind="confirmed_contract",observed_at=CLOSE.isoformat()))
    company,values,sectors=inputs()
    company.update(market="KR",checked_at=(DECISION-timedelta(hours=1)).isoformat())
    company["event_analysis"]["generated_at"]=(DECISION-timedelta(hours=1)).isoformat()
    values.update(data_date=days[-1],market_ma20_date=days[-1],market_lag_sessions=0,volatility_20d=.04)
    company["price_indicators"]=values
    bars={0:dict(high=100.,low=99.,close=99.9,volume=100),
          1:dict(high=100.,low=99.5,close=100.,volume=100),
          2:dict(high=100.3,low=99.9,close=100.2,volume=250)}
    quote=dict(event_time=(DECISION-timedelta(seconds=1)).isoformat(),spread_pct=.1,ask=100.2,bid=100.1)
    evidence=[dict(kind=kind,market="KRX",symbol="*",assessment=grade,
                   available_at=(DECISION-timedelta(minutes=1)).isoformat())
              for kind,grade in [("market","supportive"),("event","clear")]]
    def evaluate(with_theme=False, market_risks=evidence, live_quote=quote):
        clone=deepcopy(company)
        if with_theme:clone["theme_rotation"]=context
        status,_=evaluate_candidate(bars,live_quote,DECISION,"KRX","005930",market_risks,False,
                                    company=clone,sectors=sectors,volume_baseline=100)
        return status,(clone.get("forecast") or {}).get("composite_score")
    status0, score0=evaluate()
    status1, score1=evaluate(True)
    assert score0 is not None and abs(score1-score0-1.25)<.101
    monkeypatch.setattr("kis_intraday.score_floor",lambda *_:(score0+score1)/2)
    assert evaluate()[0]=="composite_outlook_not_positive"
    assert evaluate(True)[0]=="buy_signal"
    assert evaluate(True,live_quote=None)[0]=="missing_quote"
    assert build_company_forecast({"market":"KR"},values,100.,DECISION,theme_rotation=context)["composite_score"] is None


def test_us_premarket_confirms_with_fresh_breadth_not_price_alone():
    from theme_rotation import confirm_us_premarket
    desk = ZoneInfo("America/New_York")
    at = datetime(2026,12,9,8,45,tzinfo=desk)
    stamp = (at-timedelta(minutes=4)).isoformat()
    ctx = dict(side="incoming",next_theme="next")
    quote = dict(observed_at=stamp,return_pct=-.8)
    group = dict(name="next",total=4,up=3,return_pct=.8,oldest_observed_at=stamp)
    snap = dict(mode="premarket",benchmarks={"SPY":quote,"QQQ":quote},
                symbols={"AAA":dict(peer_themes=[group])})
    assert confirm_us_premarket(ctx,snap,"AAA",at)
    assert not confirm_us_premarket(ctx,snap,"AAA",at+timedelta(minutes=9))
    group["up"]=1
    assert not confirm_us_premarket(ctx,snap,"AAA",at)
    assert not confirm_us_premarket(ctx,snap,"BBB",at)


def test_rotation_lists_only_demand_names_from_the_reported_cohort():
    from theme_rotation import lines
    days, history, benchmarks, groups = fixture()
    history[days[-1]]["N0"]["turnover_ratio"] = 1.19
    report = build("KR", days, history, benchmarks, groups, CLOSE)
    assert report["rows"][0]["incoming"]["demand_names"] == ["N1", "N2", "N3", "N4"]
    rendered = "\n".join(lines(report))
    assert "거래량 동반: N1, N2, N3, N4" in rendered
    assert "DUAL" not in rendered
    standalone = "\n".join(lines(dict(report, rows=[])))
    assert "DUAL" in standalone and "N0" not in standalone
    report["rows"][0]["incoming"].pop("demand_names")
    assert "종목명 미기록" in "\n".join(lines(report))
