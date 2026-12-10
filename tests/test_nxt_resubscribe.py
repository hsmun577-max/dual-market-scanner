from datetime import datetime,timedelta
import asyncio

from nxt_resubscribe import KST,retry,rolling_window,History
from rest_fallback import verified_nxt_bars

OPEN=datetime(2026,12,10,8,5,tzinfo=KST)
END=OPEN+timedelta(minutes=25)


def response(amount=True):
    values=[]
    for i in range(-1,25):
        t=OPEN+timedelta(minutes=i)
        values.append(dict(stck_bsop_date=t.strftime("%Y%m%d"),
                      stck_cntg_hour=t.strftime("%H%M%S"),stck_oprc="10000",
                      stck_hgpr="10010",stck_lwpr="9990",stck_prpr="10000",
                      cntg_vol="5",acml_tr_pbmn=str((i+1)*50000) if amount else None))
    return {"output2":values}


def test_only_observed_nxt_minutes_and_actual_cash_are_reconstructed():
    assert verified_nxt_bars(response(),OPEN,END)[4]["trade_value"]==250000
    nodata=response(amount=False)
    assert verified_nxt_bars(nodata,OPEN,END)[4]["trade_value"] is None
    nodata["output2"].pop(8)
    assert not verified_nxt_bars(nodata,OPEN,END)
    bad=response()
    bad["output2"][12]["acml_tr_pbmn"]="999999999"
    assert not verified_nxt_bars(bad,OPEN,END)


def test_retry_only_unresolved_until_good_or_session_end():
    start=END+timedelta(seconds=5)
    clock=[start]
    seen=[]
    async def read(code,opens,closes):
        seen.append(code)
        if code=="A" and seen.count("A")==2:
            return "verified"
        return "trades_not_confirmed"
    async def decide(code, sample, at, opens, closes):
        return sample
    async def pause(seconds):
        clock[0]+=timedelta(seconds=seconds)
    result=asyncio.run(retry(["A","B"],start+timedelta(seconds=65),read,decide,now=lambda:clock[0],pause=pause))
    assert seen.count("A")==2 and result["A"]["status"]=="verified"
    assert seen.count("B")>2
    assert rolling_window(start)==(OPEN,END)
    assert rolling_window(start.replace(minute=50)) is None


def test_historical_retry_requires_three_exact_slot_sessions():
    days=[(OPEN-timedelta(days=i)).date() for i in range(1,6)]
    history=History()
    seen=[]
    def fake(client,symbol,at,*,venue,minutes):
        seen.append(at)
        assert venue=="NXT" and minutes==10 and at.time()==OPEN.time()
        return None if len(seen)==1 else 100
    assert history.read("005930",OPEN,object(),sample=fake,days=days)==50
    assert len(seen)==4
    assert history.read("005930",OPEN,object(),sample=lambda *a,**k:None,days=days[:3]) is None
