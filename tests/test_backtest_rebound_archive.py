from backtest_rebound_archive import compare


def test_archived_rebound_uses_only_preopen_plan_and_same_five_session_path():
    strategy = "bottom_rebound"
    plan = dict(status="conditional_buy", strategy=strategy, gap_reference_price=100,
                generated_at="2026-12-06T22:00:00+00:00", expires_session="2026-12-07")
    row = dict(market="US", symbol="EXAMPLE", asset_type="stock", plan=plan)
    paths = [("07", 100, 121, 80, 100), ("08", 93, 98, 91, 96),
             ("09", 100, 110, 96, 106), ("10", 106, 112, 105, 109),
             ("11", 110, 113, 108, 111)]
    inputs = [dict(generated_at="2026-12-07T13:00:00+00:00", plans=[row])]+[
        dict(generated_at=f"2026-12-{day}T22:00:00+00:00", prices={"US": {
            "EXAMPLE": [f"2026-12-{day}", o,h,l,c]}})
        for day,o,h,l,c in paths
    ]
    result = compare(inputs, "2026-12-07", "2026-12-11")
    assert result["simulated_pairs"] == 1
    detail = result["details"][0]
    assert detail["exit"] == "stop_loss"
    assert detail["protected_gross"] == 93/98-1  # Gap through the stop on day 2.
    assert detail["baseline_gross"] == 111/98-1
    # Identical strategy appearing for the first time after the open is not a candidate.
    inputs[0]["generated_at"] = "2026-12-07T15:00:00+00:00"
    result = compare(inputs, "2026-12-07", "2026-12-11")
    assert result["simulated_pairs"] == 0
    assert result["counts"]["not_archived_before_open"] == 1
