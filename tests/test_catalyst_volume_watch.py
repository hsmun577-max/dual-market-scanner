from datetime import datetime,timedelta
from unittest.mock import Mock
from zoneinfo import ZoneInfo

import catalyst_volume_watch as watch
import kis_intraday

T=datetime(2026,12,14,10,25,tzinfo=ZoneInfo("Asia/Seoul"))
AT=T+timedelta(minutes=25)
CODE="123456"

def tape(a,b, date=T):
    return {2:dict(volume=a,last=date+timedelta(minutes=14)),
            3:dict(volume=b,last=date+timedelta(minutes=19))}


def test_1_2_plus_confirmed_disclosure_has_separate_watch_even_without_breakout(monkeypatch):
    monkeypatch.setattr(watch,"confirmed_catalyst",lambda *a:
        dict(eligible=True,kind="confirmed_contract",summary="공급계약 428억원",source="https://dart.fss.or.kr"))
    companies={CODE:{"name":"테스트 종목"}}
    result=watch.assess(companies,{CODE:tape(130,110)},{CODE:100},AT,start=T)
    assert result["outcomes"][CODE]=="observe"
    assert "1.20배" in "\n".join(watch.lines(result))
    assert "공급계약" in "\n".join(watch.lines(result))
    assert not watch.lines(result,excluded={CODE})
    assert watch.assess(companies,{CODE:tape(130,109)},{CODE:100},AT,start=T)["outcomes"][CODE]=="below_1_2"
    assert watch.assess(companies,{CODE:tape(130,110)}, {},AT,start=T)["outcomes"][CODE]=="same_clock_history_unverified"
    assert watch.assess(companies,{CODE:tape(130,110,T-timedelta(days=1))},{CODE:100},AT,start=T)["outcomes"][CODE]=="same_window_trades_unverified"


def test_peer_path_must_confirm_independent_peers(monkeypatch):
    monkeypatch.setattr(watch,"confirmed_catalyst",lambda *a:{"eligible":False})
    companies={CODE:{"name":"테스트 종목"}}
    tapes={CODE:tape(130,110)}
    history={CODE:100}
    assert not watch.assess(companies,tapes,history,AT)["rows"]
    peer={CODE:{"theme":"엔터","peers":[CODE,"654321"]}}
    assert not watch.assess(companies,tapes,history,AT,peer_context=peer)["rows"]
    peer[CODE]["peers"].append("654322")
    result=watch.assess(companies,tapes,history,AT,peer_context=peer)
    assert "동종 2종목" in "\n".join(watch.lines(result))
    companies[CODE]["nonchart_risk"]={"label":"공급계약 해지"}
    assert not watch.assess(companies,tapes,history,AT,peer_context=peer)["rows"]


def test_telegram_watch_section_appears_even_when_zero_buys(monkeypatch):
    monkeypatch.setattr(kis_intraday,"intraday_delivery_status",lambda *a:(True,"test"))
    monkeypatch.setattr(kis_intraday,"SENT_INTRADAY",set())
    send=Mock(return_value=Mock(status_code=200,json=lambda:{"ok":True}))
    monkeypatch.setattr(kis_intraday.requests,"post",send)
    report={"rows":{CODE:{"name":"테스트 종목","volume_ratio":1.2,"why":"공급계약 428억원"}}}
    r=kis_intraday.notify("KRX",[],AT,"test-token","test-chat",
                          counts={"no_confirmed_breakout":1},catalyst_watch=report)
    text=send.call_args.kwargs["json"]["text"]
    assert "⑤ 관찰 대상" in text and "1.20배" in text and "공급계약" in text
    assert "매수 신호 아님" in text and "④ 매수 신호" in text
    assert r["catalyst_watch_count"]==1 and r["actionable_buys"]==0
