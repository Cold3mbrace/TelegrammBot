"""Additive UI data and transactions. No replacement of the production database."""
import os, re
from datetime import date, datetime, timedelta, timezone
from zoneinfo import ZoneInfo, ZoneInfoNotFoundError
from storage import db, one, allrows, write, now, audit, person

_tzname=os.getenv('FAMILY_TZ','Europe/Moscow')
try: TZ=ZoneInfo(_tzname)
except ZoneInfoNotFoundError:
    # Python slim images may omit the system timezone database. Moscow is UTC+3.
    if _tzname!='Europe/Moscow': raise
    TZ=timezone(timedelta(hours=3),'Europe/Moscow')
def today(): return datetime.now(TZ).date()
def pretty(value):
    return date.fromisoformat(value).strftime('%d.%m.%Y') if value else 'не указано'

def parse_date(text, default_year=None):
    text=text.strip()
    if re.fullmatch(r'\d{4}-\d{2}-\d{2}',text): return date.fromisoformat(text)
    if not re.fullmatch(r'\d{1,2}\.\d{1,2}(?:\.\d{4})?',text): raise ValueError('date')
    bits=list(map(int,text.split('.')))
    return date(bits[2] if len(bits)==3 else default_year or today().year,bits[1],bits[0])

def parse_period(text, default_year=None):
    """Only parse an explicit pair of dates; never guess free-text periods."""
    token=r'(?:\d{4}-\d{2}-\d{2}|\d{1,2}\.\d{1,2}(?:\.\d{4})?)'
    m=re.search(r'(?<!\d)('+token+r')\s*(?:по|до|[-–—]|\s)\s*('+token+r')(?!\d)',text,re.I)
    if not m: return None
    try:
        start,end=[parse_date(t,default_year) for t in m.groups()]
        if end<start: return None
        return start.isoformat(),end.isoformat()
    except ValueError: return None

def migrate_ux():
    db.executescript('''
    CREATE TABLE IF NOT EXISTS leave_periods(cid INTEGER PRIMARY KEY, start_date TEXT, end_date TEXT, ended_at TEXT, ended_by INTEGER);
    CREATE TABLE IF NOT EXISTS inbox(id INTEGER PRIMARY KEY AUTOINCREMENT, uid INTEGER NOT NULL, body TEXT NOT NULL, photo TEXT, created TEXT DEFAULT CURRENT_TIMESTAMP, read_at TEXT);
    CREATE INDEX IF NOT EXISTS inbox_uid_read ON inbox(uid,read_at,id);
    CREATE TABLE IF NOT EXISTS inbox_cards(bot INTEGER,uid INTEGER,mid INTEGER,PRIMARY KEY(bot,uid));
    CREATE INDEX IF NOT EXISTS cases_kind_status ON cases(kind,status,uid);
    ''')
    for key,decl in [('closed_at','TEXT'),('closed_by','INTEGER'),('close_reason','TEXT')]:
        if key not in {r['name'] for r in allrows('PRAGMA table_info(fines)')}:
            write(f'ALTER TABLE fines ADD COLUMN {key} {decl}')
    with db:
        for r in allrows("SELECT id,body,created FROM cases WHERE kind='leave' AND NOT EXISTS(SELECT 1 FROM leave_periods WHERE cid=cases.id)"):
            # Old entries have free text. Use their submission year, not the current year.
            dates=parse_period(r['body'],int(r['created'][:4])) or (None,None)
            db.execute('INSERT INTO leave_periods(cid,start_date,end_date) VALUES(?,?,?)',(r['id'],*dates))

def leave_rows(uid=None, mode='all'):
    sql="SELECT c.*, l.start_date,l.end_date,l.ended_at,l.ended_by FROM cases c LEFT JOIN leave_periods l ON c.id=l.cid WHERE c.kind='leave'"
    args=[]
    if uid is not None: sql+=' AND c.uid=?'; args.append(uid)
    if mode=='active': sql+=" AND c.status='approved' AND l.ended_at IS NULL AND l.start_date<=? AND l.end_date>=?"; args += [today().isoformat()]*2
    elif mode=='upcoming': sql+=" AND c.status='approved' AND l.ended_at IS NULL AND l.start_date>?"; args.append(today().isoformat())
    elif mode=='unknown': sql+=" AND c.status='approved' AND l.ended_at IS NULL AND (l.start_date IS NULL OR l.end_date IS NULL)"
    elif mode=='pending': sql+=" AND c.status='pending'"
    elif mode=='history': sql+=" AND (c.status IN ('rejected','cancelled') OR l.ended_at IS NOT NULL OR (c.status='approved' AND l.end_date<?))"; args.append(today().isoformat())
    return allrows(sql+' ORDER BY c.id DESC',tuple(args))

def leave_status(r):
    if r['status']=='pending': return '⏳ На проверке'
    if r['status']=='rejected': return '❌ Отклонён'
    if r['status']=='cancelled': return 'Отменён'
    if r['ended_at']: return 'Завершён досрочно'
    if not r['start_date'] or not r['end_date']: return '⚠ Одобрен, уточнить даты'
    t=today().isoformat()
    if r['end_date']<t: return 'Завершён'
    if r['start_date']>t: return '📅 Запланирован'
    return '🏖 На отгуле'

def period_label(r): return f"{pretty(r['start_date'])} — {pretty(r['end_date'])}"
def leave_summary(uid):
    active=leave_rows(uid,'active'); upcoming=leave_rows(uid,'upcoming'); pending=leave_rows(uid,'pending'); unknown=leave_rows(uid,'unknown')
    if active: return '🏖 На отгуле до '+pretty(max(r['end_date'] for r in active))
    if upcoming: return '📅 Отгул с '+pretty(min(r['start_date'] for r in upcoming))
    if pending: return '⏳ Отгул на проверке'
    if unknown: return '⚠ Отгул одобрен, даты уточняются'
    return 'Отгулов нет'

def overlap(uid,start,end,exclude=0):
    return one("""SELECT c.id FROM cases c JOIN leave_periods l ON l.cid=c.id
        WHERE c.kind='leave' AND c.uid=? AND c.id<>? AND c.status IN ('pending','approved') AND l.ended_at IS NULL
        AND l.start_date<=? AND l.end_date>=?""",(uid,exclude,end,start))

def create_leave(uid,start,end,reason):
    if not person(uid) or date.fromisoformat(start)<today() or end<start or not reason.strip(): return None
    with db:
        if overlap(uid,start,end): return None
        cid=db.execute("INSERT INTO cases(uid,kind,body) VALUES(?,'leave',?)",(uid,reason)).lastrowid
        db.execute('INSERT INTO leave_periods(cid,start_date,end_date) VALUES(?,?,?)',(cid,start,end))
        return cid

def set_leave_dates(cid,start,end,actor):
    if end<start: return False
    with db:
        r=one("SELECT * FROM cases WHERE id=? AND kind='leave' AND status IN ('approved','pending')",(cid,))
        if not r or overlap(r['uid'],start,end,cid): return False
        old=one('SELECT ended_at FROM leave_periods WHERE cid=?',(cid,))
        if old and old['ended_at']: return False
        db.execute('INSERT INTO leave_periods(cid,start_date,end_date) VALUES(?,?,?) ON CONFLICT(cid) DO UPDATE SET start_date=excluded.start_date,end_date=excluded.end_date',(cid,start,end))
        db.execute('INSERT INTO auditlog(actor,action) VALUES(?,?)',(actor,f'Даты отгула #{cid}: {start} — {end}'))
    return True

def end_leave(cid,actor,allowed_admin=False):
    with db:
        r=one("SELECT c.*,l.end_date,l.ended_at FROM cases c LEFT JOIN leave_periods l ON l.cid=c.id WHERE c.id=? AND c.kind='leave'",(cid,))
        if not r or (actor!=r['uid'] and not allowed_admin) or r['ended_at']: return None
        if r['status']=='pending': db.execute("UPDATE cases SET status='cancelled',decider=?,decision='Отозвана' WHERE id=?",(actor,cid))
        elif r['status']=='approved' and (not r['end_date'] or r['end_date']>=today().isoformat()):
            db.execute('INSERT INTO leave_periods(cid,ended_at,ended_by) VALUES(?,?,?) ON CONFLICT(cid) DO UPDATE SET ended_at=excluded.ended_at,ended_by=excluded.ended_by',(cid,now(),actor))
        else: return None
        db.execute('INSERT INTO auditlog(actor,action) VALUES(?,?)',(actor,f'Завершён/отозван отгул #{cid}'))
        return r

def close_fine(fid,actor,status,reason):
    if status not in ('paid','cancelled') or not reason.strip(): return None
    with db:
        r=one("SELECT * FROM fines WHERE id=? AND status IN ('active','checking')",(fid,))
        if not r: return None
        db.execute('UPDATE fines SET status=?,closed_at=?,closed_by=?,close_reason=? WHERE id=?',(status,now(),actor,reason,fid))
        db.execute("UPDATE cases SET status='cancelled',decider=?,decision=? WHERE ref=? AND kind IN ('payment','appeal','delay') AND status='pending'",(actor,reason,fid))
        db.execute("UPDATE reviews SET status='cancelled',decider=? WHERE fine_id=? AND status='pending'",(actor,fid))
        db.execute('INSERT INTO auditlog(actor,action) VALUES(?,?)',(actor,f'Штраф #{fid}: {status}; {reason}'))
        return r

def unread(uid): return one('SELECT count(*) n FROM inbox WHERE uid=? AND read_at IS NULL',(uid,))['n']
def add_notice(uid,body,photo=None): return write('INSERT INTO inbox(uid,body,photo) VALUES(?,?,?)',(uid,body,photo)).lastrowid
def read_notice(uid,nid):
    with db:
        r=one('SELECT * FROM inbox WHERE id=? AND uid=?',(nid,uid))
        if r: db.execute('UPDATE inbox SET read_at=coalesce(read_at,CURRENT_TIMESTAMP) WHERE id=? AND uid=?',(nid,uid))
    return r

def cancel_case(uid,cid):
    with db:
        r=one("SELECT * FROM cases WHERE uid=? AND id=? AND status='pending'",(uid,cid))
        if not r: return None
        if r['kind']=='payment':
            db.execute("UPDATE fines SET status='active' WHERE id=? AND uid=? AND status='checking'",(r['ref'],uid))
        db.execute("UPDATE cases SET status='cancelled',decision='Отозвана участником' WHERE id=?",(cid,))
        db.execute('INSERT INTO auditlog(actor,action) VALUES(?,?)',(uid,f'Отозвана заявка #{cid}'))
        return r
