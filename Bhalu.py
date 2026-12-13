import os
import re
import time
import sqlite3
import logging
import asyncio
import urllib.request
from threading import Thread
from datetime import datetime, timedelta, timezone
from flask import Flask

from telegram import (
    Update,
    InlineKeyboardButton,
    InlineKeyboardMarkup,
    ChatPermissions,
)
from telegram.ext import (
    Application,
    CommandHandler,
    MessageHandler,
    CallbackQueryHandler,
    ChatMemberHandler,
    ContextTypes,
    filters,
)
from telegram.error import TelegramError, RetryAfter

# ==================== CONFIGURATION ====================
BOT_TOKEN = os.getenv("BOT_TOKEN", "YOUR_BOT_TOKEN_HERE")
OWNER_SECRET = os.getenv("OWNER_SECRET", "bhalu123")
DB_PATH = os.getenv("DB_PATH", "bhalu_bot.db")
APP_URL = os.getenv("RENDER_EXTERNAL_URL") or os.getenv("APP_URL", "")

LONG_VIDEO_SECONDS = 20 * 60  # 20 minutes
FLOOD_LIMIT = 5               # max messages
FLOOD_WINDOW = 8              # in seconds

logging.basicConfig(
    format="%(asctime)s - %(name)s - %(levelname)s - %(message)s",
    level=logging.INFO,
)
logger = logging.getLogger("BhaluBot")

# ==================== KEEP-ALIVE SERVER & 5-MIN PINGER ====================
web_app = Flask(__name__)


@web_app.route("/")
def home():
    return "Bhalu Bot is alive and running!"


@web_app.route("/ping")
def ping():
    return "pong", 200


def run_web():
    port = int(os.environ.get("PORT", 10000))
    web_app.run(host="0.0.0.0", port=port)


def auto_ping_loop():
    """Har 5 minute (300 sec) me Render URL ko ping karta hai."""
    time.sleep(30)
    while True:
        target = APP_URL.rstrip("/")
        if not target:
            port = os.environ.get("PORT", 10000)
            target = f"http://127.0.0.1:{port}"
        try:
            req = urllib.request.Request(
                f"{target}/ping",
                headers={"User-Agent": "BhaluKeepAlive/1.0"},
            )
            with urllib.request.urlopen(req, timeout=15) as resp:
                logger.info(f"Keep-alive ping ({target}/ping): {resp.status}")
        except Exception as e:
            logger.warning(f"Keep-alive ping failed: {e}")
        time.sleep(300)  # 5 minutes


# ==================== DATABASE SETUP ====================
def get_db():
    conn = sqlite3.connect(DB_PATH, check_same_thread=False)
    conn.row_factory = sqlite3.Row
    return conn


def init_db():
    conn = get_db()
    cur = conn.cursor()

    cur.execute("""
        CREATE TABLE IF NOT EXISTS bot_config (
            key TEXT PRIMARY KEY,
            value TEXT
        )
    """)

    cur.execute("""
        CREATE TABLE IF NOT EXISTS groups (
            chat_id INTEGER PRIMARY KEY,
            title TEXT,
            locked_title TEXT,
            setup_mode TEXT DEFAULT 'pending',
            added_by TEXT,
            joined_at TEXT,
            pics_topic INTEGER,
            videos_topic INTEGER,
            long_videos_topic INTEGER,
            links_topic INTEGER,
            captions_topic INTEGER,
            pics_name TEXT DEFAULT 'Pics',
            videos_name TEXT DEFAULT 'Videos',
            long_videos_name TEXT DEFAULT 'Long Videos',
            links_name TEXT DEFAULT 'Links',
            captions_name TEXT DEFAULT 'Captions',
            stats_pics INTEGER DEFAULT 0,
            stats_videos INTEGER DEFAULT 0,
            stats_long INTEGER DEFAULT 0,
            stats_links INTEGER DEFAULT 0,
            stats_captions INTEGER DEFAULT 0
        )
    """)

    cur.execute("""
        CREATE TABLE IF NOT EXISTS media_items (
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            chat_id INTEGER,
            item_type TEXT,
            unique_key TEXT,
            topic_id INTEGER,
            posted_msg_id INTEGER,
            is_admin INTEGER DEFAULT 0,
            UNIQUE(chat_id, item_type, unique_key)
        )
    """)

    cur.execute("""
        CREATE TABLE IF NOT EXISTS warnings (
            chat_id INTEGER,
            user_id INTEGER,
            count INTEGER DEFAULT 0,
            PRIMARY KEY (chat_id, user_id)
        )
    """)

    cur.execute("""
        CREATE TABLE IF NOT EXISTS transfer_state (
            user_id INTEGER PRIMARY KEY,
            source_chat_id INTEGER,
            start_msg_id INTEGER,
            end_msg_id INTEGER
        )
    """)

    conn.commit()
    conn.close()


# ==================== HELPER FUNCTIONS ====================
URL_REGEX = re.compile(
    r"(https?://[^\s]+|www\.[^\s]+|t\.me/[^\s]+|telegram\.me/[^\s]+)",
    re.IGNORECASE,
)
EXTERNAL_TG_REGEX = re.compile(
    r"(https?://)?(www\.)?(t\.me|telegram\.me|telegram\.dog)/[^\s]+|@[a-zA-Z0-9_]{3,}bot\b",
    re.IGNORECASE,
)

# Runtime trackers
user_timestamps = {}    # (chat_id, user_id) -> [timestamps]
user_last_texts = {}    # (chat_id, user_id) -> (last_text, repeat_count)
active_transfers = {}   # chat_id -> {"running": bool, "current": int, "start": int, "end": int, "transferred": int, "skipped": int}


def get_owner_id() -> int:
    env_id = int(os.getenv("OWNER_ID", "0"))
    if env_id:
        return env_id
    conn = get_db()
    cur = conn.cursor()
    cur.execute("SELECT value FROM bot_config WHERE key = 'owner_id'")
    row = cur.fetchone()
    conn.close()
    return int(row["value"]) if row else 0


def ensure_group(chat_id: int, title: str = "Unknown Group", added_by: str = "Unknown"):
    conn = get_db()
    cur = conn.cursor()
    cur.execute("SELECT chat_id FROM groups WHERE chat_id = ?", (chat_id,))
    row = cur.fetchone()
    is_new = False
    if not row:
        is_new = True
        now = datetime.now(timezone.utc).strftime("%Y-%m-%d %H:%M UTC")
        cur.execute(
            """
            INSERT INTO groups (chat_id, title, locked_title, added_by, joined_at)
            VALUES (?, ?, ?, ?, ?)
            """,
            (chat_id, title, title, added_by, now),
        )
    else:
        cur.execute("UPDATE groups SET title = ? WHERE chat_id = ?", (title, chat_id))
    conn.commit()
    conn.close()
    return is_new


def get_group(chat_id: int):
    conn = get_db()
    cur = conn.cursor()
    cur.execute("SELECT * FROM groups WHERE chat_id = ?", (chat_id,))
    row = cur.fetchone()
    conn.close()
    return dict(row) if row else None


def update_group_field(chat_id: int, field: str, value):
    conn = get_db()
    cur = conn.cursor()
    cur.execute(f"UPDATE groups SET {field} = ? WHERE chat_id = ?", (value, chat_id))
    conn.commit()
    conn.close()


def increment_stat(chat_id: int, stat_col: str):
    conn = get_db()
    cur = conn.cursor()
    cur.execute(
        f"UPDATE groups SET {stat_col} = COALESCE({stat_col}, 0) + 1 WHERE chat_id = ?",
        (chat_id,),
    )
    conn.commit()
    conn.close()


async def is_user_admin(context: ContextTypes.DEFAULT_TYPE, chat_id: int, user_id: int) -> bool:
    owner_id = get_owner_id()
    if owner_id and user_id == owner_id:
        return True
    try:
        member = await context.bot.get_chat_member(chat_id, user_id)
        return member.status in ("administrator", "creator")
    except TelegramError:
        return False


async def notify_owner(context: ContextTypes.DEFAULT_TYPE, text: str):
    owner_id = get_owner_id()
    if not owner_id:
        return
    try:
        await context.bot.send_message(chat_id=owner_id, text=text, parse_mode="HTML")
    except TelegramError as e:
        logger.warning(f"Owner notification failed: {e}")


def normalize_url(url: str) -> str:
    url = url.strip().rstrip(".,!?)")
    url = re.sub(r"^https?://", "", url, flags=re.IGNORECASE)
    url = re.sub(r"^www\.", "", url, flags=re.IGNORECASE)
    return url.lower()


def extract_urls(text: str):
    if not text:
        return []
    return [m.group(0) for m in URL_REGEX.finditer(text)]


def has_external_group_or_bot_link(text: str) -> bool:
    if not text:
        return False
    return bool(EXTERNAL_TG_REGEX.search(text))


# ==================== WARNING & PUNISHMENT SYSTEM ====================
async def issue_warning(
    update: Update,
    context: ContextTypes.DEFAULT_TYPE,
    chat_id: int,
    user,
    is_external_link: bool = False,
):
    conn = get_db()
    cur = conn.cursor()
    cur.execute(
        "SELECT count FROM warnings WHERE chat_id = ? AND user_id = ?",
        (chat_id, user.id),
    )
    row = cur.fetchone()
    new_count = (row["count"] if row else 0) + 1
    cur.execute(
        """
        INSERT INTO warnings (chat_id, user_id, count)
        VALUES (?, ?, ?)
        ON CONFLICT(chat_id, user_id) DO UPDATE SET count = excluded.count
        """,
        (chat_id, user.id, new_count),
    )
    conn.commit()
    conn.close()

    mention = user.mention_html()
    thread_id = update.effective_message.message_thread_id if update.effective_message else None

    try:
        if new_count == 1:
            await context.bot.send_message(
                chat_id=chat_id,
                message_thread_id=thread_id,
                text=f"{mention} sudhr ja",
                parse_mode="HTML",
            )
        elif new_count == 2:
            if is_external_link:
                until = datetime.now(timezone.utc) + timedelta(days=1)
                await context.bot.restrict_chat_member(
                    chat_id=chat_id,
                    user_id=user.id,
                    permissions=ChatPermissions(can_send_messages=False),
                    until_date=until,
                )
            await context.bot.send_message(
                chat_id=chat_id,
                message_thread_id=thread_id,
                text=f"{mention} BKL maan ja",
                parse_mode="HTML",
            )
        else:
            await context.bot.send_message(
                chat_id=chat_id,
                message_thread_id=thread_id,
                text=f"{mention} bhag madarchod",
                parse_mode="HTML",
            )
            await context.bot.ban_chat_member(chat_id=chat_id, user_id=user.id)
    except TelegramError as e:
        logger.warning(f"Warning action error in {chat_id}: {e}")


# ==================== BOT ADDED TO GROUP (OWNER TELEMETRY) ====================
async def on_my_chat_member(update: Update, context: ContextTypes.DEFAULT_TYPE):
    result = update.my_chat_member
    if not result:
        return

    chat = result.chat
    if chat.type not in ("group", "supergroup"):
        return

    new_status = result.new_chat_member.status
    old_status = result.old_chat_member.status

    if old_status in ("left", "kicked") and new_status in ("member", "administrator"):
        actor = result.from_user
        adder_info = f"{actor.full_name} (@{actor.username or 'no_username'}, ID: <code>{actor.id}</code>)"
        ensure_group(chat.id, chat.title or "Unnamed", adder_info)

        try:
            member_count = await context.bot.get_chat_member_count(chat.id)
        except TelegramError:
            member_count = "Unknown"

        await notify_owner(
            context,
            f"🆕 <b>Bhalu Added to New Group!</b>\n"
            f"📌 <b>Group:</b> {chat.title}\n"
            f"🆔 <b>Chat ID:</b> <code>{chat.id}</code>\n"
            f"👥 <b>Members:</b> {member_count}\n"
            f"👤 <b>Added By:</b> {adder_info}\n"
            f"⚙️ <b>Status:</b> {new_status}",
        )


# ==================== COMMANDS: /setowner, /start, /groups, /id, /lockname ====================
async def cmd_setowner(update: Update, context: ContextTypes.DEFAULT_TYPE):
    if update.effective_chat.type != "private":
        return

    if get_owner_id() != 0:
        await update.message.reply_text("❌ Owner pehle se set hai!")
        return

    if not context.args or context.args[0] != OWNER_SECRET:
        await update.message.reply_text(
            f"⚠️ Galat secret code. Usage:\n<code>/setowner {OWNER_SECRET}</code>",
            parse_mode="HTML",
        )
        return

    uid = update.effective_user.id
    conn = get_db()
    cur = conn.cursor()
    cur.execute(
        "INSERT OR REPLACE INTO bot_config (key, value) VALUES ('owner_id', ?)",
        (str(uid),),
    )
    conn.commit()
    conn.close()

    await update.message.reply_text(
        f"👑 <b>Owner Set Ho Gaya!</b>\nTumhari ID: <code>{uid}</code>\nAb saare groups ke updates aur <code>/groups</code> stats tumhe milenge.",
        parse_mode="HTML",
    )


async def cmd_start(update: Update, context: ContextTypes.DEFAULT_TYPE):
    chat = update.effective_chat
    user = update.effective_user

    if chat.type == "private":
        await update.message.reply_text(
            "🐻 <b>Bhalu Bot Active!</b>\n\n"
            "Mujhe kisi bhi Forum Group me Admin bana kar add karo aur wahan <code>/start</code> chalao.\n\n"
            "• <b>Commands:</b>\n"
            "<code>/setowner bhalu123</code> - DM me owner set karne ke liye\n"
            "<code>/groups</code> - Active groups aur stats dekhne ke liye (Owner)\n"
            "<code>/start</code> - Group setup menu\n"
            "<code>/setpics</code>, <code>/setvideos</code>, <code>/setlongvideos</code>, <code>/setlinks</code>, <code>/setcaptions</code> - Existing topics set karne ke liye\n"
            "<code>/lockname Naya Naam</code> - Group ya topic ka locked naam update karne ke liye\n"
            "<code>/setstart</code> & <code>/setend</code> - Source group me reply karke range set karein\n"
            "<code>/transfer</code> - Destination group me media transfer shuru karein\n"
            "<code>/tstatus</code> - Live transfer progress check karein\n"
            "<code>/stoptransfer</code> - Chal raha transfer rokein\n"
            "<code>/id</code> - Chat aur Topic ID dekhne ke liye",
            parse_mode="HTML",
        )
        return

    if not await is_user_admin(context, chat.id, user.id):
        await update.message.reply_text("❌ Sirf Admins hi setup chala sakte hain.")
        return

    adder_info = f"{user.full_name} (@{user.username or 'no_username'}, ID: <code>{user.id}</code>)"
    is_new = ensure_group(chat.id, chat.title or "Unnamed", adder_info)

    if is_new:
        try:
            member_count = await context.bot.get_chat_member_count(chat.id)
        except TelegramError:
            member_count = "Unknown"
        await notify_owner(
            context,
            f"🚀 <b>Group Setup Started (/start)</b>\n"
            f"📌 <b>Group:</b> {chat.title}\n"
            f"🆔 <b>Chat ID:</b> <code>{chat.id}</code>\n"
            f"👥 <b>Members:</b> {member_count}\n"
            f"👤 <b>Admin:</b> {adder_info}",
        )

    keyboard = [
        [InlineKeyboardButton("📂 Use existing topics", callback_data="setup_existing")],
        [InlineKeyboardButton("✨ Create new topics", callback_data="setup_create")],
        [InlineKeyboardButton("⏭ Skip", callback_data="setup_skip")],
    ]
    await update.message.reply_text(
        "🐻 <b>Bhalu Setup</b>\n\nTopics ka kaise setup karna hai? Neeche se select karein:",
        reply_markup=InlineKeyboardMarkup(keyboard),
        parse_mode="HTML",
    )


async def on_setup_callback(update: Update, context: ContextTypes.DEFAULT_TYPE):
    query = update.callback_query
    chat = query.message.chat
    user = query.from_user

    if not await is_user_admin(context, chat.id, user.id):
        await query.answer("Sirf Admins use kar sakte hain!", show_alert=True)
        return

    await query.answer()
    ensure_group(chat.id, chat.title or "Unnamed")
    choice = query.data

    if choice == "setup_existing":
        update_group_field(chat.id, "setup_mode", "existing")
        await query.edit_message_text(
            "📂 <b>Use Existing Topics Selected!</b>\n\n"
            "Ab apne har topic ke andar jaakar ye commands bhejein:\n"
            "• <code>/setpics</code> — Pics topic me\n"
            "• <code>/setvideos</code> — Videos topic me\n"
            "• <code>/setlongvideos</code> — Long Videos (>20m) topic me\n"
            "• <code>/setlinks</code> — Links topic me\n"
            "• <code>/setcaptions</code> — Captions topic me",
            parse_mode="HTML",
        )

    elif choice == "setup_create":
        if not getattr(chat, "is_forum", False):
            await query.edit_message_text(
                "⚠️ Is group me <b>Topics (Forum)</b> enable nahi hain!\n"
                "Pehle Group Settings -> Edit -> <b>Topics</b> ON karein, phir <code>/start</code> chalayein.",
                parse_mode="HTML",
            )
            return

        topics_to_create = [
            ("pics_topic", "pics_name", "Pics"),
            ("videos_topic", "videos_name", "Videos"),
            ("long_videos_topic", "long_videos_name", "Long Videos"),
            ("links_topic", "links_name", "Links"),
            ("captions_topic", "captions_name", "Captions"),
        ]

        created_list = []
        for col_id, col_name, default_title in topics_to_create:
            try:
                topic = await context.bot.create_forum_topic(chat_id=chat.id, name=default_title)
                update_group_field(chat.id, col_id, topic.message_thread_id)
                update_group_field(chat.id, col_name, default_title)
                created_list.append(f"✅ <b>{default_title}</b> (ID: <code>{topic.message_thread_id}</code>)")
            except TelegramError as e:
                created_list.append(f"❌ <b>{default_title}</b>: {e}")

        update_group_field(chat.id, "setup_mode", "topics")
        await query.edit_message_text(
            "✨ <b>Topics Setup Complete!</b>\n\n" + "\n".join(created_list),
            parse_mode="HTML",
        )

    elif choice == "setup_skip":
        update_group_field(chat.id, "setup_mode", "skip")
        await query.edit_message_text(
            "⏭ <b>Topics Setup Skipped!</b>\n"
            "Moderation, custom warnings, aur group name lock active hain.",
            parse_mode="HTML",
        )


async def set_topic_handler(update: Update, context: ContextTypes.DEFAULT_TYPE, col_id: str, col_name: str, label: str):
    chat = update.effective_chat
    user = update.effective_user
    msg = update.effective_message

    if chat.type not in ("group", "supergroup"):
        return
    if not await is_user_admin(context, chat.id, user.id):
        return

    thread_id = msg.message_thread_id
    if not thread_id:
        await msg.reply_text("⚠️ Ye command kisi topic ke andar jaakar chalayein (General me nahi).")
        return

    ensure_group(chat.id, chat.title or "Unnamed")
    update_group_field(chat.id, "setup_mode", "topics")
    update_group_field(chat.id, col_id, thread_id)

    topic_title = label
    if msg.reply_to_message and msg.reply_to_message.forum_topic_created:
        topic_title = msg.reply_to_message.forum_topic_created.name
    update_group_field(chat.id, col_name, topic_title)

    await msg.reply_text(
        f"✅ <b>{label}</b> topic set & locked! (Topic ID: <code>{thread_id}</code>)",
        parse_mode="HTML",
    )


async def cmd_setpics(update: Update, context: ContextTypes.DEFAULT_TYPE):
    await set_topic_handler(update, context, "pics_topic", "pics_name", "Pics")


async def cmd_setvideos(update: Update, context: ContextTypes.DEFAULT_TYPE):
    await set_topic_handler(update, context, "videos_topic", "videos_name", "Videos")


async def cmd_setlongvideos(update: Update, context: ContextTypes.DEFAULT_TYPE):
    await set_topic_handler(update, context, "long_videos_topic", "long_videos_name", "Long Videos")


async def cmd_setlinks(update: Update, context: ContextTypes.DEFAULT_TYPE):
    await set_topic_handler(update, context, "links_topic", "links_name", "Links")


async def cmd_setcaptions(update: Update, context: ContextTypes.DEFAULT_TYPE):
    await set_topic_handler(update, context, "captions_topic", "captions_name", "Captions")


async def cmd_lockname(update: Update, context: ContextTypes.DEFAULT_TYPE):
    chat = update.effective_chat
    user = update.effective_user
    msg = update.effective_message

    if chat.type not in ("group", "supergroup"):
        return
    if not await is_user_admin(context, chat.id, user.id):
        return

    new_name = " ".join(context.args).strip()
    if not new_name:
        await msg.reply_text("Usage: <code>/lockname Naya Naam</code>", parse_mode="HTML")
        return

    grp = get_group(chat.id)
    if not grp:
        ensure_group(chat.id, chat.title or new_name)
        grp = get_group(chat.id)

    thread_id = msg.message_thread_id
    if thread_id:
        topic_map = {
            grp.get("pics_topic"): "pics_name",
            grp.get("videos_topic"): "videos_name",
            grp.get("long_videos_topic"): "long_videos_name",
            grp.get("links_topic"): "links_name",
            grp.get("captions_topic"): "captions_name",
        }
        col = topic_map.get(thread_id)
        if not col:
            await msg.reply_text("⚠️ Ye topic bot me registered nahi hai.")
            return
        try:
            await context.bot.edit_forum_topic(chat_id=chat.id, message_thread_id=thread_id, name=new_name)
            update_group_field(chat.id, col, new_name)
            await msg.reply_text(f"🔒 Topic name updated & locked to: <b>{new_name}</b>", parse_mode="HTML")
        except TelegramError as e:
            await msg.reply_text(f"❌ Error: {e}")
    else:
        try:
            await context.bot.set_chat_title(chat_id=chat.id, title=new_name)
            update_group_field(chat.id, "locked_title", new_name)
            update_group_field(chat.id, "title", new_name)
            await msg.reply_text(f"🔒 Group name updated & locked to: <b>{new_name}</b>", parse_mode="HTML")
        except TelegramError as e:
            await msg.reply_text(f"❌ Error: {e}")


async def cmd_id(update: Update, context: ContextTypes.DEFAULT_TYPE):
    chat = update.effective_chat
    msg = update.effective_message
    thread_id = msg.message_thread_id or "General (None)"
    await msg.reply_text(
        f"🆔 <b>Chat ID:</b> <code>{chat.id}</code>\n"
        f"🧵 <b>Topic ID:</b> <code>{thread_id}</code>\n"
        f"👤 <b>Your ID:</b> <code>{update.effective_user.id}</code>",
        parse_mode="HTML",
    )


async def cmd_groups(update: Update, context: ContextTypes.DEFAULT_TYPE):
    owner_id = get_owner_id()
    if not owner_id or update.effective_user.id != owner_id:
        return

    conn = get_db()
    cur = conn.cursor()
    cur.execute("SELECT * FROM groups")
    rows = cur.fetchall()
    conn.close()

    if not rows:
        await update.message.reply_text("Abhi koi group registered nahi hai.")
        return

    lines = [f"📊 <b>Active Groups ({len(rows)}):</b>\n"]
    for r in rows:
        try:
            m_count = await context.bot.get_chat_member_count(r["chat_id"])
        except TelegramError:
            m_count = "?"
        lines.append(
            f"• <b>{r['title']}</b> (<code>{r['chat_id']}</code>)\n"
            f"  👥 Members: {m_count} | Mode: {r['setup_mode']}\n"
            f"  👤 Added by: {r['added_by']}\n"
            f"  📈 Sorted: Pics({r['stats_pics']}) | Vid({r['stats_videos']}) | "
            f"Long({r['stats_long']}) | Links({r['stats_links']}) | Cap({r['stats_captions']})\n"
        )

    full_text = "\n".join(lines)
    for i in range(0, len(full_text), 4000):
        await update.message.reply_text(full_text[i : i + 4000], parse_mode="HTML")


# ==================== NAME LOCK ENFORCER ====================
async def on_service_events(update: Update, context: ContextTypes.DEFAULT_TYPE):
    msg = update.effective_message
    chat = update.effective_chat
    if not msg or chat.type not in ("group", "supergroup"):
        return

    grp = get_group(chat.id)
    if not grp:
        return

    if msg.new_chat_title:
        locked_title = grp.get("locked_title")
        if locked_title and msg.new_chat_title != locked_title:
            try:
                await context.bot.set_chat_title(chat_id=chat.id, title=locked_title)
            except TelegramError as e:
                logger.warning(f"Failed to revert group title: {e}")

    if msg.forum_topic_edited and msg.forum_topic_edited.name:
        thread_id = msg.message_thread_id
        topic_name_map = {
            grp.get("pics_topic"): grp.get("pics_name"),
            grp.get("videos_topic"): grp.get("videos_name"),
            grp.get("long_videos_topic"): grp.get("long_videos_name"),
            grp.get("links_topic"): grp.get("links_name"),
            grp.get("captions_topic"): grp.get("captions_name"),
        }
        expected_name = topic_name_map.get(thread_id)
        if expected_name and msg.forum_topic_edited.name != expected_name:
            try:
                await context.bot.edit_forum_topic(
                    chat_id=chat.id,
                    message_thread_id=thread_id,
                    name=expected_name,
                )
            except TelegramError as e:
                logger.warning(f"Failed to revert topic name: {e}")


# ==================== MEDIA TRANSFER (/setstart, /setend, /transfer, /tstatus, /stoptransfer) ====================
async def cmd_setstart(update: Update, context: ContextTypes.DEFAULT_TYPE):
    msg = update.effective_message
    user = update.effective_user
    chat = update.effective_chat

    if not msg.reply_to_message:
        await msg.reply_text(
            "⚠️ Jis message se transfer shuru karna hai us par Reply karke <code>/setstart</code> likhein.",
            parse_mode="HTML",
        )
        return

    start_id = msg.reply_to_message.message_id
    conn = get_db()
    cur = conn.cursor()
    cur.execute(
        """
        INSERT INTO transfer_state (user_id, source_chat_id, start_msg_id)
        VALUES (?, ?, ?)
        ON CONFLICT(user_id) DO UPDATE SET
            source_chat_id = excluded.source_chat_id,
            start_msg_id = excluded.start_msg_id
        """,
        (user.id, chat.id, start_id),
    )
    conn.commit()
    conn.close()

    try:
        await msg.delete()
    except TelegramError:
        pass

    notice = await context.bot.send_message(
        chat_id=chat.id,
        message_thread_id=msg.message_thread_id,
        text=f"✅ Start ID saved: <code>{start_id}</code>",
        parse_mode="HTML",
    )
    await asyncio.sleep(4)
    try:
        await notice.delete()
    except TelegramError:
        pass


async def cmd_setend(update: Update, context: ContextTypes.DEFAULT_TYPE):
    msg = update.effective_message
    user = update.effective_user
    chat = update.effective_chat

    if not msg.reply_to_message:
        await msg.reply_text(
            "⚠️ Jahan tak transfer karna hai us aakhiri message par Reply karke <code>/setend</code> likhein.",
            parse_mode="HTML",
        )
        return

    end_id = msg.reply_to_message.message_id
    conn = get_db()
    cur = conn.cursor()
    cur.execute(
        """
        INSERT INTO transfer_state (user_id, source_chat_id, end_msg_id)
        VALUES (?, ?, ?)
        ON CONFLICT(user_id) DO UPDATE SET
            source_chat_id = excluded.source_chat_id,
            end_msg_id = excluded.end_msg_id
        """,
        (user.id, chat.id, end_id),
    )
    conn.commit()
    conn.close()

    try:
        await msg.delete()
    except TelegramError:
        pass

    notice = await context.bot.send_message(
        chat_id=chat.id,
        message_thread_id=msg.message_thread_id,
        text=f"✅ End ID saved: <code>{end_id}</code>\nAb destination group me jaakar <code>/transfer</code> chalayein.",
        parse_mode="HTML",
    )
    await asyncio.sleep(4)
    try:
        await notice.delete()
    except TelegramError:
        pass


async def _transfer_worker(
    context: ContextTypes.DEFAULT_TYPE,
    grp: dict,
    status_msg,
    src_chat_id: int,
    start_id: int,
    end_id: int,
):
    chat_id = grp["chat_id"]
    transferred = 0
    skipped = 0
    stopped_early = False

    try:
        for mid in range(start_id, end_id + 1):
            if not active_transfers.get(chat_id, {}).get("running", False):
                stopped_early = True
                break

            active_transfers[chat_id]["current"] = mid

            try:
                temp = await context.bot.forward_message(
                    chat_id=chat_id,
                    from_chat_id=src_chat_id,
                    message_id=mid,
                )
                try:
                    await temp.delete()
                except TelegramError:
                    pass

                caption_text = temp.caption or ""

                if temp.photo:
                    photo = temp.photo[-1]
                    await route_media_item(
                        context=context,
                        grp=grp,
                        item_type="photo",
                        unique_key=photo.file_unique_id,
                        file_id=photo.file_id,
                        caption=caption_text,
                        sender_is_admin=True,
                    )
                    transferred += 1
                    active_transfers[chat_id]["transferred"] = transferred

                elif temp.video:
                    video = temp.video
                    is_long = (video.duration or 0) > LONG_VIDEO_SECONDS
                    item_type = "long_video" if is_long else "video"
                    await route_media_item(
                        context=context,
                        grp=grp,
                        item_type=item_type,
                        unique_key=video.file_unique_id,
                        file_id=video.file_id,
                        caption=caption_text,
                        sender_is_admin=True,
                    )
                    transferred += 1
                    active_transfers[chat_id]["transferred"] = transferred
                else:
                    skipped += 1
                    active_transfers[chat_id]["skipped"] = skipped

                await asyncio.sleep(0.6)

            except RetryAfter as e:
                await asyncio.sleep(e.retry_after + 1)
            except TelegramError:
                skipped += 1
                active_transfers[chat_id]["skipped"] = skipped

        header = "🛑 <b>Transfer Stopped!</b>" if stopped_early else "✅ <b>Transfer Complete!</b>"
        await status_msg.edit_text(
            f"{header}\n"
            f"📥 Sorted Media: <b>{transferred}</b>\n"
            f"⏭ Skipped (text/deleted/duplicates): <b>{skipped}</b>",
            parse_mode="HTML",
        )
    finally:
        active_transfers.pop(chat_id, None)


async def cmd_transfer(update: Update, context: ContextTypes.DEFAULT_TYPE):
    chat = update.effective_chat
    user = update.effective_user
    msg = update.effective_message

    if chat.type not in ("group", "supergroup"):
        return
    if not await is_user_admin(context, chat.id, user.id):
        await msg.reply_text("❌ Sirf Admins transfer chala sakte hain.")
        return

    if active_transfers.get(chat.id, {}).get("running"):
        await msg.reply_text(
            "⏳ Is group me pehle se ek transfer chal raha hai. <code>/tstatus</code> se check karein.",
            parse_mode="HTML",
        )
        return

    conn = get_db()
    cur = conn.cursor()
    cur.execute("SELECT * FROM transfer_state WHERE user_id = ?", (user.id,))
    state = cur.fetchone()
    conn.close()

    if not state or not state["source_chat_id"] or not state["start_msg_id"] or not state["end_msg_id"]:
        await msg.reply_text(
            "⚠️ Pehle source group me jaakar:\n"
            "1. Pehle media par reply karke <code>/setstart</code>\n"
            "2. Aakhiri media par reply karke <code>/setend</code> chalayein.",
            parse_mode="HTML",
        )
        return

    grp = get_group(chat.id)
    if not grp or grp.get("setup_mode") != "topics":
        await msg.reply_text(
            "⚠️ Pehle is destination group me <code>/start</code> karke topics setup karein.",
            parse_mode="HTML",
        )
        return

    src_chat_id = state["source_chat_id"]
    start_id = min(state["start_msg_id"], state["end_msg_id"])
    end_id = max(state["start_msg_id"], state["end_msg_id"])

    active_transfers[chat.id] = {
        "running": True,
        "current": start_id,
        "start": start_id,
        "end": end_id,
        "transferred": 0,
        "skipped": 0,
    }

    status_msg = await msg.reply_text(
        f"🚀 <b>Transfer Started!</b>\n"
        f"Range: <code>{start_id}</code> se <code>{end_id}</code> tak...\n"
        f"Live progress ke liye <code>/tstatus</code> bhejein.",
        parse_mode="HTML",
    )

    asyncio.create_task(_transfer_worker(context, grp, status_msg, src_chat_id, start_id, end_id))


async def cmd_tstatus(update: Update, context: ContextTypes.DEFAULT_TYPE):
    chat = update.effective_chat
    user = update.effective_user
    msg = update.effective_message

    conn = get_db()
    cur = conn.cursor()
    cur.execute("SELECT * FROM transfer_state WHERE user_id = ?", (user.id,))
    state = cur.fetchone()
    conn.close()

    saved_info = "Koi range set nahi hai."
    if state and state["source_chat_id"]:
        saved_info = (
            f"📌 <b>Source Chat:</b> <code>{state['source_chat_id']}</code>\n"
            f"🔢 <b>Saved Range:</b> <code>{state['start_msg_id']}</code> ➡️ <code>{state['end_msg_id']}</code>"
        )

    prog = active_transfers.get(chat.id)
    if prog and prog.get("running"):
        total = max(1, prog["end"] - prog["start"] + 1)
        done = max(0, prog["current"] - prog["start"] + 1)
        pct = round((done / total) * 100, 1)
        live_info = (
            f"🟢 <b>Status:</b> Running ({pct}%)\n"
            f"📍 <b>Current ID:</b> <code>{prog['current']}</code> / <code>{prog['end']}</code>\n"
            f"📥 <b>Sorted:</b> {prog['transferred']} | ⏭ <b>Skipped:</b> {prog['skipped']}"
        )
    else:
        live_info = "⚪ <b>Status:</b> Koi active transfer nahi chal raha."

    await msg.reply_text(
        f"📊 <b>Transfer Status</b>\n\n{live_info}\n\n{saved_info}",
        parse_mode="HTML",
    )


async def cmd_stoptransfer(update: Update, context: ContextTypes.DEFAULT_TYPE):
    chat = update.effective_chat
    if chat.type not in ("group", "supergroup"):
        return
    if not await is_user_admin(context, chat.id, update.effective_user.id):
        return
    if active_transfers.get(chat.id, {}).get("running"):
        active_transfers[chat.id]["running"] = False
        await update.effective_message.reply_text("🛑 Transfer roka ja raha hai...")
    else:
        await update.effective_message.reply_text("Abhi koi active transfer nahi chal raha.")


# ==================== CORE ROUTING & ADMIN PRIORITY DEDUP ====================
async def route_media_item(
    context: ContextTypes.DEFAULT_TYPE,
    grp: dict,
    item_type: str,
    unique_key: str,
    file_id: str,
    caption: str,
    sender_is_admin: bool,
):
    chat_id = grp["chat_id"]
    if item_type == "photo":
        target_topic = grp.get("pics_topic")
        stat_col = "stats_pics"
    elif item_type == "long_video":
        target_topic = grp.get("long_videos_topic") or grp.get("videos_topic")
        stat_col = "stats_long"
    else:
        target_topic = grp.get("videos_topic")
        stat_col = "stats_videos"

    if not target_topic:
        return

    conn = get_db()
    cur = conn.cursor()
    cur.execute(
        "SELECT * FROM media_items WHERE chat_id = ? AND item_type = ? AND unique_key = ?",
        (chat_id, item_type, unique_key),
    )
    existing = cur.fetchone()

    if existing:
        if sender_is_admin and existing["is_admin"] == 0:
            try:
                await context.bot.delete_message(chat_id=chat_id, message_id=existing["posted_msg_id"])
            except TelegramError:
                pass
        else:
            conn.close()
            return

    try:
        if item_type == "photo":
            sent = await context.bot.send_photo(
                chat_id=chat_id,
                message_thread_id=target_topic,
                photo=file_id,
            )
        else:
            sent = await context.bot.send_video(
                chat_id=chat_id,
                message_thread_id=target_topic,
                video=file_id,
            )

        cur.execute(
            """
            INSERT INTO media_items (chat_id, item_type, unique_key, topic_id, posted_msg_id, is_admin)
            VALUES (?, ?, ?, ?, ?, ?)
            ON CONFLICT(chat_id, item_type, unique_key) DO UPDATE SET
                posted_msg_id = excluded.posted_msg_id,
                is_admin = excluded.is_admin
            """,
            (chat_id, item_type, unique_key, target_topic, sent.message_id, 1 if sender_is_admin else 0),
        )
        conn.commit()
        increment_stat(chat_id, stat_col)
    except TelegramError as e:
        logger.warning(f"Failed sending {item_type} in {chat_id}: {e}")
    finally:
        conn.close()

    captions_topic = grp.get("captions_topic")
    if caption and caption.strip() and captions_topic:
        try:
            if item_type == "photo":
                await context.bot.send_photo(
                    chat_id=chat_id,
                    message_thread_id=captions_topic,
                    photo=file_id,
                    caption=caption,
                )
            else:
                await context.bot.send_video(
                    chat_id=chat_id,
                    message_thread_id=captions_topic,
                    video=file_id,
                    caption=caption,
                )
            increment_stat(chat_id, "stats_captions")
        except TelegramError as e:
            logger.warning(f"Failed sending to Captions topic in {chat_id}: {e}")


async def route_link_item(
    context: ContextTypes.DEFAULT_TYPE,
    grp: dict,
    url: str,
    full_text: str,
    sender_is_admin: bool,
):
    chat_id = grp["chat_id"]
    links_topic = grp.get("links_topic")
    if not links_topic:
        return

    norm = normalize_url(url)
    conn = get_db()
    cur = conn.cursor()
    cur.execute(
        "SELECT * FROM media_items WHERE chat_id = ? AND item_type = 'link' AND unique_key = ?",
        (chat_id, norm),
    )
    existing = cur.fetchone()

    if existing:
        if sender_is_admin and existing["is_admin"] == 0:
            try:
                await context.bot.delete_message(chat_id=chat_id, message_id=existing["posted_msg_id"])
            except TelegramError:
                pass
        else:
            conn.close()
            return

    try:
        sent = await context.bot.send_message(
            chat_id=chat_id,
            message_thread_id=links_topic,
            text=full_text,
            disable_web_page_preview=False,
        )
        cur.execute(
            """
            INSERT INTO media_items (chat_id, item_type, unique_key, topic_id, posted_msg_id, is_admin)
            VALUES (?, 'link', ?, ?, ?, ?)
            ON CONFLICT(chat_id, item_type, unique_key) DO UPDATE SET
                posted_msg_id = excluded.posted_msg_id,
                is_admin = excluded.is_admin
            """,
            (chat_id, norm, links_topic, sent.message_id, 1 if sender_is_admin else 0),
        )
        conn.commit()
        increment_stat(chat_id, "stats_links")
    except TelegramError as e:
        logger.warning(f"Failed routing link in {chat_id}: {e}")
    finally:
        conn.close()


# ==================== MAIN GROUP MESSAGE HANDLER ====================
async def on_group_message(update: Update, context: ContextTypes.DEFAULT_TYPE):
    msg = update.effective_message
    chat = update.effective_chat
    user = update.effective_user

    if not msg or not user or user.is_bot:
        return
    if chat.type not in ("group", "supergroup"):
        return

    ensure_group(chat.id, chat.title or "Unnamed")
    grp = get_group(chat.id)
    sender_is_admin = await is_user_admin(context, chat.id, user.id)

    text_content = msg.text or msg.caption or ""
    thread_id = msg.message_thread_id

    # 1. ANTI-SPAM & EXTERNAL GROUP/BOT LINK CHECK (NON-ADMINS ONLY)
    if not sender_is_admin:
        if has_external_group_or_bot_link(text_content):
            try:
                await msg.delete()
            except TelegramError:
                pass
            await issue_warning(update, context, chat.id, user, is_external_link=True)
            return

        if not msg.media_group_id:
            now_ts = time.time()
            key = (chat.id, user.id)
            timestamps = [t for t in user_timestamps.get(key, []) if now_ts - t <= FLOOD_WINDOW]
            timestamps.append(now_ts)
            user_timestamps[key] = timestamps

            if len(timestamps) > FLOOD_LIMIT:
                user_timestamps[key] = []
                try:
                    await msg.delete()
                except TelegramError:
                    pass
                await issue_warning(update, context, chat.id, user, is_external_link=False)
                return

        if msg.text:
            key = (chat.id, user.id)
            clean_txt = msg.text.strip().lower()
            last_txt, rep_count = user_last_texts.get(key, ("", 0))
            if clean_txt == last_txt and len(clean_txt) > 0:
                rep_count += 1
            else:
                rep_count = 1
            user_last_texts[key] = (clean_txt, rep_count)

            if rep_count >= 3:
                user_last_texts[key] = ("", 0)
                try:
                    await msg.delete()
                except TelegramError:
                    pass
                await issue_warning(update, context, chat.id, user, is_external_link=False)
                return

    if grp.get("setup_mode") != "topics":
        return

    managed_topics = {
        grp.get("pics_topic"),
        grp.get("videos_topic"),
        grp.get("long_videos_topic"),
        grp.get("links_topic"),
        grp.get("captions_topic"),
    }
    managed_topics.discard(None)

    urls = extract_urls(text_content)

    # 2. HANDLE PHOTOS
    if msg.photo:
        photo = msg.photo[-1]
        try:
            await msg.delete()
        except TelegramError:
            pass

        await route_media_item(
            context=context,
            grp=grp,
            item_type="photo",
            unique_key=photo.file_unique_id,
            file_id=photo.file_id,
            caption=msg.caption or "",
            sender_is_admin=sender_is_admin,
        )
        if urls:
            await route_link_item(context, grp, urls[0], text_content, sender_is_admin)
        return

    # 3. HANDLE VIDEOS
    if msg.video:
        video = msg.video
        is_long = (video.duration or 0) > LONG_VIDEO_SECONDS
        item_type = "long_video" if is_long else "video"

        try:
            await msg.delete()
        except TelegramError:
            pass

        await route_media_item(
            context=context,
            grp=grp,
            item_type=item_type,
            unique_key=video.file_unique_id,
            file_id=video.file_id,
            caption=msg.caption or "",
            sender_is_admin=sender_is_admin,
        )
        if urls:
            await route_link_item(context, grp, urls[0], text_content, sender_is_admin)
        return

    # 4. HANDLE LINKS (TEXT MESSAGES WITH URL)
    if urls:
        try:
            await msg.delete()
        except TelegramError:
            pass
        await route_link_item(context, grp, urls[0], text_content, sender_is_admin)
        return

    # 5. AUTO-SHIFT PLAIN TEXT SENT INSIDE MANAGED MEDIA/LINKS TOPICS (NO WARNING)
    if msg.text and thread_id in managed_topics:
        try:
            await msg.delete()
            await context.bot.send_message(
                chat_id=chat.id,
                text=f"💬 <b>{user.full_name}:</b> {msg.text}",
                parse_mode="HTML",
            )
        except TelegramError as e:
            logger.warning(f"Failed shifting text from topic to General: {e}")


# ==================== START & STOP ALERTS ====================
async def on_bot_startup(app: Application):
    owner_id = get_owner_id()
    if owner_id:
        try:
            await app.bot.send_message(
                chat_id=owner_id,
                text="🟢 <b>Bhalu Bot Online!</b>\nServer start ho gaya hai.",
                parse_mode="HTML",
            )
        except TelegramError:
            pass


async def on_bot_shutdown(app: Application):
    owner_id = get_owner_id()
    if owner_id:
        try:
            await app.bot.send_message(
                chat_id=owner_id,
                text="🔴 <b>Bhalu Bot Band/Restart Ho Raha Hai!</b>\nRender ne service stop ya sleep ki hai.",
                parse_mode="HTML",
            )
        except TelegramError:
            pass


# ==================== MAIN ENTRYPOINT (PYTHON 3.14 SAFE) ====================
async def start_bot():
    app = Application.builder().token(BOT_TOKEN).build()

    app.add_handler(ChatMemberHandler(on_my_chat_member, ChatMemberHandler.MY_CHAT_MEMBER))

    app.add_handler(CommandHandler("setowner", cmd_setowner))
    app.add_handler(CommandHandler("start", cmd_start))
    app.add_handler(CommandHandler("groups", cmd_groups))
    app.add_handler(CommandHandler("id", cmd_id))
    app.add_handler(CommandHandler("lockname", cmd_lockname))

    app.add_handler(CommandHandler("setpics", cmd_setpics))
    app.add_handler(CommandHandler("setvideos", cmd_setvideos))
    app.add_handler(CommandHandler("setlongvideos", cmd_setlongvideos))
    app.add_handler(CommandHandler("setlinks", cmd_setlinks))
    app.add_handler(CommandHandler("setcaptions", cmd_setcaptions))

    app.add_handler(CommandHandler("setstart", cmd_setstart))
    app.add_handler(CommandHandler("setend", cmd_setend))
    app.add_handler(CommandHandler("transfer", cmd_transfer))
    app.add_handler(CommandHandler("tstatus", cmd_tstatus))
    app.add_handler(CommandHandler("stoptransfer", cmd_stoptransfer))

    app.add_handler(CallbackQueryHandler(on_setup_callback, pattern="^setup_"))

    app.add_handler(
        MessageHandler(
            filters.StatusUpdate.NEW_CHAT_TITLE | filters.StatusUpdate.FORUM_TOPIC_EDITED,
            on_service_events,
        )
    )

    app.add_handler(
        MessageHandler(
            filters.ChatType.GROUPS & ~filters.COMMAND,
            on_group_message,
        )
    )

    logger.info("Bhalu Bot is starting...")
    await app.initialize()
    await app.start()
    await app.updater.start_polling(drop_pending_updates=True)
    await on_bot_startup(app)

    try:
        while True:
            await asyncio.sleep(3600)
    except (asyncio.CancelledError, KeyboardInterrupt):
        pass
    finally:
        await on_bot_shutdown(app)
        await app.updater.stop()
        await app.stop()
        await app.shutdown()


def main():
    init_db()
    Thread(target=run_web, daemon=True).start()
    Thread(target=auto_ping_loop, daemon=True).start()
    asyncio.run(start_bot())


if __name__ == "__main__":
    main()

# ==================== BHALU BOT CODE END (YAHAN KHATAM HUA) ====================
