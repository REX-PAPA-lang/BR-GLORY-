# REX web panel integration for solo.py
# Uses only Python standard library + aiohttp (already required by solo.py).
import os, json, time, uuid, hmac, hashlib, secrets, sqlite3, asyncio
from pathlib import Path
from aiohttp import web

BASE = Path(__file__).resolve().parent
TEMPLATES = BASE / 'templates'
DB_PATH = Path(os.environ.get('PANEL_DB_PATH', str(BASE / 'panel.db')))
# Default requested by the project owner; Railway ADMIN_PASSWORD can override it.
ADMIN_PASSWORD = os.environ.get('ADMIN_PASSWORD', 'REX-SHADMAN')
COOKIE = 'rex_session'
SESSION_TTL = 60 * 60 * 24 * 14


def _db():
    DB_PATH.parent.mkdir(parents=True, exist_ok=True)
    c = sqlite3.connect(DB_PATH, timeout=20)
    c.row_factory = sqlite3.Row
    c.execute('PRAGMA journal_mode=WAL')
    c.executescript('''
    CREATE TABLE IF NOT EXISTS users(
      id INTEGER PRIMARY KEY AUTOINCREMENT, username TEXT UNIQUE NOT NULL,
      password_hash TEXT NOT NULL, credits INTEGER NOT NULL DEFAULT 12,
      spent INTEGER NOT NULL DEFAULT 0, banned INTEGER NOT NULL DEFAULT 0,
      created REAL NOT NULL, device_id TEXT DEFAULT '',
      password_changed REAL NOT NULL DEFAULT 0
    );
    CREATE TABLE IF NOT EXISTS sessions(token_hash TEXT PRIMARY KEY, username TEXT NOT NULL,
      is_admin INTEGER NOT NULL DEFAULT 0, device_id TEXT DEFAULT '', expires REAL NOT NULL);
    CREATE TABLE IF NOT EXISTS coupons(code TEXT PRIMARY KEY, credits INTEGER NOT NULL,
      max_uses INTEGER NOT NULL, used_by TEXT NOT NULL DEFAULT '[]', created REAL NOT NULL);
    CREATE TABLE IF NOT EXISTS notices(id TEXT PRIMARY KEY, title TEXT NOT NULL,
      message TEXT NOT NULL, created REAL NOT NULL, active INTEGER NOT NULL DEFAULT 1);
    CREATE TABLE IF NOT EXISTS history(id INTEGER PRIMARY KEY AUTOINCREMENT, username TEXT,
      action TEXT, detail TEXT, created REAL NOT NULL);
    CREATE TABLE IF NOT EXISTS device_approvals(id TEXT PRIMARY KEY, username TEXT,
      device_id TEXT, status TEXT DEFAULT 'pending', created REAL NOT NULL);
    CREATE TABLE IF NOT EXISTS device_owners(device_id TEXT PRIMARY KEY, username TEXT,
      created REAL NOT NULL);
    CREATE TABLE IF NOT EXISTS user_guilds(username TEXT NOT NULL, guild_id TEXT NOT NULL,
      region TEXT NOT NULL, count INTEGER NOT NULL, squad_id INTEGER NOT NULL, created REAL NOT NULL);
    ''')
    return c


def _pw_hash(password, salt=None):
    salt = salt or secrets.token_bytes(16)
    digest = hashlib.pbkdf2_hmac('sha256', password.encode(), salt, 240000)
    return salt.hex() + ':' + digest.hex()


def _pw_ok(password, stored):
    try:
        salt_hex, digest_hex = stored.split(':', 1)
        actual = hashlib.pbkdf2_hmac('sha256', password.encode(), bytes.fromhex(salt_hex), 240000).hex()
        return hmac.compare_digest(actual, digest_hex)
    except Exception:
        return False


def _session(request):
    raw = request.cookies.get(COOKIE, '')
    if not raw:
        return None
    digest = hashlib.sha256(raw.encode()).hexdigest()
    with _db() as c:
        row = c.execute('SELECT * FROM sessions WHERE token_hash=? AND expires>?', (digest, time.time())).fetchone()
        if not row:
            return None
        user = c.execute('SELECT * FROM users WHERE username=?', (row['username'],)).fetchone()
        if user and user['banned']:
            c.execute('DELETE FROM sessions WHERE token_hash=?', (digest,))
            return None
        return {'username': row['username'], 'is_admin': bool(row['is_admin']),
                'device_id': row['device_id'], 'user': dict(user) if user else None,
                'token_hash': digest}


def _json(data, status=200):
    return web.json_response(data, status=status)

async def _body(req):
    try:
        d = await req.json()
        return d if isinstance(d, dict) else {}
    except Exception:
        return {}

async def _need_user(req):
    s = _session(req)
    if not s or not s['user']:
        raise web.HTTPUnauthorized(text='Authentication required')
    return s

async def _need_admin(req):
    s = _session(req)
    if not s or not s['is_admin']:
        raise web.HTTPForbidden(text='Admin access required')
    return s


def _set_session(resp, username, is_admin=False, device_id=''):
    raw = secrets.token_urlsafe(36)
    digest = hashlib.sha256(raw.encode()).hexdigest()
    with _db() as c:
        c.execute('INSERT INTO sessions(token_hash,username,is_admin,device_id,expires) VALUES(?,?,?,?,?)',
                  (digest, username, int(is_admin), device_id, time.time()+SESSION_TTL))
    resp.set_cookie(COOKIE, raw, httponly=True, secure=os.environ.get('COOKIE_SECURE','1') != '0',
                    samesite='Lax', max_age=SESSION_TTL, path='/')
    return resp


def _history(username, action, detail=''):
    with _db() as c:
        c.execute('INSERT INTO history(username,action,detail,created) VALUES(?,?,?,?)',
                  (username, action, str(detail)[:500], time.time()))


def _public_account(a):
    # Never send credentials or authentication tokens to browser JavaScript.
    blocked = {'password','pass','token','auth_token','access_token','refresh_token','jwt','session','secret','device_secret'}
    out = {}
    for k, v in dict(a or {}).items():
        if str(k).lower() in blocked or str(k).lower().endswith('_token'):
            continue
        if isinstance(v, (str, int, float, bool)) or v is None:
            out[k] = v
    out['is_paused'] = bool(out.get('is_paused') or str(out.get('status','')).upper() == 'PAUSED')
    return out


def install_panel_routes(app, bot_state, squad_mgr, load_accounts, normalize_region, refresh_profile=None):
    async def page(name):
        async def handler(req):
            file = TEMPLATES / name
            if not file.exists():
                raise web.HTTPNotFound(text='Template not found')
            return web.FileResponse(file)
        return handler

    async def root(req):
        s = _session(req)
        if s and s['is_admin']:
            return web.FileResponse(TEMPLATES/'index.html')
        return web.HTTPFound('/admin-panel')

    async def admin_page(req):
        return web.FileResponse(TEMPLATES/'admin.html')

    async def login_page(req):
        return web.FileResponse(TEMPLATES/'login.html')

    async def dashboard_page(req):
        s = _session(req)
        if not s:
            raise web.HTTPFound('/login')
        return web.FileResponse(TEMPLATES/'dashboard.html')

    async def api_register(req):
        d = await _body(req); username=str(d.get('username','')).strip().lower(); password=str(d.get('password','')); device=str(d.get('device_id',''))[:160]
        if len(username)<3 or len(username)>32 or not username.replace('_','').isalnum(): return _json({'ok':False,'error':'Username must be 3-32 letters, numbers or underscores'},400)
        if len(password)<8: return _json({'ok':False,'error':'Password must be at least 8 characters'},400)
        with _db() as c:
            if device:
                owner=c.execute('SELECT username FROM device_owners WHERE device_id=?',(device,)).fetchone()
                if owner and owner['username'] != username:
                    return _json({'ok':False,'error':'This browser device is already linked to another account'},409)
            try: c.execute('INSERT INTO users(username,password_hash,credits,created,device_id) VALUES(?,?,?,?,?)',(username,_pw_hash(password),12,time.time(),device))
            except sqlite3.IntegrityError: return _json({'ok':False,'error':'Username already exists'},409)
            if device: c.execute('INSERT OR REPLACE INTO device_owners(device_id,username,created) VALUES(?,?,?)',(device,username,time.time()))
        _history(username,'register','New account')
        return _set_session(_json({'ok':True,'credits':12}),username,False,device)

    async def api_login(req):
        d=await _body(req); username=str(d.get('username','')).strip().lower(); password=str(d.get('password','')); device=str(d.get('device_id',''))[:160]
        with _db() as c: u=c.execute('SELECT * FROM users WHERE username=?',(username,)).fetchone()
        if not u or not _pw_ok(password,u['password_hash']): return _json({'ok':False,'error':'Invalid username or password'},401)
        if u['banned']: return _json({'ok':False,'error':'Account banned','banned':True},403)
        with _db() as c:
            owner=c.execute('SELECT username FROM device_owners WHERE device_id=?',(device,)).fetchone() if device else None
            if owner and owner['username'] != username:
                pending=c.execute("SELECT id FROM device_approvals WHERE username=? AND device_id=? AND status='pending'",(username,device)).fetchone()
                if not pending:
                    c.execute('INSERT INTO device_approvals(id,username,device_id,status,created) VALUES(?,?,?,?,?)',(uuid.uuid4().hex[:12],username,device,'pending',time.time()))
                return _json({'ok':False,'error':'This device belongs to another account. An admin approval request was created.'},403)
            c.execute('UPDATE users SET device_id=? WHERE username=?',(device,username))
            if device: c.execute('INSERT OR REPLACE INTO device_owners(device_id,username,created) VALUES(?,?,?)',(device,username,time.time()))
        return _set_session(_json({'ok':True}),username,False,device)

    async def api_admin_login(req):
        d=await _body(req); password=str(d.get('password',''))
        if not ADMIN_PASSWORD:
            return _json({'ok':False,'error':'Set ADMIN_PASSWORD in Railway Variables first'},503)
        if not hmac.compare_digest(password,ADMIN_PASSWORD): return _json({'ok':False,'error':'Invalid admin password'},401)
        # Admin session uses reserved identity and does not require a user row.
        resp=_json({'ok':True}); raw=secrets.token_urlsafe(36); digest=hashlib.sha256(raw.encode()).hexdigest()
        with _db() as c: c.execute('INSERT INTO sessions(token_hash,username,is_admin,device_id,expires) VALUES(?,?,?,?,?)',(digest,'__admin__',1,'admin',time.time()+SESSION_TTL))
        resp.set_cookie(COOKIE,raw,httponly=True,secure=os.environ.get('COOKIE_SECURE','1')!='0',samesite='Lax',max_age=SESSION_TTL,path='/')
        return resp

    async def api_me(req):
        s=_session(req)
        if not s: return _json({'ok':False})
        if s['is_admin']: return _json({'ok':True,'is_admin':True,'username':'admin','credits':0})
        u=s['user']
        with _db() as c: gs=c.execute('SELECT guild_id,region,count,squad_id,created FROM user_guilds WHERE username=? ORDER BY created DESC',(u['username'],)).fetchall()
        return _json({'ok':True,'is_admin':False,'username':u['username'],'credits':u['credits'],'spent':u['spent'],'device_id':s['device_id'],'guilds':[dict(x) for x in gs]})

    async def api_logout(req):
        s=_session(req)
        if s:
            with _db() as c: c.execute('DELETE FROM sessions WHERE token_hash=?',(s['token_hash'],))
        r=_json({'ok':True}); r.del_cookie(COOKIE,path='/'); return r

    async def api_stats(req):
        s=_session(req)
        if not s: return _json({'ok':False,'error':'Login required'},401)
        if s['is_admin']:
            allowed_sids=set(squad_mgr.squads)
        else:
            with _db() as c: allowed_sids={int(x['squad_id']) for x in c.execute('SELECT squad_id FROM user_guilds WHERE username=?',(s['username'],)).fetchall()}
        allowed_uids={uid for sid,sp in squad_mgr.squads.items() if sid in allowed_sids for uid in sp.get('uids',[])}
        accounts=[_public_account(a) for uid,a in bot_state.accounts.items() if s['is_admin'] or uid in allowed_uids]
        raw_logs=list(bot_state.global_logs)[-200:]
        if not s['is_admin']:
            raw_logs=[x for x in raw_logs if any(str(uid) in str(x.get('message',x.get('m',''))) for uid in allowed_uids)]
        logs=[{'time':x.get('time',x.get('t','')),'message':x.get('message',x.get('m','')),'type':x.get('type',x.get('level',x.get('lvl','info')))} for x in raw_logs[-100:]]
        online=sum(1 for a in accounts if str(a.get('status','')).upper() in ('ONLINE','RUNNING','IN_MATCH','PLAYING'))
        total_exp=sum(int(a.get('exp',0) or 0) for a in accounts)
        return _json({'ok':True,'accounts':accounts,'logs':logs,'total_accounts':len(accounts),'total_online':online,
          'total_matches':bot_state.total_matches,'total_matches_started':bot_state.matches_started,
          'total_active_matches':sum(int(a.get('active_matches',0) or 0) for a in accounts),
          'total_glory':total_exp,'total_exp_gained':bot_state.total_exp_gained,
          'uptime':int(time.time()-bot_state.start_time),'exp_per_hour':0,'clans':{},'max_concurrent_matches':0})

    async def api_teams(req):
        s=_session(req)
        if not s: return _json({'ok':False,'error':'Login required'},401)
        teams=[]
        if s['is_admin']:
            allowed_sids=set(squad_mgr.squads)
        else:
            with _db() as c: allowed_sids={int(x['squad_id']) for x in c.execute('SELECT squad_id FROM user_guilds WHERE username=?',(s['username'],)).fetchall()}
        for sid,sp in squad_mgr.squads.items():
            if sid not in allowed_sids: continue
            bots=[_public_account(bot_state.accounts.get(uid,{})) for uid in sp.get('uids',[])]
            cid=next((sp.get('meta',{}).get(uid,{}).get('clan_id','') for uid in sp.get('uids',[]) if sp.get('meta',{}).get(uid,{}).get('clan_id')), '')
            gid=next((sp.get('meta',{}).get(uid,{}).get('guild_id','') for uid in sp.get('uids',[]) if sp.get('meta',{}).get(uid,{}).get('guild_id')), '')
            teams.append({'id':sid,'squad_id':sid,'group_id':sid,'region':sp.get('region','BD'),'uids':sp.get('uids',[]),
              'clan_id':cid or gid,'guild_id':gid,'is_started':bool(sp.get('is_started')),'count':len(sp.get('uids',[])),
              'accounts_count':len(sp.get('uids',[])),'bots_live':bots,
              'active_matches':sum(int(b.get('active_matches',0) or 0) for b in bots),
              'matches_played':sum(int(b.get('matches',0) or 0) for b in bots),
              'total_gained_exp':sum(int(b.get('gained_exp',0) or 0) for b in bots),
              'uptime_seconds':int(time.time()-bot_state.start_time)})
        return _json({'ok':True,'teams':teams})

    async def api_progress(req): return _json({'ok':True,'creating':False,'create_meta':{'step':4,'done':1,'total':1,'stage_text':'Ready'}})

    async def api_user_redeem(req):
        s=await _need_user(req); d=await _body(req); code=str(d.get('code','')).strip().upper()
        with _db() as c:
            cp=c.execute('SELECT * FROM coupons WHERE code=?',(code,)).fetchone()
            if not cp: return _json({'ok':False,'error':'Invalid coupon'},404)
            used=json.loads(cp['used_by'] or '[]')
            if s['username'] in used: return _json({'ok':False,'error':'Coupon already used'},409)
            if len(used)>=cp['max_uses']: return _json({'ok':False,'error':'Coupon usage limit reached'},409)
            used.append(s['username']); c.execute('UPDATE coupons SET used_by=? WHERE code=?',(json.dumps(used),code))
            c.execute('UPDATE users SET credits=credits+? WHERE username=?',(cp['credits'],s['username']))
            u=c.execute('SELECT credits FROM users WHERE username=?',(s['username'],)).fetchone()
        _history(s['username'],'coupon',code)
        return _json({'ok':True,'credits_added':cp['credits'],'new_balance':u['credits']})

    async def api_user_history(req):
        s=await _need_user(req)
        with _db() as c: rows=c.execute('SELECT action,detail,created FROM history WHERE username=? ORDER BY id DESC LIMIT 50',(s['username'],)).fetchall()
        history=[{'action':x['action'],'detail':x['detail'],'guild_name':x['detail'],'guild_id':'','region':'BD','count':1,'at':x['created']} for x in rows]
        return _json({'ok':True,'history':history})

    async def api_change_password(req):
        s=await _need_user(req); d=await _body(req); old=str(d.get('old_password','')); new=str(d.get('new_password',''))
        with _db() as c: u=c.execute('SELECT password_hash FROM users WHERE username=?',(s['username'],)).fetchone()
        if not u or not _pw_ok(old,u['password_hash']): return _json({'ok':False,'error':'Current password is incorrect'},400)
        if len(new)<8: return _json({'ok':False,'error':'New password must be at least 8 characters'},400)
        with _db() as c: c.execute('UPDATE users SET password_hash=?,password_changed=? WHERE username=?',(_pw_hash(new),time.time(),s['username']))
        return _json({'ok':True})

    async def api_notices(req):
        with _db() as c: rows=c.execute('SELECT id,title,message,created FROM notices WHERE active=1 ORDER BY created DESC LIMIT 30').fetchall()
        return _json({'ok':True,'notices':[dict(x) for x in rows]})

    async def api_admin_stats(req):
        await _need_admin(req)
        with _db() as c:
            users=c.execute('SELECT COUNT(*) n,COALESCE(SUM(credits),0) cr,COALESCE(SUM(spent),0) sp FROM users').fetchone()
            coupons=c.execute('SELECT COUNT(*) n FROM coupons').fetchone()['n']
        return _json({'ok':True,'total_users':users['n'],'total_credits':users['cr'],'total_spent':users['sp'],'total_coupons':coupons})

    async def api_admin_users(req):
        await _need_admin(req)
        with _db() as c:
            rows=c.execute('SELECT username,credits,spent,banned,created,device_id FROM users ORDER BY id DESC').fetchall()
            users=[]
            for x in rows:
                u=dict(x); gs=c.execute('SELECT guild_id,region,count,squad_id,created FROM user_guilds WHERE username=? ORDER BY created DESC',(u['username'],)).fetchall()
                u['guilds']=[dict(g) for g in gs]; users.append(u)
        return _json({'ok':True,'users':users})

    async def api_admin_history(req):
        await _need_admin(req)
        with _db() as c: rows=c.execute('SELECT username,action,detail,created FROM history ORDER BY id DESC LIMIT 150').fetchall()
        history=[{'username':x['username'],'action':x['action'],'detail':x['detail'],'guild_name':x['detail'],'guild_id':'','region':'BD','count':1,'at':x['created']} for x in rows]
        return _json({'ok':True,'history':history})

    async def api_admin_create_coupon(req):
        await _need_admin(req); d=await _body(req); code=str(d.get('code','')).strip().upper(); credits=int(d.get('credits',0) or 0); maxu=int(d.get('max_uses',d.get('maxUsers',1)) or 1)
        if not code or credits<1 or credits>100000 or maxu<1 or maxu>100000: return _json({'ok':False,'error':'Invalid coupon values'},400)
        try:
            with _db() as c: c.execute('INSERT INTO coupons(code,credits,max_uses,created) VALUES(?,?,?,?)',(code,credits,maxu,time.time()))
        except sqlite3.IntegrityError: return _json({'ok':False,'error':'Coupon already exists'},409)
        return _json({'ok':True,'code':code,'credits':credits,'max_uses':maxu})

    async def api_admin_coupons(req):
        await _need_admin(req)
        with _db() as c: rows=c.execute('SELECT code,credits,max_uses,used_by,created FROM coupons ORDER BY created DESC').fetchall()
        out=[]
        for x in rows:
            d=dict(x); d['used_by']=json.loads(d['used_by'] or '[]'); d['uses_count']=len(d['used_by']); out.append(d)
        return _json({'ok':True,'coupons':out})

    async def api_admin_add_credits(req):
        await _need_admin(req); d=await _body(req); username=str(d.get('username','')).strip().lower(); amount=int(d.get('amount',0) or 0)
        if amount==0 or abs(amount)>100000: return _json({'ok':False,'error':'Invalid amount'},400)
        with _db() as c:
            c.execute('UPDATE users SET credits=MAX(0,credits+?) WHERE username=?',(amount,username))
            u=c.execute('SELECT credits FROM users WHERE username=?',(username,)).fetchone()
        if not u: return _json({'ok':False,'error':'User not found'},404)
        return _json({'ok':True,'new_balance':u['credits']})

    async def api_admin_ban(req):
        await _need_admin(req); d=await _body(req); username=str(d.get('username','')).strip().lower(); banned=int(bool(d.get('banned',True)))
        with _db() as c:
            cur=c.execute('UPDATE users SET banned=? WHERE username=?',(banned,username))
            if banned: c.execute('DELETE FROM sessions WHERE username=?',(username,))
        return _json({'ok':cur.rowcount>0})

    async def api_admin_notice_create(req):
        await _need_admin(req); d=await _body(req); title=str(d.get('title','')).strip()[:120]; message=str(d.get('message','')).strip()[:2000]
        if not title or not message: return _json({'ok':False,'error':'Title and message required'},400)
        nid=uuid.uuid4().hex[:12]
        with _db() as c: c.execute('INSERT INTO notices(id,title,message,created) VALUES(?,?,?,?)',(nid,title,message,time.time()))
        return _json({'ok':True,'id':nid})

    async def api_admin_notice_dismiss(req):
        await _need_admin(req); d=await _body(req)
        with _db() as c: c.execute('UPDATE notices SET active=0 WHERE id=?',(str(d.get('id','')),))
        return _json({'ok':True})

    async def api_admin_device_approvals(req):
        await _need_admin(req)
        with _db() as c:
            rows=c.execute('SELECT a.*,d.username AS current_owner FROM device_approvals a LEFT JOIN device_owners d ON d.device_id=a.device_id ORDER BY a.created DESC').fetchall()
        return _json({'ok':True,'requests':[dict(x) for x in rows]})

    async def api_admin_device_approval(req):
        await _need_admin(req); d=await _body(req); action=str(d.get('action','')); rid=str(d.get('id',''))
        with _db() as c:
            if action=='clear_all': cur=c.execute('DELETE FROM device_approvals')
            elif action in ('approve','reject'):
                reqrow=c.execute('SELECT username,device_id FROM device_approvals WHERE id=?',(rid,)).fetchone()
                c.execute('UPDATE device_approvals SET status=? WHERE id=?',('approved' if action=='approve' else 'rejected',rid))
                if action=='approve' and reqrow:
                    c.execute('INSERT OR REPLACE INTO device_owners(device_id,username,created) VALUES(?,?,?)',(reqrow['device_id'],reqrow['username'],time.time()))
                    c.execute('UPDATE users SET device_id=? WHERE username=?',(reqrow['device_id'],reqrow['username']))
                cur=None
            elif action == 'delete':
                cur=c.execute('DELETE FROM device_approvals WHERE id=?',(rid,))
            else: return _json({'ok':False,'error':'Invalid action'},400)
        return _json({'ok':True,'removed':cur.rowcount if cur else 0})

    async def api_admin_device_owners(req):
        await _need_admin(req)
        with _db() as c: rows=c.execute('SELECT * FROM device_owners ORDER BY created DESC').fetchall()
        return _json({'ok':True,'devices':[dict(x) for x in rows]})

    async def api_admin_device_owner_delete(req):
        await _need_admin(req); d=await _body(req)
        with _db() as c:
            if d.get('clear_all'): cur=c.execute('DELETE FROM device_owners')
            else: cur=c.execute('DELETE FROM device_owners WHERE device_id=?',(str(d.get('device_id','')),))
        return _json({'ok':True,'removed':cur.rowcount})

    async def api_admin_notice_list(req):
        await _need_admin(req); return await api_notices(req)

    async def api_clan_info(req):
        await _need_user(req)
        cid=req.query.get('clan_id','').strip()
        return _json({'ok':True,'clan_id':cid,'clan_name':('Guild '+cid) if cid else '', 'level':0,'members':0,'capacity':50,'glory':0})

    async def api_squad_info(req):
        s=await _need_user(req); cid=req.query.get('clan_id','').strip()
        # Deliberately never return passwords, auth tokens, or session secrets to browser clients.
        matches=[]
        if not s['is_admin']:
            with _db() as c: owned={r['guild_id'] for r in c.execute('SELECT guild_id FROM user_guilds WHERE username=?',(s['username'],)).fetchall()}
            if cid not in owned: return _json({'ok':False,'error':'Not allowed'},403)
        for uid,a in bot_state.accounts.items():
            if str(a.get('clan_id',''))==cid or str(a.get('guild_id',''))==cid:
                matches.append({'uid':uid,'account_id':uid,'nickname':a.get('nickname',''),'status':a.get('status',''),'region':a.get('region',''),'level':a.get('level',1),'auth_uid':'Protected'})
        return _json({'ok':True,'clan_id':cid,'bots':matches,'accounts':matches})

    async def api_start_guild(req):
        s=await _need_user(req); d=await _body(req); gid=str(d.get('guild_id','')).strip(); count=int(d.get('count',1) or 1); region=normalize_region(d.get('region','BD'))
        if not gid or count<1 or count>4: return _json({'ok':False,'error':'Enter a valid guild ID and squad size (1-4)'},400)
        with _db() as c: u=c.execute('SELECT credits FROM users WHERE username=?',(s['username'],)).fetchone()
        if not u or u['credits']<count: return _json({'ok':False,'error':'Insufficient credits'},400)
        try: accounts,_=load_accounts()
        except Exception: accounts=[]
        already={uid for sp in squad_mgr.squads.values() for uid in sp.get('uids',[])}
        available=[a for a in accounts if normalize_region(a.get('region'))==region and str(a.get('uid')) not in already]
        if len(available)<count: return _json({'ok':False,'error':f'Not enough unused {region} accounts configured on server'},409)
        chosen=available[:count]
        for a in chosen: a['guild_id']=gid
        ok,msg,sid=await squad_mgr.create_squad(chosen,region=region)
        if not ok: return _json({'ok':False,'error':msg},409)
        ok,msg=await squad_mgr.start_squad(sid)
        if not ok: return _json({'ok':False,'error':msg},409)
        with _db() as c:
            c.execute('UPDATE users SET credits=credits-?,spent=spent+? WHERE username=?',(count,count,s['username']))
        with _db() as c: c.execute('INSERT INTO user_guilds(username,guild_id,region,count,squad_id,created) VALUES(?,?,?,?,?,?)',(s['username'],gid,region,count,sid,time.time()))
        _history(s['username'],'launch',f'{region} guild {gid}, squad {sid}, {count} credits')
        return _json({'ok':True,'squad_id':sid,'message':'Squad started'})

    async def api_user_pause(req):
        s=_session(req)
        if not s: return _json({'ok':False,'error':'Login required'},401)
        if not s['is_admin'] and not s['user']: return _json({'ok':False,'error':'Login required'},401)
        d=await _body(req); uid=str(d.get('uid',''))
        a=bot_state.accounts.get(uid)
        if not s['is_admin']:
            with _db() as c: allowed=c.execute('SELECT 1 FROM user_guilds WHERE username=? AND squad_id=?',(s['username'],int(a.get('squad_id',0)) if a else -1)).fetchone()
            if not allowed: return _json({'ok':False,'error':'Not allowed'},403)
        if not a: return _json({'ok':False,'error':'Account not found'},404)
        if uid in bot_state.paused: bot_state.paused.discard(uid); bot_state.update_status(uid,'ONLINE')
        else: bot_state.paused.add(uid); bot_state.update_status(uid,'PAUSED')
        return _json({'ok':True})

    async def api_user_restart(req):
        s=_session(req)
        if not s: return _json({'ok':False,'error':'Login required'},401)
        d=await _body(req); uid=str(d.get('uid',''))
        sid=next((sid for sid,sp in squad_mgr.squads.items() if uid in sp.get('uids',[])),None)
        if sid is None: return _json({'ok':False,'error':'Account not found'},404)
        if not s['is_admin']:
            with _db() as c: allowed=c.execute('SELECT 1 FROM user_guilds WHERE username=? AND squad_id=?',(s['username'],sid)).fetchone()
            if not allowed: return _json({'ok':False,'error':'Not allowed'},403)
        await squad_mgr.stop_squad(sid); ok,msg=await squad_mgr.start_squad(sid)
        return _json({'ok':ok,'message':msg},200 if ok else 409)

    async def api_team_delete(req):
        s=await _need_user(req); d=await _body(req); cid=str(d.get('clan_id',''))
        owned=[sid for sid,sp in squad_mgr.squads.items() if any(str(sp.get('meta',{}).get(uid,{}).get('clan_id',''))==cid or str(sp.get('meta',{}).get(uid,{}).get('guild_id',''))==cid for uid in sp.get('uids',[]))]
        if not s['is_admin']:
            with _db() as c: permitted={int(x['squad_id']) for x in c.execute('SELECT squad_id FROM user_guilds WHERE username=?',(s['username'],)).fetchall()}
            owned=[sid for sid in owned if sid in permitted]
        if not owned: return _json({'ok':False,'error':'Not allowed'},403)
        for sid in owned:
            await squad_mgr.stop_squad(sid)
            squad_mgr.squads.pop(sid,None)
            with _db() as c: c.execute('DELETE FROM user_guilds WHERE squad_id=?',(sid,))
        return _json({'ok':True,'removed':len(owned)})

    async def api_admin_index(req):
        await _need_admin(req); return web.FileResponse(TEMPLATES/'index.html')

    async def api_account_action(req):
        s=await _need_admin(req); d=await _body(req); uid=str(d.get('uid','')).strip(); action=req.match_info.get('action')
        if action not in ('add','delete','pause','refresh'): return _json({'ok':False,'error':'Unknown action'},404)
        if action=='add':
            password=str(d.get('password','')).strip()
            if not uid or not password: return _json({'ok':False,'error':'UID and password required'},400)
            try:
                with open(BASE/'accounts.json','r',encoding='utf-8') as f: raw=json.load(f)
            except Exception: raw=[]
            if not isinstance(raw,list): raw=[]
            if any(str(x.get('uid'))==uid for x in raw if isinstance(x,dict)): return _json({'ok':False,'error':'UID already exists'},409)
            raw.append({'uid':uid,'password':password,'region':os.environ.get('BOT_REGION','BD')})
            (BASE/'accounts.json').write_text(json.dumps(raw,indent=2),encoding='utf-8')
            return _json({'ok':True})
        if action=='delete':
            if uid in bot_state.account_workers:
                t=bot_state.account_workers.pop(uid); t.cancel()
            bot_state.accounts.pop(uid,None)
            try:
                fpath=BASE/'accounts.json'; raw=json.loads(fpath.read_text(encoding='utf-8')) if fpath.exists() else []
                if isinstance(raw,list):
                    raw=[x for x in raw if not (isinstance(x,dict) and str(x.get('uid') or x.get('id') or '')==uid)]
                    fpath.write_text(json.dumps(raw,indent=2,ensure_ascii=False),encoding='utf-8')
            except Exception: pass
            return _json({'ok':True})
        if action=='pause':
            if uid in bot_state.paused: bot_state.paused.discard(uid)
            else: bot_state.paused.add(uid)
            return _json({'ok':True})
        if action=='refresh':
            if not uid or not refresh_profile: return _json({'ok':False,'error':'Refresh unavailable'},400)
            ok=await refresh_profile(uid)
            return _json({'ok':bool(ok),'message':'Profile refreshed' if ok else 'Refresh failed'},200 if ok else 400)
        return _json({'ok':False,'error':'Unknown action'},404)

    async def api_pause_all(req):
        await _need_admin(req)
        for uid in bot_state.accounts: bot_state.paused.add(uid)
        return _json({'ok':True})

    async def api_clear_logs(req):
        await _need_admin(req); bot_state.global_logs.clear(); bot_state.logs.clear(); return _json({'ok':True})

    async def api_admin_notice_dismiss_route(req): return await api_admin_notice_dismiss(req)

    # Static pages and APIs. Explicit routes precede variable paths.
    app.router.add_get('/', root)
    async def health(req): return _json({'ok':True,'service':'REX Panel'})
    async def ping(req): return _json({'pong':True,'app':'REX Panel'})
    async def status(req): return _json({'ok':True,'active_accounts':len(bot_state.accounts),'total_matches':bot_state.total_matches})
    app.router.add_get('/health', health)
    app.router.add_get('/login', login_page)
    app.router.add_get('/dashboard', dashboard_page)
    app.router.add_get('/admin-panel', admin_page)
    app.router.add_get('/admin', admin_page)
    app.router.add_get('/api/ping', ping)
    app.router.add_get('/api/status', status)
    app.router.add_post('/api/auth/register', api_register)
    app.router.add_post('/api/auth/login', api_login)
    app.router.add_post('/api/admin/login', api_admin_login)
    app.router.add_get('/api/auth/me', api_me)
    app.router.add_post('/api/auth/logout', api_logout)
    app.router.add_get('/api/stats', api_stats)
    app.router.add_get('/api/teams', api_teams)
    app.router.add_get('/api/progress', api_progress)
    app.router.add_get('/api/notices', api_notices)
    app.router.add_get('/api/clan/info', api_clan_info)
    app.router.add_get('/api/user/squad_info', api_squad_info)
    app.router.add_post('/api/user/start_guild', api_start_guild)
    app.router.add_post('/api/user/redeem', api_user_redeem)
    app.router.add_get('/api/user/history', api_user_history)
    app.router.add_post('/api/user/change_password', api_change_password)
    app.router.add_post('/api/account/pause', api_user_pause)
    app.router.add_post('/api/account/restart', api_user_restart)
    app.router.add_post('/api/team/delete', api_team_delete)
    app.router.add_get('/api/admin/stats', api_admin_stats)
    app.router.add_get('/api/admin/users', api_admin_users)
    app.router.add_get('/api/admin/history', api_admin_history)
    app.router.add_post('/api/admin/coupon/create', api_admin_create_coupon)
    app.router.add_get('/api/admin/coupons', api_admin_coupons)
    app.router.add_post('/api/admin/credits/add', api_admin_add_credits)
    app.router.add_post('/api/admin/user/ban', api_admin_ban)
    app.router.add_post('/api/admin/notice/create', api_admin_notice_create)
    app.router.add_get('/api/admin/notices', api_admin_notice_list)
    app.router.add_post('/api/admin/notice/dismiss', api_admin_notice_dismiss_route)
    app.router.add_get('/api/admin/device-approvals', api_admin_device_approvals)
    app.router.add_post('/api/admin/device-approval', api_admin_device_approval)
    app.router.add_get('/api/admin/device-owners', api_admin_device_owners)
    app.router.add_post('/api/admin/device-owner/delete', api_admin_device_owner_delete)
    app.router.add_post('/api/account/pause_all', api_pause_all)
    app.router.add_post('/api/account/{action}', api_account_action)
    app.router.add_post('/api/logs/clear', api_clear_logs)
