"""
Communable Bot - group bot with daily/weekly rewards, invites, moderation
and an image leaderboard (/race).

Setup:
  pip install python-telegram-bot==21.* pillow
  export BOT_TOKEN="123:ABC"        (from @BotFather)
  python communable_bot.py

Make the bot an ADMIN of the group (delete, restrict, invite users).
In @BotFather: /setprivacy -> Disable, so the bot can count messages.
"""
import os, io, time, sqlite3, asyncio, datetime as dt
from PIL import Image, ImageDraw, ImageFont
from telegram import Update, ChatPermissions
from telegram.ext import (Application, CommandHandler, MessageHandler,
                          ChatMemberHandler, ContextTypes, filters)

TOKEN = os.environ["BOT_TOKEN"]
RACE_NAME = "Communable RACE"
RULES = "1. Be respectful\n2. No spam or ads\n3. No scams"
DAILY, WEEKLY, INVITE_BONUS, MAX_WARNS = 100, 500, 50, 3

db = sqlite3.connect(os.environ.get("DB_FILE", "bot.db"), check_same_thread=False)
db.row_factory = sqlite3.Row
db.executescript("""
CREATE TABLE IF NOT EXISTS users(
  chat INT, uid INT, name TEXT, bal INT DEFAULT 0,
  last_d INT DEFAULT 0, last_w INT DEFAULT 0,
  msgs INT DEFAULT 0, rmsgs INT DEFAULT 0, invites INT DEFAULT 0,
  streak INT DEFAULT 0, last_day INT DEFAULT 0, warns INT DEFAULT 0,
  PRIMARY KEY(chat, uid));
CREATE TABLE IF NOT EXISTS links(link TEXT PRIMARY KEY, chat INT, uid INT);
CREATE TABLE IF NOT EXISTS races(chat INT PRIMARY KEY, ends INT);
CREATE TABLE IF NOT EXISTS race_ban(chat INT, uid INT, PRIMARY KEY(chat, uid));
""")


def get_user(chat, u):
    name = f"@{u.username}" if u.username else u.first_name
    db.execute("INSERT OR IGNORE INTO users(chat,uid,name) VALUES(?,?,?)",
               (chat, u.id, name))
    db.execute("UPDATE users SET name=? WHERE chat=? AND uid=?",
               (name, chat, u.id))
    db.commit()
    return db.execute("SELECT * FROM users WHERE chat=? AND uid=?",
                      (chat, u.id)).fetchone()


async def is_admin(update: Update, ctx: ContextTypes.DEFAULT_TYPE):
    m = await ctx.bot.get_chat_member(update.effective_chat.id,
                                      update.effective_user.id)
    return m.status in ("administrator", "creator")


def race_end(chat):
    r = db.execute("SELECT ends FROM races WHERE chat=?", (chat,)).fetchone()
    return r["ends"] if r and r["ends"] > time.time() else None


# ---------- message counting / streaks ----------
async def on_msg(update: Update, ctx: ContextTypes.DEFAULT_TYPE):
    u, chat = update.effective_user, update.effective_chat.id
    if not u or u.is_bot or u.id in (777000, 1087968824, 136817688):
        return
    if update.message and (update.message.sender_chat
                           or update.message.is_automatic_forward):
        return
    row = get_user(chat, u)
    today = dt.date.today().toordinal()
    streak = row["streak"]
    if row["last_day"] != today:
        streak = streak + 1 if row["last_day"] == today - 1 else 1
    banned = db.execute("SELECT 1 FROM race_ban WHERE chat=? AND uid=?",
                        (chat, u.id)).fetchone()
    inc_race = 1 if race_end(chat) and not banned else 0
    db.execute("""UPDATE users SET msgs=msgs+1, rmsgs=rmsgs+?, streak=?,
                  last_day=? WHERE chat=? AND uid=?""",
               (inc_race, streak, today, chat, u.id))
    db.commit()


# ---------- invites ----------
async def on_member(update: Update, ctx: ContextTypes.DEFAULT_TYPE):
    cm = update.chat_member
    if not cm:
        return
    joined = (cm.old_chat_member.status in ("left", "kicked")
              and cm.new_chat_member.status == "member")
    if joined and cm.invite_link:
        r = db.execute("SELECT uid FROM links WHERE link=?",
                       (cm.invite_link.invite_link,)).fetchone()
        if r:
            db.execute("""UPDATE users SET invites=invites+1, bal=bal+?
                          WHERE chat=? AND uid=?""",
                       (INVITE_BONUS, cm.chat.id, r["uid"]))
            db.commit()


async def mylink(update: Update, ctx: ContextTypes.DEFAULT_TYPE):
    chat, u = update.effective_chat.id, update.effective_user
    get_user(chat, u)
    r = db.execute("SELECT link FROM links WHERE chat=? AND uid=?",
                   (chat, u.id)).fetchone()
    if r:
        link = r["link"]
    else:
        inv = await ctx.bot.create_chat_invite_link(chat, name=f"u{u.id}")
        link = inv.invite_link
        db.execute("INSERT INTO links VALUES(?,?,?)", (link, chat, u.id))
        db.commit()
    await update.message.reply_text(f"Your invite link:\n{link}")


async def invites(update: Update, ctx: ContextTypes.DEFAULT_TYPE):
    row = get_user(update.effective_chat.id, update.effective_user)
    await update.message.reply_text(f"You have invited {row['invites']} people.")


# ---------- economy ----------
async def claim(update, period, amount, col, label):
    chat, u = update.effective_chat.id, update.effective_user
    row = get_user(chat, u)
    now = int(time.time())
    left = row[col] + period - now
    if left > 0:
        h, m = left // 3600, left % 3600 // 60
        return await update.message.reply_text(
            f"Already claimed. Come back in {h}h {m}m.")
    db.execute(f"UPDATE users SET bal=bal+?, {col}=? WHERE chat=? AND uid=?",
               (amount, now, chat, u.id))
    db.commit()
    await update.message.reply_text(
        f"{label} reward: +{amount}. Balance: {row['bal'] + amount}")


async def daily(update, ctx):
    await claim(update, 86400, DAILY, "last_d", "Daily")


async def weekly(update, ctx):
    await claim(update, 604800, WEEKLY, "last_w", "Weekly")


async def bal(update, ctx):
    row = get_user(update.effective_chat.id, update.effective_user)
    await update.message.reply_text(f"Balance: {row['bal']}")


async def mystats(update, ctx):
    r = get_user(update.effective_chat.id, update.effective_user)
    await update.message.reply_text(
        f"{r['name']}\nMessages: {r['msgs']}\nInvites: {r['invites']}\n"
        f"Streak: {r['streak']}d\nBalance: {r['bal']}\nWarns: {r['warns']}")


async def rules(update, ctx):
    await update.message.reply_text(RULES)


# ---------- race leaderboard image ----------
FONT_DIRS = ["", "/usr/share/fonts/truetype/dejavu/", "/usr/share/fonts/dejavu/",
             "/Library/Fonts/", "C:/Windows/Fonts/"]


def get_font(size, bold=False):
    names = ["DejaVuSans-Bold.ttf", "arialbd.ttf"] if bold else ["DejaVuSans.ttf", "arial.ttf"]
    for folder in FONT_DIRS:
        for n in names:
            try:
                return ImageFont.truetype(folder + n, size), False
            except OSError:
                pass
    try:  # Pillow >= 10.1 ships a scalable built-in font; fake bold with a stroke
        return ImageFont.load_default(size=size), bold
    except TypeError:
        return ImageFont.load_default(), False


def txt(d, xy, s, size, fill, bold=False, anchor="la"):
    f, fake = get_font(size, bold)
    w = (1 if size < 40 else 2) if fake else 0
    d.text(xy, s, font=f, fill=fill, anchor=anchor, stroke_width=w, stroke_fill=fill)


def paste_circle(img, im, x, y, size):
    im = im.resize((size, size))
    mask = Image.new("L", (size * 4, size * 4), 0)
    ImageDraw.Draw(mask).ellipse((0, 0, size * 4 - 1, size * 4 - 1), fill=255)
    img.paste(im, (x, y), mask.resize((size, size), Image.LANCZOS))


COLORS = [(231, 76, 60), (52, 152, 219), (155, 89, 182), (26, 188, 156),
          (230, 126, 34), (46, 204, 113), (241, 196, 15), (233, 30, 99)]


def avatar(img, d, av, row, x, y, size):
    if av is not None:
        paste_circle(img, av, x, y, size)
        return
    d.ellipse((x, y, x + size, y + size), fill=COLORS[row["uid"] % len(COLORS)])
    ch = row["name"].lstrip("@")[:1].upper() or "?"
    txt(d, (x + size // 2, y + size // 2), ch, size // 2, "white", True, "mm")


async def fetch_avatar(bot, uid):
    try:
        ph = await bot.get_user_profile_photos(uid, limit=1)
        if ph.total_count:
            f = await bot.get_file(ph.photos[0][0].file_id)
            data = await f.download_as_bytearray()
            return Image.open(io.BytesIO(bytes(data))).convert("RGB")
    except Exception:
        pass
    return None


def render_race(rows, me, me_rank, left, avs):
    W, ROW, STEP = 1000, 88, 100
    H = 164 + STEP * len(rows) + 130
    img = Image.new("RGB", (W, H))
    d = ImageDraw.Draw(img)
    for y in range(H):  # dark gradient background
        t = y / H
        d.line((0, y, W, y), fill=(int(10 + 16 * t), int(12 + 6 * t), int(26 + 26 * t)))

    # header
    d.rounded_rectangle((30, 24, 970, 140), 28, fill=(28, 32, 54), outline=(70, 78, 120), width=2)
    txt(d, (58, 36), RACE_NAME, 46, "white", True)
    d.ellipse((60, 103, 74, 117), fill=(80, 220, 130))
    txt(d, (88, 98), f"LIVE  ·  {left}", 22, (175, 182, 205))

    top = max([r["rmsgs"] for r in rows] + [1])
    acc = [(255, 205, 70), (205, 212, 230), (235, 150, 90)]
    bg = [(54, 46, 24), (42, 44, 58), (54, 40, 30)]
    y = 164
    for i, r in enumerate(rows):
        t3 = i < 3
        d.rounded_rectangle((40, y, 960, y + ROW), 22,
                            fill=bg[i] if t3 else (30, 34, 54),
                            outline=acc[i] if t3 else (48, 54, 80), width=2)
        d.ellipse((64, y + 20, 112, y + 68), fill=acc[i] if t3 else (48, 54, 80))
        txt(d, (88, y + 44), str(i + 1), 26, (20, 20, 20) if t3 else (225, 228, 240), True, "mm")
        avatar(img, d, avs.get(r["uid"]), r, 128, y + 14, 60)
        txt(d, (206, y + 12), r["name"][:22], 30, "white", True)
        txt(d, (206, y + 50), f"invites {r['invites']}", 19, (150, 158, 182))
        bar = 560 * r["rmsgs"] // top
        d.rounded_rectangle((206, y + 76, 766, y + 80), 2, fill=(46, 52, 78))
        d.rounded_rectangle((206, y + 76, 206 + max(bar, 6), y + 80), 2,
                            fill=acc[i] if t3 else (110, 150, 235))
        d.rounded_rectangle((790, y + 22, 936, y + 66), 22, fill=(20, 62, 48), outline=(70, 170, 120), width=2)
        txt(d, (863, y + 44), str(r["rmsgs"]), 28, (120, 240, 175), True, "mm")
        y += STEP

    # YOU row
    y += 6
    d.rounded_rectangle((40, y, 960, y + 96), 24, fill=(56, 40, 104), outline=(140, 110, 230), width=2)
    avatar(img, d, avs.get(me["uid"]), me, 62, y + 18, 60)
    txt(d, (140, y + 14), f"YOU  #{me_rank}", 30, "white", True)
    txt(d, (140, y + 56), f"inv {me['invites']}   ·   streak {me['streak']}d", 21, (200, 190, 240))
    d.rounded_rectangle((760, y + 26, 936, y + 70), 22, fill=(36, 26, 70), outline=(140, 110, 230), width=2)
    txt(d, (848, y + 48), f"{me['rmsgs']} msgs", 24, "white", True, "mm")

    buf = io.BytesIO()
    img.save(buf, "PNG")
    buf.seek(0)
    return buf


async def race(update: Update, ctx: ContextTypes.DEFAULT_TYPE):
    chat = update.effective_chat.id
    me = get_user(chat, update.effective_user)
    ends = race_end(chat)
    if not ends:
        return await update.message.reply_text("No race is running right now.")
    rows = db.execute("""SELECT * FROM users WHERE chat=? AND rmsgs>0
                         AND uid NOT IN (SELECT uid FROM race_ban WHERE chat=?)
                         ORDER BY rmsgs DESC LIMIT 9""", (chat, chat)).fetchall()
    rank = db.execute("""SELECT COUNT(*) c FROM users WHERE chat=? AND rmsgs>?
                         AND uid NOT IN (SELECT uid FROM race_ban WHERE chat=?)""",
                      (chat, me["rmsgs"], chat)).fetchone()["c"] + 1
    s = ends - int(time.time())
    left = f"{s // 86400}d {s % 86400 // 3600}h left"
    uids = list({r["uid"] for r in rows} | {me["uid"]})
    imgs = await asyncio.gather(*[fetch_avatar(ctx.bot, u) for u in uids])
    await update.message.reply_photo(
        render_race(rows, me, rank, left, dict(zip(uids, imgs))))


async def startrace(update, ctx):
    if not await is_admin(update, ctx):
        return
    days = int(ctx.args[0]) if ctx.args and ctx.args[0].isdigit() else 7
    chat = update.effective_chat.id
    db.execute("UPDATE users SET rmsgs=0 WHERE chat=?", (chat,))
    db.execute("INSERT OR REPLACE INTO races VALUES(?,?)",
               (chat, int(time.time()) + days * 86400))
    db.commit()
    await update.message.reply_text(f"Race started for {days} days. /race to view.")


async def endrace(update, ctx):
    if not await is_admin(update, ctx):
        return
    chat = update.effective_chat.id
    if not race_end(chat):
        return await update.message.reply_text("No race is running.")
    rows = db.execute("""SELECT name,rmsgs FROM users WHERE chat=? AND rmsgs>0
                         AND uid NOT IN (SELECT uid FROM race_ban WHERE chat=?)
                         ORDER BY rmsgs DESC LIMIT 3""", (chat, chat)).fetchall()
    db.execute("DELETE FROM races WHERE chat=?", (chat,))
    db.commit()
    medals = ["1st", "2nd", "3rd"]
    text = "Race ended!\n" + "\n".join(
        f"{medals[i]}: {r['name']} - {r['rmsgs']}" for i, r in enumerate(rows))
    await update.message.reply_text(text)


async def raceban(update, ctx):
    if not await is_admin(update, ctx):
        return
    t = await target(update)
    if t:
        db.execute("INSERT OR IGNORE INTO race_ban VALUES(?,?)",
                   (update.effective_chat.id, t.id))
        db.commit()
        await update.message.reply_text(f"{t.first_name} removed from the race.")


async def raceunban(update, ctx):
    if not await is_admin(update, ctx):
        return
    t = await target(update)
    if t:
        db.execute("DELETE FROM race_ban WHERE chat=? AND uid=?",
                   (update.effective_chat.id, t.id))
        db.commit()
        await update.message.reply_text(f"{t.first_name} can join the race again.")


# ---------- moderation ----------
async def target(update):
    m = update.message.reply_to_message
    if not m:
        await update.message.reply_text("Reply to a user's message with this command.")
        return None
    return m.from_user


async def warn(update, ctx):
    if not await is_admin(update, ctx):
        return
    t = await target(update)
    if not t:
        return
    chat = update.effective_chat.id
    get_user(chat, t)
    db.execute("UPDATE users SET warns=warns+1 WHERE chat=? AND uid=?", (chat, t.id))
    w = db.execute("SELECT warns FROM users WHERE chat=? AND uid=?",
                   (chat, t.id)).fetchone()["warns"]
    if w >= MAX_WARNS:
        db.execute("UPDATE users SET warns=0 WHERE chat=? AND uid=?", (chat, t.id))
        await ctx.bot.restrict_chat_member(
            chat, t.id, ChatPermissions(can_send_messages=False),
            until_date=int(time.time()) + 86400)
        await update.message.reply_text(f"{t.first_name} hit {MAX_WARNS} warns: muted 24h.")
    else:
        await update.message.reply_text(f"{t.first_name} warned ({w}/{MAX_WARNS}).")
    db.commit()


async def mute(update, ctx):
    if not await is_admin(update, ctx):
        return
    t = await target(update)
    if not t:
        return
    mins = int(ctx.args[0]) if ctx.args and ctx.args[0].isdigit() else 60
    await ctx.bot.restrict_chat_member(
        update.effective_chat.id, t.id, ChatPermissions(can_send_messages=False),
        until_date=int(time.time()) + mins * 60)
    await update.message.reply_text(f"{t.first_name} muted for {mins} min.")


async def ban(update, ctx):
    if not await is_admin(update, ctx):
        return
    t = await target(update)
    if t:
        await ctx.bot.ban_chat_member(update.effective_chat.id, t.id)
        await update.message.reply_text(f"{t.first_name} banned.")


async def report(update, ctx):
    t = await target(update)
    if not t:
        return
    admins = await ctx.bot.get_chat_administrators(update.effective_chat.id)
    tags = " ".join(f"@{a.user.username}" for a in admins
                    if a.user.username and not a.user.is_bot)
    await update.message.reply_text(f"Report on {t.first_name} sent. {tags}")


async def topspam(update, ctx):
    if not await is_admin(update, ctx):
        return
    rows = db.execute("""SELECT name,msgs FROM users WHERE chat=?
                         ORDER BY msgs DESC LIMIT 10""",
                      (update.effective_chat.id,)).fetchall()
    await update.message.reply_text("Top posters:\n" + "\n".join(
        f"{i + 1}. {r['name']} - {r['msgs']}" for i, r in enumerate(rows)))


def main():
    app = Application.builder().token(TOKEN).build()
    for name, fn in [("d", daily), ("w", weekly), ("bal", bal),
                     ("mystats", mystats), ("mylink", mylink),
                     ("invites", invites), ("rules", rules), ("race", race),
                     ("startrace", startrace), ("endrace", endrace),
                     ("raceban", raceban), ("raceunban", raceunban), ("warn", warn), ("mute", mute),
                     ("ban", ban), ("report", report), ("topspam", topspam)]:
        app.add_handler(CommandHandler(name, fn))
    app.add_handler(ChatMemberHandler(on_member, ChatMemberHandler.CHAT_MEMBER))
    app.add_handler(MessageHandler(filters.ChatType.GROUPS & ~filters.COMMAND, on_msg))
    asyncio.set_event_loop(asyncio.new_event_loop())
    app.run_polling(allowed_updates=Update.ALL_TYPES)


if __name__ == "__main__":
    main()
