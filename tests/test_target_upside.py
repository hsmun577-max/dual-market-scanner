from datetime import date, timedelta

import target_upside as tu


def bars_up(n=260, start=10_000.0, step=10.0, volume=1_000_000.0, spread=0.01, low_spread=None):
    first = date(2026, 1, 1)
    out = []
    for i in range(n):
        c = start + step * i
        out.append((first + timedelta(days=i), c, c * (1 + spread), c * (1 - (low_spread or spread)), c, volume))
    return out


def with_old_high(bars, high):
    bars = list(bars)
    d, o, h, l, c, v = bars[-100]
    bars[-100] = (d, o, high, l, c, v)
    return bars


def test_uptrend_with_room_to_a_prior_high_is_a_candidate():
    bars = with_old_high(bars_up(), 14_000)
    pick, reason = tu.assess(bars, {"composite_score": 60}, floor=53)
    assert reason is None and pick["target"] == 14_000 and pick["upside_pct"] >= 5
    assert pick["stop_price"] == round(pick["close"] * 0.97)


def test_score_trend_volatility_and_40eok_refusals():
    good = with_old_high(bars_up(), 14_000)
    assert tu.assess(good, {"composite_score": 50}, floor=53)[1] == "score_below_floor"
    assert tu.assess(good, None, floor=53)[1] == "score_below_floor"
    wild = with_old_high(bars_up(low_spread=0.08), 14_000)
    assert tu.assess(wild, {"composite_score": 60}, floor=53)[1] == "too_volatile_for_stop"
    thin = with_old_high(bars_up(volume=100), 14_000)
    assert tu.assess(thin, {"composite_score": 60}, floor=53)[1] == "below_40eok"
    down = list(reversed(bars_up()))
    down = [(bars_up()[i][0],) + down[i][1:] for i in range(len(down))]
    assert tu.assess(down, {"composite_score": 60}, floor=53)[1] == "not_uptrend"


def test_forecast_base_price_caps_the_target():
    bars = with_old_high(bars_up(), 14_000)
    close = bars[-1][4]
    pick, _ = tu.assess(bars, {"composite_score": 60, "base_price": close * 1.06}, floor=53)
    assert pick["target"] == round(close * 1.06)
    assert tu.assess(bars, {"composite_score": 60, "base_price": close * 1.04}, floor=53)[1] == "upside_below_5pct"


def test_run_skips_stale_bars_and_repeats_and_alert_is_labelled():
    bars = with_old_high(bars_up(), 14_000)
    day = bars[-1][0]
    rows = [{"symbol": "000001.KS", "name": "가", "company_forecast": {"composite_score": 60}}]
    state = {}
    picks = tu.run(rows, {"000001.KS": bars}, day, state, lambda row: 53)
    assert [p["symbol"] for p in picks] == ["000001.KS"]
    assert tu.run(rows, {"000001.KS": bars}, day, state, lambda row: 53) == []  # sent within 14 days
    assert tu.run(rows, {"000001.KS": bars}, day + timedelta(days=1), {}, lambda row: 53) == []  # stale
    text = "\n".join(tu.alert_lines(picks))
    assert "목표가 상승 후보" in text and "기존 매수 전략과 별개" in text and "손절 -3%" in text


def test_a_big_up_day_is_kept_when_the_target_is_still_far_enough():
    bars = with_old_high(bars_up(n=261), 16_000)
    prev = bars[-2][4]
    bars[-1] = (bars[-1][0], prev, prev * 1.09, prev, prev * 1.09, 1_000_000.0)
    pick, reason = tu.assess(bars, {"composite_score": 60}, floor=53)
    assert reason != "surge_day"
    assert reason in (None, "too_volatile_for_stop")
