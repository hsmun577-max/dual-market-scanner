"""보유 종목 직접 등록: 텔레그램 "매수 종목 가격" / "매도 종목"으로 사용자가 관리한다.

왜 필요한가(2026-12-29): 장 전 조건부 매수(에스티팜)는 다음 날 장 전 메시지에서만
"지정가에 샀다면" 기준으로 감시됐고, 장중 메시지와 '보유' 답장에는 나오지 않았다.
사용자가 산 종목과 매수가를 직접 적으면 그 기준으로 장중 회차마다 손절을 본다.

* 저장 — 저장소가 공개라서 목록은 봇 토큰에서 만든 키로 암호화해 `manual-holdings`
  브랜치의 `holdings.enc` 한 파일에 둔다. 평문 종목명·가격은 저장소에 남지 않는다.
* 감시 — 손절은 사용자 규칙 그대로(주식 −3%, ETF −2%)이고 20일선 아래면 함께 알린다.
  기간으로 파는 규칙은 없다(사용자 2026-12-28 "기간으로 매도를 정하진 않을 거야").
* 하지 않는 것 — 주문, 계좌 조회, 체결 확인. 사용자가 적은 가격을 그대로 쓴다.
"""
import base64
from datetime import datetime, timezone
import hashlib
import json
import math
import os
import re
import subprocess
import sys
from zoneinfo import ZoneInfo

KR_ZONE = ZoneInfo("Asia/Seoul")
REPO = "hsmun577-max/dual-market-scanner"
BRANCH = "manual-holdings"
PATH = "holdings.enc"
KEY_ENV = "MANUAL_HOLDINGS_KEY"
MAX_HOLDINGS = 30
ADD_WORDS = ("매수", "/buy")
REMOVE_WORDS = ("매도", "/sell")
PRICE = re.compile(r"^\$?([0-9][0-9,]*(?:\.[0-9]+)?)(?:원)?$")


class HoldingsError(RuntimeError):
    pass


# ---------------------------------------------------------------- commands

def parse_command(text):
    """``("add", query, price)``, ``("remove", query, None)``, ``("help", None, None)`` or None.

    The last word is the price only when it reads as a number, so a name with spaces
    ("삼성전자 우") still resolves. A bare "매수" or "매도" asks for the form.
    """
    words = str(text or "").strip().split()
    if not words:
        return None
    head = words[0].split("@")[0].lower()
    if head in ADD_WORDS:
        if len(words) < 3:
            return ("help", None, None)
        match = PRICE.fullmatch(words[-1])
        price = float(match.group(1).replace(",", "")) if match else None
        if not price or not math.isfinite(price) or price <= 0:
            return ("help", None, None)
        return ("add", " ".join(words[1:-1]), price)
    if head in REMOVE_WORDS:
        if len(words) < 2:
            return ("help", None, None)
        return ("remove", " ".join(words[1:]), None)
    return None


HELP = ("보유 종목은 이렇게 보내 주세요.\n"
        "• 등록: 매수 에스티팜 84348\n"
        "• 해제: 매도 에스티팜\n"
        "• 확인: 보유")


# ---------------------------------------------------------------- storage

def key_from_token(token):
    if not token:
        raise HoldingsError("holdings key unavailable")
    digest = hashlib.sha256(b"dual-market-scanner/manual-holdings/v1\0" + str(token).encode()).digest()
    return base64.urlsafe_b64encode(digest)


def current_key(env=None):
    env = os.environ if env is None else env
    if env.get(KEY_ENV):
        return env[KEY_ENV].encode()
    return key_from_token(env.get("TELEGRAM_BOT_TOKEN"))


def encrypt(rows, key):
    from cryptography.fernet import Fernet
    return Fernet(key).encrypt(json.dumps(rows, ensure_ascii=False).encode())


def decrypt(blob, key):
    from cryptography.fernet import Fernet, InvalidToken
    try:
        rows = json.loads(Fernet(key).decrypt(blob))
    except (InvalidToken, ValueError):
        raise HoldingsError("holdings file unreadable") from None
    return [row for row in rows if valid(row)] if isinstance(rows, list) else []


def positive(value):
    if isinstance(value, bool):
        return None
    try:
        number = float(value)
    except (TypeError, ValueError, OverflowError):
        return None
    return number if math.isfinite(number) and number > 0 else None


def valid(row):
    return (isinstance(row, dict) and row.get("market") in {"KR", "US"}
            and isinstance(row.get("symbol"), str) and positive(row.get("entry"))
            and positive(row.get("stop_pct")) and positive(row.get("stop_pct")) < 1)


def _gh(args, runner, data=None):
    result = runner(["gh", "api", *args], input=data, capture_output=True, text=True, timeout=30)
    return result.returncode, result.stdout, result.stderr


def load(key=None, runner=subprocess.run):
    """``(rows, sha)``. A missing file is an empty list; an unreadable one raises."""
    key = key or current_key()
    code, out, err = _gh([f"repos/{REPO}/contents/{PATH}?ref={BRANCH}"], runner)
    if code != 0:
        if "404" in (err or "") or "Not Found" in (err or "") or "Not Found" in (out or ""):
            return [], None
        raise HoldingsError("holdings file unavailable")
    try:
        payload = json.loads(out)
        blob = base64.b64decode(payload["content"])
    except (ValueError, KeyError, TypeError):
        raise HoldingsError("holdings file unavailable") from None
    return decrypt(blob, key), payload.get("sha")


def save(rows, sha, key=None, runner=subprocess.run):
    key = key or current_key()
    body = dict(message="Update manual holdings", branch=BRANCH,
                content=base64.b64encode(encrypt(rows, key)).decode())
    if sha:
        body["sha"] = sha
    code, _, _ = _gh(["-X", "PUT", f"repos/{REPO}/contents/{PATH}", "--input", "-"], runner,
                     data=json.dumps(body))
    if code != 0:
        raise HoldingsError("holdings file not saved")


# ---------------------------------------------------------------- formatting

def money(value, market):
    if value is None:
        return "미확인"
    return f"${value:,.2f}" if market == "US" else f"{value:,.0f}원"


def code_of(row):
    return row["symbol"] if row["market"] == "US" else row["symbol"].split(".")[0]


def stop_price(row):
    return row["entry"] * (1 - row["stop_pct"])


def resolve(query, lookup=None):
    """One listing row or a message saying why none was chosen."""
    if lookup is None:
        from telegram_symbol_analysis import lookup
    rows = lookup(query)
    if not rows:
        return None, f"‘{query}’ 종목을 찾지 못했어요. 종목코드로 다시 보내 주세요."
    from telegram_symbol_analysis import exact_match
    exact = [row for row in rows if exact_match(query, row)]
    if len(exact) == 1 or len(rows) == 1:
        return (exact or rows)[0], None
    names = ", ".join(f"{name}({symbol.split('.')[0]})" for _, symbol, name in rows[:5])
    return None, f"‘{query}’에 맞는 종목이 여러 개예요: {names}. 종목코드로 다시 보내 주세요."


def holding_row(listing, price, at):
    from exit_policy import exit_policy_for, FUND_STOP_PCT
    market, symbol, name = listing
    policy = exit_policy_for(dict(symbol=symbol, name=name, market=market))
    return dict(symbol=symbol, name=name, market=market, entry=float(price),
                stop_pct=policy.stop_pct, asset_class="fund" if policy.stop_pct == FUND_STOP_PCT else "stock",
                entry_at=at.isoformat())


def run_command(action, query, price, at, *, store=None, lookup=None):
    """The reply text for one command. Nothing is ordered; only the saved list changes."""
    if action == "help":
        return HELP
    store = store or (load, save)
    rows, sha = store[0]()
    if action == "add":
        listing, problem = resolve(query, lookup)
        if problem:
            return problem
        row = holding_row(listing, price, at)
        rest = [r for r in rows if r["symbol"] != row["symbol"]]
        if len(rest) >= MAX_HOLDINGS:
            return f"보유 종목은 {MAX_HOLDINGS}개까지 등록할 수 있어요. 먼저 ‘매도 종목’으로 정리해 주세요."
        store[1]([*rest, row], sha)
        again = "매수가를 바꿨어요" if len(rest) < len(rows) else "보유 종목으로 등록했어요"
        return (f"{row['name']}({code_of(row)}) {again}.\n"
                f"매수가 {money(row['entry'], row['market'])} · 손절 {money(stop_price(row), row['market'])}"
                f" (−{row['stop_pct']:.0%})\n"
                "장중 메시지와 ‘보유’ 답장에 나오고, 회차마다 손절가와 20일선을 확인해요. 주문은 하지 않아요.")
    key = str(query or "").strip().upper()
    kept = [r for r in rows if key not in {code_of(r).upper(), r["symbol"].upper(), str(r.get("name") or "").upper()}]
    if len(kept) == len(rows):
        listing, _ = resolve(query, lookup) if rows else (None, None)
        if listing:
            kept = [r for r in rows if r["symbol"] != listing[1]]
    if len(kept) == len(rows):
        return f"등록된 보유 종목에 ‘{query}’이(가) 없어요. ‘보유’로 목록을 확인해 주세요."
    store[1](kept, sha)
    gone = [r for r in rows if r not in kept][0]
    return f"{gone['name']}({code_of(gone)}) 보유 등록을 해제했어요."


# ---------------------------------------------------------------- evaluation

def ma20_for(row, at):
    """The 20-session average of completed closes, or None."""
    from scanner import completed_daily_prices, last_completed_session, yf_download
    data = yf_download(row["symbol"], period="3mo", interval="1d", auto_adjust=False,
                       group_by="ticker", multi_level_index=True, progress=False,
                       threads=False, timeout=6)
    if data is None or data.empty:
        return None
    closes = completed_daily_prices(data[row["symbol"]], row["market"],
                                    through=last_completed_session(row["market"], at))["Close"].dropna()
    return positive(closes.tail(20).mean()) if len(closes) >= 20 else None


def evaluate(rows, at, quotes=None, averages=None):
    """Each row with its current price, return, stop hit and 20-session line."""
    if quotes is None:
        from telegram_holdings import quotes_for as quotes
    if averages is None:
        averages = ma20_for
    ticks = quotes(rows, at) if rows else []
    result = []
    for row, tick in zip(rows, ticks, strict=True):
        price = positive(tick[0]) if tick else None
        try:
            average = averages(row, at)
        except Exception:
            average = None
        result.append(dict(row, price=price, price_label=tick[1] if tick and price else None,
                           gain=(price / row["entry"] - 1) * 100 if price else None,
                           stop_hit=bool(price and price <= stop_price(row)),
                           ma20=average, below_ma20=bool(price and average and price < average)))
    return result


def alert_text(row):
    alerts = []
    if row["stop_hit"]:
        alerts.append(f"손절가 {money(stop_price(row), row['market'])} 도달")
    if row["below_ma20"]:
        alerts.append(f"20일선 {money(row['ma20'], row['market'])} 아래")
    return " · ".join(alerts)


def detail_lines(rows):
    """Lines for the private ‘보유’ reply."""
    if not rows:
        return []
    lines = [f"직접 등록한 보유 {len(rows)}건 · 주문·체결 확인 없음"]
    for row in rows:
        market = row["market"]
        entered = datetime.fromisoformat(row["entry_at"]).astimezone(KR_ZONE)
        lines += ["", f"• {row['name']} ({code_of(row)}) · {entered:%m/%d} 등록",
                  f"  매수가 {money(row['entry'], market)} · 손절 {money(stop_price(row), market)}"
                  f" (−{row['stop_pct']:.0%})"]
        if row["price"]:
            lines.append(f"  {money(row['price'], market)} ({row['price_label']}) · 수익률 {row['gain']:+.2f}%")
        else:
            lines.append("  현재가 미확인")
        alert = alert_text(row)
        if alert:
            lines.append(f"  🚨 {alert} · 매도 검토")
    return lines


def compact_lines(rows):
    """One line each for the intraday message; a stop or MA20 break starts with 🚨."""
    lines = []
    for row in rows:
        market = row["market"]
        now = (f" · 현재 {money(row['price'], market)} {row['gain']:+.2f}%" if row["price"] else " · 현재가 미확인")
        alert = alert_text(row)
        prefix = "🚨 " if alert else "• "
        lines.append(f"{prefix}{row['name']} ({code_of(row)}) · 직접 등록 · 매수가 {money(row['entry'], market)}"
                     f"{now} · 손절 {money(stop_price(row), market)}" + (f" · {alert}" if alert else ""))
    return lines


def market_lines(market, at, *, compact=True, store=None, evaluator=None):
    """Lines for one market's registered holdings; empty when there are none or no key."""
    try:
        rows, _ = (store or load)()
    except HoldingsError:
        return ["직접 등록한 보유 종목을 읽지 못했어요."]
    rows = [row for row in rows if market is None or row["market"] == market]
    if not rows:
        return []
    evaluated = (evaluator or evaluate)(rows, at)
    return compact_lines(evaluated) if compact else detail_lines(evaluated)


def handle(raw):
    """One command as JSON in, the reply text out."""
    request = json.loads(raw or "{}")
    try:
        return run_command(request.get("action"), request.get("query"), request.get("price"),
                           datetime.now(timezone.utc))
    except HoldingsError:
        return "보유 목록을 저장하거나 읽지 못했어요. 잠시 후 다시 보내 주세요."


if __name__ == "__main__":
    from contextlib import redirect_stdout
    real = sys.stdout
    # Provider libraries print progress; only the reply may reach the bot's pipe.
    with open(os.devnull, "w", encoding="utf-8") as quiet, redirect_stdout(quiet):
        answer = handle(sys.stdin.read())
    real.write(json.dumps(answer, ensure_ascii=False) + "\n")
