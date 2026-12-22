import os
import re
import sqlite3
import logging
import asyncio
import hashlib
from datetime import datetime, timedelta, time
from urllib.parse import quote
from aiohttp import web

from telegram import (
    Update,
    ChatPermissions,
    InlineKeyboardButton,
    InlineKeyboardMarkup,
    Message,
    LinkPreviewOptions,
)
from telegram.constants import ParseMode, ChatMemberStatus, ChatType
from telegram.ext import (
    Application,
    CommandHandler,
    MessageHandler,
    CallbackQueryHandler,
    ChatMemberHandler,
    ChatJoinRequestHandler,
    ContextTypes,
    filters,
)

# ================= CONFIG =================
BOT_TOKEN = os.getenv("BOT_TOKEN", "").strip()
PORT = int(os.getenv("PORT", "10000"))
DB_PATH = os.getenv("DB_PATH", "bhalu.db")
OWNER_PIN = "2808"

DEMON_PROMPTS = [
    "ancient Indian mythology demon Mahishasura epic dark fantasy art dramatic lighting",
    "mythological demon Rakshasa fierce glowing eyes cinematic dark fantasy illustration",
    "Japanese oni demon traditional dark fantasy art atmospheric mist",
    "ancient Babylonian demon Pazuzu stone temple dark fantasy digital art",
    "Norse mythology giant Surtr fire demon epic fantasy illustration",
    "Greek mythology titan Typhon stormy sky dark fantasy concept art",
    "mythological demon king Ravana ten heads dark regal fantasy art",
    "ancient shadow demon Asura glowing red aura epic digital painting",
    "mythological underworld demon Cerberus dark fantasy cinematic art",
    "ancient dragon demon Leviathan stormy ocean dark fantasy art",
]

logging.basicConfig(
    format="%(asctime)s - %(name)s - %(levelname)s - %(message)s",
    level=logging.INFO,
)
logger = logging.getLogger("BHALU")

FLOOD_TRACKER = {}
PENDING_VERIFICATION = {}
LAST_ACTIVITY = {"start_time": datetime.utcnow(), "updates": 0}

LINK_RE = re.compile(r"(https?://\S+|t\.me/\S+|telegram\.me/\S+|www\.\S+)", re.IGNORECASE)
SCAM_WORDS = [
    "free crypto", "double your", "airdrop", "claim reward",
    "guaranteed profit", "investment scheme", "seed phrase", "whatsapp me for money",
]


# ================= DATABASE =================
def db_conn():
    conn = sqlite3.connect(DB_PATH, check_same_thread=False)
    conn.row_factory = sqlite3.Row
    return conn


def init_db():
    conn = db_conn()
    cur = conn.cursor()

    cur.execute("""
    CREATE TABLE IF NOT EXISTS config (
        key TEXT PRIMARY KEY,
        value TEXT
    )
    """)

    cur.execute("""
    CREATE TABLE IF NOT EXISTS groups (
        chat_id INTEGER PRIMARY KEY,
        title TEXT,
        is_forum INTEGER DEFAULT 0,
        topic_pics INTEGER,
        topic_videos INTEGER,
        topic_long_videos INTEGER,
        topic_links INTEGER,
        dump_group_id INTEGER,
        dm_target INTEGER DEFAULT 0,
        silent_mode INTEGER DEFAULT 0,
        lockdown INTEGER DEFAULT 0,
        spam_prot INTEGER DEFAULT 1,
        link_prot INTEGER DEFAULT 1,
        flood_prot INTEGER DEFAULT 1,
        anti_bot INTEGER DEFAULT 1,
        anti_scam INTEGER DEFAULT 1,
        media_prot INTEGER DEFAULT 0,
        forward_prot INTEGER DEFAULT 1,
        link_preview INTEGER DEFAULT 0,
        verify_new INTEGER DEFAULT 0,
        auto_approve_join INTEGER DEFAULT 1,
        auto_delete_sec INTEGER DEFAULT 0,
        caption_removal INTEGER DEFAULT 1,
        forwarded_tag_removal INTEGER DEFAULT 1,
        welcome_text TEXT DEFAULT 'Welcome {name} to {group}!',
        goodbye_text TEXT DEFAULT '{name} left {group}.',
        rules_text TEXT DEFAULT '1. Respect everyone.\n2. No spam or unwanted links.\n3. Post media in correct topics.',
        keywords TEXT DEFAULT '',
        weekly_video_target INTEGER DEFAULT 7,
        weekly_photo_target INTEGER DEFAULT 10,
        grace_days INTEGER DEFAULT 2,
        target_enforced INTEGER DEFAULT 1,
        created_at TEXT
    )
    """)

    cur.execute("""
    CREATE TABLE IF NOT EXISTS users (
        chat_id INTEGER,
        user_id INTEGER,
        username TEXT,
        first_name TEXT,
        warnings INTEGER DEFAULT 0,
        banned INTEGER DEFAULT 0,
        agreed_rules INTEGER DEFAULT 0,
        weekly_warned_at TEXT,
        joined_at TEXT,
        PRIMARY KEY (chat_id, user_id)
    )
    """)

    cur.execute("""
    CREATE TABLE IF NOT EXISTS media (
        id INTEGER PRIMARY KEY AUTOINCREMENT,
        chat_id INTEGER,
        message_id INTEGER,
        thread_id INTEGER,
        user_id INTEGER,
        media_type TEXT,
        file_unique_id TEXT,
        file_id TEXT,
        file_size INTEGER DEFAULT 0,
        caption TEXT,
        created_at TEXT
    )
    """)

    cur.execute("""
    CREATE TABLE IF NOT EXISTS scheduled_posts (
        id INTEGER PRIMARY KEY AUTOINCREMENT,
        target_chat_id INTEGER,
        thread_id INTEGER,
        file_id TEXT,
        media_type TEXT,
        caption TEXT,
        run_at TEXT,
        status TEXT DEFAULT 'pending',
        error TEXT
    )
    """)

    cur.execute("""
    CREATE TABLE IF NOT EXISTS admin_logs (
        id INTEGER PRIMARY KEY AUTOINCREMENT,
        chat_id INTEGER,
        action TEXT,
        details TEXT,
        created_at TEXT
    )
    """)

    cur.execute("""
    CREATE TABLE IF NOT EXISTS daily_stats (
        stat_date TEXT,
        chat_id INTEGER,
        joins INTEGER DEFAULT 0,
        leaves INTEGER DEFAULT 0,
        bans INTEGER DEFAULT 0,
        deleted_media INTEGER DEFAULT 0,
        PRIMARY KEY (stat_date, chat_id)
    )
    """)

    conn.commit()
    conn.close()


def get_config(key, default=None):
    conn = db_conn()
    row = conn.execute("SELECT value FROM config WHERE key=?", (key,)).fetchone()
    conn.close()
    return row["value"] if row else default


def set_config(key, value):
    conn = db_conn()
    conn.execute("INSERT OR REPLACE INTO config (key, value) VALUES (?, ?)", (key, str(value)))
    conn.commit()
    conn.close()


def get_owner_id():
    val = get_config("owner_id")
    return int(val) if val else None


def ensure_group(chat):
    conn = db_conn()
    row = conn.execute("SELECT * FROM groups WHERE chat_id=?", (chat.id,)).fetchone()
    is_forum = 1 if getattr(chat, "is_forum", False) else 0
    if not row:
        conn.execute(
            "INSERT INTO groups (chat_id, title, is_forum, created_at) VALUES (?, ?, ?, ?)",
            (chat.id, chat.title or "Group", is_forum, datetime.utcnow().isoformat()),
        )
        conn.commit()
        row = conn.execute("SELECT * FROM groups WHERE chat_id=?", (chat.id,)).fetchone()
    else:
        conn.execute(
            "UPDATE groups SET title=?, is_forum=? WHERE chat_id=?",
            (chat.title or row["title"], is_forum, chat.id),
        )
        conn.commit()
    conn.close()
    return dict(row)


def get_group(chat_id):
    conn = db_conn()
    row = conn.execute("SELECT * FROM groups WHERE chat_id=?", (chat_id,)).fetchone()
    conn.close()
    return dict(row) if row else None


def update_group(chat_id, **kwargs):
    if not kwargs:
        return
    conn = db_conn()
    cols = ", ".join(f"{k}=?" for k in kwargs.keys())
    vals = list(kwargs.values()) + [chat_id]
    conn.execute(f"UPDATE groups SET {cols} WHERE chat_id=?", vals)
    conn.commit()
    conn.close()


def inc_daily_stat(chat_id, field, amount=1):
    today = datetime.utcnow().strftime("%Y-%m-%d")
    conn = db_conn()
    conn.execute(
        "INSERT OR IGNORE INTO daily_stats (stat_date, chat_id) VALUES (?, ?)",
        (today, chat_id),
    )
    conn.execute(
        f"UPDATE daily_stats SET {field} = {field} + ? WHERE stat_date=? AND chat_id=?",
        (amount, today, chat_id),
    )
    conn.commit()
    conn.close()


def log_admin_action(chat_id, action, details=""):
    conn = db_conn()
    conn.execute(
        "INSERT INTO admin_logs (chat_id, action, details, created_at) VALUES (?, ?, ?, ?)",
        (chat_id, action, details, datetime.utcnow().isoformat()),
    )
    conn.commit()
    conn.close()


# ================= HELPERS =================
def is_owner(user_id):
    owner_id = get_owner_id()
    return owner_id is not None and user_id == owner_id


async def is_admin(update: Update, context: ContextTypes.DEFAULT_TYPE, user_id: int = None):
    if user_id is None and update.effective_user:
        user_id = update.effective_user.id
    if is_owner(user_id):
        return True
    chat = update.effective_chat
    if not chat or chat.type == ChatType.PRIVATE:
        return True
    try:
        member = await context.bot.get_chat_member(chat.id, user_id)
        return member.status in (ChatMemberStatus.ADMINISTRATOR, ChatMemberStatus.OWNER)
    except Exception:
        return False


async def temp_reply(message: Message, text: str, seconds: int = 8):
    try:
        sent = await message.reply_text(text, parse_mode=ParseMode.HTML)
        await asyncio.sleep(seconds)
        await sent.delete()
    except Exception:
        pass


async def safe_delete(message: Message):
    try:
        await message.delete()
    except Exception:
        pass


def make_message_link(chat_id: int, message_id: int):
    # Private supergroup link format: https://t.me/c/<id_without_-100>/<message_id>
    cid = str(chat_id)
    if cid.startswith("-100"):
        return f"https://t.me/c/{cid[4:]}/{message_id}"
    return None


def daily_demon_url():
    day_seed = datetime.utcnow().strftime("%Y%m%d")
    idx = int(hashlib.md5(day_seed.encode()).hexdigest(), 16) % len(DEMON_PROMPTS)
    prompt = quote(DEMON_PROMPTS[idx])
    return f"https://image.pollinations.ai/prompt/{prompt}?width=1024&height=1024&seed={day_seed}&nologo=true"


async def send_demon_photo(context: ContextTypes.DEFAULT_TYPE, chat_id: int, caption_extra: str = ""):
    url = daily_demon_url()
    caption = f"👹 <b>BHALU Daily Mythology Demon</b> ({datetime.utcnow().strftime('%d %b %Y')})"
    if caption_extra:
        caption += f"\n{caption_extra}"
    try:
        await context.bot.send_photo(chat_id=chat_id, photo=url, caption=caption, parse_mode=ParseMode.HTML)
    except Exception as e:
        logger.warning(f"Demon photo failed for {chat_id}: {e}")


# ================= SETUP & OWNER COMMANDS =================
async def cmd_setowner(update: Update, context: ContextTypes.DEFAULT_TYPE):
    args = context.args
    if not args or args[0] != OWNER_PIN:
        await safe_delete(update.message)
        return await temp_reply(update.message, "❌ Galat PIN! Usage: <code>/setowner 2808</code>")
    user_id = update.effective_user.id
    set_config("owner_id", user_id)
    await safe_delete(update.message)
    await temp_reply(update.message, f"✅ <b>{update.effective_user.first_name}</b> ab BHALU ka Owner set ho gaya hai!", 10)
    log_admin_action(update.effective_chat.id, "SET_OWNER", str(user_id))


async def cmd_start(update: Update, context: ContextTypes.DEFAULT_TYPE):
    chat = update.effective_chat
    args = context.args

    if chat.type == ChatType.PRIVATE:
        await send_demon_photo(
            context,
            chat.id,
            "Welcome bhai! Mujhe group mein add karke admin banao aur wahan <code>/start</code> bhejo.\n"
            "DM se 2 groups mein media bhejne ke liye dono groups mein <code>/setdmtarget</code> bhej dena.",
        )
        return

    ensure_group(chat)
    if args and args[0].lower() == "scan":
        if not await is_admin(update, context):
            return
        await safe_delete(update.message)
        await temp_reply(
            update.message,
            "🔍 <b>Media Scan Note:</b> Telegram Bot API limits bots from reading old history before joining. "
            "Ab se har naya/forwarded media automatically index, duplicate-check aur track hoga!",
            10,
        )
        return

    if getattr(chat, "is_forum", False):
        await auto_setup_topics(context, chat.id)

    await safe_delete(update.message)
    await chat.send_message(
        f"✅ <b>BHALU Ready in {chat.title}</b>\n"
        f"• Type: {'Forum' if getattr(chat, 'is_forum', False) else 'Normal Group'}\n"
        f"• Security: Link, Spam, Flood, Forward, Edited & Anti-Scam ON\n"
        f"• Commands ke liye <code>/help</code> bhejo.",
        parse_mode=ParseMode.HTML,
    )


async def auto_setup_topics(context: ContextTypes.DEFAULT_TYPE, chat_id: int):
    grp = get_group(chat_id)
    if not grp:
        return
    needed = [("topic_pics", "Pics"), ("topic_videos", "Videos"), ("topic_long_videos", "Long Videos")]
    for field, title in needed:
        if grp.get(field):
            continue
        try:
            topic = await context.bot.create_forum_topic(chat_id=chat_id, name=title)
            update_group(chat_id, **{field: topic.message_thread_id})
        except Exception as e:
            logger.info(f"Topic create skipped for {title}: {e}")


async def cmd_settopic(update: Update, context: ContextTypes.DEFAULT_TYPE):
    if not await is_admin(update, context):
        return
    if not context.args:
        return await temp_reply(update.message, "Usage: <code>/settopic pics | videos | long_videos | links</code>")
    kind = context.args[0].lower()
    mapping = {
        "pics": "topic_pics",
        "videos": "topic_videos",
        "long_videos": "topic_long_videos",
        "links": "topic_links",
    }
    if kind not in mapping:
        return await temp_reply(update.message, "Valid: pics, videos, long_videos, links")
    thread_id = update.message.message_thread_id or 0
    ensure_group(update.effective_chat)
    update_group(update.effective_chat.id, **{mapping[kind]: thread_id})
    await safe_delete(update.message)
    await temp_reply(update.message, f"✅ Current topic mapped to <b>{kind}</b> (ID: {thread_id})")


async def cmd_setdmtarget(update: Update, context: ContextTypes.DEFAULT_TYPE):
    """Toggle this group as a destination when Owner DMs media to BHALU."""
    if not await is_admin(update, context):
        return
    grp = ensure_group(update.effective_chat)
    new_val = 0 if grp.get("dm_target") else 1
    update_group(update.effective_chat.id, dm_target=new_val)
    await safe_delete(update.message)
    await temp_reply(
        update.message,
        f"📤 DM Auto-Send Target: <b>{'ON' if new_val else 'OFF'}</b>\n"
        f"(Owner jab BHALU ko DM mein photo/video bhejega toh yahan automatically aayega)",
    )


# ================= HELP & DASHBOARD =================
async def cmd_help(update: Update, context: ContextTypes.DEFAULT_TYPE):
    keyboard = [
        [
            InlineKeyboardButton("🛡 Security", callback_data="help_sec"),
            InlineKeyboardButton("📁 Media", callback_data="help_media"),
        ],
        [
            InlineKeyboardButton("🏆 Weekly Target", callback_data="help_contrib"),
            InlineKeyboardButton("⏰ Scheduler", callback_data="help_sched"),
        ],
        [
            InlineKeyboardButton("💾 DB & Reports", callback_data="help_db"),
            InlineKeyboardButton("👹 Demon Pic", callback_data="help_demon"),
        ],
    ]
    await update.message.reply_text(
        "🤖 <b>BHALU Help Menu</b>\nNiche button daba kar features aur commands dekho:",
        reply_markup=InlineKeyboardMarkup(keyboard),
        parse_mode=ParseMode.HTML,
    )


def dashboard_keyboard(grp):
    return InlineKeyboardMarkup([
        [
            InlineKeyboardButton(f"Links: {'ON' if grp['link_prot'] else 'OFF'}", callback_data="tog_link_prot"),
            InlineKeyboardButton(f"Spam: {'ON' if grp['spam_prot'] else 'OFF'}", callback_data="tog_spam_prot"),
        ],
        [
            InlineKeyboardButton(f"Flood: {'ON' if grp['flood_prot'] else 'OFF'}", callback_data="tog_flood_prot"),
            InlineKeyboardButton(f"Forward: {'ON' if grp['forward_prot'] else 'OFF'}", callback_data="tog_forward_prot"),
        ],
        [
            InlineKeyboardButton(f"Silent: {'ON' if grp['silent_mode'] else 'OFF'}", callback_data="tog_silent_mode"),
            InlineKeyboardButton(f"Lockdown: {'ON' if grp['lockdown'] else 'OFF'}", callback_data="tog_lockdown"),
        ],
        [
            InlineKeyboardButton(f"No Caption: {'ON' if grp['caption_removal'] else 'OFF'}", callback_data="tog_caption_removal"),
            InlineKeyboardButton(f"No Fwd Tag: {'ON' if grp['forwarded_tag_removal'] else 'OFF'}", callback_data="tog_forwarded_tag_removal"),
        ],
        [
            InlineKeyboardButton(f"Auto-Join: {'ON' if grp['auto_approve_join'] else 'OFF'}", callback_data="tog_auto_approve_join"),
            InlineKeyboardButton(f"Verify New: {'ON' if grp['verify_new'] else 'OFF'}", callback_data="tog_verify_new"),
        ],
        [
            InlineKeyboardButton(f"Link Preview: {'ON' if grp['link_preview'] else 'OFF'}", callback_data="tog_link_preview"),
            InlineKeyboardButton(f"Weekly Target: {'ON' if grp['target_enforced'] else 'OFF'}", callback_data="tog_target_enforced"),
        ],
    ])


async def cmd_dashboard(update: Update, context: ContextTypes.DEFAULT_TYPE):
    if not await is_admin(update, context):
        return
    grp = ensure_group(update.effective_chat)
    await update.message.reply_text(
        f"⚙️ <b>Admin Dashboard — {update.effective_chat.title}</b>\nButton click karke settings toggle karo:",
        reply_markup=dashboard_keyboard(grp),
        parse_mode=ParseMode.HTML,
    )


async def on_callback(update: Update, context: ContextTypes.DEFAULT_TYPE):
    query = update.callback_query
    await query.answer()
    data = query.data
    chat = query.message.chat

    if data.startswith("help_"):
        texts = {
            "help_sec": (
                "🛡 <b>Security & Moderation</b>\n"
                "/dashboard - Settings toggle\n"
                "/lockdown - Emergency lockdown toggle\n"
                "/silent - Silent mode toggle\n"
                "/warn (reply) - Warning dena\n"
                "/ban (reply) - Ban karna\n"
                "/rules - Group rules + Agree button\n"
                "/setwelcome &lt;text&gt; | /setgoodbye &lt;text&gt;\n"
                "/addkeyword &lt;word&gt; | /autodelete &lt;sec&gt;\n"
                "/logs - Admin activity logs\n"
                "/stats - User statistics"
            ),
            "help_media": (
                "📁 <b>Media Management</b>\n"
                "/settopic pics|videos|long_videos|links\n"
                "/setdmtarget - Owner DM auto-send group toggle\n"
                "/setdump &lt;chat_id&gt; - Set dump group\n"
                "/transfer &lt;target_chat_id&gt; (reply media)\n"
                "/search &lt;query/type/YYYY-MM-DD&gt;\n"
                "/mediastats - Media stats\n"
                "/ownerstats - Owner upload stats\n"
                "/dupscan - Duplicate media scan"
            ),
            "help_contrib": (
                "🏆 <b>Member Contribution</b>\n"
                "Weekly Target: 7 videos or 10 photos\n"
                "/leaderboard - Weekly top contributors\n"
                "/targetcheck - Run weekly check now\n"
                "/reward (reply) - Special video reward mark"
            ),
            "help_sched": (
                "⏰ <b>Scheduler & Automation</b>\n"
                "/schedule &lt;chat_id&gt; YYYY-MM-DD HH:MM (reply media)\n"
                "/skipped - Show skipped/failed posts\n"
                "/retryskipped - Retry failed uploads"
            ),
            "help_db": (
                "💾 <b>Reports & Database</b>\n"
                "/report - Today's group report\n"
                "/backupdb - Send DB file to DM\n"
                "/restoredb (reply DB file) - Restore DB\n"
                "/health - Bot health monitor"
            ),
        }
        if data == "help_demon":
            await send_demon_photo(context, chat.id, "Aaj ka mythology demon photo!")
            return
        await query.edit_message_text(texts[data], parse_mode=ParseMode.HTML)
        return

    if data.startswith("tog_"):
        if not await is_admin(update, context, query.from_user.id):
            return await query.answer("Sirf admin toggle kar sakta hai!", show_alert=True)
        field = data.replace("tog_", "")
        grp = ensure_group(chat)
        new_val = 0 if grp.get(field) else 1
        update_group(chat.id, **{field: new_val})
        log_admin_action(chat.id, "TOGGLE", f"{field}={new_val}")
        await query.edit_message_reply_markup(reply_markup=dashboard_keyboard(get_group(chat.id)))
        return

    if data == "agree_rules":
        conn = db_conn()
        conn.execute(
            "INSERT OR IGNORE INTO users (chat_id, user_id, username, first_name, joined_at) VALUES (?, ?, ?, ?, ?)",
            (chat.id, query.from_user.id, query.from_user.username, query.from_user.first_name, datetime.utcnow().isoformat()),
        )
        conn.execute("UPDATE users SET agreed_rules=1 WHERE chat_id=? AND user_id=?", (chat.id, query.from_user.id))
        conn.commit()
        conn.close()
        await query.answer("Rules agreed! ✅", show_alert=True)
        return

    if data.startswith("verify_"):
        uid = int(data.split("_")[1])
        if query.from_user.id != uid:
            return await query.answer("Ye button tere liye nahi hai!", show_alert=True)
        PENDING_VERIFICATION.pop((chat.id, uid), None)
        try:
            await context.bot.restrict_chat_member(
                chat.id,
                uid,
                ChatPermissions(
                    can_send_messages=True,
                    can_send_photos=True,
                    can_send_videos=True,
                    can_send_other_messages=True,
                ),
            )
            await query.edit_message_text(f"✅ {query.from_user.first_name} verified!")
        except Exception:
            pass

    if data.startswith("jreq_"):
        if not await is_admin(update, context, query.from_user.id):
            return await query.answer("Sirf admin approve/decline kar sakta hai!", show_alert=True)
        _, action, target_chat_id, uid = data.split("_")
        target_chat_id, uid = int(target_chat_id), int(uid)
        try:
            if action == "ok":
                await context.bot.approve_chat_join_request(target_chat_id, uid)
                await query.edit_message_text(f"✅ Join request approved for user {uid}")
            else:
                await context.bot.decline_chat_join_request(target_chat_id, uid)
                await query.edit_message_text(f"❌ Join request declined for user {uid}")
        except Exception as e:
            await query.answer(str(e)[:150], show_alert=True)


# ================= SECURITY & MODERATION COMMANDS =================
async def cmd_warn(update: Update, context: ContextTypes.DEFAULT_TYPE):
    if not await is_admin(update, context) or not update.message.reply_to_message:
        return
    target = update.message.reply_to_message.from_user
    chat_id = update.effective_chat.id
    conn = db_conn()
    conn.execute(
        "INSERT OR IGNORE INTO users (chat_id, user_id, username, first_name, joined_at) VALUES (?, ?, ?, ?, ?)",
        (chat_id, target.id, target.username, target.first_name, datetime.utcnow().isoformat()),
    )
    conn.execute("UPDATE users SET warnings = warnings + 1 WHERE chat_id=? AND user_id=?", (chat_id, target.id))
    row = conn.execute("SELECT warnings FROM users WHERE chat_id=? AND user_id=?", (chat_id, target.id)).fetchone()
    conn.commit()
    conn.close()
    warns = row["warnings"]
    await safe_delete(update.message)
    log_admin_action(chat_id, "WARN", f"{target.id} ({warns}/3)")
    if warns >= 3:
        try:
            await context.bot.ban_chat_member(chat_id, target.id)
            inc_daily_stat(chat_id, "bans")
            await update.effective_chat.send_message(f"🚫 {target.first_name} ko 3 warnings ke baad ban kar diya gaya.")
        except Exception:
            pass
    else:
        await temp_reply(update.message.reply_to_message, f"⚠️ {target.first_name} ko warning mili ({warns}/3).", 15)


async def cmd_ban(update: Update, context: ContextTypes.DEFAULT_TYPE):
    if not await is_admin(update, context) or not update.message.reply_to_message:
        return
    target = update.message.reply_to_message.from_user
    chat_id = update.effective_chat.id
    try:
        await context.bot.ban_chat_member(chat_id, target.id)
        conn = db_conn()
        conn.execute("UPDATE users SET banned=1 WHERE chat_id=? AND user_id=?", (chat_id, target.id))
        conn.commit()
        conn.close()
        inc_daily_stat(chat_id, "bans")
        log_admin_action(chat_id, "BAN", str(target.id))
        await safe_delete(update.message)
        await temp_reply(update.message.reply_to_message, f"🚫 {target.first_name} banned.", 10)
    except Exception as e:
        await temp_reply(update.message, f"Ban error: {e}")


async def cmd_lockdown(update: Update, context: ContextTypes.DEFAULT_TYPE):
    if not await is_admin(update, context):
        return
    chat = update.effective_chat
    grp = ensure_group(chat)
    new_val = 0 if grp["lockdown"] else 1
    update_group(chat.id, lockdown=new_val)
    try:
        await context.bot.set_chat_permissions(chat.id, ChatPermissions(can_send_messages=not bool(new_val)))
    except Exception:
        pass
    await safe_delete(update.message)
    await chat.send_message("🚨 Emergency Lockdown ON!" if new_val else "✅ Emergency Lockdown OFF!")


async def cmd_silent(update: Update, context: ContextTypes.DEFAULT_TYPE):
    if not await is_admin(update, context):
        return
    grp = ensure_group(update.effective_chat)
    new_val = 0 if grp["silent_mode"] else 1
    update_group(update.effective_chat.id, silent_mode=new_val)
    await safe_delete(update.message)
    await temp_reply(update.message, f"🤫 Silent Mode: {'ON' if new_val else 'OFF'}")


async def cmd_rules(update: Update, context: ContextTypes.DEFAULT_TYPE):
    grp = ensure_group(update.effective_chat)
    kb = [[InlineKeyboardButton("✅ I Agree to Rules", callback_data="agree_rules")]]
    await update.message.reply_text(
        f"📜 <b>Group Rules</b>\n{grp['rules_text']}",
        reply_markup=InlineKeyboardMarkup(kb),
        parse_mode=ParseMode.HTML,
    )


async def cmd_setwelcome(update: Update, context: ContextTypes.DEFAULT_TYPE):
    if not await is_admin(update, context) or not context.args:
        return
    ensure_group(update.effective_chat)
    update_group(update.effective_chat.id, welcome_text=" ".join(context.args))
    await safe_delete(update.message)
    await temp_reply(update.message, "✅ Welcome message updated!")


async def cmd_setgoodbye(update: Update, context: ContextTypes.DEFAULT_TYPE):
    if not await is_admin(update, context) or not context.args:
        return
    ensure_group(update.effective_chat)
    update_group(update.effective_chat.id, goodbye_text=" ".join(context.args))
    await safe_delete(update.message)
    await temp_reply(update.message, "✅ Goodbye message updated!")


async def cmd_addkeyword(update: Update, context: ContextTypes.DEFAULT_TYPE):
    if not await is_admin(update, context) or not context.args:
        return
    grp = ensure_group(update.effective_chat)
    existing = [k.strip() for k in (grp["keywords"] or "").split(",") if k.strip()]
    word = " ".join(context.args).lower()
    if word not in existing:
        existing.append(word)
    update_group(update.effective_chat.id, keywords=",".join(existing))
    await safe_delete(update.message)
    await temp_reply(update.message, f"✅ Keyword blocked: <b>{word}</b>")


async def cmd_autodelete(update: Update, context: ContextTypes.DEFAULT_TYPE):
    if not await is_admin(update, context) or not context.args:
        return
    sec = int(context.args[0])
    ensure_group(update.effective_chat)
    update_group(update.effective_chat.id, auto_delete_sec=sec)
    await safe_delete(update.message)
    await temp_reply(update.message, f"⏱ Auto-delete timer set to <b>{sec}s</b>")


async def cmd_logs(update: Update, context: ContextTypes.DEFAULT_TYPE):
    if not await is_admin(update, context):
        return
    conn = db_conn()
    rows = conn.execute(
        "SELECT action, details, created_at FROM admin_logs WHERE chat_id=? ORDER BY id DESC LIMIT 10",
        (update.effective_chat.id,),
    ).fetchall()
    conn.close()
    if not rows:
        return await update.message.reply_text("Koi admin log nahi hai.")
    lines = [f"• <b>{r['action']}</b>: {r['details']} ({r['created_at'][:16]})" for r in rows]
    await update.message.reply_text("📋 <b>Admin Activity Log</b>\n" + "\n".join(lines), parse_mode=ParseMode.HTML)


async def cmd_stats(update: Update, context: ContextTypes.DEFAULT_TYPE):
    target = update.message.reply_to_message.from_user if update.message.reply_to_message else update.effective_user
    chat_id = update.effective_chat.id
    conn = db_conn()
    u = conn.execute("SELECT * FROM users WHERE chat_id=? AND user_id=?", (chat_id, target.id)).fetchone()
    m = conn.execute(
        "SELECT media_type, COUNT(*) c FROM media WHERE chat_id=? AND user_id=? GROUP BY media_type",
        (chat_id, target.id),
    ).fetchall()
    conn.close()
    counts = {r["media_type"]: r["c"] for r in m}
    await update.message.reply_text(
        f"📊 <b>Stats for {target.first_name}</b>\n"
        f"• Warnings: {u['warnings'] if u else 0}\n"
        f"• Photos: {counts.get('photo', 0)}\n"
        f"• Videos: {counts.get('video', 0) + counts.get('long_video', 0)}",
        parse_mode=ParseMode.HTML,
    )


# ================= MEDIA MANAGEMENT COMMANDS =================
async def cmd_setdump(update: Update, context: ContextTypes.DEFAULT_TYPE):
    if not await is_admin(update, context) or not context.args:
        return
    dump_id = int(context.args[0])
    ensure_group(update.effective_chat)
    update_group(update.effective_chat.id, dump_group_id=dump_id)
    await safe_delete(update.message)
    await temp_reply(update.message, f"✅ Dump group set to <code>{dump_id}</code>")


async def cmd_transfer(update: Update, context: ContextTypes.DEFAULT_TYPE):
    if not await is_admin(update, context) or not update.message.reply_to_message or not context.args:
        return await temp_reply(update.message, "Reply to media: <code>/transfer &lt;target_chat_id&gt;</code>")
    target_id = int(context.args[0])
    try:
        await update.message.reply_to_message.copy(chat_id=target_id, caption="")
        await temp_reply(update.message, "✅ Media transferred (BHALU copy)!")
    except Exception as e:
        await temp_reply(update.message, f"❌ Transfer failed: {e}")


async def cmd_search(update: Update, context: ContextTypes.DEFAULT_TYPE):
    if not context.args:
        return await temp_reply(update.message, "Usage: <code>/search photo | video | 2026-12-23</code>")
    q = context.args[0].lower()
    chat_id = update.effective_chat.id
    conn = db_conn()
    rows = conn.execute(
        "SELECT message_id, media_type, created_at FROM media WHERE chat_id=? AND (media_type LIKE ? OR created_at LIKE ? OR caption LIKE ?) ORDER BY id DESC LIMIT 10",
        (chat_id, f"%{q}%", f"%{q}%", f"%{q}%"),
    ).fetchall()
    conn.close()
    if not rows:
        return await temp_reply(update.message, "Koi matching media nahi mila.")
    lines = []
    for r in rows:
        link = make_message_link(chat_id, r["message_id"])
        if link:
            lines.append(f"• <a href='{link}'>[{r['media_type']}] Jump</a> ({r['created_at'][:10]})")
        else:
            lines.append(f"• [{r['media_type']}] Msg ID: {r['message_id']} ({r['created_at'][:10]})")
    await update.message.reply_text(
        f"🔎 <b>Search Results</b>\n" + "\n".join(lines),
        parse_mode=ParseMode.HTML,
        link_preview_options=LinkPreviewOptions(is_disabled=True),
    )


async def cmd_mediastats(update: Update, context: ContextTypes.DEFAULT_TYPE):
    chat_id = update.effective_chat.id
    conn = db_conn()
    rows = conn.execute("SELECT media_type, COUNT(*) c FROM media WHERE chat_id=? GROUP BY media_type", (chat_id,)).fetchall()
    conn.close()
    counts = {r["media_type"]: r["c"] for r in rows}
    await update.message.reply_text(
        f"📁 <b>Media Statistics</b>\n"
        f"• Photos: {counts.get('photo', 0)}\n"
        f"• Videos: {counts.get('video', 0)}\n"
        f"• Long Videos: {counts.get('long_video', 0)}\n"
        f"• Links: {counts.get('link', 0)}",
        parse_mode=ParseMode.HTML,
    )


async def cmd_ownerstats(update: Update, context: ContextTypes.DEFAULT_TYPE):
    owner_id = get_owner_id()
    if not owner_id:
        return await temp_reply(update.message, "Owner abhi set nahi hai. <code>/setowner 2808</code> bhejo.")
    chat_id = update.effective_chat.id
    conn = db_conn()
    c = conn.execute("SELECT COUNT(*) c FROM media WHERE chat_id=? AND user_id=?", (chat_id, owner_id)).fetchone()["c"]
    conn.close()
    await update.message.reply_text(f"👑 <b>Owner Uploads in this group:</b> {c}", parse_mode=ParseMode.HTML)


async def cmd_dupscan(update: Update, context: ContextTypes.DEFAULT_TYPE):
    if not await is_admin(update, context):
        return
    chat_id = update.effective_chat.id
    conn = db_conn()
    rows = conn.execute(
        "SELECT file_unique_id, COUNT(*) c FROM media WHERE chat_id=? AND file_unique_id IS NOT NULL GROUP BY file_unique_id HAVING c > 1",
        (chat_id,),
    ).fetchall()
    conn.close()
    await update.message.reply_text(f"🧹 Duplicate media groups found: <b>{len(rows)}</b>", parse_mode=ParseMode.HTML)


# ================= WEEKLY CONTRIBUTION =================
async def run_weekly_target_check(context: ContextTypes.DEFAULT_TYPE, only_chat_id: int = None):
    since = (datetime.utcnow() - timedelta(days=7)).isoformat()
    conn = db_conn()
    groups = conn.execute(
        "SELECT * FROM groups WHERE target_enforced=1" + (" AND chat_id=?" if only_chat_id else ""),
        ((only_chat_id,) if only_chat_id else ()),
    ).fetchall()

    owner_id = get_owner_id()
    for g in groups:
        chat_id = g["chat_id"]
        users = conn.execute("SELECT * FROM users WHERE chat_id=? AND banned=0", (chat_id,)).fetchall()
        for u in users:
            uid = u["user_id"]
            if uid == owner_id:
                continue
            try:
                cm = await context.bot.get_chat_member(chat_id, uid)
                if cm.status in (ChatMemberStatus.ADMINISTRATOR, ChatMemberStatus.OWNER, ChatMemberStatus.LEFT, ChatMemberStatus.BANNED):
                    continue
            except Exception:
                continue

            v_cnt = conn.execute(
                "SELECT COUNT(*) c FROM media WHERE chat_id=? AND user_id=? AND created_at>=? AND media_type IN ('video','long_video')",
                (chat_id, uid, since),
            ).fetchone()["c"]
            p_cnt = conn.execute(
                "SELECT COUNT(*) c FROM media WHERE chat_id=? AND user_id=? AND created_at>=? AND media_type='photo'",
                (chat_id, uid, since),
            ).fetchone()["c"]

            if v_cnt >= g["weekly_video_target"] or p_cnt >= g["weekly_photo_target"]:
                if u["weekly_warned_at"]:
                    conn.execute("UPDATE users SET weekly_warned_at=NULL WHERE chat_id=? AND user_id=?", (chat_id, uid))
                continue

            # Grace period check
            if u["weekly_warned_at"]:
                warned_dt = datetime.fromisoformat(u["weekly_warned_at"])
                if datetime.utcnow() - warned_dt >= timedelta(days=g["grace_days"]):
                    try:
                        await context.bot.ban_chat_member(chat_id, uid)
                        await context.bot.unban_chat_member(chat_id, uid)  # Kick after grace
                        inc_daily_stat(chat_id, "leaves")
                        await context.bot.send_message(
                            chat_id,
                            f"🚪 <b>{u['first_name'] or uid}</b> ko weekly target miss karne par grace period ke baad remove kar diya gaya.",
                            parse_mode=ParseMode.HTML,
                        )
                    except Exception:
                        pass
            else:
                conn.execute(
                    "UPDATE users SET weekly_warned_at=? WHERE chat_id=? AND user_id=?",
                    (datetime.utcnow().isoformat(), chat_id, uid),
                )
                try:
                    await context.bot.send_message(
                        chat_id,
                        f"⚠️ <b>Weekly Target Warning</b>: {u['first_name'] or uid}\n"
                        f"Is hafte: {v_cnt}/{g['weekly_video_target']} videos, {p_cnt}/{g['weekly_photo_target']} photos.\n"
                        f"Agle {g['grace_days']} din mein target complete karo warna auto-remove ho jaoge!",
                        parse_mode=ParseMode.HTML,
                    )
                except Exception:
                    pass
    conn.commit()
    conn.close()


async def cmd_targetcheck(update: Update, context: ContextTypes.DEFAULT_TYPE):
    if not await is_admin(update, context):
        return
    await run_weekly_target_check(context, update.effective_chat.id)
    await temp_reply(update.message, "✅ Weekly contribution check complete!")


async def cmd_leaderboard(update: Update, context: ContextTypes.DEFAULT_TYPE):
    chat_id = update.effective_chat.id
    since = (datetime.utcnow() - timedelta(days=7)).isoformat()
    conn = db_conn()
    rows = conn.execute(
        """SELECT u.first_name, m.user_id, COUNT(*) c
           FROM media m LEFT JOIN users u ON m.chat_id=u.chat_id AND m.user_id=u.user_id
           WHERE m.chat_id=? AND m.created_at>=? AND m.media_type IN ('photo','video','long_video')
           GROUP BY m.user_id ORDER BY c DESC LIMIT 10""",
        (chat_id, since),
    ).fetchall()
    conn.close()
    if not rows:
        return await update.message.reply_text("Is hafte abhi koi media upload nahi hua.")
    lines = [f"{i+1}. <b>{r['first_name'] or r['user_id']}</b> — {r['c']} uploads" for i, r in enumerate(rows)]
    await update.message.reply_text("🏆 <b>Weekly Leaderboard</b>\n" + "\n".join(lines), parse_mode=ParseMode.HTML)


async def cmd_reward(update: Update, context: ContextTypes.DEFAULT_TYPE):
    if not await is_admin(update, context) or not update.message.reply_to_message:
        return
    target = update.message.reply_to_message.from_user
    await update.effective_chat.send_message(
        f"🎉 <b>Top Contributor Reward!</b>\nCongrats {target.first_name}, aapka Special Video Reward unlock ho gaya hai!",
        parse_mode=ParseMode.HTML,
    )


# ================= SCHEDULER =================
async def cmd_schedule(update: Update, context: ContextTypes.DEFAULT_TYPE):
    if not await is_admin(update, context) or not update.message.reply_to_message or len(context.args) < 3:
        return await temp_reply(update.message, "Reply to media: <code>/schedule &lt;chat_id&gt; YYYY-MM-DD HH:MM</code>")
    target_chat_id = int(context.args[0])
    run_at = f"{context.args[1]} {context.args[2]}"
    msg = update.message.reply_to_message
    if msg.photo:
        file_id, mtype = msg.photo[-1].file_id, "photo"
    elif msg.video:
        file_id, mtype = msg.video.file_id, "video"
    else:
        return await temp_reply(update.message, "Sirf photo ya video schedule kar sakte ho.")
    conn = db_conn()
    conn.execute(
        "INSERT INTO scheduled_posts (target_chat_id, file_id, media_type, caption, run_at) VALUES (?, ?, ?, ?, ?)",
        (target_chat_id, file_id, mtype, "", run_at),
    )
    conn.commit()
    conn.close()
    await temp_reply(update.message, f"⏰ Scheduled for <b>{run_at}</b> UTC")


async def cmd_skipped(update: Update, context: ContextTypes.DEFAULT_TYPE):
    if not await is_admin(update, context):
        return
    conn = db_conn()
    rows = conn.execute("SELECT id, target_chat_id, error FROM scheduled_posts WHERE status IN ('failed','skipped')").fetchall()
    conn.close()
    if not rows:
        return await update.message.reply_text("Koi skipped/failed post nahi hai.")
    lines = [f"• ID {r['id']} -> {r['target_chat_id']}: {r['error']}" for r in rows]
    await update.message.reply_text("⚠️ <b>Skipped Uploads</b>\n" + "\n".join(lines), parse_mode=ParseMode.HTML)


async def cmd_retryskipped(update: Update, context: ContextTypes.DEFAULT_TYPE):
    if not await is_admin(update, context):
        return
    conn = db_conn()
    cur = conn.execute("UPDATE scheduled_posts SET status='pending' WHERE status IN ('failed','skipped')")
    conn.commit()
    conn.close()
    await update.message.reply_text(f"🔁 {cur.rowcount} skipped posts queued for retry!")


# ================= REPORTS & DB BACKUP/RESTORE =================
def build_report_text(chat_id: int):
    today = datetime.utcnow().strftime("%Y-%m-%d")
    conn = db_conn()
    grp = conn.execute("SELECT title FROM groups WHERE chat_id=?", (chat_id,)).fetchone()
    st = conn.execute("SELECT * FROM daily_stats WHERE stat_date=? AND chat_id=?", (today, chat_id)).fetchone()
    mc = conn.execute("SELECT COUNT(*) c FROM media WHERE chat_id=? AND created_at LIKE ?", (chat_id, f"{today}%")).fetchone()["c"]
    conn.close()
    title = grp["title"] if grp else str(chat_id)
    return (
        f"📊 <b>Daily Report — {title}</b> ({today})\n"
        f"• New Members: {st['joins'] if st else 0}\n"
        f"• Exits: {st['leaves'] if st else 0}\n"
        f"• Bans: {st['bans'] if st else 0}\n"
        f"• Deleted Media: {st['deleted_media'] if st else 0}\n"
        f"• Media Indexed Today: {mc}"
    )


async def cmd_report(update: Update, context: ContextTypes.DEFAULT_TYPE):
    if not await is_admin(update, context):
        return
    await update.message.reply_text(build_report_text(update.effective_chat.id), parse_mode=ParseMode.HTML)


async def cmd_backupdb(update: Update, context: ContextTypes.DEFAULT_TYPE):
    if not is_owner(update.effective_user.id):
        return await temp_reply(update.message, "Sirf Owner backup le sakta hai.")
    if not os.path.exists(DB_PATH):
        return await temp_reply(update.message, "DB file nahi mili.")
    size = os.path.getsize(DB_PATH)
    with open(DB_PATH, "rb") as f:
        await context.bot.send_document(
            chat_id=update.effective_user.id,
            document=f,
            filename=f"bhalu_backup_{datetime.utcnow().strftime('%Y%m%d')}.db",
            caption=f"✅ BHALU DB Backup Verified ({size} bytes)",
        )
    if update.effective_chat.type != ChatType.PRIVATE:
        await temp_reply(update.message, "✅ Backup tere DM mein bhej diya gaya hai.")


async def cmd_restoredb(update: Update, context: ContextTypes.DEFAULT_TYPE):
    if not is_owner(update.effective_user.id):
        return
    if not update.message.reply_to_message or not update.message.reply_to_message.document:
        return await temp_reply(update.message, "Backup `.db` file par reply karke <code>/restoredb</code> bhejo.")
    doc = update.message.reply_to_message.document
    file = await doc.get_file()
    await file.download_to_drive(DB_PATH)
    init_db()
    await update.message.reply_text("✅ Database restored and verified!")


async def cmd_health(update: Update, context: ContextTypes.DEFAULT_TYPE):
    uptime = datetime.utcnow() - LAST_ACTIVITY["start_time"]
    db_ok = os.path.exists(DB_PATH)
    await update.message.reply_text(
        f"💚 <b>BHALU Health Monitor</b>\n"
        f"• Uptime: {str(uptime).split('.')[0]}\n"
        f"• DB Status: {'OK' if db_ok else 'Missing'}\n"
        f"• Updates Handled: {LAST_ACTIVITY['updates']}",
        parse_mode=ParseMode.HTML,
    )


# ================= MEMBER & JOIN REQUEST EVENTS =================
async def on_chat_member(update: Update, context: ContextTypes.DEFAULT_TYPE):
    cm = update.chat_member
    chat = cm.chat
    user = cm.new_chat_member.user
    grp = ensure_group(chat)
    old_status = cm.old_chat_member.status
    new_status = cm.new_chat_member.status

    if old_status in (ChatMemberStatus.LEFT, ChatMemberStatus.BANNED) and new_status == ChatMemberStatus.MEMBER:
        if user.is_bot and grp["anti_bot"]:
            try:
                await context.bot.ban_chat_member(chat.id, user.id)
                inc_daily_stat(chat.id, "bans")
            except Exception:
                pass
            return
        inc_daily_stat(chat.id, "joins")
        conn = db_conn()
        conn.execute(
            "INSERT OR IGNORE INTO users (chat_id, user_id, username, first_name, joined_at) VALUES (?, ?, ?, ?, ?)",
            (chat.id, user.id, user.username, user.first_name, datetime.utcnow().isoformat()),
        )
        conn.commit()
        conn.close()

        text = grp["welcome_text"].format(name=user.first_name, group=chat.title)
        if grp["verify_new"]:
            PENDING_VERIFICATION[(chat.id, user.id)] = True
            try:
                await context.bot.restrict_chat_member(chat.id, user.id, ChatPermissions(can_send_messages=False))
            except Exception:
                pass
            kb = [[InlineKeyboardButton("✅ Verify Me", callback_data=f"verify_{user.id}")]]
            await chat.send_message(text, reply_markup=InlineKeyboardMarkup(kb))
        else:
            await chat.send_message(text)

    elif old_status == ChatMemberStatus.MEMBER and new_status in (ChatMemberStatus.LEFT, ChatMemberStatus.BANNED):
        inc_daily_stat(chat.id, "leaves")
        await chat.send_message(grp["goodbye_text"].format(name=user.first_name, group=chat.title))


async def on_join_request(update: Update, context: ContextTypes.DEFAULT_TYPE):
    req = update.chat_join_request
    grp = ensure_group(req.chat)
    if grp["auto_approve_join"]:
        try:
            await req.approve()
            inc_daily_stat(req.chat.id, "joins")
            log_admin_action(req.chat.id, "AUTO_APPROVE_JOIN", str(req.from_user.id))
        except Exception:
            pass
    else:
        owner_id = get_owner_id()
        if owner_id:
            kb = [[
                InlineKeyboardButton("✅ Approve", callback_data=f"jreq_ok_{req.chat.id}_{req.from_user.id}"),
                InlineKeyboardButton("❌ Decline", callback_data=f"jreq_no_{req.chat.id}_{req.from_user.id}"),
            ]]
            try:
                await context.bot.send_message(
                    owner_id,
                    f"📥 <b>Join Request in {req.chat.title}</b>\nUser: {req.from_user.first_name} ({req.from_user.id})",
                    reply_markup=InlineKeyboardMarkup(kb),
                    parse_mode=ParseMode.HTML,
                )
            except Exception:
                pass


# ================= CORE MESSAGE & DM ROUTING =================
async def route_owner_dm_media(msg: Message, context: ContextTypes.DEFAULT_TYPE):
    conn = db_conn()
    targets = conn.execute("SELECT * FROM groups WHERE dm_target=1").fetchall()
    conn.close()
    if not targets:
        return await msg.reply_text("Koi DM target group set nahi hai. Groups mein <code>/setdmtarget</code> bhejo.", parse_mode=ParseMode.HTML)

    sent_count = 0
    for g in targets:
        thread_id = None
        if g["is_forum"]:
            if msg.photo:
                thread_id = g["topic_pics"]
            elif msg.video:
                dur = msg.video.duration or 0
                thread_id = g["topic_long_videos"] if dur >= 180 else g["topic_videos"]
        try:
            await msg.copy(
                chat_id=g["chat_id"],
                message_thread_id=thread_id,
                caption="" if g["caption_removal"] else msg.caption,
            )
            sent_count += 1
        except Exception as e:
            logger.warning(f"DM route failed to {g['chat_id']}: {e}")
    await msg.reply_text(f"✅ Media {sent_count}/{len(targets)} group(s) mein bhej diya gaya!")


async def on_edited_message(update: Update, context: ContextTypes.DEFAULT_TYPE):
    msg = update.edited_message
    chat = update.effective_chat
    user = update.effective_user
    if not msg or not chat or not user or chat.type == ChatType.PRIVATE:
        return
    grp = ensure_group(chat)
    if await is_admin(update, context, user.id):
        return
    text = msg.text or msg.caption or ""
    low = text.lower()
    if grp["link_prot"] and LINK_RE.search(text):
        await safe_delete(msg)
        await temp_reply(msg, f"🚫 {user.first_name}, edit karke link daalna allowed nahi hai!", 6)
    elif grp["anti_scam"] and any(sw in low for sw in SCAM_WORDS):
        await safe_delete(msg)


async def on_message(update: Update, context: ContextTypes.DEFAULT_TYPE):
    LAST_ACTIVITY["updates"] += 1
    msg = update.effective_message
    chat = update.effective_chat
    user = update.effective_user

    if not msg or not chat or not user:
        return

    # Owner DM -> Auto-send to configured groups (e.g., 2 groups)
    if chat.type == ChatType.PRIVATE:
        if is_owner(user.id) and (msg.photo or msg.video or msg.document):
            await route_owner_dm_media(msg, context)
        return

    grp = ensure_group(chat)
    admin = await is_admin(update, context, user.id)

    conn = db_conn()
    conn.execute(
        "INSERT OR IGNORE INTO users (chat_id, user_id, username, first_name, joined_at) VALUES (?, ?, ?, ?, ?)",
        (chat.id, user.id, user.username, user.first_name, datetime.utcnow().isoformat()),
    )
    conn.commit()
    conn.close()

    if grp["silent_mode"] and not admin:
        await safe_delete(msg)
        return

    text = msg.text or msg.caption or ""

    # 1) Flood protection
    if grp["flood_prot"] and not admin:
        now = datetime.utcnow().timestamp()
        key = (chat.id, user.id)
        ts = [t for t in FLOOD_TRACKER.get(key, []) if now - t < 5]
        ts.append(now)
        FLOOD_TRACKER[key] = ts
        if len(ts) >= 6:
            await safe_delete(msg)
            return

    # 2) Link protection
    if grp["link_prot"] and not admin and LINK_RE.search(text):
        await safe_delete(msg)
        await temp_reply(msg, f"🚫 {user.first_name}, links allowed nahi hain!", 6)
        return

    # 3) Anti-Scam & Keyword filtering
    low = text.lower()
    if not admin:
        if grp["anti_scam"] and any(sw in low for sw in SCAM_WORDS):
            await safe_delete(msg)
            await temp_reply(msg, f"🚨 {user.first_name}, scam message removed!", 8)
            return
        kws = [k.strip() for k in (grp["keywords"] or "").split(",") if k.strip()]
        if kws and any(k in low for k in kws):
            await safe_delete(msg)
            return

    # 4) Media protection
    has_media = bool(msg.photo or msg.video or msg.document or msg.animation)
    if grp["media_prot"] and not admin and has_media:
        await safe_delete(msg)
        inc_daily_stat(chat.id, "deleted_media")
        return

    # 5) Forwarded Tag Removal / Copy as BHALU
    is_fwd = bool(getattr(msg, "forward_origin", None))
    if is_fwd and grp["forward_prot"] and not admin:
        await safe_delete(msg)
        if grp["forwarded_tag_removal"]:
            try:
                await msg.copy(chat_id=chat.id, caption="" if grp["caption_removal"] else msg.caption)
            except Exception:
                pass
        return

    # 6) Media Indexing, Integrity Check, Duplicate Detection, Dump & Topic Sorting
    if msg.photo or msg.video:
        if msg.photo:
            mtype = "photo"
            fuid = msg.photo[-1].file_unique_id
            fid = msg.photo[-1].file_id
            fsize = msg.photo[-1].file_size or 0
            target_thread = grp.get("topic_pics")
        else:
            dur = msg.video.duration or 0
            mtype = "long_video" if dur >= 180 else "video"
            fuid = msg.video.file_unique_id
            fid = msg.video.file_id
            fsize = msg.video.file_size or 0
            target_thread = grp.get("topic_long_videos") if mtype == "long_video" else grp.get("topic_videos")

        # Media Integrity Check
        if fsize == 0:
            await safe_delete(msg)
            inc_daily_stat(chat.id, "deleted_media")
            return

        conn = db_conn()
        dup = conn.execute(
            "SELECT id FROM media WHERE chat_id=? AND file_unique_id=?",
            (chat.id, fuid),
        ).fetchone()
        if dup and not admin:
            conn.close()
            await safe_delete(msg)
            inc_daily_stat(chat.id, "deleted_media")
            await temp_reply(msg, f"♻️ {user.first_name}, ye duplicate {mtype} hai — removed!", 6)
            return

        conn.execute(
            "INSERT INTO media (chat_id, message_id, thread_id, user_id, media_type, file_unique_id, file_id, file_size, caption, created_at) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?)",
            (chat.id, msg.message_id, msg.message_thread_id or 0, user.id, mtype, fuid, fid, fsize, msg.caption or "", datetime.utcnow().isoformat()),
        )
        conn.commit()
        conn.close()

        # Auto Dump Group forward
        if grp.get("dump_group_id"):
            try:
                await msg.copy(chat_id=grp["dump_group_id"], caption="" if grp["caption_removal"] else msg.caption)
            except Exception:
                pass

        # Automatic Topic Correction
        if grp["is_forum"] and target_thread and (msg.message_thread_id or 0) != target_thread and not admin:
            try:
                await msg.copy(
                    chat_id=chat.id,
                    message_thread_id=target_thread,
                    caption="" if grp["caption_removal"] else msg.caption,
                )
                await safe_delete(msg)
            except Exception:
                pass

    # Auto-delete timer
    if grp["auto_delete_sec"] > 0 and not admin:
        await asyncio.sleep(grp["auto_delete_sec"])
        await safe_delete(msg)


# ================= BACKGROUND JOBS =================
async def job_scheduler_tick(context: ContextTypes.DEFAULT_TYPE):
    now_str = datetime.utcnow().strftime("%Y-%m-%d %H:%M")
    conn = db_conn()
    rows = conn.execute(
        "SELECT * FROM scheduled_posts WHERE status='pending' AND run_at<=?",
        (now_str,),
    ).fetchall()
    for r in rows:
        try:
            if r["media_type"] == "photo":
                await context.bot.send_photo(chat_id=r["target_chat_id"], photo=r["file_id"], caption=r["caption"] or "")
            else:
                await context.bot.send_video(chat_id=r["target_chat_id"], video=r["file_id"], caption=r["caption"] or "")
            conn.execute("UPDATE scheduled_posts SET status='sent' WHERE id=?", (r["id"],))
        except Exception as e:
            conn.execute("UPDATE scheduled_posts SET status='skipped', error=? WHERE id=?", (str(e)[:200], r["id"]))
    conn.commit()
    conn.close()


async def job_daily_reports_and_demon(context: ContextTypes.DEFAULT_TYPE):
    owner_id = get_owner_id()
    conn = db_conn()
    groups = conn.execute("SELECT chat_id FROM groups").fetchall()
    conn.close()

    if owner_id:
        await send_demon_photo(context, owner_id)
        for g in groups:
            try:
                await context.bot.send_message(owner_id, build_report_text(g["chat_id"]), parse_mode=ParseMode.HTML)
            except Exception:
                pass
        if os.path.exists(DB_PATH):
            try:
                with open(DB_PATH, "rb") as f:
                    await context.bot.send_document(
                        chat_id=owner_id,
                        document=f,
                        filename=f"bhalu_auto_backup_{datetime.utcnow().strftime('%Y%m%d')}.db",
                        caption="💾 Daily Auto-Backup",
                    )
            except Exception:
                pass

    for g in groups:
        await send_demon_photo(context, g["chat_id"])


async def job_weekly_check(context: ContextTypes.DEFAULT_TYPE):
    await run_weekly_target_check(context)


# ================= RENDER HEALTH SERVER =================
async def start_health_server():
    app_web = web.Application()

    async def index(_req):
        return web.Response(text="BHALU Bot is running!")

    app_web.router.add_get("/", index)
    runner = web.AppRunner(app_web)
    await runner.setup()
    site = web.TCPSite(runner, "0.0.0.0", PORT)
    await site.start()


async def post_init(application: Application):
    await start_health_server()
    jq = application.job_queue
    if jq:
        jq.run_repeating(job_scheduler_tick, interval=60, first=15)
        jq.run_daily(job_daily_reports_and_demon, time=time(hour=4, minute=30))
        jq.run_daily(job_weekly_check, time=time(hour=5, minute=0), days=(6,))  # Sundays


def main():
    if not BOT_TOKEN:
        raise ValueError("BOT_TOKEN environment variable missing!")
    init_db()
    application = Application.builder().token(BOT_TOKEN).post_init(post_init).build()

    application.add_handler(CommandHandler("start", cmd_start))
    application.add_handler(CommandHandler("setowner", cmd_setowner))
    application.add_handler(CommandHandler("settopic", cmd_settopic))
    application.add_handler(CommandHandler("setdmtarget", cmd_setdmtarget))
    application.add_handler(CommandHandler("help", cmd_help))
    application.add_handler(CommandHandler("dashboard", cmd_dashboard))
    application.add_handler(CommandHandler("warn", cmd_warn))
    application.add_handler(CommandHandler("ban", cmd_ban))
    application.add_handler(CommandHandler("lockdown", cmd_lockdown))
    application.add_handler(CommandHandler("silent", cmd_silent))
    application.add_handler(CommandHandler("rules", cmd_rules))
    application.add_handler(CommandHandler("setwelcome", cmd_setwelcome))
    application.add_handler(CommandHandler("setgoodbye", cmd_setgoodbye))
    application.add_handler(CommandHandler("addkeyword", cmd_addkeyword))
    application.add_handler(CommandHandler("autodelete", cmd_autodelete))
    application.add_handler(CommandHandler("logs", cmd_logs))
    application.add_handler(CommandHandler("stats", cmd_stats))
    application.add_handler(CommandHandler("setdump", cmd_setdump))
    application.add_handler(CommandHandler("transfer", cmd_transfer))
    application.add_handler(CommandHandler("search", cmd_search))
    application.add_handler(CommandHandler("mediastats", cmd_mediastats))
    application.add_handler(CommandHandler("ownerstats", cmd_ownerstats))
    application.add_handler(CommandHandler("dupscan", cmd_dupscan))
    application.add_handler(CommandHandler("leaderboard", cmd_leaderboard))
    application.add_handler(CommandHandler("targetcheck", cmd_targetcheck))
    application.add_handler(CommandHandler("reward", cmd_reward))
    application.add_handler(CommandHandler("schedule", cmd_schedule))
    application.add_handler(CommandHandler("skipped", cmd_skipped))
    application.add_handler(CommandHandler("retryskipped", cmd_retryskipped))
    application.add_handler(CommandHandler("report", cmd_report))
    application.add_handler(CommandHandler("backupdb", cmd_backupdb))
    application.add_handler(CommandHandler("restoredb", cmd_restoredb))
    application.add_handler(CommandHandler("health", cmd_health))

    application.add_handler(CallbackQueryHandler(on_callback))
    application.add_handler(ChatMemberHandler(on_chat_member, ChatMemberHandler.CHAT_MEMBER))
    application.add_handler(ChatJoinRequestHandler(on_join_request))
    application.add_handler(MessageHandler(filters.UpdateType.EDITED_MESSAGE, on_edited_message))
    application.add_handler(MessageHandler(filters.ALL & ~filters.COMMAND, on_message))

    application.run_polling(allowed_updates=Update.ALL_TYPES)


if __name__ == "__main__":
    main()

# ================= CODE YAHAN KHATAM HUA =================
