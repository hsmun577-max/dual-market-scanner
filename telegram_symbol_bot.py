"""Receive and reply to stock queries in the scanner's configured Telegram chat."""
import argparse
import json
import os
import subprocess
import sys
import time
from urllib.error import HTTPError
from urllib.request import Request, urlopen

from telegram_text import split_telegram_text

HELP = ("종목명이나 티커 하나를 보내주세요. 예) 삼성전자, 005930, NVDA\n"
        "보유 종목은 1:1 채팅에서 ‘보유’를 보내세요.\n"
        "직접 등록: ‘매수 에스티팜 84348’ · 해제: ‘매도 에스티팜’")
HOLDINGS_REQUEST = object()
HOLDING_COMMAND_TIMEOUT = 90


class HoldingCommand(tuple):
    """A private ‘매수 종목 가격’ / ‘매도 종목’ request: (action, query, price)."""
ANALYSIS_TIMEOUT = 240
# 서버가 기다려 주는 long polling 한 번의 길이와, --serve가 기본으로 버티는 시간.
LONG_POLL_SECONDS = 25
SERVE_WINDOW_SECONDS = 600


class TelegramError(RuntimeError):
    pass


class Telegram:
    def __init__(self, token, chat_id):
        if not token or not str(chat_id).lstrip("-").isdigit():
            raise TelegramError("Telegram bot or chat configuration is missing")
        self.url = "https://api.telegram.org/bot" + token
        self.chat_id = int(chat_id)

    def call(self, method, http_timeout=12, **data):
        request = Request(f"{self.url}/{method}", data=json.dumps(data).encode(),
                          headers={"Content-Type": "application/json"})
        try:
            with urlopen(request, timeout=http_timeout) as response:
                payload = json.load(response)
        except HTTPError as exc:
            raise TelegramError(f"Telegram {method} HTTP {exc.code}") from None
        except (OSError, ValueError):
            raise TelegramError(f"Telegram {method} response unavailable") from None
        if not isinstance(payload, dict) or payload.get("ok") is not True or "result" not in payload:
            raise TelegramError(f"Telegram {method} rejected")
        return payload["result"]

    def updates(self, offset=None, limit=25, timeout=0):
        parameters = dict(timeout=timeout, limit=limit, allowed_updates=["message"])
        if offset is not None:
            parameters["offset"] = offset
        # Long polling keeps the request open server-side, so the read must outlast it.
        updates = self.call("getUpdates", http_timeout=max(12, int(timeout) + 10), **parameters)
        if not isinstance(updates, list):
            raise TelegramError("Telegram getUpdates invalid result")
        return updates

    def query(self, update):
        message = update.get("message") or {}
        chat = message.get("chat") or {}
        author = message.get("from") or {}
        text = message.get("text")
        if (chat.get("id") != self.chat_id or author.get("is_bot")
                or not isinstance(text, str) or not text.strip()):
            return None
        text = text.strip()
        command, _, argument = text.partition(" ")
        if text == "보유" or command.split("@")[0].lower() == "/holdings":
            return HOLDINGS_REQUEST if chat.get("type") == "private" else None
        from manual_holdings import parse_command
        parsed = parse_command(text)
        if parsed is not None:
            # A holding and its price are personal: never registered from a group.
            return HoldingCommand(parsed) if chat.get("type") == "private" else None
        if command.split("@")[0].lower() == "/analyze":
            return argument.strip()
        if chat.get("type") == "private":
            return text
        # In a configured group only explicit commands count as a request.
        return None

    def acknowledge(self, update):
        # Telegram advances the queue only when an offset higher than the update is read.
        self.updates(update["update_id"] + 1, limit=1)

    def reply(self, update, text):
        for chunk in split_telegram_text(text):
            self.call("sendMessage", chat_id=self.chat_id, text=chunk,
                      reply_parameters={"message_id": update["message"]["message_id"],
                                        "allow_sending_without_reply": True})


def has_requests(bot):
    updates = bot.updates()
    for update in updates:
        if bot.query(update) is not None:
            return True
    if updates:
        bot.acknowledge(updates[-1])
    return False


def run_analysis(analyse, query):
    if query is HOLDINGS_REQUEST:
        try:
            return holdings_with_deadline()
        except (subprocess.SubprocessError, OSError, ValueError):
            print("Holdings status unavailable", flush=True)
            return "보유 목록 또는 시세를 확인하지 못했어요. 잠시 후 ‘보유’를 다시 보내주세요."
    if isinstance(query, HoldingCommand):
        try:
            return holding_command_with_deadline(query)
        except (subprocess.SubprocessError, OSError, ValueError):
            print("Holding command unavailable", flush=True)
            return "보유 등록을 처리하지 못했어요. 잠시 후 같은 내용을 다시 보내주세요."
    if not query or query in {"/start", "/help"} or len(query) > 80:
        return HELP
    try:
        return analyse(query)
    except subprocess.TimeoutExpired:
        print("Symbol analysis time limit reached", flush=True)
        return "🟡 자료 조회가 4분을 넘겨 매수 조건을 확인하지 못했습니다. 같은 종목을 다시 요청할 수 있습니다."
    except Exception as exc:
        print(f"Symbol analysis unavailable ({type(exc).__name__})", flush=True)
        return "🟡 분석 자료를 가져오지 못했습니다. 잠시 후 같은 종목명을 다시 보내주세요."


def handle_requests(bot, analyse, limit=3):
    processed = 0
    for update in bot.updates():
        query = bot.query(update)
        if query is not None:
            bot.reply(update, run_analysis(analyse, query))
            processed += 1
        bot.acknowledge(update)
        if processed >= limit:
            break
    return processed


def serve(bot, analyse, window=SERVE_WINDOW_SECONDS):
    """Keep answering while this run is alive, so a message never waits for the next schedule.

    GitHub은 이 저장소의 5분 크론을 약 1시간에 한 번만 돌려 준다(2026-11-28~12-01 실측
    중앙값 55분). 한 번 뜬 러너가 창이 끝날 때까지 대기하면, 그 사이에 온 질문은 다음
    크론이 아니라 도착한 즉시 답을 받는다.
    """
    deadline = time.monotonic() + max(0.0, window)
    answered = successful = failures = consecutive = 0
    while True:
        remaining = deadline - time.monotonic()
        if remaining <= 1:
            break
        try:
            updates = bot.updates(timeout=int(min(LONG_POLL_SECONDS, remaining)))
        except TelegramError as exc:
            failures += 1
            consecutive += 1
            print(f"Telegram poll unavailable ({exc})", flush=True)
            # Invalid bot credentials or an already-active poller cannot recover via
            # rapid retries. No token or URL is included in these errors.
            if str(exc).endswith(("HTTP 401", "HTTP 403", "HTTP 404", "HTTP 409")):
                break
            time.sleep(min(5.0, max(0.0, deadline - time.monotonic())))
            continue
        successful += 1
        consecutive = 0
        for update in updates:
            query = bot.query(update)
            if query is not None:
                bot.reply(update, run_analysis(analyse, query))
                answered += 1
            bot.acknowledge(update)
    state = "unavailable" if not successful or consecutive else "recovered" if failures else "healthy"
    print(f"Telegram polling: {state} · 성공 {successful} · 실패 {failures} · 답변 {answered}", flush=True)
    if state == "unavailable":
        raise TelegramError("Telegram 요청 조회 실패: 정상 조회 없이 종료되었거나 종료 시점까지 조회가 복구되지 않았습니다")
    if state == "recovered" and os.getenv("GITHUB_ACTIONS") == "true":
        print(f"::warning::텔레그램 요청 조회 {failures}회 실패 후 복구", flush=True)
    return answered


def analyse_with_deadline(query):
    # Isolate network calls so a stalled data provider cannot keep the Telegram queue busy.
    # The worker reads the request over stdin and emits only the finished report.
    env = {key: value for key, value in os.environ.items()
           if key not in {"TELEGRAM_BOT_TOKEN", "TELEGRAM_CHAT_ID", "GH_TOKEN"}}
    result = subprocess.run([sys.executable, "-m", "telegram_symbol_analysis"],
                            input=query, encoding="utf-8", env=env,
                            stdout=subprocess.PIPE, timeout=ANALYSIS_TIMEOUT, check=True)
    return json.loads(result.stdout)


def worker_env():
    """The worker's environment: no Telegram credentials, only the derived holdings key."""
    from manual_holdings import KEY_ENV, key_from_token
    env = {k: v for k, v in os.environ.items()
           if k not in {"TELEGRAM_BOT_TOKEN", "TELEGRAM_CHAT_ID"}}
    if os.environ.get("TELEGRAM_BOT_TOKEN"):
        env[KEY_ENV] = key_from_token(os.environ["TELEGRAM_BOT_TOKEN"]).decode()
    return env


def holding_command_with_deadline(command):
    action, query, price = command
    result = subprocess.run([sys.executable, "-m", "manual_holdings"], env=worker_env(),
                            input=json.dumps(dict(action=action, query=query, price=price)),
                            encoding="utf-8", stdout=subprocess.PIPE, stderr=subprocess.DEVNULL,
                            timeout=HOLDING_COMMAND_TIMEOUT, check=True)
    return json.loads(result.stdout)


def holdings_with_deadline():
    # Never give the read-only worker Telegram credentials.
    env = worker_env()
    result = subprocess.run([sys.executable, "-m", "telegram_holdings"], env=env,
                            encoding="utf-8", stdout=subprocess.PIPE,
                            stderr=subprocess.DEVNULL, timeout=110, check=True)
    return json.loads(result.stdout)


def main():
    parser = argparse.ArgumentParser()
    parser.add_argument("--check", action="store_true")
    parser.add_argument("--serve", action="store_true",
                        help="answer for --window seconds instead of one pass")
    parser.add_argument("--window", type=int, default=0)
    args = parser.parse_args()
    bot = Telegram(os.environ.get("TELEGRAM_BOT_TOKEN"), os.environ.get("TELEGRAM_CHAT_ID"))
    if args.check:
        pending = has_requests(bot)
        with open(os.environ["GITHUB_OUTPUT"], "a", encoding="utf-8") as output:
            print(f"pending={str(pending).lower()}", file=output)
    elif args.serve:
        window = args.window or int(os.environ.get("TELEGRAM_REPLY_WINDOW_SECONDS") or 0)
        serve(bot, analyse_with_deadline, window or SERVE_WINDOW_SECONDS)
    else:
        print(f"Telegram stock replies: {handle_requests(bot, analyse_with_deadline)}", flush=True)


if __name__ == "__main__":
    main()
