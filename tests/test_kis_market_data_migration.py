from datetime import date, datetime, timedelta
from unittest.mock import Mock, patch

import pandas as pd
import pytest

from execution_quotes import parse_domestic_book
from kis_daily_prices import daily
from kis_intraday import dart_clinical_failure
from kr_theme_refresh import KST, broker_refresh, handoff, store_result

AT = datetime(2026,12,10,13,0,5,tzinfo=KST)

def book(hour='130000', **extra):
    data = dict(new_mkop_cls_code='20', aspr_acpt_hour=hour, bidp1='1100', askp1='1105',
                bidp_rsqn1='100', askp_rsqn1='200', **extra)
    return dict(output1=data, output2=dict(vi_cls_code='N',stck_prpr='1100'))

def test_kis_book_provider_time_and_halt():
    quote = parse_domestic_book(book(),AT)
    assert quote['ask']==1105
    assert quote['event_time'].endswith('13:00:00+09:00')
    for hour in ('125940', '130006', '', '000000'):
        with pytest.raises(ValueError):
            parse_domestic_book(book(hour),AT)
    stopped=book()
    stopped['output2']['vi_cls_code']='Y'
    with pytest.raises(ValueError):
        parse_domestic_book(stopped,AT)
    crossed=book()
    crossed['output1']['bidp1']='1200'
    with pytest.raises(ValueError):
        parse_domestic_book(crossed,AT)

def test_kis_daily_pages_must_move_back_and_never_take_future():
    def row(day):
        return dict(stck_bsop_date=day,stck_oprc='1200', stck_hgpr='1230', stck_lwpr='1180',
                    stck_clpr='1215',acml_vol='300')
    client=Mock()
    client.get_body.side_effect=[dict(output2=[row('20261210'),row('20261209'),row('20261208')]),
                                 dict(output2=[row('20261207')])]
    frame=daily('000000.KQ',date(2026,12,7),date(2026,12,9),client,adjusted=True)
    assert [str(x.date()) for x in frame.index]==['2026-12-07','2026-12-08','2026-12-09']
    for ix,args in enumerate(client.get_body.call_args_list):
        assert args.args[1]=='FHKST03010100' and args.args[2]['FID_ORG_ADJ_PRC']=='0'
        assert args.args[2]['FID_INPUT_DATE_2']==['20261209','20261207'][ix]

def test_clinical_risk_reads_outcome_not_boilerplate():
    phrase='공동 1차 유효성 평가변수 두 가지 모두 충족하지 못했습니다.'
    assert dart_clinical_failure(f'<table><tr><td>임상시험 결과</td><td>{phrase}</td></tr></table>'.encode())
    assert not dart_clinical_failure(f'<table><tr><td>투자 유의사항</td><td>{phrase}</td></tr></table>'.encode())
    assert not dart_clinical_failure('<table><tr><td>임상시험 결과</td><td>일차 평가변수를 충족했습니다.</td></tr></table>'.encode())

def test_rescan_uses_kis_tape_and_checks_market_book(tmp_path):
    code='123450'
    end=AT.replace(second=0)
    client=Mock()
    def call(path,tr,params):
        if tr=='FHPST01710000':
            return dict(output=[dict(mksc_shrn_iscd=code,prdy_ctrt='5')])
        if tr=='FHKST01010200':
            b=book()
            b['output1'].update(bidp1='1045',askp1='1050')
            return b
        today=tr=='FHKST03010200'
        day=AT.strftime('%Y%m%d') if today else params['FID_INPUT_DATE_1']
        return dict(output2=[dict(stck_bsop_date=day,stck_cntg_hour=(end-timedelta(minutes=i)).strftime('%H%M%S'),
                                  cntg_vol='300' if today else '100',stck_prpr='1050')
                            for i in range(1,16)])
    client.get_body.side_effect=call
    row=dict(symbol=code+'.KS',name='테스트',themes=(),risk=None,breakdown=False)
    hist=pd.DataFrame({'Close':[1000]*30,'Volume':[8_000_000]*30},
                      index=pd.bdate_range(end='2026-12-09',periods=30))
    with patch('kr_theme_refresh.roster',return_value={row['symbol']:row}), \
            patch('kis_daily_prices.daily',return_value=hist), \
            patch('execution_quotes.raw_get',side_effect=call_wrap(client)):
        output=broker_refresh({},AT,'2026-12-09',8,client=client,clock=lambda:AT)
    assert output['book_status']=={'verified':1}
    assert output['watch'][0]['relative_volume']==3
    assert output['confirmed_buys']==0
    path=tmp_path/'scan.json'
    store_result(path,output)
    assert list(handoff(path,'2026-12-10',AT+timedelta(minutes=3),[]))==[code]
    assert not handoff(path,'2026-12-10',AT+timedelta(minutes=17),[])
    output['watch'][0].pop('book_check')
    store_result(path,output)
    assert not handoff(path,'2026-12-10',AT+timedelta(minutes=3),[])

def call_wrap(client):
    return lambda _client,path,tr,params: client.get_body(path,tr,params)


def test_strict_price_mode_never_calls_yahoo_on_missing_broker_data(monkeypatch):
    from scanner import yf_download
    monkeypatch.setenv('SCANNER_MARKET_DATA','kis_only')
    with patch('kis_daily_prices.download',return_value=None) as broker, \
            patch('scanner.yf.download',side_effect=AssertionError('external price fallback')):
        assert yf_download(['AAPL','005930.KS'],period='6mo') is None
    broker.assert_called_once()


def test_holdings_uses_completed_kis_close_not_public_price():
    from telegram_holdings import quote_for
    later=AT.replace(hour=16)
    chart=pd.DataFrame({'Close':[10000]},index=pd.DatetimeIndex(['2026-12-10']))
    with patch('kis_daily_prices.daily',return_value=chart) as broker, \
            patch('scanner.yf_download',side_effect=AssertionError('external price fallback')):
        value, label, closed = quote_for('KR','123450.KS',later,client=object())
    assert value==10000 and '종가' in label and closed.astimezone(KST).hour==15
    assert broker.call_args.args[1:3]==(date(2026,12,10),date(2026,12,10))
