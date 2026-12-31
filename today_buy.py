"""당일 매수 종목을 텔레그램 메시지에서 한눈에 띄게 표시한다.

2026-12-01 사용자 요청: "스캐너에서 당일매수한종목은 메세지에 눈에잘띄게 표시해줘."

이 저장소는 계좌를 읽지 않으므로 실제 체결을 알 수 없다(`exit_watch`·`tradable_signal`이
결과에 `filled=False`를 남기는 이유다). 그래서 여기서 '당일 매수 종목'은 **오늘 세션에
매수하라고 나간 계획·신호**를 말한다.

* 장전 조건부 매수 계획 — `preopen_signal.status='conditional_buy'`이고 그 계획의
  `expires_session`이 오늘인 종목(`preopen_signals`가 계획마다 그 세션을 적는다).
* 장중 매수 신호 — `kis_intraday.format_notification`이 오늘 후보로 쓰는 종목.
* 신호 진입가 기준 보유·매도 감시 — `entry_session`이 오늘인 줄(`exit_watch`).

세 경로 모두 이미 "체결 미확인 · 계획 진입가 가정"을 밝히고 있으므로, 배지는 그 사실을
바꾸지 않고 눈에만 띄게 한다. 사전 관찰(`advance_signal`)·관찰 후보·수급 선행·긴급 이슈처럼
매수 신호가 아닌 블록은 오늘 것이어도 여기 넣지 않는다.

왜 필요한가: 2026-11-30 장전 메시지 한 통에 테마·사전 시그널·보유 감시·긴급 이슈·수급
선행·관찰 후보가 여덟 블록으로 겹쳐 있었고, "오늘 사라는 종목"과 "보기만 하는 종목"이 같은
모양(`• 이름 (코드) · …`)으로 섞여 있었다.

표기 규칙:

* 종목 줄 앞에 `📌 [오늘 계획·신호]` 배지 — 이 경로들은 텔레그램 `parse_mode`를 쓰지 않으므로
  이모지와 대괄호가 그대로 보인다(HTML·Markdown 파싱 규칙과 충돌하지 않는다).
* 블록 머리에 `📌 오늘 매수 계획·신호 2종목 · 삼성전자 · SK하이닉스` 한 줄.
* 같은 종목이 메시지의 다른 블록(긴급 이슈·관찰 후보 등)에 또 나오면 그 줄에도 배지를
  붙인다 — 목록 사이를 오갈 때 같은 종목을 두 번 찾지 않게.
"""

from datetime import date, datetime
import re
from zoneinfo import ZoneInfo

KST = ZoneInfo("Asia/Seoul")
NY = ZoneInfo("America/New_York")
BADGE = "📌 [오늘 계획·신호]"
SUMMARY_PREFIX = "📌 오늘 매수 계획·신호"
# 블록 머리 요약에 이름을 몇 개까지 적을지. 계획 블록은 다섯 건까지만 싣는다.
SUMMARY_NAMES = 5

_CODE_IN_LINE = re.compile(r"\(([^)\s]+)\)")


def _number(value):
    return value if isinstance(value, (int, float)) and not isinstance(value, bool) else None


def _day(value):
    """'2026-12-01' 또는 날짜 객체 → date. 모르는 값은 None."""
    if value is None:
        return None
    if isinstance(value, datetime):
        return value.date()
    if isinstance(value, date):
        return value
    try:
        return datetime.strptime(str(value)[:10], "%Y-%m-%d").date()
    except ValueError:
        return None


def market_zone(market):
    return NY if str(market or "").upper().startswith("US") else KST


def today(market=None, now=None):
    """그 시장의 오늘 날짜. 미국장은 뉴욕 날짜로 센다(한국 날짜와 하루 어긋난다)."""
    now = now or datetime.now(market_zone(market))
    if now.utcoffset() is None:
        now = now.replace(tzinfo=market_zone(market))
    return now.astimezone(market_zone(market)).date()


def code_for(symbol, market=None):
    """'005930.KS' → '005930', 'AAPL' → 'AAPL' — 메시지가 괄호 안에 쓰는 코드."""
    text = str(symbol or "").strip()
    if not text:
        return ""
    if str(market or "KR") == "KR" and text.upper().endswith((".KS", ".KQ")):
        return text.split(".")[0]
    return text


def _entry(symbol, name, market=None, code=None):
    return dict(symbol=str(symbol or ""), name=name or code_for(symbol, market) or str(symbol or ""),
                code=code or code_for(symbol, market))


def is_today_plan(plan, market=None, now=None):
    """이 계획이 오늘 세션에 매수하라고 나간 조건부 매수 계획인가."""
    plan = plan or {}
    if not isinstance(plan, dict) or plan.get("status") != "conditional_buy":
        return False
    session = _day(plan.get("expires_session"))
    return session is not None and session == today(market, now)


def entries(report, market=None, now=None):
    """분석 보고서에서 오늘 세션에 매수하라고 나간 계획의 종목들.

    계획의 `expires_session`이 없으면(옛 산출물) 보고서의 `preopen_session`을 쓴다. 그마저
    없으면 오늘 것인지 확인할 수 없으므로 배지를 붙이지 않는다 — 확인하지 못한 것을
    '당일 매수'라고 쓰지 않는다.
    """
    report = report or {}
    sessions = report.get("market_sessions")
    sessions = sessions if isinstance(sessions, dict) else {}
    found, seen = [], set()
    for row in report.get("results") or []:
        if not isinstance(row, dict):
            continue
        row_market = row.get("market") or market
        if market and row_market and str(row_market).upper() != str(market).upper():
            continue
        plan = row.get("preopen_signal") or {}
        if not isinstance(plan, dict) or plan.get("status") != "conditional_buy":
            continue
        # 계획마다 붙는 `expires_session`이 기준이고, 없는 옛 산출물만 보고서 세션으로 본다.
        # 보고서에 시장별 세션(`market_sessions`)이 있으면 그 시장의 값을 먼저 쓴다.
        fallback = sessions.get(row_market) if row_market else None
        fallback = fallback or report.get("preopen_session")
        session = _day(plan.get("expires_session") or fallback)
        if session is None or session != today(row_market, now):
            continue
        symbol = str(row.get("symbol") or "")
        if not symbol or symbol in seen:
            continue
        seen.add(symbol)
        found.append(_entry(symbol, row.get("name"), row_market))
    return found


def position_entries(rows, now=None):
    """보유·매도 감시 줄 중 진입 세션이 오늘인 것 — 오늘 계획대로 산 종목."""
    found, seen = [], set()
    for row in rows or []:
        if not isinstance(row, dict):
            continue
        entry_day = _day(row.get("entry_session"))
        if entry_day is None or entry_day != today(row.get("market"), now):
            continue
        symbol = str(row.get("symbol") or "")
        key = symbol or str(row.get("name") or "")
        if not key or key in seen:
            continue
        seen.add(key)
        found.append(_entry(symbol, row.get("name"), row.get("market")))
    return found


def is_today_position(row, now=None):
    """이 보유·매도 감시 줄의 진입 세션이 오늘인가."""
    if not isinstance(row, dict):
        return False
    entry_day = _day(row.get("entry_session"))
    return entry_day is not None and entry_day == today(row.get("market"), now)


def signals(plans):
    """장중 매수 신호 목록(오늘 후보) → 표시용 종목들.

    `plans`는 `(ticker, name)` 쌍이거나 그 키를 가진 dict다. 장중 신호는 그 세션의 후보만
    쓰므로 날짜를 따로 보지 않는다.
    """
    found, seen = [], set()
    for plan in plans or []:
        if isinstance(plan, dict):
            code, name = plan.get("ticker") or plan.get("code"), plan.get("name")
        else:
            try:
                code, name = plan[0], plan[1]
            except (TypeError, IndexError):
                continue
        code = str(code or "")
        if not code or code in seen:
            continue
        seen.add(code)
        found.append(dict(symbol=code, name=name or code, code=code))
    return found


def summary_line(found):
    """`📌 오늘 매수 계획·신호 2종목 · 삼성전자 · SK하이닉스` — 없으면 빈 문자열."""
    found = [item for item in found or [] if item.get("name")]
    if not found:
        return ""
    names = [str(item["name"]) for item in found]
    shown = names[:SUMMARY_NAMES]
    text = f"{SUMMARY_PREFIX} {len(names)}종목 · " + " · ".join(shown)
    if len(names) > len(shown):
        text += f" · 외 {len(names) - len(shown)}종목"
    return text


def _marks_badge(line, codes):
    """이 줄이 오늘 매수 종목의 줄인가 — `• 이름 (코드)` 모양의 줄만 본다.

    이름 자체에 괄호가 들어간 경우(`리 오토(ADR)`)가 있어 괄호 토큰을 모두 본다.
    """
    stripped = line.lstrip()
    if not stripped.startswith("•"):
        return False
    return any(match.group(1).upper() in codes for match in _CODE_IN_LINE.finditer(stripped))


def mark_lines(lines, found):
    """목록 줄 가운데 오늘 매수 종목의 줄 앞에 배지를 붙인다.

    각 항목이 여러 줄 문자열일 수 있어(계획 한 건이 세 줄이다) 줄 단위로 나눠 처리한 뒤
    같은 순서로 돌려준다. 이미 배지가 있는 줄은 건드리지 않는다.
    """
    codes = {str(item.get("code") or "").upper() for item in found or [] if item.get("code")}
    marked = []
    for line in lines or []:
        for part in str(line).split("\n"):
            if codes and BADGE not in part and _marks_badge(part, codes):
                part = part.replace("•", "• " + BADGE, 1)
            marked.append(part)
    return marked


def mark_text(text, found):
    return "\n".join(mark_lines(str(text or "").split("\n"), found))
