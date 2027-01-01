"""발굴(discovery) 전용 랭킹 — 읽기 전용 요약. 매수 신호·주문 계획이 아니다.

2027-01-01 사용자 지시: "스캐너 매매는 내가하고 스캐너는 상승할종목 골라내는것에 집중할건데.
상승종목더 잘찾으려면 어떻게하면좋을까." 그 1단계로, 기존 매매 규칙(문턱 56/53/50,
손익비 1.42, 손절 −2%/−3%, 거래대금 KR 37억/US $7M, 지정가 상한)은 한 글자도 바꾸지 않고
`evaluate_preopen`이 이미 분석·판정한 row들을 그대로 읽어(추가 API 호출 0) 시장별
상위 10개를 `composite_score` 내림차순으로 보여 준다.

이 레이어는 주문·매수 계획을 만들지 않는다. ④ 매수 신호와 섞지 않고, ⑦ 섹션으로만
표시하며, 각 항목에 기존 매매 심사에서 왜 걸러졌는지(`exclusion_reason`)를 함께 남긴다.
랭킹 v0는 새 가중치를 만들지 않는다: `composite_score` 내림차순 → 동점 시
`relative_strength`, `volume_ratio`, `average_turnover`, `symbol`.
"""
from __future__ import annotations

import math

from candidate_selection import index_symbol_for, is_inverse, average_turnover
from exit_policy import classify_asset

DEFAULT_LIMIT = 10
NEAR_52W_HIGH_RATIO = 0.95
VOLUME_TAG_RATIO = 2.0
SECTION_HEADING = "⑦ 상승 후보 TOP 10 · 발굴 (매수 신호 아님)"

# 자료 무결성 때문에 점수·판정이 성립하지 않는 상태(매매 심사와 같은 기준).
# 이런 row는 오늘의 '상승 후보'로 세지 않는다.
INCOMPLETE_DECISIONS = frozenset({
    "analysis_stale_or_missing", "analysis_incomplete", "price_session_mismatch",
    "missing_indicators", "invalid_average_price", "entry_tick_missing",
    "inverse_underlying_unverified",
})

# 표시용 짧은 이름. 코드는 pick_scorecard 집계에서도 그대로 쓴다.
TAG_LABELS = {
    "breakout": "20일 고점 돌파", "near_52w_high": "신고가 근접",
    "volume_2x": "거래량 2배↑", "return_5d_positive": "5일 상승",
    "rs_positive": "RS>0", "obv_rising": "OBV 상승",
}
CATALYST_LABELS = {"earnings_catalyst": "실적 촉매", "event_catalyst": "호재 촉매"}
QUALITY_LABELS = {
    "supply_inflow_quality": "수급 유입 우량주",
    "supply_waiting_quality": "수급 대기 우량주",
}

# preopen_decision 코드 → 사람이 읽는 제외 사유. 근거 숫자가 있는 경우만 덧붙인다.
DECISION_LABELS = {
    "special_security": "특수 증권(스팩·우선주 등)",
    "cash_or_bond_product": "채권·현금성 상품",
    "complex_product": "구조화 상품",
    "low_price": "주가 하한 미달",
    "insufficient_liquidity": "거래대금 하한 미달",
    "risk_disclosure_excluded": "리스크 공시(유상증자·소송 등)",
    "inverse_underlying_unverified": "인버스 기초지수 검증 보류",
    "market_headwind": "시장 역풍(기초지수 20일선 아래)",
    "breakdown": "20일 저점 이탈",
    "breakdown_or_rebound": "하락 이탈·급락 반등 구간",
    "extended_price": "과열·20일선 이격 과대",
    "below_daily_volume_floor": "거래량 하한 미달",
    "unconfirmed_uptrend": "20일선 정배열 미확인",
    "weak_relative_trend": "상대 추세 약함(5·20일·RS)",
    "unconfirmed_demand": "거래량·OBV 미확인",
    "insufficient_demand_expansion": "거래량 확장 부족",
    "composite_score_below_policy": "점수 문턱 미달",
    "catalyst_score_below_policy": "촉매 점수 문턱 미달",
    "insufficient_expected_reward": "손익비 1.42 미달",
    "catalyst_outlook_not_positive": "촉매 전망 양전 미달",
    "insufficient_catalyst_upside_room": "촉매 상승여력 부족",
    "early_entry_qualifier_missing": "단기 초입 조건 미충족",
    "strategy_market_mismatch": "전략-시장 상황 불일치",
    "reference_price_missing": "기준가 없음",
    "gap_down_cancelled": "갭하락 취소",
    "setup_not_present": "조건 미해당",
}

# CAVEAT_LABELS(scanner.py)에 없는 결측 키만 보완한다. 나머지는 CAVEAT_LABELS를 그대로 쓴다.
EXTRA_CAVEAT_LABELS = {
    "latest_report_not_in_financials": "최신 분기 재무",
    "current_financial_period": "최신 재무 기간",
    "financial_statements": "재무제표",
    "income_statement_not_served_for_financial_industry": "금융업 손익계산서(제공처 미제공)",
    "future_company_evidence": "미래 시점 자료",
}


def _number(value):
    if isinstance(value, bool):
        return None
    try:
        result = float(value)
    except (TypeError, ValueError):
        return None
    return result if math.isfinite(result) else None


def _caveat_labels():
    try:
        from scanner import CAVEAT_LABELS
        labels = dict(CAVEAT_LABELS)
    except Exception:
        labels = {}
    labels.update(EXTRA_CAVEAT_LABELS)
    return labels


def _is_tradable_asset(row):
    """'fund' | 'stock' —_exit_policy와 같은 분류(펀드 −2%, 종목 −3%)."""
    return classify_asset(row)[0]


def _theme_map(report, market):
    themes = {}
    for key in (market, ):
        for item in ((report.get("theme_research_priority") or {}).get(key) or []):
            if isinstance(item, dict) and item.get("symbol") and item.get("theme"):
                themes[item["symbol"]] = item["theme"]
    for snap in report.get("theme_sectors") or []:
        if not isinstance(snap, dict) or snap.get("market") not in (None, market):
            continue
        for theme_row in snap.get("rows") or []:
            if not isinstance(theme_row, dict):
                continue
            for symbol in theme_row.get("symbols") or []:
                themes.setdefault(symbol, theme_row.get("name"))
    return {key: value for key, value in themes.items() if key and value}


def _theme_for(row, themes):
    symbol = str(row.get("symbol") or "")
    return themes.get(symbol) or themes.get(symbol.split(".")[0])


def _sector(row):
    company = row.get("company_analysis") or {}
    for key in ("domestic_industry_name", "sector", "industry"):
        value = company.get(key)
        if value:
            return value
    return None


def _market_regime(row, report, market):
    values = row.get("indicators") or {}
    index_symbol = index_symbol_for(row.get("symbol"), market)
    above = values.get("market_above_ma20")
    if above is None:
        regime = (report.get("market_regime") or {}).get(market) or {}
        indices = regime.get("indices") or {}
        item = indices.get(index_symbol) if isinstance(indices, dict) else None
        above = (item or {}).get("above_ma20") if isinstance(item, dict) else None
        if above is None:
            above = regime.get("above_ma20")
    return {"above_ma20": above if isinstance(above, bool) else None,
            "index_symbol": index_symbol}


def factor_tags(row, *, theme=None):
    """지금 값에서 실제로 확인되는 상승 요인만 코드로 남긴다(없는 요인은 만들지 않는다)."""
    values = row.get("indicators") or {}
    forecast = row.get("company_forecast") or {}
    tags = []
    price = _number(values.get("price"))
    prior_high = _number(values.get("prior_52w_high"))
    if values.get("breakout"):
        tags.append("breakout")
    if price and prior_high and prior_high > 0 and price >= prior_high * NEAR_52W_HIGH_RATIO:
        tags.append("near_52w_high")
    volume_ratio = _number(values.get("volume_ratio"))
    if volume_ratio is not None and volume_ratio >= VOLUME_TAG_RATIO:
        tags.append("volume_2x")
    return_5d = _number(values.get("return_5d"))
    if return_5d is not None and return_5d > 0:
        tags.append("return_5d_positive")
    strength = _number(values.get("relative_strength"))
    if strength is not None and strength > 0:
        tags.append("rs_positive")
    if values.get("obv_rising") is True:
        tags.append("obv_rising")
    catalyst = forecast.get("catalyst_context") or {}
    if catalyst.get("eligible") is True and catalyst.get("kind"):
        tags.append(f"catalyst:{catalyst['kind']}")
    grade = forecast.get("quality_grade")
    if grade:
        tags.append(f"quality:{grade}")
    if theme:
        tags.append(f"theme:{theme}")
    return tags


def _turnover_text(value, market):
    if value is None:
        return None
    if market == "KR":
        return f"{value / 1e8:,.1f}억"
    return f"${value / 1e6:,.1f}M"


def exclusion_reason(row, market=None):
    """기존 매매 심사에서 걸러진 사유 한 줄. 매수 계획이 있으면 None."""
    decision = row.get("preopen_decision")
    if not decision or decision == "conditional_buy":
        return None
    label = DECISION_LABELS.get(decision, str(decision))
    values = row.get("indicators") or {}
    forecast = row.get("company_forecast") or {}
    if decision == "insufficient_expected_reward":
        net = _number((row.get("reward_diagnostics") or {}).get("net_reward_risk"))
        if net is None:
            net = _number((row.get("preopen_signal") or {}).get("entry_requirements", {}).get("net_reward_risk"))
        if net is not None:
            from entry_policy import MIN_NET_REWARD_RISK
            label = f"손익비 {net:.2f} < {MIN_NET_REWARD_RISK:g}"
    elif decision in ("composite_score_below_policy", "catalyst_score_below_policy"):
        score = _number(forecast.get("composite_score"))
        try:
            from entry_policy import score_floor
            floor = score_floor(row, "earnings_catalyst" if decision == "catalyst_score_below_policy" else "trend")
        except Exception:
            floor = None
        if score is not None and floor is not None:
            label = f"점수 {score:.1f} < {floor:g}"
    elif decision == "below_daily_volume_floor":
        ratio = _number(values.get("volume_ratio"))
        if ratio is not None:
            from candidate_selection import MIN_DEMAND_VOLUME_RATIO
            label = f"거래량 {ratio:.2f}배 < {MIN_DEMAND_VOLUME_RATIO:g}배"
    elif decision == "insufficient_liquidity":
        market = market or row.get("market") or "KR"
        average = _number(values.get("average_turnover_20d"))
        try:
            from candidate_selection import MIN_AVERAGE_TURNOVER
            floor = MIN_AVERAGE_TURNOVER.get(market)
        except Exception:
            floor = None
        if average is not None and floor:
            label = (f"거래대금 {_turnover_text(average, market)} < "
                     f"{_turnover_text(floor, market)}")
    return label


def _display_kind(item):
    parts = []
    if item.get("asset_class") == "fund" or item.get("instrument") == "listed_fund":
        parts.append("ETF")
    if item.get("inverse"):
        parts.append("인버스")
    return "·".join(parts)


def _item(row, rank, report, market, themes):
    values = row.get("indicators") or {}
    forecast = row.get("company_forecast") or {}
    symbol = row.get("symbol")
    name = row.get("name") or symbol
    theme = _theme_for(row, themes)
    missing_keys = [str(key) for key in (forecast.get("missing_dimensions") or [])]
    labels = _caveat_labels()
    plan = row.get("preopen_signal") or {}
    return {
        "rank": rank,
        "symbol": symbol,
        "name": name,
        "market": market if market is not None else row.get("market"),
        "asset_class": _is_tradable_asset(row),
        "instrument": forecast.get("instrument") or (
            "listed_fund" if _is_tradable_asset(row) == "fund" else "operating_company"),
        "inverse": bool(is_inverse(symbol, name, row.get("asset_type") or "")),
        "close": _number(values.get("price")),
        "composite_score": _number(forecast.get("composite_score")),
        "data_coverage": _number(forecast.get("data_coverage")),
        "factor_tags": factor_tags(row, theme=theme),
        "market_regime": _market_regime(row, report, market if market is not None else row.get("market")),
        "missing_dimensions": [labels.get(key, key) for key in missing_keys],
        "missing_keys": missing_keys,
        "preopen_decision": row.get("preopen_decision"),
        "exclusion_reason": exclusion_reason(row, market if market is not None else row.get("market")),
        "strategy": plan.get("strategy") if plan.get("status") == "conditional_buy" else None,
        "sector": _sector(row),
        "theme": theme,
        "quality_grade": forecast.get("quality_grade"),
        "volume_ratio": _number(values.get("volume_ratio")),
        "return_5d_pct": (round(_number(values.get("return_5d")) * 100, 2)
                          if _number(values.get("return_5d")) is not None else None),
        "relative_strength_pct": (round(_number(values.get("relative_strength")) * 100, 2)
                                  if _number(values.get("relative_strength")) is not None else None),
    }


def _sort_key(row):
    values = row.get("indicators") or {}
    forecast = row.get("company_forecast") or {}

    def rank(value):
        number = _number(value)
        return number if number is not None else float("-inf")

    return (-rank(forecast.get("composite_score")), -rank(values.get("relative_strength")),
            -rank(values.get("volume_ratio")), -rank(average_turnover(values)),
            str(row.get("symbol") or ""))


def build_discovery_ranking(report, market, limit=DEFAULT_LIMIT, *, previous_session=None,
                            generated_at=None):
    """시장 하나의 발굴 TOP N. 이미 분석된 row만 읽고 아무것도 바꾸지 않는다."""
    report = report or {}
    market = market or "KR"
    rows = [row for row in (report.get("results") or [])
            if isinstance(row, dict) and row.get("market") == market]
    themes = _theme_map(report, market)
    candidates, incomplete = [], 0
    for row in rows:
        if "company_analysis" not in row or row.get("after_close_research_only"):
            continue
        forecast = row.get("company_forecast") or {}
        score = _number(forecast.get("composite_score"))
        if score is None:
            incomplete += 1
            continue
        if row.get("preopen_decision") in INCOMPLETE_DECISIONS:
            incomplete += 1
            continue
        candidates.append(row)
    candidates.sort(key=_sort_key)
    items = [_item(row, rank, report, market, themes)
             for rank, row in enumerate(candidates[:max(0, int(limit))], start=1)]
    as_of = previous_session
    if not as_of:
        sessions = report.get("preopen_sessions") or {}
        if isinstance(sessions, dict):
            as_of = sessions.get(market)
    if not as_of:
        part = (report.get("buy_evaluation_by_market") or {}).get(market) or {}
        as_of = part.get("previous_session") if isinstance(part, dict) else None
    if not as_of:
        dates = sorted(str((row.get("indicators") or {}).get("data_date"))
                       for row in candidates[:max(0, int(limit))]
                       if (row.get("indicators") or {}).get("data_date"))
        as_of = dates[0] if dates else None
    if generated_at is None:
        generated_at = report.get("generated_at")
    if hasattr(generated_at, "isoformat"):
        generated_at = generated_at.isoformat()
    return {
        "market": market,
        "as_of_session": str(as_of) if as_of else None,
        "generated_at": generated_at if isinstance(generated_at, str) else None,
        "limit": int(limit),
        "ranking_basis": "composite_score_desc",
        "read_only": True,
        "inline_signal": False,
        "evaluated_rows": len(candidates) + incomplete,
        "excluded_incomplete": incomplete,
        "items": items,
    }


def attach(report, market=None, *, previous_session=None, at=None, limit=DEFAULT_LIMIT):
    """`report['discovery_ranking'][market]`을 안전하게 채운다. 기존 필드는 건드리지 않는다."""
    if not isinstance(report, dict):
        return {}
    markets = [market] if market else [
        name for name in ("KR", "US")
        if any(isinstance(row, dict) and row.get("market") == name
               for row in report.get("results") or [])]
    generated_at = at.isoformat() if hasattr(at, "isoformat") else (
        at if isinstance(at, str) else report.get("generated_at"))
    built = {}
    for name in markets:
        prior = previous_session
        if isinstance(previous_session, dict):
            prior = previous_session.get(name)
        built[name] = build_discovery_ranking(
            report, name, limit=limit, previous_session=prior, generated_at=generated_at)
    # 모두 성공했을 때만 보고서에 붙인다(실패한 실행이 빈 칸을 남기지 않게).
    bucket = report.get("discovery_ranking")
    if not isinstance(bucket, dict):
        bucket = {}
        report["discovery_ranking"] = bucket
    bucket.update(built)
    return bucket


def _display_tags(item):
    out = []
    volume_ratio = _number(item.get("volume_ratio"))
    return_5d = _number(item.get("return_5d_pct"))
    strength = _number(item.get("relative_strength_pct"))
    tags = [str(tag) for tag in (item.get("factor_tags") or [])]
    # 촉매·테마·품질을 먼저 읽히게 하고, 나머지 차트 요인을 뒤에 붙인다.
    priority = ("catalyst:", "theme:", "quality:")
    ordered = sorted(tags, key=lambda tag: (
        0 if tag.startswith(priority) else 1, tags.index(tag)))
    for tag in ordered:
        if tag == "breakout":
            out.append(TAG_LABELS[tag])
        elif tag == "near_52w_high":
            out.append(TAG_LABELS[tag])
        elif tag == "volume_2x":
            out.append(f"거래량 {volume_ratio:.1f}배" if volume_ratio is not None else TAG_LABELS[tag])
        elif tag == "return_5d_positive":
            out.append(f"5일 {return_5d:+.1f}%" if return_5d is not None else TAG_LABELS[tag])
        elif tag == "rs_positive":
            out.append(f"RS {strength:+.1f}%p" if strength is not None else TAG_LABELS[tag])
        elif tag == "obv_rising":
            out.append(TAG_LABELS[tag])
        elif tag.startswith("catalyst:"):
            kind = tag.split(":", 1)[1]
            out.append(CATALYST_LABELS.get(kind, kind))
        elif tag.startswith("quality:"):
            grade = tag.split(":", 1)[1]
            out.append(QUALITY_LABELS.get(grade, grade))
        elif tag.startswith("theme:"):
            out.append(f"테마 {tag.split(':', 1)[1]}")
        elif tag in TAG_LABELS:
            out.append(TAG_LABELS[tag])
    return out


def format_item(item):
    """항목 한 줄. 필수 정보만 남기고 없는 값은 적지 않는다."""
    rank = item.get("rank")
    name = item.get("name") or item.get("symbol")
    symbol = item.get("symbol")
    kind = _display_kind(item)
    code = f"{symbol} · {kind}" if kind else str(symbol)
    score = _number(item.get("composite_score"))
    parts = [f"{rank}. {name} ({code})" + (f" {score:.1f}" if score is not None else "")]
    tags = _display_tags(item)
    if tags:
        parts.append("·".join(tags[:6]))
    coverage = _number(item.get("data_coverage"))
    if coverage is not None:
        parts.append(f"커버리지 {coverage * 100:.0f}%")
    missing = [m for m in (item.get("missing_dimensions") or []) if m]
    if missing:
        parts.append("결측 " + "·".join(missing[:3]))
    reason = item.get("exclusion_reason")
    if reason:
        parts.append(f"제외: {reason}")
    line = " · ".join(parts)
    return line


def format_lines(ranking, *, limit=None):
    """텔레그램 ⑦ 섹션 본문. 비어 있으면 [] — 섹션 자체가 붙지 않는다."""
    if isinstance(ranking, dict):
        items = [item for item in (ranking.get("items") or []) if isinstance(item, dict)]
        as_of = ranking.get("as_of_session")
    elif isinstance(ranking, (list, tuple)):
        items = [item for item in ranking if isinstance(item, dict)]
        as_of = None
    else:
        return []
    if limit is not None:
        items = items[:limit]
    if not items:
        return []
    date_text = f"{str(as_of)[5:7]}/{str(as_of)[8:10]}" if as_of else "기준일 미확인"
    header = (f"기준: 종합점수순 · {date_text} 종가 · 주문·매수 계획 아님"
              f" · ④ 매수 신호와 별개")
    return [header, *(format_item(item) for item in items)]
