from datetime import date
from pathlib import Path
import json

from exchange_calendars import get_calendar
import pandas as pd

import impulse_watch as watch
import scanner


def history():
    sessions = get_calendar('XKRX').sessions_window('2026-11-30', -26)
    frame = pd.DataFrame([(16170, 16720, 15580, 176196)] * len(sessions),
                         index=sessions, columns=['Close', 'High', 'Low', 'Volume'])
    frame.loc['2026-11-24':] = [
        (17900, 19630, 16380, 833295), (17750, 18450, 17330, 291060),
        (18860, 19180, 18020, 315675), (23650, 23650, 19830, 3084687),
        (25550, 27450, 25000, 1343471)]
    return frame


def report(frame):
    return {'results': [dict(market='KR', symbol='466100.KQ', name='클로봇',
                             indicators={'data_date': frame.index[-1].date().isoformat()},
                             impulse_retest=watch.pattern(frame))]}


def test_first_impulse_carries_two_quiet_completed_sessions(tmp_path: Path):
    frame = history()
    assert watch.pattern(frame.loc[:'2026-11-23']) is None
    for date_, age in [('2026-11-24', 0), ('2026-11-25', 1), ('2026-11-26', 2)]:
        payload = report(frame.loc[:date_])
        item = watch.opening_watch(payload, date_)['466100']
        assert item['sessions'][0] == '2026-11-24' and item['age'] == age
        assert item['trigger'] == 19630
        assert not watch.opening_watch(payload, '2026-12-01')
        msg = scanner.brief_preopen_message({**payload, 'buy_evaluation_by_market':
                                            {'KR': {'previous_session': date_}}}, 'KR')
        assert '클로봇' in msg and '매수 아님' in msg
    path = tmp_path / 'latest.json'
    path.write_text(json.dumps(payload), encoding='utf-8')
    assert watch.from_file(path, date(2026, 11, 26).isoformat(), [])['466100']['source'] == watch.SOURCE
    assert not watch.from_file(path, '2026-11-26', ['466100'])
    assert watch.pattern(frame) is None


def test_watch_does_not_read_missing_pause_or_fund_as_entry():
    frame = history().loc[:'2026-11-26']
    missed = frame.drop(pd.Timestamp('2026-11-25'))
    assert not watch.opening_watch(report(missed), '2026-11-26')
    lost = frame.copy()
    lost.loc['2026-11-25', 'Low'] = 16800
    assert not watch.opening_watch(report(lost), '2026-11-26')
    payload = report(frame)
    payload['results'][0]['asset_type'] = 'etf'
    assert not watch.opening_watch(payload, '2026-11-26')
