from datetime import datetime, timedelta, timezone

import pytest

from requested_full_scan_delivery import render


def test_requested_message_uses_fresh_scan_and_does_not_claim_live_coverage():
    at = datetime(2026, 12, 8, 2, 30, tzinfo=timezone.utc)
    report = dict(generated_at=at.isoformat(), full_market_scan=True, attempted=3,
                  successful=2, failed=1, results=[
                      dict(market='KR', indicators=dict(data_date='2026-12-07')),
                      dict(market='US', indicators=dict(data_date='2026-12-07'))])
    reply = render(report, at, at - timedelta(minutes=5))
    assert '시도 3 · 시세 확보 2 · 미확보 1' in reply
    assert '전 종목 실시간 확인이나 체결 결과가 아닙니다' in reply
    assert '[국내]' in reply and '[미국]' in reply
    with pytest.raises(ValueError):
        render(report, at, at + timedelta(minutes=1))
    report['full_market_scan'] = False
    with pytest.raises(ValueError):
        render(report, at, at)
