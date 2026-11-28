from flask import Flask, jsonify, send_from_directory, request, session, abort
from pathlib import Path
from datetime import datetime, timezone, timedelta
import os, requests, json, sqlite3, hashlib, hmac, secrets, re, logging
from functools import wraps
from parse_data import extract

BASE=Path(__file__).resolve().parent
app=Flask(__name__,static_folder=None)
app.secret_key=os.getenv('SECRET_KEY') or secrets.token_hex(32)
app.config.update(SESSION_COOKIE_HTTPONLY=True, SESSION_COOKIE_SAMESITE='Lax', SESSION_COOKIE_SECURE=bool(os.getenv('RENDER')))
app.config['MAX_CONTENT_LENGTH']=500*1024
API='https://api.kcisa.kr/openapi/service/rest/meta/KSClost'
DATABASE_URL=os.getenv('DATABASE_URL','').strip()
IS_RENDER=bool(os.getenv('RENDER'))
MAX_POSTS=500
POST_RETENTION_DAYS=90
CATEGORIES=['지갑','휴대전화','가방','전자기기','의류','열쇠','귀금속','서류','기타']

def connect():
    if DATABASE_URL:
        import psycopg
        return psycopg.connect(DATABASE_URL)
    if IS_RENDER:
        raise RuntimeError('DATABASE_URL_NOT_CONFIGURED')
    return sqlite3.connect(str(BASE/'posts.sqlite3'))

def sql(statement):
    return statement.replace('?', '%s') if DATABASE_URL else statement

from threading import Lock
_db_ready=False
_db_lock=Lock()
def setup_db():
    global _db_ready
    if _db_ready:return
    with _db_lock:
        if _db_ready:return
        _setup_db()
        _db_ready=True

def _setup_db():
    with connect() as con:
        con.execute('''CREATE TABLE IF NOT EXISTS posts (id TEXT PRIMARY KEY, kind TEXT NOT NULL, title TEXT NOT NULL, category TEXT NOT NULL, place TEXT NOT NULL, region TEXT NOT NULL, detail TEXT NOT NULL, event_date TEXT, lat REAL, lng REAL, created_at TEXT NOT NULL, secret_salt TEXT NOT NULL, secret_hash TEXT NOT NULL)''')
        # Add optional image column to existing SQLite/Neon databases without losing posts.
        if DATABASE_URL:
            con.execute('ALTER TABLE posts ADD COLUMN IF NOT EXISTS photo TEXT')
            con.execute('ALTER TABLE posts ADD COLUMN IF NOT EXISTS concert_id TEXT')
        else:
            cols=[row[1] for row in con.execute('PRAGMA table_info(posts)').fetchall()]
            if 'photo' not in cols:con.execute('ALTER TABLE posts ADD COLUMN photo TEXT')
            if 'concert_id' not in cols:con.execute('ALTER TABLE posts ADD COLUMN concert_id TEXT')
        if DATABASE_URL:
            con.execute('ALTER TABLE posts ADD COLUMN IF NOT EXISTS owner TEXT')
            con.execute('ALTER TABLE posts ADD COLUMN IF NOT EXISTS completed INTEGER DEFAULT 0')
        else:
            if 'owner' not in cols:con.execute('ALTER TABLE posts ADD COLUMN owner TEXT')
            if 'completed' not in cols:con.execute('ALTER TABLE posts ADD COLUMN completed INTEGER DEFAULT 0')
        con.execute('CREATE TABLE IF NOT EXISTS reports (id TEXT PRIMARY KEY, post_id TEXT NOT NULL, reporter TEXT NOT NULL, reason TEXT NOT NULL, status TEXT NOT NULL, UNIQUE(post_id,reporter))')
        con.execute('CREATE TABLE IF NOT EXISTS users (username TEXT PRIMARY KEY, password_hash TEXT NOT NULL)')
        con.execute('''CREATE TABLE IF NOT EXISTS concerts (id TEXT PRIMARY KEY, title TEXT NOT NULL, venue TEXT NOT NULL, date TEXT NOT NULL, end_date TEXT NOT NULL, time TEXT, description TEXT, created_at TEXT NOT NULL, secret_salt TEXT NOT NULL, secret_hash TEXT NOT NULL)''')
        con.execute(sql('DELETE FROM posts WHERE category=?'), ('미아',))
        con.commit()

def db_route(fn):
    @wraps(fn)
    def wrapper(*args, **kwargs):
        try:
            setup_db()
            return fn(*args, **kwargs)
        except Exception as exc:
            app.logger.exception('Community database request failed')
            if str(exc) == 'DATABASE_URL_NOT_CONFIGURED':
                return jsonify(error='게시판 데이터베이스가 연결되지 않았습니다. Render Environment에 DATABASE_URL을 설정하세요.'),503
            return jsonify(error='게시판 데이터베이스에 연결할 수 없습니다. Render Logs 및 Neon 연결 상태를 확인하세요.'),503
    return wrapper

@app.route('/api/health/db')
def db_health():
    try:
        setup_db()
        with connect() as con:
            con.execute('SELECT 1').fetchone()
        return jsonify(ok=True, database='postgresql' if DATABASE_URL else 'sqlite')
    except Exception:
        app.logger.exception('Database health check failed')
        return jsonify(ok=False,error='데이터베이스 연결 또는 초기화 실패'),503

@app.route('/')
def index():return send_from_directory(BASE,'index.html')

@app.route('/api/items')
def items():return jsonify(json.loads((BASE/'data.json').read_text(encoding='utf-8')))

@app.route('/api/refresh',methods=['POST'])
def refresh():
    # Public refresh disabled to avoid abuse and ephemeral file writes in production.
    return jsonify(error='공개 서버에서는 API 새로고침을 비활성화했습니다. 관리자 전용 갱신 작업을 별도로 구성하세요.'),403

def prune_posts(con):
    """Remove expired posts and cap retained community posts; KCISA data is untouched."""
    cutoff=(datetime.now(timezone.utc)-timedelta(days=POST_RETENTION_DAYS)).isoformat()
    con.execute(sql('DELETE FROM posts WHERE created_at < ?'), (cutoff,))
    # Deterministic order with ID tie breaker; portable SQLite/PostgreSQL SQL.
    con.execute(sql('DELETE FROM posts WHERE id NOT IN (SELECT id FROM posts ORDER BY created_at DESC, id DESC LIMIT ?)'),(MAX_POSTS,))


def public_post(row):
    keys=['id','kind','title','category','place','region','detail','event_date','lat','lng','created_at','photo','concert_id']
    return dict(zip(keys,row[:len(keys)]))

@app.route('/api/posts',methods=['GET'])
@db_route
def list_posts():
    with connect() as con:
        prune_posts(con)
        con.commit()
        rows=con.execute('SELECT id,kind,title,category,place,region,detail,event_date,lat,lng,created_at,photo,concert_id,owner,completed FROM posts ORDER BY created_at DESC, id DESC LIMIT 500').fetchall()
    return jsonify([dict(public_post(r), mine=bool(session.get("user") and r[13]==session.get("user")), completed=bool(r[14])) for r in rows])

@app.route('/api/posts',methods=['POST'])
@db_route
def add_post():
    d=request.get_json(silent=True) or {}
    kind=str(d.get('kind',''))
    if kind not in ['분실','습득']:return jsonify(error='분실 또는 습득을 선택하세요.'),400
    category=str(d.get('category',''))
    if category not in CATEGORIES:return jsonify(error='올바른 카테고리를 선택하세요.'),400
    fields={k:str(d.get(k,'')).strip() for k in ['title','place','region','detail','event_date','password']}
    if not fields['title'] or not fields['place'] or not fields['region']:return jsonify(error='제목, 장소, 지역은 필수입니다.'),400
    if any(len(fields[k])>maxlen for k,maxlen in [('title',100),('place',120),('region',80),('detail',1000),('password',100)]):return jsonify(error='입력 길이를 줄여주세요.'),400
    try:
        date=fields['event_date']
        if date:datetime.strptime(date,'%Y-%m-%d')
        lat=float(d['lat']) if d.get('lat') is not None else None
        lng=float(d['lng']) if d.get('lng') is not None else None
        if (lat is None)!=(lng is None) or (lat is not None and not (-90<=lat<=90 and -180<=lng<=180)):raise ValueError()
    except (ValueError,TypeError):return jsonify(error='날짜 또는 좌표가 올바르지 않습니다.'),400
    photo=d.get('photo') or None
    if photo is not None:
        if not isinstance(photo,str) or len(photo)>300000 or not re.fullmatch(r'data:image/(?:jpeg|png|webp);base64,[A-Za-z0-9+/]+={0,2}',photo):
            return jsonify(error='사진 형식이 올바르지 않거나 너무 큽니다.'),400
    concert_id=str(d.get('concert_id','')).strip()[:100]
    if concert_id and not valid_concert_id(concert_id):return jsonify(error='선택한 공연을 찾을 수 없습니다.'),400
    salt=secrets.token_hex(16)
    hashed=secrets.token_hex(32)
    uid=secrets.token_hex(12)
    values=(uid,kind,fields['title'],category,fields['place'],fields['region'],fields['detail'],date,lat,lng,datetime.now(timezone.utc).isoformat(),salt,hashed,photo,concert_id,session["user"])
    with connect() as con:
        con.execute(sql('INSERT INTO posts (id,kind,title,category,place,region,detail,event_date,lat,lng,created_at,secret_salt,secret_hash,photo,concert_id,owner) VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)'),values)
        prune_posts(con)
        con.commit()
    return jsonify(id=uid),201

@app.route('/api/posts/<uid>',methods=['PUT'])
@db_route
def edit_post(uid):
    d=request.get_json(silent=True) or {}
    password=str(d.get('password',''))
    with connect() as con:
        row=con.execute(sql('SELECT owner FROM posts WHERE id=?'),(uid,)).fetchone()
        if not row:return jsonify(error='게시글이 없습니다.'),404
        if not session.get('admin') and (not row[0] or row[0]!=session.get('user')):return jsonify(error='본인 게시물만 관리할 수 있습니다.'),403
        kind=str(d.get('kind','')).strip()
        category=str(d.get('category','')).strip()
        if kind not in ('분실','습득') or category not in CATEGORIES:
            return jsonify(error='게시물 종류 또는 카테고리를 확인하세요.'),400
        vals={k:str(d.get(k,'')).strip() for k in ('title','place','region','detail','event_date')}
        if not vals['title'] or not vals['place'] or not vals['region']:return jsonify(error='제목, 지역, 장소는 필수입니다.'),400
        if any(len(vals[k])>n for k,n in [('title',100),('place',120),('region',80),('detail',1000)]):return jsonify(error='입력 글자 수를 줄여주세요.'),400
        try:
            if vals['event_date']:datetime.strptime(vals['event_date'],'%Y-%m-%d')
            lat=float(d['lat']) if d.get('lat') is not None else None
            lng=float(d['lng']) if d.get('lng') is not None else None
            if (lat is None)!=(lng is None) or (lat is not None and not (-90<=lat<=90 and -180<=lng<=180)):raise ValueError()
        except (ValueError,TypeError):return jsonify(error='날짜 또는 좌표를 확인하세요.'),400
        photo=d.get('photo') or None
        if photo is not None and (not isinstance(photo,str) or len(photo)>300000 or not re.fullmatch(r'data:image/(?:jpeg|png|webp);base64,[A-Za-z0-9+/]+={0,2}',photo)):
            return jsonify(error='사진 형식 또는 크기가 올바르지 않습니다.'),400
        concert_id=str(d.get('concert_id','')).strip()[:100]
        if concert_id and not valid_concert_id(concert_id):return jsonify(error='선택한 공연을 찾을 수 없습니다.'),400
        con.execute(sql('UPDATE posts SET kind=?,title=?,category=?,place=?,region=?,detail=?,event_date=?,lat=?,lng=?,photo=?,concert_id=? WHERE id=?'),
            (kind,vals['title'],category,vals['place'],vals['region'],vals['detail'],vals['event_date'],lat,lng,photo,concert_id,uid))
        con.commit()
    return jsonify(ok=True,id=uid)

@app.route('/api/posts/<uid>',methods=['DELETE'])
@db_route
def delete_post(uid):
    d=request.get_json(silent=True) or {}
    password=str(d.get('password',''))
    with connect() as con:
        row=con.execute(sql('SELECT owner FROM posts WHERE id=?'),(uid,)).fetchone()
        if not row:return jsonify(error='게시글이 없습니다.'),404
        if not session.get('admin') and (not row[0] or row[0]!=session.get('user')):return jsonify(error='본인 게시물만 관리할 수 있습니다.'),403
        con.execute(sql('DELETE FROM posts WHERE id=?'),(uid,))
        con.commit()
    return jsonify(ok=True)


def official_concerts():
    try:return json.loads((BASE/'events.json').read_text(encoding='utf-8')).get('events',[])
    except Exception:return []

def valid_concert_id(uid):
    if any(str(x.get('id'))==uid for x in official_concerts()):return True
    with connect() as con:
        return con.execute(sql('SELECT 1 FROM concerts WHERE id=?'),(uid,)).fetchone() is not None

@app.route('/api/concerts',methods=['GET'])
@db_route
def list_concerts():
    with connect() as con:
        rows=con.execute('SELECT id,title,venue,date,end_date,time,description,created_at FROM concerts ORDER BY date DESC, created_at DESC LIMIT 200').fetchall()
    return jsonify([dict(id=r[0],title=r[1],venue=r[2],date=r[3],end_date=r[4],time=r[5],description=r[6],created_at=r[7],source='사용자 등록 (미검증)',verified=False) for r in rows])

@app.route('/api/concerts',methods=['POST'])
@db_route
def add_concert():
    d=request.get_json(silent=True) or {}
    fields={k:str(d.get(k,'')).strip() for k in ['title','venue','date','end_date','time','description','password']}
    if not all(fields[k] for k in ['title','venue','date','password']):return jsonify(error='공연명, 공연장, 시작일, 삭제 비밀번호를 입력하세요.'),400
    if len(fields['password'])<6:return jsonify(error='비밀번호는 6자 이상이어야 합니다.'),400
    for k,n in [('title',120),('venue',100),('time',120),('description',700),('password',100)]:
        if len(fields[k])>n:return jsonify(error='입력 길이를 줄여주세요.'),400
    try:
        start=datetime.strptime(fields['date'],'%Y-%m-%d').date()
        end=datetime.strptime(fields['end_date'] or fields['date'],'%Y-%m-%d').date()
        if end<start:return jsonify(error='종료일은 시작일보다 빠를 수 없습니다.'),400
    except ValueError:return jsonify(error='공연 날짜가 올바르지 않습니다.'),400
    uid='user-'+secrets.token_hex(10)
    salt=secrets.token_hex(16)
    hashed=hashlib.pbkdf2_hmac('sha256',fields['password'].encode(),bytes.fromhex(salt),210000).hex()
    with connect() as con:
        con.execute(sql('INSERT INTO concerts (id,title,venue,date,end_date,time,description,created_at,secret_salt,secret_hash) VALUES (?,?,?,?,?,?,?,?,?,?)'),(uid,fields['title'],fields['venue'],fields['date'],fields['end_date'] or fields['date'],fields['time'],fields['description'],datetime.now(timezone.utc).isoformat(),salt,hashed))
        con.commit()
    return jsonify(id=uid),201

@app.route('/api/concerts/<uid>',methods=['DELETE'])
@db_route
def delete_concert(uid):
    d=request.get_json(silent=True) or {}
    with connect() as con:
        row=con.execute(sql('SELECT secret_salt,secret_hash FROM concerts WHERE id=?'),(uid,)).fetchone()
        if not row:return jsonify(error='공연 게시물이 없습니다.'),404
        candidate=hashlib.pbkdf2_hmac('sha256',str(d.get('password','')).encode(),bytes.fromhex(row[0]),210000).hex()
        if not hmac.compare_digest(candidate,row[1]):return jsonify(error='삭제 비밀번호가 다릅니다.'),403
        # Retain references in lost-property posts as text IDs; no cascading delete of posts.
        con.execute(sql('DELETE FROM concerts WHERE id=?'),(uid,))
        con.commit()
    return jsonify(ok=True)


# 공연별 유실물 추적: 개인 입력은 저장하지 않고 요청 시에만 비교합니다.
TRACKING_SYNONYMS={
 '지갑':['지갑','카드지갑','반지갑','장지갑','머니클립','wallet'],
 '휴대폰':['휴대전화','휴대폰','핸드폰','스마트폰','아이폰','갤럭시','전화기'],
 '가방':['가방','백팩','크로스백','숄더백','에코백'],
 '굿즈':['굿즈','응원봉','포토카드','슬로건'],
 '열쇠':['열쇠','키링','차키','자동차키'],
 '전자기기':['전자기기','이어폰','에어팟','버즈','워치','시계'],
 '기타':[]
}

def tracking_terms(category, feature):
    return TRACKING_SYNONYMS.get(category, [category]) + [x for x in re.findall(r'[가-힣A-Za-z0-9]+',feature.lower()) if len(x)>=2][:4]

def tracking_score(text, category, feature, venue, place, record_date, lost_date, concert_id='', record_concert=''):
    hay=str(text or '').lower()
    terms=tracking_terms(category,feature)
    category_hit=category=='기타' or any(t.lower() in hay for t in TRACKING_SYNONYMS.get(category,[category]))
    feature_terms=[t for t in re.findall(r'[가-힣A-Za-z0-9]+',feature.lower()) if len(t)>=2][:4]
    feature_hit=bool(feature_terms) and any(t in hay for t in feature_terms)
    venue_hit=bool(venue) and venue.lower() in hay
    place_hit=bool(place) and any(t in hay for t in [place.lower(),place.lower().replace('공연장 ','')])
    concert_hit=bool(concert_id and record_concert and concert_id==record_concert)
    date_hit=bool(record_date and lost_date and record_date>=lost_date and record_date<= (datetime.strptime(lost_date,'%Y-%m-%d')+timedelta(days=30)).strftime('%Y-%m-%d'))
    # 날짜가 분실 전이면 제외, 단 기록 날짜가 없으면 날짜 점수는 부여하지 않음
    if record_date and lost_date and record_date<lost_date:return None
    if not category_hit:return None
    score=30+(25 if (venue_hit or place_hit) else 0)+(20 if date_hit else 0)+(15 if feature_hit else 0)+(10 if concert_hit else 0)
    reasons=['물품 종류 유사']
    if venue_hit or place_hit:reasons.append('장소 관련')
    if date_hit:reasons.append('습득 날짜 범위 일치')
    if feature_hit:reasons.append('특징 유사')
    if concert_hit:reasons.append('동일 공연 등록')
    return {'score':score,'reasons':reasons}

@app.route('/api/tracking/search',methods=['POST'])
def tracking_search():
    d=request.get_json(silent=True) or {}
    category=str(d.get('category','')).strip()
    concert_id=str(d.get('concert_id','')).strip()[:100]
    lost_date=str(d.get('lost_date','')).strip()
    place=str(d.get('place','')).strip()[:100]
    feature=str(d.get('feature','')).strip()[:100]
    if category not in TRACKING_SYNONYMS:return jsonify(error='물품 종류를 선택하세요.'),400
    if not concert_id or not valid_concert_id(concert_id):return jsonify(error='공연을 선택하세요.'),400
    try:datetime.strptime(lost_date,'%Y-%m-%d')
    except ValueError:return jsonify(error='관람 날짜를 정확히 입력하세요.'),400
    concert=next((e for e in official_concerts() if str(e.get('id'))==concert_id),None)
    if concert is None:
        with connect() as con:
            row=con.execute(sql('SELECT title,venue,date,end_date FROM concerts WHERE id=?'),(concert_id,)).fetchone()
        if not row:return jsonify(error='공연 정보를 찾을 수 없습니다.'),404
        concert={'id':concert_id,'title':row[0],'venue':row[1],'date':row[2],'end_date':row[3]}
    if concert.get('date') and not (concert['date']<=lost_date<=(concert.get('end_date') or concert['date'])):
        return jsonify(error='관람 날짜가 선택한 공연 기간에 포함되지 않습니다.'),400
    venue=str(concert.get('venue',''))
    results=[]
    try:
      with connect() as con:
        rows=con.execute("SELECT id,kind,title,category,place,region,detail,event_date,concert_id FROM posts WHERE kind='습득' AND category!='미아' ORDER BY created_at DESC LIMIT 500").fetchall()
    except Exception:
        rows=[]
    for r in rows:
        uid,kind,title,cat,found_place,region,detail,date,related=r
        text=' '.join([title,cat,found_place,region,detail])
        match=tracking_score(text,category,feature,venue,place,date,lost_date,concert_id,related)
        if match:results.append(dict(source='community',id=uid,title=title,place=found_place,date=date,**match))
    try:
        records=json.loads((BASE/'data.json').read_text(encoding='utf-8')).get('records',[])
    except Exception:records=[]
    for item in records[:3000]:
        title=str(item.get('name',''))
        found_place=str(item.get('place',''))
        date=str(item.get('date',''))
        text=' '.join(str(item.get(k,'') or '') for k in ['name','place','feature','note','center'])
        match=tracking_score(text,category,feature,venue,place,date,lost_date)
        if match:results.append(dict(source='kcisa',id=str(item.get('id','')),title=title,place=found_place,date=date,**match))
    results.sort(key=lambda x:(x['score'],x['date'] or ''),reverse=True)
    return jsonify(concert={'id':concert_id,'title':concert['title'],'venue':venue},candidates=results[:20],total_matches=len(results),guidance=['공연장 출입구 및 마지막 이동 경로를 우선 확인하세요.','공연장 내 분실물은 공연 주최·주관사에 보관 여부를 문의하세요.','공공 유실물은 경찰청 LOST112에서도 확인하세요.'],note='일치 점수는 검색 우선순위이며 실제 소유권이나 보관 여부를 보증하지 않습니다.')

@app.route('/api/chat',methods=['POST'])
def chat():
    message=str((request.get_json(silent=True) or {}).get('message',''))[:500]
    stop={'잃어버렸어요','잃어버렸어','찾아주세요','찾아줘','분실했어요','저는','제가','어제','오늘','있나요'}
    terms=[]
    for word in re.findall(r'[가-힣A-Za-z0-9]+',message):
        if word in stop: continue
        word=re.sub(r'(에서는|에서|으로|을|를|은|는|에)$','',word)
        if len(word)>1 and word not in terms: terms.append(word)
    return jsonify(terms=terms[:8],ai=False,reply='키워드 기반 관련 후보입니다. 일치 여부를 직접 확인하세요.')

@app.route('/<name>')
def asset(name):
    if name not in {'events.json','data.json','theme.css','fesfind-logo.svg','index.html'}: abort(404)
    return send_from_directory(BASE,name)

from werkzeug.security import generate_password_hash, check_password_hash
@app.before_request
def protect():
    if request.method in ('POST','PUT','DELETE'):
        origin=request.headers.get('Origin')
        if origin and origin.rstrip('/')!=request.host_url.rstrip('/').replace('http://','https://',1) and origin.rstrip('/')!=request.host_url.rstrip('/'):
            return jsonify(error='허용되지 않은 요청'),403
        if request.path.startswith(('/api/posts','/api/concerts')) and not session.get('user'):
            return jsonify(error='로그인 후 이용하세요.'),401
@app.route('/api/account',methods=['GET','POST'])
@db_route
def account():
    if request.method=='GET': return jsonify(user=session.get('user'),admin=bool(session.get('admin')))
    d=request.get_json(silent=True) or {}; action=d.get('action'); user=str(d.get('username','')).strip(); pw=str(d.get('password',''))
    if action=='logout': session.clear();return jsonify(ok=True)
    if not re.fullmatch(r'[A-Za-z0-9_]{4,32}',user) or not 10<=len(pw)<=128: return jsonify(error='아이디 영문/숫자 4~32자, 비밀번호 10~128자'),400
    admin_name=os.getenv('ADMIN_USERNAME','admin'); admin_hash=os.getenv('ADMIN_PASSWORD_HASH','')
    with connect() as con:
        row=con.execute(sql('SELECT password_hash FROM users WHERE username=?'),(user,)).fetchone()
        if action=='register':
            if row or user==admin_name:return jsonify(error='사용할 수 없는 아이디'),409
            con.execute(sql('INSERT INTO users VALUES (?,?)'),(user,generate_password_hash(pw)));con.commit()
        elif action=='login':
            is_admin=user==admin_name and bool(admin_hash) and check_password_hash(admin_hash,pw)
            if not is_admin and (not row or not check_password_hash(row[0],pw)):return jsonify(error='로그인 실패'),401
            session.clear();session.update(user=user,admin=bool(is_admin));return jsonify(ok=True,user=user,admin=bool(is_admin))
        else:return jsonify(error='잘못된 요청'),400
    return jsonify(ok=True)
@app.route('/api/posts/<uid>/status',methods=['POST'])
@db_route
def post_status(uid):
    with connect() as con:
        row=con.execute(sql('SELECT owner FROM posts WHERE id=?'),(uid,)).fetchone()
        if not row:return jsonify(error='게시물이 없습니다.'),404
        if not session.get('admin') and row[0]!=session.get('user'):return jsonify(error='권한 없음'),403
        con.execute(sql('UPDATE posts SET completed=? WHERE id=?'),(int(bool((request.get_json(silent=True) or {}).get('completed'))),uid));con.commit()
    return jsonify(ok=True)
@app.route('/api/posts/<uid>/report',methods=['POST'])
@db_route
def report_post(uid):
    reason=str((request.get_json(silent=True) or {}).get('reason','')).strip()
    if reason not in ['허위 정보','개인정보 노출','광고 및 도배','부적절한 내용','사기 의심','기타']:return jsonify(error='신고 사유를 선택하세요.'),400
    with connect() as con:
        row=con.execute(sql('SELECT owner FROM posts WHERE id=?'),(uid,)).fetchone()
        if not row:return jsonify(error='게시물이 없습니다.'),404
        if row[0]==session.get('user'):return jsonify(error='본인 게시물은 신고할 수 없습니다.'),400
        con.execute(sql('INSERT INTO reports VALUES (?,?,?,?,?) ON CONFLICT(post_id,reporter) DO NOTHING'),(secrets.token_hex(12),uid,session['user'],reason,'대기'));con.commit()
    return jsonify(ok=True)
@app.route('/api/admin',methods=['GET','POST'])
@db_route
def admin():
    if not session.get('admin'):return jsonify(error='관리자 권한 필요'),403
    with connect() as con:
        if request.method=='POST':
            d=request.get_json(silent=True) or {};
            if d.get('kind')=='report':
                con.execute(sql('UPDATE reports SET status=? WHERE id=?'),('처리 완료',str(d.get('id',''))));con.commit();return jsonify(ok=True)
            table={'post':'posts','concert':'concerts','user':'users'}.get(d.get('kind'))
            if not table:return jsonify(error='잘못된 요청'),400
            col='username' if table=='users' else 'id';con.execute(sql(f'DELETE FROM {table} WHERE {col}=?'),(str(d.get('id','')),));con.commit()
        return jsonify(reports=[dict(zip(('id','title','reason','status','post_id'),r)) for r in con.execute("SELECT reports.id,COALESCE(posts.title,'삭제된 게시물'),reason,status,post_id FROM reports LEFT JOIN posts ON posts.id=reports.post_id").fetchall()],posts=[dict(zip(('id','title','kind','category','place','region','detail','event_date','created_at'),r)) for r in con.execute('SELECT id,title,kind,category,place,region,detail,event_date,created_at FROM posts ORDER BY created_at DESC').fetchall()],concerts=[dict(zip(('id','title','venue','date'),r)) for r in con.execute('SELECT id,title,venue,date FROM concerts ORDER BY date DESC').fetchall()],users=[{'id':r[0],'title':r[0]} for r in con.execute('SELECT username FROM users ORDER BY username').fetchall()])
if __name__=='__main__': app.run(host='127.0.0.1',port=5000,debug=False)
