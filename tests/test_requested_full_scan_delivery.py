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
    assert reply.startswith('🇰🇷 국장 · 🇺🇸 미국장 · 전체 스캔 재실행')
    assert '━━ 🇰🇷 국장 ━━' in reply and '━━ 🇺🇸 미국장 ━━' in reply
    assert reply.index('━━ 🇰🇷 국장 ━━') < reply.index('━━ 🇺🇸 미국장 ━━')
    # 시장별 섹션이 이미 배지를 말하므로 안쪽 브리프의 머리 블록은 되풀이하지 않는다.
    assert '━━━━━━━━━━━━━━━━━━━━' not in reply
    with pytest.raises(ValueError):
        render(report, at, at + timedelta(minutes=1))
    report['full_market_scan'] = False
    with pytest.raises(ValueError):
        render(report, at, at)
