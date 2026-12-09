# Telegram 분석 응답의 상시 실행

Actions의 예약 실행은 정시성을 보장하지 않습니다. 공개 저장소의 표준 러너는 최대
120분 동안 요청을 기다립니다(비공개 포크는 비용 보호를 위해 10분). 예약이 지연되면
공백이 생길 수 있습니다. 아래 상시 실행 서비스는 서버에 자동 설치되지 않습니다.

24시간 응답에는 계속 켜져 있는 Linux 호스트가 필요합니다. 동일 봇의 getUpdates를 두 곳에서
동시에 실행하지 마십시오. 기존 봇/채팅을 그대로 사용하며 새 봇 토큰을 만들 필요가 없습니다.

설치할 환경:

- 전용 `scanner` 사용자와 `/opt/dual-market-scanner` 체크아웃
- 위 디렉터리의 `.venv`에 `requirements.txt` 설치
- `/etc/dual-market-scanner.env`: 기존 TELEGRAM_BOT_TOKEN, TELEGRAM_CHAT_ID,
  KIS_APP_KEY, KIS_APP_SECRET, DART_API_KEY. 파일은 해당 사용자만 읽을 수 있도록 제한
- 필요한 캐시/프로필은 체크아웃 내부 또는 서비스 사용자가 쓸 수 있는 경로 사용

전환 순서:

1. GitHub repository variable `TELEGRAM_REPLY_MODE`를 `service`로 설정합니다.
2. 실행 중인 Telegram reply Actions 작업이 끝난 것을 확인합니다.
3. `telegram-replies.service`를 `/etc/systemd/system/`에 설치합니다.
4. `sudo systemctl daemon-reload` 후 `sudo systemctl enable --now telegram-replies`를 실행합니다.
5. `journalctl -u telegram-replies`와 실제 종목 분석 응답으로 운영 상태를 확인합니다.

서비스는 하루 단위로 리스너를 재시작하며 오류 종료 시 5초 뒤 재시작합니다. 분석은 기존의
4분 제한을 유지합니다. 접수 메시지는 추가하지 않고 분석 결과만 답합니다. 자동 주문은 없습니다.

복귀 시 서비스를 먼저 중지한 뒤 `TELEGRAM_REPLY_MODE`를 `actions`로 바꿉니다.
토큰, 채팅 ID, 인증 파일을 Git에 커밋하지 마십시오.
