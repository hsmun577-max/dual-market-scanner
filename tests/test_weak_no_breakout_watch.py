import kis_intraday as k

WEAK = {"slot_3_break": False, "same_slot_volume": 0.62, "slot_3_volume_passed": False, "slot_3_volume_floor": 2.0}


def test_no_breakout_with_volume_at_or_below_point_eight_is_not_watched():
    assert k.named_watch_lines("KRX", {"005930": "no_confirmed_breakout"}, {"005930": WEAK}, {}, {}, {}, set()) == []
    edge = dict(WEAK, same_slot_volume=0.8)
    assert k.named_watch_lines("KRX", {"005930": "no_confirmed_breakout"}, {"005930": edge}, {}, {}, {}, set()) == []


def test_other_no_breakout_cases_stay_on_the_list():
    for audit in (dict(WEAK, same_slot_volume=0.81), dict(WEAK, slot_3_break=True), {}):
        lines = k.named_watch_lines("KRX", {"005930": "no_confirmed_breakout"}, {"005930": audit}, {}, {}, {}, set())
        assert lines and lines[0].startswith("• ")


def test_a_stock_watched_for_another_reason_stays():
    catalyst = {"005930": {"name": "삼성전자", "why": "공급계약 공시", "volume_ratio": 0.5}}
    lines = k.named_watch_lines("KRX", {"005930": "no_confirmed_breakout"}, {"005930": WEAK}, {}, catalyst, {}, set())
    assert lines and "공급계약 공시" in lines[1]
    trigger = {"005930": {"name": "삼성전자", "tags": ["주도 테마"]}}
    assert k.named_watch_lines("KRX", {"005930": "no_confirmed_breakout"}, {"005930": WEAK}, {}, {}, trigger, set())
