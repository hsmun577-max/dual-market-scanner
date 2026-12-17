from datetime import datetime, timedelta
from unittest.mock import patch
from zoneinfo import ZoneInfo

import phase_volume as p
import kis_intraday as k
from test_operational_signal_summary import AT, sample
from test_swing_entry import AT as NXT_AT, DAY, COMPANY, INSTRUMENT, VALUES, bars as swing_bars


def test_exact_clock_matching_no_duplicate_fabricated_volume_or_wrong_day():
    start = datetime(2026, 12, 16, 8, 15, tzinfo=ZoneInfo("Asia/Seoul"))
    rows = [{"date": "20261216", "time": (start+timedelta(minutes=i)).strftime("%H%M%S"), "vol": "20"}
            for i in range(10)]
    fields = ("date", "time", "vol")
    minute = p.rows_by_clock(rows, fields=fields, zone=start.tzinfo)
    assert p.exact_shares(minute, start) == 100
    assert p.exact_shares(minute, start+timedelta(days=1)) is None
    assert p.exact_shares(p.rows_by_clock(rows[1:], fields=fields, zone=start.tzinfo), start) is None
    assert not p.rows_by_clock([*rows, {**rows[0], "vol": "99"}], fields=fields, zone=start.tzinfo)
    assert p.matches(p.ratios({3: {"volume": 75}, 4: {"volume": 130}}, {3:100, 4:100}))
    assert not p.matches(p.ratios({3: {"volume": 75}, 4: {"volume": 130}}, {2:100}))
    assert not p.matches(p.ratios({3: {"volume": 75}, 4: {"volume": 161}}, {3:100, 4:100}))


def test_incremental_pullback_requires_both_actual_phase_baselines():
    b,q,e,c = sample()
    b[2].update(volume=140, trade_value=b[2]["close"]*140)
    b[3]["volume"], b[4]["volume"] = 75, 130
    c["quote_type"] = "EQUITY"
    c["price_indicators"].update(average_turnover_20d=5e9, data_date=k.last_completed_session("KR",AT).isoformat())
    def go(phases):
        with patch("catalyst_track.confirmed_catalyst", return_value={}), patch.object(
            k, "evaluate_first_pullback", return_value=("first_pullback_confirmed", (1.4, q["spread_pct"], 10040), 10050)
        ), patch.object(k, "build_company_forecast", return_value=dict(composite_score=75,base_price=10700)):
            return k.evaluate_candidate(b,q,AT,"KRX","005930",e,False,company=c,volume_baseline=100,
                      require_pullback=True,volume_alert_pilot=True,phase_volume_reference=phases)
    assert go(None) == ("experimental_pullback_volume_unconfirmed",None)
    assert go({3:100,4:100})[0] == "buy_signal"
    assert c["volume_alert_experiment"]["phases"] == {"pullback": .75, "resumption": 1.3}


def test_real_swing_paths_allow_only_experiment_volume_and_keep_risk():
    from swing_entry import assess
    book = dict(venue="NXT",event_time=(NXT_AT-timedelta(seconds=3)).isoformat(),normal=True,
                bid=10100,ask=10110,bid_size=60,ask_size=60)
    base = dict(COMPANY, quote_type="EQUITY")
    strong = dict(base,price_indicators=dict(VALUES,prebreak_watch=dict(kind="compression",pivot=10800)))
    kw = dict(supported=True,peer={"theme":"전력"})
    assert not assess("005930",INSTRUMENT,strong,[10800],swing_bars(scale=.4),book,100,NXT_AT,DAY,"NXT",**kw)["paths"]["rotation"].get("plan")
    result=assess("005930",INSTRUMENT,strong,[10800],swing_bars(scale=.4),book,100,NXT_AT,DAY,"NXT",volume_pilot=True,**kw)
    assert result["paths"]["rotation"]["plan"]["volume_alert_experiment"]["floor"] == 1.2
    result=assess("005930",INSTRUMENT,base,[10800],swing_bars(scale=.38),book,100,NXT_AT,DAY,"NXT",volume_pilot=True,supported=True)
    assert result["paths"]["rebound"]["plan"]["volume_alert_experiment"]["floor"] == 1.1
    result=assess("005930",INSTRUMENT,base,[10800],swing_bars(scale=.38),book,100,NXT_AT,DAY,"NXT",volume_pilot=True,supported=False)
    assert not result["paths"]["rebound"].get("plan")


def test_user_trial_bands_are_not_treated_as_unbounded_floors():
    from volume_alert_pilot import in_band
    assert in_band("early_breakout", 1.8)
    assert not in_band("early_breakout", 1.81)
    assert in_band("sector_rotation", 1.5)
    assert not in_band("bottom_reversal", 1.51)
