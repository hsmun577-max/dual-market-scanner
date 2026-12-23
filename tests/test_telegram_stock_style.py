from telegram_text import split_telegram_text, telegram_stock_payload


def names(payload):
    raw = payload["text"].encode("utf-16-le")
    return [raw[2*e["offset"]:2*(e["offset"]+e["length"])].decode("utf-16-le")
            for e in payload.get("entities", [])]


def test_stock_name_only_without_parsing_provider_text_as_markup():
    body = ("📈 테마 / <태그>&\n"
            "• 📌 [오늘 계획·신호] 리 오토 (ADR) (LI) · 매수 조건\n"
            "  진입 20달러 < 21달러\n"
            "• 삼성전기 (009150)\n"
            "  관찰 이유: 초반 고점 미돌파\n"
            "• BRK.B\n"
            "• 엔터 · 비중 +9% · 거래량 동반: 하이브, JYP Ent., 에스엠 / 다른 업종 둔화\n"
            "• 미디어 · 비중 +9% · 거래량 동반: 종목명 미기록")
    payload = telegram_stock_payload("chat", body)
    assert payload["text"] == body
    assert "parse_mode" not in payload
    assert names(payload) == ["리 오토 (ADR)", "삼성전기", "BRK.B", "하이브", "JYP Ent.", "에스엠"]


def test_offsets_recomputed_for_each_message_part():
    body = "📌 제목\n" + "x"*80 + "\n\n• 현대차 (005380)\n  관찰 이유: 확인"
    chunks = split_telegram_text(body, limit=50)
    assert names(telegram_stock_payload("chat", chunks[-1])) == ["현대차"]
    assert "entities" not in telegram_stock_payload("chat", chunks[0])


def test_preopen_send_includes_stock_entities(monkeypatch):
    from unittest.mock import Mock

    import scanner

    monkeypatch.setenv("TELEGRAM_BOT_TOKEN", "token")
    monkeypatch.setenv("TELEGRAM_CHAT_ID", "chat")
    monkeypatch.setattr(scanner, "delivery_status", lambda *a: (True, "test"))
    monkeypatch.setattr(scanner, "brief_preopen_message",
                        lambda *a: "⑤ 관찰 대상\n• 현대차 (005380)\n  관찰 이유: 진입 확인 전")
    monkeypatch.setattr(scanner, "brief_preopen_plans", lambda *a: [])
    post = Mock(return_value=Mock(status_code=200, json=lambda: {"ok": True}))
    monkeypatch.setattr(scanner.requests, "post", post)
    assert scanner.send_telegram_summary({}, brief=True)["sent"]
    assert names(post.call_args.kwargs["json"]) == ["현대차"]


def test_brief_exit_acknowledges_only_complete_rows_in_accepted_parts(monkeypatch):
    from unittest.mock import Mock
    import pytest
    import exit_watch
    import scanner
    from telegram_holdings import SIGNAL_ASSUMPTION

    monkeypatch.setenv("TELEGRAM_BOT_TOKEN", "token")
    monkeypatch.setenv("TELEGRAM_CHAT_ID", "chat")
    monkeypatch.setattr(scanner, "delivery_status", lambda *a: (True, "test"))
    base = dict(market="US", entry_session="2026-12-23", status="exited",
                exit_at="2026-12-24T13:00:00-05:00", exit_reason="stop_loss", exit_price=97.0,
                entry_assumption=SIGNAL_ASSUMPTION)
    visible = dict(base, symbol="AAPL", name="Apple")
    next_part = dict(base, symbol="MSFT", name="Microsoft")
    hidden = dict(base, symbol="TSLA", name="Tesla", entry_assumption="plan_limit_not_confirmed_fill")
    provisional = dict(base, symbol="AMZN", name="Amazon", provisional=True)
    report = {"exit_watch_evaluated": [visible, next_part, hidden, provisional]}
    rendering = scanner.brief_preopen_message(report, "US")
    assert "Apple" in rendering and "Microsoft" in rendering
    assert "Tesla" not in rendering and "Amazon" not in rendering
    # A signal from the current market date carries a pin/label before its name.
    # Split at the complete rendered title, retaining the delivery acknowledgement assertions.
    title = next(line for line in rendering.splitlines()
                 if line.startswith("• ") and "Microsoft (MSFT)" in line)
    first, second = rendering.split(title, 1)
    next_title, next_detail = (title+second).split("\n", 1)
    monkeypatch.setattr(scanner, "split_telegram_text", lambda msg: [first.rstrip()+"\n"+next_title, next_detail])
    post = Mock(side_effect=[Mock(status_code=200, json=lambda: {"ok": True}), Mock(status_code=500)])
    monkeypatch.setattr(scanner.requests, "post", post)
    with pytest.raises(scanner.TelegramDeliveryError) as err:
        scanner.send_telegram_summary(report, brief=True)
    assert err.value.delivery["parts_sent"] == 1
    assert err.value.delivery["accepted_exit_keys"] == [exit_watch.position_key(visible)]

    post.side_effect = [Mock(status_code=200, json=lambda: {"ok": True})] * 2
    result = scanner.send_telegram_summary(report, brief=True)
    assert result["accepted_exit_keys"] == [exit_watch.position_key(visible), exit_watch.position_key(next_part)]
