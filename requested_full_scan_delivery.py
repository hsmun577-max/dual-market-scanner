"""Send a one-off report from the full scan just completed in this job."""
import json
import os
from datetime import datetime, timezone
from pathlib import Path
from zoneinfo import ZoneInfo

import requests

from scanner import brief_preopen_message
from telegram_text import split_telegram_text
from market_labels import MIXED_BADGE, section, strip_header


def render(report, at, started):
    observed = datetime.fromisoformat(report['generated_at'])
    if not report.get('full_market_scan') or not started <= observed <= at:
        raise ValueError('Not the fresh full scan from this job')
    attempted = report['attempted']
    successful = report['successful']
    failed = report['failed']
    if successful <= 0 or attempted != successful + failed:
        raise ValueError('Full scan coverage is unavailable')
    # 두 시장이 한 메시지에 실리는 유일한 통합 스캔 요약 — 맨 위에 두 시장 배지를 달고
    # 시장별 섹션을 같은 배지로 나눈다(2026-12-31).
    parts = [f"{MIXED_BADGE} · 전체 스캔 재실행 · {at.astimezone(ZoneInfo('Asia/Seoul')):%m/%d %H:%M} 한국시간",
             f"시도 {attempted:,} · 시세 확보 {successful:,} · 미확보 {failed:,}",
             "완료된 일봉 기준입니다. 전 종목 실시간 확인이나 체결 결과가 아닙니다."]
    results = report['results']
    for market, label in [('KR', '국내'), ('US', '미국')]:
        rows = [row for row in results if row.get('market') == market]
        dates = [row.get('indicators', {}).get('data_date') for row in rows]
        latest = max((day for day in dates if day), default=None)
        scoped = {**report, 'results': rows,
                  'buy_evaluation': (report.get('buy_evaluation_by_market') or {}).get(market, {})}
        parts.append(section(market))
        parts.append(f"시세 확보 {len(rows):,}종목 · 최신 일봉 {latest or '미확인'}")
        brief = brief_preopen_message(scoped, market, venue=None).replace("장전 ·", "일봉 기준 ·", 1)
        parts.append(strip_header(brief))
    return '\n\n'.join(parts)


def main():
    at = datetime.now(timezone.utc)
    report = json.loads(Path('reports/latest.json').read_text(encoding='utf-8'))
    message = render(report, at, datetime.fromisoformat(os.environ['REQUEST_SCAN_STARTED']))
    token, chat = os.environ['TELEGRAM_BOT_TOKEN'], os.environ['TELEGRAM_CHAT_ID']
    sent = 0
    for part in split_telegram_text(message):
        try:
            response = requests.post(f'https://api.telegram.org/bot{token}/sendMessage',
                                     json={'chat_id': chat, 'text': part}, timeout=10,
                                     allow_redirects=False)
            accepted = response.status_code == 200 and response.json().get('ok') is True
        except (requests.RequestException, ValueError):
            raise RuntimeError('Telegram delivery unverified; do not rerun blindly') from None
        if not accepted:
            raise RuntimeError('Telegram did not accept the requested message')
        sent += 1
        print(f'Telegram accepted part {sent}', flush=True)
    print('REQUESTED_FULL_SCAN_DELIVERY=' + json.dumps({
        'parts_sent': sent, 'source_run': os.getenv('GITHUB_RUN_ID'),
        'attempted': report['attempted'], 'successful': report['successful'], 'failed': report['failed'],
        'source_generated_at': report['generated_at'], 'confirmed_live_buys_evaluated': False}), flush=True)


if __name__ == '__main__':
    main()
