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


def test_recovery_recognizes_sds_after_november_selloff_without_calling_it_a_buy():
    from theme_sectors import theme_membership

    sessions = get_calendar('XKRX').sessions_window('2026-12-02', -32)
    frame = pd.DataFrame([(206500, 216500, 204000, 260000)] * len(sessions),
                         index=sessions, columns=['Close', 'High', 'Low', 'Volume'])
    frame.loc['2026-11-23':] = [
        (178900, 203500, 172500, 844697), (178800, 190300, 178500, 309008),
        (187000, 194000, 178400, 352635), (193300, 205500, 191600, 241629),
        (201000, 203750, 191300, 271291), (207000, 207500, 199800, 397741),
        (214500, 217500, 207000, 257653), (213500, 218500, 212000, 192866)]
    assert watch.recovery_pattern(frame.loc[:'2026-11-27']) is None
    d = '2026-11-30'
    evidence = watch.recovery_pattern(frame.loc[:d])
    assert evidence['sessions'][0] == '2026-11-23'
    assert evidence['trigger'] == 207500
    assert watch.pattern(frame.loc[:d]) is None
    assert watch.recovery_pattern(frame)['trigger'] == 218500
    row = dict(market='KR', symbol='018260.KS', name='삼성에스디에스',
               indicators={'data_date': d}, recovery_retest=evidence)
    payload = {'results': [row], 'buy_evaluation_by_market': {'KR': {'previous_session': d}}}
    assert watch.opening_watch(payload, d, source=watch.RECOVERY_SOURCE)['018260']['name'] == row['name']
    assert not watch.opening_watch(payload, d, ['018260'], source=watch.RECOVERY_SOURCE)
    assert not watch.opening_watch(payload, '2026-12-01', source=watch.RECOVERY_SOURCE)
    assert '급락 뒤 회복 감시 · 매수 아님' in scanner.brief_preopen_message(payload, 'KR')
    assert '보안·사이버보안' in theme_membership('KR')['018260.KS']
    row['nonchart_risk'] = {'checked': True}
    assert not watch.opening_watch(payload, d, source=watch.RECOVERY_SOURCE)
    assert '급락 뒤 회복 감시' not in scanner.brief_preopen_message(payload, 'KR')
    frame.loc['2026-11-30', 'Volume'] = 200000
    assert watch.recovery_pattern(frame.loc[:d]) is None
