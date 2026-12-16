"""Paired preopen strategies on archived daily price paths, not executable fills."""
import argparse
from collections import Counter
from datetime import datetime
import gzip
import json
import math
from pathlib import Path
from statistics import mean

import exchange_calendars as xc

from backtest_rebound_archive import valid_bar
from early_entry_track import entry_state as early_state
from entry_policy import reward_check
from exit_policy import ExitTracker, exit_policy_for
from rebound_track import TRACKS as REBOUNDS, entry_state as rebound_state
from replay_strategy_overlap import replay
from tradable_signal import floor_order_price, number

CAL = {'KR':'XKRX','US':'XNYS'}
COSTS = (30,60)


def price_archive(payloads, required):
    expected = {(m,s,d):xc.get_calendar(CAL[m]).session_close(d) for m,s,d in required}
    bars, conflicts = {}, set()
    for raw in payloads:
        try:
            at = datetime.fromisoformat(raw.get('generated_at'))
            if at.utcoffset() is None:
                continue
        except (TypeError, ValueError):
            continue
        for m, frame in raw.get('prices', {}).items():
            for s, bar in frame.items():
                if not valid_bar(bar):
                    continue
                key = (m,s,bar[0])
                if key not in expected or at<expected[key]:
                    continue
                saved = bars.get(key)
                if saved and not all(math.isclose(a,b,rel_tol=2e-6,abs_tol=1e-5)
                                     for a,b in zip(saved[1:5],bar[1:5])):
                    conflicts.add(key)
                bars.setdefault(key,bar)
    return bars,conflicts


def terms(row, strategy, *, baseline):
    if baseline:
        plan = row.get('preopen_signal') or {}
        return plan if plan.get('strategy')==strategy and plan.get('status')=='conditional_buy' else None
    # Only the two alternate lanes represented in this experiment are modelled.
    # These are re-priced from the archived close/next actual open, never a forecast.
    if strategy=='early_ma_alignment':
        return dict(strategy=strategy,track='early_entry',hold_sessions=5)
    if strategy=='trend':
        policy = exit_policy_for(row)
        return dict(strategy=strategy,entry_limit=floor_order_price(row['indicators']['price'],
                    overseas=row['market']=='US',fund=policy.stop_pct==.02),
                    entry_floor=None,hold_sessions=5)
    return None


def model_leg(row, plan, bars, cal):
    if not plan:
        return dict(status='plan_unsupported')
    if not bars or not bars[0]:
        return dict(status='entry_bar_missing')
    strategy=plan['strategy']
    research=strategy in REBOUNDS
    base=dict(strategy=strategy,research_only=research)
    _, opening, _, low, closing = bars[0][:5]
    floor=number(plan.get('entry_floor'))
    if research:
        state=rebound_state(strategy,plan.get('gap_reference_price'),opening,row['market'])
        if state['status']!='limit_set':
            return dict(base,status=state['status'])
        cap=state['entry_limit']
    elif plan.get('track')=='early_entry':
        cap=early_state(opening,row['market'])['entry_limit']
    else:
        cap=number(plan.get('entry_limit'))
    if cap is None or cap<=0:
        return dict(base,status='entry_limit_missing')
    if low>cap:
        return dict(base,status='limit_not_reached',cap=cap)
    if (floor is not None and opening < floor) or (floor is None and opening < cap * .98):
        return dict(base,status='opened_below_entry_band',cap=cap)
    entry=min(cap,opening)
    if not research and not reward_check(row,entry,(row.get('company_forecast') or {}).get('base_price'))['allowed']:
        return dict(base,status='estimated_reward_gate_rejected',cap=cap)
    if not research and strategy in {'event_catalyst','earnings_catalyst'}:
        forecast=row.get('company_forecast') or {}
        bull=number(forecast.get('bull_price'))
        if floor is None or bull is None or bull/entry-1 < exit_policy_for(row).take_profit_pct:
            return dict(base,status='catalyst_price_gate_rejected',cap=cap)
    leg=dict(base,cap=cap,entry=entry,status='price_reached_execution_unverified',
             verified_live_quote=False,hold_sessions=plan.get('hold_sessions') or 5)
    if research:
        if not all(bars):
            return dict(leg,exit_status='holding_path_missing')
        gross=bars[-1][4]/entry-1
        return dict(leg,exit_status='legacy_time_only_research',gross=gross,
                    net={str(b):gross-b/10000 for b in COSTS})
    tracker=ExitTracker(entry,exit_policy_for(row))
    # Skip entry-day range: the archived high/low may predate the assumed entry.
    result=tracker.observe(cal.session_close(bars[0][0]).to_pydatetime(),closing)
    for bar in bars[1:]:
        if result['action']=='exit':
            break
        if bar is None:
            return dict(leg,exit_status='holding_path_missing')
        day,o,h,l,c=bar[:5]
        result=tracker.observe_bar(cal.session_close(day).to_pydatetime(),c,open=o,high=h,low=l)
    exit_price=result.get('exit_price',bars[-1][4] if bars[-1] else None)
    if exit_price is None:
        return dict(leg,exit_status='holding_path_missing')
    gross=exit_price/entry-1
    return dict(leg,exit_status=result['reason'] if result['action']=='exit' else 'hold_period_end',
                gross=gross,net={str(b):gross-b/10000 for b in COSTS})


def compare(zip_files, payloads):
    cases=[]
    def collect(key,at,row,shadow):
        cases.append((key,at,row,shadow))
    replay(zip_files,on_alternative=collect)
    required=set()
    work=[]
    for (market,session,symbol),at,row,shadow in cases:
        cal=xc.get_calendar(CAL[market])
        dates=[d.date().isoformat() for d in cal.sessions_in_range(session,cal.session_offset(session,4))]
        keys=[(market,symbol,date) for date in dates]
        required.update(keys)
        work.append((keys,at,row,shadow,cal))
    price, conflict = price_archive(payloads, required)
    details, counts = [], Counter()
    for keys,at,row,shadow,cal in work:
        market,symbol,session=keys[0]
        bars=[None if k in conflict else price.get(k) for k in keys]
        baseline=shadow['baseline_strategy']
        old=model_leg(row,terms(row,baseline,baseline=True),bars,cal)
        for name in shadow['alternatives']:
            alternative=model_leg(row,terms(row,name,baseline=False),bars,cal)
            counts['rows']+=1
            counts['baseline_'+old['status']]+=1
            counts['alternative_'+alternative['status']]+=1
            record=dict(market=market,symbol=symbol,session=session,observed_at=at.isoformat(),
                        baseline=old,alternative=alternative,quote_comparison_verified=False)
            if old.get('net') and alternative.get('net') and not old.get('research_only'):
                record['paired_net_delta']={str(b):alternative['net'][str(b)]-old['net'][str(b)] for b in COSTS}
                counts['paired_operational_proxies']+=1
            details.append(record)
    pair=[r for r in details if 'paired_net_delta' in r]
    paired={str(b):dict(n=len(pair),
                baseline_mean_net=mean(r['baseline']['net'][str(b)] for r in pair),
                alternate_mean_net=mean(r['alternative']['net'][str(b)] for r in pair),
                mean_delta=mean(r['paired_net_delta'][str(b)] for r in pair))
            for b in COSTS} if pair else {}
    return dict(mode='ohlc_proxy_only',requires_live_quote=True,confirmed_executions=0,
                price_source='archived_daily_bars_only',conflicting_price_days=len(conflict),
                counts=dict(counts),paired=paired,details=details)


def read_payloads(root):
    for file in sorted(root.glob('*.json.gz')):
        with gzip.open(file,'rt',encoding='utf-8') as f:
            yield json.load(f)


if __name__=='__main__':
    p=argparse.ArgumentParser(description=__doc__)
    p.add_argument('zip_dir',type=Path)
    p.add_argument('price_dir',type=Path)
    args=p.parse_args()
    print(json.dumps(compare(args.zip_dir.glob('*.zip'),read_payloads(args.price_dir)),
                     ensure_ascii=False,indent=2))
