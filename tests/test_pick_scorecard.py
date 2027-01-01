import json
import os
import unittest
from datetime import datetime, timezone
from pathlib import Path
from tempfile import TemporaryDirectory
from unittest.mock import patch

import pick_scorecard
import preopen_delivery
from pick_scorecard import (build_picks, capture_local, coverage_bucket, evaluate_picks,
                            maybe_push_data_branch, save_scorecard, summarize_scorecard)
from preopen_signals import evaluate_preopen

AT = datetime(2026, 11, 19, 0, tzinfo=timezone.utc)
CAPTURED = '2026-11-19T00:00:00+00:00'


def make_row(symbol='352820.KS', name='하이브', score=70.0, *, market='KR',
             price=10000, volume_ratio=2.0, relative_strength=.05, return_5d=.03,
             average_turnover=20_000_000_000, data_date='2026-11-18', **extra):
    indicators = dict(price=price, volume=2_000_000, volume_ratio=volume_ratio,
                      average_turnover_20d=average_turnover, ma20=9900, ma60=9800,
                      return_5d=return_5d, return_20d=.10, relative_strength=relative_strength,
                      obv_rising=True, breakout=True, market_above_ma20=True,
                      data_date=data_date, prior_52w_high=price * 1.03)
    indicators.update(extra.pop('indicators', {}))
    forecast = dict(assessment_status='complete', generated_at=AT.isoformat(),
                    composite_score=score, base_price=10600, bull_price=11000,
                    missing_dimensions=[], data_coverage=.90, direction_score=.40,
                    components={'growth': .2, 'price_and_demand': .3},
                    instrument='operating_company', catalyst_context={'eligible': False})
    forecast.update(extra.pop('company_forecast', {}))
    row = dict(symbol=symbol, name=name, market=market,
               signal=dict(confirmed=False, score=0), indicators=indicators,
               company_analysis=dict(event_analysis=dict(economic_graph={}),
                                     domestic_industry_name='미디어·엔터'),
               company_forecast=forecast)
    row.update(extra)
    return row


def evaluated_report():
    report = dict(results=[
        make_row('352820.KS', '하이브', 70.0),
        make_row('000660.KS', 'SK하이닉스', 59.4, volume_ratio=.65),
    ], sectors=[], preopen_session='2026-11-19',
        theme_research_priority={'KR': [dict(symbol='352820.KS', theme='엔터')]})
    evaluate_preopen(report, '2026-11-18', AT)
    return report


def pick(symbol='AAA', *, close=100.0, as_of='2026-01-02', market='KR',
         asset_class='stock', coverage=.9, tracks=('discovery_top10',), tags=('breakout',),
         above=True, signal=None):
    return {
        'schema': 'pick_scorecard_v1',
        'pick_id': f'{market}:{symbol}:{as_of}',
        'captured_at': '2026-01-02T22:00:00+00:00',
        'as_of_session': as_of, 'market': market, 'symbol': symbol, 'name': symbol,
        'close': close, 'asset_class': asset_class, 'discovery_rank': 1,
        'composite_score': 60.0, 'direction_score': .2, 'data_coverage': coverage,
        'components': {}, 'missing_dimensions': [], 'tracks': list(tracks),
        'preopen_decision': 'conditional_buy' if signal else 'below_daily_volume_floor',
        'buy_blocked': not signal,
        'tags': list(tags), 'sector': '기술', 'theme': None,
        'market_regime': {'above_ma20': above, 'index_symbol': '^KS11'},
    }


def bars(entries):
    return [dict(date=day, close=close, high=high, low=low)
            for day, close, high, low in entries]


class BuildPicksTests(unittest.TestCase):
    def test_build_picks_from_discovery_and_conditional_buy(self):
        report = evaluated_report()
        picks = build_picks(report, 'KR', CAPTURED)
        self.assertEqual([p['symbol'] for p in picks], ['352820.KS', '000660.KS'])
        first, second = picks
        self.assertEqual(first['pick_id'], 'KR:352820.KS:2026-11-18')
        self.assertEqual(first['as_of_session'], '2026-11-18')
        self.assertEqual(first['captured_at'], CAPTURED)
        self.assertEqual(first['discovery_rank'], 1)
        self.assertEqual(second['discovery_rank'], 2)
        self.assertEqual(first['asset_class'], 'stock')
        self.assertEqual(first['close'], 10000.0)
        self.assertEqual(first['composite_score'], 70.0)
        self.assertEqual(first['direction_score'], .40)
        self.assertEqual(first['data_coverage'], .9)
        self.assertEqual(first['components'], {'growth': .2, 'price_and_demand': .3})
        self.assertEqual(first['tracks'], ['discovery_top10', 'conditional_buy', 'trend'])
        self.assertFalse(first['buy_blocked'])
        self.assertEqual(second['preopen_decision'], 'below_daily_volume_floor')
        self.assertTrue(second['buy_blocked'])
        # 상세 제외 사유 문자열은 성적표 레코드에 남기지 않는다.
        self.assertNotIn('exclusion_reason', first)
        self.assertNotIn('exclusion_reason', second)
        self.assertNotIn('거래량', str(second.get('buy_blocked')))
        self.assertIn('theme:엔터', first['tags'])
        self.assertEqual(first['sector'], '미디어·엔터')
        self.assertEqual(first['theme'], '엔터')
        self.assertEqual(first['market_regime'],
                         {'above_ma20': True, 'index_symbol': '^KS11'})
        required = {'schema', 'pick_id', 'captured_at', 'as_of_session', 'market', 'symbol',
                    'name', 'close', 'asset_class', 'discovery_rank', 'composite_score',
                    'direction_score', 'data_coverage', 'components', 'missing_dimensions',
                    'tracks', 'preopen_decision', 'buy_blocked', 'tags', 'sector',
                    'theme', 'market_regime'}
        self.assertTrue(required.issubset(first))
        self.assertNotIn('entry_limit', first)
        self.assertNotIn('stop_pct', first)

    def test_conditional_buy_outside_top10_is_tracked_without_rank(self):
        item = dict(rank=1, symbol='352820.KS', name='하이브', market='KR', asset_class='stock',
                    instrument='operating_company', inverse=False, close=10000.0,
                    composite_score=70.0, data_coverage=.9, factor_tags=['breakout'],
                    market_regime={'above_ma20': True, 'index_symbol': '^KS11'},
                    missing_dimensions=[], missing_keys=[], preopen_decision='conditional_buy',
                    buy_blocked=False, strategy='trend', sector='미디어·엔터', theme=None,
                    quality_grade=None, volume_ratio=2.0, return_5d_pct=3.0,
                    relative_strength_pct=5.0)
        report = dict(
            results=[make_row('352820.KS', '하이브', 70.0),
                     make_row('123456.KS', '계획종목', 65.0)],
            discovery_ranking={'KR': {'as_of_session': '2026-11-18', 'items': [item]}})
        report['results'][0]['preopen_decision'] = 'conditional_buy'
        report['results'][0]['preopen_signal'] = dict(status='conditional_buy', strategy='trend')
        report['results'][1]['preopen_decision'] = 'conditional_buy'
        report['results'][1]['preopen_signal'] = dict(status='conditional_buy', strategy='trend')
        picks = build_picks(report, 'KR', CAPTURED)
        self.assertEqual([p['symbol'] for p in picks], ['352820.KS', '123456.KS'])
        self.assertEqual(picks[1]['discovery_rank'], None)
        self.assertEqual(picks[1]['tracks'], ['conditional_buy', 'trend'])


class EvaluateTests(unittest.TestCase):
    def test_pending_vs_complete_and_no_data(self):
        history = bars([
            ('2026-01-02', 100, 101, 99),
            ('2026-01-05', 105, 106, 104),
            ('2026-01-06', 110, 111, 109),
            ('2026-01-07', 120, 121, 119),
            ('2026-01-08', 118, 119, 117),
            ('2026-01-09', 125, 126, 124),
        ])
        picks = [pick('AAA'), pick('MISSING')]
        outcomes = evaluate_picks(picks, {'AAA': history}, horizons=(3, 5, 10))
        by = {(o['pick_id'], o['horizon']): o for o in outcomes}
        h3 = by[('KR:AAA:2026-01-02', 3)]
        self.assertEqual((h3['status'], h3['complete'], h3['sessions_observed']), ('complete', True, 3))
        self.assertAlmostEqual(h3['close_return_pct'], 20.0, places=3)
        self.assertAlmostEqual(h3['mfe_pct'], 21.0, places=3)
        self.assertAlmostEqual(h3['mae_pct'], 4.0, places=3)
        h5 = by[('KR:AAA:2026-01-02', 5)]
        self.assertEqual((h5['status'], h5['complete']), ('complete', True))
        self.assertAlmostEqual(h5['close_return_pct'], 25.0, places=3)
        h10 = by[('KR:AAA:2026-01-02', 10)]
        self.assertEqual((h10['status'], h10['complete'], h10['sessions_observed']),
                         ('pending', False, 5))
        self.assertAlmostEqual(h10['close_return_pct'], 25.0, places=3)
        pending = by[('KR:MISSING:2026-01-02', 3)]
        self.assertEqual((pending['status'], pending['complete'], pending['sessions_observed']),
                         ('no_data', False, 0))
        self.assertIsNone(pending['close_return_pct'])
        # 포착일까지밖에 없는 시리즈는 pending(관측 0).
        flat = evaluate_picks([pick('AAA')], {'AAA': history[:1]}, horizons=(3,))
        self.assertEqual(flat[0]['status'], 'pending')
        self.assertEqual(flat[0]['sessions_observed'], 0)
        self.assertIsNone(flat[0]['close_return_pct'])

    def test_mfe_mae_ambiguous_and_close_only(self):
        same_day = bars([
            ('2026-01-02', 100, 100, 100),
            ('2026-01-05', 101, 107, 96),   # +7% 와 −4% 를 같은 날 둘 다
        ])
        outcome = evaluate_picks([pick('AAA')], {'AAA': same_day}, horizons=(1,))[0]
        self.assertEqual(outcome['range_source'], 'high_low')
        self.assertAlmostEqual(outcome['mfe_pct'], 7.0, places=3)
        self.assertAlmostEqual(outcome['mae_pct'], -4.0, places=3)
        self.assertTrue(outcome['reached_tp6_pct'])
        self.assertTrue(outcome['reached_sl3_pct'])
        self.assertTrue(outcome['ambiguous'])

        separate = bars([
            ('2026-01-02', 100, 100, 100),
            ('2026-01-05', 104, 106.5, 98),   # +6.5% 터치, 손절 아님
            ('2026-01-06', 103, 108, 99),     # +8% 터치
        ])
        outcome = evaluate_picks([pick('AAA')], {'AAA': separate}, horizons=(2,))[0]
        self.assertTrue(outcome['reached_tp6_pct'])
        self.assertFalse(outcome['reached_sl3_pct'])
        self.assertFalse(outcome['ambiguous'])
        self.assertAlmostEqual(outcome['mfe_close_pct'], 4.0, places=3)
        self.assertAlmostEqual(outcome['mae_close_pct'], 3.0, places=3)

        close_only = evaluate_picks([pick('AAA')], {'AAA': [
            dict(date='2026-01-02', close=100), dict(date='2026-01-05', close=107)]},
            horizons=(1,))[0]
        self.assertEqual(close_only['range_source'], 'close_only')
        self.assertEqual(close_only['mfe_pct'], close_only['mfe_close_pct'])
        self.assertEqual(close_only['mae_pct'], close_only['mae_close_pct'])
        self.assertTrue(close_only['reached_tp6_pct'])
        self.assertFalse(close_only['ambiguous'])

    def test_etf_stop_is_two_percent_and_stock_stop_is_three_percent(self):
        history = bars([
            ('2026-01-02', 100, 100, 100),
            ('2026-01-05', 99, 100, 98.5),
            ('2026-01-06', 97.5, 99, 97.5),   # −2.5%
        ])
        fund = evaluate_picks([pick('ETF', asset_class='fund')], {'ETF': history}, horizons=(2,))[0]
        stock = evaluate_picks([pick('STK', asset_class='stock')], {'STK': history}, horizons=(2,))[0]
        self.assertEqual(fund['stop_pct_used'], 2.0)
        self.assertEqual(stock['stop_pct_used'], 3.0)
        self.assertTrue(fund['reached_sl3_pct'])
        self.assertFalse(stock['reached_sl3_pct'])
        self.assertAlmostEqual(fund['mae_pct'], -2.5, places=3)

        deeper = bars([
            ('2026-01-02', 100, 100, 100),
            ('2026-01-05', 96.5, 99, 96.5),   # −3.5%
        ])
        stock_hit = evaluate_picks([pick('STK', asset_class='stock')], {'STK': deeper}, horizons=(1,))[0]
        self.assertTrue(stock_hit['reached_sl3_pct'])

    def test_benchmark_excess_return(self):
        history = bars([
            ('2026-01-02', 100, 100, 100),
            ('2026-01-05', 104, 104, 104),
            ('2026-01-06', 110, 110, 110),
        ])
        benchmark = [dict(date='2026-01-02', close=2000),
                     dict(date='2026-01-05', close=2020),
                     dict(date='2026-01-06', close=2060)]   # +3%
        outcome = evaluate_picks([pick('AAA')], {'AAA': history}, horizons=(2,),
                                 benchmark_history=benchmark)[0]
        self.assertAlmostEqual(outcome['close_return_pct'], 10.0, places=3)
        self.assertAlmostEqual(outcome['excess_return_pct'], 7.0, places=3)
        no_bench = evaluate_picks([pick('AAA')], {'AAA': history}, horizons=(2,))[0]
        self.assertIsNone(no_bench['excess_return_pct'])
        # benchmark_history는 {date: close} dict도 받는다.
        dict_bench = evaluate_picks([pick('AAA')], {'AAA': history}, horizons=(2,),
                                    benchmark_history={'2026-01-02': 2000, '2026-01-06': 2060})[0]
        self.assertAlmostEqual(dict_bench['excess_return_pct'], 7.0, places=3)

    def test_dataframe_history_is_accepted(self):
        import pandas as pd
        frame = pd.DataFrame(
            {'Open': [100, 101], 'High': [101, 106], 'Low': [99, 100], 'Close': [100, 105]},
            index=pd.to_datetime(['2026-01-02', '2026-01-05']))
        outcome = evaluate_picks([pick('AAA')], {'AAA': frame}, horizons=(1,))[0]
        self.assertEqual(outcome['status'], 'complete')
        self.assertEqual(outcome['range_source'], 'high_low')
        self.assertAlmostEqual(outcome['close_return_pct'], 5.0, places=3)


class SummaryTests(unittest.TestCase):
    def test_coverage_buckets(self):
        self.assertEqual(coverage_bucket(.94), 'ge_0.9')
        self.assertEqual(coverage_bucket(.85), '0.8-0.9')
        self.assertEqual(coverage_bucket(.79), 'lt_0.8')
        self.assertEqual(coverage_bucket(None), 'unknown')

    def test_summarize_groups_and_text(self):
        picks = [
            pick('A', coverage=.94, tracks=('discovery_top10', 'conditional_buy', 'trend'),
                 tags=('breakout', 'volume_2x'), above=True),
            pick('B', coverage=.85, tracks=('discovery_top10',), tags=('breakout',), above=True),
            pick('C', coverage=.70, tracks=('discovery_top10',), tags=('rs_positive',), above=False),
            pick('D', coverage=None, tracks=('conditional_buy', 'trend'), tags=('breakout',), above=False),
        ]
        histories = {
            'A': bars([('2026-01-02', 100, 100, 100), ('2026-01-05', 110, 111, 99)]),
            'B': bars([('2026-01-02', 100, 100, 100), ('2026-01-05', 95, 96, 94)]),
            'C': bars([('2026-01-02', 100, 100, 100), ('2026-01-05', 101, 102, 99)]),
            'D': bars([('2026-01-02', 100, 100, 100), ('2026-01-05', 100, 101, 100)]),
        }
        outcomes = evaluate_picks(picks, histories, horizons=(1, 5))
        summary = summarize_scorecard(picks, outcomes)
        self.assertEqual(summary['schema'], 'pick_scorecard_summary_v1')
        self.assertEqual(summary['picks'], 4)
        groups = summary['groups']

        def find(**criteria):
            for group in groups:
                if all(group.get(k) == v for k, v in criteria.items()):
                    return group
            return None

        overall1 = find(group_by='overall', horizon=1)
        self.assertEqual(overall1['n'], 4)
        self.assertEqual(overall1['completed'], 4)
        self.assertEqual(overall1['completion_rate'], 1.0)
        self.assertAlmostEqual(overall1['mean_return_pct'], (10 - 5 + 1 + 0) / 4, places=3)
        self.assertAlmostEqual(overall1['median_return_pct'], (1 + 0) / 2, places=3)
        self.assertEqual(overall1['win_rate'], .5)
        self.assertAlmostEqual(overall1['mean_mfe_pct'], (11 - 4 + 2 + 1) / 4, places=3)
        self.assertAlmostEqual(overall1['mean_mae_pct'], (-1 - 6 - 1 + 0) / 4, places=3)
        self.assertEqual(overall1['tp6_touch_rate'], .25)
        self.assertEqual(overall1['sl_touch_rate'], .25)
        overall5 = find(group_by='overall', horizon=5)
        self.assertEqual((overall5['n'], overall5['completed'], overall5['pending']), (4, 0, 4))

        self.assertEqual(find(group_by='coverage', coverage_bucket='ge_0.9', horizon=1)['n'], 1)
        self.assertEqual(find(group_by='coverage', coverage_bucket='0.8-0.9', horizon=1)['n'], 1)
        self.assertEqual(find(group_by='coverage', coverage_bucket='lt_0.8', horizon=1)['n'], 1)
        self.assertEqual(find(group_by='coverage', coverage_bucket='unknown', horizon=1)['n'], 1)

        breakout = find(group_by='tag', tag='breakout', above_ma20=True, market='KR', horizon=1)
        self.assertEqual(breakout['n'], 2)
        trend = find(group_by='track', track='trend', above_ma20=True, horizon=1)
        self.assertEqual(trend['n'], 1)
        self.assertEqual(find(group_by='track', track='discovery_top10',
                              above_ma20=True, horizon=1)['n'], 2)
        self.assertEqual(find(group_by='track', track='discovery_top10',
                              above_ma20=False, horizon=1)['n'], 1)
        self.assertEqual(find(group_by='market', market='KR', above_ma20=False, horizon=1)['n'], 2)

        text = summary['text']
        self.assertLessEqual(len(text.splitlines()), 10)
        self.assertIn('픽 4개', text)
        self.assertIn('전체', text)
        self.assertIn('1일', text)


class StorageTests(unittest.TestCase):
    def test_save_scorecard_is_idempotent_per_date_and_market(self):
        picks = [pick('A'), pick('B')]
        with TemporaryDirectory() as tmp, patch.dict(os.environ, {}, clear=False) as env:
            env.pop(pick_scorecard.PUSH_ENV, None)
            first = save_scorecard(picks, as_of_session='2026-01-02', market='KR',
                                   captured_at=CAPTURED, out_dir=Path(tmp) / 'scorecard')
            second = save_scorecard(picks, as_of_session='2026-01-02', market='KR',
                                    captured_at=CAPTURED, out_dir=Path(tmp) / 'scorecard')
            self.assertTrue(first['written'])
            self.assertFalse(second['written'])
            self.assertFalse(first['pushed'])
            self.assertEqual(first['push_reason'], 'disabled')
            path = Path(first['path'])
            self.assertEqual(path.name, '2026-01-02-KR.json')
            self.assertEqual(path.parent.name, 'scorecard')
            payload = json.loads(path.read_text(encoding='utf-8'))
            self.assertEqual(payload['schema'], 'pick_scorecard_capture_v1')
            self.assertEqual(payload['pick_count'], 2)
            self.assertEqual(payload['as_of_session'], '2026-01-02')
            self.assertTrue(payload['read_only'])
            self.assertEqual([p['symbol'] for p in payload['picks']], ['A', 'B'])
            # 같은 날 다른 시장은 다른 파일.
            us = save_scorecard([pick('A', market='US')], as_of_session='2026-01-02',
                                market='US', captured_at=CAPTURED, out_dir=Path(tmp) / 'scorecard')
            self.assertEqual(Path(us['path']).name, '2026-01-02-US.json')
            # 내용이 바뀌면 같은 파일을 덮어쓴다(여전히 1파일).
            changed = save_scorecard(picks[:1], as_of_session='2026-01-02', market='KR',
                                     captured_at=CAPTURED, out_dir=Path(tmp) / 'scorecard')
            self.assertTrue(changed['written'])
            self.assertEqual(len(list((Path(tmp) / 'scorecard').iterdir())), 2)
            payload = json.loads(path.read_text(encoding='utf-8'))
            self.assertEqual(payload['pick_count'], 1)

    def test_remote_push_is_opt_in_and_failure_safe(self):
        with TemporaryDirectory() as tmp:
            path = Path(tmp) / '2026-01-02-KR.json'
            path.write_text('{}', encoding='utf-8')
            calls = []

            def runner(*args, **kwargs):
                calls.append(args[0])
                raise AssertionError('must not run when disabled')

            with patch.dict(os.environ, {}, clear=False) as env:
                env.pop(pick_scorecard.PUSH_ENV, None)
                self.assertEqual(maybe_push_data_branch([path], runner=runner),
                                 {'pushed': False, 'push_reason': 'disabled'})
            self.assertEqual(calls, [])

            env_vals = {pick_scorecard.PUSH_ENV: '1', 'GITHUB_REPOSITORY': 'me/repo',
                        'GH_TOKEN': 'secret-token'}
            with patch.dict(os.environ, env_vals, clear=False):
                class Result:
                    returncode = 0
                    stdout = ''

                results = [Result(), Result(),
                           type('S', (), {'returncode': 0, 'stdout': ' M 2026-01-02-KR.json'})(),
                           Result(), Result()]
                seq = iter(results)
                argv_calls, envs = [], []

                def fake(*a, **k):
                    argv_calls.append(a[0])
                    envs.append(k.get('env') or {})
                    return next(seq)

                result = maybe_push_data_branch([path], runner=fake)
                self.assertTrue(result['pushed'])
                self.assertEqual(result['branch'], 'scorecard-data')
                # 토큰은 명령행 인자에 넣지 않고 환경변수 헤더로만 전달한다.
                self.assertNotIn('secret-token', json.dumps(argv_calls))
                self.assertEqual(envs[0].get('GIT_CONFIG_KEY_0'), 'http.extraheader')
                self.assertNotIn('secret-token', envs[0].get('GIT_CONFIG_VALUE_0', ''))

            # enabled=True라도 토큰·저장소가 없으면 조용히 기록만 남긴다.
            with patch.dict(os.environ, {}, clear=False) as env:
                env.pop('GITHUB_REPOSITORY', None)
                env.pop('GH_TOKEN', None)
                self.assertEqual(maybe_push_data_branch([path], enabled=True, runner=runner),
                                 {'pushed': False, 'push_reason': 'missing_repository_or_token'})

    def test_capture_local_writes_artifact_with_date_and_market(self):
        report = evaluated_report()
        with TemporaryDirectory() as tmp:
            result = capture_local(report, 'KR', AT, out_dir=tmp)
            path = Path(result['path'])
            self.assertEqual(path.name, 'scorecard-2026-11-18-KR.json')
            self.assertEqual(result['as_of_session'], '2026-11-18')
            self.assertEqual(result['pick_count'], 2)
            payload = json.loads(path.read_text(encoding='utf-8'))
            self.assertEqual(payload['market'], 'KR')
            self.assertEqual([p['symbol'] for p in payload['picks']],
                             ['352820.KS', '000660.KS'])
            before = path.read_text(encoding='utf-8')
            capture_local(report, 'KR', AT, out_dir=tmp)
            self.assertEqual(path.read_text(encoding='utf-8'), before)


class DeliveryHookTests(unittest.TestCase):
    def test_only_records_after_successful_delivery(self):
        report = evaluated_report()
        with TemporaryDirectory() as tmp, patch('pick_scorecard.capture_local',
                                                return_value={'path': 'x', 'pick_count': 2}) as capture:
            self.assertIsNone(preopen_delivery.record_scorecard(
                report, 'KR', dict(sent=False), AT))
            capture.assert_not_called()
            self.assertEqual(preopen_delivery.record_scorecard(
                report, 'KR', dict(sent=True), AT), {'path': 'x', 'pick_count': 2})
            capture.assert_called_once()

    def test_capture_failure_does_not_break_delivery_success(self):
        with patch('pick_scorecard.capture_local', side_effect=RuntimeError('disk full')):
            self.assertIsNone(preopen_delivery.record_scorecard(
                evaluated_report(), 'KR', dict(sent=True, parts_sent=1), AT))

    def test_full_preopen_send_still_unchanged(self):
        # 장전 발송 메시지는 성적표 기록과 무관하게 그대로다(기록은 발송 뒤 별도 파일).
        from scanner import brief_preopen_message
        report = evaluated_report()
        message = brief_preopen_message(report, 'KR')
        self.assertIn('④ 매수 신호', message)
        self.assertIn('하이브', message)


if __name__ == '__main__':
    unittest.main()
