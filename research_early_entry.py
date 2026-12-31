"""Read-only research: do simple early-entry rules on five-minute bars catch rising stocks?

Universe: every single stock the live Korea intraday collector judged in the retained run
logs, judged every session (not only on the day it was listed), with the owner's 37억
average trading value floor (2026-12-31). A "riser" session reaches +7% intraday or closes +5% above
the prior close. Each rule fires at most once per stock per session between 09:10 and
14:30, enters at the next bar open with a limit 0.5% above the signal close, and is exited
with the -3% stock stop and the exits of ``replay_rolling_entries``. No orders, no
Telegram, no secrets.
"""
import os
import statistics as st
from collections import defaultdict
from datetime import date, datetime, time, timedelta

import replay_rolling_entries as r

START, END = time(9, 10), time(14, 30)
frames, funds, index = {}, set(), {}

def sess_list(days): return sorted(days)

def prior_close(days, day):
    prev = [d for d in days if d < day]
    return days[prev[-1]][-1]['close'] if prev else None

def avg_value(days, day, n=20):
    prev = [d for d in sorted(days) if d < day][-n:]
    if len(prev) < 5: return None
    return st.mean(sum(b['trade_value'] for b in days[d]) for d in prev)

def baselines(days, day, n=5):
    """same-clock bar volume and cumulative volume means over prior sessions"""
    prev = [d for d in sorted(days) if d < day][-n:]
    bar, cum = defaultdict(list), defaultdict(list)
    for d in prev:
        c = 0
        for b in days[d]:
            c += b['volume']; k = b['start'].time()
            bar[k].append(b['volume']); cum[k].append(c)
    f = lambda m: {k: st.mean(v) for k, v in m.items() if len(v) >= 3}
    return f(bar), f(cum)

def index_ret(day, clock):
    bars = index.get(day)
    if not bars: return None
    o = bars[0]['open']; last = None
    for b in bars:
        if b['start'].time() <= clock: last = b['close']
    return None if last is None else last / o - 1

def scan(symbol, days, day, rule):
    bars = days[day]; pc = prior_close(days, day)
    if pc is None: return None
    bvol, cvol = baselines(days, day)
    tv = vol = cum = 0; hi = 0; open_ = bars[0]['open']
    or_high = max(b['high'] for b in bars[:3]) if len(bars) >= 3 else None
    for i, b in enumerate(bars):
        tv += b['trade_value']; vol += b['volume']; cum += b['volume']
        vwap = tv / vol; prev_hi = hi; hi = max(hi, b['high'])
        clock = b['start'].time()
        if not (START <= clock <= END): continue
        gain = b['close'] / pc - 1
        if not (0.01 <= gain <= 0.05): continue
        if b['close'] <= vwap: continue
        bv, cv = bvol.get(clock), cvol.get(clock)
        rng = b['high'] - b['low']
        upper = rng == 0 or b['close'] >= b['high'] - 0.3 * rng
        green = b['close'] > b['open']
        ir = index_ret(day, clock); rs = None if ir is None else (b['close'] / open_ - 1) - ir
        ok = False
        if rule == 'vol_spike':
            ok = bv and b['volume'] >= 3 * bv and upper and green
        elif rule == 'pace':
            ok = cv and cum >= 2 * cv and or_high and b['close'] > or_high and rs is not None and rs >= 0.015
        elif rule == 'rs_high':
            ok = cv and cum >= 1.5 * cv and b['high'] >= prev_hi and rs is not None and rs >= 0.02 and upper
        if ok:
            at = b['start'] + r.BAR
            return dict(strategy=rule, at=at, limit=b['close'] * 1.005, gain=gain)
    return None

def base_signal(symbol, days, day):
    return r.first_signal(days, day, tuple(r.rolling_anchors()), fund=False)

def riser(days, day):
    pc = prior_close(days, day); bars = days[day]
    if pc is None: return None
    h = max(bars, key=lambda b: b['high'])
    return dict(up=(h['high'] / pc - 1 >= 0.07) or (bars[-1]['close'] / pc - 1 >= 0.05),
                high=h['high'], high_at=h['start'], pc=pc, close=bars[-1]['close'])



def main(hold_sessions=3):
    global frames, funds, index
    today = datetime.now(r.SEOUL).date()
    sessions = r.logged_candidates(os.environ["GITHUB_REPOSITORY"], today - timedelta(days=90), today)
    symbols = {s for rows in sessions.values() for s in rows} | {"034020", "011070"}
    frames, funds = r.download(symbols)
    import yfinance as yf
    index = r.to_bars(yf.Ticker("^KS11").history(period="60d", interval="5m", auto_adjust=False))
    stocks = {s: d for s, d in frames.items() if s not in funds}
    HOLD = hold_sessions
    first_day = min(d for days in stocks.values() for d in days) + timedelta(days=15)
    RULES = ('base_rolling', 'vol_spike', 'pace', 'rs_high')
    res = {k: dict(signals=0, on_riser=0, trades=[], lead=[], left=[]) for k in RULES}
    risers_total = 0; caught = defaultdict(set); watched = []
    for sym, days in stocks.items():
        for day in sess_list(days):
            if day < first_day: continue  # leave history for baselines
            av = avg_value(days, day)
            if av is None or av < 3.7e9: continue  # owner's 37억 average trading value rule
            rz = riser(days, day)
            if rz is None: continue
            risers_total += rz['up']
            for rule in RULES:
                sig = base_signal(sym, days, day) if rule == 'base_rolling' else scan(sym, days, day, rule)
                if sig is None: continue
                R = res[rule]; R['signals'] += 1
                if rz['up']:
                    R['on_riser'] += 1; caught[rule].add((sym, day))
                    if sig['at'] <= rz['high_at']:
                        R['lead'].append((rz['high_at'] - sig['at']).total_seconds() / 60)
                t = r.trade(days, r.daily_summary(days), day, sig, fund=False, hold_sessions=HOLD, cost_bps=25)
                if t:
                    R['trades'].append(t); R['left'].append(rz['high'] / t['entry'] - 1)
                if sym in ('034020', '011070') and rz['up']:
                    watched.append((sym, day.isoformat(), rule, sig['at'].strftime('%H:%M'),
                                    round(sig['gain']*100, 1) if 'gain' in sig else None,
                                    rz['high_at'].strftime('%H:%M'), t and {k: v['net_pct'] for k, v in t['exits'].items()}))
    print('stock-days with 37억+:', 'risers', risers_total)
    for rule in RULES:
        R = res[rule]; s = r.summarize(R['trades'])
        print(f"\n== {rule}: signals {R['signals']}, on riser days {R['on_riser']} "
              f"({R['on_riser']/max(1,R['signals'])*100:.0f}%), risers caught {len(caught[rule])}/{risers_total} "
              f"({len(caught[rule])/max(1,risers_total)*100:.0f}%), median lead to day high "
              f"{st.median(R['lead']) if R['lead'] else '-'} min")
        for m in r.EXIT_MODES: print('  ', m, s[m])
    print('\nWATCHED (riser days only):')
    for w in sorted(watched): print(w)
    # which riser days for watched symbols exist
    for sym in ('034020','011070'):
        days = stocks.get(sym, {})
        ups = [d.isoformat() for d in sorted(days) if d >= first_day and (riser(days,d) or {}).get('up')]
        print(sym, 'riser days:', ups)


if __name__ == "__main__":
    main(int(os.environ.get("HOLD_SESSIONS", "3")))
