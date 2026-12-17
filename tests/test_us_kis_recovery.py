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


def test_second_chart_request_is_anchored_to_exact_decision_window(monkeypatch):
    calls = []
    def get(client, path, tr_id, params, **kwargs):
        calls.append(params)
        assert kwargs.get("tr_cont") == ("N" if params["NEXT"] == "1" else None)
        return {"output2": minute_rows() if params["NEXT"] == "1" else minute_rows()[1:]}
    monkeypatch.setattr(r, "_get", get)
    bars = {CODE: {}}
    now = CLOSES + timedelta(seconds=1)
    result = asyncio.run(r.repair(object(), [CODE], bars, {CODE: book(now)}, {},
            set(), set(), OPENS, CLOSES, lambda: now,
            fetch_quote=lambda *a: book(now)))
    assert calls[0]["NEXT"] == "" and calls[0]["NREC"] == "120"
    assert calls[1]["PINC"] == "1" and calls[1]["KEYB"] == "20261214102500"
    assert result[CODE]["chart_retry"] == "window_cursor"
    assert r.complete_bars(bars[CODE])


def test_during_repair_accepts_delayed_arrival_but_not_stale_or_future_book():
    now = CLOSES + timedelta(seconds=2)
    assert r.late_stream_book_ok(book(CLOSES - timedelta(seconds=3)), CODE, now, OPENS)
    assert not r.late_stream_book_ok(book(CLOSES - timedelta(seconds=11)), CODE, now, OPENS)
    assert not r.late_stream_book_ok(book(now + timedelta(seconds=1)), CODE, now, OPENS)
    assert not r.late_stream_book_ok(book(now, "NAS"), CODE, now, OPENS)


def test_missing_chart_ahead_of_still_usable_earlier_rank_books():
    now = CLOSES + timedelta(seconds=2)
    chart = r.verified_bars({"output2": minute_rows()},OPENS,CLOSES)
    codes = ["DNYSAAA","DNYSBBB","DNYSCCC",CODE]
    bars = dict.fromkeys(codes,chart) | {CODE:{}}
    asks = {c:book(CLOSES-timedelta(seconds=3)) for c in codes}
    calls = []

    def get_chart(*_):
        calls.append("missing chart")
        return chart

    def quote(*_):
        calls.append("refresh book")
        return book(now)
    out = asyncio.run(r.repair(object(), codes,bars,asks,{},set(),set(),OPENS,CLOSES,
                      lambda:now,fetch_bars=get_chart, fetch_quote=quote,parallel=1))
    assert calls[0] == "missing chart"
    assert out[CODE]["bars"] == "recovered"


def test_elapsed_budget_records_unattempted_and_stalled_separately(monkeypatch):
    monkeypatch.setattr(r, "GRACE", timedelta(milliseconds=30))
    codes = [CODE,"DNYSNEXT"]
    bars = {code:{} for code in codes}
    def chart(*_):
        import time
        time.sleep(.09)
        return {}
    out=asyncio.run(r.repair(object(),codes,bars,{}, {},set(),set(),OPENS,CLOSES,
             lambda:CLOSES,fetch_bars=chart,fetch_quote=lambda *_:{},parallel=1))
    assert out[CODE]["bars"] == "deadline"
    assert out["DNYSNEXT"]["bars"] == "budget_not_started"
    assert out["DNYSNEXT"]["bars_attempts"] == 0
