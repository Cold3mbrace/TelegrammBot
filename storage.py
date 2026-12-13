import sqlite3
from config import DB_PATH

db = sqlite3.connect(DB_PATH)
db.row_factory = sqlite3.Row

def one(sql, args=()): return db.execute(sql, args).fetchone()
def allrows(sql, args=()): return db.execute(sql, args).fetchall()
def write(sql, args=()):
    with db: return db.execute(sql, args)
def setting(k, default=''):
    r = one('SELECT v FROM settings WHERE k=?', (k,))
    return r['v'] if r else default

def save(k, v): write('INSERT OR REPLACE INTO settings VALUES(?,?)', (k,str(v)))

def init():
    db.executescript('''
    CREATE TABLE IF NOT EXISTS settings(k TEXT PRIMARY KEY,v TEXT);
    CREATE TABLE IF NOT EXISTS people(uid INTEGER PRIMARY KEY,gid TEXT UNIQUE);
    CREATE TABLE IF NOT EXISTS applications(uid INTEGER PRIMARY KEY,gid TEXT,revision TEXT);
    CREATE TABLE IF NOT EXISTS admins(uid INTEGER PRIMARY KEY);
    CREATE TABLE IF NOT EXISTS fines(id INTEGER PRIMARY KEY AUTOINCREMENT,uid INTEGER NOT NULL,amount INTEGER NOT NULL,reason TEXT NOT NULL,issuer INTEGER NOT NULL,status TEXT NOT NULL DEFAULT 'active',created TEXT DEFAULT CURRENT_TIMESTAMP);
    CREATE TABLE IF NOT EXISTS reviews(id INTEGER PRIMARY KEY AUTOINCREMENT,uid INTEGER NOT NULL,kind TEXT NOT NULL,photo TEXT NOT NULL,rank INTEGER,fine_id INTEGER,status TEXT NOT NULL DEFAULT 'pending',decider INTEGER,created TEXT DEFAULT CURRENT_TIMESTAMP);
    CREATE UNIQUE INDEX IF NOT EXISTS one_promotion ON reviews(uid) WHERE kind='promotion' AND status='pending';
    CREATE UNIQUE INDEX IF NOT EXISTS one_payment ON reviews(fine_id) WHERE kind='payment' AND status='pending';
    CREATE TABLE IF NOT EXISTS info(key TEXT PRIMARY KEY,body TEXT NOT NULL,photo TEXT);
    CREATE TABLE IF NOT EXISTS news(id INTEGER PRIMARY KEY AUTOINCREMENT,body TEXT NOT NULL,photo TEXT,author INTEGER NOT NULL,created TEXT DEFAULT CURRENT_TIMESTAMP);
    ''')
    for table, field, definition in [('people','nick',"TEXT NOT NULL DEFAULT ''"),('people','rank','INTEGER NOT NULL DEFAULT 1'),('applications','nick',"TEXT NOT NULL DEFAULT ''")]:
        if field not in {r['name'] for r in allrows('PRAGMA table_info('+table+')')}:
            write(f'ALTER TABLE {table} ADD COLUMN {field} {definition}')
    for key in ('rules','dress','cars'):
        write('INSERT OR IGNORE INTO info(key,body) VALUES(?,?)',(key,'Раздел пока не заполнен.'))
    db.commit()

def person(uid): return one('SELECT * FROM people WHERE uid=?',(uid,))
def by_static(gid): return one('SELECT * FROM people WHERE gid=?',(gid,))
def remove(uid):
    with db:
        db.execute("UPDATE reviews SET status='cancelled' WHERE uid=? AND status='pending'",(uid,))
        db.execute("UPDATE fines SET status='cancelled' WHERE uid=? AND status IN ('active','checking')",(uid,))
        db.execute('DELETE FROM applications WHERE uid=?',(uid,))
        db.execute('DELETE FROM admins WHERE uid=?',(uid,))
        db.execute('DELETE FROM people WHERE uid=?',(uid,))

def decide(review_id, actor, approve):
    # Одна транзакция: повторное нажатие не может начислить второй ранг.
    with db:
        r = one('SELECT * FROM reviews WHERE id=?',(review_id,))
        if not r or r['status']!='pending': return None
        p = person(r['uid'])
        status = 'approved' if approve else 'rejected'
        if not p: status='cancelled'
        elif r['kind']=='promotion' and approve:
            if p['rank']!=r['rank'] or p['rank']>=10: status='cancelled'
            else: db.execute('UPDATE people SET rank=rank+1 WHERE uid=?',(p['uid'],))
        elif r['kind']=='payment':
            f=one('SELECT * FROM fines WHERE id=? AND uid=?',(r['fine_id'],r['uid']))
            if not f or f['status']!='checking': status='cancelled'
            else: db.execute('UPDATE fines SET status=? WHERE id=?',('paid' if approve else 'active',f['id']))
        db.execute('UPDATE reviews SET status=?,decider=? WHERE id=?',(status,actor,review_id))
        return r,status

# Migration is additive: never replace family.db.
import json
from datetime import datetime, timezone, timedelta
from config import OWNER_ID, PARTNER_ID

def now(): return datetime.now(timezone.utc).strftime('%Y-%m-%d %H:%M:%S')
def migrate():
    init()
    db.executescript('''
    CREATE TABLE IF NOT EXISTS menus(bot INTEGER, uid INTEGER, mid INTEGER, media INTEGER DEFAULT 0, PRIMARY KEY(bot,uid));
    CREATE TABLE IF NOT EXISTS nick_notices(bot INTEGER,uid INTEGER,PRIMARY KEY(bot,uid));
    CREATE TABLE IF NOT EXISTS positions(uid INTEGER, title TEXT, assigned TEXT NOT NULL, PRIMARY KEY(uid,title));
    CREATE TABLE IF NOT EXISTS cases(id INTEGER PRIMARY KEY AUTOINCREMENT,uid INTEGER NOT NULL,kind TEXT NOT NULL,body TEXT NOT NULL,photos TEXT NOT NULL DEFAULT '[]',rank INTEGER,ref INTEGER,status TEXT DEFAULT 'pending',decider INTEGER,decision TEXT,created TEXT DEFAULT CURRENT_TIMESTAMP);
    CREATE UNIQUE INDEX IF NOT EXISTS pending_promos_v3 ON cases(uid) WHERE kind='promotion' AND status='pending';
    CREATE UNIQUE INDEX IF NOT EXISTS pending_fine_v3 ON cases(uid,kind,ref) WHERE kind IN ('payment','appeal','delay') AND status='pending';
    CREATE TABLE IF NOT EXISTS warns(id INTEGER PRIMARY KEY AUTOINCREMENT,uid INTEGER,issuer INTEGER,reason TEXT,serious INTEGER DEFAULT 1,created TEXT DEFAULT CURRENT_TIMESTAMP,removed TEXT,removed_by INTEGER,removal_reason TEXT);
    CREATE TABLE IF NOT EXISTS discipline(id INTEGER PRIMARY KEY AUTOINCREMENT,uid INTEGER,issuer INTEGER,reason TEXT,created TEXT DEFAULT CURRENT_TIMESTAMP,photos TEXT DEFAULT '[]',fine_id INTEGER,warn_id INTEGER);
    CREATE TABLE IF NOT EXISTS payouts(id INTEGER PRIMARY KEY AUTOINCREMENT,uid INTEGER,amount INTEGER,reason TEXT,author INTEGER,status TEXT DEFAULT 'accrued',created TEXT DEFAULT CURRENT_TIMESTAMP,paid TEXT);
    CREATE TABLE IF NOT EXISTS grants(uid INTEGER,perm TEXT,PRIMARY KEY(uid,perm));
    CREATE TABLE IF NOT EXISTS auditlog(id INTEGER PRIMARY KEY AUTOINCREMENT,actor INTEGER,action TEXT,created TEXT DEFAULT CURRENT_TIMESTAMP);
    CREATE TABLE IF NOT EXISTS reward_split(cid INTEGER,uid INTEGER,amount INTEGER,PRIMARY KEY(cid,uid));
    CREATE TABLE IF NOT EXISTS used_proof(uid INTEGER,unique_id TEXT,case_id INTEGER,PRIMARY KEY(uid,unique_id));
    ''')
    for table,field,decl in [('people','rank_since','TEXT'),('people','charter_ack','TEXT'),('fines','due','TEXT'),('fines','reminded','INTEGER DEFAULT 0')]:
        if field not in {r['name'] for r in allrows('PRAGMA table_info('+table+')')}: write(f'ALTER TABLE {table} ADD COLUMN {field} {decl}')
    write('UPDATE fines SET due=datetime(created,\'+3 days\') WHERE due IS NULL')
    for uid,level,title in [(OWNER_ID or int(setting('owner','0')),10,'Отец'),(PARTNER_ID or int(setting('partner','0')),11,'Бог')]:
        if uid and person(uid):
            write('UPDATE people SET rank=? WHERE uid=?',(level,uid))
            write('INSERT OR IGNORE INTO positions VALUES(?,?,?)',(uid,title,now()))
    # Bring unresolved v2 reviews into the new queue exactly once.
    if not setting('v3_reviews_migrated'):
        with db:
            for r in allrows("SELECT * FROM reviews WHERE status='pending'"):
                db.execute('INSERT OR IGNORE INTO cases(uid,kind,body,photos,rank,ref,created) VALUES(?,?,?,?,?,?,?)',(r['uid'],r['kind'],'Заявка из предыдущей версии',json.dumps([{'file':r['photo'],'unique':''}]),r['rank'],r['fine_id'],r['created']))
            db.execute("UPDATE reviews SET status='migrated' WHERE status='pending'")
            db.execute("INSERT OR REPLACE INTO settings VALUES('v3_reviews_migrated','1')")
    db.commit()

def audit(actor,action): write('INSERT INTO auditlog(actor,action) VALUES(?,?)',(actor,action))
def expire_warns():
    with db:
        return db.execute("UPDATE warns SET removed=CURRENT_TIMESTAMP,removal_reason='14 дней без новых нарушений' WHERE removed IS NULL AND datetime(created,'+14 days')<=CURRENT_TIMESTAMP AND NOT EXISTS(SELECT 1 FROM discipline d WHERE d.uid=warns.uid AND d.created>warns.created AND datetime(d.created,'+14 days')>CURRENT_TIMESTAMP)").rowcount

def warnings(uid): return allrows('SELECT * FROM warns WHERE uid=? AND removed IS NULL ORDER BY id',(uid,))
def blocked(uid): return bool(one('SELECT 1 FROM warns WHERE uid=? AND serious=1 AND removed IS NULL',(uid,)))
def set_level(uid,level):
    with db:
        db.execute('UPDATE people SET rank=?,rank_since=? WHERE uid=?',(level,now(),uid))
        db.execute("UPDATE cases SET status='cancelled' WHERE uid=? AND kind='promotion' AND status='pending'",(uid,))
def new_case(uid,kind,body,photos=None,rank=None,ref=None):
    return write('INSERT INTO cases(uid,kind,body,photos,rank,ref) VALUES(?,?,?,?,?,?)',(uid,kind,body,json.dumps(photos or []),rank,ref)).lastrowid

def decide_case(cid,actor,approve,reason='',eligible=True):
    with db:
        r=one('SELECT * FROM cases WHERE id=?',(cid,))
        if not r or r['status']!='pending': return None
        if not person(r['uid']): return None
        status='approved' if approve else 'rejected'
        if r['kind']=='promotion' and approve:
            p=person(r['uid']); proofs=json.loads(r['photos'])
            if not eligible or p['rank']!=r['rank'] or not 1<=p['rank']<=6 or blocked(p['uid']): return None
            if any(x['unique'] and one('SELECT 1 FROM used_proof WHERE uid=? AND unique_id=?',(p['uid'],x['unique'])) for x in proofs): return None
            db.execute('UPDATE people SET rank=rank+1,rank_since=? WHERE uid=?',(now(),p['uid']))
            for x in proofs:
                if x['unique']: db.execute('INSERT OR IGNORE INTO used_proof VALUES(?,?,?)',(p['uid'],x['unique'],cid))
        if r['kind']=='payment':
            f=one("SELECT * FROM fines WHERE id=? AND uid=? AND status='checking'",(r['ref'],r['uid']))
            if not f: return None
            db.execute('UPDATE fines SET status=? WHERE id=?',('paid' if approve else 'active',f['id']))
        if r['kind'] in ('appeal','delay'):
            f=one('SELECT * FROM fines WHERE id=? AND uid=?',(r['ref'],r['uid']))
            if not f or f['status'] not in ('active','checking') or (r['kind']=='appeal' and f['issuer']==actor): return None
            if approve and r['kind']=='appeal':
                db.execute("UPDATE fines SET status='cancelled' WHERE id=?",(f['id'],))
                db.execute("UPDATE cases SET status='cancelled' WHERE ref=? AND kind IN ('payment','delay') AND status='pending'",(f['id'],))
                db.execute("UPDATE warns SET removed=CURRENT_TIMESTAMP,removed_by=?,removal_reason='Жалоба удовлетворена' WHERE id IN (SELECT warn_id FROM discipline WHERE fine_id=?) AND removed IS NULL",(actor,f['id']))
            if approve and r['kind']=='delay': db.execute("UPDATE fines SET due=datetime(max(coalesce(due,CURRENT_TIMESTAMP),CURRENT_TIMESTAMP),'+3 days'),reminded=0 WHERE id=?",(f['id'],))
        if r['kind']=='reward' and approve:
            splits=allrows('SELECT * FROM reward_split WHERE cid=?',(cid,))
            if any(not person(x['uid']) for x in splits): return None
            for x in splits: db.execute('INSERT INTO payouts(uid,amount,reason,author) VALUES(?,?,?,?)',(x['uid'],x['amount'],f'Контракт по заявке #{cid}',actor))
        db.execute('UPDATE cases SET status=?,decider=?,decision=? WHERE id=?',(status,actor,reason,cid))
        db.execute('INSERT INTO auditlog(actor,action) VALUES(?,?)',(actor,f'Заявка #{cid}: {status} {reason}'))
        return r,status
