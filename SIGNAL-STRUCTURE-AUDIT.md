# 2026-12-17 · 매수신호 경로 검수 (1차)

기준선: `4d7f9bc`, 실제 전체 스캔 [50043412243](https://github.com/hsmun577-max/dual-market-scanner/actions/runs/50043412243).
전체 조회 16,494 → 국내 심층 31 / 미국 심층 45 → 장전 조건부 1 / 1. 전체 일봉 스캔은 실시간 신호를 확정하는 작업이 아니다. 국내 심층 31개 중 전일 거래량 문턱 13개, 실제 조건부 1개. 같은 시각의 미국 일봉은 12월 16일 기준이다.

| 검사 지점 | 기존 경로 | 이 변경 |
|---|---|---|
| 일봉 후보 선정 | `economic_graph.select_analysis_candidates`: 유동성·지표 존재 검사, 우선 연구 좌석, 기본 상한 48/시장. `candidate_selection.candidate_rejection_reason`는 추세·상대강도·과열·거래량을 순차 적용 | 선별·심층 미선정·실시간 미판정을 결과물에 분리 기록. 후보를 재배정하거나 위험 기준을 낮추지는 않음 |
| 장전 조건 | 기본 전일 1.2배, 추세·시장 라우팅과 점수. 일부 독립 후보는 별도 좌석을 갖지만 조건부·모의에 머묾 | 기존 라이브 기준 유지. 이번 변경으로 모든 전략을 독립 실전화했다는 뜻이 아님 |
| 장중 거래량 | `kis_intraday`: 일반 돌파·첫 눌림·저항 유지 2.0, 적격 호재 기본 1.6, 연속 상승·급등 후 재돌파 별도 2.0. 하락장 관찰용 일봉 2.0은 매수 문턱과 다름 | 새 실험 범위 유지. 실제 같은 세션·같은 시간대 거래량과 돌파의 단일 변수 비교를 저장 |
| 호재→기술 충돌 | 기술 진입 신호가 있어도 호재 진입 규칙이 실패하면 둘 다 종료하는 경로 | 해당 사례에서 일반 기술 진입 규칙을 별도 모의 평가. 일반 거래량 2.0, 최신 호가, 손절·손익비, 시장·위험 판정 유지. 발송·보유에 반영하지 않음 |
| 0건과 발송 | 판정·집계·전송 기록이 분산 | 판정 기록에 시세 미확인·전략 충돌·판정 누락을 분리. 접수·부분 접수·발송 전 차단·접수 미확인은 별도 |
| KRX 예약 지연 | 늦게 시작해 수집 단계가 건너뛰어진 실행도 재수집을 막음 | GitHub 첫 예약 실행이 늦어 수집 없이 끝난 것을 확인한 경우만, KRX 오전 리더/오후 복구 허용. 기존 거래시간 마감, 중복 실행 차단, 새 호가 검증 적용. GitHub 자체 지연은 해결하지 못함 |

재현: 09:25·10:30 국내 실시간 기록 모두 초반 고점 돌파 표식 0. 두 회차에서 거래량 기준만 바꿔도 돌파 조건 동시 충족은 0. 시장 전체 또는 다른 진입 전략의 0건을 의미하지 않는다.

검증 한계: 과거 2년의 당시 거래대상·공시 및 재무 공개 시점·동시간대 거래량과 호가·체결 대용 가격 자료가 없어 생존편향 없는 워크포워드와 비용 차감 수익률을 산출하지 않음. 남은 연구: 전략별 가격 진입 시점, 관찰 재판정 주기·순환 커버리지, 강세·실패 사례의 매칭 비교, 당일 급등 미포착에 대한 시점 정합성, 자동 예약 및 Telegram 실운영 검증.

### Overnight issuer evidence

The overnight lane keeps publisher-timed feed articles separately from the legacy issuer
promotion list, where date-only DART entries retain their existing priority. A same-day
DART date or retrieval time does not prove publication after the market closed. At most
one qualifying public article per seeded issuer (four per market) is fetched through its
publisher domain, without inserting it into shared scoring. The existing quantitative
catalyst criterion remains; this does not broaden English headline classification. A
successful check creates a next-session observation, not a buy. The domestic watch handoff
then requires a fresh regular-session decision. Liquidity, risk, order-book and entry
criteria remain unchanged. The archived Dec 17 report retained no publisher-timed articles
and cannot reproduce whether the old deduplication dropped any. The after-close audit
records seeds, body-read outcomes and confirmed observations on subsequent runs.

### US EDGAR backup

When the overnight news feed is unavailable or supplies no matching shortlist, the
daily run probes SEC submissions for up to 12 dynamically turnover-ranked, liquid
US issuers. It can resolve an issuer from a previous official SEC link or the SEC
ticker directory, and verifies returned CIK and ticker membership. It logs successes,
resolution failures, request limits and observed filings. Official acceptance and local
retrieval timestamps are separate. The capped SEC review block can flag adverse item
codes, but the form alone cannot establish a positive catalyst, produce a buy, or widen
the live buy roster. The provider's coverage is never treated as complete; if access is
denied or rate limited the backup stops rather than routing around the restriction.

### Preopen alert coverage and SEC statement fallback

The scheduled brief separates actual preopen plans, simulated rebounds, and named
observations. An optional section without evidence is omitted. Previous-session
themes are dated and never presented as current. When no useful content and no
completed decision are available, the sender records `no_verified_content` and
does not call Telegram. Retained diagnostics still identify the blocking stage.
An existing tracked exit is not suppressed by a missing entry input.

The official SEC statement fallback selects the most recent matching quarterly
revenue and operating income, rather than the first revenue concept with any
history. When a US 10-K only gives the full year, Q4 can be derived from that
annual total minus a filed 10-Q nine-month total for the same fiscal year: both
concepts must agree on both accession numbers. This does not reconstruct a
missing release timestamp, supply an unrelated company's results, or widen any
price, liquidity, or execution condition.

### Same-session overnight watch continuity

A new preopen pass used to discard independently confirmed overnight watch rows
before updating the publisher feed. A transient feed failure could therefore
remove an already-confirmed observation, including from the KRX recheck handoff.
The preopen pass now preserves eligible rows from its existing full-scan artifact
only for the identical completed/target session pair and approved source. The
original publication and verification times stay unchanged. Fresh attestations
take priority, and subsequent adverse evidence removes the watch. The bounded
observation-only capacity remains four per market. A carried row never provides
an entry price, a quote, or permission to trade.

### SEC fiscal-period verification

The official submission response separates SEC acceptance time from fiscal
report end (`reportDate`). Preserve the latest known periodic report for up to
185 days even when unrelated recent filings fill the compact list. An exact
period takes precedence over the filing-delay heuristic: a delayed filing for
the same period does not by itself imply a missing quarter. If the official
period is ahead of the public quote provider's otherwise current-looking
statement, recheck the SEC XBRL record once through the existing provider path.
Only an adequately recent matching period replaces the older values; mixed
quarter growth/EPS fields are cleared. Validate the issuer identifier and
ticker before using the direct submissions response. These changes do not
loosen any volume, execution price, or risk condition.

### SEC shared issuer lookup

US financial rechecks no longer download the same SEC ticker directory for each
parallel candidate. The verified issuer ID from an already validated SEC
submission skips that lookup. Otherwise the financial workers share a bounded
in-process directory cache; conflicting ticker mappings remain unresolved.
Company-facts documents must match the expected issuer ID. HTTP 403/429,
including Retry-After, cool down new requests in the SEC financial reader
rather than multiplying failing requests across candidates. This does not
change whether missing financial evidence is required for the decision.

### US decision-window REST priority

The post-cutoff KIS repair shares four workers and a nine-second deadline. The
repair no longer schedules a still-valid early-ranked book ahead of a genuinely
missing lower-ranked chart just because the book might age out by the deadline.
It serves present gaps first, then checks the running stream again and services
essential failures before optional book refreshes. Each input still needs actual
provider timestamps, the correct session and venue, and the unchanged freshness
limit. A gap that never received a REST worker is recorded as
`budget_not_started`, distinct from an attempted provider failure or an in-flight
deadline. No trade window or entry threshold is widened.
