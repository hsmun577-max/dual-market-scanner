import pytest
import requests

import kis_feed_probe
import theme_watch
from theme_sectors import THEME_UNIVERSE, theme_membership


class _Response:
    def __init__(self, status, body=None):
        self.status_code, self._body = status, body

    def json(self):
        if self._body is None:
            raise ValueError("no json")
        return self._body


def _post_sequence(monkeypatch, results):
    calls = []

    def post(*args, **kwargs):
        calls.append(1)
        item = results[len(calls) - 1]
        if isinstance(item, Exception):
            raise item
        return item
    monkeypatch.setattr(kis_feed_probe.requests, "post", post)
    return calls


def test_one_unreadable_approval_response_is_retried(monkeypatch):
    calls = _post_sequence(monkeypatch, [requests.ReadTimeout("slow"), _Response(200, {"approval_key": "k"})])
    waits = []
    assert kis_feed_probe.request_approval("a", "b", sleep=waits.append) == "k"
    assert len(calls) == 2 and waits == [3]


def test_server_errors_retry_then_raise_the_same_message(monkeypatch):
    calls = _post_sequence(monkeypatch, [_Response(503), _Response(502), _Response(500)])
    with pytest.raises(RuntimeError, match="HTTP 500"):
        kis_feed_probe.request_approval("a", "b", sleep=lambda _: None)
    assert len(calls) == 3


def test_a_rejected_key_is_not_retried(monkeypatch):
    calls = _post_sequence(monkeypatch, [_Response(403)])
    with pytest.raises(RuntimeError, match="HTTP 403"):
        kis_feed_probe.request_approval("a", "b", sleep=lambda _: None)
    assert len(calls) == 1


def test_rare_earth_and_wider_security_baskets_exist():
    themes = dict(THEME_UNIVERSE["KR"])
    rare = dict(themes["희토류·영구자석"])
    assert rare["047400.KS"] == "유니온머티리얼" and rare["229640.KS"] == "LS에코에너지"
    security = dict(themes["보안·사이버보안"])
    for code in ("042510.KQ", "136540.KQ", "170790.KQ", "053300.KQ", "158430.KQ", "290270.KQ"):
        assert code in security
    assert "희토류·영구자석" in theme_membership("KR")["000910.KS"]


def test_above_cap_rare_earth_names_now_reach_the_theme_lane():
    # 2026-12-23 09:35 shape: several basket members above the 10% leader cap.
    ranks = [dict(mksc_shrn_iscd=code, hts_kor_isnm=name, acml_tr_pbmn=str(value), prdy_ctrt=str(gain), stck_prpr="9000")
             for code, name, value, gain in (("229640", "LS에코에너지", 70_700_000_000, 22.2),
                                             ("127120", "제이에스링크", 43_100_000_000, 15.0),
                                             ("000910", "유니온", 20_100_000_000, 12.0))]
    watch = theme_watch.rank_watch(ranks, fund_name=__import__("re").compile("KODEX"))
    assert set(watch) == {"229640", "127120", "000910"}  # three slots now
    assert {item["theme"] for item in watch.values()} == {"희토류·영구자석"}


def test_a_limit_locked_member_leaves_the_slot_to_a_tradable_peer():
    ranks = [dict(mksc_shrn_iscd=code, hts_kor_isnm=name, acml_tr_pbmn=str(value), prdy_ctrt=str(gain), stck_prpr="9000")
             for code, name, value, gain in (("053300", "한국정보인증", 307_500_000_000, 29.9),
                                             ("263860", "지니언스", 200_000_000_000, 14.9),
                                             ("042510", "라온시큐어", 80_000_000_000, 12.0))]
    watch = theme_watch.rank_watch(ranks, fund_name=__import__("re").compile("KODEX"))
    assert set(watch) == {"263860", "042510"}


def _scan_row(symbol, name, move, turnover=50_000_000_000):
    return dict(market="KR", symbol=symbol, name=name, asset_type="stock_or_etf", indicators=dict(
        data_date="2026-12-23", price=10_000, volume=turnover // 10_000, volume_ratio=4.0, ma20=8000, ma60=7000,
        return_1d=move, return_5d=.4, return_20d=.6, relative_strength=.5, overheated=True,
        average_turnover_20d=turnover))


def test_a_limit_close_is_watched_the_next_morning_ahead_of_other_theme_names():
    report = dict(results=[_scan_row("047400.KS", "유니온머티리얼", .30),
                           _scan_row("229640.KS", "LS에코에너지", .298, turnover=70_000_000_000),
                           _scan_row("127120.KQ", "제이에스링크", .247)], theme_sectors=[])
    watch = theme_watch.opening_watch(report, "2026-12-23")
    assert list(watch) == ["229640", "047400"]
    assert all(item["limit_close"] and item["source"] == "previous_theme" for item in watch.values())


def test_a_thin_or_risky_limit_close_is_still_left_out():
    thin = _scan_row("047400.KS", "유니온머티리얼", .30, turnover=1_800_000_000)
    risky = dict(_scan_row("000910.KS", "유니온", .30), nonchart_risk={"title": "CB"})
    assert not theme_watch.opening_watch(dict(results=[thin, risky], theme_sectors=[]), "2026-12-23")
