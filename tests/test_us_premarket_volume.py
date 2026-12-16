from datetime import datetime, date
from types import SimpleNamespace

import pytest

from us_premarket_volume import NY, fetch_slot, load_baselines, same_slot_shares


def row(day, hhmm, volume):
    return {"xymd": day, "xhms": hhmm + "00", "evol": volume}


def test_same_slot_excludes_old_day_later_minutes_and_duplicates():
    start = datetime(2026, 12, 7, 8, 30, tzinfo=NY)
    rows = [row("20261207", "0835", 1000), row("20261207", "0834", "1,000"),
            row("20261207", "0834", 1000), row("20261207", "0830", 20),
            row("20261207", "0829", 1000), row("20261204", "0831", 20),
            row("20261207", "0930", 50000)]
    assert same_slot_shares(rows, start) == 1020


@pytest.mark.parametrize("rows", [
    [row("20261207", "0831", 15)],
    [row("20261204", "0830", 12)],
    [row("20261207", "0830", 0)],
    [row("20261207", "0830", "NaN")],
    [row("20261207", "0830", 12), row("20261207", "0830", 16)],
])
def test_unverified_slot_is_not_a_baseline(rows):
    assert same_slot_shares(rows, datetime(2026, 12, 7, 8, 30, tzinfo=NY)) is None


def test_uses_nyse_local_end_cursor_for_roblox():
    calls = []

    def get(url, **kwargs):
        calls.append((url, kwargs))
        return SimpleNamespace(status_code=200, json=lambda: {
            "rt_cd": "0", "output2": [row("20261207", "0410", 250)]})
    start = datetime(2026, 12, 7, 4, 10, tzinfo=NY)
    assert fetch_slot(SimpleNamespace(headers={}), "DNYSRBLX", start, get=get) == 250
    assert calls[0][1]["params"]["EXCD"] == "NYS"
    assert calls[0][1]["params"]["KEYB"] == "20261207041500"
    assert fetch_slot(SimpleNamespace(headers={}), "DNYSRBLX", start.replace(hour=10), get=get) is None
    assert len(calls) == 1


def test_same_slot_for_delayed_open_and_never_use_today():
    opens = datetime(2026, 12, 8, 8, 25, tzinfo=NY)
    days = [date(2026, 12, d) for d in [8, 7, 4, 3, 2, 1]]
    values = {7: 70, 4: 40, 3: None, 2: 0, 1: 10}
    output = {}

    def verify(client, symbol, start):
        assert start.date() < opens.date() and (start.hour, start.minute) == (8, 35)
        return values[start.day] if symbol == "DNYSRBLX" else None

    load_baselines(None, ["DNYSRBLX", "DNASNVDA"], opens, days, output, fetch=verify)
    assert output == {"DNYSRBLX": 40}


def test_time_budget_stops_without_using_truncated_sample():
    out = {}
    ticks = iter([0, 0, 0, 7])
    load_baselines(None, ["DNYSRBLX"], datetime(2026, 12, 8, 4, tzinfo=NY),
                   [date(2026, 12, d) for d in [7, 4, 3]], out, fetch=lambda *args: 10,
                   clock=lambda: next(ticks), budget_seconds=2)
    assert not out


def test_requested_regular_history_remains_separate_from_premarket():
    seen=[]
    def get(url, **kwargs):
        seen.append(kwargs)
        return SimpleNamespace(status_code=200,json=lambda:{"rt_cd":"0","output2":[row("20261207","1010",420)]})
    client=SimpleNamespace(headers={})
    start=datetime(2026,12,7,10,10,tzinfo=NY)
    assert fetch_slot(client,"DNYSRBLX",start,get=get,regular=True)==420
    assert seen[0]["params"]["KEYB"]=="20261207101500"
    assert fetch_slot(client,"DNYSRBLX",start,get=get) is None
    assert fetch_slot(client,"DNYSRBLX",start.replace(hour=8),get=get,regular=True) is None
    assert len(seen)==1


def test_retry_only_transient_history_failures_after_other_symbols():
    import requests
    calls = []
    def fetch(client, symbol, at):
        key = (symbol, at.day)
        calls.append(key)
        if symbol == "DAMSSNDG" and at.day == 4 and calls.count(key) == 1:
            raise requests.Timeout()
        if at.day == 2:
            return None
        return 90
    out = {}
    load_baselines(None, ["DAMSSNDG", "DNASNVDA"], datetime(2026, 12, 8, 4, tzinfo=NY),
                   [date(2026, 12, d) for d in [7, 4, 3, 2]], out, fetch=fetch)
    assert calls[-1] == ("DAMSSNDG", 4) and calls.count(("DAMSSNDG", 2)) == 1
    assert out == {"DNASNVDA": 90, "DAMSSNDG": 90}
