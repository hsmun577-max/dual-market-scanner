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
    assert Flaky.calls == 3  # the failing symbol was tried twice
