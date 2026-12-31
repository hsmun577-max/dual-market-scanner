"""시장 구분 배지 — 사용자가 받는 모든 텔레그램 메시지 첫 줄에 시장을 먼저 말한다.

2026-12-31 지시: 미국장·국장 구분을 더 눈에 띄게. 종목 코드(`003670.KS` vs `BH`)만
보고는 어느 시장 메시지인지 헷갈리지 않게, 메시지 맨 첫 줄에

    🇰🇷 국장
    ━━━━━━━━━━━━━━━━━━━━

처럼 국기 + 시장명 배지를 두고, 보낼 수 있는 곳이면 바로 뒤에 거래소/세션을 붙인다
(`🇰🇷 국장 · KRX 정규장`, `🇰🇷 국장 · NXT 프리마켓`, `🇺🇸 미국장 · 프리장`, `🇺🇸 미국장 · 정규장`).
두 시장이 한 메시지에 함께 실리면 맨 위는 `🇰🇷 국장 · 🇺🇸 미국장`이고, 시장별 섹션 머리도
같은 배지로 나눈다.

텔레그램은 `parse_mode`를 쓰지 않으므로 이모지·기호가 그대로 보인다. 여기서 만드는 줄은
모두 한 줄짜리 순수 텍스트다.
"""

MARKET_FLAGS = {"KR": "🇰🇷", "US": "🇺🇸"}
MARKET_NAMES = {"KR": "국장", "US": "미국장"}
MIXED_BADGE = "🇰🇷 국장 · 🇺🇸 미국장"
DIVIDER = "━━━━━━━━━━━━━━━━━━━━"

# 워크플로/발송 환경이 넘기는 슬롯 이름 (DELIVERY_MARKET, SLOT, WINDOW).
VENUES = {
    "KRX": ("KR", "KRX 정규장"),
    "KRX-leaders": ("KR", "KRX 정규장"),
    "KRX-afternoon": ("KR", "KRX 정규장"),
    "NXT": ("KR", "NXT 프리마켓"),
    "US_PRE": ("US", "프리장"),
    "US-early": ("US", "프리장"),
    "US-late": ("US", "프리장"),
    "US": ("US", "정규장"),
    "US-open": ("US", "정규장"),
}


def market_of(value):
    """'KR'·'KRX'·'NXT'·'US-early'·'US_PRE' … → 'KR' | 'US' | None."""
    text = str(value or "").strip()
    if not text:
        return None
    upper = text.upper()
    if upper in ("KR", "KRX", "NXT") or upper.startswith("KRX-"):
        return "KR"
    if upper in ("US", "US_PRE") or upper.startswith(("US-", "US_")):
        return "US"
    return None


def tag(market):
    """종목 줄 앞에 붙이는 짧은 국기 태그 — '🇰🇷' / '🇺🇸' (모르면 빈 문자열)."""
    name = market_of(market)
    return MARKET_FLAGS.get(name, "")


def badge(market):
    """'🇰🇷 국장' / '🇺🇸 미국장' — 시장을 모르거나 두 시장이 함께면 '🇰🇷 국장 · 🇺🇸 미국장'."""
    name = market_of(market)
    if name is None:
        return MIXED_BADGE
    return f"{MARKET_FLAGS[name]} {MARKET_NAMES[name]}"


def venue_label(venue, market=None):
    """'KRX 정규장' · 'NXT 프리마켓' · '프리장' · '정규장' (모르면 '')."""
    item = VENUES.get(str(venue or "").strip())
    if not item:
        return ""
    if market is not None and item[0] != market_of(market):
        return ""
    return item[1]


def title(market, headline="", venue=None):
    """'🇰🇷 국장 · KRX 정규장 · 🟢 매수 신호' — 시장 배지가 항상 맨 앞이다."""
    parts = [badge(market)]
    detail = venue_label(venue, market) if venue else ""
    if detail:
        parts.append(detail)
    if headline:
        parts.append(headline)
    return " · ".join(parts)


def header(market, venue=None, *, divider=True):
    """메시지 맨 첫 줄들 — 배지 줄, 기본으로 그 아래 구분선."""
    lines = [title(market, venue=venue)]
    if divider:
        lines.append(DIVIDER)
    return lines


def section(market):
    """두 시장이 함께 실린 메시지에서 시장별 섹션 머리 — '━━ 🇰🇷 국장 ━━'."""
    return f"━━ {badge(market)} ━━"


def strip_header(text):
    """Drop a market badge block (`badge line` + divider) already shown as a section."""
    head, sep, rest = str(text or "").partition("\n\n")
    if sep and head.split("\n")[-1:] == [DIVIDER]:
        return rest
    return text
