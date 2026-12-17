import copy

from candidate_budget_shadow import compare
from candidate_selection import MIN_AVERAGE_TURNOVER
from economic_graph import select_analysis_candidates


def stock(i, *, avg=10_000_000_000):
    return {
        "symbol": f"{i:06d}.KS",
        "market": "KR",
        "name": f"Test {i}",
        "signal": {"score": 1},
        "indicators": {
            "price": 10_000., "volume": 2_000_000., "volume_ratio": 1.5,
            "average_turnover_20d": avg, "ma20": 9_900., "ma60": 9_800.,
            "return_5d": .05, "return_20d": .05, "relative_strength": .03,
            "obv_rising": True,
        },
        "discovery_tracks": ["initial"],
    }


def test_widened_selector_reports_added_and_blocked_candidates_without_changing_original_rows():
    rows = [stock(i) for i in range(1, 81)] + [stock(90, avg=MIN_AVERAGE_TURNOVER["KR"] - 1)]
    rows.append(stock(91))
    del rows[-1]["indicators"]["ma60"]
    baseline_rows = copy.deepcopy(rows)
    valid_events = [row["symbol"] for row in rows[:80]]
    output = compare(rows, "KR", valid_events, pinned={"000001.KS"})
    live = select_analysis_candidates(baseline_rows, "KR", valid_events, pinned={"000001.KS"})
    assert output["baseline"]["selected"] == len(live)
    assert output["widened"]["selected"] > output["baseline"]["selected"]
    assert output["added_candidates"]
    assert output["baseline"]["excluded"] == {"insufficient_liquidity": 1, "missing_indicators": 1}
    assert output["baseline"]["excluded"] == output["widened"]["excluded"]
    assert output["research_only"] and not output["profitability_evaluated"]
    assert all(row["discovery_tracks"] == ["initial"] for row in rows)
    assert all("selection_reason" not in row for row in rows)


def test_base_and_widened_empty_inputs_do_not_suggest_no_opportunity():
    output = compare([], "US", [], pinned=())
    assert output["baseline"]["selected"] == output["widened"]["selected"] == 0
    assert output["added_candidates"] == output["displaced_candidates"] == {}
    assert not output["profitability_evaluated"]


def test_daily_entry_point_keeps_same_provider_calls_and_rows(monkeypatch):
    from datetime import datetime, timezone
    from unittest.mock import patch
    import scanner

    now = datetime.now(timezone.utc)
    session = scanner.last_completed_session("KR", now).isoformat()
    rows = [stock(i) for i in range(1, 20)]
    for row in rows:
        row["indicators"]["data_date"] = session
    report = {"results": rows, "sectors": [], "full_market_scan": True,
              "price_freshness": {"KR": {"expected_session": session}}}
    baseline = copy.deepcopy(report)
    monkeypatch.delenv("SCANNER_CANDIDATE_BUDGET_SHADOW", raising=False)
    with patch("kis_intraday.company_context", return_value=({}, [])) as context, \
         patch("event_impact_analysis.world_events", return_value=([], [])), \
         patch("economic_graph.load_profiles", return_value={}), \
         patch("issuer_catalyst_discovery.discover", return_value={"items": []}), \
         patch("sector_catalyst_watch.attach"), patch("scheduled_event_watch.attach"), \
         patch("after_close_watch.window", return_value=None), \
         patch("scanner.quality_watch_research"), patch("mid_term_watch.attach"), \
         patch("nonchart_evidence.attach_candidate_evidence"), \
         patch("nonchart_evidence.attach_supply_lead_watch"), patch("issuer_surge_watch.attach"), \
         patch("thematic_evidence.collect",return_value={"requested":0,"checked":0,"verified":[],"unavailable":0}), \
         patch("live_quote.attach"), patch("supply_flow.evidence_for", return_value={}), \
         patch("issuer_consensus.consensus_for", return_value={}):
        scanner.prepare_selected_analysis(baseline)
        live_calls = [(c.args[0], c.args[1]) for c in context.call_args_list]
        context.reset_mock()
        monkeypatch.setenv("SCANNER_CANDIDATE_BUDGET_SHADOW", "1")
        scanner.prepare_selected_analysis(report)
        assert [(c.args[0], c.args[1]) for c in context.call_args_list] == live_calls
    def live_state(items):
        return [(row["symbol"], row.get("company_analysis"), row.get("discovery_tracks"),
                 row.get("selection_reason"), row.get("preopen_signal")) for row in items]
    assert live_state(report["results"]) == live_state(baseline["results"])
    assert {m: x["counts"] for m, x in report["buy_evaluation_by_market"].items()} == {
        m: x["counts"] for m, x in baseline["buy_evaluation_by_market"].items()}
    assert "base_budget_shadow" not in baseline["candidate_funnel"]["KR"]
    assert report["candidate_funnel"]["KR"]["base_budget_shadow"]["research_only"]


def test_offline_replay_requires_matching_pool_and_no_unreconstructable_events():
    import pytest
    from candidate_budget_shadow import replay

    day = "2026-12-17"
    row = stock(11)
    row["indicators"]["data_date"] = day
    report = {"full_market_scan": True, "event_discovery": {"linked_symbols": []},
              "results": [row], "candidate_funnel": {
                  "KR": {"expected_session": day, "entry_research_pool": 1},
                  "US": {"expected_session": day, "entry_research_pool": 0}}}
    assert replay(report)["KR"]["baseline"]["selected"] == 1
    report["candidate_funnel"]["KR"]["entry_research_pool"] = 2
    with pytest.raises(ValueError, match="differs from the recorded pool"):
        replay(report)
    report["event_discovery"]["linked_symbols"].append("000011")
    with pytest.raises(ValueError, match="recorded empty economic event links"):
        replay(report)
