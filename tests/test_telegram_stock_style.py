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
