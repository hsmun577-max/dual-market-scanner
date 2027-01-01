"""Prepare analysis ahead of an exchange opening and deliver only in its window."""
import argparse
from datetime import datetime,timedelta,timezone
import json
import os
from pathlib import Path
from queue import Queue, Empty
from threading import Thread
import time
from zoneinfo import ZoneInfo
from delivery_policy import plan,delivery_status
from json_utils import dump


def attach_exit_watch(report, market, artifact_market=None):
    """직전 세션 계획의 매도 감시 줄을 보고서에 붙인다.

    계획이 나간 뒤 다음 세션들의 +6% · 트레일링 · 손절 · 5거래일 만기를 보는 자리다
    (`exit_watch`). 이 실행은 계좌를 읽지 않으므로 블록이 '체결 미확인 · 계획 진입가 가정'을
    밝힌다. 직전 계획은 그 실행의 산출물(`preopen-analysis.json`)에서 읽고, 받지 못하거나
    시세가 없으면 이 블록만 빠지고 알림은 그대로 나간다.
    """
    try:
        import exit_watch
        prior=exit_watch.previous_analysis(artifact_market or market,limit=6)
        prior=exit_watch.import_intraday_watch(prior,artifact_market or market)
        lines,rows=exit_watch.watch(prior,market) if prior else ([],[])
        if lines:
            report['exit_watch_lines']=lines
        report['exit_watch_state']=exit_watch.exit_state(prior,market,rows)
        report['exit_watch_evaluated']=rows
        report['exit_watch_reference_loaded']=bool(prior)
        print('EXIT_WATCH='+json.dumps(dict(lines=len(lines),positions=len(rows)),
                                      ensure_ascii=False),flush=True)
        return lines
    except Exception as exc:
        print('Exit watch unavailable: '+type(exc).__name__,flush=True)
        return []


def record_scorecard(report, market, delivery, now=None):
    """발송 성공 뒤 로컬 성적표 산출물(`scorecard-YYYY-MM-DD-<MARKET>.json`)만 남긴다.

    실패는 print만 하고 None을 돌려준다 — 이미 확인된 발송 성공 상태를 망가뜨리지 않는다.
    원격 브랜치 push는 여기서 하지 않는다(`pick_scorecard.SCORECARD_PUSH_DATA_BRANCH` opt-in).
    """
    if not isinstance(delivery,dict) or not delivery.get('sent'):
        return None
    try:
        import pick_scorecard
        captured=pick_scorecard.capture_local(report,market,now or datetime.now(timezone.utc))
        print('SCORECARD='+json.dumps(captured,ensure_ascii=False),flush=True)
        return captured
    except Exception as exc:
        print('Scorecard capture unavailable: '+type(exc).__name__,flush=True)
        return None


def skip_delivery(market, now, reason, window=None):
    snapshot = dict(window or {"market": market})
    snapshot.update(checked_at=now.isoformat(), sent=False, parts_sent=0,
                    suppressed_by_gate=True, reason=reason)
    dump("preopen-delivery.json", snapshot)
    print("PREOPEN_SKIPPED=" + reason, flush=True)


def delivered_earlier(market, target, now, get=None):
    """Id of a successful run for this market's window that ended before ``now``, else None.

    GitHub often starts the scheduled runs hours late; the watchdog's recovery run then
    delivers on time and the late scheduled run can only refuse a stale resend. That refusal
    is not a failure when the delivery already happened. Any API problem keeps the failure.
    """
    import requests
    repo, token = os.getenv("GITHUB_REPOSITORY"), os.getenv("GH_TOKEN")
    if not repo or not token:
        return None
    # The plan's times carry the venue's offset (+09:00); GitHub's filter reads UTC.
    since = (target - timedelta(hours=6)).astimezone(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")
    try:
        response = (get or requests.get)(
            f"https://api.github.com/repos/{repo}/actions/workflows/preopen-delivery.yml/runs",
            params={"branch": "main", "status": "success", "created": f">={since}", "per_page": 50},
            headers={"Authorization": f"Bearer {token}", "Accept": "application/vnd.github+json"},
            timeout=15)
        response.raise_for_status()
        runs = response.json().get("workflow_runs") or []
    except Exception:
        return None
    title = f"Preopening analysis Telegram {market}"
    for run in runs:
        name = (run.get("display_title") or "").strip()
        if name in (title, title + " [recovery]") and run.get("conclusion") == "success":
            try:
                updated = datetime.fromisoformat(run["updated_at"].replace("Z", "+00:00"))
            except (KeyError, ValueError):
                continue
            if updated <= now and updated >= target - timedelta(hours=6):
                return run.get("id")
    return None


def wait_until(target, *, clock=lambda: datetime.now(timezone.utc), sleep=time.sleep):
    while (left := (target-clock()).total_seconds()) > 0:
        sleep(min(20,left))


def prepare_optional(tasks, freeze, *, clock=lambda: datetime.now(timezone.utc), sleep=time.sleep):
    """Collect what finished before freeze; an enrichment cannot hold the delivery clock."""
    inbox = Queue()

    def worker(key, fn, start):
        wait_until(start, clock=clock, sleep=sleep)
        if clock() >= freeze:
            return
        try:
            value, state = fn(), "ready"
        except Exception as exc:
            value, state = None, type(exc).__name__
        inbox.put((key, clock(), value, state))

    for key,(start,fn) in tasks.items():
        if start < freeze and clock() < freeze:
            Thread(target=worker,args=(key,fn,start),daemon=True,name="preopen-"+key).start()
    wait_until(freeze,clock=clock,sleep=sleep)
    checks = {key:"not_ready_before_deadline" for key in tasks}
    prepared = {}
    while True:
        try:
            key, received, value, state = inbox.get_nowait()
        except Empty:
            break
        if received <= freeze:
            checks[key] = state
            if state == "ready":
                prepared[key] = value
    return prepared, checks


def matching_opening_snapshot(snapshot, target, previous_session):
    from kr_opening_context import timestamp
    from kr_premarket import session_of
    checked = timestamp((snapshot or {}).get("checked_at"))
    return bool(checked and timedelta(0) < target-checked <= timedelta(minutes=8)
                and session_of(checked) == "nxt_premarket"
                and snapshot.get("previous_session") == previous_session
                and int(snapshot.get("covered") or 0) > 0)


def main():
    parser=argparse.ArgumentParser()
    parser.add_argument('market',choices=['NXT','KRX','US_PRE','US'])
    args=parser.parse_args(); now=datetime.now(timezone.utc)
    window=plan(args.market,now)
    if not window:
        skip_delivery(args.market, now, 'closed_or_unsupported_session'); return
    deadline=datetime.fromisoformat(window['expires_at']); target=datetime.fromisoformat(window['target_at'])
    print('PREOPEN_PLAN='+json.dumps(window),flush=True)
    # A scheduled fallback that begins after the target only audits. The earlier
    # run, if it sent, held the shared workflow lock through the target.
    scheduled = os.getenv('GITHUB_EVENT_NAME') == 'schedule' or os.getenv('SCANNER_AUTO_RECOVERY') == 'true'
    if now>=deadline or (scheduled and now>=target):
        skip_delivery(args.market, now, 'missed_delivery_window', window)
        earlier = delivered_earlier(args.market, target, now)
        if earlier:
            print(f"::notice::{args.market} preopen analysis was already delivered by run {earlier}; "
                  "this late scheduled run has nothing to resend.", flush=True)
            return
        raise SystemExit('Preopen delivery window missed; no stale resend')
    prepare_at=target-timedelta(minutes=30)
    while datetime.now(timezone.utc)<prepare_at:
        time.sleep(min(30,max(0,(prepare_at-datetime.now(timezone.utc)).total_seconds())))
    from profile_universe import restore_index
    restore_index()
    source=Path('opening-scan/latest.json')
    if not source.is_file():
        skip_delivery(args.market, datetime.now(timezone.utc), 'full_scan_input_unavailable', window)
        raise RuntimeError('No completed full scan available for preopen analysis')
    report=json.loads(source.read_text(encoding='utf-8-sig'))
    market='US' if args.market.startswith('US') else 'KR'
    report['results']=[row for row in report['results'] if row['market']==market]
    import scanner
    local=datetime.now(ZoneInfo('America/New_York' if market=='US' else 'Asia/Seoul'))
    report['sectors']=scanner.sector_flow_snapshot(market,local)
    # 직전 전 종목 스캔이 계산해 둔 미국 세부 테마(간밤 미국장)는 아래에서 자기 시장 것만
    # 다시 만들기 전에 붙잡아 둔다. 국내 장전 블록의 '미국 연동' 맥락이 이 값이다.
    overnight_us_themes=[row for row in report.get('theme_sectors') or []
                         if isinstance(row,dict) and str(row.get('market') or '').upper().startswith('US')]
    try:
        from theme_sectors import outside_basket_quotes, theme_sector_snapshot
        # 장전은 전날 마감 기준이다(2026-11-26 지시). 당일 장중 봉은 읽지 않는다.
        # 직전 전 종목 스캔이 남긴 바스켓 밖 거래대금 상위 지표를 동적 이슈 클러스터 후보로 넘긴다.
        from thematic_evidence import valid
        business_links = valid((report.get('business_theme_links') or {}).get('verified'), local)
        report['theme_sectors']=[theme_sector_snapshot(
            market,local,mode='previous',
            extra_quotes=outside_basket_quotes(report['results'],market,business_links=business_links),
            business_links=business_links)]
    except Exception as exc:  # 테마 집계 실패가 장전 알림 자체를 막지 않는다
        print('Theme sectors unavailable: '+type(exc).__name__,flush=True)
    # The full report also contains old selected names. They are not today's
    # evaluated names unless the current selection actually researches them.
    from issuer_consensus import archived_us_consensus
    prior_us_consensus = archived_us_consensus([report], datetime.now(timezone.utc))
    for row in report["results"]:
        for field in ("company_analysis", "company_analysis_at", "company_forecast",
                      "preopen_signal", "advance_signal", "preopen_decision"):
            row.pop(field, None)
    scanner.prepare_selected_analysis(report, prior_us_consensus=prior_us_consensus)
    # 지수만 다시 읽는다. 스캔이 15:40에 돌아 지수 봉이 아직 없었으면(2026-11-30: 지수 11-26,
    # 종목 11-27) 장전 판정이 하루 전 국면으로 나간다. 분석 대상의 지표는 회사 분석 단계가 다시
    # 계산하므로, 그 뒤에 손다. 실패해도 스캔 값을 그대로 쓴다.
    try:
        refresh=scanner.refresh_market_index(report,market)
        print('MARKET_INDEX_REFRESH='+json.dumps(refresh,ensure_ascii=False),flush=True)
    except Exception as exc:
        print('Market index refresh unavailable: '+type(exc).__name__,flush=True)
    import exchange_calendars
    from preopen_signals import evaluate_preopen
    cal=exchange_calendars.get_calendar('XNYS' if market=='US' else 'XKRX')
    previous_session=cal.previous_session(window['session_date']).strftime('%Y-%m-%d')
    import bearish_watch
    bearish_watch.attach(report, previous_session if market == "US" else None)
    report['preopen_session']=window['session_date']
    evaluate_preopen(report,previous_session,datetime.now(timezone.utc))
    print('PREOPEN_BUY_EVALUATION='+json.dumps(report['buy_evaluation'],ensure_ascii=False),flush=True)
    # Optional network checks finish before the send, never inside its two-minute window.
    import asset_regime
    context = asset_regime.headlines_from_report(report)
    previous_regime = report.get('asset_regime')
    def collect_market():
        previous = previous_regime if previous_regime is not None else asset_regime.load_previous()
        return asset_regime.assess(previous=previous, context=context)

    def collect_exits():
        extra = {}
        attach_exit_watch(extra,market,args.market)
        return extra

    now = datetime.now(timezone.utc)
    tasks = {'asset_regime': (now, collect_market), 'exit_watch': (now, collect_exits)}
    def collect_premarket():
        # The watch adds context only. Its provider lookup may exceed the send deadline.
        copy = dict(report)
        if market == 'US':
            from premarket_signals import attach
            return attach(copy,datetime.now(timezone.utc))
        from kr_premarket import attach
        return attach(copy,datetime.now(timezone.utc),us_rows=overnight_us_themes)

    tasks['premarket_watch'] = (now, collect_premarket)
    if market == 'KR':
        def collect_industry():
            from industry_flow import snapshot,format_report
            data = snapshot(previous_session.replace('-',''))
            return format_report(data).split('\n') if data.get('rows') else []
        tasks['industry'] = (now, collect_industry)
    if args.market == 'KRX':
        from kr_opening_context import collect
        tasks['nxt_peers'] = (max(now,target-timedelta(minutes=6)),
                             lambda: collect(report,previous_session,datetime.now(timezone.utc)))
    prepared, checks = prepare_optional(tasks,target-timedelta(seconds=12))
    if prepared.get('asset_regime'):
        report['asset_regime'] = prepared['asset_regime']
    if prepared.get('exit_watch'):
        report.update(prepared['exit_watch'])
    if prepared.get('premarket_watch'):
        report['premarket_watch' if market == 'US' else 'kr_premarket_watch'] = prepared['premarket_watch']
    if prepared.get('industry'):
        report['sector_header_override'] = prepared['industry']
    if matching_opening_snapshot(prepared.get('nxt_peers'),target,previous_session):
        report['kr_opening_context'] = prepared['nxt_peers']
    report['preopen_input_checks'] = checks
    # No price/provider network calls on the send path after this reevaluation.
    if datetime.now(timezone.utc) < deadline:
        evaluate_preopen(report,previous_session,datetime.now(timezone.utc))
    wait_until(target)
    allowed,reason=delivery_status(args.market,datetime.now(timezone.utc))
    os.environ['DELIVERY_MARKET']=args.market
    if args.market == "KRX":
        from kr_watch_handoff import compact
        report["kr_watch_handoff"] = compact(report, window["session_date"], previous_session,
                                             datetime.now(timezone.utc))
    delivery=dict(sent=False,parts_sent=0,suppressed_by_gate=not allowed,reason=reason)
    if allowed:
        try:
            delivery=scanner.send_telegram_summary(report,brief=True)
        except RuntimeError as exc:
            delivery.update(getattr(exc,'delivery',{}))
            delivery.update(reason='telegram_acceptance_unconfirmed',error_type=type(exc).__name__)
        if delivery.get('sent'):
            state=report.setdefault('exit_watch_state',dict(positions=[],sent_exits={}))
            state['plan_delivered']=bool(delivery.get('shown_plan_symbols'))
            if 'shown_plan_symbols' in delivery:
                state['shown_plan_symbols']=delivery['shown_plan_symbols']
        if delivery.get('accepted_exit_keys'):
            import exit_watch
            state=report.setdefault('exit_watch_state',dict(positions=[],sent_exits={}))
            accepted=set(delivery['accepted_exit_keys'])
            exit_watch.confirm_exit_notices(state, [row for row in report.get('exit_watch_evaluated') or []
                                                    if exit_watch.position_key(row) in accepted])
    if args.market == "KRX":
        dump("kr-watch-handoff.json", report["kr_watch_handoff"])
    # Persist state after Telegram acknowledgement, not just before the send attempt.
    dump('preopen-analysis.json',report,indent=None)
    # 사후 성적표용 픽 기록(로컬 산출물만). 실패해도 발송 성공 상태는 그대로 둔다.
    record_scorecard(report,market,delivery)
    result=dict(**window,checked_at=datetime.now(timezone.utc).isoformat(),
                sent=bool(delivery.get('sent')),parts_sent=delivery.get('parts_sent',0),
                suppressed_by_gate=bool(delivery.get('suppressed_by_gate')),
                reason=delivery.get('reason') or reason,
                preopen_input_checks=checks,
                premarket_signals=len((report.get('premarket_watch') or {}).get('items') or []),
                kr_premarket_signals=len((report.get('kr_premarket_watch') or {}).get('items') or []),
                urgent_issues=sum(len(rows) for rows in (report.get('urgent_issues') or {}).values()))
    dump('preopen-delivery.json',result)
    print('PREOPEN_DELIVERY='+json.dumps(result,ensure_ascii=False),flush=True)
    if prepared.get('asset_regime'):
        try:
            asset_regime.save_state(prepared['asset_regime'])
        except (OSError,ValueError,TypeError):
            print('Asset regime state not saved',flush=True)
    if not result['sent'] and result['reason'] in {'missed_delivery_window', 'configuration_not_set'}:
        raise SystemExit('Preopen delivery not sent: ' + result['reason'])
    if result['reason'] == 'telegram_acceptance_unconfirmed':
        raise SystemExit('Telegram acceptance unconfirmed; no automatic resend')


if __name__=='__main__': main()
