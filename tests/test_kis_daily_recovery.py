from datetime import date, timedelta
from unittest.mock import Mock

import pytest

from kis_daily_recovery import choose, history, recover

SESSION = date(2026, 12, 15)


def payload(include_target=True, extra=()):
    first = 0 if include_target else 1
    dates = [SESSION - timedelta(days=i) for i in range(first, 110)
             if (SESSION-timedelta(days=i)).weekday() < 5]
    return {"output2": [
        dict(xymd=d.strftime("%Y%m%d"),open="9",high="11",low="8",clos="10",tvol="100")
        for d in dates] + list(extra)}


def test_exact_completed_kis_daily_not_todays_partial_or_wrong_session():
    get = Mock(return_value=payload(extra=[dict(payload()["output2"][0], xymd="20261216")]))
    frame, reason = history(object(), ("NYS", "BRK.B"), SESSION, get=get)
    assert reason == "restored" and frame.index[-1].date() == SESSION
    assert get.call_args.args[3]["SYMB"] == "BRK.B"
    assert get.call_args.args[3]["BYMD"] == "20261215"
    assert history(object(), ("NAS","XYZ"), SESSION,
                   get=Mock(return_value=payload(False)))[1] == "target_bar_missing"


def test_recovery_rejects_conflicting_or_short_ohlcv():
    first = dict(payload()["output2"][0], tvol="200")
    assert history(object(),("NYS","XYZ"),SESSION,
                   get=Mock(return_value=payload(extra=[first])))[1] == "conflicting_rows"
    assert history(object(),("NYS","XYZ"),SESSION,
                   get=Mock(return_value={"output2":[first]}))[1] == "history_too_short"


def test_bounded_recovery_reserves_failed_rotation_and_reports_unmapped():
    rows = [dict(symbol=str(i),indicators={"average_turnover_20d":i}) for i in range(500)]
    selected = choose(rows, ["F"+str(i) for i in range(100)], SESSION)
    assert len(selected) == 200 and selected[0] == "499"
    assert sum(c.startswith("F") for c in selected) > 0
    out, stats = recover(rows[:3], ["F1"], {"1":("NYS","XYZ")}, SESSION,
                         load_client=object, read=lambda *args: (None,"target_bar_missing"))
    assert not out
    assert stats["attempted"] == 1 and stats["no_verified_venue"] == 3


def test_korean_daily_recovery_exact_completed_session():
    from datetime import date, timedelta
    from kis_daily_recovery import history

    day = date(2026, 12, 17)
    rows = [
        {"stck_bsop_date": (day - timedelta(days=i)).strftime("%Y%m%d"),
         "stck_oprc": "100", "stck_hgpr": "103", "stck_lwpr": "99",
         "stck_clpr": "102", "acml_vol": "10000"}
        for i in range(-1, 70)
    ]

    def fake(client, path, tr_id, params, **kwargs):
        assert tr_id == "FHKST03010100"
        assert params["FID_INPUT_ISCD"] == "005930"
        assert params["FID_COND_MRKT_DIV_CODE"] == "J"
        assert params["FID_INPUT_DATE_2"] == "20261217"
        return {"output2": rows}

    frame, reason = history(None, ("KRX", "005930"), day, get=fake)
    assert reason == "restored"
    assert len(frame) == 70 and frame.index[-1].date() == day
    rows.pop(1)
    assert history(None, ("KRX", "005930"), day, get=fake) == (None, "target_bar_missing")
