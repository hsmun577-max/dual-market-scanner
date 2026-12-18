from datetime import datetime,timedelta
from zoneinfo import ZoneInfo
from unittest.mock import Mock, patch

import pytest

import bearish_relative_watch as b
import kis_intraday as k
from kis_feed_probe import parse_records, FEEDS

START=datetime(2026,12,15,9,tzinfo=ZoneInfo("Asia/Seoul"))
AT=START+timedelta(minutes=25)


def sample():
    codes=("001111","002222","003333")
    pool={c:dict(name=c,symbol=c+".KS",themes=["검증 테마"]) for c in codes}
    pool[codes[0]].update(setup=dict(support=99,pivot=105))
    def bars(prices):
        return {i:dict(open=p if i else 100,high=max(p,100)+.1,low=min(p,100)-.1,close=p,
                  volume=150,trade_value=150*p,last=START+timedelta(minutes=5*i+4),
                  kis_execution=(90+i*100,100+i*20)) for i,p in enumerate(prices)}
    tapes={codes[0]:bars([100,100,100.1,101,102]),codes[1]:bars([100,100,100,100,100]),
           codes[2]:bars([100,100,100,100.1,100.1])}
    return (pool,tapes,{codes[0]:dict(event_time=(AT-timedelta(seconds=2)).isoformat(),
                        bid=101.9,ask=102,spread_pct=.1)},
            {codes[0]:100},{"0001":dict(window=START.isoformat(),day_pct=-.9,move_pct=-.8)})


def test_provider_snapshot_rejects_previous_day_and_conflicting_minutes():
    first=dict(stck_bsop_date="20261215",stck_cntg_hour="090000",bstp_nmix_oprc=5000)
    last=dict(stck_bsop_date="20261215",stck_cntg_hour="091900",bstp_nmix_prpr=4985)
    p=dict(output1=dict(prdy_nmix=5030),output2=[first,last])
    assert b.benchmark(p,START)["move_pct"] == pytest.approx(-.3)
    for rows in ([first,dict(last,stck_bsop_date="20261214")],
                 [first,last,dict(last,bstp_nmix_prpr=4984)]):
        assert not b.benchmark(dict(p,output2=rows),START)


def test_feed_exposes_reported_cumulative_buy_and_sell_shares():
    fields=["001111","092400","102"]+["0"]*20
    fields[12],fields[19],fields[20]="100","200","500"
    raw="0|H0STCNT0|1|"+"^".join(fields)
    assert parse_records(raw,FEEDS["KRX"],AT)[0]["kis_execution"]==(500,200)


def test_observation_consumes_only_independent_peers_and_can_never_promote_buy():
    out=b.assess(*sample(),START,AT)
    row=out["rows"]["001111"]
    assert row["peer_count"]==2 and row["volume_ratio"]==1.5 and row["buy_share"]>0.5
    assert out["outcomes"]=={"001111":"observe"}
    watch=k.named_watch_lines("KRX",{"001111":"no_confirmed_breakout"},{},{},{},{},set(),out["rows"])
    assert len(watch)==3 and "하락장 돌파 전" in watch[1] and "지지 99원" in watch[2]
    assert not k.named_watch_lines("KRX",{},{},{},{},{},{"001111"},out["rows"])


@pytest.mark.parametrize("fault,reason",[
 ("stale","fresh_book_or_price_unverified"),("missing_peer","independent_peers_unverified"),
 ("no_volume","below_1_2"),("weak_flow","buy_flow_not_confirmed"),
 ("break_support","support_or_prebreak_not_confirmed"),("already_broke","support_or_prebreak_not_confirmed"),
 ("strong_index","index_not_weak"),("bad_index_date","index_unverified"),
 ("wrong_listing","index_unverified"),("wrong_slot","tape_or_same_clock_volume_unverified")])
def test_blocks_false_positives(fault,reason):
    p,t,q,v,idx=sample()
    c="001111"
    if fault=="stale": q[c]["event_time"]=(AT-timedelta(seconds=11)).isoformat()
    if fault=="missing_peer": t.pop("002222")
    if fault=="no_volume": v[c]=200
    if fault=="weak_flow": t[c][3]["kis_execution"]=(220,290)
    if fault=="break_support": t[c][4]["low"]=98
    if fault=="already_broke": t[c][4]["high"]=105
    if fault=="strong_index": idx["0001"]["day_pct"]=-.3
    if fault=="bad_index_date": idx["0001"]["window"]=START.replace(day=14).isoformat()
    if fault=="wrong_listing": p[c]["symbol"]=c+".KQ"
    if fault=="wrong_slot": t[c][4]["last"]=AT
    x=b.assess(p,t,q,v,idx,START,AT)
    assert not x["rows"] and x["outcomes"][c]==reason


@pytest.mark.parametrize("market,local",[
 ("NXT",START.replace(hour=8,minute=25)),("KRX",AT),
 ("US-early",AT.replace(hour=18,minute=25)),("US-late",AT.replace(hour=23,minute=5)),
 ("US-open",AT.replace(day=16,hour=0,minute=0))])
@pytest.mark.parametrize("ack", [True,False])
def test_each_market_report_decision_and_telegram_ack(market,local,ack):
    class Frozen(datetime):
        @classmethod
        def now(cls,tz=None):
            t=local+timedelta(seconds=1)
            return t.astimezone(tz) if tz else t
    code="DNASMOCK" if market.startswith("US") else "001111"
    p,t,q,v,idx=sample()
    shadow=b.assess(p,t,q,v,idx,START,AT) if market=="KRX" else None
    with patch.object(k,"datetime",Frozen),patch.object(k,"SENT_INTRADAY",set()),          patch.object(k.requests,"post",return_value=Mock(status_code=200,
                      json=lambda:dict(ok=ack))) as post, patch.object(k,"dump") as artifact:
        status = "missing_quote" if shadow else "no_confirmed_breakout"
        def fire():
            return k.notify(market,[],local,"test-token","test-chat",{}, counts={status:1},
                            watch_decisions={code:status},bearish_watch=shadow)
        if ack:
            result=fire()
        else:
            with pytest.raises(RuntimeError,match="발송을 확인하지"):
                fire()
            result=artifact.call_args.args[1]
            assert result["reason"]=="telegram_not_accepted"
    assert result["sent"] is ack and result["parts_sent"]==int(ack)
    assert result["confirmed_buys"]==0 and post.called
    msg=" ".join(call.kwargs["json"]["text"] for call in post.call_args_list)
    assert ("하락장 돌파 전" in msg)==(market=="KRX")
    assert "매수 신호 아님" in msg
