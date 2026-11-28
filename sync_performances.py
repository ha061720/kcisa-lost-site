import json, os, re, hashlib, requests
from pathlib import Path
from bs4 import BeautifulSoup
from datetime import date
BASE=Path(__file__).resolve().parent
URL='https://api.kcisa.kr/openapi/service/rest/meta/KSCperf'
def convert(x):
    text=BeautifulSoup(x.get('description') or '', 'html.parser').get_text(' ',strip=True)
    time=str(x.get('temporalCoverage') or '').strip()
    match=re.search(r'(20\d{2})\s*년\s*(\d{1,2})\s*월\s*(\d{1,2})\s*일',time)
    day=''
    if match:
        try: day=date(*map(int,match.groups())).isoformat()
        except ValueError: pass
    uid='kcisa-'+hashlib.sha256(json.dumps(x,sort_keys=True,ensure_ascii=False).encode()).hexdigest()[:24]
    venue=x.get('spatial') or x.get('subjectKeyword') or ''
    if venue.strip()=='.': venue=x.get('subjectKeyword') or ''
    return dict(id=uid,title=(x.get('title') or '제목 미상').strip(),venue=venue,date=day,end_date=day,time=time if time!='.' else '',description=text,duration=x.get('extent'),registered_at=x.get('regDate'),source='KCISA 공연행사정보',verified=True,archive=True)
def sync(remote=False):
    target=BASE/'events.json'; data=json.loads(target.read_text(encoding='utf-8'))
    seed=json.loads((BASE/'performance_seed.json').read_text(encoding='utf-8'))['response']['body']; rows=seed['items']['item']; total=int(seed['totalCount'])
    if remote:
        key=os.environ['KCISA_PERF_KEY']; rows=[]; page=1
        while True:
            r=requests.get(URL,params={'serviceKey':key,'numOfRows':100,'pageNo':page,'_type':'json'},timeout=30)
            if not r.ok: raise RuntimeError('공연 API HTTP '+str(r.status_code))
            response=r.json()['response']; body=response['body']
            if response['header']['resultCode']!='0000': raise RuntimeError('공연 API 응답 실패')
            batch=body['items']['item']; batch=batch if isinstance(batch,list) else [batch]; total=int(body['totalCount']); rows.extend(batch)
            if len(rows)>=total: break
            if not batch or page>total: raise RuntimeError('불완전한 페이지')
            page+=1
        if len(rows)!=total or len({json.dumps(x,sort_keys=True) for x in rows})!=total: raise RuntimeError('페이지 중복 또는 누락')
    merged={e['id']:e for e in data['events']}; merged.update({e['id']:e for e in map(convert,rows)})
    data.update(events=list(merged.values()),kcisa_reported_total=total,kcisa_loaded=sum(e.get('archive',False) for e in merged.values()))
    tmp=target.with_suffix('.tmp');tmp.write_text(json.dumps(data,ensure_ascii=False,indent=2),encoding='utf-8');tmp.replace(target)
if __name__=='__main__': sync(remote=True)
