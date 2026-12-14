from datetime import datetime, timedelta, timezone
from threading import Event
from unittest.mock import Mock
from zoneinfo import ZoneInfo

import pytest

import kr_premarket
import preopen_delivery
import scanner

KST = ZoneInfo("Asia/Seoul")


def test_nxt_uses_trade_hours_not_order_hours_or_krx_open():
    def check(day, hour, minute):
        return kr_premarket.session_of(datetime(2026,11,day,hour,minute,tzinfo=KST))
    assert check(24,8,49) == "nxt_premarket"
    assert check(24,8,50) is None
    assert check(24,15,39) is None
    assert check(24,15,40) == "nxt_after_hours"
    assert check(19,8,25) is None
    assert check(19,15,40) is None
    assert check(19,16,40) == "nxt_after_hours"


def test_quote_returning_after_nxt_close_is_not_labelled_as_premarket(monkeypatch):
    import industry_flow
    now = datetime(2026,12,14,8,49,59,tzinfo=KST)
    clock = Mock(side_effect=[now, now+timedelta(seconds=2)])
    fetch = Mock(return_value=dict(stck_prpr="1200",prdy_ctrt="5.0"))
    monkeypatch.setattr(industry_flow, "Client", object)
    monkeypatch.setattr(kr_premarket, "_inquire", fetch)
    rows = kr_premarket._default_quotes(["005930","000660"],now,clock=clock)
    assert rows["005930"]["error"] == "outside_trade_session"
    fetch.assert_called_once()


def test_optional_provider_cannot_hold_send_clock():
    before = datetime(2026,12,14,8,44,tzinfo=KST)
    freeze = before + timedelta(minutes=5)
    current = [before]
    started, release = Event(), Event()
    def blocking():
        started.set()
        release.wait(3)
    def sleep(seconds):
        assert started.wait(1)
        current[0] += timedelta(seconds=seconds)
    try:
        values, status = preopen_delivery.prepare_optional(
            {"indefinite":(before,blocking)},freeze,clock=lambda:current[0],sleep=sleep)
        assert current[0] == freeze
        assert values == {} and status == {"indefinite":"not_ready_before_deadline"}
    finally:
        release.set()


def test_0850_report_carries_fresh_preclose_nxt_snapshot_only():
    target = datetime(2026,12,14,8,50,tzinfo=KST)
    def report(minutes):
        return dict(checked_at=(target-timedelta(minutes=minutes)).isoformat(),
                    covered=2,previous_session="2026-12-11")
    assert preopen_delivery.matching_opening_snapshot(report(6),target,"2026-12-11")
    assert not preopen_delivery.matching_opening_snapshot(report(21),target,"2026-12-11")
    assert not preopen_delivery.matching_opening_snapshot(report(0),target,"2026-12-11")


def test_partial_telegram_acceptance_survives_failure_without_retry(monkeypatch):
    for key in ("TELEGRAM_BOT_TOKEN","TELEGRAM_CHAT_ID"):
        monkeypatch.setenv(key,"test")
    monkeypatch.setattr(scanner,"delivery_status",lambda *a:(True,"within_preopen_window"))
    monkeypatch.setattr(scanner,"brief_preopen_message",lambda *a:"test")
    monkeypatch.setattr(scanner,"split_telegram_text",lambda *a:["first","second"])
    transport=Mock(side_effect=[Mock(status_code=200,json=lambda:{"ok":True}),Mock(status_code=500)])
    monkeypatch.setattr(scanner.requests,"post",transport)
    with pytest.raises(scanner.TelegramDeliveryError) as raised:
        scanner.send_telegram_summary({},brief=True)
    assert raised.value.delivery["parts_sent"] == 1
    assert not raised.value.delivery["sent"] and transport.call_count == 2
