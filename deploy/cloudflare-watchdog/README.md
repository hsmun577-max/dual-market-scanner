# 무료 클라우드 스캔 시작 백업

Cloudflare Workers Free의 예약 한 개와 D1 데이터베이스 한 개를 사용한다. PC를 켜 둘 필요가 없다.
봇 주문, 증권 계정, 텔레그램 설정은 변경하지 않는다. GitHub의 예약 누락만 별도 시계로 복구하며 GitHub API/실행기 자체 장애는 해결하지 못한다.

## 설치 및 안전 검증
1. Cloudflare Free 계정에서 실제 비용/한도를 확인한다. 이 코드는 공개 웹 주소나 요청 핸들러를 생성하지 않는다.
2. 저장소 루트에서 `python -m pip install 'exchange-calendars>=4.8,<5'` 및 `python deploy/cloudflare-watchdog/build_calendar.py`를 실행한다. 최신 거래소 달력으로 변경 사항을 반영하고, 생성된 120일 달력이 만료되기 전에 갱신·재배포한다. 만료 후는 오류를 기록하고 복구 요청하지 않는다.
3. `deploy/cloudflare-watchdog`에서 `wrangler d1 create scanner-watchdog`로 ID를 확인한다. `wrangler.toml.example`을 `wrangler.toml`로 복사하고 본인 DB ID만 입력한다. `wrangler d1 execute scanner-watchdog --remote --file schema.sql`로 테이블을 만든다. `wrangler deploy`를 실행하고 `wrangler secret put GH_TOKEN`으로 이 GitHub 저장소에만 Actions 쓰기 권한을 갖는 만료일 있는 토큰을 직접 등록한다. 토큰은 채팅이나 GitHub 코드에 보내지 않는다.
4. 기본값 `MODE="audit"`에서 5분 예약 전파와 실제 무료 환경의 로그를 확인한다. 거래시간에 조회를 수행하는지, CPU 제한 오류가 없는지도 확인한다. 스케줄 전파는 최대 15분 걸릴 수 있다.
5. 쓰기 권한 안전 점검: GitHub main의 `scanner-watchdog.yml`가 수동 요청일 때 반드시 `--dry-run`인지 확인한 후에만 `MODE="probe"`로 배포한다. 한 번만 그 점검용 작업을 요청한다. GitHub 실행 ID와 완료 로그를 확인한다. 이 점검은 시장 수집이나 텔레그램 발송을 시작하지 않는다.
6. 두 검증이 통과하면 회복 시간대 밖에서 GitHub 저장소 Actions 변수 `SCANNER_EXTERNAL_WATCHDOG=true`를 넣어서 기존 감시를 읽기 모드로 전환하고, Worker를 `MODE="live"`로 배포한다. 기존 정규 예약은 그대로다. 거래일에 실제 실행, KIS 수집·판정, Telegram 접수를 각각 확인한다.
7. 되돌릴 때는 Worker를 `audit`로 배포하고 예약 전파 후 읽기 모드를 확인한 뒤 GitHub 변수를 제거한다. D1은 같은 세션 중 삭제하지 않는다.

로컬 검증: `python deploy/cloudflare-watchdog/build_calendar.py --start 2026-12-13 && node --test deploy/cloudflare-watchdog/core.test.mjs`.
