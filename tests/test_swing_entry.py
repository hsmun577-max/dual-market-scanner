from datetime import datetime,timedelta
from unittest.mock import patch

import swing_entry as entry
from execution_quotes import parse_swing_book
from telegram_text import ordered_report


AT=datetime(2026,12,10,8,25,tzinfo=entry.KST)
DAY="2026-12-09"
INSTRUMENT={"symbol":"005930","name":"테스트 종목"}
VALUES=dict(data_date=DAY,market_ma20_date=DAY,market_lag_sessions=0,market_above_ma20=True,
            price=10000,low=9650,volume=600000,volume_ratio=1.3,ma20=10200,ma60=10500,
            relative_strength=.04,return_5d=-.01,return_20d=.02,average_turnover_20d=6e9,
            obv_rising=True)
COMPANY={"market":"KR","filing_status":"checked","price_indicators":VALUES}


def bars(at=AT, scale=1, trend=1):
    rows={}
    for i,(opening,high,low,close) in enumerate([
        (10000,10030,9700,10000),(10000,10080,9800,10035),
        (10035,10110,9980,10090),(10090,10100,10000,10050),
        (10050,10120,10020,10100)
    ]):
        rows[i]=dict(open=opening,high=high,low=low,close=close,volume=300*scale,
            trade_value=300*scale*close,last=at-timedelta(minutes=(4-i)*5,seconds=1))
    if trend<0:
        rows[4].update(close=9800,low=9775)
    return rows


def run(at=AT,venue="NXT",baseline=100,company=COMPANY,supported=True,book=None,peer=None):
    if book is None:
        book=dict(venue=venue,event_time=(at-timedelta(seconds=3)).isoformat(),normal=True,
                  bid=10100,ask=10110,bid_size=60,ask_size=60)
    return entry.assess("005930",INSTRUMENT,company,[10800],bars(at),book,baseline,at,DAY,venue,
                        supported=supported,peer=peer)


def test_nxt_rebound_can_enter_without_krx_open_vwap_or_major_breakout():
    row=run()
    assert all(row["gates"].values())
    plan=row["paths"]["rebound"]["plan"]
    assert plan["exit_stop"]<10000<plan["entry"]<plan["target"]
    assert plan["actual_reward_risk"]>=2
    assert 0<plan["shares"]<=60
    assert not row["paths"]["fundamental"]["setup"]
    assert not row["paths"]["rotation"]["setup"]


def test_low_volume_and_missing_risk_confirmation_never_buy():
    assert not run(baseline=600)["paths"]["rebound"]["volume"]
    assert not run(baseline=None)["gates"]["volume_reference"]
    assert not run(supported=False)["gates"]["risk"]
    assert not run(company=dict(COMPANY, nonchart_risk={"kind":"clinical_failure"}))["gates"]["risk"]
    assert not run(at=AT.replace(hour=9))["gates"]["session"]
    assert not run(at=AT.replace(minute=50))["gates"]["session"]


def test_formal_catalyst_and_rotation_are_independent_of_breakout_or_news():
    event=dict(kind="earnings_surprise", eligible=True, observed_at=(AT-timedelta(hours=4)).isoformat())
    with patch("catalyst_track.confirmed_catalyst", return_value=event):
        assert run()["paths"]["fundamental"]["plan"]
    co=dict(COMPANY,price_indicators=dict(VALUES,prebreak_watch=dict(kind="compression",pivot=10800)))
    assert run(company=co,peer={"theme":"전력"})["paths"]["rotation"]["plan"]
    assert not run(company=co)["paths"]["rotation"]["setup"]


def test_liquidity_spread_and_maximum_chase_stay_guarded():
    co=dict(COMPANY,price_indicators=dict(VALUES,average_turnover_20d=3999999999))
    assert not run(company=co)["gates"]["liquidity"]
    book=dict(venue="NXT",event_time=AT.isoformat(),normal=True,bid=10030,ask=10110,bid_size=2,ask_size=5)
    assert not run(book=book)["gates"]["book"]
    book.update(bid=10100,event_time=(AT-timedelta(seconds=11)).isoformat())
    assert not run(book=book)["gates"]["book"]
    book.update(event_time=AT.isoformat(),venue="KRX")
    assert not run(book=book)["gates"]["book"]


def test_rotation_uses_two_independent_peers_and_same_today_cohort():
    pool={s:dict(themes=("전력",) if s in "ABC" else ("기타",),price=10000) for s in "ABCDE"}
    tapes={s:bars(trend=1 if s in "ABC" else -1) for s in pool}
    for s in "BC":
        for i in (2,3):
            tapes[s][i]["trade_value"] *= 2
    baseline={s:100 for s in pool}
    assert entry.rotation("A",pool,tapes,baseline,AT)["peers"]==["B","C"]
    assert not entry.rotation("A",pool,{s:b for s,b in tapes.items() if s!="C"},baseline,AT)
    assert not entry.rotation("A",pool,tapes,baseline,AT+timedelta(days=1))
    assert entry.sampled_themes(pool,tapes,baseline,AT,"NXT")["rows"][0]["name"]=="전력"


def test_book_validates_provider_clock_state_and_depth():
    raw={"output1":{"new_mkop_cls_code":"20","aspr_acpt_hour":"082458",
                  "askp1":"10110","bidp1":"10100","askp_rsqn1":"5","bidp_rsqn1":"2"},
         "output2":{"vi_cls_code":"N"}}
    quote=parse_swing_book(raw,"NXT",AT)
    assert quote["event_time"]==(AT-timedelta(seconds=2)).isoformat()
    raw["output2"]["vi_cls_code"]="Y"
    assert parse_swing_book(raw,"NXT",AT) is None


def test_telegram_does_not_promote_yesterdays_winners():
    before=dict(market="KR",data_date=DAY,rows=[dict(name="전일 로봇",return_pct=3.0)])
    msg=ordered_report(None,[before],"KR",decision=["조건 충족 없음"],at=AT)
    assert "전일 로봇" not in msg
    assert msg.index("오늘 강세 테마")<msg.index("차기 강세 테마 예측")<msg.index("조건 충족 없음")<msg.index("보유/매도 종목")


def test_entry_audit_separates_weak_volume_no_breakout_and_untested():
    from kis_intraday import entry_gate_audit
    b=bars()
    q=dict(event_time=AT.isoformat(),bid=10100,ask=10110,spread_pct=.1)
    a=entry_gate_audit(b,q,AT,600,"event_risk")
    assert a["slot_3_break"] is True and a["slot_3_volume_2x"] is False
    assert a["context"]=="event_risk"
    assert entry_gate_audit(b,q,AT,None,"supported")["slot_3_volume_2x"] is None


def test_clinical_failure_does_not_look_like_catalyst():
    from nonchart_evidence import classify
    from kis_intraday import dart_clinical_failure
    assert classify("임상시험 결과 탑라인 공개")["bucket"]=="other"
    assert classify("임상시험 1차 평가변수 미충족")["bucket"]=="risk"
    doc=b"<TABLE><TR><TD>\xec\x8b\x9c\xed\x97\x98 \xea\xb2\xb0\xea\xb3\xbc</TD><TD>1\xec\xb0\xa8 \xed\x8f\x89\xea\xb0\x80\xeb\xb3\x80\xec\x88\x98 \xeb\xaf\xb8\xec\xb6\xa9\xec\xa1\xb1</TD></TR></TABLE>"
    assert dart_clinical_failure(doc)


def test_base_discovery_does_not_require_legacy_five_day_sequence():
    older=[(100,110 if i%2==0 else 106,91 if i%2==0 else 94,101) for i in range(15)]
    stable=[(100,102,99,100),(100,102,99,101),(101,102,99,101),
            (101,102,99,101),(101,103,99,102)]
    assert entry.daily_structure([*older,*stable])["kind"]=="compression"
    assert not entry.daily_structure([*older,*older[:5]])


def test_missing_average_cannot_be_replaced_by_one_days_turnover():
    data=dict(VALUES)
    data.pop("average_turnover_20d")
    assert not entry.liquid(INSTRUMENT,data)


def test_no_turnover_cash_or_news_does_not_cancel_verified_rebound():
    tape=bars()
    for b in tape.values():
        b["trade_value"]=None
    co=dict(COMPANY,news_status="not_available",eps_revision=None)
    valid=dict(venue="NXT",event_time=AT.isoformat(),normal=True,
                  bid=10100,ask=10110,bid_size=60,ask_size=60)
    result=entry.assess("005930",INSTRUMENT,co,[10800],tape,valid,100,AT,DAY,"NXT",supported=True)
    assert result["paths"]["rebound"]["plan"]
    assert result["optional"]["trade_value"] is False
    assert not result["paths"]["fundamental"]["setup"]
