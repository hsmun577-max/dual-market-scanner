import json
from datetime import datetime
from unittest.mock import Mock

import pytest

import kis_intraday as k


@pytest.mark.parametrize("market,ticker,code", [("KRX","005930","005930"), ("US-early","RBLX","DNYSRBLX")])
def test_names_and_next_steps_sent_even_when_no_buys(monkeypatch, market, ticker, code):
    at = datetime(2026, 12, 14, 10, 50, tzinfo=k.KST)
    monkeypatch.setattr(k, "intraday_delivery_status", lambda *a: (True, "test"))
    monkeypatch.setattr(k, "SENT_INTRADAY", set())
    send = Mock(return_value=Mock(status_code=200, json=lambda: {"ok": True}))
    monkeypatch.setattr(k.requests, "post", send)
    catalyst = {"rows": {code: dict(name="예시 회사", why="공급계약 확인", volume_ratio=1.25)}} if market=="KRX" else None
    r = k.notify(market, [], at, "test", "chat", counts={"no_confirmed_breakout":1},
                 watch_decisions={code:"no_confirmed_breakout"}, catalyst_watch=catalyst,
                 watch_audit={code:dict(slot_3_break=False, same_slot_volume=1.35,slot_3_volume_2x=False)})
    payload = send.call_args.kwargs["json"]
    msg = payload["text"]
    encoded = msg.encode("utf-16-le")
    bold = [encoded[2*e["offset"]:2*(e["offset"]+e["length"])].decode("utf-16-le")
            for e in payload["entities"]]
    assert len(bold) == 1
    assert f"• {bold[0]}" in msg
    if catalyst:
        assert bold == ["예시 회사"]
    assert r["sent"] and not r["actionable_buys"]
    assert "⑤ 관찰 대상" in msg and ticker in msg
    assert "초반 고점 미돌파" in msg and "1.35배(기준 2배)" in msg
    assert "매수 재판정" in msg and "고점 돌파 후 지지" in msg
    if catalyst:
        assert "동시간 거래량 1.25배" in msg and "공급계약 확인" in msg
        assert msg.count(ticker) == 1


def test_unavailable_quote_is_not_a_strategy_rejection():
    lines=k.named_watch_lines("US-early", {"DNYSRBLX":"missing_quote"}, {}, {}, {}, {}, ())
    assert "RBLX" in lines[0] and "호가 미확인" in lines[1]
    assert "최신 매수·매도 호가" in lines[2]


def test_absent_corrupt_or_unacknowledged_early_signal_never_blocks_late(tmp_path):
    path=tmp_path/"early.json"
    rows=[("DNYSRBLX",2.1,.1,100,100,97,None)]
    for data in ("garbage", json.dumps({"date":"2026-12-14","candidates":rows}),
                 json.dumps({"date":"2026-12-14","actionable_sent":False,"candidates":rows})):
        path.write_text(data)
        assert k.filter_us_updates(rows,"2026-12-14",path)==rows
    path.write_text(json.dumps({"date":"2026-12-14","actionable_sent":True,"candidates":rows}))
    assert k.filter_us_updates(rows,"2026-12-14",path)==[]


def test_telegram_rejection_has_receipt_without_credentials(monkeypatch,tmp_path):
    monkeypatch.chdir(tmp_path)
    monkeypatch.setattr(k, "intraday_delivery_status", lambda *a: (True, "test"))
    monkeypatch.setattr(k.requests,"post",Mock(return_value=Mock(status_code=429)))
    at=datetime(2026,12,14,10,50,tzinfo=k.KST)
    with pytest.raises(RuntimeError,match="HTTP 429"):
        k.notify("US-early",[],at,"secret-example","private-chat",
                 watch_decisions={"DNYSRBLX":"missing_quote"})
    raw=(tmp_path/"US-early-delivery.json").read_text()
    assert "secret-example" not in raw and "private-chat" not in raw
    assert json.loads(raw)["reason"]=="telegram_http_429"
    assert json.loads(raw)["parts_sent"]==0


@pytest.mark.parametrize("first", ["connect", "rate_limit"])
def test_telegram_retries_only_explicit_nonacceptance(monkeypatch, first):
    monkeypatch.setattr(k, "intraday_delivery_status", lambda *a: (True, "test"))
    delay = Mock()
    monkeypatch.setattr(k, "sleep", delay)
    first_result = (k.requests.ConnectTimeout("secret-url") if first == "connect" else
                    Mock(status_code=429, **{"json.return_value": {"parameters": {"retry_after": 2}}}))
    post = Mock(side_effect=[first_result, Mock(status_code=200, **{"json.return_value": {"ok": True}})])
    monkeypatch.setattr(k.requests, "post", post)
    at = datetime(2026, 12, 14, 10, 50, tzinfo=k.KST)
    k.SENT_INTRADAY.clear()
    try:
        r = k.notify("US-late", [], at, "token", "chat")
        assert r["sent"] and r["parts_sent"] == 1 and r["requests_attempted"] == 2
        assert post.call_args_list[0] == post.call_args_list[1]
        delay.assert_called_once_with(1 if first == "connect" else 2)
    finally:
        k.SENT_INTRADAY.clear()


def test_read_timeout_not_retried_and_report_has_no_credentials(monkeypatch, tmp_path):
    monkeypatch.chdir(tmp_path)
    monkeypatch.setattr(k, "intraday_delivery_status", lambda *a: (True, "test"))
    post = Mock(side_effect=k.requests.ReadTimeout("secret-url"))
    monkeypatch.setattr(k.requests, "post", post)
    at = datetime(2026, 12, 14, 10, 50, tzinfo=k.KST)
    with pytest.raises(RuntimeError, match="telegram_read_timeout"):
        k.notify("US-late", [], at, "token", "chat")
    post.assert_called_once()
    raw = (tmp_path / "US-late-delivery.json").read_text()
    assert "secret-url" not in raw
    assert json.loads(raw)["delivery_state"] == "not_confirmed"
