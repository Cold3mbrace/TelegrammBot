import os
import re
import json
import time
import secrets
import sqlite3
import urllib.request
import urllib.error
from pathlib import Path
from getpass import getpass

os.chdir(Path(__file__).resolve().parent)
db = sqlite3.connect("family.db")
db.executescript("""
CREATE TABLE IF NOT EXISTS settings(k TEXT PRIMARY KEY,v TEXT);
CREATE TABLE IF NOT EXISTS people(uid INTEGER PRIMARY KEY,gid TEXT UNIQUE);
CREATE TABLE IF NOT EXISTS applications(uid INTEGER PRIMARY KEY,gid TEXT,revision TEXT);
""")
def setting(key, default=""):
    row = db.execute("SELECT v FROM settings WHERE k=?", (key,)).fetchone()
    return row[0] if row else default

def save(key, val):
    with db:
        db.execute("INSERT OR REPLACE INTO settings VALUES(?,?)", (key,str(val)))

def api(method, **params):
    url = "https://api.telegram.org/bot" + token + "/" + method
    req = urllib.request.Request(url, json.dumps(params).encode(), {"Content-Type":"application/json"})
    try:
        with urllib.request.urlopen(req, timeout=45) as response:
            return json.load(response)["result"]
    except urllib.error.HTTPError as error:
        raise ValueError(json.load(error).get("description","Ошибка Telegram")) from None

def send(chat, text, buttons=None):
    args = {"chat_id":chat,"text":text}
    if buttons:
        args["reply_markup"] = {"inline_keyboard":[buttons]}
    return api("sendMessage", **args)

def button(label, data):
    return {"text":label,"callback_data":data}

def handle(update):
    group = int(setting("group","0"))
    owner = int(setting("owner","0"))
    managers = {owner, int(setting("partner","0"))} - {0}
    def notify(text, buttons=None):
        for manager in managers:
            try:
                send(manager, text, buttons)
            except ValueError as err:
                print("Уведомление администратору:", err, flush=True)

    def member(uid):
        return api("getChatMember", chat_id=group,user_id=uid)
    cb = update.get("callback_query")
    if cb:
        actor = cb["from"]["id"]
        if actor not in managers:
            return
        api("answerCallbackQuery",callback_query_id=cb["id"])
        action, raw, revision = cb["data"].split("/")
        uid = int(raw)
        if action == "kick":
            if revision != setting("audit"):
                return send(actor,"Сверка устарела. Пришли свежий список.")
            row = db.execute("SELECT gid FROM people WHERE uid=?", (uid,)).fetchone()
            if not row or row[0] in setting("roster").split() or uid in managers:
                return
            status = member(uid)["status"]
            if status in ("administrator","creator"):
                return send(actor,"Сначала сними админку у этого игрока.")
            if status == "member" or status == "restricted":
                api("unbanChatMember",chat_id=group,user_id=uid,only_if_banned=False)
            with db:
                db.execute("DELETE FROM people WHERE uid=?", (uid,))
            return send(actor,"Участник удалён из списка.")
        row = db.execute("SELECT gid FROM applications WHERE uid=? AND revision=?", (uid,revision)).fetchone()
        if not row:
            return send(actor,"Эта заявка уже закрыта или обновлена.")
        gid = row[0]
        if action == "yes":
            existing = db.execute("SELECT uid FROM people WHERE gid=?", (gid,)).fetchone()
            if existing and existing[0] != uid:
                return send(actor,"Этот игровой ID уже закреплён за другим участником.")
            if member(uid)["status"] not in ("member","restricted","administrator","creator"):
                api("approveChatJoinRequest",chat_id=group,user_id=uid)
            with db:
                db.execute("INSERT OR REPLACE INTO people VALUES(?,?)",(uid,gid))
            api("setChatMemberTag",chat_id=group,user_id=uid,tag="#"+gid)
        else:
            api("declineChatJoinRequest",chat_id=group,user_id=uid)
        with db:
            db.execute("DELETE FROM applications WHERE uid=?", (uid,))
        return send(actor,"Готово.")
    request = update.get("chat_join_request")
    if request and request["chat"]["id"] == group:
        uid = request["from"]["id"]
        row = db.execute("SELECT gid,revision FROM applications WHERE uid=?", (uid,)).fetchone()
        if row:
            gid, rev = row
            notify(f'{request["from"]["first_name"]} · игровой #{gid}\nПодтверди принадлежность ID в игре.',[button("Принять",f"yes/{uid}/{rev}"),button("Отклонить",f"no/{uid}/{rev}")])
        else:
            notify(f"Заявка без игрового ID. Попроси игрока открыть @{me['username']}, отправить ID и повторно подать заявку.")
        return
    msg = update.get("message",{})
    body = msg.get("text","").strip()
    if not body:
        return
    chat = msg["chat"]["id"]
    uid = msg["from"]["id"]
    cmd = body.split()[0].split("@")[0]
    if cmd == "/connect" and chat < 0 and not group:
        if api("getChatMember",chat_id=chat,user_id=uid)["status"] != "creator":
            return
        if body.split()[1:] != [setting("code")]:
            return
        link = api("createChatInviteLink",chat_id=chat,creates_join_request=True,name="SOKOLENOK")
        save("link",link["invite_link"])
        save("owner",uid)
        save("group",chat)
        return send(chat,"Подключено. Владелец, открой бота в личке и нажми Старт.")
    if chat == group and uid in managers and cmd in ("/partner", "/del", "/kick"):
        reply = msg.get("reply_to_message", {})
        target = reply.get("from", {})
        if not target or target.get("is_bot") or reply.get("sender_chat"):
            return send(chat, "Отправь команду ответом на сообщение самого участника.")
        target_id = target["id"]
        if cmd == "/partner":
            if uid != owner:
                return send(chat, "Второго руководителя назначает владелец.")
            if target_id == owner:
                return send(chat, "Выбери сообщение второго руководителя.")
            save("partner", target_id)
            return send(chat, "Доступ выдан. Открой бота в личке и нажми Старт для получения заявок.")
        if target_id in managers or member(target_id)["status"] in ("administrator","creator"):
            return send(chat, "Это сообщение руководителя или администратора.")
        if cmd == "/del":
            return api("deleteMessage", chat_id=group, message_id=reply["message_id"])
        api("unbanChatMember", chat_id=group, user_id=target_id, only_if_banned=False)
        with db:
            db.execute("DELETE FROM people WHERE uid=?", (target_id,))
            db.execute("DELETE FROM applications WHERE uid=?", (target_id,))
        return send(chat, "Участник удалён.")
    if chat == group and uid in managers and cmd == "/admin":
        return send(chat, "Ответь на сообщение игрока: /del — удалить сообщение, /kick — убрать игрока. Сверка и заявки доступны в личке.")
    if chat != uid:
        return
    if not group:
        return send(uid,"Сначала владелец подключает группу.")
    if uid in managers and cmd == "/import":
        count = 0
        for admin in api("getChatAdministrators",chat_id=group):
            match = re.fullmatch(r"#?([0-9]+)",admin.get("custom_title","").strip())
            if match:
                with db:
                    count += db.execute("INSERT OR IGNORE INTO people VALUES(?,?)",(admin["user"]["id"],match[1])).rowcount
        return send(uid,f"Добавлено привязок из подписей: {count}.")
    if uid in managers and cmd == "/roster":
        ids = body.split()[1:]
        if not ids or not all(re.fullmatch(r"#?[0-9]+",i) for i in ids):
            return send(uid,"Пришли полный список одной строкой, например /roster 12878 12869 23510")
        roster = {i.lstrip("#") for i in ids}
        rev = secrets.token_hex(4)
        save("audit",rev)
        save("roster"," ".join(roster))
        missing = [(u,g) for u,g in db.execute("SELECT uid,gid FROM people") if g not in roster and u not in managers]
        send(uid,f"В списке игры {len(roster)}. Отсутствуют среди привязанных: {len(missing)}.")
        for u,g in missing:
            send(uid,"В списке нет #"+g,[button("Убрать из чата",f"kick/{u}/{rev}")])
        return
    if uid in managers:
        return send(uid,"В группе /admin — команды модерации.\n/import — считать ID из админских подписей.\n/roster и полный список ID через пробел — сверить состав.\nНовичкам давай ссылку https://t.me/"+me["username"])
    if not re.fullmatch(r"#?[0-9]{1,14}",body):
        return send(uid,"Отправь свой игровой ID цифрами, например 12869.")
    if db.execute("SELECT 1 FROM people WHERE uid=?",(uid,)).fetchone():
        return send(uid,"Твой ID уже привязан. Для изменений напиши владельцу.")
    with db:
        db.execute("INSERT OR REPLACE INTO applications VALUES(?,?,?)",(uid,body.lstrip("#"),secrets.token_hex(4)))
    send(uid,"Теперь нажми «Подать заявку» по ссылке "+setting("link"))

if __name__ == "__main__":
    token = os.environ.get("BOT_TOKEN") or setting("token") or getpass("Вставь токен от @BotFather и нажми Enter (ввод скрыт): ").strip()
    me = api("getMe")
    if not os.environ.get("BOT_TOKEN"):
        save("token",token)
    if not setting("group"):
        save("code",secrets.token_hex(4))
        print("Владелец группы, отправь в семейный чат: /connect@"+me["username"],setting("code"),flush=True)
    print("Бот работает. Окно можно свернуть.",flush=True)
    while True:
        try:
            for update in api("getUpdates",offset=int(setting("offset","0")),timeout=25,allowed_updates=["message","callback_query","chat_join_request"]):
                try:
                    handle(update)
                except (ValueError,sqlite3.IntegrityError) as err:
                    print("Ошибка операции:",err,flush=True)
                    if update.get("callback_query") and setting("owner"):
                        send(update["callback_query"]["from"]["id"],"Telegram: "+str(err)+". После исправления нажми кнопку ещё раз.")
                save("offset",update["update_id"]+1)
        except (OSError,ValueError) as err:
            print("Повтор подключения:",type(err).__name__,flush=True)
            time.sleep(5)
