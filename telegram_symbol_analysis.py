"""On-demand analysis using the scanner's existing evidence and entry policies."""
from concurrent.futures import ThreadPoolExecutor, TimeoutError
from contextlib import contextmanager, redirect_stdout
from datetime import datetime
from functools import lru_cache
import json
import os
import re
import sys
import time
import unicodedata
from zoneinfo import ZoneInfo

import requests

import asset_regime
import continuation_context
import kis_intraday
import live_quote
import scanner
import today_buy
from candidate_selection import is_inverse
from company_forecast import build_company_forecast
from execution_quotes import execution_quote
from issuer_consensus import consensus_for
from entry_policy import MIN_NET_REWARD_RISK
from nonchart_evidence import attach_candidate_evidence
from preopen_signals import evaluate_preopen, next_session
from research_asset import is_fund
from supply_flow import evidence_for, share_line
from tradable_signal import HOLD_REASON_LABELS, TRACK_LABELS, number, stamp, validate_entry, requires_live_volume

KST = ZoneInfo("Asia/Seoul")
NY = ZoneInfo("America/New_York")
DECISION_LABELS = {
    "analysis_incomplete": "재무·공시 등 필수 분석 자료 부족",
    "price_session_mismatch": "최신 거래일 일봉 미확인",
    "analysis_stale_or_missing": "최신 분석 자료 미확인",
    "unconfirmed_uptrend": "상승 추세 확인 대기",
    "weak_relative_trend": "시장 대비 상대강도 부족",
    "unconfirmed_demand": "거래량·수급 확인 대기",
    "insufficient_demand_expansion": "거래량 확대 기준 미달",
    "insufficient_liquidity": "거래대금 기준 미달",
    "extended_price": "단기 급등·이격으로 추격 보류",
    "composite_score_below_policy": "종합점수 기준 미달",
    "catalyst_score_below_policy": "호재형 종합점수 기준 미달",
    "breakdown": "가격 지지 이탈",
    "breakdown_or_rebound": "하락 또는 반등 추세 확인 대기",
    "early_entry_qualifier_missing": "초기 진입에 필요한 수급·기업 점수 미달",
    "inverse_underlying_unverified": "인버스 기초지수 방향 미확인",
    "market_headwind": "인버스 기초지수 방향 조건 미달",
    "last_trade_unverified_or_stale": "최근 체결 시각 미확인",
    "spread_too_wide": "매수·매도 호가 차이 과다",
    "filings_unverified": "최신 공시 확인 대기",
    "us_live_confirmation_unavailable": "미국 장중 돌파·눌림 지지 확인 대기",
    "no_conditional_buy_plan": "유효한 조건부 매수 계획 없음",
    "invalid_orderbook": "매수·매도 호가 확인 불가",
    "empty_or_unverified_orderbook_size": "호가 잔량 미확인",
    "below_entry_band": "관찰 가격대 하단 이탈",
    "entry_limit_missing": "진입 상한 미확인",
    "entry_band_missing": "관찰 가격대 미확인",
    "invalid_price_targets": "목표가 근거 미확인",
    "catalyst_not_verified": "최신 호재 근거 미확인",
    "insufficient_catalyst_upside_room": "호재를 반영해도 목표가까지 여유 부족",
    "rebound_research_only": "반등 모의평가 · 손절·익절 전략 검증 전 매수 제외",
    "rebound_strategy_unverified": "반등 전략 확인 불가 · 매수 제외",
    "rebound_gap_down_cancelled": "시가 갭하락으로 반등 진입 취소",
    "rebound_reference_price_missing": "반등 기준가 미확인",
}


def normalized(value):
    return "".join(unicodedata.normalize("NFKC", value).casefold().split())


@contextmanager
def timed(stage):
    """Leave one line per stage in the job log so the next slow reply can be read, not guessed."""
    started = time.monotonic()
    try:
        yield
    finally:
        print(f"SYMBOL_TIMING {stage} {time.monotonic() - started:.1f}s", file=sys.stderr, flush=True)


def candidate_markets(query):
    """Whichever exchange listing can hold this request (2026-12-01 응답 지연).

    A six-digit code or a Korean name is only in the Korean master files and an ASCII ticker
    only in the US ones, so a bare answer no longer waits for the other market's listing.
    ``lookup`` still falls back to every listing when the narrowed read finds nothing.
    """
    ticker = normalized(query).upper().removeprefix("$")
    if re.fullmatch(r"[0-9]{6}", ticker):
        return ("KR",)
    if re.fullmatch(r"[A-Z][A-Z0-9.\-]{0,9}", ticker):
        return ("US",)
    return ("KR",)


@lru_cache(maxsize=3)
def universe(markets=("KR", "US")):
    markets = tuple(markets)
    try:
        return scanner.load_universe(markets)
    except (requests.RequestException, ValueError, OSError):
        print("Exchange listing unavailable; using the scanner watchlist", flush=True)
        fallback = {"KR": scanner.KR_SYMBOL_NAMES.copy(), "US": scanner.US_SYMBOL_NAMES.copy()}
        return {market: fallback[market] for market in markets}


def exact_match(query, row):
    """Whether a row is the code or the whole name asked for, not a partial name hit."""
    market, symbol, name = row
    key = normalized(query)
    ticker = key.upper().removeprefix("$")
    return (ticker == symbol
            or (market == "KR" and ticker == symbol.split(".")[0])
            or (market == "US" and ticker.replace(".", "-") == symbol)
            or normalized(name) == key)


def lookup(query):
    """Resolve one request to its listing rows, reading the listing it can actually be in."""
    markets = candidate_markets(query)
    with timed("listing"):
        candidates = matches(query, universe(markets))
        # 부분 이름만 맞았을 때는 좁힌 목록으로 답을 확정하지 않는다. 다른 시장에 같은 이름이
        # 있을 수 있어서, 예전처럼 두 시장을 모두 읽고 어느 것인지 되물을 수 있어야 한다.
        if markets != ("KR", "US") and not (candidates and exact_match(query, candidates[0])):
            candidates = matches(query, universe())
    return candidates


def matches(query, listings):
    key = normalized(query)
    ticker = key.upper().removeprefix("$")
    exact_codes, exact_names, partial = [], [], []
    for market, names in listings.items():
        for symbol, name in names.items():
            row = (market, symbol, name)
            if (ticker == symbol or (market == "KR" and ticker == symbol.split(".")[0])
                    or (market == "US" and ticker.replace(".", "-") == symbol)):
                exact_codes.append(row)
            elif normalized(name) == key:
                exact_names.append(row)
            elif len(key) >= 2 and key in normalized(name):
                partial.append(row)
    return exact_codes or exact_names or partial


def now_for(market):
    return datetime.now(KST if market == "KR" else NY)


def price_text(value, market):
    return f"{value:,.0f}원" if market == "KR" else f"${value:,.2f}"


# Replace known technical terms in provider extracts. Free-form English headlines
# aren't translated by this offline renderer: use their verified, structured category
# where available instead of showing raw copy or guessing what the headline means.
_KOREAN_TERMS = {
    "OBV": "누적 거래량 지표",
    "VWAP": "거래량 가중 평균가",
    "SEC": "미국 증권거래위원회",
    "DART": "전자공시",
    "OpenDART": "전자공시",
    "KIS": "한국투자증권",
    "CB": "전환사채",
    "ETF": "상장지수펀드",
    "ETN": "상장지수증권",
}
_CATALYST_LABELS = {
    "earnings": "실적 발표",
    "confirmed_earnings": "실적 공시",
    "earnings_surprise": "실적 개선 공시",
    "contract": "수주·공급계약 공시",
    "confirmed_contract": "수주·공급계약 공시",
    "license": "기술이전·제품 승인 공시",
    "clinical": "임상 관련 공시",
    "buyback": "자사주 취득 공시",
    "confirmed_news": "확인된 뉴스",
}
_TERM_PATTERN = re.compile(r"(?<![a-z])(" + "|".join(_KOREAN_TERMS) + r")(?![a-z])", re.I)
_TERMS_BY_CASEFOLD = {key.casefold(): label for key, label in _KOREAN_TERMS.items()}
_FALLBACK_LABELS = {
    "bottom_rebound": "바닥 반등",
    "oversold_rebound": "과매도 반등",
    "earnings_catalyst": "실적·호재",
    "event_catalyst": "이벤트 호재",
}


def korean_excerpt(value):
    text = " ".join(str(value or "").split())
    if not re.search(r"[가-힣]", text):
        return ""
    text = _TERM_PATTERN.sub(lambda hit: _TERMS_BY_CASEFOLD[hit.group().casefold()], text)
    # Allow proper names or ticker tokens inside Korean headlines, but don't expose
    # an untranslated sentence merely because a provider attached a Korean tag.
    if re.search(r"(?:[A-Za-z]+[ -]+){3}[A-Za-z]+", text):
        return ""
    return text if len(text) <= 86 else text[:85] + "…"


FINANCIAL_GAPS = {
    "current_financial_period": "최신 분기 재무제표 확인 못 함",
    "latest_report_not_in_financials": "최신 공시와 재무제표의 분기 불일치",
    "future_company_evidence": "분석 시점의 재무자료 확인 못 함",
}


def verified_kr_financial_line(company):
    # Never mix consolidated and standalone statements or cumulative and quarterly values.
    quarter = str(company.get("quarter") or "")
    if not re.fullmatch(r"20[0-9]{2}-(?:03|06|09|12)", quarter):
        return None
    source = company.get("financial_source") or ""
    basis = company.get("financial_basis") or {}
    url = company.get("financial_filing_url") or ""
    if (not source.startswith("DART ") or basis.get("receipt_match") != "exact"
            or basis.get("revenue") != "three_month"
            or not re.fullmatch(r"https://dart\.fss\.or\.kr/dsaf001/main\.do\?rcpNo=\d{14}", url)):
        return None
    sales = number(company.get("revenue_three_month_amount"))
    income = number(company.get("operating_income_amount"))
    if sales is None or sales <= 0 or income is None:
        return None
    scope = {"연결": "연결", "별도": "별도"}.get(basis.get("scope"))
    if scope is None:
        return None
    return (f"확인된 재무: {quarter} {scope} · 매출 {sales/1e8:,.0f}억 · "
            f"영업이익 {income/1e8:,.0f}억 (전자공시)")


def render(row, at, entry=None, reason=None):
    """Format the actual Telegram reply; never infer an execution price from a plan."""
    market, symbol, name = (row[key] for key in ("market", "symbol", "name"))
    values = row.get("indicators") or {}
    plan = row.get("preopen_signal") or {}
    entry = entry or {}
    risk = row.get("nonchart_risk") or {}
    state = live_quote.session_state(market, at)
    state_label = {"open": "정규장", "preopen": "개장 전", "closed": "정규장 종료·휴장",
                   "unknown": "개장 여부 미확인"}.get(state, "개장 여부 미확인")

    def price(value):
        parsed = number(value)
        return price_text(parsed, market) if parsed is not None and parsed > 0 else None

    indicative = price(entry.get("indicative_entry"))
    ready = not risk and state == "open" and entry.get("trade_ready") is True and indicative is not None
    if risk:
        title = "🔴 위험 공시로 제외"
    elif ready:
        title = "🟢 매수 조건 충족"
    elif plan:
        title = "🟡 조건부 관찰 (매수 확정 아님)"
    else:
        title = "🟡 매수 대기"

    code = symbol.split(".")[0] if market == "KR" else symbol
    from market_labels import badge
    lines = [f"{badge(market)} · {title} | {name} ({code})"]
    if ready:
        levels = [f"진입 확인가 {indicative}"]
        for key, label in (("take_profit_price", "목표가"), ("stop_price", "손절가")):
            value = price(entry.get(key))
            if value:
                levels.append(f"{label} {value}")
        lines.append(" · ".join(levels))
        contract = entry.get("exit_policy") or {}
        sessions = contract.get("hold_sessions")
        if contract.get("mode") == "time_only" and isinstance(sessions, int) and sessions > 0:
            lines.append(f"고정 목표·손절 없음 · {sessions}거래일 보유 규칙")
    elif plan and not risk:
        floor, cap = price(plan.get("entry_floor")), price(plan.get("entry_limit"))
        if floor and cap and number(plan["entry_floor"]) < number(plan["entry_limit"]):
            lines.append(f"관찰 가격 {floor}~{cap}")
        elif cap:
            lines.append(f"진입 상한 {cap}")
        else:
            offset = number(plan.get("entry_offset_pct"))
            if offset is not None:
                lines.append(f"시가 대비 {offset:+.0%} 눌림 관찰")

    korean_at = at.astimezone(KST)
    time_line = f"{korean_at:%m/%d %H:%M:%S} 한국시간 · {state_label}"
    valid = stamp(entry.get("valid_until")) if ready else None
    if valid:
        time_line += f" · {valid.astimezone(KST):%H:%M:%S}까지 유효"
    lines.append(time_line)

    if risk:
        lines.append("제외 이유: " + (korean_excerpt(risk.get("title"))
                     or korean_excerpt(risk.get("label")) or "위험 공시 확인"))
        if context := row.get("continuation_context"):
            lines.extend(continuation_context.korean_lines(context, korean_excerpt))
        return "\n".join(lines)

    reason = reason or (None if ready else entry.get("reason"))
    if reason and not ready:
        label = DECISION_LABELS.get(reason) or HOLD_REASON_LABELS.get(reason) or "매수 조건 재확인 필요"
        lines.append(f"대기 이유: {label}")
    # An absent plan must explain its price economics without calling a study a buy band.
    diag = entry.get("reward_diagnostics") or row.get("reward_diagnostics") or {}
    if not ready and diag.get("mode") == "comparison_only" and (not plan or reason == "insufficient_expected_reward"):
        support, resistance = price(diag.get("support")), price(diag.get("resistance"))
        if support and resistance:
            lines.append(f"일봉 지지 {support} · 저항 {resistance}")
        current = next((r for r in diag.get("alternatives", ()) if
                        r.get("minimum_ratio") == MIN_NET_REWARD_RISK), {})
        target = price(diag.get("base_scenario"))
        cap = price(current.get("scenario_cap"))
        if target:
            lines.append(f"5일 분석 시나리오 {target} (예상 확정가 아님)")
        if cap:
            basis = "현재 호가 비용" if diag.get("reference_basis") == "actual_ask" else "종가·최소 비용"
            lines.append(f"손익비상 이론 상한 {cap} ({basis}, 매수 계획 아님)")
        elif target:
            lines.append("기본 익절·비용 조건에서 손익비 상한 산출 불가")
        if support and resistance and current.get("structural_band_exists"):
            ceiling = price(current.get("structural_cap"))
            if ceiling:
                lines.append(f"수학적 검토 가격대 {support} 초과~{ceiling} (진입 조건 별도)")
        elif support and resistance:
            lines.append("지지·저항과 손익비가 겹치는 가격대 없음")
        elif not support or not resistance:
            lines.append("검증된 일봉 지지·저항 부족으로 가격대 산출 보류")
        if diag.get("net_reward_risk") is not None:
            lines.append(f"기준가 순손익비 {diag['net_reward_risk']:.2f}:1 · 비용 {diag['cost_pct']:.2f}%")
    company = row.get("company_analysis") or {}
    if market == "KR" and not is_fund(row):
        if reason in {"analysis_incomplete", "analysis_stale_or_missing", "filings_unverified", "price_session_mismatch"}:
            gaps = (row.get("company_forecast") or {}).get("missing_dimensions") or ()
            details = [FINANCIAL_GAPS[gap] for gap in gaps if gap in FINANCIAL_GAPS]
            if company.get("filing_status") not in (None, "checked"):
                details.append("최근 전자공시 조회 미완료")
            if details:
                lines.append("미확인: " + " · ".join(dict.fromkeys(details)))
        if financial_line := verified_kr_financial_line(company):
            lines.append(financial_line)
    if plan:
        strategy = plan.get("strategy")
        label = _FALLBACK_LABELS.get(strategy) or TRACK_LABELS.get(strategy) or "조건부 진입"
        session = plan.get("expires_session")
        if not ready and session:
            day_label = "오늘 조건부 계획" if today_buy.is_today_plan(plan, market, at) else "대상 거래일"
            label += f" · {day_label} {session}"
        lines.append(f"전략: {label}")

    catalyst = plan.get("catalyst") or {}
    nonchart = row.get("nonchart_catalyst") or {}
    catalyst_text = (korean_excerpt(catalyst.get("summary")) or korean_excerpt(nonchart.get("title"))
                     or korean_excerpt(nonchart.get("label"))
                     or _CATALYST_LABELS.get(catalyst.get("kind") or nonchart.get("kind")))
    supply = korean_excerpt(row.get("supply_line"))
    reasons = (row.get("signal") or {}).get("reasons") or []
    chart = [detail for item in reasons if (detail := korean_excerpt(item))]
    evidence = [detail for detail in (
        f"재료: {catalyst_text}" if catalyst_text else "",
        supply if supply and supply != "수급 미확인" else "",
        " · ".join(chart[:2]),
    ) if detail]
    if evidence:
        lines.append("근거: " + " / ".join(evidence[:2]))
    if not ready and (close := price(values.get("price"))):
        lines.append(f"최근 종가 {close} ({values.get('data_date') or '일자 미확인'})")
    if context := row.get("continuation_context"):
        lines.extend(continuation_context.korean_lines(context, korean_excerpt))
    return "\n".join(lines)


def _context_result(future):
    try:
        return future.result(timeout=8)
    except (TimeoutError, RuntimeError, requests.RequestException, ValueError, TypeError, KeyError):
        return None


def analyse(query):
    candidates = lookup(query)
    if not candidates:
        return "🟡 종목을 확인하지 못했습니다. 정확한 종목명·6자리 종목코드·미국 티커를 보내주세요."
    if len(candidates) > 1:
        shown = ", ".join(f"{name} ({symbol})" for _, symbol, name in candidates[:5])
        return f"🟡 같은 이름이 여러 종목에 해당합니다. 종목코드나 티커를 보내주세요.\n{shown}"

    market, symbol, name = candidates[0]
    overseas = market == "US"
    key = "DNAS" + symbol if overseas else symbol.split(".")[0]
    if overseas:
        kis_intraday.US_SYMBOL_NAMES[symbol] = name
    else:
        # company_context uses the suffix to pick the KOSPI or KOSDAQ benchmark.
        kis_intraday.KR_SYMBOL_NAMES[symbol] = name
    # The sector reading is a whole-market download and does not depend on the company read,
    # so it runs beside it instead of after it (2026-12-01 답장 지연: 한 종목 질문이 3분).
    quote_pool = ThreadPoolExecutor(max_workers=3)
    observed_at = now_for(market)
    sectors_future = quote_pool.submit(scanner.sector_flow_snapshot, market, observed_at)
    theme_future = quote_pool.submit(continuation_context.theme_for_symbol, market, symbol, observed_at)
    regime_future = quote_pool.submit(asset_regime.cached_block, observed_at)
    try:
        with timed("company"):
            companies, risks = kis_intraday.company_context("US-late" if overseas else "KRX",
                                                            [key], now_for(market))
        company = companies.get(key) or {}
        values = company.get("price_indicators") or {}
        row = dict(symbol=symbol, name=name, market=market, indicators=values,
                   company_analysis=company)
        at = now_for(market)
        if not values.get("price"):
            return render(row, at, reason="price_session_mismatch")
        inverse = is_inverse(symbol, name)
        if inverse:
            row["asset_type"] = "inverse_etf"
        elif symbol in scanner.UNIVERSE_FUNDS[market]:
            row["asset_type"] = "etf"
        if is_fund(row):
            company["instrument_class"] = "listed_fund"
        row["signal"] = scanner.classify_signal(values, inverse=inverse)
        row["risk_evidence"] = [item for item in risks if item.get("symbol") == key]
        # 수급·컨센서스·비차트 공시는 서로 독립이고 회사 분석 뒤에만 필요하므로 같이 읽는다.
        sectors = sectors_future.result()
        evidence_pool = ThreadPoolExecutor(max_workers=3)
        try:
            with timed("evidence"):
                supply_future = evidence_pool.submit(evidence_for, row, company, at)
                consensus_future = evidence_pool.submit(consensus_for, row, company,
                                                        at=at, price=values["price"])
                report = {"results":[row], "sectors":sectors}
                nonchart_future = (None if overseas else
                                   evidence_pool.submit(attach_candidate_evidence, report,
                                                        now_for(market)))
                supply = supply_future.result()
                consensus = consensus_future.result()
                if nonchart_future is not None:
                    nonchart_future.result()
        finally:
            evidence_pool.shutdown(wait=False, cancel_futures=True)
        row["institutional_flows"] = supply
        row["supply_line"] = share_line(supply)
        theme = _context_result(theme_future)
        regime = _context_result(regime_future)
        at = now_for(market)
        with timed("forecast"):
            row["company_forecast"] = build_company_forecast(company, values, values["price"], at,
                row["risk_evidence"], sectors, supply=supply, consensus=consensus)
        reference = scanner.last_completed_session(market, at).isoformat()
        active_session = live_quote.session_state(market, at) == "open"
        display_day = continuation_context.localized_day(at, market) if active_session else reference
        row["continuation_context"] = continuation_context.collect_context(
            row, at, display_day, regime=regime, snapshots=(theme,), consensus=consensus)
        report['asset_regime'] = regime or {}
        report["preopen_session"] = next_session(reference, market)
        evaluate_preopen(report, reference, at, market=market)
        plan = row.get("preopen_signal")
        if not plan:
            return render(row, at, reason=row.get("preopen_decision"))
        if live_quote.session_state(market, at) != "open":
            return render(row, at)
        if overseas:
            return render(row, at, reason="us_live_confirmation_unavailable")
        if not is_fund(row) and company.get("filing_status") != "checked":
            return render(row, at, reason="filings_unverified")
        try:
            quote = execution_quote(symbol, at, compare_volume=requires_live_volume(plan))
        except (RuntimeError, requests.RequestException, KeyError, TypeError, ValueError):
            quote = None
        at = now_for(market)
        entry = validate_entry(row, quote, at, live_quote.session_state(market, at)=="open")
        return render(row, at, entry, reason=None if entry.get("trade_ready") else entry.get("reason"))
    finally:
        quote_pool.shutdown(wait=False, cancel_futures=True)


if __name__ == "__main__":
    query = sys.stdin.read()
    with open(os.devnull, "w") as diagnostics, redirect_stdout(diagnostics):
        reply = analyse(query)
    print(json.dumps(reply))
