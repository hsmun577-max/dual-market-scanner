from datetime import datetime, timedelta, timezone
from issuer_consensus import archived_us_consensus, consensus_for, US_SOURCE
from company_forecast import analyst_target_component

NOW = datetime(2026, 12, 31, 15, tzinfo=timezone.utc)
OBS = NOW - timedelta(hours=8)
DAY = "2026-12-30"

def recorded(symbol="NTRA", observed=OBS, target=397.56):
    row = dict(market="US", symbol=symbol, indicators=dict(data_date=DAY, price=310.28),
               company_analysis=dict(quote_type="EQUITY", profile_available_at=observed.isoformat(),
                                     profile_fetch_status="observed", target_mean_price=target),
               company_forecast=dict(analyst_consensus=dict(
                   status="measured", market="US", symbol=symbol, source=US_SOURCE,
                   target_price=target, recommendation_mean=1.4, analyst_count=23,
                   as_of="2026-12-31", observed_at=observed.isoformat())))
    return row

def archive(*rows):
    return dict(full_market_scan=True, generated_at=OBS.isoformat(),
                price_freshness={"US": {"expected_session": DAY}}, results=list(rows))

def current(symbol="NTRA", date=DAY):
    return dict(market="US", symbol=symbol, indicators=dict(data_date=date, price=310.28))

def outage(**changes):
    return dict(profile_fetch_status="empty", business_profile_reused=True,
                filing_status="checked", filings=[], earnings_dates=[], **changes)

def get(prior, company=None, at=NOW, row=None):
    return consensus_for(row or current(), company if company is not None else outage(),
                         at=at, prior_us=archived_us_consensus(prior, at))

def test_same_session_retry_recovers_actual_target_and_preserves_original_observation():
    result = get([archive(recorded())])
    assert result["status"] == "retained"
    assert result["target_price"] == 397.56
    assert result["observed_at"] == OBS.isoformat()
    assert result["rechecked_at"] == NOW.isoformat()
    assert result["upside_pct"] == round(100*(397.56/310.28-1), 2)
    score, evidence = analyst_target_component(result)
    assert score is not None and evidence["freshness"] == "retained_same_session"

def test_fresh_quote_summary_always_wins_and_successful_no_target_is_not_outage():
    a = archive(recorded())
    assert get([a], dict(profile_fetch_status="observed", target_mean_price=400))["target_price"] == 400
    assert get([a], dict(profile_fetch_status="observed"))["status"] == "unavailable"

def test_other_issuer_session_future_and_expired_observations_never_reused():
    assert get([archive(recorded("OTHER"))])["status"] == "unavailable"
    assert get([archive(recorded())], row=current(date="2026-12-31"))["status"] == "unavailable"
    assert get([archive(recorded(observed=NOW+timedelta(hours=1)))])["status"] == "unavailable"
    assert get([archive(recorded())], at=OBS+timedelta(hours=25))["status"] == "unavailable"

def test_new_filing_or_unknown_filing_check_disables_scoring_but_preserves_evidence():
    for company in [dict(outage(), filings=[{"accepted_at": (OBS+timedelta(minutes=5)).isoformat()}]),
                    dict(outage(), filing_status="unavailable"),
                    dict(outage(), earnings_dates=["2026-12-31"])]:
        x = get([archive(recorded())], company)
        assert x["status"] == "unavailable"
        assert x["target_price"] == 397.56
        assert analyst_target_component(x) == (None, None)

def test_repeated_outage_does_not_advance_observation_time():
    original=archive(recorded())
    reading=get([original])
    row=dict(current(), company_analysis=outage(), company_forecast=dict(analyst_consensus=reading))
    later=get([archive(row)], at=NOW+timedelta(hours=1))
    assert later["status"] == "retained"
    assert later["observed_at"] == OBS.isoformat()
    assert get([archive(row)], at=OBS+timedelta(hours=25))["status"] == "unavailable"

def test_new_successful_no_target_supersedes_archived_target():
    latest=recorded(observed=OBS+timedelta(hours=1), target=None)
    assert get([archive(recorded()), archive(latest)])["status"] == "unavailable"

def test_new_filing_tombstone_cannot_be_reactivated_by_old_archive():
    old=archive(recorded())
    rejected=get([old], dict(outage(), filings=[{"accepted_at": (OBS+timedelta(minutes=1)).isoformat()}]))
    row=dict(current(), company_analysis=outage(), company_forecast=dict(analyst_consensus=rejected))
    assert get([old, archive(row)], at=NOW+timedelta(hours=1))["status"] == "unavailable"

def test_only_verified_original_equity_targets_used():
    for mutate in [
        lambda row: row["company_analysis"].update(quote_type="ETF"),
        lambda row: row["company_analysis"].update(target_mean_price=999),
        lambda row: row["company_forecast"]["analyst_consensus"].update(source="unverified"),
    ]:
        row=recorded()
        mutate(row)
        assert get([archive(row)])["status"] == "unavailable"


def test_fund_cannot_inherit_single_stock_target():
    row = dict(current(), asset_type="etf")
    assert get([archive(recorded())], row=row)["status"] == "unavailable"


def test_telegram_labels_retained_evidence_with_original_local_time():
    from scanner import retained_consensus_note
    result = get([archive(recorded())])
    note = retained_consensus_note({"company_forecast": {"analyst_consensus": result}})
    assert "12/31 16:00" in note and "최신 재조회 대기" in note
    assert not retained_consensus_note({"company_forecast": {"analyst_consensus": {"status": "measured"}}})
