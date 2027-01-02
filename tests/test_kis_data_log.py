from datetime import datetime

import kis_data_log as log


def test_plan_waits_only_when_the_first_snapshot_is_within_reach():
    at = lambda h, m: datetime(2026, 12, 28, h, m, tzinfo=log.SEOUL)
    assert log.plan("premarket", at(1, 0))[0] == "too_early"
    status, targets = log.plan("premarket", at(4, 0))
    assert status == "ready" and len(targets) == 3
    status, targets = log.plan("premarket", at(9, 10))
    assert status == "ready" and [t.strftime("%H%M") for t in targets] == ["0858", "0905"]
    assert log.plan("premarket", at(10, 0)) == ("missed", [])


def test_universe_merges_watch_rank_and_scan_without_duplicates():
    codes = log.universe({"watch": {"034020.KS": {}}}, {"results": [
        {"market": "KR", "symbol": "005930.KS"}, {"market": "US", "symbol": "AAPL"},
        {"market": "KR", "symbol": "034020.KS"}]}, ["011070", "005930"], limit=3)
    assert codes == ["034020", "011070", "005930"]


class FakeClient:
    def __init__(self):
        self.calls = []

    def get_body(self, path, tr_id, params):
        self.calls.append(tr_id)
        return {"rt_cd": "0", "output1": {"antc_cnpr": "1000"}, "output2": {"x": 1}} if tr_id != "FHKST01010300" else None


def test_snapshot_keeps_outputs_and_marks_missing_calls():
    client = FakeClient()
    record = log.snapshot(client, "premarket", ["005930"], datetime(2026, 12, 28, 8, 45, tzinfo=log.SEOUL))
    row = record["symbols"]["005930"]
    assert row["FHKST01010200"]["output1"]["antc_cnpr"] == "1000" and "FHKST01010300" not in row
    assert client.calls == ["FHKST01010200", "FHKST01010100", "FHKST01010300"]


def test_one_timeout_does_not_end_the_phase():
    from datetime import datetime
    import kis_data_log as log

    class Flaky:
        calls = 0
        def get_body(self, path, tr_id, params):
            Flaky.calls += 1
            if params["FID_INPUT_ISCD"] == "000001":
                raise TimeoutError("read timed out")
            return {"output": {"code": params["FID_INPUT_ISCD"]}}

    out = log.snapshot(Flaky(), "after", ["000001", "000002"], datetime(2026, 12, 28, 16, 10))
    assert out["symbols"]["000001"] == {"status": "unavailable"}
    assert out["symbols"]["000002"]["FHKST01010900"]["output"] == {"code": "000002"}
    assert Flaky.calls == 9  # three calls per symbol; each failing call was tried twice


def test_after_phase_reads_brokers_and_opinions_with_dates():
    seen = []

    class C:
        def get_body(self, path, tr_id, params):
            seen.append((tr_id, dict(params)))
            return {"output": [{"x": 1}]}

    out = log.snapshot(C(), "after", ["005930"], datetime(2027, 1, 4, 16, 10, tzinfo=log.SEOUL))
    assert set(out["symbols"]["005930"]) == {"FHKST01010900", "FHKST01010600", "FHKST663300C0"}
    opinion = [p for t, p in seen if t == "FHKST663300C0"][0]
    assert opinion["FID_INPUT_DATE_1"] == "20261205" and opinion["FID_INPUT_DATE_2"] == "20270104"
    assert opinion["FID_COND_SCR_DIV_CODE"] == "16633"


def test_news_keeps_failures_as_status():
    at = datetime(2027, 1, 4, 16, 10, tzinfo=log.SEOUL)
    names = log.names_from([{"mksc_shrn_iscd": "005930", "hts_kor_isnm": "삼성전자"}],
                           {"results": [{"market": "KR", "symbol": "000660.KS", "name": "SK하이닉스"}]})
    assert names == {"005930": "삼성전자", "000660": "SK하이닉스"}

    def fetch(code, name, now):
        if code == "000660":
            raise TimeoutError("slow")
        return {"status": "checked", "articles": [{"headline": "h"}], "attempts": [{"status": "checked", "count": 1}]}
    out = log.news_headlines(["005930", "000660", "111111"], names, at, fetch=fetch)
    assert out["005930"] == {"status": "checked", "news": [{"headline": "h"}], "attempts": [{"status": "checked", "count": 1}]}
    assert out["000660"]["status"] == "unavailable" and out["111111"] == {"status": "no_name"}


def test_after_phase_still_runs_late_the_same_evening():
    at = lambda h, m: datetime(2026, 12, 29, h, m, tzinfo=log.SEOUL)
    status, targets = log.plan("after", at(19, 40))
    assert status == "ready" and [t.strftime("%H%M") for t in targets] == ["1610"]
    assert log.plan("after", at(23, 45)) == ("missed", [])
    assert log.plan("close", at(15, 50)) == ("missed", [])



def test_news_distinguishes_provider_outage_from_verified_empty_and_invalid_schema():
    at = datetime(2027, 1, 4, 16, 10, tzinfo=log.SEOUL)
    rows = {
        "005930": {"status": "unavailable", "articles": [], "attempts": [{"status": "unavailable", "http_status": 429}]},
        "000660": {"status": "checked", "articles": [], "attempts": [{"status": "checked", "count": 0}]},
        "035420": {"status": "checked", "news": []},
    }
    got = log.news_headlines(rows, {c: c for c in rows}, at, fetch=lambda c, n, a: rows[c])
    assert got["005930"] == {"status": "unavailable", "attempts": rows["005930"]["attempts"]}
    assert got["000660"] == {"status": "checked", "news": [], "attempts": rows["000660"]["attempts"]}
    assert got["035420"] == {"status": "unavailable"}
