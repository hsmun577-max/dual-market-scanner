from datetime import date, datetime, timezone
from same_session_screen import prior_liquidity
from kis_daily_recovery import choose, recover
from daily_price_retry import choose as yahoo_choose

EXPECTED = "2026-12-31"
NOW = datetime(2026, 12, 31, 21, 10, tzinfo=timezone.utc)
PRIOR = "2026-12-30"


def row(symbol, volume=12_000_000, **kwargs):
    return dict(market="US", symbol=symbol, name=symbol, data_checked_at=PRIOR + "T21:01:00+00:00",
                indicators=dict(price=12, average_turnover_20d=volume, data_date=PRIOR), **kwargs)


def archive(rows, timestamp=PRIOR+"T21:02:00+00:00"):
    return dict(full_market_scan=True, generated_at=timestamp,
                price_freshness={"US":{"expected_session":PRIOR}}, results=rows)


def test_prior_only_orders_gap_recovery_and_rejects_future_wrong_date_or_low_liquidity():
    a = archive([row("GOOD"), row("LOW", 6_999_999), row("OTHER"), row("AM")])
    a["results"][-1]["indicators"]["data_date"] = "2026-12-29"
    pending = {"GOOD","LOW","AM","FUTURE"}
    result = prior_liquidity([a, archive([row("FUTURE")], "2027-01-01T00:00:00+00:00")],
                             "US", EXPECTED, NOW, pending)
    assert result == {"GOOD":12_000_000}


def test_completely_missing_liquid_issuer_is_retried_without_changing_budget_or_reserve():
    stale = [row(f"S{i}", 8_000_000+i) for i in range(300)]
    failed = ["GOOD"] + [f"Z{i}" for i in range(300)]
    prior = {"GOOD":120_000_000, "NOT_A_GAP":500_000_000}
    selected = choose(stale, failed, date.fromisoformat(EXPECTED), prior=prior)
    assert len(selected) == len(set(selected)) == 200
    assert selected[0] == "GOOD" and "NOT_A_GAP" not in selected
    assert sum(s.startswith("Z") for s in selected) >= 25
    secondary = yahoo_choose([r["symbol"] for r in stale], failed, date.fromisoformat(EXPECTED), prior=prior)
    assert len(secondary) == 120 and secondary[0] == "GOOD"
    assert "NOT_A_GAP" not in secondary


def test_recovery_reports_queued_and_unattempted_not_as_success():
    routes = {"GOOD":("NYS","GOOD")}
    result, report = recover([], ["GOOD","OTHER"], routes, date.fromisoformat(EXPECTED),
                             prior={"GOOD":12_000_000,"OTHER":15_000_000},
                             load_client=object, read=lambda *args:(None,"target_bar_missing"))
    assert not result
    assert report["prior_liquid_gaps"] == 2
    assert report["prior_liquid_queued"] == report["attempted"] == 1
    assert report["prior_liquid_restored"] == 0 and report["not_queued"] == 1


def test_verified_same_session_archive_does_not_crowd_out_uncovered_symbols():
    stale = [row("OLD", 900_000_000)]
    failed = [f"MISSING{i}" for i in range(250)]
    picks = choose(stale, failed, date.fromisoformat(EXPECTED), deferred={"OLD"})
    assert len(picks) == 200 and "OLD" not in picks
    picks = choose(stale, failed[:2], date.fromisoformat(EXPECTED), deferred={"OLD"})
    assert len(picks) == 3 and picks[-1] == "OLD"
