"""Receive and reply to stock queries in the scanner's configured Telegram chat."""
import argparse
import json
import os
import subprocess
import sys
import time
from concurrent.futures import ThreadPoolExecutor
from concurrent.futures import TimeoutError as FuturesTimeout
from urllib.error import HTTPError
from urllib.request import Request, urlopen

from telegram_text import split_telegram_text

HELP = "종목명이나 티커 하나를 보내주세요. 예) 삼성전자, 005930, NVDA"
ANALYSIS_TIMEOUT = 240
# 한 종목 확인은 3분 안팎이다. 그동안 아무 말도 없으면 요청이 사라진 것처럼 보여서,
# 이 시간을 넘길 때만 먼저 한 줄을 보낸다(2026-12-01 "답장이 안 오네").
ACK_DELAY_SECONDS = 20
ACK_TEXT = "🔎 {query} 확인 중입니다 · 보통 2~3분 걸립니다. 끝나면 결과를 바로 보내드릴게요."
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
        if payload.get("ok") is not True:
            raise TelegramError(f"Telegram {method} rejected")
        return payload["result"]

    def updates(self, offset=None, limit=25, timeout=0):
        parameters = dict(timeout=timeout, limit=limit, allowed_updates=["message"])
        if offset is not None:
            parameters["offset"] = offset
        # Long polling keeps the request open server-side, so the read must outlast it.
        return self.call("getUpdates", http_timeout=max(12, int(timeout) + 10), **parameters)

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


def answer(bot, update, query, analyse, ack_delay=None):
    """Analyse one request, sending a progress line first if it is taking a while."""
    ack_delay = ACK_DELAY_SECONDS if ack_delay is None else ack_delay
    with ThreadPoolExecutor(max_workers=1) as pool:
        future = pool.submit(run_analysis, analyse, query)
        try:
            return future.result(timeout=ack_delay)
        except FuturesTimeout:
            try:
                bot.reply(update, ACK_TEXT.format(query=query))
            except TelegramError as exc:
                # 확인 문구를 못 보내도 분석 결과는 보내야 한다.
                print(f"Telegram progress reply unavailable ({exc})", flush=True)
            return future.result()


def handle_requests(bot, analyse, limit=3):
    processed = 0
    for update in bot.updates():
        query = bot.query(update)
        if query is not None:
            bot.reply(update, answer(bot, update, query, analyse))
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
    answered = 0
    while True:
        remaining = deadline - time.monotonic()
        if remaining <= 1:
            break
        try:
            updates = bot.updates(timeout=int(min(LONG_POLL_SECONDS, remaining)))
        except TelegramError as exc:
            print(f"Telegram poll unavailable ({exc})", flush=True)
            time.sleep(min(5.0, max(0.0, deadline - time.monotonic())))
            continue
        for update in updates:
            query = bot.query(update)
            if query is not None:
                bot.reply(update, answer(bot, update, query, analyse))
                answered += 1
            bot.acknowledge(update)
    print(f"Telegram stock replies (serve): {answered}", flush=True)
    return answered


def analyse_with_deadline(query):
    # Isolate network calls so a stalled data provider cannot keep the Telegram queue busy.
    # The worker reads the request over stdin and emits only the finished report.
    env = {key: value for key, value in os.environ.items()
           if key not in {"TELEGRAM_BOT_TOKEN", "TELEGRAM_CHAT_ID"}}
    result = subprocess.run([sys.executable, "-m", "telegram_symbol_analysis"],
                            input=query, encoding="utf-8", env=env,
                            stdout=subprocess.PIPE, timeout=ANALYSIS_TIMEOUT, check=True)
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
