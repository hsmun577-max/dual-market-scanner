"""Preopen recommendations are conditional plans, never a live execution confirmation."""
from datetime import datetime,timedelta,timezone
from collections import Counter
import math
from candidate_selection import (EVENT_SUPPORT_LIFTABLE_REASONS,
                                 liquidity_rejection_reason,candidate_rejection_reason,
                                 market_entry_rejection_reason,early_entry_block_reason,
                                 EARLY_ENTRY_LIFTABLE_REASONS,MIN_DEMAND_VOLUME_RATIO)
import rebound_track
import early_entry_track
import headwind_watch
import catalyst_track
from strategy_router import route_strategies, allows
from advance_policy import ADVANCE_SCORE_FLOOR, advance_context,eligible_for_advance_research
from catalyst_track import confirmed_catalyst,liftable_reason,stamp
from entry_policy import entry_policy_snapshot, reward_check, score_floor
from exit_policy import (DEFAULT_EXIT_POLICY, FUND_STOP_PCT, STOCK_STOP_PCT, exit_policy_for,
                         policy_snapshot, stop_basis)

INCOMPLETE_REASONS={'analysis_stale_or_missing','analysis_incomplete','price_session_mismatch',
                    'missing_indicators','invalid_average_price','entry_tick_missing','inverse_underlying_unverified'}


def _number(value):
    if isinstance(value,bool):return None
    try:
        result=float(value)
    except (TypeError,ValueError):return None
    return result if math.isfinite(result) else None


def catalyst_observation(row,evidence,at,status,score,lift_reason):
    """A forward record of one confirmed catalyst and what the screen did with it.

    Nothing here changes a score or an entry. It is the sample that decides, three months
    from now, whether a confirmed contract on expanding volume deserves to lift a market
    headwind (design note B3): the study could not settle that on history alone, and the
    only other way to answer it is another backtest.
    """
    observed=stamp(evidence.get('observed_at'));values=row.get('indicators') or {}
    volume=_number(values.get('volume_ratio'))
    return dict(symbol=row.get('symbol'),market=row.get('market'),name=row.get('name'),
        kind=evidence.get('kind'),summary=evidence.get('summary'),
        source=evidence.get('source'),observed_at=evidence.get('observed_at'),
        filing_date=observed.date().isoformat() if observed else None,
        elapsed_days=round((at-observed).total_seconds()/86400,1) if observed else None,
        # `conditional_buy`는 막힌 것이 아니라 그날 계획이 나간 경우다.
        blocked_reason=status,composite_score=_number(score),
        volume_ratio=volume,
        volume_1_2x=bool(volume is not None and volume>=MIN_DEMAND_VOLUME_RATIO),
        market_above_ma20=values.get('market_above_ma20'),liftable_reason=lift_reason)


def catalyst_plan(row, forecast, evidence, at, reference_date, expires_session, score, strategy):
    """A prior-close band entry for a confirmed catalyst: identify it early, never chase.

    The band is the previous session's close less half the 14-day ATR. For an earnings
    catalyst the previous close is also the ceiling: the market has already priced the
    reported figure into the open. A non-earnings catalyst (supply contract, clinical
    approval, policy news) may be bought up to +2% over that close — the 10-year study
    found the gap-up plans it never bought returned +3.27% (61.0% win) against −0.04% for
    the earnings ones. The upside case still has to leave the +6% policy room.
    """
    values=row['indicators']; price=values['price']; policy=exit_policy_for(row)
    for key in ('bull_price','base_price'):
        value=forecast.get(key)
        if not isinstance(value,(int,float)) or isinstance(value,bool) or not math.isfinite(value):
            return 'catalyst_outlook_not_positive',None
    if forecast['base_price']<=price:
        return 'catalyst_outlook_not_positive',None
    tick=(row.get('company_analysis') or {}).get('price_tick',.01 if row.get('market')=='US' else None)
    if not isinstance(tick,(int,float)) or isinstance(tick,bool) or not math.isfinite(tick) or tick<=0:
        return 'entry_tick_missing',None
    from tradable_signal import floor_order_price
    order_type = dict(overseas=row.get('market') == 'US', fund=policy.stop_pct == FUND_STOP_PCT)
    if forecast['bull_price'] / (1 + policy.take_profit_pct) < price:
        return 'insufficient_catalyst_upside_room',None
    # The reward gate stays on the previous close: widening the ceiling must not shrink
    # the reward an actual fill is measured against. The execution check re-reads it on
    # the real ask (`tradable_signal.evaluate`), so a +2% fill still has to clear the gate.
    reference_limit = floor_order_price(price, **order_type)
    ceiling_pct = catalyst_track.entry_ceiling_pct(evidence)
    entry_limit = (floor_order_price(price * (1 + ceiling_pct / 100), **order_type)
                   if ceiling_pct > 0 else reference_limit)
    reward = reward_check(row, reference_limit, forecast['base_price'])
    if not reward['allowed']:
        return 'insufficient_expected_reward', None
    entry_floor=None
    atr=values.get('atr14_pct')
    if isinstance(atr,(int,float)) and not isinstance(atr,bool) and math.isfinite(atr) and atr>0:
        entry_floor=max(tick,floor_order_price(price*(1-.5*atr/100), **order_type))
    plan=dict(status='conditional_buy',confirmed=False,entry_limit=entry_limit,
        entry_floor=entry_floor,strategy=strategy,
        reference_price=price,reference_date=reference_date,
        generated_at=at.isoformat(),composite_score=score,
        entry_requirements=dict(min_score=score_floor(row, strategy), **reward),
        caveats=list(forecast.get('caveats',[])),
        entry_basis='source_dated_catalyst_pullback_band',fresh_execution_quote_required=True,
        # How far above the previous close this plan may be filled, and why.
        entry_ceiling_pct=ceiling_pct,
        entry_ceiling_basis=('prior_close_plus_non_earnings_allowance' if ceiling_pct>0
                             else 'prior_close_earnings_catalyst'),
        prior_close_limit=reference_limit,
        target_basis='upside_scenario_not_expected_return',expires_session=expires_session,
        market_regime_lifted=False,
        # The stop follows the instrument: −2% on a fund, −3% on a single stock.
        take_profit_pct=policy.take_profit_pct,
        take_profit_mode=policy.take_profit_mode,exit_policy=policy_snapshot(policy),
        **stop_basis(row),
        catalyst=dict(evidence))
    return 'conditional_buy',plan


def early_lane(row, forecast, at, reference_date, expires_session, score):
    """Existing early-entry gates, shared by production and comparison."""
    reason = early_entry_block_reason(row, row['market'])
    if reason:
        return reason, None
    qualifier = early_entry_track.qualifier(row)
    if not qualifier:
        return 'early_entry_qualifier_missing', None
    if score < score_floor(row, 'early_ma_alignment'):
        return 'composite_score_below_policy', None
    status, plan = early_entry_track.entry_plan(
        row, forecast, reference_date, expires_session, at, row['market'],
        next_open=early_entry_track.observed_open(row['indicators']),
        qualifier_reason=qualifier)
    if plan:
        price = plan.get('entry_limit') or plan.get('flat_open_entry_limit')
        risk = reward_check(row, price, forecast.get('base_price'))
        if not risk['allowed']:
            return 'insufficient_expected_reward', None
        plan['entry_requirements'] = dict(min_score=score_floor(row, 'early_ma_alignment'), **risk)
    return status, plan


def trend_gate(row, trend_reason, event_support, score):
    if trend_reason and (not event_support or trend_reason not in EVENT_SUPPORT_LIFTABLE_REASONS):
        return trend_reason
    return 'composite_score_below_policy' if score < score_floor(row) else None


def parallel_plan_checks(row, forecast, at, reference_date, expires_session, *,
                         routing, score, rebound, early, trend_reason, event_support,
                         reward, catalyst, lift_reason, ready_evidence, catalyst_evidence):
    """Independent checks on the same point-in-time inputs; not an execution path."""
    values = row['indicators']
    checks = {}
    def checked(lane, applicable, fn, *, observation_only=False):
        if not applicable:
            status, plan_ready = 'setup_not_present', False
        elif not allows(routing, lane):
            status, plan_ready = 'strategy_market_mismatch', False
        else:
            status, plan_ready = fn()
        checks[lane] = dict(status=status, conditional=bool(plan_ready and status=='conditional_buy'),
                            observation_only=observation_only)

    def disclosure(kind, evidence):
        if kind=='earnings_catalyst' and score<score_floor(row, kind):
            return 'catalyst_score_below_policy', False
        if kind=='event_catalyst' and score<score_floor(row):
            return 'composite_score_below_policy', False
        return catalyst_plan(row, forecast, evidence, at, reference_date, expires_session, score, kind)

    checked('earnings_catalyst', lift_reason and ready_evidence,
            lambda:disclosure('earnings_catalyst',catalyst_evidence))
    checked('event_catalyst', catalyst,
            lambda:disclosure('event_catalyst',forecast.get('catalyst_context',{})))
    checked('early_ma_alignment', early,
            lambda:early_lane(row,forecast,at,reference_date,expires_session,score))
    if rebound:
        checked(rebound['strategy'], True, lambda:rebound_track.rebound_plan(
            rebound,values,reference_date,expires_session,at,row['market'],
            next_open=rebound_track.observed_open(values),caveats=forecast.get('caveats',[])),
            observation_only=True)
    def trend():
        blocked = trend_gate(row,trend_reason,event_support,score)
        if not blocked and not reward['allowed']:
            blocked = 'insufficient_expected_reward'
        return (blocked, False) if blocked else ('conditional_buy', True)
    checked('trend', True, trend)
    return checks


def session_dates(report,at=None):
    """Use the calendar's completed session and let evaluation reject stale rows."""
    at=at or datetime.now(timezone.utc)
    from scanner import last_completed_session
    markets = {row['market'] for row in report.get('results', []) if 'company_analysis' in row}
    return {market: last_completed_session(market, at).isoformat()
            for market in ('KR', 'US') if market in markets}


def next_session(day,market):
    """The session a plan built from ``day``'s close applies to."""
    from exchange_calendars import get_calendar
    try:
        return get_calendar('XKRX' if market=='KR' else 'XNYS').next_session(day).date().isoformat()
    except (KeyError,ValueError):return None


def _expected_session(previous_session,market):
    if isinstance(previous_session,dict):return previous_session.get(market)
    return previous_session


def preopen_session_for(report,market=None):
    """그 시장의 계획 세션(그 시장의 다음 거래일).

    두 시장의 다음 거래일은 휴장일이 다르면 갈린다(예: KRX 연말 휴장 → 2027-01-04,
    US → 2026-12-31). `evaluate_preopen_markets`가 시장별 값을 `market_sessions`에 보존하므로
    메시지·`today_buy`는 그 시장의 값을 먼저 읽고, 없으면 보고서 전역 `preopen_session`을 본다.
    """
    report=report or {}
    targets=report.get('market_sessions')
    if market and isinstance(targets,dict) and isinstance(targets.get(market),str):
        return targets[market]
    value=report.get('preopen_session')
    if isinstance(value,dict):
        return _expected_session(value,market) if market else None
    return value


def evaluate_preopen(report, previous_session, at=None, market=None, target_session=None):
    """Score the analysed candidates into conditional plans.

    ``previous_session`` is either one date or a mapping of market to date, because the
    Korean and US scans close on different local days. ``market`` restricts the pass to
    one market so a multi-market report can merge the two without double counting.
    ``target_session`` is the session the plans are for; when omitted the report's
    ``preopen_session`` is used (a single-market delivery keeps it as one date).
    """
    at=at or datetime.now(timezone.utc)
    if at.utcoffset() is None: raise ValueError('Timezone-aware decision time required')
    session=target_session if target_session is not None else preopen_session_for(report,market)
    counts=Counter(); missing=Counter(); caveats=Counter(); recommendations=[]; advance=[]; catalyst_picks=[]; rebound_picks=[]; early_picks=[]; observations=[]; watch=[]; risk_exclusions=[]
    shadow_alternatives=[]; shadow_checked=0
    for row in report.get('results',[]):
        if market is not None and row.get('market')!=market: continue
        row.pop('preopen_signal',None)
        row.pop('advance_signal',None)
        row.pop('preopen_shadow',None)
        row.pop('reward_diagnostics',None)
        if 'company_analysis' not in row or row.get('after_close_research_only'):
            continue
        company=row['company_analysis']; forecast=row.get('company_forecast',{})
        if report.get('asset_regime'):
            row['strategy_market_context'] = report['asset_regime']
        routing = route_strategies(row, at)
        row['strategy_context'] = routing
        status=None
        try:
            generated=datetime.fromisoformat(forecast.get('generated_at',''))
            fresh=generated.utcoffset() is not None and at-timedelta(minutes=30)<=generated<=at
        except (ValueError,TypeError): fresh=False
        score=forecast.get('composite_score')
        if not fresh: status='analysis_stale_or_missing'
        elif not isinstance(score,(int,float)) or not math.isfinite(score):
            # Only an integrity gap withholds the score (see company_forecast.BLOCKING_GAPS).
            status='analysis_incomplete'
            missing.update(forecast.get('missing_dimensions',[]))
        elif row.get('indicators',{}).get('data_date')!=_expected_session(previous_session,row.get('market')):
            status='price_session_mismatch'
        if status:
            counts[status]+=1
            row['preopen_decision']=status
            continue
        caveats.update(forecast.get('caveats',[]))
        reason=liquidity_rejection_reason(row,row['market'])
        values=row['indicators']; price=values['price']
        early=advance_context(company,values,at)
        if early['eligible'] and score>=ADVANCE_SCORE_FLOOR and eligible_for_advance_research(row,row['market']):
            row['advance_signal']=dict(status='advance_candidate',confirmed=False,**early)
            advance.append(row['symbol'])
        graph=company.get('event_analysis',{}).get('economic_graph',{})
        event_support=any(link.get('direction',0)>0 for link in graph.get('links',[])) or any(
            link.get('watch_bias')=='positive_policy_sympathy' and link.get('source_url')
            for link in graph.get('expectation_links',[]))
        trend_reason=candidate_rejection_reason(row,row['market'])
        inverse_rejection = market_entry_rejection_reason(values, row)
        catalyst=forecast.get('catalyst_context',{}).get('eligible') is True
        # A confirmed, quantified disclosure may override a soft chart rejection. The
        # safety blocks (liquidity, price, breakdown, extended, fund) are checked inside
        # ``liftable_reason`` and can never be lifted here.
        lift_reason=liftable_reason(row,row['market'])
        # The evidence is read for every analysed name, not only for the liftable ones: the
        # observation log needs the catalysts the screen never had a chance to lift.
        catalyst_evidence=confirmed_catalyst(company,at,row.get('market'))
        ready_evidence=catalyst_evidence.get('eligible') is True
        strategy='trend'; plan=None
        from tradable_signal import floor_order_price
        policy=exit_policy_for(row)
        entry_limit = (floor_order_price(price, overseas=row.get('market') == 'US',
                                         fund=policy.stop_pct == FUND_STOP_PCT) if not reason else None)
        reward = reward_check(row, entry_limit, forecast.get('base_price'))
        reference_date=_expected_session(previous_session,row.get('market'))
        # The reversal tracks read their own candle and are never lifted by the momentum
        # gate; they are also refused by its safety blocks (liquidity, breakdown, an
        # overheated or extended price). They sit after the confirmed-catalyst plan (a
        # quantified disclosure is the stronger evidence) and before the regime branch, so
        # a downtrend cannot hold them back and a name the screen would refuse as
        # ``unconfirmed_uptrend`` can still be planned here.
        rebound=rebound_track.setup(values)
        # The short-term early-entry track reads the first sessions of an average alignment
        # (``unconfirmed_uptrend``/``weak_relative_trend`` by the momentum gate) and enters
        # on the next open less 1%. Its own safety list — liquidity, breakdown, an extended
        # price and the market regime — is read beside it, so "early" never means "unsafe".
        early=early_entry_track.setup(values)
        if reason: status=reason
        elif row.get('nonchart_risk'):
            # 리스크 공시 안전장치(2026-11-27): 최근 5세션 안에 유상증자·CB·감자, 횡령·배임·
            # 소송·의견거절·관리종목, 최대주주변경·자사주처분 공시가 있는 종목은 어느 트랙
            # (촉매·반등·단기 초입 포함)으로도 매수 후보가 되지 않는다. 10년 검증에서 전환
            # 초입의 리스크 공시군은 10일 −1.28~−0.38%p, 승률 45%(기준 48%)였다. 필터가 아니라
            # 안전장치이므로 배제 사유를 `buy_evaluation.risk_disclosure_exclusions`에 남긴다.
            status='risk_disclosure_excluded'
        elif inverse_rejection:
            status=inverse_rejection
        elif values['ma20']<=0: status='invalid_average_price'
        elif values.get('breakdown'): status='breakdown'
        elif not catalyst and (values.get('overheated') or values.get('return_5d',0)>.12 or price/values['ma20']>1.08):
            status='extended_price'
        # Prior-session volume is measured against the preceding 20 completed
        # sessions. A catalyst can soften chart criteria, never this demand floor.
        elif values['volume_ratio'] < MIN_DEMAND_VOLUME_RATIO:
            status='below_daily_volume_floor'
        shared_block = status
        if shared_block:
            pass
        elif lift_reason and ready_evidence and allows(routing, 'earnings_catalyst') and score<score_floor(row, 'earnings_catalyst'):
            status='catalyst_score_below_policy'
        elif lift_reason and ready_evidence and allows(routing, 'earnings_catalyst'):
            status,plan=catalyst_plan(row,forecast,catalyst_evidence,at,reference_date,
                session,score,'earnings_catalyst')
            if plan: strategy='earnings_catalyst'
        elif rebound and allows(routing, rebound['strategy']):
            status,plan=rebound_track.rebound_plan(rebound,values,reference_date,
                session,at,row.get('market') or market or 'KR',
                next_open=rebound_track.observed_open(values),
                caveats=forecast.get('caveats',[]))
            if plan: strategy=plan['strategy']
        elif early and allows(routing, 'early_ma_alignment'):
            status,plan=early_lane(row,forecast,at,reference_date,session,score)
            if plan:
                strategy=plan['strategy']
        elif blocked := trend_gate(row,trend_reason,event_support,score):
            status=blocked
        elif catalyst and allows(routing, 'event_catalyst'):
            status,plan=catalyst_plan(row,forecast,forecast.get('catalyst_context',{}),at,
                reference_date,session,score,'event_catalyst')
            if plan: strategy='event_catalyst'
        elif not reward['allowed']:
            status='insufficient_expected_reward'
        else:
            status='conditional_buy'
        if status == 'conditional_buy' and not allows(routing, strategy):
            status, plan = 'strategy_market_mismatch', None
        if plan:
            plan['strategy_context'] = routing
            plan['strategy_selection_basis'] = 'market_and_asset_context'
        if plan:
            row['preopen_signal']=plan
            recommendations.append(row['symbol'])
            if plan.get('strategy')=='earnings_catalyst': catalyst_picks.append(row['symbol'])
            elif plan.get('track')=='early_entry': early_picks.append(row['symbol'])
            elif plan.get('track')=='rebound': rebound_picks.append(row['symbol'])
        elif status=='conditional_buy':
            row['preopen_signal']=dict(status=status,confirmed=False,entry_limit=entry_limit,
                entry_floor=None,strategy=strategy,entry_requirements=dict(min_score=score_floor(row), **reward),
                reference_price=price,reference_date=_expected_session(previous_session,row.get('market')),
                generated_at=at.isoformat(),composite_score=score,
                caveats=list(forecast.get('caveats',[])),
                entry_basis='source_dated_catalyst_pullback_band' if catalyst else 'previous_session_close_limit_not_current_market_quote',
                fresh_execution_quote_required=True,
                target_basis='upside_scenario_not_expected_return' if catalyst else 'base_scenario',
                expires_session=session,
                take_profit_pct=policy.take_profit_pct,
                take_profit_mode=policy.take_profit_mode,exit_policy=policy_snapshot(policy),
                **stop_basis(row))
            row['preopen_signal']['strategy_context'] = routing
            if trend_reason and event_support:
                row['preopen_signal']['require_live_volume'] = True
            recommendations.append(row['symbol'])
        counts[status]+=1; row['preopen_decision']=status
        # Preserve a point-in-time comparison for the selected strategy without changing
        # its decision. Only after freshness/score/date validation; shared blockers remain.
        from reward_diagnostics import diagnostic
        row['reward_diagnostics'] = dict(diagnostic(row, entry_limit or price,
            structural=values.get('entry_structure')), baseline_decision=status,
            baseline_strategy=(row.get('preopen_signal') or {}).get('strategy'),
            shared_block=shared_block, reference_date=reference_date)
        if not shared_block:
            checks = parallel_plan_checks(
                row,forecast,at,reference_date,session,
                routing=routing,score=score,rebound=rebound,early=early,trend_reason=trend_reason,
                event_support=event_support,reward=reward,catalyst=catalyst,lift_reason=lift_reason,
                ready_evidence=ready_evidence,catalyst_evidence=catalyst_evidence)
            selected=(row.get('preopen_signal') or {}).get('strategy')
            alternatives=[lane for lane,c in checks.items() if lane!=selected and c['conditional']
                          and not c['observation_only']]
            row['preopen_shadow']=dict(mode='comparison_only',baseline_decision=status,
                                      baseline_strategy=selected,alternatives=alternatives,lanes=checks)
            shadow_checked+=1
            if alternatives:
                shadow_alternatives.append(dict(symbol=row['symbol'],market=row['market'],
                    baseline_decision=status,baseline_strategy=selected,alternatives=alternatives))
        if status=='risk_disclosure_excluded':
            risk=row.get('nonchart_risk') or {}
            risk_exclusions.append(dict(symbol=row.get('symbol'),market=row.get('market'),
                name=row.get('name'),kind=risk.get('kind'),label=risk.get('label'),
                title=risk.get('title'),published_at=risk.get('published_at')))
        if values.get('market_above_ma20') is False and status != 'conditional_buy' and headwind_watch.gate_held(row, status):
            item = headwind_watch.observation(row)
            if item:
                watch.append(item)
        if ready_evidence:
            observations.append(catalyst_observation(row,catalyst_evidence,at,status,score,lift_reason))
    nxt_recheck = []
    if market != 'US':
        from kr_opening_context import active
        decisions = {row.get('symbol'): row.get('preopen_decision')
                     for row in report.get('results', []) if row.get('market') == 'KR'
                     and 'company_analysis' in row}
        for item in active(report.get('kr_opening_context'), _expected_session(previous_session,'KR'), at):
            prior = decisions.get(item['symbol'])
            decision = ('risk_disclosure_excluded' if item.get('prior_risk') or prior == 'risk_disclosure_excluded' else
                        'existing_conditional_plan' if prior == 'conditional_buy' else
                        'opening_live_recheck')
            nxt_recheck.append({**item, 'status': decision, 'prior_decision': prior, 'confirmed': False})
    evaluated=sum(counts.values())
    excluded=sum(counts[s] for s in INCOMPLETE_REASONS)
    report['buy_evaluation']=dict(completed=bool(evaluated) and not excluded,
        decision_completed=evaluated-excluded, data_excluded=excluded,
        connected=True,mode='conditional_preopen',scope='analysed_candidates',
        previous_session=_expected_session(previous_session,market) if market else previous_session,
        generated_at=at.isoformat(),evaluated=evaluated,
        counts=dict(counts),missing_dimensions=dict(missing),caveats=dict(caveats),
        recommendations=recommendations,
        strategy_shadow=dict(checked=shadow_checked, alternatives=shadow_alternatives, live=False),
        advance_candidates=advance,
        catalyst_candidates=catalyst_picks,
        catalyst_observation=observations,
        risk_disclosure_exclusions=risk_exclusions,
        nxt_recheck=nxt_recheck,
        early_entry_candidates=early_picks,
        rebound_candidates=rebound_picks,
        headwind_watch=watch,
        policy=dict(**entry_policy_snapshot(),
                    market_direction_gate="adaptive_context",
                    minimum_daily_volume_ratio=MIN_DEMAND_VOLUME_RATIO,
                    stop_pct=dict(fund=FUND_STOP_PCT,stock=STOCK_STOP_PCT),take_profit_pct=6,
                    take_profit_mode=DEFAULT_EXIT_POLICY.take_profit_mode,
                    early_entry=dict(entry_offset_pct=early_entry_track.ENTRY_OFFSET_PCT,
                                     hold_sessions=early_entry_track.HOLD_SESSIONS,
                                     min_volume_ratio=early_entry_track.MIN_VOLUME_RATIO,
                                     max_alignment_days=early_entry_track.MAX_ALIGNMENT_DAYS,
                                     max_above_ma20_pct=early_entry_track.MAX_ABOVE_MA20*100,
                                     qualifiers=sorted(early_entry_track.QUALIFIER_LABELS),
                                     lifted_reasons=sorted(EARLY_ENTRY_LIFTABLE_REASONS),
                                     stop_pct='instrument_split',
                                     take_profit_pct=6),
                    rebound=dict(gap_cancel_pct=rebound_track.GAP_CANCEL_PCT,
                                 hold_sessions=rebound_track.HOLD_SESSIONS,
                                 stop_policy=rebound_track.STOP_POLICY,
                                 score_gate_applied=False,
                                 trades={name:dict(entry_offset_pct=track['entry_offset_pct'])
                                         for name,track in rebound_track.CONFIG.items()}),
                    exit_policy=policy_snapshot()),
        live_execution_confirmed=False)
    # 발굴 TOP 10(읽기 전용 요약). 실패해도 매수 판정·장전 발송은 그대로 진행한다.
    try:
        import discovery_rank
        discovery_rank.attach(report, market=market,
            previous_session=(_expected_session(previous_session, market)
                              if market else previous_session), at=at)
    except Exception as exc:
        print('Discovery ranking unavailable: '+type(exc).__name__, flush=True)
    return report['buy_evaluation']


def _merge(parts):
    counts=Counter(); missing=Counter(); caveats=Counter(); recommendations=[]; advance=[]; catalyst=[]; rebound=[]; early=[]; observations=[]; watch=[]; risk_exclusions=[]
    for part in parts.values():
        counts.update(part['counts']); missing.update(part['missing_dimensions'])
        caveats.update(part.get('caveats',{}))
        recommendations.extend(part['recommendations']); advance.extend(part['advance_candidates'])
        catalyst.extend(part.get('catalyst_candidates',[]))
        rebound.extend(part.get('rebound_candidates',[]))
        early.extend(part.get('early_entry_candidates',[]))
        observations.extend(part.get('catalyst_observation',[]))
        watch.extend(part.get('headwind_watch',[]))
        risk_exclusions.extend(part.get('risk_disclosure_exclusions',[]))
    evaluated=sum(counts.values()); excluded=sum(counts[s] for s in INCOMPLETE_REASONS)
    policy=next(iter(parts.values()))['policy'] if parts else {}
    return dict(completed=bool(evaluated) and not excluded,
        decision_completed=evaluated-excluded,data_excluded=excluded,
        connected=True,mode='conditional_preopen',scope='analysed_candidates',
        previous_session={market:part['previous_session'] for market,part in parts.items()},
        markets=sorted(parts),generated_at=next(iter(parts.values()))['generated_at'] if parts else None,
        evaluated=evaluated,counts=dict(counts),missing_dimensions=dict(missing),
        caveats=dict(caveats),recommendations=recommendations,advance_candidates=advance,
        strategy_shadow=dict(live=False,
            checked=sum(p.get('strategy_shadow',{}).get('checked',0) for p in parts.values()),
            alternatives=[r for p in parts.values() for r in p.get('strategy_shadow',{}).get('alternatives',[])]),
        catalyst_candidates=catalyst,early_entry_candidates=early,rebound_candidates=rebound,
        catalyst_observation=observations,headwind_watch=watch,policy=policy,
        risk_disclosure_exclusions=risk_exclusions,
        live_execution_confirmed=False)


def evaluate_preopen_markets(report, at=None):
    """Evaluate every market the report carries with its own reference session."""
    at=at or datetime.now(timezone.utc)
    sessions=session_dates(report,at)
    parts={}
    markets=[market for market in ('KR','US')
             if market in sessions and any(row.get('market')==market and 'company_analysis' in row
                                           for row in report.get('results',[]))]
    caller_session=report.get('preopen_session') if isinstance(report.get('preopen_session'),str) else None
    targets={}
    for market in markets:
        # ``preopen_session`` is the session the plan is for; the reference session the
        # entry limit comes from is passed separately, so a plan is never dated before it
        # was made. 시장마다 다음 거래일이 다르므로(KRX 연말 휴장 → 2027-01-04, US → 2026-12-31)
        # 전역 문자열을 덮어쓰지 않고 `market_sessions`에 시장별로 보존한다.
        target=caller_session or next_session(sessions[market],market) or sessions[market]
        targets[market]=target
        parts[market]=evaluate_preopen(report,sessions[market],at,market=market,target_session=target)
    if not parts:
        report['buy_evaluation']=dict(completed=False,decision_completed=0,data_excluded=0,
            connected=True,mode='conditional_preopen',scope='analysed_candidates',
            previous_session={},markets=[],generated_at=at.isoformat(),evaluated=0,
            counts={},missing_dimensions={},caveats={},recommendations=[],advance_candidates=[],
            catalyst_candidates=[],early_entry_candidates=[],rebound_candidates=[],
            catalyst_observation=[],headwind_watch=[],risk_disclosure_exclusions=[],policy=dict(**entry_policy_snapshot(),
                    market_direction_gate="adaptive_context",
                        minimum_daily_volume_ratio=MIN_DEMAND_VOLUME_RATIO,
                        stop_pct=dict(fund=FUND_STOP_PCT,stock=STOCK_STOP_PCT),take_profit_pct=6,
                        take_profit_mode=DEFAULT_EXIT_POLICY.take_profit_mode,
                        early_entry=dict(entry_offset_pct=early_entry_track.ENTRY_OFFSET_PCT,
                                         hold_sessions=early_entry_track.HOLD_SESSIONS,
                                         min_volume_ratio=early_entry_track.MIN_VOLUME_RATIO,
                                         max_alignment_days=early_entry_track.MAX_ALIGNMENT_DAYS,
                                         max_above_ma20_pct=early_entry_track.MAX_ABOVE_MA20*100,
                                         qualifiers=sorted(early_entry_track.QUALIFIER_LABELS),
                                         lifted_reasons=sorted(EARLY_ENTRY_LIFTABLE_REASONS),
                                         stop_pct='instrument_split',
                                         take_profit_pct=6),
                        rebound=dict(gap_cancel_pct=rebound_track.GAP_CANCEL_PCT,
                                     hold_sessions=rebound_track.HOLD_SESSIONS,
                                     stop_policy=rebound_track.STOP_POLICY,
                                     score_gate_applied=False,
                                     trades={name:dict(entry_offset_pct=track['entry_offset_pct'])
                                             for name,track in rebound_track.CONFIG.items()}),
                        exit_policy=policy_snapshot()),
            live_execution_confirmed=False)
        return report['buy_evaluation'],{}
    merged=_merge(parts)
    report['buy_evaluation']=merged
    report['buy_evaluation_by_market']=parts
    report['preopen_sessions']=dict(sessions)
    # 시장별 계획 세션. 메시지·`today_buy.entries`는 `preopen_session_for`로 이 값을 먼저 읽는다.
    report['market_sessions']=dict(targets)
    # Keep the caller's single session when it set one; otherwise name the first market's
    # session (KR first) instead of whatever market happened to run last.
    if not isinstance(report.get('preopen_session'),str):
        report['preopen_session']=targets.get('KR') or targets.get('US')
    return merged,parts
