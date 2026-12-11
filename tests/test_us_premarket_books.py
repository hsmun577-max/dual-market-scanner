import asyncio
from datetime import datetime,timedelta
from zoneinfo import ZoneInfo

from rest_fallback import parse_overseas_quote
from us_premarket_books import latest, recover, verified

NY=ZoneInfo("America/New_York")
NOW=datetime(2026,12,11,8,45,tzinfo=NY)


def book(at, exchange="NAS"):
    return {"event_time":at.isoformat(),"bid":100,"ask":100.04,"exchange":exchange}


def test_keeps_newest_valid_kis_book_and_rejects_future_stale_or_wrong_venue():
    current=book(NOW-timedelta(seconds=1))
    old=book(NOW-timedelta(seconds=8))
    assert latest(old,current,"DNASQQQ",NOW) is current
    assert latest(current,book(NOW+timedelta(seconds=1)),"DNASQQQ",NOW) is current
    assert not verified(book(NOW,"NYS"),"DNASQQQ",NOW)
    assert not verified(book(NOW-timedelta(seconds=11)),"DNASQQQ",NOW)


def test_a_fresh_row_is_not_hidden_by_the_first_stale_row():
    source={"output1":{"rsym":"DNASQQQ"},
            "output2":[{"pbid1":"100","pask1":"100.04","dymd":"20261210","dhms":"084500"},
                       {"pbid1":"101","pask1":"101.04","dymd":"20261211","dhms":"084459"}]}
    result=parse_overseas_quote(source,"QQQ","NAS",NOW)
    assert verified(result,"DNASQQQ",NOW)
    assert result["bid"]==101


def test_retries_missing_quote_fairly_but_does_not_refetch_a_healthy_stream():
    clock=[NOW-timedelta(seconds=6)]
    calls=[]
    fallback={}
    stats={}
    async def read(code):
        calls.append(code)
        return None if calls.count(code)==1 else book(clock[0])
    async def delay(seconds):
        clock[0]+=timedelta(seconds=seconds)
    asyncio.run(recover(["DNASA","DNASB","DNASC"],NOW,read,
                {"DNASA":book(clock[0])},fallback,stats,
                lambda c:True,lambda:clock[0],pause=delay,workers=1,interval=.9))
    assert calls[:2]==["DNASB","DNASC"]
    assert stats["DNASB"]["attempts"]==2 and stats["DNASC"]["attempts"]==2
    assert verified(fallback["DNASB"],"DNASB",NOW)


def test_response_after_cutoff_is_not_used_even_with_a_valid_provider_timestamp():
    clock=[NOW-timedelta(seconds=1)]
    outputs={}
    states={}
    async def finish(code):
        clock[0]=NOW+timedelta(microseconds=100)
        return book(NOW-timedelta(seconds=1))
    asyncio.run(recover(["DNASQQQ"],NOW,finish,{},outputs,states,
                        lambda c:True,lambda:clock[0],workers=1))
    assert not outputs
    assert states["DNASQQQ"]["last_result"]=="received_after_cutoff"
