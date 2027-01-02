"""Generate independent report and send only to the configured, confirmed channel.
No raw report, token, chat ID, or message text is written to public job logs.
"""
import argparse, base64, datetime as dt, gzip, json, os, pathlib, subprocess, tempfile, urllib.parse, urllib.request
from zoneinfo import ZoneInfo
import scan
P=pathlib.Path(__file__).resolve().parent
class SendError(Exception): pass
def news_for(report,today):
    selected={x['code'] for x in report.get('selected',[])}
    if not selected:return {}
    news={}
    for market,url in [('tw',scan.TW+'opendata/t187ap04_L'),('ot',scan.OT+'mopsfin_t187ap04_O')]:
        try:
            rows=scan.get(url)
            if not isinstance(rows,list) or not rows:raise ValueError('empty disclosures')
            events=[]
            for r in rows:
                date=scan.roc(r.get('發言日期',''))
                if date>today:raise ValueError('future disclosure')
                events.append((r,date))
            latest=max(d for _,d in events)
            for x in report['selected']:
                if x['market']!=market:continue
                headlines=[str(r.get('主旨 ',r.get('主旨',''))).replace('\r',' ').replace('\n',' ').strip()[:110] for r,d in events if scan.code(r)==x['code'] and d==today]
                news[x['code']]=('當日公告：'+'；'.join(headlines[:2])) if headlines else ('當日重大訊息表未見該檔公告；仍須自行留意風險' if latest==today else '當日重大訊息尚未確認，僅觀察')
        except Exception:
            for x in report['selected']:
                if x['market']==market:news[x['code']]='當日重大訊息查詢未完成，僅觀察'
    return news
def describe_error(e):
    message=str(e)
    source=next((k for k,u in scan.U.items() if u in message),None)
    if source:
        return '官方來源 '+source+' 讀取未完成'
    if 'coverage' in message or 'incomplete' in message:
        return '官方資料涵蓋率或欄位完整性未達標'
    if 'stale' in message or 'inconsistent dates' in message:
        return '行情或財報日期不一致／未更新'
    if 'institutional' in message:
        return '法人資料日期或筆數未驗證'
    return '官方資料取得或欄位驗證未完成'
def format_report(today,mode,report,news=None,next_day=None):
    header=f'【獨立獵股榜｜{today}｜研究觀察】'
    if mode=='holiday':
        return f'{header}\n結論：今日台股休市，沒有新名單、不需追價。\n下一交易日：{next_day}。\n開市後依新資料重新掃描。'
    if report.get('status')=='data_error':
        return f'{header}\n結論：資料不足，無法確認候選，今天不提供實戰名單。\n原因：{report["reason"]}。\n這不是零檔通過，不拿前一日或其他榜單補空。'
    counts=report['counts'];rows=report['selected'];q=report['qualified_count'];cov=report['coverage']
    lines=[header, f'結論：{q} 檔通過初版門檻；列出 {len(rows)} 檔觀察' if q else '結論：符合門檻 0 檔，今日先觀察。',f'市場公司 {counts["universe"]}｜完整樣本 {counts["measured"]}｜未完整樣本不評。',f'上市/上櫃核心資料 {cov["tw"]["core"]}/{cov["ot"]["core"]}；法人缺列 {cov["tw"]["institution_missing"]}/{cov["ot"]["institution_missing"]}（不補零）。',f'行情：{report["quote_date"]}']
    if not q:
        names={'liquidity':'流動性','disposition':'處置股','revenue_acceleration':'營收加速','profitability':'獲利','valuation':'估值','institutional_flow':'法人流向','price_overreaction':'當日過熱／過弱','missing_metric':'欄位缺值','missing_join':'資料未齊','stale_month':'營收日期','stale_fin':'財報日期'}
        reasons=sorted(((k,v) for k,v in counts.items() if k in names),key=lambda a:-a[1])
        lines.append('依序排除：'+'、'.join(f'{names[k]} {v} 檔' for k,v in reasons[:5]))
    for i,x in enumerate(rows,1):
        price=x['close'];risk=(news or {}).get(x['code'],'重大訊息未確認，僅觀察')
        lines.extend([f'\n{i}. {x["code"]} {x["name"]}｜收 {price:.2f}｜{x["industry"]}',
                      f'營收 {x["month"]} 年增 {x["yoy"]:+.1f}%／加速 {x["acceleration"]:+.1f} 個百分點',
                      f'財報 {x["quarter"]} 營益率 {x["margin"]:.1f}%、EPS {x["eps"]:.2f}；PE {x["pe"]:.1f} 倍（同業 {x["peer_pe"]:.1f}）',
                      f'外資＋投信淨買超／成交量 {x["flow_pct"]:.1f}%；{risk}',
                      f'先觀察；次日開盤低於約 {price*.98:.2f} 取消，高於約 {price*1.02:.2f} 不追。'])
    lines.extend(['\n僅為獨立研究假設，非已驗證勝率／實盤買單。20 個交易日持有驗證，扣成本與 0050 同曝險比較。',
                  '資料：TWSE／TPEx／公開資訊觀測站。'])
    text='\n'.join(lines)
    if len(text)>3900:raise ValueError('report length exceeds safe limit')
    return text
def encrypt_audit(payload):
    with tempfile.TemporaryDirectory() as t:
        infile=pathlib.Path(t)/'raw.gz';out=pathlib.Path(t)/'audit.der'
        infile.write_bytes(gzip.compress(json.dumps(payload,ensure_ascii=False,separators=(',',':')).encode()))
        cert=P/'audit_public.pem'
        if not cert.is_file():cert=P/'audit_key'/'public.pem'
        subprocess.run(['openssl','cms','-encrypt','-binary','-aes-256-gcm','-in',str(infile),'-outform','DER','-out',str(out),str(cert)],check=True,stdout=subprocess.DEVNULL,stderr=subprocess.DEVNULL)
        return base64.b64encode(out.read_bytes()).decode('ascii')
def log_audit(cipher):
    import hashlib
    print('FA_AUDIT_SHA256 '+hashlib.sha256(base64.b64decode(cipher)).hexdigest())
    for i in range(0,len(cipher),2048):
        print(f'FA_AUDIT_CHUNK {i//2048:04d} {cipher[i:i+2048]}')
    print('FA_AUDIT_END')
def call(token,method,fields):
    try:
        req=urllib.request.Request('https://api.telegram.org/bot'+token+'/'+method,data=urllib.parse.urlencode(fields).encode(),method='POST')
        with urllib.request.urlopen(req,timeout=20) as r:return json.load(r)
    except Exception as e:
        raise SendError(type(e).__name__) from None
def send(text):
    token=os.environ.get('TELEGRAM_BOT_TOKEN','').strip();chat=os.environ.get('TELEGRAM_CHAT_ID','').strip()
    if not token or not chat:raise SystemExit('FA_SEND_NOT_ATTEMPTED configuration missing')
    try:
        r=call(token,'getChat',{'chat_id':chat})
        if r.get('ok') is not True or r.get('result',{}).get('type')!='channel' or str(r.get('result',{}).get('id'))!=chat:
            raise ValueError('destination mismatch')
    except Exception:
        raise SystemExit('FA_SEND_NOT_ATTEMPTED channel verification failed')
    try:r=call(token,'sendMessage',{'chat_id':chat,'text':text,'disable_web_page_preview':'true'})
    except Exception:
        raise SystemExit('FA_SEND_UNCONFIRMED do not retry blindly')
    if r.get('ok') is not True or not isinstance(r.get('result',{}).get('message_id'),int) or str(r.get('result',{}).get('chat',{}).get('id'))!=chat:
        raise SystemExit('FA_SEND_UNCONFIRMED do not retry blindly')
    return r['result']['message_id']
def main():
    ap=argparse.ArgumentParser();ap.add_argument('--request',default=str(P/'request.json'));ap.add_argument('--qa',action='store_true');ap.add_argument('--self-test',action='store_true');args=ap.parse_args()
    today=dt.datetime.now(ZoneInfo('Asia/Taipei')).date()
    if args.self_test:
        msg=format_report(str(today),'holiday',{},next_day='2099-01-04')
        assert '休市' in msg and '新名單' in msg and '2099-01-04' in msg
        msg=format_report(str(today),'scan',{'status':'data_error','reason':'測試資料不足'})
        assert '不是零檔' in msg
        x=encrypt_audit({'synthetic':True,'text':msg});assert len(x)>100
        print('FA_SELF_TEST passed (no send)');return
    if args.qa:
        try:
            report=scan.run(today,True);status='qa_success'
        except Exception as e:report={'status':'data_error','reason':describe_error(e)};status='qa_data_error'
        log_audit(encrypt_audit({'date':str(today),'status':status,'report':report,'accepted':False}))
        print('FA_QA_COMPLETE '+status);return
    marker=json.loads(pathlib.Path(args.request).read_text())
    if marker.get('date')!=str(today) or marker.get('mode') not in ('holiday','scan'):raise SystemExit('FA_SEND_NOT_ATTEMPTED stale or invalid request')
    mode=marker['mode'];news={}
    if mode=='holiday':
        next_day=dt.date.fromisoformat(marker['next_trading_day'])
        if not today<next_day<=today+dt.timedelta(days=14):raise SystemExit('FA_SEND_NOT_ATTEMPTED invalid next trading day')
        report={'status':'holiday'}
    else:
        next_day=None
        try:report=scan.run(today,False)
        except Exception as e:report={'status':'data_error','reason':describe_error(e)}
        if report.get('status')!='data_error':news=news_for(report,today)
    message=format_report(str(today),mode,report,news,next_day)
    payload={'date':str(today),'mode':mode,'report':report,'news':news,'message':message,'accepted':False}
    daily=P/'market'/(str(today)+'.json')
    if mode=='scan' and daily.exists():payload['market']=json.loads(daily.read_text())
    # Verify encryption succeeds before attempting transmission. No report text is logged.
    cipher=encrypt_audit(payload)
    try:msg_id=send(message)
    except SystemExit:
        # Retain verified market observations even when message acceptance fails.
        log_audit(cipher);raise
    payload['accepted']=True;payload['message_id']=msg_id
    print('FA_SEND_ACCEPTED')
    log_audit(encrypt_audit(payload))
if __name__=='__main__':main()
