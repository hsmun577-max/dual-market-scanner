from replay_gate_removals import analyze


def test_remove_one_gate_without_bypassing_risk_or_guessing_outcomes():
    core = dict(complete_bars=True, same_slot_baseline=True, quote_age_ok=True,
                spread_ok=True, context="supported")
    rows = dict(
        just_volume=dict(core, slot_3_break=True, slot_3_volume_2x=False),
        just_break=dict(core, slot_3_break=False, slot_3_volume_passed=True, slot_3_volume_2x=False),
        both=dict(core, slot_3_break=False, slot_3_volume_2x=False),
        stale_quote=dict(core, quote_age_ok=False, slot_3_break=True, slot_3_volume_2x=False),
        unknown=dict(core, slot_3_break=None, slot_3_volume_2x=False))
    r = analyze({"entry_gates":rows})
    assert r["one_at_a_time_additional_measured_gate_passes"] == {"slot_3_break":1,"slot_3_volume":1}
    assert r["counterfactual_buy_count"] is None and r["net_return"] is None
    assert r["stages"]["core_unverified_or_not_passed"] == 1
