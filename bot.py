import asyncio, logging, re, secrets, sqlite3, json
from html import escape
from datetime import datetime, timezone, timedelta
from getpass import getpass
from aiogram import Bot, Dispatcher, Router, F
from aiogram.filters import Command, CommandStart
from aiogram.fsm.context import FSMContext
from aiogram.fsm.storage.memory import MemoryStorage, SimpleEventIsolation
from aiogram.types import Message, CallbackQuery, ChatJoinRequest, ChatMemberUpdated, InlineKeyboardMarkup, InlineKeyboardButton, BotCommand
from aiogram.exceptions import TelegramAPIError, TelegramBadRequest, TelegramRetryAfter
from config import *
from storage import *
from content import *

router=Router(); log=logging.getLogger('sokolenok'); lock=asyncio.Lock()
KINDS={'promotion':'Повышение','payment':'Оплата штрафа','appeal':'Жалоба','delay':'Отсрочка','leave':'Отгул','idea':'Предложение','reward':'Вознаграждение','salary':'Отчёт за неделю','referral':'Приглашение'}
STAT={'pending':'на проверке','approved':'одобрено','rejected':'отклонено','cancelled':'отменено','active':'не оплачен','checking':'оплата на проверке','paid':'оплачен','accrued':'начислено'}
def owner(): return OWNER_ID or int(setting('owner','0'))
def partner(): return PARTNER_ID or int(setting('partner','0'))
def group(): return GROUP_ID or int(setting('group','0'))
def founder(u): return u in {owner(),partner()}-{0}
def admin(u): return founder(u) or bool(one('SELECT 1 FROM admins WHERE uid=?',(u,)))
def admins(): return ({owner(),partner()}|{r['uid'] for r in allrows('SELECT uid FROM admins')})-{0}
def rub(n): return f'{n:,}'.replace(',',' ')+' ₽'
def name(p): return f"{p['nick'] or 'Ник не указан'} · #{p['gid']}" if p else 'Неизвестный участник'
def kb(*rows): return InlineKeyboardMarkup(inline_keyboard=[[InlineKeyboardButton(text=str(t)[:100],callback_data=d) for t,d in row] for row in rows if row])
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
    rows=[[('👤 Личный кабинет','profile')],[('📈 Достижения и повышения','achievements')],[('⚖ Варны и штрафы','fines'),('💰 Оплата труда','salary')],[('🏖 Отгулы','leave'),('💡 Предложения','idea')],[('📚 Информация о семье','info')]]
    if admin(u): rows.append([('⚙ Админ-панель','admin')])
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
    except TelegramAPIError: pass
menu_locks={}
admin_panels=set()
def menu_lock(bot,u):
    return menu_locks.setdefault((bot.id,u),asyncio.Lock())
async def screen(bot,u,text,rows,photo=None,html_mode=False,panel=False):
    key=(bot.id,u)
    async with menu_lock(bot,u):
        admin_panels.discard(key)
        result=await _screen(bot,u,text,rows,photo,html_mode)
        if panel and result: admin_panels.add(key)
async def _screen(bot,u,text,rows,photo=None,html_mode=False):
    # Persist one menu per bot account/user. Telegram cannot edit a photo into text.
    old=one('SELECT * FROM menus WHERE bot=? AND uid=?',(bot.id,u)); markup=kb(*rows); text=text if html_mode else text[:4096]
    if old and not photo and not old['media']:
        try:
            await bot.edit_message_text(text,chat_id=u,message_id=old['mid'],reply_markup=markup,parse_mode='HTML' if html_mode else None); return True
        except TelegramBadRequest as e:
            if 'message is not modified' in str(e).lower(): return True
            log.info('Замена меню: %s',details(e))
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
async def form(bot,u,state,step,text,**data):
    await state.clear(); await state.set_state(step); await state.update_data(**data)
    await screen(bot,u,text,[back('admin' if step.startswith('a:') else 'home')])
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
async def home(bot,u,state):
    await state.clear(); p=person(u)
    if not p:
        r=one('SELECT * FROM applications WHERE uid=?',(u,))
        if (not r or not r['nick'] or not r['gid']) and not admin(u): return await form(bot,u,state,'regnick','Напиши игровой ник на русском, например Иван Иванов.')
        ready=bool(r and r['nick'] and r['gid'])
        rows=[[('🔗 Получить ссылку на вступление','joinlink')]] if ready else [[('📝 Зарегистрироваться','register')]]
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
async def notice_case(bot,cid):
    await refresh_admin_panels(bot)
async def notice_join(bot,u):
    await refresh_admin_panels(bot)
def home_text(p):
    if not p: return '<b>🦅 SOKOLENOK</b>\n'+LINE+'\nДобро пожаловать!'
    return (f'<b>🦅 SOKOLENOK | ГЛАВНОЕ МЕНЮ</b>\n<i>{MOTTO}</i>\n{LINE}\n'
            f'Привет, <b>{escape(p["nick"] or "Соколенок")}</b>!\n\n'
            f'🆔 Статик: <b>#{escape(str(p["gid"]))}</b>\n'
            f'🦅 Должность: <b>{escape(", ".join(assigned_positions(p["uid"])))}</b>\n'
            f'🎖 Уровень семьи: <b>{p["rank"]} из 11</b>\n{LINE}\nВыбери нужный раздел.')
def profile_text(p):
    u=p['uid']; pos=', '.join(assigned_positions(u)); w=len(warnings(u)); debt=one("SELECT coalesce(sum(amount),0) s FROM fines WHERE uid=? AND status IN ('active','checking')",(u,))['s']
    return (f'<b>🦅 SOKOLENOK | ЛИЧНЫЙ КАБИНЕТ</b>\n{LINE}\n'
            f'👤 Игровой ник: <b>{escape(p["nick"] or "не указан")}</b>\n'
            f'🆔 Статик: <b>#{escape(str(p["gid"]))}</b>\n\n'
            f'🦅 Должность: <b>{escape(pos)}</b>\n'
            f'🎖 Уровень семьи: <b>{p["rank"]} из 11</b>\n\n'
            f'⚖️ Выговоры: <b>{w}/3</b>\n💰 Задолженность: <b>{rub(debt)}</b>\n{LINE}\n'
            f'<i>{MOTTO}</i>')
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
async def proof_screen(bot,u,state):
    x=await state.get_data(); await screen(bot,u,f"{x['body']}\n\nПрикреплено фото: {len(x.get('photos',[]))}/10. Отправь фото в чат, затем нажми «Отправить».",[[('📨 Отправить','submit')],back()])
async def begin_case(bot,u,state,kind,body,rank=None,ref=None,photos=None):
    await state.clear(); await state.set_state('proof'); await state.update_data(kind=kind,body=body,rank=rank,ref=ref,photos=photos or []); await proof_screen(bot,u,state)
async def list_people(bot,u,mode,page=0):
    rs=allrows('SELECT * FROM people ORDER BY nick,gid LIMIT ? OFFSET ?',(PAGE_SIZE,page*PAGE_SIZE)); rows=[[(name(p),f'a:person:{mode}:{p["uid"]}')] for p in rs]; nav=[]
    if page: nav.append(('◀',f'a:list:{mode}:{page-1}'))
    if one('SELECT 1 FROM people LIMIT 1 OFFSET ?',((page+1)*PAGE_SIZE,)): nav.append(('▶',f'a:list:{mode}:{page+1}'))
    await screen(bot,u,'Выбери участника:',rows+[nav,[('🔎 По статику / Telegram ID',f'a:search:{mode}')],back('admin')])
def admin_rows(u):
    rows=[[('👥 Участники','a:list:view:0'),(f'📥 Заявки ({queue_count()})','a:queue:0')],[('⚠ Выдать наказание','a:list:fine:0'),('💰 Выплаты','a:list:payout:0')],[('📢 Объявление','a:news'),('📝 Редактировать разделы','a:info')],[('🔍 Сверка состава','a:roster'),('🏷 Обновить статики','a:tags')]]
    if u==owner(): rows.append([('🔑 Управление админами','a:roles')])
    return rows+[back()]
async def admin_home(bot,u):
    await screen(bot,u,banner('УПРАВЛЕНИЕ СЕМЬЁЙ')+'\n⚙ Панель руководства\nВыбери действие.',admin_rows(u),panel=True)
    await refresh_admin_panels(bot)
async def admin_person(bot,u,state,mode,target):
    p=person(target)
    if not p: return await screen(bot,u,'Участник не найден.',[back('admin')])
    if mode=='fine': return await screen(bot,u,'Нарушение: '+name(p),[[(t,f'a:off:{target}:{i}')] for i,(t,_,_) in enumerate(OFFENSES)]+[back('admin')])
    if mode=='payout': return await form(bot,u,state,'a:payout',f'{name(p)}\nВведи сумму начисления в рублях.',target=target)
    if mode=='role':
        if u!=owner(): return
        return await screen(bot,u,name(p)+'\n'+('Есть доступ' if admin(target) else 'Нет доступа'),[[('Выдать',f'a:grant:{target}'),('Отозвать',f'a:revoke:{target}')],back('a:roles')])
    rows=[[('Уровень',f'a:level:{target}'),('Должности',f'a:pos:{target}')],[('Штраф / варн',f'a:person:fine:{target}'),('Начислить выплату',f'a:person:payout:{target}')],[('Выговоры',f'a:warns:{target}'),('Выплаты',f'a:pays:{target}')],[('Штрафы',f'a:fines:{target}'),('Обновить статик',f'a:tag:{target}')],[('Исключить',f'a:kickask:{target}')],back('a:list:view:0')]
    await screen(bot,u,profile_text(p)+f'\nTelegram ID: {target}',rows,html_mode=True)
async def case_view(bot,u,cid):
    r=one('SELECT * FROM cases WHERE id=?',(cid,))
    if not r: return await screen(bot,u,'Заявка не найдена.',[back('a:queue:0')])
    photos=json.loads(r['photos']); rows=[]
    for i in range(len(photos)): rows.append([(f'📷 Подтверждение {i+1}',f'a:proof:{cid}:{i}')])
    if r['status']=='pending': rows.append([('✅ Одобрить',f'a:yes:{cid}'),('❌ Отклонить',f'a:no:{cid}')])
    await screen(bot,u,f"№{cid} · {KINDS.get(r['kind'],r['kind'])}\n{name(person(r['uid']))}\n{STAT.get(r['status'],r['status'])}\n\n{r['body']}",rows+[back('a:queue:0')])
async def decision(bot,u,cid,yes,reason=''):
    r=one('SELECT * FROM cases WHERE id=?',(cid,))
    if not r or r['status']!='pending': return 'Заявка уже обработана.'
    if yes and r['kind']=='promotion':
        err=await eligible(bot,person(r['uid'])) if person(r['uid']) else 'Участник выбыл.'
        if err: return err
    if r['kind']=='appeal':
        f=one('SELECT * FROM fines WHERE id=?',(r['ref'],))
        if f and f['issuer']==u: return 'Жалобу рассматривает другой администратор.'
    res=decide_case(cid,u,yes,reason)
    if not res: return 'Не удалось обработать заявку: данные изменились или подтверждения уже использованы.'
    if yes and r['kind']=='promotion': msg=banner('НОВЫЙ УРОВЕНЬ')+f'\n🎉 Поздравляем, {person(r["uid"])["nick"] or "Соколенок"}!\nТвой вклад в развитие семьи не остался незамеченным. Руководство одобрило заявку.\n\n🎖 Уровень семьи: {r["rank"]} → {r["rank"]+1}\nИзменение в игре выполняет руководство.\n{LINE}\nТвой вклад определяет твой рост. 🦅'
    else: msg=banner('РЕШЕНИЕ ПО ЗАЯВКЕ')+f'\n{"✅" if yes else "❌"} Заявка №{cid} ({KINDS.get(r["kind"])}) — {"одобрена" if yes else "отклонена"}.'
    await safe(bot,r['uid'],msg+('\nПричина: '+reason if reason else ''))
    if yes and r['kind']=='reward':
        for split in allrows('SELECT * FROM reward_split WHERE cid=?',(cid,)): await safe(bot,split['uid'],f'Начислено {rub(split["amount"])} по заявке #{cid}.')
    await refresh_admin_panels(bot)
    return msg
@router.message(F.chat.type=='private',CommandStart())
@router.message(F.chat.type=='private',Command('menu','cancel'))
async def start(m:Message,state:FSMContext,bot:Bot):
    await home(bot,m.from_user.id,state); await drop(bot,m.chat.id,m.message_id)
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
    if event.chat.id!=group() or not is_member(event.new_chat_member) or is_member(event.old_chat_member): return
    u=event.new_chat_member.user.id
    async with lock:
        p=person(u)
        # A manual Telegram approval never approves an unreviewed family profile.
        if p and not one('SELECT 1 FROM applications WHERE uid=?',(u,)):
            err=await tag(bot,u,p['gid'])
            if err: log.info('Статик после вступления %s: %s',u,err)
@router.callback_query(F.message.chat.type=='private')
async def cb(c:CallbackQuery,state:FSMContext,bot:Bot):
    u=c.from_user.id; d=c.data or ''; p=person(u); parts=d.split(':'); await c.answer()
    if d=='admin' or d.startswith('a:'):
        if not admin(u): return await home(bot,u,state)
        if parts[1:2] and parts[1] in ('roles','grant','revoke','roleid') and u!=owner(): return await home(bot,u,state)
    elif d not in ('home','register','nick','submit','joinlink') and not p: return await home(bot,u,state)
    if d not in ('submit','a:broadcast','a:offconfirm'): await state.clear()
    if d=='home': return await home(bot,u,state)
    if d=='joinlink': return await show_join_link(bot,u,state)
    if d in ('nick','register'): return await form(bot,u,state,'nick' if p else 'regnick','Напиши игровой ник на русском, например Иван Иванов.')
    if d=='profile':
        expire_warns()
        return await screen(bot,u,profile_text(p),[[('📈 Достижения и повышения','achievements')],[('💸 Мои выплаты','mypays'),('⚖ Варны и штрафы','fines')],[('✏ Изменить ник','nick')],back()],html_mode=True)
    if d=='info': return await screen(bot,u,banner('ИНФОРМАЦИЯ О СЕМЬЕ')+'\nУстав, обязанности и действующие регламенты.',[[(title,'section:'+key)] for key,(title,_) in SECTIONS.items()]+[back()])
    if parts[0]=='section':
        k=parts[1]; title,chs=SECTIONS[k]; rows=[[(t,'chapter:'+key)] for key,(t,_) in chs.items()]
        if k=='charter': rows.append([('✅ Ознакомлен с уставом','ack')])
        return await screen(bot,u,banner(title)+'\nВыбери главу. Все правила семьи — в одном месте.',rows+[back('info')])
    if parts[0]=='chapter':
        k=parts[1]; g,t,b=CHAPTERS[k]; r=one('SELECT * FROM info WHERE key=?',(k,)); title='🦅 SOKOLENOK | '+t; body=r['body'] if r else b; photo=r['photo'] if r else None
        if photo: body=body[:max(0,1000-len(title)-len(LINE)-2)]
        return await screen(bot,u,chapter_html(title,body,formatted=not bool(r)),[back('section:'+g)],photo,html_mode=True)
    if d=='ack':
        write('UPDATE people SET charter_ack=? WHERE uid=?',(now(),u)); return await screen(bot,u,'Ознакомление с уставом записано.',[back('section:charter')])
    if d=='achievements': return await screen(bot,u,banner('ДОСТИЖЕНИЯ И ПОВЫШЕНИЯ')+'\n🎖 Уровень семьи: '+str(p['rank'])+' из 11\n\nТвой вклад определяет твой рост.',[[('⬆ Подать на повышение','promo')],[('💵 Отчёт на вознаграждение','reward')],[('📂 История заявок','history')],[('📜 Правила повышения','section:promotion')],back()])
    if d=='promo':
        err=await eligible(bot,p)
        if err: return await screen(bot,u,err,[back('achievements')])
        if one("SELECT 1 FROM cases WHERE uid=? AND kind='promotion' AND status='pending'",(u,)): return await screen(bot,u,'Заявка уже рассматривается.',[back('achievements')])
        return await begin_case(bot,u,state,'promotion',f'{name(p)}\nУровень {p["rank"]} → {p["rank"]+1}\nУсловия: {PROMOS[p["rank"]][1]}',rank=p['rank'])
    if d=='reward': return await screen(bot,u,'Выбери выполненный контракт:',[[(f'{t} · {rub(a)}',f'contract:{i}')] for i,(t,a) in enumerate(CONTRACTS)]+[back('achievements')])
    if parts[0]=='contract': return await form(bot,u,state,'contract','Введи статики всех участников через пробел (включая себя). Если выполнял один — напиши свой статик.',contract=int(parts[1]))
    if d in ('leave','idea','salaryreport','referral'):
        k={'leave':'leave','idea':'idea','salaryreport':'salary','referral':'referral'}[d]; prompts={'leave':'Укажи даты начала и окончания отгула и причину.','idea':'Опиши своё предложение.','salary':'Опиши работу за неделю.','referral':'Укажи ник и статик приглашённого участника.'}; return await form(bot,u,state,'case:'+k,prompts[k])
    if d=='salary': return await screen(bot,u,banner('ОПЛАТА ТРУДА')+'\nРеальный вклад — реальные игровые вознаграждения.',[[('📜 Расценки и регламент','section:payroll')],[('📂 Мои выплаты','mypays')],[('📋 Отчёт за неделю','salaryreport'),('🤝 Приглашение','referral')],back()])
    if d=='mypays':
        rs=allrows('SELECT * FROM payouts WHERE uid=? ORDER BY id DESC LIMIT 20',(u,)); return await screen(bot,u,'💰 Мои выплаты\n'+('\n'.join(f"#{r['id']} · {rub(r['amount'])} · {STAT.get(r['status'])}\n{r['reason']}" for r in rs) or 'Нет начислений.'),[back('salary')])
    if d=='history':
        rs=allrows('SELECT * FROM cases WHERE uid=? ORDER BY id DESC LIMIT 20',(u,)); return await screen(bot,u,'История заявок\n'+('\n'.join(f"#{r['id']} · {KINDS.get(r['kind'])} · {STAT.get(r['status'])}" for r in rs) or 'Пока пусто.'),[back('achievements')])
    if d=='fines':
        expire_warns(); rs=allrows("SELECT * FROM fines WHERE uid=? AND status IN ('active','checking') ORDER BY id",(u,)); w=warnings(u); return await screen(bot,u,f'⚖ Варны и штрафы\nВыговоры: {len(w)}/3\n'+('\n'.join(r['reason'] for r in w) or 'Нет выговоров.')+'\nЗадолженность: '+rub(sum(r['amount'] for r in rs)),[[(f"#{r['id']} · {rub(r['amount'])}",f'fine:{r["id"]}')] for r in rs[:30]]+[[('История','finehist'),('Регламент','section:discipline')],back()])
    if d=='finehist':
        rs=allrows('SELECT * FROM fines WHERE uid=? ORDER BY id DESC LIMIT 20',(u,)); wr=allrows('SELECT * FROM warns WHERE uid=? ORDER BY id DESC LIMIT 20',(u,)); return await screen(bot,u,'История\n'+'\n'.join(f"#{r['id']} {rub(r['amount'])} · {STAT.get(r['status'])}: {r['reason']}" for r in rs)+'\nВыговоры:\n'+'\n'.join(f"#{r['id']} {'снят' if r['removed'] else 'действует'}: {r['reason']}" for r in wr),[back('fines')])
    if parts[0]=='fine':
        fid=int(parts[1]); f=one('SELECT * FROM fines WHERE uid=? AND id=?',(u,fid))
        if not f: return await screen(bot,u,'Штраф не найден.',[back('fines')])
        rows=[]
        if f['status']=='active': rows.append([('Подтвердить оплату',f'pay:{fid}')])
        if f['status'] in ('active','checking'): rows.append([('Обжаловать',f'appeal:{fid}'),('Отсрочка',f'delay:{fid}')])
        return await screen(bot,u,f"Штраф #{fid}\n{rub(f['amount'])}\n{f['reason']}\n{STAT.get(f['status'])}\nСрок (UTC): {f['due']}",rows+[back('fines')])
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
        if k in ('payment','reward','salary') or (k=='promotion' and rnk!=1):
            if not photos: return await proof_screen(bot,u,state)
        if k in ('appeal','delay') and not one("SELECT 1 FROM fines WHERE uid=? AND id=? AND status IN ('active','checking')",(u,ref)): return await screen(bot,u,'Штраф уже закрыт.',[back('fines')])
        if k=='appeal' and not one("SELECT 1 FROM fines WHERE id=? AND datetime(created,'+48 hours')>=CURRENT_TIMESTAMP",(ref,)): return await screen(bot,u,'Срок обжалования истёк.',[back('fines')])
        if k=='promotion':
            err=await eligible(bot,p)
            if err or p['rank']!=rnk: return await screen(bot,u,err or 'Уровень изменился.',[back()])
            if any(one('SELECT 1 FROM used_proof WHERE uid=? AND unique_id=?',(u,a['unique'])) for a in photos): return await screen(bot,u,'Один из скриншотов уже использован для повышения.',[back()])
        try:
            with db:
                if k=='payment':
                    if not db.execute("UPDATE fines SET status='checking' WHERE id=? AND uid=? AND status='active'",(ref,u)).rowcount: return await screen(bot,u,'Штраф уже обрабатывается.',[back()])
                cid=db.execute('INSERT INTO cases(uid,kind,body,photos,rank,ref) VALUES(?,?,?,?,?,?)',(u,k,x['body'],json.dumps(photos),rnk,ref)).lastrowid
                if k=='reward':
                    for target in x.get('targets',[]): db.execute('INSERT INTO reward_split VALUES(?,?,?)',(cid,target['uid'],target['amount']))
        except sqlite3.IntegrityError: return await screen(bot,u,'Такая заявка уже на проверке.',[back()])
        await state.clear(); await screen(bot,u,f'Заявка №{cid} отправлена руководству.',[back()]); await notice_case(bot,cid); return
    if d=='admin': return await admin_home(bot,u)
    if parts[0]!='a': return await home(bot,u,state)
    a=parts[1]
    if a=='list':
        if parts[2]=='role' and u!=owner(): return
        return await list_people(bot,u,parts[2],int(parts[3]))
    if a=='search': return await form(bot,u,state,'a:search','Введи статик или tg:Telegram ID.',mode=parts[2])
    if a=='person': return await admin_person(bot,u,state,parts[2],int(parts[3]))
    if a=='roles': return await screen(bot,u,'🔑 Доступ к админке\nОснователи защищены.\nДополнительные админы: '+(', '.join(str(r['uid']) for r in allrows('SELECT * FROM admins')) or 'нет'),[[('Выбрать участника','a:list:role:0'),('По Telegram ID','a:roleid')],back('admin')])
    if a=='roleid': return await form(bot,u,state,'a:roleid','Введи Telegram ID участника.')
    if a in ('grant','revoke'):
        target=int(parts[2]);
        if founder(target) or not person(target): return await screen(bot,u,'Доступ основателей защищён, получатель должен быть зарегистрирован.',[back('a:roles')])
        write('INSERT OR IGNORE INTO admins VALUES(?)' if a=='grant' else 'DELETE FROM admins WHERE uid=?',(target,)); audit(u,f'{a} {target}'); await safe(bot,target,'Админ-доступ выдан.' if a=='grant' else 'Админ-доступ отозван.'); await screen(bot,target,home_text(person(target)),menu_rows(target),html_mode=True); return await screen(bot,u,'Права обновлены.',[back('a:roles')])
    if a=='level':
        target=int(parts[2]);
        if founder(target): return await screen(bot,u,'Уровень основателя закреплён.',[back('admin')])
        return await form(bot,u,state,'a:level','Введи уровень 1–9. Для 8–9 необходимо решение голосования.',target=target)
    if a=='pos':
        target=int(parts[2]); p2=person(target)
        if not p2: return await screen(bot,u,'Участник не найден.',[back('admin')])
        assigned=set(assigned_positions(target)); return await screen(bot,u,banner('ДОЛЖНОСТИ')+'\n'+name(p2)+'\nТекущие: '+', '.join(assigned_positions(target))+'\n\nНажми для назначения или снятия должности. Если нет назначений, участник — Соколенок. Уровень семьи не меняется.',[[(('✅ ' if t in assigned else '')+t,f'a:togglepos:{target}:{i}')] for i,t in enumerate(POSITIONS) if t not in ('Бог','Отец','Соколенок')]+[back(f'a:person:view:{target}')])
    if a=='togglepos':
        target=int(parts[2]); title=POSITIONS[int(parts[3])];
        if title in ('Бог','Отец','Соколенок') or not person(target): return
        if one('SELECT 1 FROM positions WHERE uid=? AND title=?',(target,title)): write('DELETE FROM positions WHERE uid=? AND title=?',(target,title)); msg='Снята должность: '
        else: write('INSERT INTO positions VALUES(?,?,?)',(target,title,now())); msg='Назначена должность: '
        audit(u,msg+title+f' {target}'); await safe(bot,target,banner('НАЗНАЧЕНИЕ')+'\n'+msg+title+'\nТекущие должности: '+', '.join(assigned_positions(target))); return await screen(bot,u,msg+title+'\nТекущие должности: '+', '.join(assigned_positions(target)),[back(f'a:pos:{target}')])
    if a=='queue':
        page=int(parts[2]); rs=allrows("SELECT * FROM cases WHERE status='pending' ORDER BY id LIMIT 8 OFFSET ?",(page*8,)); apps=allrows("SELECT * FROM applications ORDER BY (nick='' OR gid=''),uid LIMIT 8 OFFSET ?",(page*8,)); rows=[[(f"#{r['id']} {KINDS.get(r['kind'])} · {name(person(r['uid']))}",f'a:case:{r["id"]}')] for r in rs]+[[(f"Вступление · {r['nick']} #{r['gid']}" if r['nick'] and r['gid'] else f"⏳ Вступление · ID {r['uid']} (без профиля)",f'a:join:{r["uid"]}:{r["revision"]}')] for r in apps]; nav=[]
        if page: nav.append(('◀',f'a:queue:{page-1}'))
        if len(rs)==8 or len(apps)==8: nav.append(('▶',f'a:queue:{page+1}'))
        return await screen(bot,u,f'📥 Заявки на проверке: {queue_count()}'+('\nПока нет заявок.' if not rows else ''),rows+[nav,[('🔄 Обновить',f'a:queue:{page}')],back('admin')])
    if a=='case': return await case_view(bot,u,int(parts[2]))
    if a=='proof':
        cid=int(parts[2]); r=one('SELECT * FROM cases WHERE id=?',(cid,)); ph=json.loads(r['photos'])[int(parts[3])]; return await screen(bot,u,f'Подтверждение заявки #{cid}',[back(f'a:case:{cid}')],ph['file'])
    if a in ('yes','no'):
        cid=int(parts[2]);
        if a=='no': return await form(bot,u,state,'a:reject','Укажи причину отказа.',cid=cid)
        return await screen(bot,u,await decision(bot,u,cid,True),[back('a:queue:0')])
    if a=='join':
        target=int(parts[2]); r=one('SELECT * FROM applications WHERE uid=? AND revision=?',(target,parts[3]));
        if not r: return await screen(bot,u,'Заявка уже обработана.',[back('a:queue:0')])
        if not r['nick'] or not r['gid']: return await screen(bot,u,f'⏳ Вступление · Telegram ID {target}\nИгрок ещё не заполнил профиль. После регистрации заявка обновится автоматически.',[[('🔄 Обновить','a:queue:0')],back('a:queue:0')])
        return await screen(bot,u,f"Вступление: {r['nick']} · #{r['gid']}\nЧат приёма: {group()}",[[('Принять',f'a:joinyes:{target}:{r["revision"]}'),('Отклонить',f'a:joinno:{target}:{r["revision"]}')],back('a:queue:0')])
    if a=='joininvite':
        target=int(parts[2]); r=one('SELECT * FROM applications WHERE uid=? AND revision=?',(target,parts[3]))
        if not r or not r['nick'] or not r['gid']:
            return await screen(bot,u,'Анкета не найдена или не заполнена.',[back('a:queue:0')])
        text,ok=await fresh_join_instructions(bot,target)
        sent=await safe(bot,target,banner('ВСТУПЛЕНИЕ')+'\n'+text) if ok else None
        result='✅ Игроку отправлена инструкция. Дождись его заявки в Telegram и повтори приём.' if sent else 'Не удалось отправить приглашение. Попроси игрока открыть /joinlink в боте.'
        return await screen(bot,u,result,[[('🔄 Повторить приём',f'a:joinyes:{target}:{r["revision"]}')],back('a:queue:0')])
    if a in ('joinyes','joinno'):
        target=int(parts[2]);
        async with lock:
            r=one('SELECT * FROM applications WHERE uid=? AND revision=?',(target,parts[3]))
            if not r: return await screen(bot,u,'Уже обработано.',[back('a:queue:0')])
            if a=='joinyes':
                if not r['nick'] or not r['gid']: return await screen(bot,u,'Игроку необходимо заполнить профиль.',[back('a:queue:0')])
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
                await safe(bot,target,'🦅 Твоя заявка принята! Добро пожаловать в SOKOLENOK. Открой /start.')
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
                await safe(bot,target,'Заявка отклонена.'); result='Заявка отклонена.'
        await refresh_admin_panels(bot)
        return await screen(bot,u,result,[back('a:queue:0')])
    if a=='off':
        target=int(parts[2]); i=int(parts[3]); t,amount,w=OFFENSES[i];
        if amount<0: return await form(bot,u,state,'a:offamount',f'{t}\nВведи сумму '+('до 100 000 ₽' if amount==-100000 else 'фактического ущерба'),target=target,off=i)
        return await form(bot,u,state,'a:offreason',f'{t} · {rub(amount)}\nУточни обстоятельства нарушения.',target=target,off=i,amount=amount)
    if a=='warns':
        target=int(parts[2]); rs=warnings(target); return await screen(bot,u,'Активные выговоры',[[(f"#{r['id']} {r['reason'][:45]}",f'a:unwarn:{r["id"]}')] for r in rs]+[back(f'a:person:view:{target}')])
    if a=='unwarn': return await form(bot,u,state,'a:unwarn','Причина досрочного снятия выговора:',wid=int(parts[2]))
    if a=='fines':
        target=int(parts[2]); rs=allrows("SELECT * FROM fines WHERE uid=? AND status IN ('active','checking')",(target,)); return await screen(bot,u,'Активные штрафы. Нажми для отмены.',[[(f"#{r['id']} {rub(r['amount'])}",f'a:waive:{r["id"]}')] for r in rs[:30]]+[back(f'a:person:view:{target}')])
    if a=='waive': return await form(bot,u,state,'a:waive','Укажи причину отмены штрафа.',fid=int(parts[2]))
    if a=='pays':
        target=int(parts[2]); rs=allrows("SELECT * FROM payouts WHERE uid=? AND status='accrued'",(target,)); return await screen(bot,u,'Начисления. Нажми, чтобы отметить выплату.',[[(f"#{r['id']} {rub(r['amount'])}",f'a:paid:{r["id"]}')] for r in rs[:30]]+[back(f'a:person:view:{target}')])
    if a=='paid':
        pid=int(parts[2]); r=one("SELECT * FROM payouts WHERE id=? AND status='accrued'",(pid,));
        if r and write("UPDATE payouts SET status='paid',paid=CURRENT_TIMESTAMP WHERE id=? AND status='accrued'",(pid,)).rowcount: await safe(bot,r['uid'],f'Выплата #{pid} отмечена как выплаченная: {rub(r["amount"])}'); audit(u,f'Выплата {pid}')
        return await screen(bot,u,'Готово.',[back('admin')])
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
    if a=='roster': return await form(bot,u,state,'a:roster','Вставь полный список игровых статиков через пробел.')
    if a=='kickask': return await screen(bot,u,'Исключить участника из семьи и чата?',[[('Да, исключить',f'a:kick:{parts[2]}')],back('admin')])
    if a=='kick':
        target=int(parts[2]);
        if not person(target): return await screen(bot,u,'Участник уже исключён или не зарегистрирован.',[back('admin')])
        if admin(target): return await screen(bot,u,'Сначала отзови админ-доступ; основатели защищены.',[back('admin')])
        if group():
            m=await bot.get_chat_member(group(),target)
            if m.status in ('creator','administrator'): return await screen(bot,u,'Сначала сними права в Telegram.',[back('admin')])
            if m.status in ('member','restricted'): await bot.ban_chat_member(group(),target); await bot.unban_chat_member(group(),target,only_if_banned=True)
        with db:
            db.execute("UPDATE cases SET status='cancelled' WHERE uid=? AND status='pending'",(target,)); db.execute('DELETE FROM positions WHERE uid=?',(target,))
        remove(target); audit(u,f'Исключён {target}'); return await screen(bot,u,'Участник исключён.',[back('admin')])
    if a=='offconfirm':
        if await state.get_state()!='a:offconfirm': return await screen(bot,u,'Подтверждение устарело.',[back('admin')])
        x=await state.get_data(); target=x['target']; amount=x['amount']; w=x['w']; reason=x['reason']
        if not person(target): return await screen(bot,u,'Участник не найден.',[back('admin')])
        with db:
            fid=db.execute("INSERT INTO fines(uid,amount,reason,issuer,due) VALUES(?,?,?,?,datetime('now','+3 days'))",(target,amount,reason,u)).lastrowid if amount else None
            wid=db.execute('INSERT INTO warns(uid,issuer,reason,serious) VALUES(?,?,?,1)',(target,u,reason)).lastrowid if w else None
            db.execute('INSERT INTO discipline(uid,issuer,reason,photos,fine_id,warn_id) VALUES(?,?,?,?,?,?)',(target,u,reason,json.dumps(x['photos']),fid,wid))
        audit(u,f'Наказание {target}: {reason}'); await state.clear()
        await safe(bot,target,banner('ДИСЦИПЛИНАРНОЕ РЕШЕНИЕ')+f'\n⚠️ Причина: {reason}\n💰 Штраф: {rub(amount)}\n⚖️ Выговоры: {len(warnings(target))}/3'+('\nСрок оплаты: 3 дня.' if amount else ''))
        if w and len(warnings(target))>=3:
            for a_uid in {owner(),partner()}-{0}: await safe(bot,a_uid,f'⚠ {name(person(target))}: {len(warnings(target))}/3 выговоров. Требуется разбор.')
        return await screen(bot,u,'Наказание записано.',[back('admin')])
    if a=='broadcast':
        if await state.get_state()!='a:preview': return await screen(bot,u,'Черновик потерян. Создай объявление заново.',[back('admin')])
        x=await state.get_data(); await state.clear(); write('INSERT INTO news(body,photo,author) VALUES(?,?,?)',(x['body'],x['photo'],u)); n=0; total=0
        for p2 in allrows('SELECT uid FROM people'):
            total+=1; n+=bool(await safe(bot,p2['uid'],banner('НОВОСТИ СЕМЬИ')+'\n'+x['body'],x['photo'])); await asyncio.sleep(.06)
        audit(u,f'Рассылка {n}/{total}'); return await screen(bot,u,f'Доставлено: {n}/{total}.',[back('admin')])
    return await admin_home(bot,u)

@router.message(F.chat.type=='private',Command('admin','roster','import'))
async def legacy(m:Message,state:FSMContext,bot:Bot):
    u=m.from_user.id
    if not admin(u): return
    await state.clear(); cmd=m.text.split()[0].split('@')[0]
    if cmd=='/admin': await admin_home(bot,u)
    elif cmd=='/roster':
        if len(m.text.split())>1: await roster(bot,u,' '.join(m.text.split()[1:]))
        else: await form(bot,u,state,'a:roster','Вставь полный список статиков.')
    elif group():
        n=0
        for a in await bot.get_chat_administrators(group()):
            mat=re.fullmatch(r'#?([0-9]{1,14})',(getattr(a,'custom_title',None) or '').strip())
            if mat and not a.user.is_bot: n+=write('INSERT OR IGNORE INTO people(uid,gid,rank_since) VALUES(?,?,?)',(a.user.id,mat[1],now())).rowcount
        await screen(bot,u,f'Импортировано: {n}',[back('admin')])
    await drop(bot,u,m.message_id)
async def roster(bot,u,text):
    ids=text.split()
    if not ids or not all(re.fullmatch(r'#?[0-9]{1,14}',x) for x in ids): return await screen(bot,u,'Нужен список статиков через пробел.',[back('admin')])
    cur={x.lstrip('#') for x in ids}; rs=allrows('SELECT * FROM people'); linked={p['gid'] for p in rs}; missing=[p for p in rs if p['gid'] not in cur and not admin(p['uid'])]
    await screen(bot,u,f'В игре: {len(cur)}\nВ базе: {len(linked)}\nБез привязки: '+(', '.join(sorted(cur-linked)) or 'нет')+'\nЛишние привязки: '+str(len(missing)),[[(name(p),f'a:kickask:{p["uid"]}')] for p in missing[:35]]+[back('admin')])
@router.message(F.chat.type.in_({'group','supergroup'}),Command('del','kick'))
async def legacy_group(m:Message,bot:Bot):
    if m.chat.id!=group() or not m.from_user or not admin(m.from_user.id): return
    r=m.reply_to_message
    if not r or not r.from_user or r.sender_chat or r.from_user.is_bot: return
    target=r.from_user.id
    if admin(target): return
    if m.text.split()[0].split('@')[0]=='/del': await r.delete(); await drop(bot,m.chat.id,m.message_id)
    else: await safe(bot,m.from_user.id,'Подтверди исключение в админке.',rows=[[('Исключить',f'a:kickask:{target}')]])

@router.message(F.chat.type=='private')
async def input_msg(m:Message,state:FSMContext,bot:Bot):
    u=m.from_user.id; step=await state.get_state(); x=await state.get_data(); text=(m.text or m.caption or '').strip(); p=person(u)
    async def msg(t,rows=None): await screen(bot,u,t,rows or [back('admin' if step and step.startswith('a:') else 'home')]); await drop(bot,u,m.message_id)
    if step and step.startswith('a:') and not admin(u): return await home(bot,u,state)
    if step=='a:roleid' and u!=owner(): return await home(bot,u,state)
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
        if not m.photo: return await msg('Пришли фото или нажми «Отправить».',[[('Отправить','submit')],back()])
        photos=x.get('photos',[]); ph=m.photo[-1]
        if len(photos)<10 and not any(a['unique']==ph.file_unique_id for a in photos): photos.append({'file':ph.file_id,'unique':ph.file_unique_id})
        await state.update_data(photos=photos); await proof_screen(bot,u,state); return await drop(bot,u,m.message_id)
    if step=='contract':
        ids=list(dict.fromkeys(text.replace('#','').split()))
        if not p or not ids or p['gid'] not in ids or len(ids)>30 or any(not by_static(i) for i in ids): return await msg('Укажи статики зарегистрированных участников, включая свой.')
        t,amount=CONTRACTS[x['contract']]; share,rem=divmod(amount,len(ids))
        # Сохраняем состав и точные суммы. Остаток в 1 ₽ распределяется по порядку списка.
        targets=[{'uid':by_static(i)['uid'],'amount':share+int(j<rem)} for j,i in enumerate(ids)]
        await begin_case(bot,u,state,'reward',f'{t} · {rub(amount)}\n'+ '\n'.join(f'#{i}: {rub(targets[j]["amount"])}' for j,i in enumerate(ids)),ref=None)
        await state.update_data(targets=targets); return await drop(bot,u,m.message_id)
    if step and step.startswith('case:'):
        if not p or not text or len(text)>1800: return await msg('Нужен текст до 1800 символов.')
        k=step.split(':')[1]; photos=[{'file':m.photo[-1].file_id,'unique':m.photo[-1].file_unique_id}] if m.photo else []
        await begin_case(bot,u,state,k,text,ref=x.get('ref'),photos=photos); return await drop(bot,u,m.message_id)
    if step=='a:search' or step=='a:roleid':
        val=text.removeprefix('tg:').removeprefix('#');
        if not val.isdigit() or len(val)>18: return await msg('Введи корректный ID.')
        mode=x.get('mode','role'); p2=person(int(val)) if step=='a:roleid' or text.startswith('tg:') else by_static(val)
        if not p2: return await msg('Участник не найден.')
        await state.clear(); await admin_person(bot,u,state,mode,p2['uid']); return await drop(bot,u,m.message_id)
    if step=='a:level':
        target=x['target'];
        if founder(target) or not person(target) or not text.isdigit() or not 1<=int(text)<=9: return await msg('Допустим уровень 1–9 для обычного участника.')
        set_level(target,int(text)); audit(u,f'Уровень {target}: {text}'); await safe(bot,target,f'Твой уровень изменён на {text}/11.'); await state.clear(); return await msg('Уровень обновлён.')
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
        if r: write('UPDATE warns SET removed=CURRENT_TIMESTAMP,removed_by=?,removal_reason=? WHERE id=?',(u,text,r['id'])); await safe(bot,r['uid'],'Выговор снят: '+text); audit(u,f'Снят варн {r["id"]}')
        await state.clear(); return await msg('Готово.')
    if step=='a:waive':
        if not text: return await msg('Укажи причину.')
        r=one("SELECT * FROM fines WHERE id=? AND status IN ('active','checking')",(x['fid'],))
        if r:
            with db:
                db.execute("UPDATE fines SET status='cancelled' WHERE id=?",(r['id'],)); db.execute("UPDATE cases SET status='cancelled' WHERE ref=? AND kind IN ('payment','appeal','delay') AND status='pending'",(r['id'],))
            await safe(bot,r['uid'],f'Штраф #{r["id"]} отменён: '+text); audit(u,f'Отмена штрафа {r["id"]}: {text}')
        await state.clear(); return await msg('Готово.')
    if step=='a:reject':
        if not text: return await msg('Укажи причину отказа.')
        result=await decision(bot,u,x['cid'],False,text[:800]); await state.clear(); return await msg(result,[back('a:queue:0')])
    if step=='a:payout':
        val=text.replace(' ','');
        if not val.isdigit() or not 0<int(val)<=1000000000: return await msg('Введи сумму целым числом.')
        await form(bot,u,state,'a:payoutreason','Укажи основание начисления.',target=x['target'],amount=int(val)); return await drop(bot,u,m.message_id)
    if step=='a:payoutreason':
        if not text or len(text)>500 or not person(x['target']): return await msg('Укажи основание до 500 символов.')
        target=x['target']; pid=write('INSERT INTO payouts(uid,amount,reason,author) VALUES(?,?,?,?)',(target,x['amount'],text,u)).lastrowid; audit(u,f'Начисление #{pid}'); await safe(bot,target,f'Начислено {rub(x["amount"])}\n{text}'); await state.clear(); return await msg('Начисление записано.')
    if step=='a:news':
        if not text or len(text)>(1000 if m.photo else 4000): return await msg('Укажи текст объявления (до 1000 символов с фото или 4000 без фото).')
        photo=m.photo[-1].file_id if m.photo else None; await state.set_state('a:preview'); await state.update_data(body=text,photo=photo); await screen(bot,u,'📢 Предпросмотр\n'+text,[[('Разослать всем','a:broadcast')],back('admin')],photo); return await drop(bot,u,m.message_id)
    if step=='a:edit':
        if not text or len(text)>(950 if m.photo else 3600): return await msg('Введи текст до 3600 символов (950 с фото).')
        write('INSERT OR REPLACE INTO info(key,body,photo) VALUES(?,?,?)',(x['key'],text,m.photo[-1].file_id if m.photo else None)); audit(u,'Редактирование '+x['key']); await state.clear(); return await msg('Раздел обновлён.')
    if step=='a:roster':
        await roster(bot,u,text); await state.clear(); return await drop(bot,u,m.message_id)
    await home(bot,u,state); await drop(bot,u,m.message_id)

async def maintenance(bot):
    while True:
        try:
            expire_warns()
            for p in allrows("SELECT * FROM people WHERE nick='' AND NOT EXISTS(SELECT 1 FROM nick_notices n WHERE n.bot=? AND n.uid=people.uid)",(bot.id,)):
                if await safe(bot,p['uid'],'⚠ Необходимо обновить профиль! Укажи игровой ник на русском. Статик уже сохранён.',rows=[[('Указать ник','nick')]]): write('INSERT OR IGNORE INTO nick_notices VALUES(?,?)',(bot.id,p['uid']))
                await asyncio.sleep(.08)
            for f in allrows("SELECT * FROM fines WHERE status='active' AND reminded=0 AND due<=CURRENT_TIMESTAMP"):
                if await safe(bot,f['uid'],f'Срок оплаты штрафа #{f["id"]} истёк. Сумма: {rub(f["amount"])}. Открой раздел «Варны и штрафы».'): write('UPDATE fines SET reminded=1 WHERE id=?',(f['id'],))
        except Exception as e: log.error('Фоновая проверка: %s',details(e))
        await asyncio.sleep(3600)
@router.errors()
async def error(event):
    log.error('Ошибка %s: %s',type(event.exception).__name__,details(event.exception))
    upd=event.update; c=upd.callback_query; m=upd.message or (c.message if c else None)
    if m and m.chat.type=='private':
        try: await m.bot.send_message(m.chat.id,'Не удалось выполнить действие. Подробности в консоли. /menu — вернуться.')
        except TelegramAPIError: pass
    return True
def setting_exists_v3():
    return bool(one("SELECT 1 FROM sqlite_master WHERE type='table' AND name='menus'"))
async def main():
    if not setting_exists_v3():
        backup=DB_PATH.with_name(DB_PATH.name+'.before_v3')
        if DB_PATH.exists() and not backup.exists():
            with sqlite3.connect(backup) as dest: db.backup(dest)
    migrate(); token=BOT_TOKEN or getpass('Токен BotFather (ввод скрыт): ').strip()
    if not token: raise SystemExit('Токен не указан.')
    bot=Bot(token); dp=Dispatcher(storage=MemoryStorage(),events_isolation=SimpleEventIsolation()); dp.include_router(router)
    task=None
    try:
        me=await bot.get_me(); log.info('Запущен @%s · группа %s',me.username,group()); await bot.delete_webhook(drop_pending_updates=False)
        await bot.set_my_commands([BotCommand(command='start',description='Главное меню'),BotCommand(command='menu',description='Вернуться в меню'),BotCommand(command='cancel',description='Отменить действие'),BotCommand(command='joinlink',description='Ссылка на вступление')]); task=asyncio.create_task(maintenance(bot)); await dp.start_polling(bot,allowed_updates=dp.resolve_used_update_types(),close_bot_session=False)
    finally:
        if task:
            task.cancel(); await asyncio.gather(task,return_exceptions=True)
        await bot.session.close()
if __name__=='__main__':
    logging.basicConfig(level=logging.INFO,format='%(asctime)s %(levelname)s %(message)s'); asyncio.run(main())
