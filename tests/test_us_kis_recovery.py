import asyncio
from datetime import datetime, timedelta

import us_kis_recovery as r

OPENS = datetime(2026,12,14,10,tzinfo=r.NY)
CLOSES = OPENS+timedelta(minutes=25)
CODE = "DNYSTEST"


def minute_rows():
    data = []
    for i in range(25):
        at = OPENS+timedelta(minutes=i)
        data.append(dict(xymd=at.strftime("%Y%m%d"),xhms=at.strftime("%H%M%S"),
                         open="10",high="11",low="9",last="10",evol="20",eamt="199"))
    return data


def book(at, venue="NYS"):
    return dict(bid=10,ask=10.01,event_time=at.isoformat(),exchange=venue)


def test_exact_window_uses_verified_turnover_and_not_an_extra_minute():
    rows = minute_rows()
    rows += [dict(rows[0],xhms="102500",evol="999"),dict(rows[0],xymd="20261211"),rows[0]]
    bars = r.verified_bars({"output2": rows[::-1]},OPENS,CLOSES)
    assert set(bars) == r.SLOTS
    assert bars[0]["trade_value"] == 995 and bars[4]["last"] == CLOSES-timedelta(minutes=1)


def test_no_invented_minutes_turnover_or_conflicting_rows():
    rows = minute_rows()
    for invalid in (rows[1:],rows+[dict(rows[0],eamt="200")],
                    [dict(rows[0],eamt=""),*rows[1:]],
                    [dict(rows[0],eamt="500"),*rows[1:]]):
        assert not r.verified_bars({"output2":invalid},OPENS,CLOSES)


def test_rescues_missing_tape_and_book_and_retries_empty_chart():
    now = CLOSES+timedelta(seconds=2)
    bars, recovered, rejected, incomplete = {CODE:{}}, {}, {CODE}, {CODE}
    calls = []
    def chart(client, code, start, stop):
        calls.append((code,start,stop))
        return {} if len(calls)==1 else r.verified_bars({"output2":minute_rows()},start,stop)
    out = asyncio.run(r.repair(object(),[CODE],bars,{},recovered,rejected,incomplete,
                               OPENS,CLOSES,lambda:now,fetch_bars=chart,
                               fetch_quote=lambda c,s,v:book(now,v)))
    assert out[CODE] == {"bars_attempts":2,"bars":"recovered","quote_attempts":1,"quote":"recovered"}
    assert CODE not in rejected and CODE not in incomplete
    assert bars[CODE][0]["volume"] == 100 and recovered[CODE]["exchange"] == "NYS"


def test_stale_or_wrong_book_cannot_clear_rejected_subscription():
    now = CLOSES+timedelta(seconds=1)
    chart = r.verified_bars({"output2":minute_rows()},OPENS,CLOSES)
    bars, recovered, rejected = {CODE:{}}, {}, {CODE}
    out = asyncio.run(r.repair(object(),[CODE],bars,{},recovered,rejected,set(),OPENS,CLOSES,
            lambda:now,fetch_bars=lambda *a:chart,fetch_quote=lambda *a:book(now,"NAS")))
    assert out[CODE]["quote_attempts"] == 2
    assert CODE in rejected and CODE not in recovered


def test_recovery_not_called_after_grace_or_for_full_live_inputs():
    chart = r.verified_bars({"output2":minute_rows()},OPENS,CLOSES)
    def unexpected(*args):
        raise AssertionError("unnecessary REST call")
    for now in (CLOSES, CLOSES+r.GRACE):
        out = asyncio.run(r.repair(object(),[CODE],{CODE:chart},{CODE:book(CLOSES)}, {},
                       set(),set(),OPENS,CLOSES,lambda:now,
                       fetch_bars=unexpected,fetch_quote=unexpected))
        assert out == {}


def test_mixed_results_do_not_call_data_gaps_failed_buy_criteria():
    from kis_intraday import brief_intraday_message
    text = brief_intraday_message("US-open",[],CLOSES,
          counts={"missing_pullback_bars":7,"stale_quote":2,"no_confirmed_breakout":8})
    assert "확정 매수 없음 · 일부 시세 확인 안 됨" in text
    assert "시세 자료 부족" not in text
