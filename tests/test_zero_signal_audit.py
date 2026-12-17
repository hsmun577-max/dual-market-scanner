from zero_signal_audit import full, live, mail_status, volume_sensitivity


def test_partial_live_scope_never_conflates_unrated_no_signal_and_conflicts():
    row = live({"A": "stale_quote", "B": "catalyst_rejected"}, {},
               assigned=["A", "B", "C"], conflicts={"B": {"blocked_by": "catalyst_rejected"}})
    assert row["data_blocks"] == {"stale_quote": 1}
    assert row["no_decision_record"] == 1
    assert row["buy_signals"] == 0 and not row["marketwide_opportunity_absence_established"]
    assert set(row["strategy_conflicts"]) == {"B"}
    assert live({}, {}, assigned=[])["state"] == "no_decision_records"


def test_daily_is_not_intraday_even_if_conditional_candidate_present():
    row = full({"KR": {"fresh": 3885}}, {"KR": {"entry_research_pool": 2733}},
               {"KR": {"evaluated": 31, "counts": {"conditional_buy": 1}}})["KR"]
    assert row["live_decision"] == "not_run_by_full_daily_scan"
    assert row["outcomes"]["conditional_buy"] == 1


def test_archive_volume_only_counterfactual_can_admit_no_breakouts():
    gate = dict(complete_bars=True, same_slot_baseline=True, quote_age_ok=True,
                spread_ok=True, same_slot_volume=1.55, slot_3_break=False)
    out = volume_sensitivity({"A": gate, "B": dict(gate, quote_age_ok=False, slot_3_break=True)})
    assert out["paired"] == out["not_paired"] == 1
    assert out["grid"][1] == {"floor": 1.4, "volume_gate": 1, "volume_and_breakout": 0}
    assert not out["profitability_evaluated"]


def test_acceptance_not_inferred():
    assert mail_status({"sent": True, "parts_sent": 1}) == "accepted_by_telegram"
    assert mail_status({"suppressed_by_gate": True}) == "not_attempted_delivery_gate"
    assert mail_status({"sent": False, "parts_sent": 1}) == "partial_acceptance"


def test_technical_conflict_shadow_uses_ordinary_floor(monkeypatch):
    from datetime import datetime, timezone
    import catalyst_track
    import kis_intraday

    monkeypatch.setattr(catalyst_track, "confirmed_catalyst", lambda *_: {"eligible": True})
    thresholds = []
    def reject(*args, **kwargs):
        thresholds.append(kwargs["volume_floor"])
        return "no_confirmed_breakout", None, None
    monkeypatch.setattr(kis_intraday, "evaluate_first_pullback", reject)
    for technical_only_shadow in (False, True):
        kis_intraday.evaluate_candidate({}, {"ask": 10000}, datetime.now(timezone.utc),
                                        "KRX", "005930", [], False,
                                        company={"name": "삼성전자"}, volume_baseline=100,
                                        require_pullback=True, volume_alert_pilot=True,
                                        technical_only_shadow=technical_only_shadow)
    assert thresholds == [1.6, 2.0]
