"""Select a small observation lane without turning sector strength into a buy."""
import re

from candidate_selection import (
    MIN_DEMAND_VOLUME_RATIO, MIN_AVERAGE_TURNOVER, liquidity_rejection_reason, meets_price_floor,
    instrument_rejection_reason,
)
from research_asset import is_fund
from supply_flow import number
from theme_sectors import theme_membership
from surge_continuation import GAIN_CAP as LEADER_GAIN_CAP

# 2026-12-28 owner: one more theme slot (was 2).
SLOTS = 3
# A name already near the 30% daily limit is usually locked and cannot be bought that day; it
# used to take a live slot (2026-12-07: 한국정보인증 +29.9% ahead of tradable peers). It is
# skipped live and handed to the next morning's watch instead (2026-12-28 owner).
LIMIT_LOCK_GAIN = 29.5

CONTINUATION_SLOTS = 2


def limit_close_watch(report, session):
    """Basket members that closed at the daily limit on ``session``, most turnover first.

    The live lane skips them because a locked name cannot be filled; the next morning is
    the first chance to see whether the move continues. Same liquidity and risk gates.
    """
    membership = theme_membership('KR')
    picks = []
    for row in report.get('results', ()):
        symbol = row.get('symbol')
        if row.get('market') != 'KR' or symbol not in membership or row.get('nonchart_risk') or is_fund(row):
            continue
        v = row.get('indicators') or {}
        move, price, volume = map(lambda k: number(v.get(k)), ('return_1d', 'price', 'volume'))
        if (v.get('data_date') != session or v.get('breakdown') or move is None
                or move * 100 < LIMIT_LOCK_GAIN or price is None or volume is None
                or liquidity_rejection_reason(row, 'KR')):
            continue
        picks.append((-(price * volume), -move, symbol, row.get('name') or symbol, membership[symbol][0]))
    return sorted(picks)


def opening_watch(report, session):
    """Previous completed session only; accept documented leading-theme members.

    Names that closed at the daily limit come first, then leading-theme members.
    """
    rows = {r['symbol']: r for r in report.get('results', ()) if r.get('market') == 'KR'}
    limit_choices = limit_close_watch(report, session)
    choices = []
    for snapshot in report.get('theme_sectors') or ():
        if (snapshot.get('market') != 'KR' or snapshot.get('data_date') != session
                or snapshot.get('intraday') is not False or not snapshot.get('benchmark_aligned')):
            continue
        for theme in snapshot.get('rows') or ():
            multiple = number(theme.get('inflow_multiple'))
            if (theme.get('data_date') != session or theme.get('state') != '주도'
                    or theme.get('dumping') or (number(theme.get('market_excess_pct')) or 0) <= 0
                    or multiple is None or multiple <= 1):
                continue
            for symbol in theme.get('symbols') or ():
                row = rows.get(symbol)
                if not row or row.get('nonchart_risk') or is_fund(row):
                    continue
                v = row.get('indicators') or {}
                volume, move, strength = map(lambda k: number(v.get(k)),
                                             ('volume_ratio', 'return_1d', 'relative_strength'))
                if (v.get('data_date') != session or not v.get('overheated') or v.get('breakdown')
                        or volume is None or volume < MIN_DEMAND_VOLUME_RATIO
                        or move is None or move <= 0 or strength is None or strength <= 0
                        or liquidity_rejection_reason(row, 'KR')):
                    continue
                choices.append((-multiple, -move, symbol,
                                row.get('name') or symbol, theme['name']))
    selected = {}
    for _, _, symbol, name, theme in [*limit_choices, *sorted(choices)]:
        selected.setdefault(symbol.split('.')[0], dict(symbol=symbol, name=name, theme=theme,
                                                       source='previous_theme'))
        if len(selected) == SLOTS:
            break
    for _, _, symbol, _, _ in limit_choices:
        if symbol.split('.')[0] in selected:
            selected[symbol.split('.')[0]]['limit_close'] = True
    return selected


def rank_watch(ranks, *, fund_name):
    """A capped live lane from the same KIS rank response; require a rising peer."""
    membership = {s.split('.')[0]: (s, themes) for s, themes in theme_membership('KR').items()}
    venues = {}
    for r in ranks:
        code = str(r.get('mksc_shrn_iscd') or '')
        name = str(r.get('hts_kor_isnm') or code)
        turnover, gain, price = map(lambda k: number(r.get(k)), ('acml_tr_pbmn', 'prdy_ctrt', 'stck_prpr'))
        if (not re.fullmatch(r'[0-9A-Z]{6}', code) or code not in membership
                or fund_name.search(name) or instrument_rejection_reason(code, name)
                or price is None or not meets_price_floor(code, 'KR', price)
                or turnover is None or turnover < MIN_AVERAGE_TURNOVER['KR']
                or gain is None or gain <= 0):
            continue
        symbol, themes = membership[code]
        venues.setdefault(symbol, (turnover, gain, name, themes))
    peers = {}
    for symbol, (_, _, _, themes) in venues.items():
        for theme in themes:
            peers.setdefault(theme, set()).add(symbol)
    picks = [(-turnover, -gain, symbol, name, theme)
             for symbol, (turnover, gain, name, themes) in venues.items()
             if LEADER_GAIN_CAP < gain < LIMIT_LOCK_GAIN
             for theme in themes if len(peers[theme]) >= 2]
    return _take(picks, 'intraday_theme')



def rank_continuation_watch(ranks, *, fund_name, listings, exclude=()):
    """Capture above-cap liquid stocks even before company/theme evidence arrives."""
    choices = []
    for r in ranks:
        code = str(r.get('mksc_shrn_iscd') or '')
        name = str(r.get('hts_kor_isnm') or code)
        turnover, gain, price = map(lambda k: number(r.get(k)), ('acml_tr_pbmn', 'prdy_ctrt', 'stck_prpr'))
        if (code not in listings or code in exclude or fund_name.search(name)
                or instrument_rejection_reason(code, name) or price is None
                or not meets_price_floor(code, 'KR', price)
                or turnover is None or turnover < MIN_AVERAGE_TURNOVER['KR']
                or gain is None or gain <= LEADER_GAIN_CAP):
            continue
        choices.append((-turnover, -gain, code, name))
    picked = {}
    for _, _, code, name in sorted(choices):
        picked.setdefault(code, dict(symbol=listings[code], name=name, source='rank_continuation'))
        if len(picked) >= CONTINUATION_SLOTS:
            break
    return picked

def _take(picks, source):
    selected = {}
    for _, _, symbol, name, theme in sorted(picks):
        selected.setdefault(symbol.split('.')[0], dict(symbol=symbol, name=name, theme=theme,
                                                       source=source))
        if len(selected) == SLOTS:
            break
    return selected


def add_watch_symbols(symbols, watched, limit=18):
    """Reserve room for the new lane, without changing ordinary candidates' order."""
    extra = list(watched)[:limit]
    ordinary = [s for s in dict.fromkeys(symbols) if s not in watched]
    return ordinary[:limit - len(extra)] + extra
