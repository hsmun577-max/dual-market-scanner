"""Deterministic market/asset routing, not an estimated probability or proven edge.

The existing strategies retain their own setup, liquidity, evidence and entry checks.
This layer only limits which of them is appropriate to evaluate in this context.
Thresholds are research hypotheses until a point-in-time out-of-sample replay exists.
"""
import math
from datetime import date, datetime, timedelta

from candidate_selection import is_inverse

VERSION = 'context-routing-v1'
STRATEGIES = ('trend', 'early_ma_alignment', 'earnings_catalyst', 'event_catalyst',
              'bottom_rebound', 'oversold_rebound')
LABELS = {'risk_on': '상승 우위', 'risk_off': '하락 우위', 'stress': '변동성 경계',
          'unknown': '시장 방향 미확인', 'inverse_aligned': '기초자산 하락·인버스 방향 일치',
          'inverse_opposed': '인버스 방향 불일치'}


def number(value):
    return (float(value) if isinstance(value, (int, float)) and not isinstance(value, bool)
            and math.isfinite(value) else None)


def _macro(row, at):
    block = row.get('strategy_market_context') or {}
    try:
        stamp = datetime.fromisoformat(str(block.get('observed_at')).replace('Z', '+00:00'))
        if stamp.utcoffset() is None or not at - timedelta(hours=36) <= stamp <= at:
            return {}, 'macro_stale_or_missing'
    except (ValueError, TypeError):
        return {}, 'macro_stale_or_missing'
    sentiment = dict(block.get('sentiment') or {})
    # A fresh report wrapper must not make a stale/future market quote fresh.
    for detail, fields in (('vix', ('vix', 'vix_change_pct')),
                           ('us10y', ('us10y', 'us10y_change_pt')),
                           ('dollar', ('dollar_index', 'dollar_trend', 'dollar_change_20d_pct'))):
        try:
            data_day = date.fromisoformat(sentiment['details'][detail]['data_date'])
            valid = at.date() - timedelta(days=4) <= data_day <= at.date()
        except (KeyError, TypeError, ValueError):
            valid = False
        if not valid:
            for field in fields:
                sentiment.pop(field, None)
    try:
        credit_day = date.fromisoformat(sentiment['risk_mix']['data_date'])
        credit_valid = at.date() - timedelta(days=4) <= credit_day <= at.date()
    except (KeyError, TypeError, ValueError):
        credit_valid = False
    if not credit_valid:
        sentiment.pop('hyg_ief_trend', None)
    return sentiment, None


def route_strategies(row, at):
    """Select permitted tracks from information available at the decision time."""
    if at.utcoffset() is None:
        raise ValueError('strategy decision requires an aware time')
    values = row.get('indicators') or {}
    inverse = is_inverse(row.get('symbol', ''), row.get('name', ''), row.get('asset_type', ''))
    macro, macro_gap = _macro(row, at)
    vix = number(macro.get('vix'))
    volatility = number(values.get('volatility_20d'))
    yield_change = number(macro.get('us10y_change_pt'))
    headwinds = [name for name, present in (
        ('vix_elevated', vix is not None and vix >= 25),
        ('yield_rising', yield_change is not None and yield_change >= .08),
        ('dollar_strong', macro.get('dollar_trend') == '강세'),
        ('credit_risk_off', macro.get('hyg_ief_trend') == 'risk_off')) if present]
    stressed = ((vix is not None and vix >= 30) or (volatility is not None and volatility >= .05)
                or len(headwinds) >= 2)
    direction = values.get('market_above_ma20')
    index_day, stock_day = values.get('market_ma20_date'), values.get('data_date')
    if ((index_day and stock_day and index_day != stock_day)
            or (number(values.get('market_lag_sessions')) or 0) > 0):
        direction = None
    regime = 'risk_on' if direction is True else 'risk_off' if direction is False else 'unknown'
    allowed = list(STRATEGIES)
    reasons, caveats = [], []
    if macro_gap:
        caveats.append(macro_gap)
    rs = number(values.get('relative_strength'))
    demand = number(values.get('volume_ratio'))
    strong = (rs is not None and rs > 0 and values.get('obv_rising') is True
              and demand is not None and demand >= 1.8)
    price, ma20 = number(values.get('price')), number(values.get('ma20'))
    state = ('recovery' if values.get('rebound') or (price and ma20 and price < ma20)
             else 'trend' if price and ma20 and price > ma20 else 'unverified')

    if inverse:
        underlying = values.get('inverse_underlying_below_ma20')
        regime = 'inverse_aligned' if underlying is True else 'inverse_opposed'
        # An inverse rebound is not evidence that the underlying is falling.
        allowed = ['trend', 'early_ma_alignment'] if underlying is True else []
        reasons.append('own_underlying_direction_required')
    elif regime == 'risk_off':
        allowed = ['earnings_catalyst', 'event_catalyst', 'bottom_rebound', 'oversold_rebound']
        if strong:
            allowed.extend(['trend', 'early_ma_alignment'])
            reasons.append('relative_strength_and_demand_exception')
        else:
            reasons.append('weak_market_requires_reversal_or_verified_catalyst')
    elif regime == 'unknown':
        caveats.append('market_direction_unverified')
        # Do not call a missing market reading an aligned trade. A dated catalyst or
        # independently qualifying reversal remains researchable on its own evidence.
        allowed = ['earnings_catalyst', 'event_catalyst', 'bottom_rebound', 'oversold_rebound']

    if stressed and not inverse:
        regime = 'stress'
        allowed = [name for name in allowed if name in ('earnings_catalyst', 'event_catalyst', 'bottom_rebound')]
        reasons.append('stress_avoids_unconfirmed_momentum_and_oversold_only_entry')
        if not strong:
            allowed = [name for name in allowed if name != 'bottom_rebound']
    if row.get('nonchart_risk') or values.get('breakdown') or values.get('overheated'):
        allowed = []
        reasons.append('risk_or_price_structure_block')
    return dict(version=VERSION, assessed_at=at.isoformat(), market_regime=regime,
                market_label=LABELS[regime], stock_state=state, inverse=inverse,
                allowed_strategies=allowed, reasons=reasons, caveats=caveats,
                macro_headwinds=headwinds,
                inputs=dict(market_above_ma20=direction, relative_strength=rs,
                            volume_ratio=demand, vix=vix, volatility_20d=volatility,
                            inverse_underlying_below_ma20=values.get('inverse_underlying_below_ma20')),
                validation_status='out_of_sample_edge_not_verified')


def allows(context, strategy):
    return strategy in context['allowed_strategies']


def explanation(context):
    return f"{context['market_label']} · 종목 { {'recovery': '회복', 'trend': '상승 추세', 'unverified': '상태 미확인'}[context['stock_state']]}"
