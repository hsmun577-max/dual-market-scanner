from datetime import datetime, timedelta
from unittest.mock import Mock, patch

import kis_intraday as k
import scanner
from backtest_intraday import replay
from telegram_symbol_bot import TelegramError, serve

AT = datetime(2026, 11, 24, 9, 25, tzinfo=k.KST)


def sample():
    candles = [(9990, 10000, 9980, 9990, 100),
               (9990, 10000, 9980, 9995, 100),
               (9990, 10035, 9990, 10030, 240),
               (10031, 10040, 10028, 10036, 160),
               (10036, 10044, 10035, 10042, 135)]
    bars = {i: dict(open=o, high=h, low=l, close=c, volume=v, trade_value=c*v)
            for i, (o, h, l, c, v) in enumerate(candles)}
    quote = dict(bid=10040, ask=10045, spread_pct=.05,
                 event_time=(AT-timedelta(seconds=2)).isoformat())
    context = [dict(kind=kind, market="KRX", symbol="*", assessment=status,
                    available_at=(AT-timedelta(minutes=1)).isoformat())
               for kind, status in [("market", "supportive"), ("event", "clear")]]
    company = dict(price_indicators={"market_above_ma20": True, "price": 10000})
    return bars, quote, context, company


def test_a_resistance_hold_can_buy_without_a_pullback_but_still_needs_context():
    bars, quote, context, company = sample()
    assert k.evaluate_first_pullback(bars, quote, AT, 100)[1] is None
    with patch.object(k, "build_company_forecast", return_value=dict(composite_score=75, base_price=10700)):
        status, row = k.evaluate_candidate(bars, quote, AT, "KRX", "005930", context, False,
                                           company=company, volume_baseline=100,
                                           require_pullback=True, allow_resistance_hold=True)
        assert status == "buy_signal"
        assert company["intraday_entry_rule"] == "resistance_hold"
        assert row[4] == 10050
        assert k.evaluate_candidate(bars, quote, AT, "KRX", "005930", [], False,
                                    company=company, volume_baseline=100, require_pullback=True,
                                    allow_resistance_hold=True)[0] == "missing_market"


def test_actionable_opening_breakout_needs_real_same_slot_history():
    bars, quote, context, company = sample()
    options = dict(company=company, require_pullback=True, allow_resistance_hold=True)
    # No matched sample: the breakout can look strong only compared to today's quiet open.
    assert k.evaluate_resistance_hold(bars, quote, AT)[1] is not None
    status, row = k.evaluate_candidate(bars, quote, AT, "KRX", "005930", context, False,
                                       **options)
    assert (status, row) == ("historical_volume_unverified", None)
    # Against the actual matched slot, the apparent breakout is only half normal.
    status, row = k.evaluate_candidate(bars, quote, AT, "KRX", "005930", context, False,
                                       volume_baseline=2 * bars[2]["volume"], **options)
    assert (status, row) == ("no_confirmed_breakout", None)


def test_resistance_path_refuses_lost_support_chase_or_missing_tape():
    bars, q, _, _ = sample()
    assert k.evaluate_resistance_hold(bars, {**q, "ask": 10060}, AT, 100)[2] is None
    assert k.evaluate_resistance_hold(bars, {**q, "bid": 9990}, AT, 100)[2] is None
    bars[4]["trade_value"] = None
    assert k.evaluate_resistance_hold(bars, q, AT, 100)[2] is None


def test_resistance_path_replay_uses_the_same_entry_cap_and_live_decision():
    bars, q, _, _ = sample()
    row = dict(market="KRX", symbol="005930", asset_class="stock", signal_at=AT.isoformat(),
               daily_eligible=True, entry_rule="resistance_hold", volume_baseline=100,
               bars=[dict(bar, start=(AT-timedelta(minutes=25-5*i)).isoformat())
                     for i, bar in bars.items()],
               quotes=[dict(at=q["event_time"], bid=q["bid"], ask=q["ask"]),
                       dict(at=(AT+timedelta(seconds=1)).isoformat(), bid=10045, ask=10051)],
               entry_decision="buy_signal")
    assert replay(row, 10, exit_mode="policy", confirm_resistance_hold=True)["status"] == "missing_entry_quote"
    row["entry_decision"] = "missing_market"
    assert replay(row, 10, exit_mode="policy", confirm_resistance_hold=True)["status"] == "missing_market"


def test_confirmed_delivery_and_expired_status_are_not_confused():
    class Clock(datetime):
        @classmethod
        def now(cls, tz=None):
            return dt.astimezone(tz) if tz else dt

    row = ("005930", 2.4, .05, 10042, 10050, 9748.5, None)
    company = {"005930": {"forecast": {"composite_score": 75}, "intraday_entry_rule": "resistance_hold"}}
    dt = AT + timedelta(seconds=8)
    with patch.object(k, "datetime", Clock), patch.object(k, "SENT_INTRADAY", set()), \
            patch.object(k.requests, "post", return_value=Mock(status_code=200, json=lambda: {"ok": True})) as post:
        sent = k.notify("KRX", [row], AT, "example-token", "example-chat", company)
        assert sent["sent"] and sent["actionable_buys"] == 1
        msg = post.call_args.kwargs["json"]["text"]
        assert "진입 상한 10,050원" in msg and "손절 " in msg and "목표 " in msg
        assert "초반 고점 돌파 후 지지" in msg
    dt = AT + timedelta(seconds=31)
    with patch.object(k, "datetime", Clock), patch.object(k, "SENT_INTRADAY", set()), \
            patch.object(k.requests, "post", return_value=Mock(status_code=200, json=lambda: {"ok": True})) as post:
        sent = k.notify("KRX", [row], AT, "example-token", "example-chat", company)
        assert sent["sent"] and sent["actionable_buys"] == 0
        msg = post.call_args.kwargs["json"]["text"]
        assert "매수 보류" in msg and "진입 상한" not in msg


def test_no_signal_labels_missing_inputs_and_preserves_sell_notifications():
    missing = k.brief_intraday_message("KRX", [], AT, {}, {"missing_quote": 3})
    zero = k.brief_intraday_message("KRX", [], AT, {}, {"no_confirmed_breakout": 3})
    assert "필수 입력 검증 실패" in missing and "호가 미확인 3" in missing
    assert "조건 충족 없음" in zero and "no_confirmed_breakout" not in zero
    summary = scanner.brief_preopen_message(
        {"exit_watch_lines": ["🔴 매도 신호 · 체결 미확인", "• 예시 (005930) · 손절"], "results": [],
         "buy_evaluation": {"decision_completed": 7}}, "KR")
    assert "7종목 판정" in summary and "매도 신호" in summary


def test_polling_outage_is_not_reported_as_an_empty_success(capsys):
    import pytest
    bot = Mock()
    bot.updates.side_effect = TelegramError("Telegram getUpdates HTTP 409")
    with pytest.raises(TelegramError, match="조회 실패"):
        serve(bot, Mock(), window=30)
    assert "unavailable" in capsys.readouterr().out


def test_theme_watch_requires_a_fresh_prior_high_retest_and_preserves_risk_controls():
    bars, quote, context, company = sample()
    company['filing_status'] = 'checked'
    company['price_indicators'].update(overheated=True, data_date='2026-11-23')
    options = dict(company=company, volume_baseline=100, require_pullback=True,
                   allow_resistance_hold=True, theme_observation=True)
    args = (bars, quote, AT, 'KRX', '005930', context, False)
    with patch.object(k, 'build_company_forecast',
                      return_value=dict(composite_score=75, base_price=10700)):
        assert k.evaluate_candidate(*args, **options) == ('theme_prior_high_unverified', None)
        assert k.evaluate_candidate(*args, prior_highs=(10030,), **options) == (
            'theme_prior_high_not_held', None)
        assert k.evaluate_candidate(*args, prior_highs=(9950,), **options) == (
            'theme_prior_high_not_held', None)
        assert k.evaluate_candidate(*args, prior_highs=(10000,), **options)[0] == 'buy_signal'
        assert company['price_indicators']['overheated'] is True
        company['price_indicators']['volatility_20d'] = .08
        assert k.evaluate_candidate(*args, prior_highs=(10000,), **options) == (
            'strategy_market_mismatch', None)
        company['filing_status'] = 'unavailable'
        assert k.evaluate_candidate(*args, prior_highs=(10000,), **options) == (
            'theme_entry_evidence_unverified', None)


def test_over_ten_is_not_a_buy_without_a_fresh_next_session_continuation_setup():
    from surge_continuation import above_gain_cap

    assert not above_gain_cap(10950, 10000)
    assert not above_gain_cap(11000, 10000)
    assert above_gain_cap(11001, 10000)
    bars, quote, context, company = sample()
    company['price_indicators'].update(
        price=9100, data_date='2026-11-23', average_turnover_20d=8e9,
        volume=600_000, volume_ratio=1.5, ma20=8900, ma60=8700,
        return_5d=.05, return_20d=.10, relative_strength=.03)
    company['filing_status'] = 'checked'
    base = (bars, quote, AT, 'KRX', '005930', context, False)
    opts = dict(company=company, volume_baseline=100, require_pullback=True,
                allow_resistance_hold=True, enforce_gain_cap=True, prior_highs=(10000,))
    catalyst = dict(eligible=True, kind='contract', source='https://dart.fss.or.kr/verified',
                    observed_at=(AT-timedelta(hours=1)).isoformat())
    with patch.object(k, 'build_company_forecast', return_value=dict(composite_score=75, base_price=10700)), \
         patch('catalyst_track.confirmed_catalyst', return_value={}) as confirmed:
        assert k.evaluate_candidate(*base, **opts) == ('continuation_catalyst_unverified', None)
        confirmed.return_value = catalyst
        assert k.evaluate_candidate(*base, **opts)[0] == 'buy_signal'
        assert company['continuation']['next_session'] == '2026-11-25'
        assert not company['continuation']['probability_calibrated']
        assert k.evaluate_candidate(*base, **{**opts, 'volume_baseline': None}) == (
            'historical_volume_unverified', None)
        confirmed.return_value = dict(catalyst, observed_at=(AT-timedelta(days=2)).isoformat())
        assert k.evaluate_candidate(*base, **opts) == ('continuation_catalyst_unverified', None)
        assert 'continuation' not in company
        confirmed.return_value = catalyst
        company['price_indicators']['volume_ratio'] = 1.19
        assert k.evaluate_candidate(*base, **opts) == ('continuation_previous_volume', None)
        company['price_indicators']['volume_ratio'] = 1.5
        company['price_indicators']['average_turnover_20d'] = 3.99e9
        assert k.evaluate_candidate(*base, **opts) == ('continuation_liquidity', None)
        company['price_indicators']['average_turnover_20d'] = 8e9
        bars[4]['volume'] = 75
        assert k.evaluate_candidate(*base, **opts) == ('continuation_demand_unconfirmed', None)


def test_impulse_route_requires_live_retest_and_does_not_override_ten_percent_gate():
    bars, quote, context, company = sample()
    company['price_indicators'].update(
        price=9900, data_date='2026-11-23', average_turnover_20d=8e9, overheated=True,
        volume=600_000, volume_ratio=.6, ma20=8900, ma60=9100,
        return_5d=.05, return_20d=.10, relative_strength=.03)
    company['filing_status'] = 'checked'
    args = (bars, quote, AT, 'KRX', '005930', context, False)
    opts = dict(company=company, volume_baseline=100, require_pullback=True,
                allow_resistance_hold=True, enforce_gain_cap=True,
                impulse_setup={'trigger': 10000, 'reference_close': 9900})
    with patch.object(k, 'build_company_forecast', return_value=dict(composite_score=75, base_price=10700)), \
         patch('catalyst_track.confirmed_catalyst', return_value={}):
        status, row = k.evaluate_candidate(*args, **opts)
        assert status == 'buy_signal' and '재돌파' in row[-1][1]
        assert k.evaluate_candidate(*args, **{**opts, 'volume_baseline': 480})[1] is None
        assert k.evaluate_candidate(*args, **{**opts, 'impulse_setup': {
            'trigger': 10030, 'reference_close': 9900}}) == ('impulse_retest_unconfirmed', None)
        company['price_indicators']['average_turnover_20d'] = 3.99e9
        assert k.evaluate_candidate(*args, **opts) == ('impulse_liquidity', None)
        company['price_indicators'].update(price=9100, average_turnover_20d=8e9, volume_ratio=1.5)
        opts['impulse_setup']['reference_close'] = 9100
        assert k.evaluate_candidate(*args, prior_highs=(10000,), **opts) == (
            'continuation_catalyst_unverified', None)


def test_alert_user_can_distinguish_actionable_price_and_missing_data():
    row = ("DNASABCD", 2.4, .05, 99, 100, 97, (106, "급락 뒤 회복·고점 돌파 지지"))
    company = {row[0]: {"forecast": {"composite_score": 75}}}
    live = k.brief_intraday_message("US-open", [row], AT, company)
    deadline = (AT + timedelta(seconds=30)).astimezone(k.KST)
    assert f"한국시간 {deadline:%m/%d %H:%M:%S}까지" in live
    assert "새 매도호가가 진입 상한 이하면 지정가 검토" in live
    assert "상한 초과·호가 미확인·시간 만료 시 매수 보류" in live
    assert "급락 뒤 회복·고점 돌파 지지" in live
    assert "주당 손절 거리 $3.00" in live and "2.0:1 (비용 제외)" in live
    expired = k.brief_intraday_message("US-open", [row], AT, company, expired=True)
    assert "이 메시지로 매수하지 말고" in expired and "$100.00" not in expired
    missing = k.brief_intraday_message("NXT", [], AT, counts={
        "missing_pullback_bars": 8, "no_confirmed_breakout": 6})
    assert "감시 14종목" in missing and "재판정 대상 8종목" in missing
    assert "지금 매수할 확정 신호는 없어요" in missing


def test_telegram_reports_saved_data_holds_separately_from_rejected_candidates():
    decisions = {"DNYSORCL": "stale_quote", "DAMSSPUS": "missing_pullback_bars",
                 "DAMSSNDG": "missing_pullback_bars", "DNASNVDA": "no_confirmed_breakout"}
    counts = {"stale_quote": 1, "missing_pullback_bars": 2, "no_confirmed_breakout": 1}
    response = Mock(status_code=200, json=lambda: {"ok": True})
    with patch.object(k, "intraday_delivery_status", return_value=(True, "test")), \
            patch.object(k.requests, "post", return_value=response) as post:
        result = k.notify("US-early", [], AT, "example-token", "example-chat",
                          counts=counts, watch_decisions=decisions)
    assert result["sent"] and result["confirmed_buys"] == 0
    msg = "\n".join(c.kwargs["json"]["text"] for c in post.call_args_list)
    buy_section = msg.split("④ 매수 신호", 1)[1].split("⑤ 관찰 대상", 1)[0]
    assert "재판정 대상 3종목" in buy_section
    assert "ORCL: 최신 호가 미확인" in buy_section
    assert "SPUS, SNDG: 체결봉 확인 안 됨" in buy_section
    assert "NVDA" not in buy_section and "NVDA" in msg
    assert msg.count("ORCL") == msg.count("SPUS") == msg.count("SNDG") == 1


def test_gap_summary_limits_names_and_never_guesses_symbol_or_status():
    lines, summarized = k.intraday_data_gap_lines("US-open", {
        "BAD": "missing_quote", "DNASA": "stale_quote",
        "DNYSB": "missing_quote", "DNASC": "no_confirmed_breakout",
    }, limit=1)
    assert lines == ["• A: 최신 호가 미확인", "• 외 1종목"]
    assert summarized == {"DNASA"}


def test_only_confirmed_catalyst_with_same_clock_volume_unlocks_1_6x():
    def verdict(volume, *, event, baseline=100, bid=None, extra=None):
        bars, quote, context, company = sample()
        bars[2].update(volume=volume, trade_value=bars[2]["close"]*volume)
        if bid is not None:
            quote.update(bid=bid)
        with patch("catalyst_track.confirmed_catalyst", return_value={"eligible": event}), \
                patch.object(k, "build_company_forecast", return_value=dict(composite_score=75, base_price=10700)):
            status, row = k.evaluate_candidate(bars, quote, AT, "KRX", "005930", context, False,
                           company=company, volume_baseline=baseline, require_pullback=True,
                           allow_resistance_hold=True, **(extra or {}))
        return status, row, company["intraday_volume_floor"]
    accepted, row, floor = verdict(160, event=True)
    assert accepted == "buy_signal" and row[1] == floor == 1.6
    assert verdict(159, event=True)[0] != "buy_signal"
    assert verdict(199, event=False) == ("no_confirmed_breakout", None, 2.)
    assert verdict(200, event=False)[0] == "buy_signal"
    assert verdict(160, event=True, baseline=None)[0] == "historical_volume_unverified"
    assert verdict(160, event=True, bid=9990)[0] != "buy_signal"
    assert verdict(160, event=True, extra={"continuation_watch": True})[2] == 2.0


def test_replay_and_watch_use_the_recorded_catalyst_floor_not_legacy_two():
    bars, q, _, _ = sample()
    bars[2].update(volume=160, trade_value=bars[2]["close"]*160)
    row = dict(market="KRX", symbol="005930", asset_class="stock", signal_at=AT.isoformat(),
               daily_eligible=True, entry_rule="resistance_hold", volume_baseline=100,
               bars=[dict(bar, start=(AT-timedelta(minutes=25-5*i)).isoformat())
                     for i, bar in bars.items()],
               quotes=[dict(at=q["event_time"], bid=q["bid"], ask=q["ask"])],
               entry_decision="buy_signal")
    assert replay(row, 10, confirm_resistance_hold=True)["status"] == "no_confirmed_breakout"
    row["entry_volume_floor"] = 1.6
    assert replay(row, 10, confirm_resistance_hold=True)["status"] == "missing_entry_quote"
    audit = k.entry_gate_audit(bars,q,AT,100,"supported",volume_floor=1.6)
    assert audit["slot_3_volume_passed"] is True and audit["slot_3_volume_2x"] is False
    bars[2]["volume"] = 159
    audit = k.entry_gate_audit(bars,q,AT,100,"supported",volume_floor=1.6)
    result = k.named_watch_lines("KRX", {"005930":"no_confirmed_breakout"}, {"005930":audit},
                               {}, {}, {}, set())
    assert "기준 1.6배" in result[1] and "1.6배" in result[2]


def test_nxt_pending_recovery_does_not_send_unverified_only_status(monkeypatch):
    monkeypatch.setattr(k, "intraday_delivery_status", lambda *a: (True, "accepted_window"))
    response = Mock(status_code=200, json=lambda: {"ok": True})
    with patch.object(k.requests, "post", return_value=response) as post:
        report = k.notify("NXT", [], AT, "test-token", "test-chat", recovery_pending=True,
                          counts={"missing_quote": 1}, watch_decisions={"005930": "missing_quote"})
    assert not report["sent"] and report["recovery_pending"] and report["confirmed_buys"] == 0
    assert report["reason"] == "no_verified_decision"
    post.assert_not_called()
