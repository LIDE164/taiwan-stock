"""Independent TW market research v1; latest verified official disclosures only."""
import argparse, concurrent.futures as cf, datetime as dt, hashlib, json, math, pathlib, re, statistics, time, urllib.request
from collections import Counter, defaultdict
from zoneinfo import ZoneInfo
P=pathlib.Path(__file__).parent
TW='https://openapi.twse.com.tw/v1/'
OT='https://www.tpex.org.tw/openapi/v1/'
U={'twq':TW+'exchangeReport/STOCK_DAY_ALL','otq':OT+'tpex_mainboard_quotes','twr':TW+'opendata/t187ap05_L','otr':OT+'mopsfin_t187ap05_O','twf':TW+'opendata/t187ap06_L_ci','otf':OT+'mopsfin_t187ap06_O_ci','twv':TW+'exchangeReport/BWIBBU_ALL','otv':OT+'tpex_mainboard_peratio_analysis','twd':TW+'announcement/punish','otd':OT+'tpex_disposal_information','twm':TW+'opendata/t187ap03_L','otm':OT+'mopsfin_t187ap03_O','oti':OT+'tpex_3insti_daily_trading'}
def get(u):
    # Only same-local-date responses acquired after 17:00, reused during retries.
    # Per-source date checks still apply, and a failed response is never cached.
    now=dt.datetime.now(ZoneInfo('Asia/Taipei'))
    cache=P/'cache'/str(now.date());cache.mkdir(parents=True,exist_ok=True)
    key=cache/(hashlib.sha256(u.encode()).hexdigest()[:24]+'.json')
    if key.exists() and dt.datetime.fromtimestamp(key.stat().st_mtime,ZoneInfo('Asia/Taipei')).hour>=17:
        try:return json.loads(key.read_text())
        except (OSError,ValueError):pass
    for i in range(2):
        try:
            with urllib.request.urlopen(urllib.request.Request(u,headers={'User-Agent':'Mozilla/5.0'}),timeout=30) as r:out=json.load(r)
            if now.hour>=17 and ((isinstance(out,list) and len(out)>0) or (isinstance(out,dict) and out.get('stat')=='OK')):
                tmp=key.with_suffix('.tmp');tmp.write_text(json.dumps(out,ensure_ascii=False));tmp.replace(key)
            return out
        except Exception as e:
            if i:raise RuntimeError(f'{u}: {e}') from e
            time.sleep(4)
def n(v):
    try:
        x=float(str(v).strip().replace(',','').replace('%',''))
        return x if math.isfinite(x) else None
    except (TypeError,ValueError):return None
def roc(v):
    v=str(v).strip();return dt.date(int(v[:3])+1911,int(v[3:5]),int(v[5:7]))
def ym(v):
    v=str(v);return int(v[:3])+1911,int(v[3:])
def prior(d):
    x=d.replace(day=1)-dt.timedelta(days=1);return x.year,x.month
def code(r):return str(r.get('Code',r.get('公司代號',r.get('SecuritiesCompanyCode','')))).strip()
def ix(rows):
    z={}
    for r in rows:
        c=code(r)
        if re.fullmatch(r'[1-9][0-9]{3}',c):
            if c in z:raise ValueError('duplicate '+c)
            z[c]=r
    return z
def pct(a,b):return 100*(a/b-1) if a is not None and b is not None and b>0 else None
def save_revenue_observations(root, observed_at, sources):
    """Append dated observations, never overwrite the first partial month."""
    snapshots=defaultdict(dict)
    for market, records in sources.items():
        for c,r in ix(records).items():
            mon=ym(r['資料年月'])
            if mon>prior(observed_at.date()):raise ValueError('future revenue period')
            snapshots['%04d%02d'%mon][c]=pct(n(r['營業收入-當月營收']),n(r['營業收入-去年當月營收']))
    for month,rows in snapshots.items():
        folder=root/month;folder.mkdir(parents=True,exist_ok=True)
        payload=json.dumps({'observed_at':observed_at.isoformat(),'values':rows},ensure_ascii=False,sort_keys=True)
        name=observed_at.strftime('%Y-%m-%dT%H%M%S%f')+'-'+hashlib.sha256(payload.encode()).hexdigest()[:12]+'.json'
        path=folder/name
        if not path.exists():path.write_text(payload)

def previous_revenue_asof(root,month,today):
    """Only observations available by this run date; absent rows do not erase known rows."""
    observed=[]
    for path in (root/month).glob('*.json'):
        payload=json.loads(path.read_text())
        stamp=dt.datetime.fromisoformat(payload['observed_at'])
        if stamp.date()<=today: observed.append((stamp,path.name,payload['values']))
    values={}
    for stamp,name,rows in sorted(observed,key=lambda x:(x[0],x[1])):
        values.update(rows)
    return values

def store_market_quotes(root,today,d):
    """Archive validated same-day OHLCV independently of fundamental scan eligibility."""
    if any(not isinstance(d.get(k),list) or len(d[k])<700 for k in ('twq','otq')):raise ValueError('quote feed incomplete')
    dates={roc(r['Date']) for k in ('twq','otq') for r in d[k]}
    if dates!={today}:raise ValueError('quote dates inconsistent or stale')
    quotes={}
    for m in ('tw','ot'):
        for q in d[m+'q']:
            c=code(q)
            if re.fullmatch('[1-9][0-9]{3}',c) or c=='0050':
                if c in quotes:raise ValueError('duplicate market quote '+c)
                quotes[c]={'open':n(q.get('OpeningPrice',q.get('Open'))),'close':n(q.get('ClosingPrice',q.get('Close'))),'volume':n(q.get('TradeVolume',q.get('TradingShares'))),'high':n(q.get('HighestPrice',q.get('High'))),'low':n(q.get('LowestPrice',q.get('Low')))}
    if '0050' not in quotes or len(quotes)<1600:raise ValueError('market quote coverage incomplete')
    root.mkdir(parents=True,exist_ok=True)
    daily=root/(str(today)+'.json')
    if not daily.exists():daily.write_text(json.dumps(quotes,ensure_ascii=False))
def run(today,baseline=False):
    with cf.ThreadPoolExecutor(max_workers=3) as ex:
        fs={k:ex.submit(get,u) for k,u in U.items()}
        # Archive independent successful feeds even when another feed fails.
        d={k:fs[k].result() for k in ('twq','otq')}
        if not baseline:store_market_quotes(P/'market',today,d)
        d.update({k:fs[k].result() for k in ('twr','otr')})
        if all(isinstance(d[k],list) and len(d[k])>=700 for k in ('twr','otr')):
            save_revenue_observations(P/'snapshots',dt.datetime.now(ZoneInfo('Asia/Taipei')),{'tw':d['twr'],'ot':d['otr']})
        d.update({k:f.result() for k,f in fs.items() if k not in d})
    for k,v in d.items():
        if not isinstance(v,list) or len(v)<(0 if k.endswith('d') else 700):raise ValueError('feed incomplete '+k)
    dates={roc(r['Date']) for k in ['twq','otq','twv','otv','oti'] for r in d[k]}
    if len(dates)!=1:raise ValueError('inconsistent dates '+str(dates))
    day=dates.pop()
    if day>today or (not baseline and day!=today) or (today-day).days>7:raise ValueError('stale daily data '+str(day))
    inst_url='https://www.twse.com.tw/rwd/zh/fund/T86?date='+day.strftime('%Y%m%d')+'&selectType=ALLBUT0999&response=json'
    raw=get(inst_url)
    if raw.get('stat')!='OK' or raw.get('date')!=day.strftime('%Y%m%d') or len(raw.get('data',[]))<700:raise ValueError('TW institutional stale or incomplete')
    f=raw['fields'];a=f.index('外陸資買賣超股數(不含外資自營商)');b=f.index('投信買賣超股數')
    insts={'tw':{str(r[0]):(n(r[a]),n(r[b])) for r in raw['data']},'ot':{code(r):(n(r.get('Foreign Investors include Mainland Area Investors (Foreign Dealers excluded)-Difference')),n(r.get('SecuritiesInvestmentTrustCompanies-Difference'))) for r in d['oti']}}
    counts=Counter();coverage={};rows=[];months=Counter();quarters=Counter();peers=defaultdict(list);previous={}
    minmonth=prior(today) if today.day>10 else prior(today.replace(day=1)-dt.timedelta(days=1))
    maxmonth=prior(today)
    minquarter=(today.year,3) if (today.month,today.day)>=(11,15) else (today.year,2) if (today.month,today.day)>=(8,15) else (today.year,1) if (today.month,today.day)>=(5,16) else (today.year-1,4) if (today.month,today.day)>=(4,1) else (today.year-1,3)
    for m in ['tw','ot']:
        master,q,r,f,v=[ix(d[m+x]) for x in ['m','q','r','f','v']]; inst=insts[m]
        dis={code(x) for x in d[m+'d']}
        universe=set(master)&set(q);general=universe&set(f);joined=general&set(r)&set(v)&set(inst)
        core=general&set(r)&set(v)
        # Institution feed may omit securities. Exclude absent rows, never impute zero.
        if len(universe)<.85*len(master) or len(general)<.8*len(universe) or len(core)<.95*len(general) or len(joined)<.80*len(core):raise ValueError(f'market join coverage inadequate {m}: master={len(master)} quoted={len(universe)} general={len(general)} core={len(core)} joined={len(joined)}')
        coverage[m]=dict(ordinary=len(master),quoted=len(universe),general_financial=len(general),core=len(core),institution_missing=len(core)-len(joined),joined=len(joined))
        counts['universe']+=len(master);counts['general']+=len(general);counts['missing_join']+=len(general)-len(joined)
        for c in sorted(core):
            pe=n(v[c].get('PEratio',v[c].get('PriceEarningRatio')))
            if pe is not None and pe>0:peers[r[c]['產業別']].append(pe)
        for c in sorted(joined):
            p,s,g,w=q[c],r[c],f[c],v[c];mon=ym(s['資料年月']);months[str(mon)]+=1
            quarter=(int(g.get('年度',g.get('Year')))+1911,int(g.get('季別',g.get('Season'))));quarters[str(quarter)]+=1
            if not minmonth<=mon<=maxmonth:counts['stale_month']+=1;continue
            if quarter<minquarter:counts['stale_fin']+=1;continue
            close=n(p.get('ClosingPrice',p.get('Close')));change=n(p.get('Change'));value=n(p.get('TradeValue',p.get('TransactionAmount')));vol=n(p.get('TradeVolume',p.get('TradingShares')))
            rev,last,ytd,lytd=[n(s[k]) for k in ['營業收入-當月營收','營業收入-去年當月營收','累計營業收入-當月累計營收','累計營業收入-去年累計營收']]
            yoy=pct(rev,last);prev=pct(ytd-rev,lytd-last) if mon[1]>1 and None not in (rev,last,ytd,lytd) else None
            if mon[1]==1:
                key=f'{mon[0]-1}12'
                if key not in previous:previous[key]=previous_revenue_asof(P/'snapshots',key,today)
                prev=previous[key].get(c)
            sales,op,eps=[n(g.get(k)) for k in ['營業收入','營業利益（損失）','基本每股盈餘（元）']];pe=n(w.get('PEratio',w.get('PriceEarningRatio')));foreign,trust=inst[c]
            if None in (close,change,value,vol,yoy,prev,sales,op,eps,pe,foreign,trust) or min(close,vol,sales,close-change)<=0:counts['missing_metric']+=1;continue
            rows.append(dict(code=c,name=s['公司名稱'],market=m,industry=s['產業別'],close=close,turnover=value,yoy=yoy,prior_growth=prev,acceleration=yoy-prev,margin=op/sales*100,eps=eps,pe=pe,flow_pct=(foreign+trust)/vol*100,day_return=change/(close-change)*100,disposition=c in dis,month='%04d-%02d'%mon,quarter='%dQ%d'%quarter))
    if counts['stale_month']+counts['stale_fin']>.15*counts['general'] or len(rows)<.65*counts['general']:raise ValueError('fundamental/metric coverage incomplete '+str(counts))
    counts['measured']=len(rows)
    passed=[]
    for x in rows:
        med=statistics.median(peers[x['industry']]) if len(peers[x['industry']])>=5 else None;x['peer_pe']=med
        if x['turnover']<100_000_000:k='liquidity'
        elif x['disposition']:k='disposition'
        elif x['yoy']<15 or x['acceleration']<10:k='revenue_acceleration'
        elif x['margin']<5 or x['eps']<=0:k='profitability'
        elif med is None or not 0<x['pe']<=min(35,1.2*med):k='valuation'
        elif x['flow_pct']<1:k='institutional_flow'
        elif not -4<=x['day_return']<=4:k='price_overreaction'
        else:
            x['score']=round(35*min(x['acceleration']/50,1)+25*min(x['yoy']/70,1)+20*min(x['margin']/25,1)+10*min(x['flow_pct']/15,1)+10*min(med/x['pe'],1),2)
            passed.append(x);continue
        counts[k]+=1
    passed.sort(key=lambda x:(-x['score'],x['code']));selected=[];seen=set()
    for x in passed:
        if x['industry'] not in seen:
            selected.append(x);seen.add(x['industry'])
        if len(selected)==5:break
    return dict(version='FA-v1.0' ,asof=str(today),quote_date=str(day),coverage=coverage,months=dict(months),quarters=dict(quarters),counts=dict(counts),qualified_count=len(passed),selected=selected,qualified=passed,sources={**U,'twi':inst_url})
if __name__=='__main__':
    p=argparse.ArgumentParser();p.add_argument('--baseline',action='store_true');args=p.parse_args();today=dt.datetime.now(ZoneInfo('Asia/Taipei')).date()
    try:
        out=run(today,args.baseline);(P/'reports').mkdir(exist_ok=True);path=P/'reports'/(str(today)+('-baseline' if args.baseline else '')+'.json')
        if not path.exists():path.write_text(json.dumps(out,ensure_ascii=False,indent=2))
        print(json.dumps(out,ensure_ascii=False))
    except Exception as e:
        print(json.dumps(dict(status='data_error',asof=str(today),reason=str(e)),ensure_ascii=False));raise SystemExit(2)
