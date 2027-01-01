from dataclasses import replace
from datetime import datetime, timedelta
from zoneinfo import ZoneInfo
import asyncio
import json

import us_live_rotation as rot
from us_market_watch import Rank

AT = datetime(2026,12,31,9,35,tzinfo=ZoneInfo("America/New_York"))
def row(name, gain=1., volume=10000, amount=500000, spread=.1):
    return Rank(name,"NAS",name,50,gain,amount,volume,spread,"volume_surge")


def test_demands_and_new_names_ranked_without_replacing_core():
    old = [row("AAA"),row("BBB"),row("CORE")]
    new = [row("CORE",5,20000,1000000),row("AAA",2,20000,1000000),
           row("BBB",.9,20000,1200000),row("NEW"),row("WIDE",9,20000,1000000,1.2)]
    assert rot.choose(new,old,["DNASCORE"],set())==["DNASAAA","DNASNEW"]
    assert rot.choose(new,old,["DNASCORE"],{"DNASAAA"})==["DNASNEW","DNASBBB"]


class Socket:
    def __init__(self): self.messages=[]
    async def send(self,msg): self.messages.append(json.loads(msg))


def ack(c, msg="SUBSCRIBE SUCCESS", rt="0"):
    return dict(header=dict(tr_id=rot.TRADE,tr_key=c),body=dict(rt_cd=rt,msg1=msg))


def test_rotate_only_after_unsubscribe_success_and_preserve_capacity(monkeypatch):
    monkeypatch.setattr(rot,"phase",lambda t:"open")
    async def run():
        core=[f"DNAST{i}" for i in range(18)]
        rotate=rot.Rotation(core,[],AT,fetch=lambda t:None,book=lambda c:None,clock=lambda:AT,window="US-open")
        assert rotate.capacity==2
        sock=Socket()
        rotate.desired=["DNASAAA","DNASBBB"]
        await rotate.tick(sock,"key",AT,allow=True)
        assert len(sock.messages)==1
        # Pending counts as occupied. The next request waits for ACK.
        await rotate.tick(sock,"key",AT,allow=True)
        assert len(sock.messages)==1
        assert rotate.ack(ack("DNASAAA"),AT)
        await rotate.tick(sock,"key",AT,allow=True)
        assert rotate.ack(ack("DNASBBB"),AT)
        rotate.desired=["DNASBBB","DNASCCC"]
        await rotate.tick(sock,"key",AT,allow=True)
        assert sock.messages[-1]["header"]["tr_type"]=="2"
        assert len(rotate.current)==2
        await rotate.tick(sock,"key",AT,allow=True)
        assert len(sock.messages)==3
        assert rotate.ack(ack("DNASAAA","UNSUBSCRIBE SUCCESS"),AT)
        await rotate.tick(sock,"key",AT,allow=True)
        assert sock.messages[-1]["body"]["input"]["tr_key"]=="DNASCCC"
        assert all(m["body"]["input"]["tr_key"] not in core for m in sock.messages)
        assert rotate.finish()["max_combined_feeds"]==38
    asyncio.run(run())


def test_ack_timeout_freezes_and_does_not_claim_trade_or_book(monkeypatch):
    monkeypatch.setattr(rot,"phase",lambda t:"open")
    async def run():
        lane=rot.Rotation(["DNASCORE"],[],AT,fetch=lambda t:None,book=lambda c:None,clock=lambda:AT,window="US-open")
        sock=Socket()
        lane.desired=["DNASAAA","DNASBBB"]
        await lane.tick(sock,"key",AT,allow=True)
        await lane.tick(sock,"key",AT+timedelta(seconds=13),allow=True)
        assert lane.frozen and len(sock.messages)==1
        assert lane.finish()["actual_trade_symbols"]==[]
    asyncio.run(run())


def test_trade_only_book_independent_and_no_old_ticks(monkeypatch):
    monkeypatch.setattr(rot,"phase",lambda t:"open")
    async def run():
        now=AT
        calls=[]
        def book(code):
            calls.append(code)
            return dict(event_time=now.isoformat(),bid=50.,ask=50.1,exchange="NAS")
        lane=rot.Rotation(["DNASCORE"],[],AT,fetch=lambda t:None,book=book,clock=lambda:now,window="US-open")
        sock=Socket()
        lane.desired=["DNASAAA"]
        await lane.tick(sock,"key",now,allow=True)
        lane.ack(ack("DNASAAA"),now)
        assert lane.observe(dict(symbol="DNASAAA",kind="trade",event_time=(now-timedelta(seconds=1)).isoformat()),now)
        assert not lane.observe(dict(symbol="DNASCORE",kind="trade",event_time=now.isoformat()),now)
        assert lane.current["DNASAAA"]["trade_frames"]==0
        assert lane.observe(dict(symbol="AAA",kind="trade",event_time=now.isoformat()),now)
        await lane.tick(sock,"key",now,allow=True)
        await lane.book_task
        await lane.tick(sock,"key",now,allow=True)
        result=lane.finish()
        assert calls==["DNASAAA"] and result["actual_trade_symbols"]==["DNASAAA"]
        assert result["verified_book_symbols"]==["DNASAAA"] and result["observation_only"]
    asyncio.run(run())


def test_partial_ranks_do_not_displace_and_phase_crossing_stops(monkeypatch):
    monkeypatch.setattr(rot,"phase",lambda t:"open" if t.hour==9 else "closed")
    async def run():
        now=AT
        def fetch(t):
            return [row("ORPHAN")],dict(completed_at=t.isoformat(),venues={"NAS":{"pages":1},"NYS":{"pages":0}})
        lane=rot.Rotation([],[],AT,fetch=fetch,book=lambda c:None,clock=lambda:now,window="US-open")
        s=Socket()
        now=AT+timedelta(minutes=2)
        await lane.tick(s,"key",now,allow=True)
        await lane.rank_task
        await lane.tick(s,"key",now,allow=True)
        assert lane.desired==[] and not s.messages
        assert lane.rounds[0]["ranked"]==1
        assert not lane.valid_phase(AT.replace(hour=10))
    asyncio.run(run())


def test_optional_rank_reuses_token_and_stops_on_429():
    import us_market_watch as watch
    from unittest.mock import Mock
    client = Mock()
    client.get.return_value.status_code = 429
    rows, result = watch.fetch("unused","unused",AT,request_session=client,
                               access_headers={"authorization":"Bearer fake"})
    assert rows==[] and result["status"]=="rate_limited"
    client.post.assert_not_called()
    assert client.get.call_count==1
