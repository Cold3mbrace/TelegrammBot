import asyncio, logging, re, secrets, sqlite3, json, time
from html import escape
from datetime import datetime, timezone, timedelta
from getpass import getpass
from aiogram import Bot, Dispatcher, Router, F
from aiogram.filters import Command, CommandStart
from aiogram.fsm.context import FSMContext
from aiogram.fsm.storage.memory import MemoryStorage, SimpleEventIsolation
from aiogram.types import Message, CallbackQuery, ChatJoinRequest, ChatMemberUpdated, InlineKeyboardMarkup, InlineKeyboardButton, BotCommand, BotCommandScopeChat
from aiogram.exceptions import TelegramAPIError, TelegramBadRequest, TelegramRetryAfter
from config import *
from storage import *
from content import *
from ux import *

router=Router(); log=logging.getLogger('sokolenok'); lock=asyncio.Lock()
KINDS={'promotion':'Повышение','payment':'Оплата штрафа','appeal':'Жалоба','delay':'Отсрочка','leave':'Отгул','idea':'Предложение','reward':'Вознаграждение','reward_unpaid':'Гоп-стоп (без выплаты)','salary':'Отчёт за неделю','referral':'Приглашение'}
# Append only: existing callback indices for paid contracts stay unchanged.
GOP_STOP = 'Гоп-стоп'
CONTRACTS = [item for item in CONTRACTS if item[0].casefold() != GOP_STOP.casefold()] + [(GOP_STOP, 0)]
CONTRACT_KINDS = ('reward', 'reward_unpaid')
def contract_label(title, amount):
    return f'{title} · '+('без выплаты' if title == GOP_STOP else rub(amount))
GOP_STOP_RULE = ('«Гоп-стоп» — общий семейный контракт: учитывается в активности и для повышения. '
                 'Отдельной выплаты из казны нет: игроки получают деньги в ходе контракта.')
STAT={'pending':'на проверке','approved':'одобрено','rejected':'отклонено','cancelled':'отменено','active':'не оплачен','checking':'оплата на проверке','paid':'оплачен','accrued':'начислено'}
def owner(): return OWNER_ID or int(setting('owner','0'))
def partner(): return PARTNER_ID or int(setting('partner','0'))
def group(): return GROUP_ID or int(setting('group','0'))
def founder(u): return u in {owner(),partner()}-{0}
def admin(u): return founder(u) or bool(one('SELECT 1 FROM admins WHERE uid=?',(u,)))
def admins(): return ({owner(),partner()}|{r['uid'] for r in allrows('SELECT uid FROM admins')})-{0}
def rub(n): return f'{n:,}'.replace(',',' ')+' ₽'
def name(p): return f"{p['nick'] or 'Ник не указан'} · #{p['gid']}" if p else 'Неизвестный участник'
def kb(*rows):
    return InlineKeyboardMarkup(inline_keyboard=[
        [InlineKeyboardButton(text=str(t)[:100],callback_data=d,**({'style':'danger'} if d=='sos' else {}))
         for t,d in row] for row in rows if row])

LINE='━━━━━━━━━━━━━━━━━━'
MOTTO='Свобода в личных делах. Ответственность в общих. Решает семья.'
def banner(title): return '🦅 SOKOLENOK | '+title+'\n'+LINE
# Only pre-authored chapter text is converted to markup; user-provided text is escaped.
def chapter_html(title, body, formatted=True):
    body=escape(body)
    if formatted:
        body=re.sub(r'\*\*([^*\n]+)\*\*',r'<b>\1</b>',body)
        body=re.sub(r'(?<!\*)\*([^*\n]+)\*(?!\*)',r'<i>\1</i>',body)
    return '<b>'+escape(title)+'</b>\n'+LINE+'\n'+body
def assigned_positions(uid):
    if uid==owner(): fixed=['Отец']
    elif uid==partner(): fixed=['Бог']
    else: fixed=[]
    chosen=[r['title'] for r in allrows('SELECT title FROM positions WHERE uid=? ORDER BY title',(uid,)) if r['title'] not in ('Соколенок','Бог','Отец')]
    return fixed+chosen or ['Соколенок']
def back(d='home'): return [('◀ Назад',d)]
def details(e): return re.sub(r'\b\d{5,}:[A-Za-z0-9_-]{20,}','[TOKEN]',str(e))
def menu_rows(u):
    rows=[[('💰 Контракты и вознаграждения','salary')],[('⚖ Штрафы и варны','fines'),('👤 Мой профиль','profile')],[('👥 Моя семья','family:0')],[('🆘 Нужна помощь','sos')]]
    if unread(u): rows.append([(f'🔔 Уведомления ({unread(u)})','inbox:0')])
    if admin(u): rows.append([('⚙ Управление семьёй','admin')])
    return rows
async def safe(bot,u,text,photo=None,rows=None,html_mode=False):
    for i in range(2):
        try:
            if photo: return await bot.send_photo(u,photo,caption=text if html_mode else text[:1024],parse_mode="HTML" if html_mode else None,reply_markup=kb(*rows) if rows else None)
            return await bot.send_message(u,text if html_mode else text[:4096],parse_mode="HTML" if html_mode else None,reply_markup=kb(*rows) if rows else None)
        except TelegramRetryAfter as e: await asyncio.sleep(e.retry_after+0.2)
        except TelegramAPIError as e: log.warning('Доставка %s: %s',u,details(e)); return None
async def drop(bot,u,mid):
    try: await bot.delete_message(u,mid)
    except TelegramAPIError:
        # Telegram may refuse deletion of messages older than 48h; remove stale buttons if possible.
        try: await bot.edit_message_reply_markup(chat_id=u,message_id=mid,reply_markup=None)
        except TelegramAPIError: pass
notice_locks={}

# Release announcements: bump BOT_VERSION and update RELEASE_CHANGES for each deployment.
BOT_VERSION = '4.3'
RELEASE_ID = 'version:' + BOT_VERSION
RELEASE_CHANGES = (
    '📈 Заявку на повышение теперь можно отправить без скриншотов, независимо от количества контрактов.\n'
    '✅ Подтверждённые контракты по-прежнему видны руководству. Решение принимается вручную.\n'
    '📷 Для отчётов по контрактам подтверждение всё ещё обязательно.'
)
RELEASE_BODY = f'🦅 SOKOLENOK | ОБНОВЛЕНИЕ {BOT_VERSION}\n\n✅ Бот успешно обновлён!\n\n{RELEASE_CHANGES}'

def release_schema():
    with db:
        db.execute('CREATE TABLE IF NOT EXISTS release_notices(bot INTEGER, release TEXT, PRIMARY KEY(bot,release))')
        db.execute('CREATE TABLE IF NOT EXISTS release_push(bot INTEGER, uid INTEGER, nid INTEGER, PRIMARY KEY(bot,uid,nid))')

def enqueue_release_once(bot_id):
    # The marker, inbox items and delivery queue are committed atomically.
    release_schema()
    with db:
        if not db.execute('INSERT OR IGNORE INTO release_notices(bot,release) VALUES(?,?)',(bot_id,RELEASE_ID)).rowcount:
            return False
        for p in db.execute('SELECT uid FROM people').fetchall():
            uid=p['uid']
            nid=db.execute('INSERT INTO inbox(uid,body) VALUES(?,?)',(uid,RELEASE_BODY)).lastrowid
            db.execute('INSERT INTO release_push(bot,uid,nid) VALUES(?,?,?)',(bot_id,uid,nid))
    return True

async def clear_read_card(bot,u,mid):
    try:
        await bot.delete_message(u,mid)
        return True
    except TelegramBadRequest as e:
        if 'message to delete not found' in str(e).lower(): return True
        # Telegram may not allow deleting a message older than 48 hours.
        try:
            await bot.edit_message_text('✓ Уведомления просмотрены.',chat_id=u,message_id=mid,reply_markup=None)
            return True
        except TelegramBadRequest as err:
            if 'message is not modified' in str(err).lower() or 'message to edit not found' in str(err).lower(): return True
        except TelegramAPIError: pass
    except TelegramAPIError: pass
    return False

async def refresh_notice(bot,u):
    async with notice_locks.setdefault((bot.id,u),asyncio.Lock()):
        n=unread(u); old=one('SELECT mid FROM inbox_cards WHERE bot=? AND uid=?',(bot.id,u))
        write('DELETE FROM release_push WHERE bot=? AND uid=? AND NOT EXISTS (SELECT 1 FROM inbox WHERE id=release_push.nid AND uid=release_push.uid AND read_at IS NULL)',(bot.id,u))
        pending=one('SELECT i.id,i.body,i.photo FROM release_push r JOIN inbox i ON i.id=r.nid AND i.uid=r.uid WHERE r.bot=? AND r.uid=? AND i.read_at IS NULL ORDER BY i.id DESC LIMIT 1',(bot.id,u))
        if not n:
            if old:
                if await clear_read_card(bot,u,old['mid']): write('DELETE FROM inbox_cards WHERE bot=? AND uid=?',(bot.id,u))
            return True
        latest=pending or one('SELECT body,photo FROM inbox WHERE uid=? AND read_at IS NULL ORDER BY id DESC LIMIT 1',(u,))
        text=banner('УВЕДОМЛЕНИЯ')+f'\nНепрочитанных: {n}\n\n'+latest['body'][:650]+('\n📎 Есть вложение' if latest['photo'] else '')
        if len(latest['body'])>650: text+='…'
        rows=[[('📬 Открыть уведомления','inbox:0')]]
        if old and not pending:
            try:
                await bot.edit_message_text(text,chat_id=u,message_id=old['mid'],reply_markup=kb(*rows)); return True
            except TelegramBadRequest as e:
                if 'message is not modified' in str(e).lower(): return True
                if not any(t in str(e).lower() for t in ('message to edit not found',"message can't be edited",'message_id_invalid')): return False
            except TelegramAPIError: return False
        m=await safe(bot,u,text,rows=rows)
        if m:
            with db:
                db.execute('INSERT OR REPLACE INTO inbox_cards VALUES(?,?,?)',(bot.id,u,m.message_id))
                if pending: db.execute('DELETE FROM release_push WHERE bot=? AND uid=? AND nid<=?',(bot.id,u,pending['id']))
            if old: await clear_read_card(bot,u,old['mid'])
        return bool(m)
async def notify(bot,u,text,photo=None):
    add_notice(u,text,photo)
    result=await refresh_notice(bot,u)
    key=(bot.id,u)
    async with menu_lock(bot,u):
        if key in home_panels and person(u):
            old=one('SELECT mid FROM menus WHERE bot=? AND uid=?',(bot.id,u))
            if old:
                try: await bot.edit_message_reply_markup(chat_id=u,message_id=old['mid'],reply_markup=kb(*menu_rows(u)))
                except TelegramAPIError: pass
    return result
async def inbox_view(bot,u,page=0):
    total=one('SELECT count(*) n FROM inbox WHERE uid=? AND read_at IS NULL',(u,))['n']; page=max(0,min(page,max(0,(total-1)//PAGE_SIZE)))
    rs=allrows('SELECT * FROM inbox WHERE uid=? AND read_at IS NULL ORDER BY id DESC LIMIT ? OFFSET ?',(u,PAGE_SIZE,page*PAGE_SIZE))
    rows=[[('🔵 '+r['body'].replace('\n',' ')[:65],f'inote:{r["id"]}:{page}')] for r in rs]
    nav=[]
    if page: nav.append(('◀',f'inbox:{page-1}'))
    if (page+1)*PAGE_SIZE<total: nav.append(('▶',f'inbox:{page+1}'))
    if unread(u): rows.append([('✓ Убрать все','ireadall')])
    await screen(bot,u,banner('УВЕДОМЛЕНИЯ')+f'\nНовых: {total}'+('\nПока пусто.' if not total else ''),rows+[nav,back()])
async def notice_view(bot,u,nid,page):
    r=read_notice(u,nid)
    if not r: return await inbox_view(bot,u,page)
    await refresh_notice(bot,u)
    rows=[back(f'inbox:{page}')]
    if admin(u):
        promotion_notice_schema()
        related=one('SELECT cid FROM promotion_notices WHERE bot=? AND uid=? AND nid=?',(bot.id,u,nid))
        if related: rows.insert(0,[('📋 Открыть заявку',f'a:case:{related["cid"]}')])
    if r['photo']: rows.insert(0,[('📎 Фото',f'iphoto:{nid}:{page}')])
    await screen(bot,u,r['body'],rows)
menu_locks={}
admin_panels=set()
home_panels=set()
def menu_lock(bot,u):
    return menu_locks.setdefault((bot.id,u),asyncio.Lock())
async def screen(bot,u,text,rows,photo=None,html_mode=False,panel=False):
    key=(bot.id,u)
    async with menu_lock(bot,u):
        admin_panels.discard(key); home_panels.discard(key)
        result=await _screen(bot,u,text,rows,photo,html_mode)
        if panel and result: admin_panels.add(key)
        if result and text.startswith("<b>🦅 SOKOLENOK | ГЛАВНОЕ МЕНЮ</b>"): home_panels.add(key)
async def _screen(bot,u,text,rows,photo=None,html_mode=False):
    # Persist one menu per bot account/user. Telegram cannot edit a photo into text.
    old=one('SELECT * FROM menus WHERE bot=? AND uid=?',(bot.id,u)); markup=kb(*rows); text=text if html_mode else text[:4096]
    if old and not photo and not old['media']:
        try:
            await bot.edit_message_text(text,chat_id=u,message_id=old['mid'],reply_markup=markup,parse_mode='HTML' if html_mode else None); return True
        except TelegramBadRequest as e:
            if 'message is not modified' in str(e).lower(): return True
            log.info('Замена меню: %s',details(e))
            if not any(t in str(e).lower() for t in ('message to edit not found',"message can't be edited",'message_id_invalid')): raise
    if old and photo and old['media']:
        try:
            from aiogram.types import InputMediaPhoto
            await bot.edit_message_media(chat_id=u,message_id=old['mid'],media=InputMediaPhoto(media=photo,caption=text if html_mode else text[:1024],parse_mode="HTML" if html_mode else None),reply_markup=markup); return True
        except TelegramBadRequest as e:
            if 'message is not modified' in str(e).lower(): return True
    m=await safe(bot,u,text,photo,rows,html_mode)
    if m:
        write('INSERT OR REPLACE INTO menus VALUES(?,?,?,?)',(bot.id,u,m.message_id,int(bool(photo))))
        if old: await drop(bot,u,old['mid'])
        return True
    return False
def form_back(step,data):
    if data.get('return_to'): return data['return_to']
    if step.startswith('a:'): return 'admin'
    if step.startswith('leave:') or step=='case:leave': return 'leave'
    if step=='contract': return 'reward'
    if step=='proof': return {'payment':'fines','appeal':'fines','delay':'fines','salary':'salary','referral':'salary','leave':'leave','idea':'family:0','reward':'salary','reward_unpaid':'salary'}.get(data.get('kind'),'achievements')
    if step.startswith('case:'): return {'appeal':'fines','delay':'fines','salary':'salary','referral':'salary','idea':'family:0'}.get(step[5:],'home')
    return 'home'
async def form(bot,u,state,step,text,**data):
    dest=form_back(step,data)
    await state.clear(); await state.set_state(step); await state.update_data(**{**data, "_return":dest, "_prompt":text})
    rows=[back(dest)]
    if step in ('regnick','regstatic') and await in_group(bot,u):
        rows.insert(0,[('🆘 Нужна помощь','sos')])
    await screen(bot,u,text,rows)
async def tag(bot,u,gid):
    if not group(): return 'Группа не настроена.'
    try:
        m=await bot.get_chat_member(group(),u)
        if m.status=='creator': return 'Владельцу группы подпись нужно настроить вручную.'
        if m.status=='administrator':
            if m.can_be_edited: await bot.set_chat_administrator_custom_title(group(),u,'#'+gid)
            elif getattr(m,'custom_title',None)!='#'+gid: return 'Подпись администратора нужно настроить вручную.'
        elif m.status=='member' or (m.status=='restricted' and m.is_member): await bot.set_chat_member_tag(group(),u,'#'+gid)
        else: return 'Игрок не состоит в чате.'
    except TelegramAPIError as e: return 'Не удалось назначить статик: '+details(e)[:250]
def is_member(m):
    return m.status in ('creator','administrator','member') or (m.status=='restricted' and m.is_member)
async def in_group(bot,u):
    if not group(): return False
    try: return is_member(await bot.get_chat_member(group(),u))
    except TelegramAPIError: return False
async def ensure_joined(bot,u):
    """Never register a person unless Telegram confirms group membership."""
    gid=group()
    if not gid: return 'Группа не настроена (GROUP_ID).'
    try:
        if is_member(await bot.get_chat_member(gid,u)): return None
    except TelegramAPIError as e:
        log.info('Проверка участника %s в %s: %s',u,gid,details(e))
    try:
        accepted=await bot.approve_chat_join_request(chat_id=gid,user_id=u)
        if not accepted: return f'Telegram не подтвердил приём в чат {gid}. Заявка сохранена.'
    except TelegramAPIError as e:
        # An administrator may have approved the Telegram request concurrently.
        try:
            if is_member(await bot.get_chat_member(gid,u)): return None
        except TelegramAPIError: pass
        log.warning('Приём %s в %s: %s',u,gid,details(e))
        return f'Не удалось принять в чат {gid}: {details(e)[:500]}\nПроверь, что заявка на вступление ещё активна и бот имеет право приглашать участников.'
    last='Telegram ещё не подтвердил членство.'
    for delay in (0,.4,1,2):
        if delay: await asyncio.sleep(delay)
        try:
            if is_member(await bot.get_chat_member(gid,u)): return None
        except TelegramAPIError as e: last=details(e)[:500]
    return f'Приём запрошен, но членство в чате {gid} не подтверждено: {last}\nПовтори проверку через эту заявку.'
FAMILY_PAGE_SIZE = 8

async def family_view(bot,u,page=0):
    chat=group()
    if not chat or not person(u):
        return await screen(bot,u,'Раздел доступен зарегистрированным участникам семьи.',[back()])
    try:
        viewer=await bot.get_chat_member(chat,u)
        if not is_member(viewer):
            return await screen(bot,u,'Раздел доступен только участникам семейного чата.',[back()])
    except TelegramAPIError:
        return await screen(bot,u,'Не удалось проверить доступ. Попробуй чуть позже.',[back()])
    total=one('SELECT count(*) n FROM people')['n']
    last=max(0,(total-1)//FAMILY_PAGE_SIZE)
    page=max(0,min(page,last))
    rs=allrows('SELECT * FROM people ORDER BY rank DESC,nick COLLATE NOCASE,gid,uid LIMIT ? OFFSET ?',
               (FAMILY_PAGE_SIZE,page*FAMILY_PAGE_SIZE))
    lines=[]; unchecked=0; absent=0
    for p in rs:
        uid=int(p['uid'])
        try:
            member=await bot.get_chat_member(chat,uid)
        except TelegramAPIError:
            unchecked+=1
            continue
        if not is_member(member) or member.user.is_bot or not person(uid):
            absent+=1
            continue
        username=getattr(member.user,'username',None)
        url=('https://t.me/'+username+'?profile' if username and re.fullmatch(r'[A-Za-z0-9_]+',username)
             else f'tg://user?id={uid}')
        nick=str(p['nick'] or member.user.full_name or 'Ник не указан')[:80]
        gid=str(p['gid'] or '—')[:24]
        lines.append(f'• <a href="{escape(url,quote=True)}">{escape(nick)}</a> · #{escape(gid)}')
    # Recheck the viewer if they left while the list was being fetched.
    try:
        allowed=bool(person(u)) and is_member(await bot.get_chat_member(chat,u))
    except TelegramAPIError:
        allowed=False
    if not allowed:
        return await screen(bot,u,'Не удалось подтвердить участие в семейном чате.',[back()])
    text='<b>'+escape(banner('МОЯ СЕМЬЯ'))+'</b>\n'+f'Профилей в базе: {total} · Страница {page+1}/{last+1}\n\n'
    text+='\n'.join(lines) if lines else 'На этой странице нет подтверждённых участников.'
    if absent or unchecked:
        text+=f'\n\nНе отображено: {absent+unchecked} (не в чате или не удалось проверить).'
    text+='\n\nНажми на ник, чтобы открыть Telegram.'
    nav=[]
    if page: nav.append(('◀',f'family:{page-1}'))
    if page<last: nav.append(('▶',f'family:{page+1}'))
    await screen(bot,u,text,[nav,[('🔄 Обновить',f'family:{page}')],[('📚 Устав и правила','info'),('💡 Предложение','idea')],back()],html_mode=True)

async def home(bot,u,state):
    await state.clear(); p=person(u)
    if not p:
        r=one('SELECT * FROM applications WHERE uid=?',(u,))
        if (not r or not r['nick'] or not r['gid']) and not admin(u): return await form(bot,u,state,'regnick','Напиши игровой ник на русском, например Иван Иванов.')
        ready=bool(r and r['nick'] and r['gid'])
        rows=[[('🔗 Получить ссылку на вступление','joinlink')]] if ready else [[('📝 Зарегистрироваться','register')]]
        if await in_group(bot,u): rows.append([('🆘 Нужна помощь','sos')])
        if unread(u): rows.append([(f'🔔 Уведомления ({unread(u)})','inbox:0')])
        if admin(u): rows.append([('⚙ Админ-панель','admin')])
        return await screen(bot,u,'🦅 SOKOLENOK\n'+('Анкета сохранена. Если ты ещё не в чате, получи ссылку и подай заявку на вступление. Затем дождись решения руководства.' if ready else 'Для доступа заполни профиль.'),rows)
    if not p['nick'] and not admin(u): return await form(bot,u,state,'nick','Укажи игровой ник на русском. Например: Иван Иванов.')
    await screen(bot,u,home_text(p),menu_rows(u),html_mode=True)
def queue_count():
    return one("SELECT (SELECT count(*) FROM cases WHERE status='pending') + (SELECT count(*) FROM applications) AS n")['n']
async def refresh_admin_panels(bot):
    # Only edit existing administration keyboards; never send a new message.
    for key in tuple(admin_panels):
        bid,u=key
        if bid!=bot.id: continue
        async with menu_lock(bot,u):
            if key not in admin_panels or not admin(u):
                admin_panels.discard(key); continue
            old=one('SELECT * FROM menus WHERE bot=? AND uid=?',(bot.id,u))
            if not old or old['media']:
                admin_panels.discard(key); continue
            try:
                await bot.edit_message_reply_markup(chat_id=u,message_id=old['mid'],reply_markup=kb(*admin_rows(u)))
            except TelegramBadRequest as e:
                if 'message is not modified' not in str(e).lower():
                    admin_panels.discard(key); log.info('Счётчик заявок: %s',details(e))
            except TelegramAPIError as e:
                log.info('Счётчик заявок: %s',details(e))
def promotion_notice_schema():
    write('CREATE TABLE IF NOT EXISTS promotion_notices(bot INTEGER, uid INTEGER, cid INTEGER, nid INTEGER NOT NULL, PRIMARY KEY(bot,uid,cid))')

def enqueue_promotion_notices(bot_id,cid=None):
    promotion_notice_schema()
    query="SELECT * FROM cases WHERE kind='promotion' AND status='pending'"
    args=()
    if cid is not None: query+=' AND id=?'; args=(cid,)
    recipients=admins()
    changed=set()
    with db:
        for r in db.execute(query,args).fetchall():
            for uid in recipients-{r['uid']}:
                if db.execute('SELECT 1 FROM promotion_notices WHERE bot=? AND uid=? AND cid=?',(bot_id,uid,r['id'])).fetchone(): continue
                body=f'📈 Новая заявка на повышение №{r["id"]}\n{name(person(r["uid"]))}\nУровень: {r["rank"]} → {r["rank"]+1 if r["rank"] is not None else "?"}'
                nid=db.execute('INSERT INTO inbox(uid,body) VALUES(?,?)',(uid,body)).lastrowid
                db.execute('INSERT INTO promotion_notices VALUES(?,?,?,?)',(bot_id,uid,r['id'],nid))
                changed.add(uid)
    return changed

async def close_promotion_notices(bot,cid=None):
    promotion_notice_schema()
    sql='''SELECT pn.uid,pn.nid FROM promotion_notices pn JOIN inbox i ON i.id=pn.nid AND i.uid=pn.uid
      LEFT JOIN cases c ON c.id=pn.cid
      WHERE pn.bot=? AND i.read_at IS NULL AND (c.id IS NULL OR c.status<>'pending')'''
    args=(bot.id,)
    if cid is not None: sql+=' AND pn.cid=?'; args+=(cid,)
    rs=allrows(sql,args)
    with db:
        for r in rs: db.execute('UPDATE inbox SET read_at=CURRENT_TIMESTAMP WHERE uid=? AND id=?',(r['uid'],r['nid']))
    for uid in {r['uid'] for r in rs}:
        try: await refresh_notice(bot,uid)
        except Exception as e: log.warning('Уведомление о повышении: %s',details(e))

async def notice_case(bot,cid):
    r=one('SELECT kind FROM cases WHERE id=?',(cid,))
    if r and r['kind']=='promotion':
        for uid in enqueue_promotion_notices(bot.id,cid):
            try: await refresh_notice(bot,uid)
            except Exception as e: log.warning('Уведомление о повышении: %s',details(e))
    await refresh_admin_panels(bot)
async def notice_join(bot,u):
    await refresh_admin_panels(bot)
def home_text(p):
    if not p: return '<b>🦅 SOKOLENOK</b>\n'+LINE+'\nДобро пожаловать!'
    u=p['uid']
    pay=one("SELECT coalesce(sum(amount),0) s FROM payouts WHERE uid=? AND status='accrued'",(u,))['s']
    debt=one("SELECT coalesce(sum(amount),0) s FROM fines WHERE uid=? AND status IN ('active','checking')",(u,))['s']
    pending=one("SELECT count(*) n FROM cases WHERE uid=? AND status='pending'",(u,))['n']
    return (f'<b>🦅 SOKOLENOK | ГЛАВНОЕ МЕНЮ</b>\n{LINE}\n'
            f'Привет, <b>{escape(p["nick"] or "Соколенок")}</b>! · #{escape(str(p["gid"]))}\n'
            f'Уровень: {p["rank"]}/11\n\n💰 К выплате: <b>{rub(pay)}</b>\n⚖ Задолженность: <b>{rub(debt)}</b>\n'
            f'📥 Заявок на проверке: {pending}')
def profile_text(p):
    u=p['uid']; pos=', '.join(assigned_positions(u)); w=len(warnings(u)); debt=one("SELECT coalesce(sum(amount),0) s FROM fines WHERE uid=? AND status IN ('active','checking')",(u,))['s']
    return (f'<b>🦅 SOKOLENOK | ЛИЧНЫЙ КАБИНЕТ</b>\n{LINE}\n'
            f'👤 Игровой ник: <b>{escape(p["nick"] or "не указан")}</b>\n'
            f'🆔 Статик: <b>#{escape(str(p["gid"]))}</b>\n\n'
            f'🦅 Должность: <b>{escape(pos)}</b>\n'
            f'🎖 Уровень семьи: <b>{p["rank"]} из 11</b>\n\n'
            f'⚖️ Выговоры: <b>{w}/3</b>\n💰 Задолженность: <b>{rub(debt)}</b>\n{escape(leave_summary(u))}\n{LINE}\n'
            f'<i>{MOTTO}</i>')
def leave_buttons(rs,prefix):
    return [[(f'{leave_status(r)} · {name(person(r["uid"])) if prefix.startswith("a:") else "№"+str(r["id"])}',f'{prefix}:{r["id"]}')] for r in rs]
async def leave_home(bot,u,notice=''):
    rs=leave_rows(u); counts={m:len(leave_rows(u,m)) for m in ('active','upcoming','pending','unknown','history')}
    await screen(bot,u,banner('ОТГУЛЫ')+'\n'+(notice+'\n\n' if notice else '')+leave_summary(u)+f'\nНа проверке: {counts["pending"]} · Запланировано: {counts["upcoming"]}',[[('➕ Оформить отгул','leave:new')],[('📅 Мои отгулы','leave:list:0')],back()])
async def leave_list(bot,u,mode='all',page=0,admin_mode=False,notice=''):
    rs=leave_rows(None if admin_mode else u,mode); page=max(0,min(page,max(0,(len(rs)-1)//PAGE_SIZE))); prefix='a:leavelist:'+mode if admin_mode else 'leave:list'; items=rs[page*PAGE_SIZE:(page+1)*PAGE_SIZE]
    rows=leave_buttons(items,'a:leaveview' if admin_mode else 'leave:view'); nav=[]
    if page: nav.append(('◀',f'{prefix}:{page-1}'))
    if (page+1)*PAGE_SIZE<len(rs): nav.append(('▶',f'{prefix}:{page+1}'))
    text=banner('РЕЕСТР ОТГУЛОВ' if admin_mode else 'МОИ ОТГУЛЫ')+f'\nВсего: {len(rs)}'+('\n'+notice if notice else '')
    if not items: text+='\nНет записей.'
    else:
        text+='\n\n'+'\n'.join(f'{name(person(r["uid"])) if admin_mode else "№"+str(r["id"])} · {period_label(r)} · {leave_status(r)}' for r in items)
    await screen(bot,u,text,rows+[nav,back('a:leaves' if admin_mode else 'leave')])
async def admin_leaves(bot,u):
    opts=[('🏖 Сейчас на отгуле','active'),('📅 Запланированы','upcoming'),('⏳ На проверке','pending'),('⚠ Уточнить даты','unknown'),('📂 История','history')]
    await screen(bot,u,banner('ОТГУЛЫ СОСТАВА')+'\nПериоды учитываются автоматически. Открой запись для управления.',[[(f'{t} ({len(leave_rows(None,k))})',f'a:leavelist:{k}:0')] for t,k in opts]+[back('a:members')])
async def leave_detail(bot,u,cid,admin_mode=False):
    r=next((x for x in leave_rows(None if admin_mode else u) if x['id']==cid),None)
    dest='a:leaves' if admin_mode else 'leave:list:0'
    if not r: return await screen(bot,u,'Отгул не найден.',[back(dest)])
    rows=[]; status=leave_status(r)
    if admin_mode and r['status']=='pending': rows.append([('Рассмотреть',f'a:case:{cid}')])
    if r['status']=='pending' or (r['status']=='approved' and not r['ended_at'] and (not r['end_date'] or r['end_date']>=today().isoformat())):
        if admin_mode: rows.append([('✏ Уточнить даты',f'a:leavedates:{cid}')])
        rows.append([('Отозвать' if r['status']=='pending' else 'Завершить досрочно',f'{"a:leaveendask" if admin_mode else "leave:endask"}:{cid}')])
    await screen(bot,u,banner('ОТГУЛ')+f'\n{name(person(r["uid"]))}\n{status}\n📅 {period_label(r)}\n\nПричина: {r["body"]}'+('\nРешение: '+r['decision'] if r['decision'] else ''),rows+[back(dest)])
async def discipline_home(bot,u):
    fines=one("SELECT count(*) n,coalesce(sum(amount),0) s FROM fines WHERE status IN ('active','checking')")
    w=one('SELECT count(*) n FROM warns WHERE removed IS NULL')['n']; expire_warns(); w=one('SELECT count(*) n FROM warns WHERE removed IS NULL')['n']
    await screen(bot,u,banner('ДИСЦИПЛИНА')+f'\nАктивных штрафов: {fines["n"]} · {rub(fines["s"])}\nВыговоров: {w}',[[('➕ Выдать наказание','a:list:fine:0')],[('💸 Активные штрафы','a:finelist:all:0')],[('⚠ Активные выговоры','a:warnlist:all:0')],[('📂 История штрафов','a:finelist:history:0')],back('admin')])
async def fine_list(bot,u,scope,page=0,notice=''):
    where="status IN ('active','checking')"; args=[]; dest='a:discipline'
    if scope=='history': where="status NOT IN ('active','checking')"
    elif scope!='all': where+=' AND uid=?'; args.append(int(scope)); dest=f'a:person:view:{scope}'
    total=one('SELECT count(*) n FROM fines WHERE '+where,tuple(args))['n']; page=max(0,min(page,max(0,(total-1)//PAGE_SIZE)))
    rs=allrows('SELECT * FROM fines WHERE '+where+' ORDER BY id DESC LIMIT ? OFFSET ?',tuple(args+[PAGE_SIZE,page*PAGE_SIZE])); rows=[]
    for r in rs: rows.append([(f'#{r["id"]} · {name(person(r["uid"]))} · {rub(r["amount"])}',f'a:finedetail:{r["id"]}:{scope}:{page}')])
    nav=[]
    if page: nav.append(('◀',f'a:finelist:{scope}:{page-1}'))
    if (page+1)*PAGE_SIZE<total: nav.append(('▶',f'a:finelist:{scope}:{page+1}'))
    await screen(bot,u,banner('ШТРАФЫ')+f'\nЗаписей: {total}'+('\n'+notice if notice else '')+('\nНет записей.' if not total else ''),rows+[nav,back(dest)])
async def fine_detail(bot,u,fid,scope='all',page=0):
    f=one('SELECT * FROM fines WHERE id=?',(fid,)); dest=f'a:finelist:{scope}:{page}'
    if not f: return await screen(bot,u,'Штраф не найден.',[back(dest)])
    rows=[]; d=one('SELECT * FROM discipline WHERE fine_id=?',(fid,)); w=one('SELECT * FROM warns WHERE id=? AND removed IS NULL',(d['warn_id'],)) if d and d['warn_id'] else None
    if f['status'] in ('active','checking'): rows.append([('✅ Отметить оплаченным',f'a:fclose:paid:{fid}:{scope}:{page}'),('❌ Отменить',f'a:fclose:cancelled:{fid}:{scope}:{page}')])
    if w: rows.append([('Снять связанный выговор',f'a:unwarn:{w["id"]}')])
    if d:
        for i,_ in enumerate(json.loads(d['photos'])): rows.append([(f'📷 Доказательство {i+1}',f'a:fproof:{fid}:{i}:{scope}:{page}')])
    await screen(bot,u,banner('ШТРАФ №'+str(fid))+f'\n{name(person(f["uid"]))}\n💰 {rub(f["amount"])} · {STAT.get(f["status"],f["status"])}\nПричина: {f["reason"]}\nВыдал: {name(person(f["issuer"])) if person(f["issuer"]) else f["issuer"]}\nСрок (UTC): {f["due"]}'+('\nСвязанный выговор снимается отдельно.' if w else '')+('\nЗакрытие: '+f['close_reason'] if f['close_reason'] else ''),rows+[back(dest)])
async def warn_list(bot,u,scope,page=0,notice=''):
    expire_warns(); rs=warnings(int(scope)) if scope!='all' else allrows('SELECT * FROM warns WHERE removed IS NULL ORDER BY id DESC'); page=max(0,min(page,max(0,(len(rs)-1)//PAGE_SIZE))); dest='a:discipline' if scope=='all' else f'a:person:view:{scope}'; rows=[[(f'#{r["id"]} · {name(person(r["uid"]))} · {r["reason"][:30]}',f'a:warndetail:{r["id"]}:{scope}:{page}')] for r in rs[page*PAGE_SIZE:(page+1)*PAGE_SIZE]]; nav=[]
    if page: nav.append(('◀',f'a:warnlist:{scope}:{page-1}'))
    if (page+1)*PAGE_SIZE<len(rs): nav.append(('▶',f'a:warnlist:{scope}:{page+1}'))
    await screen(bot,u,banner('АКТИВНЫЕ ВЫГОВОРЫ')+f'\nВсего: {len(rs)}'+('\n'+notice if notice else ''),rows+[nav,back(dest)])
async def eligible(bot,p):
    n=p['rank']; u=p['uid']; expire_warns()
    if n not in PROMOS: return 'Уровни 8–9 назначаются по итогам голосования; 10–11 закреплены за основателями.'
    if blocked(u): return 'Повышение приостановлено: действует серьёзный выговор.'
    days=PROMOS[n][0]
    if days:
        if not p['rank_since']: return 'Дата получения текущего уровня неизвестна. Руководству нужно подтвердить уровень в админке.'
        elapsed=(datetime.now(timezone.utc)-datetime.fromisoformat(p['rank_since']).replace(tzinfo=timezone.utc)).total_seconds()
        if elapsed<days*86400: return f'До подачи осталось {max(1,int((days*86400-elapsed+3599)//3600))} ч.'
    if n==1 and (not p['charter_ack'] or not await in_group(bot,u)): return 'Сначала вступи в общий чат и нажми «Ознакомлен» в уставе.'
    return None
async def contract_picker(bot,u,state,page=0,notice=''):
    x=await state.get_data(); idx=x.get('contract'); p=person(u)
    if not p or not isinstance(idx,int) or not 0<=idx<len(CONTRACTS): return await home(bot,u,state)
    selected=list(dict.fromkeys([u]+[uid for uid in x.get('selected',[]) if uid!=u and person(uid)]))
    await state.update_data(selected=selected)
    rs=allrows('SELECT * FROM people WHERE uid<>? ORDER BY nick COLLATE NOCASE,gid',(u,))
    page=max(0,min(page,max(0,(len(rs)-1)//PAGE_SIZE)))
    t,amount=CONTRACTS[idx]
    text=banner('УЧАСТНИКИ КОНТРАКТА')+f'\n{contract_label(t,amount)}\nТы уже добавлен. Выбрано: {len(selected)}\n'+('\n'+notice+'\n' if notice else '')+'\nВыбери коллег или отправь их статики текстом.'
    rows=[[('👤 Выполнил один','cp:solo')],[('✅ Продолжить','cp:done')]]
    rows += [[(('✅ ' if r['uid'] in selected else '➕ ')+name(r),f'cp:toggle:{r["uid"]}:{page}')] for r in rs[page*PAGE_SIZE:(page+1)*PAGE_SIZE]]
    nav=[]
    if page: nav.append(('◀',f'cp:page:{page-1}'))
    if (page+1)*PAGE_SIZE<len(rs): nav.append(('▶',f'cp:page:{page+1}'))
    await screen(bot,u,text,rows+[nav,back('reward')])

async def contract_finish(bot,u,state,selected):
    x=await state.get_data(); idx=x.get('contract'); selected=list(dict.fromkeys([u]+list(selected)))
    if not isinstance(idx,int) or not 0<=idx<len(CONTRACTS) or not person(u): return await home(bot,u,state)
    if len(selected)>30 or any(not person(uid) for uid in selected): return await contract_picker(bot,u,state,notice='Состав изменился. Проверь участников.')
    t,amount=CONTRACTS[idx]; unpaid=t==GOP_STOP
    share,rem=divmod(0 if unpaid else amount,len(selected))
    targets=[{'uid':uid,'amount':share+int(j<rem)} for j,uid in enumerate(selected)]
    if unpaid:
        body=contract_label(t,amount)+'\n'+GOP_STOP_RULE+'\n\nУчастники:\n'+'\n'.join('#'+str(person(uid)['gid']) for uid in selected)
    else:
        body=f'{t} · {rub(amount)}\n'+'\n'.join(f'#{person(z["uid"])["gid"]}: {rub(z["amount"])}' for z in targets)
    await begin_case(bot,u,state,'reward_unpaid' if unpaid else 'reward',body)
    await state.update_data(targets=targets)

def contract_count_since_rank(p):
    if not p['rank_since']: return None
    return one('''SELECT count(*) n FROM cases c WHERE c.kind IN ('reward','reward_unpaid')
      AND c.status='approved' AND datetime(c.created)>=datetime(?)
      AND (c.uid=? OR EXISTS(SELECT 1 FROM reward_split rs WHERE rs.cid=c.id AND rs.uid=?))''',
      (p['rank_since'],p['uid'],p['uid']))['n']

MY_CONTRACT_FILTER = "c.kind IN ('reward','reward_unpaid') AND (c.uid=? OR EXISTS(SELECT 1 FROM reward_split rs WHERE rs.cid=c.id AND rs.uid=?))"
async def my_contracts(bot,u,page=0):
    total=one('SELECT count(*) n FROM cases c WHERE '+MY_CONTRACT_FILTER,(u,u))['n']
    page=max(0,min(page,max(0,(total-1)//PAGE_SIZE)))
    rs=allrows('SELECT c.* FROM cases c WHERE '+MY_CONTRACT_FILTER+' ORDER BY c.id DESC LIMIT ? OFFSET ?',(u,u,PAGE_SIZE,page*PAGE_SIZE))
    rows=[[(f'#{r["id"]} · {r["body"].splitlines()[0][:55]} · {STAT.get(r["status"],r["status"])}',f'mycontract:{r["id"]}:{page}')] for r in rs]
    nav=[]
    if page: nav.append(('◀',f'mycontracts:{page-1}'))
    if (page+1)*PAGE_SIZE<total: nav.append(('▶',f'mycontracts:{page+1}'))
    await screen(bot,u,banner('МОИ КОНТРАКТЫ')+f'\nВсего: {total}'+('\nПока нет контрактов.' if not total else '')+'\nУчитываются и групповые контракты, сданные товарищами.',rows+[nav,back('salary')])

async def my_contract_detail(bot,u,cid,page):
    r=one('SELECT c.* FROM cases c WHERE c.id=? AND '+MY_CONTRACT_FILTER,(cid,u,u))
    if not r: return await my_contracts(bot,u,page)
    await screen(bot,u,banner('КОНТРАКТ №'+str(cid))+'\n'+STAT.get(r['status'],r['status'])+' · '+r['created']+' UTC\n\n'+r['body']+('\n\nРешение: '+r['decision'] if r['decision'] else ''),[back(f'mycontracts:{page}')])

def proof_requirement(p,x):
    # Promotion is reviewed manually; screenshots and contract counts never block submission.
    if x['kind']=='promotion': return None
    if x['kind'] in ('payment','reward','reward_unpaid','salary'): return 'Прикрепи хотя бы одно фото перед отправкой.'
    return None

async def proof_screen(bot,u,state,notice=''):
    x=await state.get_data(); required=proof_requirement(person(u),x)
    n=len(x.get('photos',[]))
    if x['kind']=='promotion':
        instruction='Скриншот не требуется. Нажми «Отправить» — решение примет руководство.'
        if n: instruction+=f'\nПрикреплено фото: {n}/10.'
        text=f"{x['body']}\n\n{instruction}"
        if notice: text+='\n\n⚠ '+notice
        return await screen(bot,u,text,[[('📨 Отправить заявку','submit')],back(form_back('proof',x))])
    elif required:
        instruction=('✅ Подтверждение приложено. Можно отправить.' if n else required)
    else:
        instruction='Фото необязательно.'
    text=f"{x['body']}\n\n{instruction}\nПрикреплено фото: {n}/10."
    if not n and required: text+='\nОтправь скриншот как фото, не файлом.'
    if notice: text+='\n\n⚠ '+notice
    await screen(bot,u,text,[[('📨 Отправить','submit')],back(form_back('proof',x))])

async def begin_case(bot,u,state,kind,body,rank=None,ref=None,photos=None):
    await state.clear(); await state.set_state('proof'); await state.update_data(kind=kind,body=body,rank=rank,ref=ref,photos=photos or []); await proof_screen(bot,u,state)
async def list_people(bot,u,mode,page=0):
    rs=allrows('SELECT * FROM people ORDER BY nick,gid LIMIT ? OFFSET ?',(PAGE_SIZE,page*PAGE_SIZE)); rows=[[(name(p)+(' · 🏖' if leave_rows(p['uid'],'active') else ''),f'a:person:{mode}:{p["uid"]}')] for p in rs]; nav=[]
    if page: nav.append(('◀',f'a:list:{mode}:{page-1}'))
    if one('SELECT 1 FROM people LIMIT 1 OFFSET ?',((page+1)*PAGE_SIZE,)): nav.append(('▶',f'a:list:{mode}:{page+1}'))
    await screen(bot,u,'Выбери участника:',rows+[nav,[('🔎 По нику / статику / ID',f'a:search:{mode}')],back({'view':'a:members','role':'a:roles','fine':'a:discipline','payout':'a:payouts:0'}.get(mode,'admin'))])
def admin_rows(u):
    return [[(f'📥 Заявки ({queue_count()})','a:queue:0')],[('👥 Личный состав','a:members'),('💰 Финансы','a:payouts:0')],[('⚖ Дисциплина','a:discipline'),('📊 Участие в контрактах','a:contrib:7:all:0')],[('📢 Объявление','a:news'),('⚙ Настройки','a:settings')],back()]

async def admin_members(bot,u):
    await screen(bot,u,banner('ЛИЧНЫЙ СОСТАВ'),[[('👥 Участники','a:list:view:0')],[('🔍 Сверка состава','a:roster'),('🏷 Статики','a:tags')],[(f'🏖 Отгулы ({len(leave_rows(None,"active"))})','a:leaves'),('⚠ Профили','a:profiles:0')],back('admin')])

async def admin_settings(bot,u):
    rows=[[('📝 Редактировать разделы','a:info')]]
    if u==owner(): rows.append([('🔑 Управление админами','a:roles')])
    await screen(bot,u,banner('НАСТРОЙКИ'),rows+[back('admin')])
async def admin_home(bot,u):
    await screen(bot,u,banner('УПРАВЛЕНИЕ СЕМЬЁЙ')+'\n⚙ Панель руководства\nВыбери действие.',admin_rows(u),panel=True)
    await refresh_admin_panels(bot)
async def admin_person(bot,u,state,mode,target,return_to=None):
    p=person(target)
    if not p: return await screen(bot,u,'Участник не найден.',[back('a:roster' if mode=='roster' else 'admin')])
    if mode=='fine': return await screen(bot,u,'Нарушение: '+name(p),[[(t,f'a:off:{target}:{i}')] for i,(t,_,_) in enumerate(OFFENSES)]+[back('admin')])
    if mode=='payout': return await form(bot,u,state,'a:payout',f'{name(p)}\nВведи сумму начисления в рублях.',target=target,return_to=f'a:person:view:{target}')
    if mode=='role':
        if u!=owner(): return
        return await screen(bot,u,name(p)+'\n'+('Есть доступ' if admin(target) else 'Нет доступа'),[[('Выдать',f'a:grant:{target}'),('Отозвать',f'a:revoke:{target}')],back('a:roles')])
    rows=[[('Уровень',f'a:level:{target}'),('Должности',f'a:pos:{target}')],[('Штраф / варн',f'a:person:fine:{target}'),('Начислить выплату',f'a:person:payout:{target}')],[('Выговоры',f'a:warns:{target}'),('Выплаты',f'a:pays:{target}')],[('Штрафы',f'a:finelist:{target}:0'),('Обновить статик',f'a:tag:{target}')],[('Отгулы',f'a:personleaves:{target}')],[('Исключить',f'a:kickask:{target}')],back(return_to or ('a:roster' if mode=='roster' else 'a:list:view:0'))]
    if mode=='roster':
        rows[-2]=[('Исключить',f'a:kickask:{target}:roster')]
    elif mode=='view' and roster_snapshot(bot,u):
        rows.insert(-1,[('🔍 К сверке состава','a:roster')])
    await screen(bot,u,profile_text(p)+f'\nTelegram ID: {target}',rows,html_mode=True)
async def case_view(bot,u,cid):
    r=one('SELECT * FROM cases WHERE id=?',(cid,))
    if not r: return await screen(bot,u,'Заявка не найдена.',[back('a:queue:0')])
    photos=json.loads(r['photos']); rows=[]
    for i in range(len(photos)): rows.append([(f'📷 Подтверждение {i+1}',f'a:proof:{cid}:{i}')])
    if r['status']=='pending': rows.append([('✅ Одобрить',f'a:yes:{cid}'),('❌ Отклонить',f'a:no:{cid}')])
    extra=''
    if r['kind']=='promotion' and person(r['uid']):
        count=contract_count_since_rank(person(r['uid']))
        if count is not None: extra=f'\nПодтверждённых контрактов на текущем уровне сейчас: {count}'
    if r['kind']=='leave':
        period=one('SELECT * FROM leave_periods WHERE cid=?',(cid,)); extra='\n📅 '+(period_label(period) if period else 'Уточнить даты')
        if not period or not period['start_date'] or not period['end_date']: rows.insert(0,[('✏ Указать даты',f'a:leavedates:{cid}')])
    await screen(bot,u,f"№{cid} · {KINDS.get(r['kind'],r['kind'])}\n{name(person(r['uid']))}\n{STAT.get(r['status'],r['status'])}{extra}\n\n{r['body']}",rows+[back(f'a:qcat:{r["kind"]}:0')])
async def decision(bot,u,cid,yes,reason=''):
    r=one('SELECT * FROM cases WHERE id=?',(cid,))
    if not r or r['status']!='pending': return 'Заявка уже обработана.'
    if yes and r['kind']=='promotion':
        err=await eligible(bot,person(r['uid'])) if person(r['uid']) else 'Участник выбыл.'
        if err: return err
    if yes and r['kind']=='leave':
        period=one('SELECT * FROM leave_periods WHERE cid=?',(cid,))
        if not period or not period['start_date'] or not period['end_date']: return 'Сначала укажи даты отгула в карточке заявки.'
        if period['end_date']<today().isoformat(): return 'Период уже прошёл. Уточни даты или отклони заявку.'
        if overlap(r['uid'],period['start_date'],period['end_date'],cid): return 'Пересечение с другим отгулом. Проверь даты.'
    if r['kind']=='appeal':
        f=one('SELECT * FROM fines WHERE id=?',(r['ref'],))
        if f and f['issuer']==u: return 'Жалобу рассматривает другой администратор.'
    if yes and r['kind']=='reward_unpaid':
        splits=allrows('SELECT * FROM reward_split WHERE cid=?',(cid,))
        if not splits or any(not person(x['uid']) or x['amount']!=0 for x in splits):
            return 'Состав контракта изменился. Отклони заявку и попроси отправить её заново.'
    res=decide_case(cid,u,yes,reason)
    if not res: return 'Не удалось обработать заявку: данные изменились или подтверждения уже использованы.'
    if yes and r['kind']=='promotion': msg=banner('НОВЫЙ УРОВЕНЬ')+f'\n🎉 Поздравляем, {person(r["uid"])["nick"] or "Соколенок"}!\nТвой вклад в развитие семьи не остался незамеченным. Руководство одобрило заявку.\n\n🎖 Уровень семьи: {r["rank"]} → {r["rank"]+1}\nИзменение в игре выполняет руководство.\n{LINE}\nТвой вклад определяет твой рост. 🦅'
    else: msg=banner('РЕШЕНИЕ ПО ЗАЯВКЕ')+f'\n{"✅" if yes else "❌"} Заявка №{cid} ({KINDS.get(r["kind"])}) — {"одобрена" if yes else "отклонена"}.'
    if r['kind']=='leave':
        period=one('SELECT * FROM leave_periods WHERE cid=?',(cid,))
        if period: msg+='\n📅 '+period_label(period)
    if yes and r['kind']=='reward_unpaid': msg+='\nЗасчитано для повышения. Без выплаты из казны.'
    await notify(bot,r['uid'],msg+('\nПричина: '+reason if reason else ''))
    if yes and r['kind']=='reward':
        for split in allrows('SELECT * FROM reward_split WHERE cid=?',(cid,)): await notify(bot,split['uid'],f'Начислено {rub(split["amount"])} по заявке #{cid}.')
    if yes and r['kind']=='reward_unpaid':
        for split in allrows('SELECT * FROM reward_split WHERE cid=?',(cid,)):
            if split['uid']==r['uid']: continue
            await notify(bot,split['uid'],f'✅ «{GOP_STOP}» засчитан по заявке #{cid}. Учитывается для повышения. Без выплаты из казны.')
    if r['kind']=='promotion': await close_promotion_notices(bot,cid)
    await refresh_admin_panels(bot)
    return msg
@router.message(F.chat.type=='private',CommandStart())
@router.message(F.chat.type=='private',Command('menu','cancel'))
async def start(m:Message,state:FSMContext,bot:Bot):
    record_activity(bot,m.from_user.id)
    await home(bot,m.from_user.id,state); await drop(bot,m.chat.id,m.message_id)
    await refresh_notice(bot,m.from_user.id)
@router.message(F.chat.type.in_({'group','supergroup'}),Command('chatid'))
async def chatid(m:Message): await m.answer(f'ID чата: {m.chat.id}')
@router.message(F.chat.type.in_({'group','supergroup'}),Command('groupcheck'))
async def groupcheck(m:Message,bot:Bot):
    if not m.from_user or not founder(m.from_user.id): return
    actual=m.chat.id; configured=group()
    text=f'Текущий чат: {actual}\nНастроенный чат: {configured}\n' + ('✅ ID совпадают.' if actual==configured else '❌ ID не совпадают. Исправь GROUP_ID в настройках хостинга.')
    try:
        me=await bot.get_chat_member(actual,bot.id)
        text+=f'\nСтатус бота: {me.status}\nПриём участников: '+('✅' if getattr(me,'can_invite_users',False) or me.status=='creator' else '❌')+'\nУстановка статиков: '+('✅' if getattr(me,'can_manage_tags',False) or me.status=='creator' else '❌')
    except TelegramAPIError as e: text+='\nОшибка Telegram: '+details(e)[:400]
    await m.answer(text)

def can_get_join_link(u):
    if founder(u): return True
    p=person(u)
    r=one('SELECT * FROM applications WHERE uid=?',(u,))
    return bool((p and p['nick'] and p['gid']) or (r and r['nick'] and r['gid']))


async def fresh_join_instructions(bot,u):
    """Use a new request-only link issued by this bot, never a saved legacy link."""
    gid=group()
    if not gid: return 'Группа пока не настроена. Обратись к руководству.',False
    try:
        if is_member(await bot.get_chat_member(gid,u)):
            return 'Ты уже в общем чате. Если анкета ещё на проверке, дождись решения руководства.',True
        link=await bot.create_chat_invite_link(chat_id=gid,name='SOKOLENOK · вступление',creates_join_request=True,expire_date=datetime.now(timezone.utc)+timedelta(days=1))
        return '🔗 Вступление в общий чат семьи:\n'+link.invite_link+'\n\nНажми на ссылку и подай заявку на вступление. Ссылка действует 24 часа. Если она перестанет работать, запроси новую через /joinlink. Повторно заполнять анкету не нужно.',True
    except TelegramAPIError as e:
        log.warning('Ссылка на вступление для %s: %s',u,details(e))
        return 'Не удалось создать приглашение. Попробуй ещё раз через /joinlink или обратись к руководству.',False

async def show_join_link(bot,u,state):
    if not can_get_join_link(u): return await home(bot,u,state)
    await state.clear()
    text,ok=await fresh_join_instructions(bot,u)
    return await screen(bot,u,banner('ВСТУПЛЕНИЕ')+'\n'+text,[[('🔄 Получить новую ссылку','joinlink')],back()])

@router.message(F.chat.type=='private',Command('joinlink'))
async def joinlink_command(m:Message,state:FSMContext,bot:Bot):
    await show_join_link(bot,m.from_user.id,state)
    await drop(bot,m.chat.id,m.message_id)

@router.chat_join_request()
async def join_req(req:ChatJoinRequest,bot:Bot):
    if req.chat.id!=group():
        log.warning('Заявка получена из чата %s, настроен %s',req.chat.id,group()); return
    u=req.from_user.id; p=person(u)
    async with lock:
        write('INSERT OR IGNORE INTO applications(uid,gid,revision,nick) VALUES(?,?,?,?)',(u,p['gid'] if p else '',secrets.token_hex(4),p['nick'] if p else ''))
        r=one('SELECT * FROM applications WHERE uid=?',(u,))
    await notice_join(bot,u)
    if not r['nick'] or not r['gid']:
        # Telegram grants temporary contact through user_chat_id for a join request.
        await safe(bot,req.user_chat_id,banner('ДОБРО ПОЖАЛОВАТЬ')+'\nДля вступления в семью заполни игровой ник и статик. Нажми /start в этом боте. После заполнения дождись решения руководства.')
@router.chat_member()
async def member_changed(event:ChatMemberUpdated,bot:Bot):
    if event.chat.id!=group(): return
    m=event.new_chat_member; user=m.user; u=user.id
    if user.is_bot: return
    if roster_absent(m):
        # Confirm current state; a delayed event may arrive after a rejoin.
        if await roster_group_ready(bot,event.chat.id):
            if await roster_remove_confirmed(bot,event.chat.id,u):
                await refresh_admin_panels(bot)
            elif not person(u):
                try:
                    if roster_absent(await bot.get_chat_member(event.chat.id,u)):
                        roster_forget(event.chat.id,u)
                except TelegramAPIError: pass
        return
    if not is_member(m): return
    roster_observe(event.chat.id,user)
    if is_member(event.old_chat_member): return
    async with lock:
        p=person(u)
        if p and not one('SELECT 1 FROM applications WHERE uid=?',(u,)):
            err=await tag(bot,u,p['gid'])
            if err: log.info('Статик после вступления %s: %s',u,err)

@router.callback_query(F.message.chat.type=='private')
async def cb(c:CallbackQuery,state:FSMContext,bot:Bot):
    u=c.from_user.id; d=c.data or ''; p=person(u); parts=d.split(':')
    record_activity(bot,u)
    if d=='sos':
        result=await call_family(bot,u,emergency=True)
        try: await c.answer(result,show_alert=True)
        except TelegramAPIError: pass
        return
    if parts[0] in ('inbox','inote','iphoto','ireadall') and await state.get_state():
        # Do not silently discard a draft when a notification arrives.
        try: await c.answer('Сначала заверши действие или нажми «Назад» в меню.',show_alert=True)
        except TelegramAPIError: pass
        return
    if d=='submit':
        active=one('SELECT mid FROM menus WHERE bot=? AND uid=?',(bot.id,u))
        if active and c.message.message_id!=active['mid']:
            try: await c.answer('Это старый экран. Открой актуальное меню бота.',show_alert=True)
            except TelegramAPIError: pass
            return
        if await state.get_state()!='proof' or not p:
            try: await c.answer('Черновик устарел. Открой заявку заново.',show_alert=True)
            except TelegramAPIError: pass
            if p:
                pending=one("SELECT id FROM cases WHERE uid=? AND kind='promotion' AND status='pending'",(u,))
                if pending:
                    await state.clear()
                    return await screen(bot,u,f'✅ Заявка №{pending["id"]} на повышение уже отправлена и ожидает решения.',[[('📂 Мои заявки','history')],back('achievements')])
            return await home(bot,u,state)
        draft=await state.get_data()
        required=proof_requirement(p,draft)
        if required and not draft.get('photos'):
            try: await c.answer('Не хватает подтверждений. Посмотри подсказку на экране.',show_alert=True)
            except TelegramAPIError: pass
            return await proof_screen(bot,u,state,notice='Пока заявку не отправил: '+required)
    try: await c.answer()
    except TelegramBadRequest: pass
    if parts[0] in ('inbox','inote','iphoto','ireadall'):
        if parts[0]=='inbox': return await inbox_view(bot,u,int(parts[1]))
        if d=='ireadall':
            write('UPDATE inbox SET read_at=CURRENT_TIMESTAMP WHERE uid=? AND read_at IS NULL',(u,)); await refresh_notice(bot,u); return await inbox_view(bot,u)
        if parts[0]=='inote': return await notice_view(bot,u,int(parts[1]),int(parts[2]))
        r=one('SELECT * FROM inbox WHERE id=? AND uid=?',(int(parts[1]),u))
        if r and r['photo']: return await screen(bot,u,'📎 Вложение к уведомлению',[back(f'inote:{parts[1]}:{parts[2]}')],r['photo'])
        return await inbox_view(bot,u)
    old=one('SELECT mid FROM menus WHERE bot=? AND uid=?',(bot.id,u))
    if old and c.message.message_id!=old['mid'] and d not in ('nick','joinlink','register','home'):
        return  # Old action buttons cannot change current data.

    if d=='admin' or d.startswith('a:'):
        if not admin(u): return await home(bot,u,state)
        if parts[1:2] and parts[1] in ('roles','grant','revoke','roleid') and u!=owner(): return await home(bot,u,state)
    elif d not in ('home','register','nick','submit','joinlink') and not p: return await home(bot,u,state)
    if d not in ('submit','a:broadcast','a:offconfirm','leave:send') and parts[0]!='cp': await state.clear()
    if d=='home': return await home(bot,u,state)
    if d=='joinlink': return await show_join_link(bot,u,state)
    if d in ('nick','register'): return await form(bot,u,state,'nick' if p else 'regnick','Напиши игровой ник на русском, например Иван Иванов.')
    if d=='profile':
        expire_warns()
        return await screen(bot,u,profile_text(p),[[('📈 Повышение','achievements')],[('🏖 Мои отгулы','leave'),('✏ Изменить ник','nick')],[('📂 Все мои заявки','history')],back()],html_mode=True)
    if parts[0]=='family': return await family_view(bot,u,int(parts[1]) if len(parts)>1 and parts[1].isdigit() else 0)
    if d=='info': return await screen(bot,u,banner('ИНФОРМАЦИЯ О СЕМЬЕ')+'\nУстав, обязанности и действующие регламенты.',[[(title,'section:'+key)] for key,(title,_) in SECTIONS.items()]+[back('family:0')])
    if parts[0]=='section':
        k=parts[1]; title,chs=SECTIONS[k]; rows=[[(t,'chapter:'+key)] for key,(t,_) in chs.items()]
        if k=='charter': rows.append([('✅ Ознакомлен с уставом','ack')])
        return await screen(bot,u,banner(title)+'\nВыбери главу. Все правила семьи — в одном месте.',rows+[back('info')])
    if parts[0]=='chapter':
        k=parts[1]; g,t,b=CHAPTERS[k]; r=one('SELECT * FROM info WHERE key=?',(k,)); title='🦅 SOKOLENOK | '+t; body=r['body'] if r else b; photo=r['photo'] if r else None
        if k in ('s3','r5') and GOP_STOP not in body: body+='\n\n'+GOP_STOP_RULE
        return await screen(bot,u,chapter_html(title,body,formatted=not bool(r)),([[( '📷 Фото / пример', 'chapterphoto:'+k)]] if photo else [])+[back('section:'+g)],html_mode=True)
    if parts[0]=='chapterphoto':
        k=parts[1]; g,t,b=CHAPTERS[k]; r=one('SELECT * FROM info WHERE key=?',(k,))
        return await screen(bot,u,t,[back('chapter:'+k)],r['photo'] if r else None)
    if d=='ack':
        write('UPDATE people SET charter_ack=? WHERE uid=?',(now(),u)); return await screen(bot,u,'✅ Ознакомление с уставом записано.',[[('Подать на повышение','promo')],back('section:charter')])
    if d=='achievements':
        confirmed=contract_count_since_rank(p)
        return await screen(bot,u,banner('ДОСТИЖЕНИЯ И ПОВЫШЕНИЯ')+'\n🎖 Уровень семьи: '+str(p['rank'])+' из 11\n'+(f'Подтверждённых контрактов на текущем уровне: {confirmed} (включая «Гоп-стоп»).' if confirmed is not None else 'Дата уровня не указана; смотри историю контрактов.')+'\n\nРуководство учитывает также другие семейные активности.',[[('⬆ Подать на повышение','promo')],[('📋 Мои контракты','mycontracts:0')],[('📜 Правила повышения','section:promotion')],back('profile')])
    if d=='promo':
        err=await eligible(bot,p)
        if err: return await screen(bot,u,err,[back('achievements')])
        if one("SELECT 1 FROM cases WHERE uid=? AND kind='promotion' AND status='pending'",(u,)): return await screen(bot,u,'Заявка уже рассматривается.',[back('achievements')])
        confirmed=contract_count_since_rank(p)
        return await begin_case(bot,u,state,'promotion',f'{name(p)}\nУровень {p["rank"]} → {p["rank"]+1}\nУсловия: {PROMOS[p["rank"]][1]}'+(f'\nКонтрактов подтверждено на момент подачи: {confirmed} (включая «Гоп-стоп»).' if confirmed is not None else ''),rank=p['rank'])
    if d=='reward': return await screen(bot,u,'Выбери выполненный контракт:',[[(contract_label(t,a),f'contract:{i}')] for i,(t,a) in enumerate(CONTRACTS)]+[back('salary')])
    if parts[0]=='contract':
        idx=int(parts[1])
        if not 0<=idx<len(CONTRACTS): return await home(bot,u,state)
        await state.set_state('contract'); await state.update_data(contract=idx,selected=[u],_return='reward')
        return await contract_picker(bot,u,state)
    if parts[0]=='cp':
        if await state.get_state()!='contract': return await home(bot,u,state)
        x=await state.get_data(); selected=list(dict.fromkeys(x.get('selected',[])))
        if parts[1]=='toggle':
            target=int(parts[2]); page=int(parts[3])
            if target!=u and person(target):
                if target in selected: selected.remove(target)
                elif len(selected)<30: selected.append(target)
            await state.update_data(selected=selected)
            return await contract_picker(bot,u,state,page)
        if parts[1]=='page': return await contract_picker(bot,u,state,int(parts[2]))
        if parts[1]=='solo': return await contract_finish(bot,u,state,[u])
        if parts[1]=='done': return await contract_finish(bot,u,state,selected)
    if d=='leave': return await leave_home(bot,u)
    if d=='leave:new':
        return await screen(bot,u,banner('ОФОРМЛЕНИЕ ОТГУЛА')+'\nВыбери период или укажи даты вручную.',[[('Сегодня','leave:quick:1'),('2 дня','leave:quick:2'),('3 дня','leave:quick:3')],[('7 дней','leave:quick:7'),('📅 Свои даты','leave:dates')],back('leave')])
    if d=='leave:dates': return await form(bot,u,state,'leave:dates','Укажи даты начала и окончания в формате ДД.ММ.ГГГГ — ДД.ММ.ГГГГ. Часовой пояс: '+str(TZ)+'.',return_to='leave')
    if parts[:2]==['leave','quick']:
        start=today(); end=start+timedelta(days=int(parts[2])-1)
        return await form(bot,u,state,'leave:reason',f'Период: {pretty(start.isoformat())} — {pretty(end.isoformat())}\nУкажи причину.',start=start.isoformat(),end=end.isoformat(),return_to='leave')
    if parts[:2]==['leave','list']: return await leave_list(bot,u,page=int(parts[2]))
    if parts[:2]==['leave','view']: return await leave_detail(bot,u,int(parts[2]))
    if parts[:2]==['leave','endask']: return await screen(bot,u,'Отозвать заявку или досрочно завершить отгул?',[[('Подтвердить',f'leave:end:{parts[2]}')],back(f'leave:view:{parts[2]}')])
    if parts[:2]==['leave','end']:
        r=end_leave(int(parts[2]),u); await refresh_admin_panels(bot); return await leave_home(bot,u,'Отгул завершён / заявка отозвана.' if r else 'Действие уже выполнено или недоступно.')
    if d=='leave:send':
        if await state.get_state()!='leave:confirm': return await leave_home(bot,u,'Черновик устарел.')
        x=await state.get_data(); cid=create_leave(u,x['start'],x['end'],x['reason']); await state.clear()
        if cid: await notice_case(bot,cid)
        return await leave_home(bot,u,f'✅ Заявка №{cid} отправлена.' if cid else 'Период пересекается с другой заявкой или дата уже прошла.')
    if d=='salaryreport': return await screen(bot,u,'Еженедельные отчёты отменены. Отправляй отчёт сразу после контракта.',[[('Сдать контракт','reward')],back('salary')])
    if d in ('idea','referral'):
        k=d; prompts={'idea':'Опиши своё предложение.','referral':'Укажи ник и статик приглашённого участника.'}; return await form(bot,u,state,'case:'+k,prompts[k])
    if d=='salary': return await screen(bot,u,banner('КОНТРАКТЫ И ВОЗНАГРАЖДЕНИЯ')+'\nОтчёт отправляется сразу после выполнения контракта.',[[('➕ Сдать контракт','reward')],[('💸 Мои выплаты','mypays'),('📂 Мои контракты','mycontracts:0')],[('📜 Расценки','section:payroll'),('🤝 Приглашение','referral')],back()])
    if parts[0]=='mycontracts': return await my_contracts(bot,u,int(parts[1]))
    if parts[0]=='mycontract': return await my_contract_detail(bot,u,int(parts[1]),int(parts[2]))
    if d=='mypays' or parts[0]=='mypays':
        page=int(parts[1]) if len(parts)>1 else 0
        total=one('SELECT count(*) n FROM payouts WHERE uid=?',(u,))['n']; page=max(0,min(page,max(0,(total-1)//PAGE_SIZE)))
        rs=allrows('SELECT * FROM payouts WHERE uid=? ORDER BY id DESC LIMIT ? OFFSET ?',(u,PAGE_SIZE,page*PAGE_SIZE)); debt=one("SELECT coalesce(sum(amount),0) s FROM payouts WHERE uid=? AND status='accrued'",(u,))['s']; nav=[]
        if page: nav.append(('◀',f'mypays:{page-1}'))
        if (page+1)*PAGE_SIZE<total: nav.append(('▶',f'mypays:{page+1}'))
        return await screen(bot,u,banner('МОИ ВЫПЛАТЫ')+f'\nОжидает выплаты: {rub(debt)}\nВсего начислений: {total}',[[(f'#{r["id"]} · {rub(r["amount"])} · {STAT.get(r["status"])}',f'mypay:{r["id"]}:{page}')] for r in rs]+[nav,back('salary')])
    if parts[0]=='mypay':
        r=one('SELECT * FROM payouts WHERE uid=? AND id=?',(u,int(parts[1])))
        return await screen(bot,u,banner('ВЫПЛАТА')+f'\n{rub(r["amount"])} · {STAT.get(r["status"])}\n{r["reason"]}\n{r["created"]} UTC' if r else 'Выплата не найдена.',[back(f'mypays:{parts[2]}')])
    if d=='history' or parts[0]=='history':
        page=int(parts[1]) if len(parts)>1 else 0; total=one('SELECT count(*) n FROM cases WHERE uid=?',(u,))['n']; page=max(0,min(page,max(0,(total-1)//PAGE_SIZE))); rs=allrows('SELECT * FROM cases WHERE uid=? ORDER BY id DESC LIMIT ? OFFSET ?',(u,PAGE_SIZE,page*PAGE_SIZE)); nav=[]
        if page: nav.append(('◀',f'history:{page-1}'))
        if (page+1)*PAGE_SIZE<total: nav.append(('▶',f'history:{page+1}'))
        return await screen(bot,u,banner('МОИ ЗАЯВКИ')+f'\nВсего: {total}',[[(f'#{r["id"]} · {KINDS.get(r["kind"])} · {STAT.get(r["status"])}',f'mycase:{r["id"]}:{page}')] for r in rs]+[nav,back('profile')])
    if parts[0]=='mycase':
        cid,page=int(parts[1]),int(parts[2]); r=one('SELECT * FROM cases WHERE uid=? AND id=?',(u,cid))
        if not r: return await screen(bot,u,'Заявка не найдена.',[back(f'history:{page}')])
        if r['kind']=='leave': return await leave_detail(bot,u,cid)
        rows=[[(f'📷 Подтверждение {i+1}',f'myproof:{cid}:{i}:{page}')] for i,_ in enumerate(json.loads(r['photos']))]
        if r['status']=='pending': rows.append([('Отозвать заявку',f'mycancelask:{cid}:{page}')])
        return await screen(bot,u,banner('ЗАЯВКА №'+str(cid))+f'\n{KINDS.get(r["kind"])} · {STAT.get(r["status"])}\n{r["body"]}'+('\nРешение: '+r['decision'] if r['decision'] else ''),rows+[back(f'history:{page}')])
    if parts[0]=='myproof':
        cid,i,page=map(int,parts[1:]); r=one('SELECT photos FROM cases WHERE uid=? AND id=?',(u,cid)); ph=json.loads(r['photos']) if r else []
        return await screen(bot,u,f'Подтверждение заявки #{cid}',[back(f'mycase:{cid}:{page}')],ph[i]['file'] if i<len(ph) else None)
    if parts[0]=='mycancelask': return await screen(bot,u,'Отозвать заявку?',[[('Да, отозвать',f'mycancel:{parts[1]}:{parts[2]}')],back(f'mycase:{parts[1]}:{parts[2]}')])
    if parts[0]=='mycancel':
        cid,page=map(int,parts[1:]); r=cancel_case(u,cid)
        if r:
            if r['kind']=='promotion': await close_promotion_notices(bot,cid)
            await refresh_admin_panels(bot)
        return await screen(bot,u,'Заявка отозвана.' if r else 'Заявка уже обработана.',[back(f'history:{page}')])
    if d=='fines' or parts[0]=='fines':
        page=int(parts[1]) if len(parts)>1 else 0
        expire_warns(); rs=allrows("SELECT * FROM fines WHERE uid=? AND status IN ('active','checking') ORDER BY id",(u,)); w=warnings(u); return await screen(bot,u,f'⚖ Варны и штрафы\nВыговоры: {len(w)}/3\n'+('\n'.join(r['reason'] for r in w) or 'Нет выговоров.')+'\nЗадолженность: '+rub(sum(r['amount'] for r in rs)),[[(f"#{r['id']} · {rub(r['amount'])}",f'fine:{r["id"]}')] for r in rs[page*PAGE_SIZE:(page+1)*PAGE_SIZE]]+[[('◀',f'fines:{page-1}')]]*(page>0)+[[('▶',f'fines:{page+1}')]]*((page+1)*PAGE_SIZE<len(rs))+[[('История','finehist'),('Регламент','section:discipline')],back()])
    if d=='finehist' or parts[0]=='finehist':
        page=int(parts[1]) if len(parts)>1 else 0; total=one('SELECT count(*) n FROM fines WHERE uid=?',(u,))['n']; page=max(0,min(page,max(0,(total-1)//PAGE_SIZE))); rs=allrows('SELECT * FROM fines WHERE uid=? ORDER BY id DESC LIMIT ? OFFSET ?',(u,PAGE_SIZE,page*PAGE_SIZE)); nav=[]
        if page: nav.append(('◀',f'finehist:{page-1}'))
        if (page+1)*PAGE_SIZE<total: nav.append(('▶',f'finehist:{page+1}'))
        return await screen(bot,u,banner('ИСТОРИЯ ШТРАФОВ')+f'\nВсего: {total}',[[(f'#{r["id"]} · {rub(r["amount"])} · {STAT.get(r["status"])}',f'fine:{r["id"]}:hist:{page}')] for r in rs]+[nav,[('История выговоров','mywarns:0')],back('fines')])
    if parts[0]=='mywarns':
        page=int(parts[1]); total=one('SELECT count(*) n FROM warns WHERE uid=?',(u,))['n']; page=max(0,min(page,max(0,(total-1)//PAGE_SIZE))); rs=allrows('SELECT * FROM warns WHERE uid=? ORDER BY id DESC LIMIT ? OFFSET ?',(u,PAGE_SIZE,page*PAGE_SIZE)); nav=[]
        if page: nav.append(('◀',f'mywarns:{page-1}'))
        if (page+1)*PAGE_SIZE<total: nav.append(('▶',f'mywarns:{page+1}'))
        return await screen(bot,u,banner('ИСТОРИЯ ВЫГОВОРОВ')+f'\nВсего: {total}',[[(f'#{r["id"]} · '+('снят' if r['removed'] else 'действует')+' · '+r['reason'][:42],f'mywarn:{r["id"]}:{page}')] for r in rs]+[nav,back('finehist')])
    if parts[0]=='mywarn':
        r=one('SELECT * FROM warns WHERE uid=? AND id=?',(u,int(parts[1])))
        return await screen(bot,u,banner('ВЫГОВОР')+f'\n{r["reason"]}\nВыдан: {r["created"]} UTC'+('\nСнят: '+r['removed']+' UTC\n'+(r['removal_reason'] or '') if r['removed'] else '\nДействует') if r else 'Выговор не найден.',[back(f'mywarns:{parts[2]}')])
    if parts[0]=='fine':
        fid=int(parts[1]); f=one('SELECT * FROM fines WHERE uid=? AND id=?',(u,fid))
        if not f: return await screen(bot,u,'Штраф не найден.',[back('fines')])
        rows=[]
        if f['status']=='active': rows.append([('Подтвердить оплату',f'pay:{fid}')])
        if f['status'] in ('active','checking'): rows.append([('Обжаловать',f'appeal:{fid}'),('Отсрочка',f'delay:{fid}')])
        return await screen(bot,u,banner('ШТРАФ №'+str(fid))+f"\n{rub(f['amount'])}\n{f['reason']}\n{STAT.get(f['status'])}\nСрок (UTC): {f['due']}"+('\nРешение: '+f['close_reason'] if f['close_reason'] else ''),rows+[back(f'finehist:{parts[3]}' if len(parts)>3 else 'fines')])
    if parts[0] in ('pay','appeal','delay'):
        fid=int(parts[1]); f=one("SELECT * FROM fines WHERE id=? AND uid=? AND status IN ('active','checking')",(fid,u))
        if not f: return await screen(bot,u,'Штраф закрыт.',[back('fines')])
        k=parts[0]
        if k=='pay' and f['status']=='active': return await begin_case(bot,u,state,'payment',f'Оплата штрафа #{fid} · {rub(f["amount"])}',ref=fid)
        if k=='appeal' and not one("SELECT 1 FROM fines WHERE id=? AND datetime(created,'+48 hours')>=CURRENT_TIMESTAMP",(fid,)): return await screen(bot,u,'Срок обжалования 48 часов истёк.',[back('fines')])
        if k!='pay': return await form(bot,u,state,'case:'+k,'Укажи причину обращения.',ref=fid)
    if d=='submit':
        if await state.get_state()!='proof' or not p: return await home(bot,u,state)
        x=await state.get_data(); k=x['kind']; photos=x['photos']; rnk=x.get('rank'); ref=x.get('ref')
        if k in CONTRACT_KINDS and (not x.get('targets') or any(not person(t['uid']) for t in x['targets'])):
            await state.clear(); return await screen(bot,u,'Состав контракта изменился. Выбери участников заново.',[[('Сдать контракт','reward')],back('salary')])
        required=proof_requirement(p,x)
        if required and not photos: return await proof_screen(bot,u,state,notice='Пока заявку не отправил: '+required)
        if k in ('appeal','delay') and not one("SELECT 1 FROM fines WHERE uid=? AND id=? AND status IN ('active','checking')",(u,ref)): return await screen(bot,u,'Штраф уже закрыт.',[back('fines')])
        if k=='appeal' and not one("SELECT 1 FROM fines WHERE id=? AND datetime(created,'+48 hours')>=CURRENT_TIMESTAMP",(ref,)): return await screen(bot,u,'Срок обжалования истёк.',[back('fines')])
        if k=='promotion':
            err=await eligible(bot,p)
            if err or p['rank']!=rnk: return await screen(bot,u,err or 'Уровень изменился.',[back('achievements')])
            pending=one("SELECT id FROM cases WHERE uid=? AND kind='promotion' AND status='pending'",(u,))
            if pending:
                await state.clear(); return await screen(bot,u,f'✅ Заявка №{pending["id"]} уже отправлена и ожидает решения.',[[('📂 Мои заявки','history')],back('achievements')])
            if any(one('SELECT 1 FROM used_proof WHERE uid=? AND unique_id=?',(u,a['unique'])) for a in photos):
                return await screen(bot,u,'Один из скриншотов уже использован для повышения. Подай заявку заново и используй другие подтверждения.',[back('achievements')])
            confirmed=contract_count_since_rank(p)
            if confirmed is not None:
                # The count may have changed since the user opened the form.
                x['body']=x['body'].split('\nКонтрактов подтверждено на момент подачи:')[0]+f'\nКонтрактов подтверждено на момент подачи: {confirmed} (включая «Гоп-стоп»).'
            if not photos: x['body']+='\nСкриншоты не приложены. Условия проверяет руководство.'
        try:
            with db:
                if k=='payment':
                    if not db.execute("UPDATE fines SET status='checking' WHERE id=? AND uid=? AND status='active'",(ref,u)).rowcount: return await screen(bot,u,'Штраф уже обрабатывается.',[back()])
                cid=db.execute('INSERT INTO cases(uid,kind,body,photos,rank,ref) VALUES(?,?,?,?,?,?)',(u,k,x['body'],json.dumps(photos),rnk,ref)).lastrowid
                if k in CONTRACT_KINDS:
                    for target in x.get('targets',[]): db.execute('INSERT INTO reward_split VALUES(?,?,?)',(cid,target['uid'],target['amount']))
        except sqlite3.IntegrityError: return await screen(bot,u,'Такая заявка уже на проверке.',[back()])
        await state.clear()
        # Persist and dispatch the notification even if the user's menu update fails.
        try:
            await screen(bot,u,f'✅ Заявка №{cid} отправлена руководству.\nОжидай решения.',[[('📂 История заявок','history')],back(form_back('proof',x))])
        finally:
            await notice_case(bot,cid)
        return
    if d=='admin': return await admin_home(bot,u)
    if parts[0]!='a': return await home(bot,u,state)
    a=parts[1]
    if a=='members': return await admin_members(bot,u)
    if a=='settings': return await admin_settings(bot,u)
    if a=='reports': return await contribution_view(bot,u,7,'all',0)
    if a=='contrib': return await contribution_view(bot,u,int(parts[2]),parts[3],int(parts[4]))
    if a=='conperson': return await contribution_person(bot,u,int(parts[2]),int(parts[3]),parts[4],int(parts[5]))
    if a=='activity': return await control_stats(bot,u,int(parts[2]))
    if a=='profiles': return await control_profiles(bot,u,int(parts[2]))
    if a=='paidlist': return await control_paid(bot,u,int(parts[2]))
    if a=='discipline': return await discipline_home(bot,u)
    if a=='finelist': return await fine_list(bot,u,parts[2],int(parts[3]))
    if a=='finedetail': return await fine_detail(bot,u,int(parts[2]),parts[3],int(parts[4]))
    if a=='fproof':
        fid,i,scope,page=int(parts[2]),int(parts[3]),parts[4],parts[5]; r=one('SELECT photos FROM discipline WHERE fine_id=?',(fid,)); photos=json.loads(r['photos']) if r else []
        if i>=len(photos): return await fine_detail(bot,u,fid,scope,int(page))
        return await screen(bot,u,f'Доказательство штрафа #{fid}',[back(f'a:finedetail:{fid}:{scope}:{page}')],photos[i]['file'])
    if a=='fclose':
        status,fid,scope,page=parts[2],int(parts[3]),parts[4],int(parts[5]); f=one("SELECT * FROM fines WHERE id=? AND status IN ('active','checking')",(fid,))
        if not f: return await fine_list(bot,u,scope,page,'Штраф уже закрыт.')
        return await form(bot,u,state,'a:fclose',('Отмена штрафа' if status=='cancelled' else 'Подтверждение оплаты')+f' #{fid} · {rub(f["amount"])}\nУкажи причину / подтверждение.',fid=fid,status=status,scope=scope,page=page,return_to=f'a:finedetail:{fid}:{scope}:{page}')
    if a=='warnlist': return await warn_list(bot,u,parts[2],int(parts[3]))
    if a=='warndetail':
        wid,scope,page=int(parts[2]),parts[3],parts[4]; r=one('SELECT * FROM warns WHERE id=?',(wid,))
        if not r: return await warn_list(bot,u,scope,int(page))
        rows=[[('Снять выговор',f'a:unwarn:{wid}:{scope}:{page}')]] if not r['removed'] else []
        return await screen(bot,u,banner('ВЫГОВОР №'+str(wid))+f'\n{name(person(r["uid"]))}\n{r["reason"]}\nВыдан: {r["created"]} UTC',rows+[back(f'a:warnlist:{scope}:{page}')])
    if a=='leaves': return await admin_leaves(bot,u)
    if a=='leavelist': return await leave_list(bot,u,parts[2],int(parts[3]),True)
    if a=='leaveview': return await leave_detail(bot,u,int(parts[2]),True)
    if a=='personleaves':
        target=int(parts[2]); rs=leave_rows(target)
        return await screen(bot,u,banner('ОТГУЛЫ УЧАСТНИКА')+'\n'+name(person(target))+'\n'+leave_summary(target),leave_buttons(rs[:PAGE_SIZE],'a:leaveview')+[back(f'a:person:view:{target}')])
    if a=='leavedates': return await form(bot,u,state,'a:leavedates','Укажи точный период: 15.12.2026 — 18.12.2026.',cid=int(parts[2]),return_to=f'a:leaveview:{parts[2]}')
    if a=='leaveendask': return await screen(bot,u,'Отозвать заявку или досрочно завершить отгул?',[[('Подтвердить',f'a:leaveend:{parts[2]}')],back(f'a:leaveview:{parts[2]}')])
    if a=='leaveend':
        r=end_leave(int(parts[2]),u,True)
        if r: await notify(bot,r['uid'],f'Отгул №{r["id"]} завершён / отозван руководством.'); await refresh_admin_panels(bot)
        return await admin_leaves(bot,u)
    if a=='payouts':
        page=int(parts[2]); rs=allrows("SELECT * FROM payouts WHERE status='accrued' ORDER BY id LIMIT ? OFFSET ?",(PAGE_SIZE,page*PAGE_SIZE)); total=one("SELECT count(*) n,coalesce(sum(amount),0) s FROM payouts WHERE status='accrued'")
        rows=[[(f'#{r["id"]} · {name(person(r["uid"]))} · {rub(r["amount"])}',f'a:pdetail:{r["id"]}')] for r in rs]; nav=[]
        if page: nav.append(('◀',f'a:payouts:{page-1}'))
        if (page+1)*PAGE_SIZE<total['n']: nav.append(('▶',f'a:payouts:{page+1}'))
        return await screen(bot,u,banner('ВЫПЛАТЫ')+f'\nК выплате: {rub(total["s"])} · {total["n"]} начислений',[[('➕ Начислить','a:list:payout:0')],[('✅ История выплат','a:paidlist:0')]]+rows+[nav,back('admin')])
    if a=='pdetail':
        r=one('SELECT * FROM payouts WHERE id=?',(int(parts[2]),))
        if not r: return await screen(bot,u,'Выплата не найдена.',[back('a:payouts:0')])
        rows=[[('✅ Подтвердить выплату',f'a:paid:{r["id"]}')]] if r['status']=='accrued' else []
        return await screen(bot,u,banner('ВЫПЛАТА')+f'\n{name(person(r["uid"]))}\n{rub(r["amount"])} · {STAT.get(r["status"])}\n{r["reason"]}'+('\nВыплачено: '+str(r['paid'])+' UTC' if r['paid'] else ''),rows+[back('a:paidlist:0' if r['status']=='paid' else 'a:payouts:0')])
    if a=='list':
        if parts[2]=='role' and u!=owner(): return
        return await list_people(bot,u,parts[2],int(parts[3]))
    if a=='search': return await form(bot,u,state,'a:search','Введи игровой ник, статик или tg:Telegram ID.',mode=parts[2],return_to=f'a:list:{parts[2]}:0')
    if a=='person':
        if parts[2]=='contrib': return await admin_person(bot,u,state,'contrib',int(parts[3]),return_to='a:conperson:'+':'.join(parts[3:]))
        return await admin_person(bot,u,state,parts[2],int(parts[3]))
    if a=='roles': return await screen(bot,u,'🔑 Доступ к админке\nОснователи защищены.\nДополнительные админы: '+(', '.join(str(r['uid']) for r in allrows('SELECT * FROM admins')) or 'нет'),[[('Выбрать участника','a:list:role:0'),('По Telegram ID','a:roleid')],back('admin')])
    if a=='roleid': return await form(bot,u,state,'a:roleid','Введи Telegram ID участника.')
    if a in ('grant','revoke'):
        target=int(parts[2]);
        if founder(target) or not person(target): return await screen(bot,u,'Доступ основателей защищён, получатель должен быть зарегистрирован.',[back('a:roles')])
        write('INSERT OR IGNORE INTO admins VALUES(?)' if a=='grant' else 'DELETE FROM admins WHERE uid=?',(target,)); audit(u,f'{a} {target}'); await notify(bot,target,'Админ-доступ выдан.' if a=='grant' else 'Админ-доступ отозван.'); return await screen(bot,u,'Права обновлены.',[back('a:roles')])
    if a=='level':
        target=int(parts[2]);
        if founder(target): return await screen(bot,u,'Уровень основателя закреплён.',[back('admin')])
        return await form(bot,u,state,'a:level','Введи уровень 1–9. Для 8–9 необходимо решение голосования.',target=target,return_to=f'a:person:view:{target}')
    if a=='pos':
        target=int(parts[2]); p2=person(target)
        if not p2: return await screen(bot,u,'Участник не найден.',[back('admin')])
        assigned=set(assigned_positions(target)); return await screen(bot,u,banner('ДОЛЖНОСТИ')+'\n'+name(p2)+'\nТекущие: '+', '.join(assigned_positions(target))+'\n\nНажми для назначения или снятия должности. Если нет назначений, участник — Соколенок. Уровень семьи не меняется.',[[(('✅ ' if t in assigned else '')+t,f'a:togglepos:{target}:{i}')] for i,t in enumerate(POSITIONS) if t not in ('Бог','Отец','Соколенок')]+[back(f'a:person:view:{target}')])
    if a=='togglepos':
        target=int(parts[2]); title=POSITIONS[int(parts[3])];
        if title in ('Бог','Отец','Соколенок') or not person(target): return
        if one('SELECT 1 FROM positions WHERE uid=? AND title=?',(target,title)): write('DELETE FROM positions WHERE uid=? AND title=?',(target,title)); msg='Снята должность: '
        else: write('INSERT INTO positions VALUES(?,?,?)',(target,title,now())); msg='Назначена должность: '
        audit(u,msg+title+f' {target}'); await notify(bot,target,banner('НАЗНАЧЕНИЕ')+'\n'+msg+title+'\nТекущие должности: '+', '.join(assigned_positions(target))); return await screen(bot,u,msg+title+'\nТекущие должности: '+', '.join(assigned_positions(target)),[back(f'a:pos:{target}')])
    if a=='queue':
        rows=[]
        for k,t in [('join','Вступление'),*KINDS.items()]:
            n=one('SELECT count(*) n FROM applications')['n'] if k=='join' else one("SELECT count(*) n FROM cases WHERE kind=? AND status='pending'",(k,))['n']
            if n: rows.append([(f'{t} ({n})',f'a:qcat:{k}:0')])
        return await screen(bot,u,banner('ЗАЯВКИ')+f'\nНа проверке: {queue_count()}'+('\nПока нет заявок.' if not rows else ''),rows+[[('🔄 Обновить','a:queue:0')],back('admin')])
    if a=='qcat':
        k=parts[2]; page=max(0,int(parts[3])); nav=[]
        if k=='join':
            rs=allrows("SELECT * FROM applications ORDER BY (nick='' OR gid=''),uid LIMIT ? OFFSET ?",(PAGE_SIZE+1,page*PAGE_SIZE)); rows=[[(f"Вступление · {r['nick']} #{r['gid']}" if r['nick'] and r['gid'] else f"⏳ ID {r['uid']} (без профиля)",f'a:join:{r["uid"]}:{r["revision"]}')] for r in rs[:PAGE_SIZE]]
        else:
            rs=allrows("SELECT * FROM cases WHERE kind=? AND status='pending' ORDER BY id LIMIT ? OFFSET ?",(k,PAGE_SIZE+1,page*PAGE_SIZE)); rows=[[(f"#{r['id']} · {name(person(r['uid']))}",f'a:case:{r["id"]}')] for r in rs[:PAGE_SIZE]]
        if page: nav.append(('◀',f'a:qcat:{k}:{page-1}'))
        if len(rs)>PAGE_SIZE: nav.append(('▶',f'a:qcat:{k}:{page+1}'))
        return await screen(bot,u,banner('ВСТУПЛЕНИЕ' if k=='join' else KINDS.get(k,k).upper())+('\nНет заявок.' if not rows else ''),rows+[nav,[('🔄 Обновить',f'a:qcat:{k}:{page}')],back('a:queue:0')])
    if a=='case': return await case_view(bot,u,int(parts[2]))
    if a=='proof':
        cid=int(parts[2]); r=one('SELECT * FROM cases WHERE id=?',(cid,)); ph=json.loads(r['photos'])[int(parts[3])]; return await screen(bot,u,f'Подтверждение заявки #{cid}',[back(f'a:case:{cid}')],ph['file'])
    if a in ('yes','no'):
        cid=int(parts[2]);
        if a=='no': return await form(bot,u,state,'a:reject','Укажи причину отказа.',cid=cid)
        result=await decision(bot,u,cid,True); r=one('SELECT * FROM cases WHERE id=?',(cid,)); return await screen(bot,u,result,[back(f'a:case:{cid}' if r and r['status']=='pending' else f'a:qcat:{r["kind"]}:0' if r else 'a:queue:0')])
    if a=='join':
        target=int(parts[2]); r=one('SELECT * FROM applications WHERE uid=? AND revision=?',(target,parts[3]));
        if not r: return await screen(bot,u,'Заявка уже обработана.',[back('a:queue:0')])
        if not r['nick'] or not r['gid']: return await screen(bot,u,f'⏳ Вступление · Telegram ID {target}\nИгрок ещё не заполнил профиль. После регистрации заявка обновится автоматически.',[[('🔄 Обновить',f'a:join:{target}:{r["revision"]}')],[('Отклонить',f'a:joinno:{target}:{r["revision"]}')],back('a:qcat:join:0')])
        return await screen(bot,u,f"Вступление: {r['nick']} · #{r['gid']}\nЧат приёма: {group()}",[[('Принять',f'a:joinyes:{target}:{r["revision"]}'),('Отклонить',f'a:joinno:{target}:{r["revision"]}')],back('a:queue:0')])
    if a=='joininvite':
        target=int(parts[2]); r=one('SELECT * FROM applications WHERE uid=? AND revision=?',(target,parts[3]))
        if not r or not r['nick'] or not r['gid']:
            return await screen(bot,u,'Анкета не найдена или не заполнена.',[back('a:queue:0')])
        text,ok=await fresh_join_instructions(bot,target)
        sent=await notify(bot,target,banner('ВСТУПЛЕНИЕ')+'\n'+text) if ok else None
        result='✅ Игроку отправлена инструкция. Дождись его заявки в Telegram и повтори приём.' if sent else 'Не удалось отправить приглашение. Попроси игрока открыть /joinlink в боте.'
        return await screen(bot,u,result,[[('🔄 Повторить приём',f'a:joinyes:{target}:{r["revision"]}')],back('a:queue:0')])
    if a in ('joinyes','joinno'):
        target=int(parts[2]);
        async with lock:
            r=one('SELECT * FROM applications WHERE uid=? AND revision=?',(target,parts[3]))
            if not r: return await screen(bot,u,'Уже обработано.',[back('a:queue:0')])
            if a=='joinyes':
                if not r['nick'] or not r['gid']: return await screen(bot,u,'Игроку необходимо заполнить профиль.',[back('a:qcat:join:0')])
                if by_static(r['gid']) and by_static(r['gid'])['uid']!=target: return await screen(bot,u,'Статик занят.',[back('a:queue:0')])
                existing=person(target)
                if existing and existing['gid']!=r['gid']:
                    return await screen(bot,u,'У этого участника другой статик в базе. Проверь профиль.',[back('a:queue:0')])
                err=await ensure_joined(bot,target)
                if err:
                    missing='hide_requester_missing' in err.lower() or 'request not found' in err.lower() or 'no join request' in err.lower()
                    hint='\nУ игрока нет активной заявки в Telegram. Отправь новую ссылку и дождись, пока он подаст заявку.' if missing else ''
                    return await screen(bot,u,err+hint+'\nАнкета сохранена. Новый профиль не создан; прежние данные сохранены.',[[('🔗 Отправить новую ссылку',f'a:joininvite:{target}:{r["revision"]}')],[('🔄 Повторить приём',f'a:joinyes:{target}:{r["revision"]}')],back('a:queue:0')])
                level=10 if target==owner() else 11 if target==partner() else 1
                with db:
                    db.execute('INSERT OR IGNORE INTO people(uid,gid,nick,rank,rank_since) VALUES(?,?,?,?,?)',(target,r['gid'],r['nick'],level,now()))
                    db.execute("UPDATE people SET nick=? WHERE uid=? AND nick=''",(r['nick'],target))
                    if founder(target): db.execute('INSERT OR IGNORE INTO positions VALUES(?,?,?)',(target,'Отец' if target==owner() else 'Бог',now()))
                    db.execute('DELETE FROM applications WHERE uid=? AND revision=?',(target,r['revision']))
                audit(u,f'{a} {target}')
                err=await tag(bot,target,r['gid'])
                await notify(bot,target,'🦅 Твоя заявка принята! Добро пожаловать в SOKOLENOK. Открой /start.')
                result='✅ Игрок принят в чат и зарегистрирован.'
                if err: result+='\n⚠ Статик не установлен: '+err+'\nПовтори через «Обновить статики».'
            else:
                if not group(): return await screen(bot,u,'Группа не настроена.',[back('a:queue:0')])
                if not await in_group(bot,target):
                    try: await bot.decline_chat_join_request(chat_id=group(),user_id=target)
                    except TelegramAPIError as e:
                        # No pending Telegram request is a valid state for an application sent in private first.
                        if not any(t in str(e).lower() for t in ('hide_requester_missing','request not found','no join request','user_already_participant')):
                            return await screen(bot,u,'Не удалось отклонить заявку в Telegram: '+details(e)[:500],[back('a:queue:0')])
                write('DELETE FROM applications WHERE uid=? AND revision=?',(target,r['revision'])); audit(u,f'{a} {target}')
                await notify(bot,target,'Заявка отклонена.'); result='Заявка отклонена.'
        await refresh_admin_panels(bot)
        return await screen(bot,u,result,[back('a:queue:0')])
    if a=='off':
        target=int(parts[2]); i=int(parts[3]); t,amount,w=OFFENSES[i];
        if amount<0: return await form(bot,u,state,'a:offamount',f'{t}\nВведи сумму '+('до 100 000 ₽' if amount==-100000 else 'фактического ущерба'),target=target,off=i,return_to=f'a:person:fine:{target}')
        return await form(bot,u,state,'a:offreason',f'{t} · {rub(amount)}\nУточни обстоятельства нарушения.',target=target,off=i,amount=amount,return_to=f'a:person:fine:{target}')
    if a=='warns':
        return await warn_list(bot,u,parts[2])
    if a=='unwarn':
        scope=parts[3] if len(parts)>3 else 'all'; page=int(parts[4]) if len(parts)>4 else 0
        return await form(bot,u,state,'a:unwarn','Причина досрочного снятия выговора:',wid=int(parts[2]),scope=scope,page=page,return_to=f'a:warnlist:{scope}:{page}')
    if a=='fines':
        return await fine_list(bot,u,parts[2])
    if a=='waive': return await fine_detail(bot,u,int(parts[2]))
    if a=='pays':
        target=int(parts[2]); rs=allrows("SELECT * FROM payouts WHERE uid=? AND status='accrued'",(target,)); return await screen(bot,u,'Начисления. Открой запись для проверки и подтверждения.',[[(f"#{r['id']} {rub(r['amount'])}",f'a:pdetail:{r["id"]}')] for r in rs[:30]]+[back(f'a:person:view:{target}')])
    if a=='paid':
        pid=int(parts[2]); r=one("SELECT * FROM payouts WHERE id=? AND status='accrued'",(pid,));
        if r and write("UPDATE payouts SET status='paid',paid=CURRENT_TIMESTAMP WHERE id=? AND status='accrued'",(pid,)).rowcount: await notify(bot,r['uid'],f'Выплата #{pid} отмечена как выплаченная: {rub(r["amount"])}'); audit(u,f'Выплата {pid}')
        return await screen(bot,u,'Выплата отмечена.',[back('a:payouts:0')])
    if a=='news': return await form(bot,u,state,'a:news','Отправь текст объявления или фото с подписью.')
    if a=='info': return await screen(bot,u,'Редактирование разделов',[[(t,'a:section:'+k)] for k,(t,_) in SECTIONS.items()]+[back('admin')])
    if a=='section': return await screen(bot,u,'Выбери главу',[[(t,'a:edit:'+k)] for k,(t,_) in SECTIONS[parts[2]][1].items()]+[back('a:info')])
    if a=='edit': return await form(bot,u,state,'a:edit','Отправь новый текст или фото с подписью (до 1000 символов для фото).',key=parts[2])
    if a=='tag':
        target=int(parts[2]); p2=person(target); return await screen(bot,u,(await tag(bot,target,p2['gid']) or 'Статик обновлён.') if p2 else 'Нет участника.',[back('admin')])
    if a=='tags':
        errs=[]; n=0
        for p2 in allrows('SELECT * FROM people'):
            err=await tag(bot,p2['uid'],p2['gid']); n+=not bool(err)
            if err: errs.append(name(p2)+': '+err)
            await asyncio.sleep(.05)
        return await screen(bot,u,f'Обновлено: {n}\n'+'\n'.join(errs),[back('admin')])
    if a=='roster': return await roster_saved(bot,u,state)
    if a=='rosternew': return await form(bot,u,state,'a:roster','Вставь новый полный список игровых статиков из планшета.',return_to='a:roster')
    if a=='rosterrefresh':
        saved=roster_snapshot(bot,u)
        if saved: return await roster(bot,u,saved['ids'])
        return await roster_saved(bot,u,state)
    if a=='kickask':
        from_roster=parts[3:]==['roster']
        suffix=':roster' if from_roster else ''
        return await screen(bot,u,'Исключить участника из семьи и чата?',[[('Да, исключить',f'a:kick:{parts[2]}'+suffix)],back(f'a:person:roster:{parts[2]}' if from_roster else 'admin')])
    if a=='kick':
        target=int(parts[2]); dest='a:roster' if parts[3:]==['roster'] else 'admin'
        if not person(target): return await screen(bot,u,'Участник уже исключён или не зарегистрирован.',[back(dest)])
        if admin(target): return await screen(bot,u,'Сначала отзови админ-доступ; основатели защищены.',[back(dest)])
        if group():
            m=await bot.get_chat_member(group(),target)
            if m.status in ('creator','administrator'): return await screen(bot,u,'Сначала сними права в Telegram.',[back(dest)])
            if m.status in ('member','restricted'): await bot.ban_chat_member(group(),target); await bot.unban_chat_member(group(),target,only_if_banned=True)
        with db:
            db.execute("UPDATE cases SET status='cancelled' WHERE uid=? AND status='pending'",(target,)); db.execute('DELETE FROM positions WHERE uid=?',(target,))
            db.execute("UPDATE leave_periods SET ended_at=CURRENT_TIMESTAMP,ended_by=? WHERE ended_at IS NULL AND (end_date IS NULL OR end_date>=?) AND cid IN (SELECT id FROM cases WHERE uid=? AND kind='leave' AND status='approved')",(u,today().isoformat(),target))
        remove(target); audit(u,f'Исключён {target}');
        if dest=='a:roster':
            saved=roster_snapshot(bot,u)
            if saved: return await roster(bot,u,saved['ids'])
        return await screen(bot,u,'Участник исключён.',[back(dest)])
    if a=='offconfirm':
        if await state.get_state()!='a:offconfirm': return await screen(bot,u,'Подтверждение устарело.',[back('admin')])
        x=await state.get_data(); target=x['target']; amount=x['amount']; w=x['w']; reason=x['reason']
        if not person(target): return await screen(bot,u,'Участник не найден.',[back('admin')])
        with db:
            fid=db.execute("INSERT INTO fines(uid,amount,reason,issuer,due) VALUES(?,?,?,?,datetime('now','+3 days'))",(target,amount,reason,u)).lastrowid if amount else None
            wid=db.execute('INSERT INTO warns(uid,issuer,reason,serious) VALUES(?,?,?,1)',(target,u,reason)).lastrowid if w else None
            db.execute('INSERT INTO discipline(uid,issuer,reason,photos,fine_id,warn_id) VALUES(?,?,?,?,?,?)',(target,u,reason,json.dumps(x['photos']),fid,wid))
        audit(u,f'Наказание {target}: {reason}'); await state.clear()
        await notify(bot,target,banner('ДИСЦИПЛИНАРНОЕ РЕШЕНИЕ')+f'\n⚠️ Причина: {reason}\n💰 Штраф: {rub(amount)}\n⚖️ Выговоры: {len(warnings(target))}/3'+('\nСрок оплаты: 3 дня.' if amount else ''))
        if w and len(warnings(target))>=3:
            for a_uid in {owner(),partner()}-{0}: await notify(bot,a_uid,f'⚠ {name(person(target))}: {len(warnings(target))}/3 выговоров. Требуется разбор.')
        return await screen(bot,u,'✅ Наказание записано.',[[('Открыть штраф',f'a:finedetail:{fid}:all:0')]]+[back('a:discipline')] if fid else [back('a:discipline')])
    if a=='broadcast':
        if await state.get_state()!='a:preview': return await screen(bot,u,'Черновик потерян. Создай объявление заново.',[back('admin')])
        x=await state.get_data(); await state.clear(); write('INSERT INTO news(body,photo,author) VALUES(?,?,?)',(x['body'],x['photo'],u)); n=0; total=0
        for p2 in allrows('SELECT uid FROM people'):
            total+=1; n+=bool(await notify(bot,p2['uid'],banner('НОВОСТИ СЕМЬИ')+'\n'+x['body'],x['photo'])); await asyncio.sleep(.06)
        audit(u,f'Рассылка {n}/{total}'); return await screen(bot,u,f'Входящие пополнены: {total}. Карточка уведомлений доставлена/обновлена: {n}/{total}.',[back('admin')])
    return await admin_home(bot,u)

@router.message(F.chat.type=='private',Command('admin','roster','import'))
async def legacy(m:Message,state:FSMContext,bot:Bot):
    u=m.from_user.id
    if not admin(u): return
    await state.clear(); cmd=m.text.split()[0].split('@')[0]
    if cmd=='/admin': await admin_home(bot,u)
    elif cmd=='/roster':
        if len(m.text.split())>1: await roster(bot,u,' '.join(m.text.split()[1:]))
        else: await roster_saved(bot,u,state)
    elif group():
        n=0
        for a in await bot.get_chat_administrators(group()):
            mat=re.fullmatch(r'#?([0-9]{1,14})',(getattr(a,'custom_title',None) or '').strip())
            if mat and not a.user.is_bot: n+=write('INSERT OR IGNORE INTO people(uid,gid,rank_since) VALUES(?,?,?)',(a.user.id,mat[1],now())).rowcount
        await screen(bot,u,f'Импортировано: {n}',[back('admin')])
    await drop(bot,u,m.message_id)

# SOKOLENOK_ROSTER_V2
# Telegram does not expose a complete member enumeration to bots.
def roster_observed_init():
    write('CREATE TABLE IF NOT EXISTS roster_observed(chat INTEGER, uid INTEGER, label TEXT, PRIMARY KEY(chat,uid))')
    write('CREATE TABLE IF NOT EXISTS roster_departed(chat INTEGER, uid INTEGER, gid TEXT, label TEXT, PRIMARY KEY(chat,uid))')

def roster_observe(chat, user):
    if user.is_bot: return
    roster_observed_init()
    label=' '.join(filter(None,[user.first_name,user.last_name]))
    if user.username: label+=' (@'+user.username+')'
    write('INSERT OR REPLACE INTO roster_observed VALUES(?,?,?)',(chat,user.id,label[:120]))

def roster_forget(chat,uid):
    roster_observed_init()
    write('DELETE FROM roster_observed WHERE chat=? AND uid=?',(chat,uid))

def roster_absent(member):
    return member.status in ('left','kicked') or (member.status=='restricted' and not member.is_member)

async def roster_group_ready(bot,chat):
    if not chat: return False
    try:
        return (await bot.get_chat_member(chat,bot.id)).status in ('creator','administrator')
    except TelegramAPIError as e:
        log.info('Сверка: %s',details(e)); return False

async def roster_remove_confirmed(bot,chat,uid):
    # Re-check immediately before destructive changes; failures are not departures.
    async with lock:
        if chat!=group() or not person(uid) or founder(uid): return False
        roster_observed_init()
        try:
            member=await bot.get_chat_member(chat,uid)
        except TelegramAPIError as e:
            log.info('Удаление %s отложено: %s',uid,details(e)); return False
        if not roster_absent(member): return False
        p=person(uid)
        if not p: return False
        with db:
            db.execute('INSERT OR REPLACE INTO roster_departed VALUES(?,?,?,?)',(chat,uid,str(p['gid']),name(p)))
            db.execute("UPDATE cases SET status='cancelled' WHERE uid=? AND status='pending'",(uid,))
            db.execute('DELETE FROM positions WHERE uid=?',(uid,))
            db.execute('DELETE FROM grants WHERE uid=?',(uid,))
            db.execute("UPDATE leave_periods SET ended_at=CURRENT_TIMESTAMP,ended_by=? WHERE ended_at IS NULL AND (end_date IS NULL OR end_date>=?) AND cid IN (SELECT id FROM cases WHERE uid=? AND kind='leave' AND status='approved')",(bot.id,today().isoformat(),uid))
            db.execute("UPDATE warns SET removed=CURRENT_TIMESTAMP,removed_by=?,removal_reason='Выход из Telegram' WHERE uid=? AND removed IS NULL",(bot.id,uid))
            # Keep payment/history records, not an active profile or active penalties.
            db.execute("UPDATE reviews SET status='cancelled' WHERE uid=? AND status='pending'",(uid,))
            db.execute("UPDATE fines SET status='cancelled',closed_at=CURRENT_TIMESTAMP,closed_by=?,close_reason='Выход из Telegram' WHERE uid=? AND status IN ('active','checking')",(bot.id,uid))
            for table in ('applications','admins','people','nick_notices'):
                db.execute('DELETE FROM '+table+' WHERE uid=?',(uid,))
            db.execute('UPDATE inbox SET read_at=CURRENT_TIMESTAMP WHERE uid=? AND read_at IS NULL',(uid,))
            roster_observed_init_inline = 'CREATE TABLE IF NOT EXISTS roster_observed(chat INTEGER, uid INTEGER, label TEXT, PRIMARY KEY(chat,uid))'
            db.execute(roster_observed_init_inline)
            db.execute('DELETE FROM roster_observed WHERE chat=? AND uid=?',(chat,uid))
            db.execute('INSERT INTO auditlog(actor,action) VALUES(?,?)',(bot.id,'Автоудаление из состава Telegram: '+str(uid)))
        # Invalidate old keyboards without sending any new messages.
        key=(bot.id,uid)
        admin_panels.discard(key); home_panels.discard(key)
        old=one('SELECT mid FROM menus WHERE bot=? AND uid=?',(bot.id,uid))
        if old:
            try: await bot.edit_message_reply_markup(chat_id=uid,message_id=old['mid'],reply_markup=None)
            except TelegramAPIError: pass
    return True

async def roster_cleanup(bot):
    chat=group()
    if not await roster_group_ready(bot,chat): return
    changed=False
    for p in allrows('SELECT uid FROM people'):
        uid=p['uid']
        try:
            m=await bot.get_chat_member(chat,uid)
            if roster_absent(m): changed=await roster_remove_confirmed(bot,chat,uid) or changed
        except TelegramRetryAfter as e:
            log.info('Автосверка отложена: %s',details(e)); break
        except TelegramAPIError as e:
            log.info('Автосверка %s: %s',uid,details(e))
        await asyncio.sleep(.08)
    if changed: await refresh_admin_panels(bot)


# SOKOLENOK_ROSTER_NAV_331
# Cache each administrator's last full tablet list and report independently.
def roster_snapshot(bot,u):
    write('CREATE TABLE IF NOT EXISTS roster_sessions(bot INTEGER, chat INTEGER, uid INTEGER, ids TEXT NOT NULL, report TEXT NOT NULL, buttons TEXT NOT NULL, PRIMARY KEY(bot,chat,uid))')
    return one('SELECT * FROM roster_sessions WHERE bot=? AND chat=? AND uid=?',(bot.id,group(),u))

def roster_save(bot,u,ids,report,rows):
    roster_snapshot(bot,u)
    write('INSERT OR REPLACE INTO roster_sessions VALUES(?,?,?,?,?,?)',(bot.id,group(),u,ids,report,json.dumps(rows,ensure_ascii=False)))

async def roster_saved(bot,u,state):
    if not admin(u): return
    r=roster_snapshot(bot,u)
    if not r:
        return await form(bot,u,state,'a:roster','Вставь полный список игровых статиков из планшета через пробел или с новой строки.')
    rows=json.loads(r['buttons'])
    return await screen(bot,u,r['report'],rows)

async def roster(bot,u,text):
    if not admin(u): return
    ids=text.split()
    if not ids or not all(re.fullmatch(r'#?[0-9]{1,14}',x) for x in ids):
        return await screen(bot,u,'Вставь полный список статиков из планшета через пробел или с новой строки.',[[('Ввести список','a:rosternew')],back('a:roster')])
    chat=group()
    if not await roster_group_ready(bot,chat):
        return await screen(bot,u,'Для точной сверки бот должен быть администратором семейной группы.',[back('a:roster')])
    cur={x.lstrip('#') for x in ids}
    roster_observed_init()
    rs=allrows('SELECT * FROM people')
    known={p['uid']:p for p in rs}
    candidates={r['uid']:r['label'] for r in allrows('SELECT uid,label FROM roster_observed WHERE chat=?',(chat,))}
    # Pending registrations and chat admins may reveal otherwise unknown Telegram users.
    for r in allrows('SELECT uid FROM applications'): candidates.setdefault(r['uid'],str(r['uid']))
    try:
        for a in await bot.get_chat_administrators(chat):
            if not a.user.is_bot: candidates.setdefault(a.user.id,a.user.full_name)
    except TelegramAPIError: pass
    former={r['uid']:r for r in allrows('SELECT * FROM roster_departed WHERE chat=?',(chat,)) if r['uid'] not in known}
    for uid,r in former.items(): candidates.setdefault(uid,r['label'])
    for uid,p in known.items(): candidates[uid]=name(p)
    inside=set(); outside={}; unknown={}; extra=[]; no_binding=[]; checked_users=0; changed=False
    for uid,label in candidates.items():
        p=known.get(uid); gid=str(p['gid']) if p and p['gid'] else None
        former_gid=former[uid]['gid'] if uid in former else None
        try:
            m=await bot.get_chat_member(chat,uid)
            if m.user.is_bot: continue
            if is_member(m):
                checked_users+=1; roster_observe(chat,m.user)
                if gid:
                    inside.add(gid)
                    if gid not in cur: extra.append(p)
                else: no_binding.append(m.user.full_name+' · TG '+str(uid))
            elif roster_absent(m):
                if p:
                    removed=await roster_remove_confirmed(bot,chat,uid)
                    changed=removed or changed
                    if gid:
                        if removed or not person(uid) or founder(uid): outside[gid]=name(p)
                        else: unknown[gid]=label
                else:
                    roster_forget(chat,uid)
                    if former_gid: outside[former_gid]=label
            elif gid or former_gid: unknown[gid or former_gid]=label
        except TelegramAPIError as e:
            if gid or former_gid: unknown[gid or former_gid]=label
            log.info('Сверка %s: %s',uid,details(e))
        await asyncio.sleep(.08)
    if changed: await refresh_admin_panels(bot)
    # Unlinked game IDs cannot be proven absent: keep them distinct from known departures.
    absent=sorted((cur & set(outside))-inside,key=int)
    unlinked=sorted(cur-inside-set(outside)-set(unknown),key=int)
    groups=[('🔴 Есть в игре, но нет в группе',[outside[g] for g in absent]),
            ('❓ Игровые статики без подтверждённой привязки',['#'+g for g in unlinked]),
            ('🟠 Есть в группе, но нет в игре',[name(p) for p in extra]),
            ('⚠ Не удалось проверить Telegram',[unknown[g] for g in sorted(set(unknown)&cur-inside,key=int)]),
            ('👤 В Telegram без привязки',no_binding)]
    report=banner('СВЕРКА СОСТАВА')+f'\nВ игре: {len(cur)} · В игре и Telegram: {len(cur & inside)}'
    try:
        total=await bot.get_chat_member_count(chat)
        report+=f'\nВсего в Telegram: {total} (с ботами) · Проверено людей в группе: {checked_users}'
    except TelegramAPIError: pass
    footer='\n\nСтатики без привязки могут принадлежать людям уже в чате. Telegram не отдаёт боту полный список участников. По списку из игры никого не исключаем.'
    # One screen, compact for the usual family roster. Explicitly flag truncation.
    budget=max(0,3650-len(report)-len(footer))
    for title,items in groups:
        cap=max(0,budget//len(groups)-len(title)-40); lines=[]; used=0
        for item in items:
            line='• '+str(item).replace('\n',' ')[:120]
            if used+len(line)+1>cap: break
            lines.append(line); used+=len(line)+1
        report+=f'\n\n{title}: {len(items)}\n'+('\n'.join(lines) if lines else '— Нет' if not items else '—')
        if len(lines)<len(items): report+=f'\n… ещё {len(items)-len(lines)}'
    rows=[[(name(p),f'a:person:roster:{p["uid"]}')] for p in extra][:35]
    rows += [[('🔄 Обновить сверку','a:rosterrefresh'),('📝 Новый список','a:rosternew')],back('a:members')]
    report=report+footer+'\n\nСверка (UTC): '+now()
    roster_save(bot,u,' '.join(sorted(cur,key=lambda g:(int(g),g))),report,rows)
    await screen(bot,u,report,rows)

# One shared anti-spam limit for the button and /all; no personal DMs to recipients.
family_call_locks = {}
family_call_last = {}
family_call_user_last = {}
FAMILY_CALL_USER_SECONDS = 60
FAMILY_CALL_CHAT_SECONDS = 10

def mention(uid,label):
    return f'<a href="tg://user?id={int(uid)}">{escape(str(label)[:60])}</a>'

async def call_family(bot,u,emergency=False,note='',thread_id=None):
    chat=group()
    if not chat: return 'Семейный чат не настроен.'
    if not await in_group(bot,u): return 'Только для участников семейного чата.'
    async with family_call_locks.setdefault((bot.id,chat),asyncio.Lock()):
        key=(bot.id,chat); userkey=(bot.id,chat,u)
        now_t=time.monotonic()
        wait=max(family_call_last.get(key,-1e9)+FAMILY_CALL_CHAT_SECONDS,
                 family_call_user_last.get(userkey,-1e9)+FAMILY_CALL_USER_SECONDS)-now_t
        if wait>0: return f'Подожди ещё {int(wait)+1} сек. перед повторным вызовом.'
        roster_observed_init()
        candidates={int(r['uid']):name(r) for r in allrows('SELECT * FROM people')}
        for r in allrows('SELECT uid,label FROM roster_observed WHERE chat=?',(chat,)):
            candidates.setdefault(int(r['uid']),r['label'])
        for uid in admins(): candidates.setdefault(int(uid),'Участник')
        candidates.setdefault(u,'Участник')
        try:
            for a in await bot.get_chat_administrators(chat):
                if not a.user.is_bot: candidates.setdefault(a.user.id,a.user.full_name)
        except TelegramAPIError: pass
        sem=asyncio.Semaphore(8)
        async def confirmed(uid,label):
            async with sem:
                try:
                    m=await bot.get_chat_member(chat,uid)
                except TelegramAPIError: return None
                if not is_member(m) or m.user.is_bot: return None
                return uid, label if label and label!='Участник' else m.user.full_name
        members=[m for m in await asyncio.gather(*(confirmed(uid,label) for uid,label in candidates.items())) if m]
        caller=next((label for uid,label in members if uid==u),None)
        if caller is None: return 'Не удалось подтвердить, что ты в семейном чате.'
        others=[mention(uid,label) for uid,label in members if uid!=u]
        if not others: return 'Не найдено других подтверждённых участников.'
        title='🆘 <b>НУЖНА ПОМОЩЬ!</b>' if emergency else '📣 <b>ВНИМАНИЕ, СЕМЬЯ!</b>'
        title+='\nВызвал: '+mention(u,caller)
        if emergency: title+='\nОткликнитесь и свяжитесь с участником.'
        if note.strip(): title+='\n\n'+escape(note.strip()[:250])
        # HTML length and number of mention entities per message remain bounded.
        delivered=0
        for start in range(0,len(others),25):
            chunk=others[start:start+25]
            body=title+'\n\n'+' · '.join(chunk)
            try:
                kwargs={'message_thread_id':thread_id} if thread_id else {}
                await bot.send_message(chat,body,parse_mode='HTML',**kwargs)
                delivered+=len(chunk)
                stamp=time.monotonic()
                family_call_last[key]=family_call_user_last[userkey]=stamp
            except TelegramAPIError as e:
                log.warning('Вызов семьи: %s',details(e))
                break
        if not delivered: return 'Не удалось отправить вызов в чат. Проверь права бота.'
        return f'Вызов отправлен. Отмечено: {delivered}'+(f' из {len(others)}.' if delivered<len(others) else '.')

@router.message(F.chat.type.in_({'group','supergroup'}),Command('all'))
async def all_group(m:Message,bot:Bot):
    if m.chat.id!=group() or not m.from_user or m.from_user.is_bot or m.sender_chat: return
    roster_observe(m.chat.id,m.from_user)
    note=(m.text or '').split(maxsplit=1)
    result=await call_family(bot,m.from_user.id,note=note[1] if len(note)>1 else '',thread_id=m.message_thread_id if m.is_topic_message else None)
    if result.startswith('Вызов отправлен.'):
        await drop(bot,m.chat.id,m.message_id)
    else:
        # Keep anti-spam feedback temporary; do not make members wait inside the handler.
        msg=await safe(bot,m.chat.id,result)
        if msg:
            async def clear_feedback():
                await asyncio.sleep(10)
                await drop(bot,m.chat.id,msg.message_id)
            asyncio.create_task(clear_feedback())

@router.message(F.chat.type.in_({'group','supergroup'}),Command('del','kick'))
async def legacy_group(m:Message,bot:Bot):
    if m.chat.id!=group() or not m.from_user or not admin(m.from_user.id): return
    r=m.reply_to_message
    if not r or not r.from_user or r.sender_chat or r.from_user.is_bot: return
    target=r.from_user.id
    if admin(target): return
    if m.text.split()[0].split('@')[0]=='/del': await r.delete(); await drop(bot,m.chat.id,m.message_id)
    else: await notify(bot,m.from_user.id,f'Запрошено исключение: {name(person(target))}. Открой «Админ-панель → Участники» и подтверди действие в карточке игрока.')

@router.message(F.chat.type.in_({'group','supergroup'}))
async def roster_observe_message(m:Message):
    if m.chat.id==group() and m.from_user and not m.sender_chat:
        roster_observe(m.chat.id,m.from_user)


@router.message(F.chat.type=='private')
async def input_msg(m:Message,state:FSMContext,bot:Bot):
    u=m.from_user.id; step=await state.get_state(); x=await state.get_data(); text=(m.text or m.caption or '').strip(); p=person(u)
    record_activity(bot,u)
    async def msg(t,rows=None):
        current=await state.get_state(); data=await state.get_data(); dest=data.get('_return') or x.get('_return') or form_back(step or '',x)
        await screen(bot,u,t,rows or [back(dest)]); await drop(bot,u,m.message_id)
    if step and step.startswith('a:') and not admin(u): return await home(bot,u,state)
    if step=='a:roleid' and u!=owner(): return await home(bot,u,state)
    if step=='leave:dates' or step=='a:leavedates':
        period=parse_period(text)
        if not period: return await msg('Укажи две действительные даты: 15.12.2026 — 18.12.2026.')
        if step=='a:leavedates':
            cid=x['cid']; ok=set_leave_dates(cid,*period,u)
            if not ok: return await msg('Нельзя изменить даты: отгул закрыт или период пересекается.')
            await state.clear(); await drop(bot,u,m.message_id); r=one('SELECT uid,status FROM cases WHERE id=?',(cid,))
            if r and r['status']=='approved': await notify(bot,r['uid'],f'Даты отгула №{cid} уточнены: {pretty(period[0])} — {pretty(period[1])}.')
            return await leave_detail(bot,u,cid,True)
        if period[0]<today().isoformat(): return await msg('Начало не может быть раньше сегодняшнего дня.')
        await form(bot,u,state,'leave:reason',f'Период: {pretty(period[0])} — {pretty(period[1])}\nУкажи причину.',start=period[0],end=period[1],return_to='leave'); return await drop(bot,u,m.message_id)
    if step=='leave:reason':
        if not text or len(text)>800: return await msg('Укажи причину до 800 символов.')
        await state.set_state('leave:confirm'); await state.update_data(reason=text)
        return await msg(banner('ПРОВЕРЬ ЗАЯВКУ')+f'\n📅 {pretty(x["start"])} — {pretty(x["end"])}\nПричина: {text}',[[('✅ Отправить','leave:send')],back('leave')])
    if step=='leave:confirm': return await msg('Подтверди отправку или вернись назад.',[[('✅ Отправить','leave:send')],back('leave')])
    if step=='a:fclose':
        if not text or len(text)>800: return await msg('Укажи причину до 800 символов.')
        r=close_fine(x['fid'],u,x['status'],text); await state.clear(); await drop(bot,u,m.message_id)
        if r: await notify(bot,r['uid'],f'Штраф #{r["id"]} '+('отменён' if x['status']=='cancelled' else 'оплачен')+f': {text}'); await refresh_admin_panels(bot)
        return await fine_list(bot,u,x['scope'],x['page'],'✅ Штраф закрыт.' if r else 'Штраф уже закрыт.')
    if step in ('nick','regnick'):
        if not re.fullmatch(r'[А-Яа-яЁё]+(?:[ -][А-Яа-яЁё]+)*',text) or not 2<=len(text)<=60: return await msg('Ник должен быть на русском, без подчёркиваний. Например: Иван Иванов.')
        if step=='nick' and p:
            write('UPDATE people SET nick=? WHERE uid=?',(text,u)); write('UPDATE applications SET nick=?,gid=? WHERE uid=?',(text,p['gid'],u)); write('INSERT OR IGNORE INTO nick_notices VALUES(?,?)',(bot.id,u)); await home(bot,u,state); await refresh_admin_panels(bot); return await drop(bot,u,m.message_id)
        await form(bot,u,state,'regstatic','Введи игровой статик (только цифры).',nick=text); return await drop(bot,u,m.message_id)
    if step=='regstatic':
        if not re.fullmatch(r'[0-9]{1,14}',text): return await msg('Статик — только цифры.')
        if by_static(text): return await msg('Этот статик уже привязан. Обратись к руководству.')
        if person(u): return await home(bot,u,state)
        async with lock:
            if person(u): return await home(bot,u,state)
            if by_static(text): return await msg('Этот статик уже привязан. Обратись к руководству.')
            write('INSERT OR REPLACE INTO applications(uid,gid,revision,nick) VALUES(?,?,?,?)',(u,text,secrets.token_hex(4),x['nick']))
        await state.clear(); await notice_join(bot,u); instructions,_=await fresh_join_instructions(bot,u); return await msg('Анкета сохранена и отправлена руководству.\n\n'+instructions,[[('🔄 Получить новую ссылку','joinlink')],back()])
    if step=='proof':
        if not p: return await home(bot,u,state)
        if not m.photo:
            await proof_screen(bot,u,state,notice='Если прикладываешь подтверждение, отправь скриншот как фото (не файлом).')
            return await drop(bot,u,m.message_id)
        photos=x.get('photos',[]); ph=m.photo[-1]
        if len(photos)<10 and not any(a['unique']==ph.file_unique_id for a in photos): photos.append({'file':ph.file_id,'unique':ph.file_unique_id})
        await state.update_data(photos=photos); await proof_screen(bot,u,state); return await drop(bot,u,m.message_id)
    if step=='contract':
        ids=list(dict.fromkeys(text.replace('#','').split()))
        if not p or not ids or any(not by_static(i) for i in ids):
            await drop(bot,u,m.message_id); return await contract_picker(bot,u,state,notice='Не нашёл один из статиков. Выбери участников кнопками или введи корректные статики.')
        chosen=list(dict.fromkeys([u]+[by_static(i)['uid'] for i in ids]))
        if len(chosen)>30:
            await drop(bot,u,m.message_id); return await contract_picker(bot,u,state,notice='Максимум 30 участников.')
        await drop(bot,u,m.message_id); return await contract_finish(bot,u,state,chosen)
    if step and step.startswith('case:'):
        if not p or not text or len(text)>1800: return await msg('Нужен текст до 1800 символов.')
        k=step.split(':')[1]; photos=[{'file':m.photo[-1].file_id,'unique':m.photo[-1].file_unique_id}] if m.photo else []
        await begin_case(bot,u,state,k,text,ref=x.get('ref'),photos=photos); return await drop(bot,u,m.message_id)
    if step=='a:search' or step=='a:roleid':
        val=text.removeprefix('tg:').removeprefix('#');
        if not val.isdigit():
            if step=='a:roleid' or text.startswith('tg:') or not text: return await msg('Введи корректный ID.')
            matches=[p2 for p2 in allrows('SELECT * FROM people ORDER BY nick,gid') if text.casefold() in p2['nick'].casefold()]
            if not matches: return await msg('Участник не найден. Попробуй другое имя или статик.')
            await state.clear(); await drop(bot,u,m.message_id)
            if len(matches)==1: return await admin_person(bot,u,state,x['mode'],matches[0]['uid'])
            return await screen(bot,u,f'Найдено: {len(matches)}. '+('Показаны первые 30. Уточни имя при необходимости.' if len(matches)>30 else ''),[[(name(p2),f'a:person:{x["mode"]}:{p2["uid"]}')] for p2 in matches[:30]]+[[('Новый поиск',f'a:search:{x["mode"]}')],back(f'a:list:{x["mode"]}:0')])
        if len(val)>18: return await msg('Введи корректный ID.')
        mode=x.get('mode','role'); p2=person(int(val)) if step=='a:roleid' or text.startswith('tg:') else by_static(val)
        if not p2: return await msg('Участник не найден.')
        await state.clear(); await admin_person(bot,u,state,mode,p2['uid']); return await drop(bot,u,m.message_id)
    if step=='a:level':
        target=x['target'];
        if founder(target) or not person(target) or not text.isdigit() or not 1<=int(text)<=9: return await msg('Допустим уровень 1–9 для обычного участника.')
        set_level(target,int(text)); audit(u,f'Уровень {target}: {text}'); await notify(bot,target,f'Твой уровень изменён на {text}/11.'); await state.clear(); await drop(bot,u,m.message_id); return await admin_person(bot,u,state,'view',target)
    if step=='a:offamount':
        val=text.replace(' ',''); lim=100000 if OFFENSES[x['off']][1]==-100000 else 1000000000
        if not val.isdigit() or not 0<int(val)<=lim: return await msg('Укажи допустимую сумму целым числом.')
        await form(bot,u,state,'a:offreason','Укажи обстоятельства нарушения.',**x,amount=int(val)); return await drop(bot,u,m.message_id)
    if step=='a:offreason':
        if not text or len(text)>800: return await msg('Укажи причину до 800 символов. Можно приложить фото с подписью.')
        target=x['target']; t,_,w=OFFENSES[x['off']]; amount=x['amount']; reason=t+' — '+text
        if not person(target): return await msg('Участник не найден.')
        photos=[{'file':m.photo[-1].file_id,'unique':m.photo[-1].file_unique_id}] if m.photo else []
        await state.set_state('a:offconfirm'); await state.update_data(reason=reason,photos=photos,w=w)
        return await msg(f'{name(person(target))}\n{reason}\nШтраф: {rub(amount)}\nВыговор: +{w}',[[('Подтвердить','a:offconfirm')],back('admin')])
    if step=='a:unwarn':
        if not text: return await msg('Укажи причину.')
        r=one('SELECT * FROM warns WHERE id=? AND removed IS NULL',(x['wid'],))
        if r: write('UPDATE warns SET removed=CURRENT_TIMESTAMP,removed_by=?,removal_reason=? WHERE id=?',(u,text,r['id'])); await notify(bot,r['uid'],'Выговор снят: '+text); audit(u,f'Снят варн {r["id"]}')
        await state.clear(); await drop(bot,u,m.message_id); return await warn_list(bot,u,x.get('scope','all'),x.get('page',0),'✅ Выговор снят.' if r else 'Выговор уже снят.')
    if step=='a:waive':
        if not text: return await msg('Укажи причину.')
        r=close_fine(x['fid'],u,'cancelled',text)
        if r: await notify(bot,r['uid'],f'Штраф #{r["id"]} отменён: '+text)
        await state.clear(); await drop(bot,u,m.message_id); return await fine_list(bot,u,'all',notice='Штраф закрыт.' if r else 'Штраф уже закрыт.')
    if step=='a:reject':
        if not text: return await msg('Укажи причину отказа.')
        result=await decision(bot,u,x['cid'],False,text[:800]); await state.clear(); r=one('SELECT * FROM cases WHERE id=?',(x['cid'],)); return await msg(result,[back(f'a:case:{x["cid"]}' if r and r['status']=='pending' else f'a:qcat:{r["kind"]}:0' if r else 'a:queue:0')])
    if step=='a:payout':
        val=text.replace(' ','');
        if not val.isdigit() or not 0<int(val)<=1000000000: return await msg('Введи сумму целым числом.')
        await form(bot,u,state,'a:payoutreason','Укажи основание начисления.',target=x['target'],amount=int(val),return_to=f'a:person:view:{x["target"]}'); return await drop(bot,u,m.message_id)
    if step=='a:payoutreason':
        if not text or len(text)>500 or not person(x['target']): return await msg('Укажи основание до 500 символов.')
        target=x['target']; pid=write('INSERT INTO payouts(uid,amount,reason,author) VALUES(?,?,?,?)',(target,x['amount'],text,u)).lastrowid; audit(u,f'Начисление #{pid}'); await notify(bot,target,f'Начислено {rub(x["amount"])}\n{text}'); await state.clear(); await drop(bot,u,m.message_id); return await screen(bot,u,'✅ Начисление записано.',[[('Открыть выплату',f'a:pdetail:{pid}')],back('a:payouts:0')])
    if step=='a:offconfirm': return await msg(f'Проверь наказание: {x["reason"]} · {rub(x["amount"])}',[[('Подтвердить','a:offconfirm')],back(x.get('_return','a:discipline'))])
    if step=='a:preview': return await msg('Объявление готово. Нажми «Разослать всем» или вернись назад.',[[('Разослать всем','a:broadcast')],back('admin')])
    if step=='a:news':
        if not text or len(text)>(1000 if m.photo else 4000): return await msg('Укажи текст объявления (до 1000 символов с фото или 4000 без фото).')
        photo=m.photo[-1].file_id if m.photo else None; await state.set_state('a:preview'); await state.update_data(body=text,photo=photo); await screen(bot,u,'📢 Предпросмотр\n'+text,[[('Разослать всем','a:broadcast')],back('admin')],photo); return await drop(bot,u,m.message_id)
    if step=='a:edit':
        if not text or len(text)>(950 if m.photo else 3600): return await msg('Введи текст до 3600 символов (950 с фото).')
        write('INSERT OR REPLACE INTO info(key,body,photo) VALUES(?,?,?)',(x['key'],text,m.photo[-1].file_id if m.photo else None)); audit(u,'Редактирование '+x['key']); await state.clear(); return await msg('Раздел обновлён.')
    if step=='a:roster':
        await roster(bot,u,text); await state.clear(); return await drop(bot,u,m.message_id)
    await home(bot,u,state); await drop(bot,u,m.message_id)

# Weekly oversight; timestamps in cases are UTC, week boundaries use FAMILY_TZ.
def control_schema():
    with db:
        db.execute('CREATE TABLE IF NOT EXISTS control_activity(bot INTEGER, uid INTEGER, day TEXT, last_seen TEXT, PRIMARY KEY(bot,uid,day))')
        db.execute('CREATE TABLE IF NOT EXISTS control_reminders(bot INTEGER, uid INTEGER, week TEXT, kind TEXT, PRIMARY KEY(bot,uid,week,kind))')

def record_activity(bot,u):
    write('INSERT INTO control_activity(bot,uid,day,last_seen) VALUES(?,?,?,?) ON CONFLICT(bot,uid,day) DO UPDATE SET last_seen=excluded.last_seen',(bot.id,u,today().isoformat(),now()))

def control_week(offset=0):
    day=today(); start=day-timedelta(days=day.weekday()+7*offset); end=start+timedelta(days=7)
    def utc(d): return datetime(d.year,d.month,d.day,tzinfo=TZ).astimezone(timezone.utc).strftime('%Y-%m-%d %H:%M:%S')
    return start,end,utc(start),utc(end)

def control_people():
    return [p for p in allrows('SELECT * FROM people ORDER BY nick COLLATE NOCASE,gid') if not founder(p['uid'])]

CONTRIB_LABELS={'active':'✅ Есть контракты','pending':'⏳ На проверке','leave':'🏖 Отгул','idle':'⚠ Нет подтверждений'}
def contribution_data(days):
    days=days if days in (7,14,30) else 7
    lo=(datetime.now(timezone.utc)-timedelta(days=days)).strftime('%Y-%m-%d %H:%M:%S')
    # Count distinct cases per person, including teammates even if someone else submitted.
    data={}
    for r in allrows("""WITH participation AS (
        SELECT cid,uid FROM reward_split UNION SELECT id,uid FROM cases WHERE kind IN ('reward','reward_unpaid')
    ) SELECT x.uid,
        SUM(CASE WHEN c.status='approved' AND c.created>=? THEN 1 ELSE 0 END) AS approved,
        SUM(CASE WHEN c.status='pending' THEN 1 ELSE 0 END) AS pending,
        MAX(CASE WHEN c.status='approved' THEN c.created END) AS last,
        SUM(CASE WHEN c.status='approved' AND c.created>=? THEN coalesce(rs.amount,0) ELSE 0 END) AS amount
      FROM participation x JOIN cases c ON c.id=x.cid AND c.kind IN ('reward','reward_unpaid')
      LEFT JOIN reward_split rs ON rs.cid=x.cid AND rs.uid=x.uid GROUP BY x.uid""",(lo,lo)):
        data[r['uid']]=dict(r)
    out=[]
    for p in control_people():
        r=data.get(p['uid'],{'approved':0,'pending':0,'last':None,'amount':0})
        status='leave' if leave_rows(p['uid'],'active') else 'active' if r['approved'] else 'pending' if r['pending'] else 'idle'
        out.append((p,status,r))
    out.sort(key=lambda t:({'idle':0,'pending':1,'leave':2,'active':3}[t[1]],t[2]['last'] or '',t[0]['nick'] or ''))
    return out

async def contribution_view(bot,u,days=7,mode='all',page=0):
    if not admin(u): return
    days=days if days in (7,14,30) else 7
    if mode not in ('all',*CONTRIB_LABELS): mode='all'
    data=contribution_data(days); selected=[t for t in data if mode=='all' or mode==t[1]]
    page=max(0,min(page,max(0,(len(selected)-1)//PAGE_SIZE)))
    counts={k:sum(t[1]==k for t in data) for k in CONTRIB_LABELS}
    text=banner('УЧАСТИЕ В КОНТРАКТАХ')+f'\nПоследние {days} дней\n'+'\n'.join(f'{CONTRIB_LABELS[k]}: {v}' for k,v in counts.items())+'\n\nТолько данные заявок бота. Нет подтверждений ≠ нет активности в игре. Основатели не учитываются.'
    rows=[[(f'{n} дн.'+(' ✓' if n==days else ''),f'a:contrib:{n}:{mode}:0') for n in (7,14,30)],[( 'Все','a:contrib:'+str(days)+':all:0'),('⚠ Нет контрактов',f'a:contrib:{days}:idle:0')],[( '⏳ Проверка',f'a:contrib:{days}:pending:0'),('🏖 Отгул',f'a:contrib:{days}:leave:0')],[( '✅ Активные',f'a:contrib:{days}:active:0')]]
    for p,k,r in selected[page*PAGE_SIZE:(page+1)*PAGE_SIZE]:
        rows.append([(f'{CONTRIB_LABELS[k].split()[0]} {name(p)} · {r["approved"]} к.',f'a:conperson:{p["uid"]}:{days}:{mode}:{page}')])
    nav=[]
    if page: nav.append(('◀',f'a:contrib:{days}:{mode}:{page-1}'))
    if (page+1)*PAGE_SIZE<len(selected): nav.append(('▶',f'a:contrib:{days}:{mode}:{page+1}'))
    if not selected: text+='\nВ этой категории никого.'
    await screen(bot,u,text,rows+[nav,[('📱 Активность в боте','a:activity:0')],back('admin')])

async def contribution_person(bot,u,uid,days,mode,page):
    if not admin(u): return
    dest=f'a:contrib:{days}:{mode}:{page}'
    item=next((x for x in contribution_data(days) if x[0]['uid']==uid),None)
    if not item: return await screen(bot,u,'Участник не найден.',[back(dest)])
    p,k,r=item
    text=banner('ВКЛАД УЧАСТНИКА')+f'\n{name(p)}\n{CONTRIB_LABELS[k]}\nПринято за {days} дней: {r["approved"]}\nНа проверке (всего): {r["pending"]}\nНачислено по этим контрактам: {rub(r["amount"])}\nПоследний подтверждённый отчёт: '+(r['last']+' UTC' if r['last'] else 'нет данных')+'\n'+leave_summary(uid)+'\n\nУчитывай дату вступления и другие обязанности участника.'
    await screen(bot,u,text,[[('👤 Профиль участника',f'a:person:contrib:{uid}:{days}:{mode}:{page}')],back(dest)])

async def control_stats(bot,u,page=0):
    if not admin(u): return
    start,end,lo,hi=control_week(); ps=allrows('SELECT * FROM people ORDER BY nick COLLATE NOCASE,gid'); data=[]
    for p in ps:
        uid=p['uid']; a=one('SELECT count(*) n,max(last_seen) last FROM control_activity WHERE bot=? AND uid=? AND day>=? AND day<?',(bot.id,uid,start.isoformat(),end.isoformat())); last=one('SELECT max(last_seen) last FROM control_activity WHERE bot=? AND uid=?',(bot.id,uid))['last']; count=one('SELECT count(*) n FROM cases WHERE uid=? AND created>=? AND created<?',(uid,lo,hi))['n']; data.append((p,a['n'],last,count))
    data.sort(key=lambda t:(-t[1],-t[3],t[0]['nick'] or ''))
    page=max(0,min(page,max(0,(len(data)-1)//PAGE_SIZE))); nav=[]
    if page: nav.append(('◀',f'a:activity:{page-1}'))
    if (page+1)*PAGE_SIZE<len(data): nav.append(('▶',f'a:activity:{page+1}'))
    text=banner('АКТИВНОСТЬ В БОТЕ')+f'\nЗа текущую неделю: {sum(bool(d) for _,d,_,_ in data)}/{len(data)} заходили.\nУчёт посещений с версии 3.5. Не показатель активности в игре.\n'
    for p,days,last,count in data[page*PAGE_SIZE:(page+1)*PAGE_SIZE]:
        text+=f'\n{name(p)}\nДней в боте: {days} · заявок: {count}\nПоследнее действие: {last+" UTC" if last else "нет данных"}\n'
    await screen(bot,u,text,[nav,back('a:contrib:7:all:0')])

async def control_profiles(bot,u,page=0):
    if not admin(u): return
    roster_observed_init(); rows_data=[]; known=set()
    for p in allrows("SELECT * FROM people WHERE coalesce(nick,'')='' OR coalesce(gid,'')='' ORDER BY uid"):
        known.add(p['uid']); rows_data.append((p['uid'],name(p)+' · неполный профиль'))
    for p in allrows('SELECT * FROM applications ORDER BY uid'):
        if p['uid'] not in known:
            known.add(p['uid']); rows_data.append((p['uid'],f"{p['nick'] or 'Без ника'} · #{p['gid'] or '—'} · анкета не одобрена"))
    for p in allrows('SELECT * FROM roster_observed WHERE chat=? AND NOT EXISTS(SELECT 1 FROM people WHERE uid=roster_observed.uid) ORDER BY label',(group(),)):
        if p['uid'] not in known:
            known.add(p['uid']); rows_data.append((p['uid'],p['label']+' · замечен в чате, без профиля'))
    page=max(0,min(page,max(0,(len(rows_data)-1)//PAGE_SIZE))); nav=[]
    if page: nav.append(('◀',f'a:profiles:{page-1}'))
    if (page+1)*PAGE_SIZE<len(rows_data): nav.append(('▶',f'a:profiles:{page+1}'))
    lines=[f'• {label} (TG {uid})' for uid,label in rows_data[page*PAGE_SIZE:(page+1)*PAGE_SIZE]]
    await screen(bot,u,banner('ПРОФИЛИ')+f'\nТребуют внимания: {len(rows_data)}\n'+('\n'.join(lines) or 'Все известные профили заполнены.')+'\nTelegram не отдаёт полный список участников; неизвестные боту люди могут отсутствовать.',[nav,back('a:members')])

async def control_paid(bot,u,page=0):
    if not admin(u): return
    total=one("SELECT count(*) n,coalesce(sum(amount),0) s FROM payouts WHERE status='paid'")
    page=max(0,min(page,max(0,(total['n']-1)//PAGE_SIZE))); rs=allrows("SELECT * FROM payouts WHERE status='paid' ORDER BY paid DESC,id DESC LIMIT ? OFFSET ?",(PAGE_SIZE,page*PAGE_SIZE)); nav=[]
    if page: nav.append(('◀',f'a:paidlist:{page-1}'))
    if (page+1)*PAGE_SIZE<total['n']: nav.append(('▶',f'a:paidlist:{page+1}'))
    rows=[[(f'#{r["id"]} · {name(person(r["uid"]))} · {rub(r["amount"])}',f'a:pdetail:{r["id"]}')] for r in rs]
    await screen(bot,u,banner('ПОДТВЕРЖДЁННЫЕ ВЫПЛАТЫ')+f'\nВсего выплачено: {rub(total["s"])} · {total["n"]} записей',rows+[nav,back('a:payouts:0')])

def control_reminder(bot,uid,week,kind,body):
    # Persist marker and inbox together. Normal inbox maintenance retries delivery.
    with db:
        if not db.execute('INSERT OR IGNORE INTO control_reminders VALUES(?,?,?,?)',(bot.id,uid,week,kind)).rowcount: return False
        db.execute('INSERT INTO inbox(uid,body) VALUES(?,?)',(uid,body))
    return True

async def control_maintenance(bot):
    start,end,_,_=control_week(); week=start.isoformat()
    # Only DM accounts that have started the bot / have a known profile or application.
    for p in allrows("SELECT uid FROM people WHERE coalesce(nick,'')='' OR coalesce(gid,'')='' UNION SELECT uid FROM applications WHERE coalesce(nick,'')='' OR coalesce(gid,'')='' UNION SELECT DISTINCT a.uid FROM control_activity a WHERE a.bot=? AND NOT EXISTS(SELECT 1 FROM people p WHERE p.uid=a.uid) AND NOT EXISTS(SELECT 1 FROM applications x WHERE x.uid=a.uid AND coalesce(x.nick,'')<>'' AND coalesce(x.gid,'')<>'') AND EXISTS(SELECT 1 FROM roster_observed r WHERE r.chat=? AND r.uid=a.uid)",(bot.id,group())):
        uid=p['uid']
        if control_reminder(bot,uid,week,'profile','⚠ Заполни игровой ник и статик в профиле. Открой /start и заверши регистрацию.'):
            await refresh_notice(bot,uid)

async def maintenance(bot):
    while True:
        try:
            enqueue_release_once(bot.id)
            # Backfill unread notifications for previously submitted applications.
            enqueue_promotion_notices(bot.id)
            await close_promotion_notices(bot)
            await roster_cleanup(bot)
            for r in allrows('SELECT DISTINCT uid FROM release_push WHERE bot=?',(bot.id,)):
                await refresh_notice(bot,r['uid']); await asyncio.sleep(.08)
            expire_warns()
            await control_maintenance(bot)
            for f in allrows("SELECT * FROM fines WHERE status='active' AND reminded=0 AND due<=CURRENT_TIMESTAMP"):
                with db:
                    db.execute('INSERT INTO inbox(uid,body) VALUES(?,?)',(f['uid'],f'Срок оплаты штрафа #{f["id"]} истёк. Сумма: {rub(f["amount"])}. Открой раздел «Варны и штрафы».')); db.execute('UPDATE fines SET reminded=1 WHERE id=?',(f['id'],))
                await refresh_notice(bot,f['uid'])
            for r in allrows('SELECT uid FROM inbox WHERE read_at IS NULL UNION SELECT uid FROM inbox_cards WHERE bot=?',(bot.id,)):
                await refresh_notice(bot,r['uid']); await asyncio.sleep(.08)
        except Exception as e: log.error('Фоновая проверка: %s',details(e))
        await asyncio.sleep(3600)
@router.errors()
async def error(event):
    log.error('Ошибка %s: %s',type(event.exception).__name__,details(event.exception))
    upd=event.update; c=upd.callback_query; m=upd.message or (c.message if c else None)
    if m and m.chat.type=='private':
        try:
            await screen(m.bot,m.chat.id,'Не удалось выполнить действие. Подробности в консоли. /menu — вернуться.',[back('admin' if c and (c.data or '').startswith('a:') and admin(m.chat.id) else 'home')])
            if not c: await drop(m.bot,m.chat.id,m.message_id)
        except TelegramAPIError: pass
    return True
def setting_exists_v3():
    return bool(one("SELECT 1 FROM sqlite_master WHERE type='table' AND name='menus'"))
async def main():
    if not setting_exists_v3():
        backup=DB_PATH.with_name(DB_PATH.name+'.before_v3')
        if DB_PATH.exists() and not backup.exists():
            with sqlite3.connect(backup) as dest: db.backup(dest)
    if not one("SELECT 1 FROM sqlite_master WHERE type='table' AND name='leave_periods'"):
        backup=DB_PATH.with_name(DB_PATH.name+'.before_v32')
        if DB_PATH.exists() and not backup.exists():
            with sqlite3.connect(backup) as dest: db.backup(dest)
    migrate(); migrate_ux(); release_schema(); control_schema(); roster_observed_init(); promotion_notice_schema(); write("UPDATE inbox SET read_at=CURRENT_TIMESTAMP WHERE read_at IS NULL AND body LIKE '📋 Напоминание: отчёт за текущую неделю ещё не сдан.%'"); token=BOT_TOKEN or getpass('Токен BotFather (ввод скрыт): ').strip()
    if not token: raise SystemExit('Токен не указан.')
    bot=Bot(token); dp=Dispatcher(storage=MemoryStorage(),events_isolation=SimpleEventIsolation()); dp.include_router(router)
    task=None
    try:
        me=await bot.get_me(); log.info('SOKOLENOK %s · Запущен @%s · группа %s',BOT_VERSION,me.username,group()); await bot.delete_webhook(drop_pending_updates=False)
        await bot.set_my_commands([BotCommand(command='start',description='Главное меню'),BotCommand(command='menu',description='Вернуться в меню'),BotCommand(command='cancel',description='Отменить действие'),BotCommand(command='joinlink',description='Ссылка на вступление')])
        if group():
            try:
                await bot.set_my_commands([BotCommand(command='all',description='Позвать всю семью')],scope=BotCommandScopeChat(chat_id=group()))
            except TelegramAPIError as e: log.warning('Команды семейного чата: %s',details(e))
        task=asyncio.create_task(maintenance(bot)); await dp.start_polling(bot,allowed_updates=dp.resolve_used_update_types(),close_bot_session=False)
    finally:
        if task:
            task.cancel(); await asyncio.gather(task,return_exceptions=True)
        await bot.session.close()
if __name__=='__main__':
    logging.basicConfig(level=logging.INFO,format='%(asctime)s %(levelname)s %(message)s'); asyncio.run(main())
