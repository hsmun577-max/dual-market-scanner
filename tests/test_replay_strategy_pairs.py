
import exchange_calendars as xc

from replay_strategy_pairs import model_leg, price_archive, terms

CAL=xc.get_calendar("XNYS")
DAY="2026-12-07"
ROW=dict(symbol="TEST",market="US",asset_type="stock",indicators={"price":100},
         company_forecast={"base_price":108,"bull_price":110})


def test_price_archive_rejects_partial_and_flags_disagreements():
    key=("US","TEST",DAY)
    under=[DAY,100,101,98,100]
    different=[DAY,100,101,98,99]
    bars, conflicts=price_archive([
        dict(generated_at="2026-12-07T18:00:00+00:00",prices={"US":{"TEST":different}}),
        dict(generated_at="2026-12-07T21:00:00+00:00",prices={"US":{"TEST":under}}),
    ],{key})
    assert bars[key]==under and not conflicts
    _, conflicts=price_archive([
        dict(generated_at="2026-12-07T21:00:00+00:00",prices={"US":{"TEST":under}}),
        dict(generated_at="2026-12-07T23:00:00+00:00",prices={"US":{"TEST":different}}),
    ],{key})
    assert conflicts=={key}


def test_intraday_extremes_on_entry_day_do_not_create_exits_or_research_buys():
    bars=[[DAY,100,130,90,101],["2026-12-08",105,108,103,107],None,None,None]
    leg=model_leg(ROW,terms(ROW,"early_ma_alignment",baseline=False),bars,CAL)
    assert leg['status']=='price_reached_execution_unverified' and not leg['verified_live_quote']
    assert leg['entry']==99 and leg['exit_status']=='take_profit'
    assert round(leg['net']['30'],4)==.057
    leg=model_leg(ROW,dict(strategy="bottom_rebound",gap_reference_price=100),bars,CAL)
    assert leg['research_only'] and leg['exit_status']=='holding_path_missing'
    assert 'net' not in leg


def test_price_never_reaching_limit_and_gap_through_band_are_different():
    plan=terms(ROW,"trend",baseline=False)
    assert model_leg(ROW,plan,[[DAY,102,104,101,103]],CAL)['status']=='limit_not_reached'
    assert model_leg(ROW,plan,[[DAY,96,102,94,100]],CAL)['status']=='opened_below_entry_band'
    assert model_leg(ROW,plan,[None],CAL)['status']=='entry_bar_missing'
