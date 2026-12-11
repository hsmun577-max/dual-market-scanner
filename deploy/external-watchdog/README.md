# 외부 스캐너 시작 백업
GitHub의 예약 실행과 별개로, 계속 켜져 있는 Linux/Docker 호스트가 5분마다 검사합니다.
거래소 휴장일과 기존 마감 시각을 지키며, 정상 실행이 없을 때만 기존 자동 복구 경로를 요청합니다.
스캔·매수 판단·텔레그램 코드는 그대로입니다. GitHub의 예약 장애는 우회하지만 Actions 실행기 또는 GitHub API 자체 장애는 우회하지 못합니다.

## 설치와 확인
1. 이 저장소에만 연결된 만료일 있는 fine-grained GitHub 토큰을 발급합니다. 저장소 권한은 Actions: Read and write, 필수 Metadata: Read만 부여합니다. 한국투자증권과 텔레그램 토큰은 옮기지 않습니다. [필요 권한](https://docs.github.com/en/rest/actions/workflows#create-a-workflow-dispatch-event)
2. 이 저장소 루트에서 아래 명령을 실행합니다. 토큰을 Git, 채팅, 명령줄에 붙여넣지 않습니다.

```bash
docker build -f deploy/external-watchdog/Dockerfile -t scanner-watchdog .
docker volume create scanner-watchdog-state
# 보호된 비밀 파일을 호스트에 준비한 뒤 사용합니다.
# 컨테이너 UID 10001이 이 파일을 읽을 수 있어야 합니다.
secret=/absolute/path/to/protected/github-token
docker run --rm --mount "type=bind,src=$secret,dst=/run/secrets/github-token,readonly" \
  -e GH_TOKEN_FILE=/run/secrets/github-token scanner-watchdog --verify
```

`--verify`는 Actions 읽기 권한만 확인합니다. 쓰기 권한 확인은 토큰 설정을 확인하고, 거래일에 실제 복구가 필요한 경우 GitHub 실행 기록을 확인합니다.
3. 검증한 뒤 저장소 Settings → Secrets and variables → Actions → Variables에
`SCANNER_EXTERNAL_WATCHDOG=true`를 설정합니다. 이때 GitHub 내장 감시는 읽기만 하고, 기존 장별 예약 자체는 그대로 실행됩니다.
4. 외부 백업은 한 서버에서만 다음과 같이 시작합니다.

```bash
docker run -d --name scanner-watchdog --restart unless-stopped \
  --mount "type=bind,src=$secret,dst=/run/secrets/github-token,readonly" \
  -e GH_TOKEN_FILE=/run/secrets/github-token \
  --mount source=scanner-watchdog-state,target=/state \
  --log-opt max-size=10m --log-opt max-file=3 \
  scanner-watchdog --live --loop
docker logs --tail 5 scanner-watchdog
```

`--live`를 빼면 실행을 요청하지 않습니다. 요청 전에 영구 볼륨에 시도 기록을 남겨 재시작 · API 시간 초과 후에도 같은 창에 두 번 요청하지 않습니다.
`accepted`는 API 요청 접수일 뿐이며, 실행 제목의 `[recovery]`, 수집/판정 결과, Telegram 접수를 각각 확인합니다.
`healthy:false`는 토큰·네트워크·상태 파일을 확인해야 합니다. 만료 전에 토큰을 교체합니다.
중지할 때는 컨테이너를 먼저 멈춘 후 저장소 변수도 제거해 원래 내장 감시를 복원합니다.
