"""Telegram search bot: indexes public channels/groups and returns post links.

pip install telethon
Env vars: API_ID, API_HASH (my.telegram.org), BOT_TOKEN (@BotFather), ADMIN_ID (your user id)
SESSION (make it with login.py). Run: python bot.py
Admin: /add @channel, /remove @channel      Users: send any words, /report <link>
"""
import asyncio
import html
import os
import re
import secrets
import sqlite3

from telethon import Button, TelegramClient, errors, events, utils
from telethon.sessions import StringSession
from telethon.tl.functions.channels import GetFullChannelRequest
from telethon.tl.types import Channel, MessageEntityTextUrl, MessageEntityUrl

PER_PAGE = 10
POLL_SECONDS = 300

# Safety filter. Add your own words to blocklist.txt, one per line.
WORDS = ["plkn", "dikldks", "kskdod", "sisodiya", "skdkskxn", "dkdnd", "dkdkd",
         "idid", "djdj", "kdkd", "fkfk", "xndjdkk", "dkdkxl"]
if os.path.exists("blocklist.txt"):
    with open("blocklist.txt", encoding="utf-8") as fh:
        WORDS += [w.strip() for w in fh if w.strip()]
BLOCKED = re.compile("|".join(map(re.escape, WORDS)), re.I)

KINDS = {"all": "🔍 All", "video": "🎬 Video", "photo": "🖼 Photo", "file": "📄 File",
         "audio": "🎵 Audio", "link": "🔗 Link", "text": "💬 Text"}

db = sqlite3.connect("index.db")
# The trigram tokenizer matches parts of words and works for Chinese, Hindi, etc.
db.executescript("""
CREATE TABLE IF NOT EXISTS channels(id INTEGER PRIMARY KEY, username TEXT, last_id INTEGER DEFAULT 0);
CREATE TABLE IF NOT EXISTS posts(id INTEGER PRIMARY KEY, chat_id INTEGER, msg_id INTEGER,
  topic_id INTEGER, kind TEXT, duration INTEGER, date INTEGER, text TEXT, UNIQUE(chat_id, msg_id));
CREATE VIRTUAL TABLE IF NOT EXISTS fts USING fts5(text, content='posts', content_rowid='id', tokenize='trigram');
CREATE TRIGGER IF NOT EXISTS ai AFTER INSERT ON posts BEGIN
  INSERT INTO fts(rowid, text) VALUES (new.id, new.text); END;
CREATE TRIGGER IF NOT EXISTS ad AFTER DELETE ON posts BEGIN
  INSERT INTO fts(fts, rowid, text) VALUES ('delete', old.id, old.text); END;
CREATE TRIGGER IF NOT EXISTS au AFTER UPDATE ON posts BEGIN
  INSERT INTO fts(fts, rowid, text) VALUES ('delete', old.id, old.text);
  INSERT INTO fts(rowid, text) VALUES (new.id, new.text); END;
""")

user = bot = lock = None
searches = {}  # short key -> query (button data is limited to 64 bytes)


def kind_of(m):
    if m.web_preview:
        return "link"
    if m.video:
        return "video"
    if m.photo:
        return "photo"
    if m.audio or m.voice:
        return "audio"
    if m.document:
        return "file"
    if any(isinstance(e, (MessageEntityUrl, MessageEntityTextUrl)) for e in m.entities or []):
        return "link"
    return "text"


def save(chat_id, m):
    """Index one message. Returns False if the safety filter blocked it."""
    f = None if m.web_preview else m.file
    parts = [m.raw_text, f and f.name, f and f.title, f and f.performer]
    text = " ".join(p for p in parts if p).strip()
    blocked = bool(BLOCKED.search(text) or m.restriction_reason)
    if blocked or not text:
        db.execute("DELETE FROM posts WHERE chat_id=? AND msg_id=?", (chat_id, m.id))
        return not blocked
    r = m.reply_to
    topic = None
    if r and getattr(r, "forum_topic", False):
        topic = r.reply_to_top_id or r.reply_to_msg_id
    db.execute(
        "INSERT INTO posts(chat_id,msg_id,topic_id,kind,duration,date,text) VALUES(?,?,?,?,?,?,?) "
        "ON CONFLICT(chat_id,msg_id) DO UPDATE SET text=excluded.text, kind=excluded.kind, "
        "duration=excluded.duration",
        (chat_id, m.id, topic, kind_of(m), int(f.duration) if f and f.duration else None,
         int(m.date.timestamp()), text))
    return True


def remove(chat_id):
    db.execute("DELETE FROM posts WHERE chat_id=?", (chat_id,))
    db.execute("DELETE FROM channels WHERE id=?", (chat_id,))
    db.commit()


async def sync(chat_id):
    """Fetch everything newer than what is already indexed."""
    async with lock:
        row = db.execute("SELECT last_id, username FROM channels WHERE id=?", (chat_id,)).fetchone()
        if not row:
            return
        total = blocked = 0
        async for m in user.iter_messages(row[1], min_id=row[0], reverse=True):
            total += 1
            blocked += not save(chat_id, m)
            db.execute("UPDATE channels SET last_id=? WHERE id=?", (m.id, chat_id))
            if total % 200 == 0:
                db.commit()
        db.commit()
        if blocked > 10 and blocked > total * 0.05:
            remove(chat_id)
            return "removed"


async def add_channel(name):
    e = await user.get_entity(name)
    about = (await user(GetFullChannelRequest(e))).full_chat.about
    chat_id = utils.get_peer_id(e)
    db.execute("INSERT OR IGNORE INTO channels(id,username) VALUES(?,?)", (chat_id, e.username))
    db.commit()
    return chat_id


def search(q, kind, page):
    terms = q.split()[:8]
    long_terms = [t for t in terms if len(t) >= 3]
    sql = "FROM posts p JOIN channels c ON c.id=p.chat_id "
    where, args = [], []
    if long_terms:
        sql += "JOIN fts ON fts.rowid=p.id "
        where.append("fts MATCH ?")
        args.append(" AND ".join('"%s"' % t.replace('"', '""') for t in long_terms))
    for t in terms:
        if len(t) < 3:  # too short for trigrams
            where.append("p.text LIKE ? ESCAPE '\\'")
            args.append("%" + re.sub(r"([%_\\])", r"\\\1", t) + "%")
    if kind != "all":
        where.append("p.kind=?")
        args.append(kind)
    sql += "WHERE " + " AND ".join(where)
    total = db.execute("SELECT count(*) " + sql, args).fetchone()[0]
    order = "bm25(fts), p.date DESC" if long_terms else "p.date DESC"
    rows = db.execute(
        f"SELECT c.username,p.msg_id,p.topic_id,p.kind,p.duration,p.text {sql} "
        f"ORDER BY {order} LIMIT ? OFFSET ?", args + [PER_PAGE, page * PER_PAGE]).fetchall()
    return total, rows


def render(key, q, kind, page):
    total, rows = search(q, kind, page)
    lines = [f"🔎 <b>{html.escape(q)}</b>: {total} results"]
    for username, msg_id, topic, k, dur, text in rows:
        link = f"https://t.me/{username}/" + (f"{topic}/" if topic else "") + str(msg_id)
        length = f"[{dur // 60}:{dur % 60:02}] " if dur else ""
        title = html.escape(" ".join(text.split())[:60])
        lines.append(f'{KINDS[k].split()[0]} {length}<a href="{link}">{title}</a>')
    filters = [Button.inline(("✅ " if k == kind else "") + label, f"{key}:{k}:0")
               for k, label in KINDS.items()]
    keyboard = [filters[:4], filters[4:]]
    nav = []
    if page:
        nav.append(Button.inline("◀️ Prev", f"{key}:{kind}:{page - 1}"))
    if (page + 1) * PER_PAGE < total:
        nav.append(Button.inline("Next ▶️", f"{key}:{kind}:{page + 1}"))
    if nav:
        keyboard.append(nav)
    return "\n".join(lines), keyboard


async def on_message(event):
    text = event.raw_text.strip()
    cmd, _, arg = text.partition(" ")
    admin = event.sender_id == ADMIN_ID
    if cmd == "/start":
        await event.reply("Send me words to search for.")
    elif cmd == "/report" and arg:
        await bot.send_message(ADMIN_ID, f"⚠️ Report from {event.sender_id}: {arg}", parse_mode=None)
        await event.reply("Thanks, sent to the admin.")
                 elif cmd == "/list" and admin:
        rows = db.execute("SELECT id, username FROM channels").fetchall()
        names = [f"@{u}" if u else f"no username ({i})" for i, u in rows]
        text = "\n".join(names) or "No channels indexed."
        for start in range(0, len(text), 4000):
            await event.reply(text[start:start + 4000], parse_mode=None)
    elif cmd == "/add" and admin and arg:
        try:
            chat_id = await add_channel(arg)
        except Exception as e:
            return await event.reply(f"❌ {e}")
        await event.reply("Indexing. Large channels take a while.")
        result = await sync(chat_id)
        await save_backup()
        await event.reply("🚫 Removed: too much blocked content" if result else "✅ Indexed")
    elif cmd == "/remove" and admin and arg:
        name = arg.rstrip("/").split("/")[-1].lstrip("@").lower()
        row = db.execute("SELECT id FROM channels WHERE lower(username)=?", (name,)).fetchone()
        if row:
            remove(row[0])
            await save_backup()
        await event.reply("Removed." if row else "Not in the index.")
    elif text and not text.startswith("/"):
        if BLOCKED.search(text):
            return await event.reply("That search isn't supported.")
        key = secrets.token_hex(4)
        searches[key] = text[:100]
        if len(searches) > 5000:
            searches.pop(next(iter(searches)))
        msg, keyboard = render(key, searches[key], "all", 0)
        await event.reply(msg, buttons=keyboard, parse_mode="html", link_preview=False)


async def on_button(event):
    key, kind, page = event.data.decode().split(":")
    if key not in searches:
        return await event.answer("Search expired, send it again.", alert=True)
    msg, keyboard = render(key, searches[key], kind, int(page))
    try:
        await event.edit(msg, buttons=keyboard, parse_mode="html", link_preview=False)
    except errors.MessageNotModifiedError:
        pass
    await event.answer()


# Live updates arrive for channels the indexing account has joined.
async def on_post(event):
    if db.execute("SELECT 1 FROM channels WHERE id=?", (event.chat_id,)).fetchone():
        save(event.chat_id, event.message)
        db.commit()


async def on_delete(event):
    if event.chat_id:
        db.executemany("DELETE FROM posts WHERE chat_id=? AND msg_id=?",
                       [(event.chat_id, i) for i in event.deleted_ids])
        db.commit()


async def poll():
    while True:
        for (chat_id,) in db.execute("SELECT id FROM channels").fetchall():
            try:
                await sync(chat_id)
            except Exception as e:
                print("Sync failed:", chat_id, e)
        await asyncio.sleep(POLL_SECONDS)


# Render's free disk is wiped on restart, so the index is kept in Saved Messages.
async def restore():
    async for m in user.iter_messages("me", search="bot-backup", limit=1):
        await m.download_media(file="backup.db")
        src = sqlite3.connect("backup.db")
        src.backup(db)
        src.close()


async def save_backup():
    async with backup_lock:
        db.commit()
        dst = sqlite3.connect("backup.db")
        db.backup(dst)
        dst.close()
        new = await user.send_file("me", "backup.db", caption="bot-backup")
        async for old in user.iter_messages("me", search="bot-backup", max_id=new.id):
            await old.delete()


async def backup_loop():
    saved = db.total_changes
    while True:
        await asyncio.sleep(1800)
        if db.total_changes != saved:
            saved = db.total_changes
            try:
                await save_backup()
            except Exception as e:
                print("Backup failed:", e)


async def health(reader, writer):
    await reader.read(1024)
    writer.write(b"HTTP/1.1 200 OK\r\nContent-Length: 2\r\nConnection: close\r\n\r\nok")
    await writer.drain()
    writer.close()


async def main():
    global user, bot, lock, backup_lock
    api_id, api_hash = int(os.environ["API_ID"]), os.environ["API_HASH"]
    lock, backup_lock = asyncio.Lock(), asyncio.Lock()
    server = await asyncio.start_server(health, "0.0.0.0", int(os.environ.get("PORT", 10000)))
    # Lets the old copy stop during a redeploy: one session must not run twice.
    await asyncio.sleep(int(os.environ.get("START_DELAY", 120)))
    user = TelegramClient(StringSession(os.environ["SESSION"]), api_id, api_hash, flood_sleep_threshold=86400)
    bot = TelegramClient(StringSession(), api_id, api_hash)
    await user.start()
    await restore()
    await bot.start(bot_token=os.environ["BOT_TOKEN"])
    bot.add_event_handler(on_message, events.NewMessage(incoming=True, func=lambda e: e.is_private))
    bot.add_event_handler(on_button, events.CallbackQuery())
    user.add_event_handler(on_post, events.NewMessage())
    user.add_event_handler(on_post, events.MessageEdited())
    user.add_event_handler(on_delete, events.MessageDeleted())
    tasks = [asyncio.create_task(poll()), asyncio.create_task(backup_loop())]
    await asyncio.gather(user.run_until_disconnected(), bot.run_until_disconnected())


ADMIN_ID = int(os.environ.get("ADMIN_ID", 0))

if __name__ == "__main__":
    asyncio.run(main())
