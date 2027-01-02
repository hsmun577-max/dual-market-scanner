"""발굴(discovery) 전용 랭킹 — 읽기 전용 요약. 매수 신호·주문 계획이 아니다.

2027-01-01 사용자 지시: "스캐너 매매는 내가하고 스캐너는 상승할종목 골라내는것에 집중할건데.
상승종목더 잘찾으려면 어떻게하면좋을까." 그 1단계로, 기존 매매 규칙(문턱 56/53/50,
손익비 1.42, 손절 −2%/−3%, 거래대금 KR 37억/US $7M, 지정가 상한)은 한 글자도 바꾸지 않고
`evaluate_preopen`이 이미 분석·판정한 row들을 그대로 읽어(추가 API 호출 0) 시장별
상위 10개를 `composite_score` 내림차순으로 보여 준다.

이 레이어는 주문·매수 계획을 만들지 않는다. ④ 매수 신호와 섞지 않고, ⑦ 섹션으로만
표시하며, 기존 매매 심사에서 걸러졌는지는 `buy_blocked` 불리언으로만 남긴다(제외 사유
문구는 기록하지 않는다). 텔레그램 줄에는 걸러진 종목에 `⚠️ 사지 마!`만 짧게 붙인다.
랭킹 v0는 새 가중치를 만들지 않는다: 점수 내림차순 → 동점 시
`relative_strength`, `volume_ratio`, `average_turnover`, `symbol`.

2027-01-02 PR5 — 발굴 랭킹 한정 결측치 감점 보정: `company_forecast.py:452~456`은 결측 축의
가중치를 0으로 두고 `coverage`로 나누지 않아, 결측이 있는 종목은 그 축이 +1일 때 받을 수
있던 만큼의 점수를 잃는다. 발굴 랭킹에서만 양(+)의 종목에 한해 가용 가중치 합이 `0.70` 이상이면
방향을 `coverage`로 재정규화해 보정한 `discovery_score`로 줄을 세운다. 음의 방향·원점수 50
미만은 보정하지 않고, 매수 심사(`composite_score`·문턱·R:R·지정가)는 한 글자도 바뀌지 않는다.
"""
from __future__ import annotations

import math
import re

from candidate_selection import index_symbol_for, is_inverse, average_turnover
from exit_policy import classify_asset

DEFAULT_LIMIT = 10
# 결측치 감점 보정(PR5)은 발굴 랭킹 전용이다. 가용 가중치 합이 이 값 이상일 때만
# 재정규화하고, 그 미만은 남은 축이 너무 적어 한 축만으로 점수가 부풀려지므로 보정하지 않는다.
DISCOVERY_COVERAGE_FLOOR = 0.70
NEUTRAL_SCORE = 50.0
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

# ⑦ 텔레그램 줄에서 매수 신호에서 걸러진 종목에만 붙이는 짧은 경고.
BUY_BLOCKED_WARNING = "⚠️ 사지 마!"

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


def discovery_score(forecast):
    """발굴 랭킹 전용 점수 — 결측 축이 있는 양(+)의 종목만 가용 가중치로 재정규화한다.

    `company_forecast.build_company_forecast`(452~456행)는 결측 축의 가중치를 0으로 두고
    `coverage`로 나누지 않는다. 그래서 결측이 하나 있으면 그 축이 +1이었을 때 받을 수 있던
    만큼(축마다 최대 3~10점)이 빠진다. 이 함수는 그 감점을 발굴 랭킹에서만 되돌린다.
    반환: `(discovery_score, adjusted, adjustment)`.

    - `coverage`(가용 가중치 합)가 `DISCOVERY_COVERAGE_FLOOR`(0.70) 이상일 때만 보정한다.
      그 미만은 남은 축이 너무 적어(예: 차트 한 축 0.18) 재정규화가 점수를 부풀리므로 미보정.
    - 방향(`direction_score`)이 0 이하이거나 원점수(`composite_score`)가 50 미만(약세)이면
      보정하지 않는다. 결측으로 억울하게 깎인 양의 신호만 되돌리고 나쁜 신호는 그대로 둔다.
    - `composite_score = 50 + 50*after_pricing`, `after_pricing = direction*(1-priced_in) + ...`
      이므로 방향을 `direction/coverage`로 재정규화한 변화분은
      `50*direction*(1/coverage - 1)*(1-priced_in)` 점이다.
    """
    forecast = forecast or {}
    raw = _number(forecast.get("composite_score"))
    if raw is None:
        return None, False, 0.0
    direction = _number(forecast.get("direction_score"))
    coverage = _number(forecast.get("data_coverage"))
    priced_in = _number(forecast.get("priced_in_fraction"))
    if (direction is None or coverage is None or priced_in is None
            or direction <= 0 or raw < NEUTRAL_SCORE
            or coverage >= 1.0 or coverage < DISCOVERY_COVERAGE_FLOOR - 1e-9):
        return raw, False, 0.0
    adjustment = 50.0 * direction * (1.0 / coverage - 1.0) * (1.0 - priced_in)
    if adjustment <= 0:
        return raw, False, 0.0
    score = round(min(100.0, raw + adjustment), 1)
    adjustment = round(score - raw, 1)
    if adjustment <= 0:
        return raw, False, 0.0
    return score, True, adjustment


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


def buy_blocked(row):
    """기존 매매 심사에서 매수 신호로 채택되지 않아 걸러졌는지(불리언만)."""
    decision = (row or {}).get("preopen_decision")
    return bool(decision) and decision != "conditional_buy"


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
    score, adjusted, adjustment = discovery_score(forecast)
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
        "discovery_score": score,
        "score_adjustment": adjustment,
        "coverage_adjusted": adjusted,
        "data_coverage": _number(forecast.get("data_coverage")),
        "factor_tags": factor_tags(row, theme=theme),
        "market_regime": _market_regime(row, report, market if market is not None else row.get("market")),
        "missing_dimensions": [labels.get(key, key) for key in missing_keys],
        "missing_keys": missing_keys,
        "preopen_decision": row.get("preopen_decision"),
        "buy_blocked": buy_blocked(row),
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

    score = discovery_score(forecast)[0]
    return (-rank(score), -rank(values.get("relative_strength")),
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
        "ranking_basis": "discovery_score_desc",
        "coverage_floor": DISCOVERY_COVERAGE_FLOOR,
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


_PAREN_TOKEN = re.compile(r"\(([A-Za-z0-9][A-Za-z0-9.\-]{0,14})\)")


def _symbol_code(symbol):
    """'005930.KS' → '005930', 'NVDA' → 'NVDA' — 메시지 괄호 안 코드와 맞춘다."""
    text = str(symbol or "").strip().upper()
    for suffix in (".KS", ".KQ"):
        if text.endswith(suffix):
            return text[:-len(suffix)]
    return text


def shown_codes(lines):
    """이미 위 섹션에 표시된 종목 코드 집합 — 괄호 표기만 본다: (005930), (005930.KS), (NVDA)."""
    codes = set()
    for line in lines or ():
        if not isinstance(line, str):
            continue
        for match in _PAREN_TOKEN.finditer(line):
            code = _symbol_code(match.group(1))
            if code:
                codes.add(code)
    return codes


def _ranking_items(ranking, limit=None):
    if isinstance(ranking, dict):
        items = [item for item in (ranking.get("items") or []) if isinstance(item, dict)]
        as_of = ranking.get("as_of_session")
    elif isinstance(ranking, (list, tuple)):
        items = [item for item in ranking if isinstance(item, dict)]
        as_of = None
    else:
        return [], None
    if limit is not None:
        items = items[:limit]
    return items, as_of


def _header_line(as_of):
    date_text = f"{str(as_of)[5:7]}/{str(as_of)[8:10]}" if as_of else "기준일 미확인"
    return (f"기준: 결측보정 점수순 · {date_text} 종가 · 주문·매수 계획 아님"
            f" · ④ 매수 신호와 별개")


def format_item(item):
    """항목 한 줄. 필수 정보만 남기고 없는 값은 적지 않는다.

    매수 신호에서 걸러진 종목(buy_blocked)에는 긴 사유 없이 `⚠️ 사지 마!`만 붙인다.
    """
    rank = item.get("rank")
    name = item.get("name") or item.get("symbol")
    symbol = item.get("symbol")
    kind = _display_kind(item)
    code = f"{symbol} · {kind}" if kind else str(symbol)
    score = _number(item.get("discovery_score"))
    if score is None:
        score = _number(item.get("composite_score"))
    parts = [f"{rank}. {name} ({code})" + (f" {score:.1f}" if score is not None else "")]
    if item.get("coverage_adjusted"):
        raw_score = _number(item.get("composite_score"))
        if raw_score is not None:
            parts[-1] += f" (보정 전 {raw_score:.1f})"
    if item.get("buy_blocked"):
        parts.append(BUY_BLOCKED_WARNING)
    tags = _display_tags(item)
    if tags:
        parts.append("·".join(tags[:6]))
    coverage = _number(item.get("data_coverage"))
    if coverage is not None:
        parts.append(f"커버리지 {coverage * 100:.0f}%")
    missing = [m for m in (item.get("missing_dimensions") or []) if m]
    if missing:
        parts.append("결측 " + "·".join(missing[:3]))
    return " · ".join(parts)


def _duplicate_summary(duplicates):
    names = [str(item.get("name") or item.get("symbol") or "") for item in duplicates]
    names = [name for name in names if name]
    listed = "·".join(names[:3]) + (" 등" if len(names) > 3 else "")
    return f"위 매수·관찰에 이미 포함된 상위 {len(duplicates)}건({listed})은 생략"


def format_section(ranking, *, limit=None, shown=()):
    """⑦ 섹션 전체 줄(제목 포함). 위 섹션에 이미 나온 종목은 줄에서 빼고 한 줄로 요약한다.

    남는 새 발굴 종목이 없으면 제목까지 합쳐 한 줄로 끝낸다.
    """
    items, as_of = _ranking_items(ranking, limit)
    if not items:
        return []
    codes = {_symbol_code(code) for code in (shown or ()) if str(code or "").strip()}
    duplicates = [item for item in items if _symbol_code(item.get("symbol")) in codes]
    fresh = [item for item in items if _symbol_code(item.get("symbol")) not in codes]
    if not fresh:
        return [f"⑦ 상승 후보 TOP 10 · 발굴: 신규 추가 없음 "
                f"(상위 {len(items)}건 모두 위 매수·관찰에 포함)"]
    lines = [SECTION_HEADING, _header_line(as_of), *(format_item(item) for item in fresh)]
    if duplicates:
        lines.append(_duplicate_summary(duplicates))
    return lines


def format_lines(ranking, *, limit=None):
    """텔레그램 ⑦ 섹션 본문(제목 제외). 비어 있으면 [] — 섹션 자체가 붙지 않는다."""
    items, as_of = _ranking_items(ranking, limit)
    if not items:
        return []
    return [_header_line(as_of), *(format_item(item) for item in items)]
