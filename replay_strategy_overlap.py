"""Replay preopen strategy overlap at each preserved decision timestamp."""
import argparse
from collections import Counter
from datetime import datetime
import json
from pathlib import Path
from zipfile import BadZipFile, ZipFile

import exchange_calendars as xc

from preopen_signals import evaluate_preopen


def replay(files, *, on_alternative=None):
    cases, counts, report_states = {}, Counter(), {}
    for path in sorted(files):
        try:
            with ZipFile(path) as z:
                if 'preopen-analysis.json' not in z.namelist():
                    continue
                report=json.loads(z.read('preopen-analysis.json'))
                delivery=json.loads(z.read('preopen-delivery.json'))
        except (BadZipFile, KeyError, OSError, ValueError, TypeError):
            counts['invalid_archive']+=1
            continue
        market = str(delivery.get('market') or '')
        market = 'US' if market.startswith('US') else 'KR' if market in {'KR','NXT','KRX'} else None
        if not market:
            continue
        assessment = (report.get('buy_evaluation_by_market') or {}).get(market) or report.get('buy_evaluation') or {}
        reference, session = assessment.get('previous_session'), report.get('preopen_session')
        if isinstance(reference,dict):
            reference=reference.get(market)
        if not isinstance(reference,str) or not isinstance(session,str):
            counts['missing_session']+=1
            continue
        try:
            at=datetime.fromisoformat(assessment['generated_at'])
            cal=xc.get_calendar('XNYS' if market=='US' else 'XKRX')
            if at.utcoffset() is None or at>=cal.session_open(session):
                counts['not_before_regular_open']+=1
                continue
            data_end=datetime.fromisoformat(delivery.get('checked_at') or assessment['generated_at'])
            if data_end.utcoffset() is None or data_end<at or data_end>=cal.session_open(session):
                counts['artifact_time_unverified']+=1
                continue
        except (KeyError,TypeError,ValueError):
            counts['invalid_time']+=1
            continue
        selected=[r for r in report.get('results',[]) if r.get('market')==market and 'company_analysis' in r]
        isolated=dict(results=selected,preopen_session=session,asset_regime=report.get('asset_regime'))
        evaluation=evaluate_preopen(isolated,reference,at,market)
        counts['archives_replayed']+=1
        report_states[path.name]=dict(counts=evaluation['counts'], recommendations=evaluation['recommendations'])
        for r in selected:
            key=market,session,r['symbol']
            if key not in cases or cases[key][0]>at:
                cases[key]=(at,r.get('preopen_shadow'),r.get('preopen_decision'),
                            r if on_alternative and (r.get('preopen_shadow') or {}).get('alternatives') else None)
    differences=[]
    by_market={}
    for (m,session,symbol),(at,shadow,status,row) in sorted(cases.items()):
        g=by_market.setdefault(m, Counter())
        g['eligible_for_comparison']+=bool(shadow)
        g['archived_cases']+=1
        if shadow and shadow['alternatives']:
            g['alternative_present']+=1
            if status!='conditional_buy':
                g['previously_no_conditional_plan']+=1
            if on_alternative is not None:
                on_alternative((m,session,symbol),at,row,shadow)
            differences.append(dict(market=m,session=session,symbol=symbol,**{
                k:shadow[k] for k in ('baseline_decision','baseline_strategy','alternatives')}))
    return dict(counts=dict(counts),markets=by_market,alternatives=differences,baseline=report_states,
                mode="archive_replay_not_returns_backtest_no_live_signal")


if __name__=='__main__':
    parser=argparse.ArgumentParser(description=__doc__)
    parser.add_argument('directory',type=Path)
    args=parser.parse_args()
    print(json.dumps(replay(args.directory.glob('*.zip')),ensure_ascii=False,indent=2))
