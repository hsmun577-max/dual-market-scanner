"""블록 하나의 매수 기준(목표·손절)은 계획마다가 아니라 한 번만 적는다.

2026-11-30 사용자 요청: "매수계획에 목표6 손절3이건 공통이니까 한번만 적어".

2026-11-27 08:27 KRX 발송본은 `🟡 조건부 매수 계획` 아래 다섯 계획 모두에
`목표 +6%(5거래일) · 손절 −3%`를 붙였다. 숫자는 계획마다 다른 값이 아니라 매도 규칙
(`exit_policy`) 하나이므로, 블록 머리줄에서 한 번만 말하고 계획 줄에서는 뺀다.

목표는 모든 자산군이 +6%로 같고 손절만 이분화된다(ETF −2% · 단일종목 −3%). ETF가 섞인
블록은 그 값만 공통 줄에 함께 적고(`손절 −3% (ETF −2%)`), 계획 줄에는 공통 줄이 말하지
않은 부분만 남긴다. 계획이 한 건뿐이면 반복이 아니므로 공통 줄을 만들지 않는다.
"""

from exit_policy import FUND_STOP_PCT

HOLD_LABEL = "5거래일"


def _pct(value):
    return f"{value:.0%}"


def _round(value):
    return round(float(value), 6)


def _finite(value):
    return isinstance(value, (int, float)) and not isinstance(value, bool)


class BlockRule:
    """한 블록의 계획들이 함께 쓰는 목표·손절 기준."""

    def __init__(self, take_profit_pct, stop_pcts, hold=HOLD_LABEL):
        self.take_profit_pct = _round(take_profit_pct)
        self.stop_pcts = tuple(_round(value) for value in stop_pcts)
        self.hold = hold

    def text(self):
        """`공통 기준: 목표 +6%(5거래일) · 손절 −3%` — ETF가 섞이면 `(ETF −2%)`를 덧붙인다."""
        parts = f"목표 +{_pct(self.take_profit_pct)}({self.hold})"
        stops = sorted(self.stop_pcts, reverse=True)
        if stops:
            parts += f" · 손절 −{_pct(stops[0])}"
        extras = [f"{'ETF' if stop == _round(FUND_STOP_PCT) else '예외'} −{_pct(stop)}"
                  for stop in stops[1:]]
        if extras:
            parts += " (" + " · ".join(extras) + ")"
        return "공통 기준: " + parts

    def covers_target(self, take_profit_pct):
        """공통 줄이 이 계획의 목표를 이미 말하는가."""
        return _finite(take_profit_pct) and _round(take_profit_pct) == self.take_profit_pct

    def covers_stop(self, stop_pct):
        """공통 줄이 이 계획의 손절을 이미 말하는가."""
        return _finite(stop_pct) and _round(stop_pct) in self.stop_pcts


def block_rule(entries, hold=HOLD_LABEL):
    """블록이 보여 줄 계획들의 (목표, 손절)에서 `BlockRule`을 만들고, 없으면 None.

    `entries`는 계획 한 건당 `(take_profit_pct, stop_pct)` 하나다. 두 건 미만이면
    반복이 아니고, 목표가 갈리면 한 줄로 말할 수 없으므로 계획마다 적는 지금 문구를
    그대로 둔다. 값이 없는 계획(반등 후보처럼 목표·손절을 쓰지 않는 줄)은 빼고 센다.
    """
    pairs = []
    for take_profit_pct, stop_pct in entries:
        if not _finite(take_profit_pct) or not _finite(stop_pct):
            continue
        pairs.append((_round(take_profit_pct), _round(stop_pct)))
    if len(pairs) < 2 or len({take for take, _ in pairs}) != 1:
        return None
    return BlockRule(pairs[0][0], sorted({stop for _, stop in pairs}, reverse=True), hold)


def shared_parts(rule, take_profit_pct, stop_pct, target_text, stop_text):
    """계획 줄에 남길 목표·손절 문구 — 공통 줄이 말하지 않은 부분만.

    `rule`이 없으면(계획 한 건, 목표가 갈린 블록, 단독 호출) 두 문구를 모두 남긴다.
    """
    if rule is None:
        return [target_text, stop_text]
    parts = []
    if not rule.covers_target(take_profit_pct):
        parts.append(target_text)
    if not rule.covers_stop(stop_pct):
        parts.append(stop_text)
    return parts
