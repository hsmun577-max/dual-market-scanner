from datetime import datetime, timedelta
from zoneinfo import ZoneInfo

from early_surge_model import FEATURES, label, score, weights
from exit_policy import ExitTracker, starter_exit_policy
from exit_watch import save_intraday_watch, evaluate_position
from kis_intraday import brief_intraday_message
from prebreak_watch import starter_plan
import pandas as pd
import json

AT = datetime(2026,12,10,10,30,tzinfo=ZoneInfo("Asia/Seoul"))
PLAN = dict(entry=10000,stop=9850,first_resistance=10650)
QUOTE = dict(ask=10000,bid=9990)
TAPE = {i:dict(high=10050,low=9900,trade_value=1000) for i in range(5)}


def test_model_date_and_conservative_same_bar_label():
    assert label([(100,112,96,105,100)]*3) == 0
    assert label([(100,112,98,105,100)]*3) == 1
    model=weights()
    assert model["validation"]["test"]["n"] > 100
    values=tuple(model["mean"])
    assert score(values,"2026-12-08") is None
    result=score(values,AT.date().isoformat())
    assert len(values)==len(FEATURES) and "rank_score" in result and "probability" not in result


def test_starter_size_and_fail_closed_on_tape():
    row=starter_plan(PLAN,QUOTE,TAPE,10500)
    assert row["target"] == 10500 and row["exit_stop"] == 9850 and row["shares"] == 29
    assert not starter_plan(PLAN,QUOTE,{k:v for k,v in TAPE.items() if k!=2},10500)
    assert not starter_plan(PLAN,QUOTE,dict(TAPE, **{})|{2:dict(TAPE[2],low=9850)},10500)
    assert not starter_plan(PLAN,QUOTE,TAPE,10300)


def test_all_surfaces_keep_starter_stop_and_target(tmp_path,monkeypatch):
    monkeypatch.chdir(tmp_path)
    row=starter_plan(PLAN,QUOTE,TAPE,10500)
    candidate=("005930",2.,.1,10000,10000,9850,(10500,"돌파 전 소액 매수"))
    company={"005930":dict(prebreak_starter=row,forecast=dict(composite_score=61))}
    msg=brief_intraday_message("KRX",[candidate],AT,company)
    assert "돌파 전 소액 매수" in msg and "최대 29주" in msg
    assert "목표 10,500원 · 손절 9,850원" in msg and "체결 미확인" in msg
    path=save_intraday_watch("KRX",AT,[candidate],company)
    stored=json.loads(path.read_text())["positions"][0]
    assert stored["strategy"] == "prebreak_starter" and stored["hold_sessions"] == 3
    assert stored["exit_contract"]["stop_price"] == 9850
    assert stored["exit_contract"]["target_price"] == 10500
    frame=pd.DataFrame([dict(Open=10000,High=10600,Low=9900,Close=10400,Volume=10)],
                       index=[pd.Timestamp("2026-12-11")])
    state=evaluate_position(stored,frame,AT+timedelta(days=1,hours=6))
    assert state["target_price"] == 10500 and state["stop_price"] == 9850 and state["status"] == "exited"
    tracker=ExitTracker(10000,starter_exit_policy(10000,9850,10500),entry_at=AT,baseline_volume=100)
    assert tracker.observe(AT+timedelta(minutes=5),10600,volume=1000)["exit_price"] == 10500
