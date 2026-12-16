import os
import re
import html
import time
import shutil
import sqlite3
import logging
import asyncio
import tempfile
import urllib.request
from threading import Thread
from contextlib import contextmanager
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
    ChatJoinRequestHandler,
    ContextTypes,
    filters,
    ApplicationHandlerStop,
)
from telegram.error import TelegramError, RetryAfter

# ==================== CONFIGURATION ====================
BOT_TOKEN = os.getenv("BOT_TOKEN", "YOUR_BOT_TOKEN_HERE").strip()
OWNER_SECRET = os.getenv("OWNER_SECRET", "bhalu123").strip()
DB_PATH = os.getenv("DB_PATH", "bhalu_bot.db")
APP_URL = os.getenv("RENDER_EXTERNAL_URL") or os.getenv("APP_URL", "")

LONG_VIDEO_SECONDS = 20 * 60        # 20 minutes
FLOOD_LIMIT = 5                     # max messages
FLOOD_WINDOW = 8                    # in seconds
SCHEDULER_INTERVAL_SEC = 15 * 60    # 15 minutes
AUTO_STATS_INTERVAL_SEC = 6 * 3600  # 6 hours
AUTO_BACKUP_INTERVAL_SEC = 6 * 3600 # 6 hours
MAX_RETRY_AFTER = 3600

logging.basicConfig(
    format="%(asctime)s - %(name)s - %(levelname)s - %(message)s",
    level=logging.INFO,
)
logger = logging.getLogger("BhaluBot")

# ==================== KEEP-ALIVE SERVER & 5-MIN PINGER ====================
web_app = Flask(__name__)


@web_app.route("/")
def home():
    return "Bhalu Bot is alive and running!", 200


@web_app.route("/ping")
def ping():
    return "pong", 200


def run_web():
    port = int(os.environ.get("PORT", 10000))
    web_app.run(host="0.0.0.0", port=port, use_reloader=False)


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
                headers={"User-Agent": "BhaluKeepAlive/2.0"},
            )
            with urllib.request.urlopen(req, timeout=15) as resp:
                logger.info(f"Keep-alive ping ({target}/ping): {resp.status}")
        except Exception as e:
            logger.warning(f"Keep-alive ping failed: {e}")
        time.sleep(300)


# ==================== DATABASE SETUP & SAFE MIGRATION ====================
@contextmanager
def db_ctx():
    conn = sqlite3.connect(DB_PATH, timeout=30, check_same_thread=False)
    conn.row_factory = sqlite3.Row
    conn.execute("PRAGMA journal_mode=WAL;")
    conn.execute("PRAGMA busy_timeout=30000;")
    try:
        yield conn
        conn.commit()
    except Exception:
        conn.rollback()
        raise
    finally:
        conn.close()


def _add_column_if_missing(cur, table: str, col_def: str):
    col_name = col_def.split()[0]
    cur.execute(f"PRAGMA table_info({table})")
    existing = {row[1] for row in cur.fetchall()}
    if col_name not in existing:
        cur.execute(f"ALTER TABLE {table} ADD COLUMN {col_def}")


def init_db():
    with db_ctx() as conn:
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

        # Backward-compatible migration for existing DBs
        _add_column_if_missing(cur, "groups", "is_active INTEGER DEFAULT 1")
        _add_column_if_missing(cur, "groups", "rules_text TEXT DEFAULT ''")
        _add_column_if_missing(cur, "groups", "welcome_text TEXT DEFAULT ''")
        _add_column_if_missing(cur, "groups", "exit_text TEXT DEFAULT ''")
        _add_column_if_missing(cur, "groups", "last_stats_media_total INTEGER DEFAULT 0")
        _add_column_if_missing(cur, "groups", "last_stats_sent_at INTEGER DEFAULT 0")
        cur.execute("UPDATE groups SET is_active = 1 WHERE is_active IS NULL")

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

        cur.execute("""
            CREATE TABLE IF NOT EXISTS active_transfer_jobs (
                target_chat_id INTEGER PRIMARY KEY,
                source_chat_id INTEGER,
                start_msg_id INTEGER,
                end_msg_id INTEGER,
                current_msg_id INTEGER,
                transferred INTEGER DEFAULT 0,
                skipped INTEGER DEFAULT 0,
                status_msg_id INTEGER DEFAULT 0,
                running INTEGER DEFAULT 1
            )
        """)

        cur.execute("""
            CREATE TABLE IF NOT EXISTS join_requests (
                chat_id INTEGER,
                user_id INTEGER,
                created_at TEXT,
                PRIMARY KEY (chat_id, user_id)
            )
        """)

        # Per-admin selected groups for DM scheduler
        cur.execute("""
            CREATE TABLE IF NOT EXISTS user_schedule_groups (
                user_id INTEGER,
                chat_id INTEGER,
                PRIMARY KEY (user_id, chat_id)
            )
        """)

        cur.execute("""
            CREATE TABLE IF NOT EXISTS schedule_batches (
                batch_id INTEGER PRIMARY KEY AUTOINCREMENT,
                user_id INTEGER DEFAULT 0,
                name TEXT,
                created_at TEXT,
                status TEXT DEFAULT 'active'
            )
        """)
        _add_column_if_missing(cur, "schedule_batches", "user_id INTEGER DEFAULT 0")

        cur.execute("""
            CREATE TABLE IF NOT EXISTS schedule_items (
                item_id INTEGER PRIMARY KEY AUTOINCREMENT,
                batch_id INTEGER,
                user_id INTEGER DEFAULT 0,
                media_type TEXT,
                file_id TEXT,
                file_unique_id TEXT,
                caption TEXT,
                text_content TEXT,
                created_at TEXT
            )
        """)
        _add_column_if_missing(cur, "schedule_items", "user_id INTEGER DEFAULT 0")

        cur.execute("""
            CREATE TABLE IF NOT EXISTS schedule_deliveries (
                delivery_id INTEGER PRIMARY KEY AUTOINCREMENT,
                batch_id INTEGER,
                item_id INTEGER,
                user_id INTEGER DEFAULT 0,
                chat_id INTEGER,
                status TEXT DEFAULT 'pending',
                error_msg TEXT DEFAULT '',
                updated_at TEXT,
                UNIQUE(item_id, chat_id)
            )
        """)
        _add_column_if_missing(cur, "schedule_deliveries", "user_id INTEGER DEFAULT 0")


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
user_timestamps = {}      # (chat_id, user_id) -> [timestamps]
user_last_texts = {}      # (chat_id, user_id) -> (last_text, repeat_count)
active_transfers = {}     # chat_id -> {"running": bool, "current": int, "start": int, "end": int, "transferred": int, "skipped": int}
awaiting_input = {}       # (chat_id, user_id) -> {"mode": str, ...}
dm_draft_queues = {}      # user_id -> {"batch_id": int, "count": int}


def esc(val) -> str:
    return html.escape(str(val or ""))


def get_config(key: str, default: str = "") -> str:
    with db_ctx() as conn:
        row = conn.execute("SELECT value FROM bot_config WHERE key = ?", (key,)).fetchone()
        return row["value"] if row else default


def set_config(key: str, value: str):
    with db_ctx() as conn:
        conn.execute(
            "INSERT OR REPLACE INTO bot_config (key, value) VALUES (?, ?)",
            (key, str(value)),
        )


def get_owner_id() -> int:
    env_id = os.getenv("OWNER_ID", "").strip()
    if env_id.isdigit() and int(env_id) > 0:
        return int(env_id)
    val = get_config("owner_id", "0")
    return int(val) if val.isdigit() else 0


def is_owner(user_id: int) -> bool:
    oid = get_owner_id()
    return bool(oid and user_id == oid)


def ensure_group(chat_id: int, title: str = "Unknown Group", added_by: str = "Unknown") -> bool:
    with db_ctx() as conn:
        row = conn.execute("SELECT chat_id FROM groups WHERE chat_id = ?", (chat_id,)).fetchone()
        if not row:
            now = datetime.now(timezone.utc).strftime("%Y-%m-%d %H:%M UTC")
            conn.execute(
                """
                INSERT INTO groups (chat_id, title, locked_title, added_by, joined_at, is_active)
                VALUES (?, ?, ?, ?, ?, 1)
                """,
                (chat_id, title, title, added_by, now),
            )
            return True
        conn.execute(
            "UPDATE groups SET title = ?, is_active = 1 WHERE chat_id = ?",
            (title, chat_id),
        )
        return False


def get_group(chat_id: int):
    with db_ctx() as conn:
        row = conn.execute("SELECT * FROM groups WHERE chat_id = ?", (chat_id,)).fetchone()
        return dict(row) if row else None


def update_group_field(chat_id: int, field: str, value):
    allowed_fields = {
        "title", "locked_title", "setup_mode", "added_by", "joined_at",
        "pics_topic", "videos_topic", "long_videos_topic", "links_topic", "captions_topic",
        "pics_name", "videos_name", "long_videos_name", "links_name", "captions_name",
        "stats_pics", "stats_videos", "stats_long", "stats_links", "stats_captions",
        "is_active", "rules_text", "welcome_text", "exit_text",
        "last_stats_media_total", "last_stats_sent_at",
    }
    if field not in allowed_fields:
        return
    with db_ctx() as conn:
        conn.execute(f"UPDATE groups SET {field} = ? WHERE chat_id = ?", (value, chat_id))


def increment_stat(chat_id: int, stat_col: str):
    if stat_col not in {"stats_pics", "stats_videos", "stats_long", "stats_links", "stats_captions"}:
        return
    with db_ctx() as conn:
        conn.execute(
            f"UPDATE groups SET {stat_col} = COALESCE({stat_col}, 0) + 1 WHERE chat_id = ?",
            (chat_id,),
        )


async def is_user_admin(context: ContextTypes.DEFAULT_TYPE, chat_id: int, user_id: int) -> bool:
    if is_owner(user_id):
        return True
    try:
        member = await context.bot.get_chat_member(chat_id, user_id)
        return member.status in ("administrator", "creator")
    except TelegramError:
        return False


async def get_admin_groups_for_user(bot, user_id: int) -> list[dict]:
    """Returns active groups where user_id is an admin/creator (or all active groups for owner)."""
    with db_ctx() as conn:
        all_groups = [dict(r) for r in conn.execute("SELECT * FROM groups WHERE is_active = 1 ORDER BY title ASC").fetchall()]

    if is_owner(user_id):
        return all_groups

    eligible = []
    for g in all_groups:
        try:
            member = await bot.get_chat_member(g["chat_id"], user_id)
            if member.status in ("administrator", "creator"):
                eligible.append(g)
        except TelegramError:
            continue
    return eligible


async def safe_delete(message):
    if not message:
        return
    try:
        await message.delete()
    except TelegramError:
        pass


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
    with db_ctx() as conn:
        row = conn.execute(
            "SELECT count FROM warnings WHERE chat_id = ? AND user_id = ?",
            (chat_id, user.id),
        ).fetchone()
        new_count = (row["count"] if row else 0) + 1
        conn.execute(
            """
            INSERT INTO warnings (chat_id, user_id, count)
            VALUES (?, ?, ?)
            ON CONFLICT(chat_id, user_id) DO UPDATE SET count = excluded.count
            """,
            (chat_id, user.id, new_count),
        )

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
            await context.bot.ban_chat_member(chat_id=chat_id, user_id=user.id, revoke_messages=False)
    except TelegramError as e:
        logger.warning(f"Warning action error in {chat_id}: {e}")


# ==================== BOT & MEMBER UPDATES (WELCOME / EXIT / TELEMETRY) ====================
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
        adder_info = f"{esc(actor.full_name)} (@{esc(actor.username or 'no_username')}, ID: <code>{actor.id}</code>)"
        ensure_group(chat.id, chat.title or "Unnamed", adder_info)

        try:
            member_count = await context.bot.get_chat_member_count(chat.id)
        except TelegramError:
            member_count = "Unknown"

        await notify_owner(
            context,
            f"🆕 <b>Bhalu Added to New Group!</b>\n"
            f"📌 <b>Group:</b> {esc(chat.title)}\n"
            f"🆔 <b>Chat ID:</b> <code>{chat.id}</code>\n"
            f"👥 <b>Members:</b> {member_count}\n"
            f"👤 <b>Added By:</b> {adder_info}\n"
            f"⚙️ <b>Status:</b> {new_status}",
        )
    elif new_status in ("left", "kicked"):
        update_group_field(chat.id, "is_active", 0)
        await notify_owner(
            context,
            f"❌ <b>Bhalu Removed from Group</b>\n"
            f"📌 <b>Group:</b> {esc(chat.title)}\n"
            f"🆔 <b>Chat ID:</b> <code>{chat.id}</code>",
        )


async def on_chat_member_update(update: Update, context: ContextTypes.DEFAULT_TYPE):
    """Handles Welcome & Exit messages cleanly via ChatMember updates."""
    result = update.chat_member
    if not result:
        return

    chat = result.chat
    if chat.type not in ("group", "supergroup"):
        return

    member = result.new_chat_member.user
    if member.is_bot:
        return

    old_st = result.old_chat_member.status
    new_st = result.new_chat_member.status
    was_member = old_st in ("member", "administrator", "creator") or (
        old_st == "restricted" and getattr(result.old_chat_member, "is_member", False)
    )
    is_member = new_st in ("member", "administrator", "creator") or (
        new_st == "restricted" and getattr(result.new_chat_member, "is_member", False)
    )

    ensure_group(chat.id, chat.title or "Unnamed")
    grp = get_group(chat.id) or {}
    mention = member.mention_html()
    group_name = esc(chat.title or "Group")

    if not was_member and is_member:
        custom_welcome = (grp.get("welcome_text") or "").strip()
        if custom_welcome:
            text = (
                esc(custom_welcome)
                .replace("{user}", mention)
                .replace("{name}", mention)
                .replace("{group}", group_name)
            )
        else:
            text = (
                f"👋 Welcome {mention} to <b>{group_name}</b>!\n"
                f"Group ke rules follow karein aur enjoy karein."
            )
        try:
            await context.bot.send_message(chat_id=chat.id, text=text, parse_mode="HTML")
        except TelegramError as e:
            logger.warning(f"Welcome send failed in {chat.id}: {e}")

    elif was_member and not is_member and new_st in ("left", "kicked"):
        custom_exit = (grp.get("exit_text") or "").strip()
        if custom_exit:
            text = (
                esc(custom_exit)
                .replace("{user}", mention)
                .replace("{name}", mention)
                .replace("{group}", group_name)
            )
        else:
            action = "remove kar diya gaya" if new_st == "kicked" else "group chhod kar chale gaye"
            text = f"👋 {mention} {action}."
        try:
            await context.bot.send_message(chat_id=chat.id, text=text, parse_mode="HTML")
        except TelegramError as e:
            logger.warning(f"Exit send failed in {chat.id}: {e}")


# ==================== JOIN REQUEST & RULES AGREEMENT ====================
async def cmd_setrules(update: Update, context: ContextTypes.DEFAULT_TYPE):
    chat = update.effective_chat
    user = update.effective_user
    msg = update.effective_message

    if chat.type not in ("group", "supergroup"):
        await msg.reply_text("⚠️ Ye command group me chalayein.")
        return
    if not await is_user_admin(context, chat.id, user.id):
        return

    rules_body = ""
    if msg.reply_to_message and (msg.reply_to_message.text or msg.reply_to_message.caption):
        rules_body = (msg.reply_to_message.text or msg.reply_to_message.caption).strip()
    elif context.args:
        parts = (msg.text or "").split(None, 1)
        rules_body = parts[1].strip() if len(parts) > 1 else ""

    if not rules_body:
        await msg.reply_text(
            "📜 <b>Rules Set Karne Ka Tarika:</b>\n"
            "<code>/setrules 1. No spam\n2. No external links</code>\n"
            "Ya kisi rules message par reply karke <code>/setrules</code> likhein.",
            parse_mode="HTML",
        )
        return

    ensure_group(chat.id, chat.title or "Unnamed")
    update_group_field(chat.id, "rules_text", rules_body)
    await msg.reply_text(
        "✅ <b>Is group ke rules save ho gaye hain!</b>\n"
        "Jab bhi koi naya user Join Request bhejega, Bhalu DM me ye rules bhej kar approval lega.",
        parse_mode="HTML",
    )


async def on_chat_join_request(update: Update, context: ContextTypes.DEFAULT_TYPE):
    req = update.chat_join_request
    if not req:
        return

    chat = req.chat
    user = req.from_user
    ensure_group(chat.id, chat.title or "Unnamed")
    grp = get_group(chat.id) or {}

    rules = (grp.get("rules_text") or "").strip()
    if not rules:
        rules = (
            "1. Group me spam ya flood na karein.\n"
            "2. External Telegram group/bot links share na karein.\n"
            "3. Admins aur members ki respect karein."
        )

    with db_ctx() as conn:
        conn.execute(
            "INSERT OR REPLACE INTO join_requests (chat_id, user_id, created_at) VALUES (?, ?, ?)",
            (chat.id, user.id, datetime.now(timezone.utc).isoformat()),
        )

    keyboard = InlineKeyboardMarkup([
        [
            InlineKeyboardButton("✅ I Agree", callback_data=f"joinreq:agree:{chat.id}:{user.id}"),
            InlineKeyboardButton("❌ Decline", callback_data=f"joinreq:decline:{chat.id}:{user.id}"),
        ]
    ])

    try:
        target_dm = getattr(req, "user_chat_id", None) or user.id
        await context.bot.send_message(
            chat_id=target_dm,
            text=(
                f"📜 <b>{esc(chat.title)} — Group Rules</b>\n\n"
                f"{esc(rules)}\n\n"
                f"Join request approve karne ke liye neeche <b>I Agree</b> dabayein:"
            ),
            reply_markup=keyboard,
            parse_mode="HTML",
        )
    except TelegramError as e:
        logger.warning(f"Could not DM join requester {user.id} for {chat.id}: {e}")


async def on_joinreq_callback(update: Update, context: ContextTypes.DEFAULT_TYPE):
    query = update.callback_query
    user = query.from_user
    parts = query.data.split(":")
    if len(parts) < 3:
        await query.answer()
        return

    action = parts[1]
    target_chat_id = int(parts[2])
    expected_uid = int(parts[3]) if len(parts) >= 4 else user.id

    if user.id != expected_uid:
        await query.answer("Ye button sirf us user ke liye hai jisne request bheji hai.", show_alert=True)
        return

    await query.answer()

    if action == "agree":
        try:
            await context.bot.approve_chat_join_request(chat_id=target_chat_id, user_id=user.id)
            with db_ctx() as conn:
                conn.execute("DELETE FROM join_requests WHERE chat_id = ? AND user_id = ?", (target_chat_id, user.id))
            await query.edit_message_text(
                "✅ <b>Rules Accepted!</b>\nAapki join request approve kar di gayi hai. Ab aap group open kar sakte hain.",
                parse_mode="HTML",
            )
        except TelegramError as e:
            await query.edit_message_text(
                f"⚠️ Request approve nahi ho payi (shayad pehle se handled ya expired hai).\nDetails: <code>{esc(e)}</code>",
                parse_mode="HTML",
            )
    else:
        try:
            await context.bot.decline_chat_join_request(chat_id=target_chat_id, user_id=user.id)
        except TelegramError:
            pass
        with db_ctx() as conn:
            conn.execute("DELETE FROM join_requests WHERE chat_id = ? AND user_id = ?", (target_chat_id, user.id))
        await query.edit_message_text(
            "❌ <b>Declined!</b>\nAapne rules decline kiye hain, isliye join request reject kar di gayi hai.",
            parse_mode="HTML",
        )


# ==================== INTERACTIVE /help (NO OWNER COMMANDS) ====================
HELP_SECTIONS = {
    "setup": (
        "⚙️ <b>Group Setup</b>\n\n"
        "• <code>/start</code> — Group me topics setup menu kholne ke liye\n"
        "• <code>/setpics</code> — Pics topic set karne ke liye (topic ke andar)\n"
        "• <code>/setvideos</code> — Videos topic set karne ke liye\n"
        "• <code>/setlongvideos</code> — Long Videos (&gt;20 min) topic set karne ke liye\n"
        "• <code>/setlinks</code> — Links topic set karne ke liye\n"
        "• <code>/setcaptions</code> — Captions topic set karne ke liye\n"
        "• <code>/lockname Naya Naam</code> — Group ya topic ka naam update &amp; lock karne ke liye\n"
        "• <code>/id</code> — Chat aur Topic ID dekhne ke liye"
    ),
    "moderation": (
        "🛡️ <b>Moderation &amp; Rules</b>\n\n"
        "• Non-admin members agar koi <code>/</code> command bhejenge toh command delete hogi aur warning milegi.\n"
        "• External Telegram group/bot links aur flood/repeated spam automatically block hote hain.\n"
        "• 3rd warning par user ban hota hai (sirf spam message delete hota hai).\n"
        "• <code>/setrules &lt;rules&gt;</code> — Join request bhejne wale naye members ke liye DM rules set karein (I Agree par auto-approve)."
    ),
    "sorting": (
        "🗂️ <b>Media Sorting &amp; Stats</b>\n\n"
        "• Group me bheji gayi Photos, Videos, Long Videos (&gt;20 min), Links aur Captions automatically apne locked topics me sort hoti hain.\n"
        "• Duplicate media aur duplicate links auto-remove hote hain (Admin priority ke saath).\n"
        "• <code>@Bhalu Hi</code> ya <code>/latestcount</code> — Group ke latest media &amp; member stats dekhein.\n"
        "• <code>/setcount</code> — Initial historical counts (Photos, Videos, Long Videos) set karein."
    ),
    "transfer": (
        "📦 <b>Media Transfer &amp; Scheduler</b>\n\n"
        "1. Source group me pehle media par reply karke <code>/setstart</code> bhejein.\n"
        "2. Aakhiri media par reply karke <code>/setend</code> bhejein.\n"
        "3. Destination group me jaakar <code>/transfer</code> chalayein.\n"
        "• <code>/tstatus</code> — Live transfer progress | <code>/stoptransfer</code> — Transfer rokein.\n"
        "• <b>DM Scheduler (Group Admins):</b> Bhalu ke DM me <code>/schedule</code> bhejkar apne admin groups select karein aur photos/videos/text queue karein (<code>/queue</code>, <code>/schedule_status</code>, <code>/pause</code>, <code>/resume</code>)."
    ),
    "welcome": (
        "👋 <b>Welcome &amp; Exit Messages</b>\n\n"
        "• Naye member ke join karne par Bhalu automatic welcome message bhejta hai.\n"
        "• Member ke leave ya admin ke remove karne par exit message aata hai.\n"
        "• Telegram ke default join/leave service notifications automatically delete hote hain.\n"
        "• <code>/setwelcome &lt;text&gt;</code> — Custom welcome message set karein (<code>{user}</code> aur <code>{group}</code> use kar sakte hain).\n"
        "• <code>/setexit &lt;text&gt;</code> — Custom exit message set karein."
    ),
}


def build_help_keyboard():
    return InlineKeyboardMarkup([
        [
            InlineKeyboardButton("⚙️ Group Setup", callback_data="help:setup"),
            InlineKeyboardButton("🛡️ Moderation", callback_data="help:moderation"),
        ],
        [
            InlineKeyboardButton("🗂️ Media Sorting", callback_data="help:sorting"),
            InlineKeyboardButton("📦 Transfer & Schedule", callback_data="help:transfer"),
        ],
        [
            InlineKeyboardButton("👋 Welcome Message", callback_data="help:welcome"),
        ],
    ])


async def cmd_help(update: Update, context: ContextTypes.DEFAULT_TYPE):
    await update.effective_message.reply_text(
        "🐻 <b>Bhalu Bot — Interactive Help</b>\n\n"
        "Neeche diye gaye buttons par tap karke kisi bhi section ki details dekhein:",
        reply_markup=build_help_keyboard(),
        parse_mode="HTML",
    )


async def on_help_callback(update: Update, context: ContextTypes.DEFAULT_TYPE):
    query = update.callback_query
    await query.answer()
    section = query.data.split(":", 1)[1]
    body = HELP_SECTIONS.get(section, HELP_SECTIONS["setup"])
    try:
        await query.edit_message_text(
            body,
            reply_markup=build_help_keyboard(),
            parse_mode="HTML",
        )
    except TelegramError:
        pass


async def cmd_setwelcome(update: Update, context: ContextTypes.DEFAULT_TYPE):
    chat = update.effective_chat
    user = update.effective_user
    msg = update.effective_message
    if chat.type not in ("group", "supergroup") or not await is_user_admin(context, chat.id, user.id):
        return

    parts = (msg.text or "").split(None, 1)
    if len(parts) < 2 or not parts[1].strip():
        await msg.reply_text(
            "Usage: <code>/setwelcome Welcome {user} to {group}!</code>",
            parse_mode="HTML",
        )
        return
    ensure_group(chat.id, chat.title or "Unnamed")
    update_group_field(chat.id, "welcome_text", parts[1].strip())
    await msg.reply_text("✅ Custom Welcome Message save ho gaya!", parse_mode="HTML")


async def cmd_setexit(update: Update, context: ContextTypes.DEFAULT_TYPE):
    chat = update.effective_chat
    user = update.effective_user
    msg = update.effective_message
    if chat.type not in ("group", "supergroup") or not await is_user_admin(context, chat.id, user.id):
        return

    parts = (msg.text or "").split(None, 1)
    if len(parts) < 2 or not parts[1].strip():
        await msg.reply_text(
            "Usage: <code>/setexit Goodbye {user} from {group}!</code>",
            parse_mode="HTML",
        )
        return
    ensure_group(chat.id, chat.title or "Unnamed")
    update_group_field(chat.id, "exit_text", parts[1].strip())
    await msg.reply_text("✅ Custom Exit Message save ho gaya!", parse_mode="HTML")


# ==================== GROUP STATISTICS & /setcount & 6-HOUR AUTO UPDATE ====================
async def format_group_stats_message(
    context: ContextTypes.DEFAULT_TYPE,
    chat_id: int,
    header: str = "📊 <b>Group Media Statistics</b>",
) -> str:
    grp = get_group(chat_id) or {}
    pics = int(grp.get("stats_pics") or 0)
    videos = int(grp.get("stats_videos") or 0)
    long_vids = int(grp.get("stats_long") or 0)
    total_media = pics + videos + long_vids

    try:
        members = await context.bot.get_chat_member_count(chat_id)
    except TelegramError:
        members = "N/A"

    return (
        f"{header}\n"
        f"📌 <b>Group:</b> {esc(grp.get('title') or 'Group')}\n\n"
        f"👥 <b>Total Members:</b> {members}\n"
        f"🖼️ <b>Photos:</b> {pics}\n"
        f"🎬 <b>Videos:</b> {videos}\n"
        f"🎞️ <b>Long Videos:</b> {long_vids}\n"
        f"━━━━━━━━━━━━━━━━━━\n"
        f"📦 <b>Total Media:</b> <b>{total_media}</b>"
    )


async def cmd_latestcount(update: Update, context: ContextTypes.DEFAULT_TYPE):
    chat = update.effective_chat
    if chat.type not in ("group", "supergroup"):
        await update.effective_message.reply_text("⚠️ Ye command group me chalayein.")
        return
    ensure_group(chat.id, chat.title or "Unnamed")
    text = await format_group_stats_message(context, chat.id)
    await update.effective_message.reply_text(text, parse_mode="HTML")


def build_setcount_keyboard(grp: dict):
    pics = int(grp.get("stats_pics") or 0)
    vids = int(grp.get("stats_videos") or 0)
    longs = int(grp.get("stats_long") or 0)
    return InlineKeyboardMarkup([
        [InlineKeyboardButton(f"🖼️ Photos ({pics})", callback_data="setcnt:stats_pics")],
        [InlineKeyboardButton(f"🎬 Videos ({vids})", callback_data="setcnt:stats_videos")],
        [InlineKeyboardButton(f"🎞️ Long Videos ({longs})", callback_data="setcnt:stats_long")],
        [InlineKeyboardButton("✅ Done / Close", callback_data="setcnt:done")],
    ])


async def cmd_setcount(update: Update, context: ContextTypes.DEFAULT_TYPE):
    chat = update.effective_chat
    user = update.effective_user
    msg = update.effective_message

    if chat.type not in ("group", "supergroup"):
        await msg.reply_text("⚠️ Ye command group me chalayein.")
        return
    if not await is_user_admin(context, chat.id, user.id):
        return

    ensure_group(chat.id, chat.title or "Unnamed")
    grp = get_group(chat.id)
    total = int(grp.get("stats_pics") or 0) + int(grp.get("stats_videos") or 0) + int(grp.get("stats_long") or 0)

    await msg.reply_text(
        f"🔢 <b>Initial / Historical Media Count Setup</b>\n\n"
        f"Jis category ka initial count set karna hai us button par tap karein:\n"
        f"• <b>Total Media:</b> {total} (Photos + Videos + Long Videos)\n"
        f"<i>Future uploads is count me automatically judte jayenge.</i>",
        reply_markup=build_setcount_keyboard(grp),
        parse_mode="HTML",
    )


async def on_setcount_callback(update: Update, context: ContextTypes.DEFAULT_TYPE):
    query = update.callback_query
    chat = query.message.chat
    user = query.from_user

    if not await is_user_admin(context, chat.id, user.id):
        await query.answer("Sirf Admins use kar sakte hain!", show_alert=True)
        return

    await query.answer()
    field = query.data.split(":", 1)[1]

    if field == "done":
        awaiting_input.pop((chat.id, user.id), None)
        grp = get_group(chat.id) or {}
        total = int(grp.get("stats_pics") or 0) + int(grp.get("stats_videos") or 0) + int(grp.get("stats_long") or 0)
        await query.edit_message_text(
            f"✅ <b>Media Counts Saved!</b>\n"
            f"🖼️ Photos: <b>{grp.get('stats_pics', 0)}</b>\n"
            f"🎬 Videos: <b>{grp.get('stats_videos', 0)}</b>\n"
            f"🎞️ Long Videos: <b>{grp.get('stats_long', 0)}</b>\n"
            f"📦 Total Media: <b>{total}</b>",
            parse_mode="HTML",
        )
        return

    labels = {
        "stats_pics": "🖼️ Photos",
        "stats_videos": "🎬 Videos",
        "stats_long": "🎞️ Long Videos",
    }
    awaiting_input[(chat.id, user.id)] = {
        "mode": "setcount",
        "field": field,
        "menu_msg_id": query.message.message_id,
    }
    await query.edit_message_text(
        f"✍️ <b>{labels.get(field, field)}</b> ka initial count number bhejein (jaise <code>1500</code>):",
        parse_mode="HTML",
    )


async def auto_stats_background_loop(app: Application):
    """Har 6 ghante me sirf un groups me stats bhejta hai jahan naya media upload hua ho."""
    await asyncio.sleep(60)
    while True:
        try:
            with db_ctx() as conn:
                groups = [dict(r) for r in conn.execute("SELECT * FROM groups WHERE is_active = 1").fetchall()]

            now_ts = int(time.time())
            for grp in groups:
                chat_id = grp["chat_id"]
                pics = int(grp.get("stats_pics") or 0)
                videos = int(grp.get("stats_videos") or 0)
                long_vids = int(grp.get("stats_long") or 0)
                current_total = pics + videos + long_vids
                last_sent_total = int(grp.get("last_stats_media_total") or 0)
                last_sent_at = int(grp.get("last_stats_sent_at") or 0)

                if now_ts - last_sent_at < AUTO_STATS_INTERVAL_SEC:
                    continue

                if current_total > last_sent_total:
                    try:
                        members = await app.bot.get_chat_member_count(chat_id)
                    except TelegramError:
                        members = "N/A"

                    report = (
                        f"📈 <b>6-Hour Media Update</b>\n"
                        f"📌 <b>Group:</b> {esc(grp.get('title') or 'Group')}\n\n"
                        f"👥 <b>Total Members:</b> {members}\n"
                        f"🖼️ <b>Photos:</b> {pics}\n"
                        f"🎬 <b>Videos:</b> {videos}\n"
                        f"🎞️ <b>Long Videos:</b> {long_vids}\n"
                        f"━━━━━━━━━━━━━━━━━━\n"
                        f"📦 <b>Total Media:</b> <b>{current_total}</b> (+{current_total - last_sent_total} new)"
                    )
                    try:
                        await app.bot.send_message(chat_id=chat_id, text=report, parse_mode="HTML")
                        update_group_field(chat_id, "last_stats_media_total", current_total)
                        update_group_field(chat_id, "last_stats_sent_at", now_ts)
                    except TelegramError as e:
                        logger.warning(f"Auto stats send failed in {chat_id}: {e}")
                else:
                    update_group_field(chat_id, "last_stats_sent_at", now_ts)
        except Exception as e:
            logger.warning(f"Auto stats loop error: {e}")

        await asyncio.sleep(600)


# ==================== OWNER & GROUP ADMIN COMMANDS ====================
async def cmd_setowner(update: Update, context: ContextTypes.DEFAULT_TYPE):
    if update.effective_chat.type != "private":
        return

    if get_owner_id() != 0:
        await update.message.reply_text("❌ Owner pehle se set hai!")
        return

    if not context.args or context.args[0] != OWNER_SECRET:
        await update.message.reply_text(
            "⚠️ Galat secret code. Usage:\n<code>/setowner &lt;secret&gt;</code>",
            parse_mode="HTML",
        )
        return

    uid = update.effective_user.id
    set_config("owner_id", str(uid))

    await update.message.reply_text(
        f"👑 <b>Owner Set Ho Gaya!</b>\nTumhari ID: <code>{uid}</code>\n"
        f"Ab saare groups ke updates aur <code>/groups</code> stats tumhare paas hain.",
        parse_mode="HTML",
    )


async def cmd_start(update: Update, context: ContextTypes.DEFAULT_TYPE):
    chat = update.effective_chat
    user = update.effective_user

    if chat.type == "private":
        await update.message.reply_text(
            "🐻 <b>Bhalu Bot Active!</b>\n\n"
            "Mujhe kisi bhi Forum Group me Admin bana kar add karo aur wahan <code>/start</code> chalao.\n"
            "Group Admins DM me <code>/schedule</code> bhejkar apne groups ke liye media schedule kar sakte hain.\n"
            "Saari commands ke liye <code>/help</code> bhejein.",
            parse_mode="HTML",
        )
        return

    if not await is_user_admin(context, chat.id, user.id):
        return

    adder_info = f"{esc(user.full_name)} (@{esc(user.username or 'no_username')}, ID: <code>{user.id}</code>)"
    is_new = ensure_group(chat.id, chat.title or "Unnamed", adder_info)

    if is_new:
        try:
            member_count = await context.bot.get_chat_member_count(chat.id)
        except TelegramError:
            member_count = "Unknown"
        await notify_owner(
            context,
            f"🚀 <b>Group Setup Started (/start)</b>\n"
            f"📌 <b>Group:</b> {esc(chat.title)}\n"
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
            "• <code>/setlongvideos</code> — Long Videos (&gt;20m) topic me\n"
            "• <code>/setlinks</code> — Links topic me\n"
            "• <code>/setcaptions</code> — Captions topic me",
            parse_mode="HTML",
        )

    elif choice == "setup_create":
        if not getattr(chat, "is_forum", False):
            await query.edit_message_text(
                "⚠️ Is group me <b>Topics (Forum)</b> enable nahi hain!\n"
                "Pehle Group Settings -&gt; Edit -&gt; <b>Topics</b> ON karein, phir <code>/start</code> chalayein.",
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
                created_list.append(f"❌ <b>{default_title}</b>: {esc(e)}")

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

    if chat.type not in ("group", "supergroup") or not await is_user_admin(context, chat.id, user.id):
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
        f"✅ <b>{label}</b> topic set &amp; locked! (Topic ID: <code>{thread_id}</code>)",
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

    if chat.type not in ("group", "supergroup") or not await is_user_admin(context, chat.id, user.id):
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
            await msg.reply_text(f"🔒 Topic name updated &amp; locked to: <b>{esc(new_name)}</b>", parse_mode="HTML")
        except TelegramError as e:
            await msg.reply_text(f"❌ Error: {esc(e)}")
    else:
        try:
            await context.bot.set_chat_title(chat_id=chat.id, title=new_name)
            update_group_field(chat.id, "locked_title", new_name)
            update_group_field(chat.id, "title", new_name)
            await msg.reply_text(f"🔒 Group name updated &amp; locked to: <b>{esc(new_name)}</b>", parse_mode="HTML")
        except TelegramError as e:
            await msg.reply_text(f"❌ Error: {esc(e)}")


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
    if not is_owner(update.effective_user.id):
        return

    with db_ctx() as conn:
        rows = conn.execute("SELECT * FROM groups WHERE is_active = 1 ORDER BY title").fetchall()

    if not rows:
        await update.message.reply_text("Abhi koi active group registered nahi hai.")
        return

    lines = [f"📊 <b>Active Groups ({len(rows)}):</b>\n"]
    for r in rows:
        try:
            m_count = await context.bot.get_chat_member_count(r["chat_id"])
        except TelegramError:
            m_count = "?"
        lines.append(
            f"• <b>{esc(r['title'])}</b> (<code>{r['chat_id']}</code>)\n"
            f"  👥 Members: {m_count} | Mode: {r['setup_mode']}\n"
            f"  👤 Added by: {r['added_by']}\n"
            f"  📈 Sorted: Pics({r['stats_pics']}) | Vid({r['stats_videos']}) | "
            f"Long({r['stats_long']}) | Links({r['stats_links']}) | Cap({r['stats_captions']})\n"
        )

    full_text = "\n".join(lines)
    for i in range(0, len(full_text), 4000):
        await update.message.reply_text(full_text[i : i + 4000], parse_mode="HTML")


# ==================== SERVICE EVENTS (NAME LOCK + WELCOME/EXIT CLEANUP) ====================
async def on_service_events(update: Update, context: ContextTypes.DEFAULT_TYPE):
    msg = update.effective_message
    chat = update.effective_chat
    if not msg or chat.type not in ("group", "supergroup"):
        return

    # Delete Telegram's default join/leave service notifications
    if msg.new_chat_members or msg.left_chat_member:
        await safe_delete(msg)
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


# ==================== MEDIA TRANSFER (FIXED RETRY, ADMIN CHECKS & RESTART RECOVERY) ====================
async def cmd_setstart(update: Update, context: ContextTypes.DEFAULT_TYPE):
    msg = update.effective_message
    user = update.effective_user
    chat = update.effective_chat

    if chat.type not in ("group", "supergroup") or not await is_user_admin(context, chat.id, user.id):
        return

    if not msg.reply_to_message:
        await msg.reply_text(
            "⚠️ Jis message se transfer shuru karna hai us par Reply karke <code>/setstart</code> likhein.",
            parse_mode="HTML",
        )
        return

    start_id = msg.reply_to_message.message_id
    with db_ctx() as conn:
        conn.execute(
            """
            INSERT INTO transfer_state (user_id, source_chat_id, start_msg_id)
            VALUES (?, ?, ?)
            ON CONFLICT(user_id) DO UPDATE SET
                source_chat_id = excluded.source_chat_id,
                start_msg_id = excluded.start_msg_id
            """,
            (user.id, chat.id, start_id),
        )

    await safe_delete(msg)

    notice = await context.bot.send_message(
        chat_id=chat.id,
        message_thread_id=msg.message_thread_id,
        text=f"✅ Start ID saved: <code>{start_id}</code>",
        parse_mode="HTML",
    )
    await asyncio.sleep(4)
    await safe_delete(notice)


async def cmd_setend(update: Update, context: ContextTypes.DEFAULT_TYPE):
    msg = update.effective_message
    user = update.effective_user
    chat = update.effective_chat

    if chat.type not in ("group", "supergroup") or not await is_user_admin(context, chat.id, user.id):
        return

    if not msg.reply_to_message:
        await msg.reply_text(
            "⚠️ Jahan tak transfer karna hai us aakhiri message par Reply karke <code>/setend</code> likhein.",
            parse_mode="HTML",
        )
        return

    with db_ctx() as conn:
        prev = conn.execute("SELECT source_chat_id FROM transfer_state WHERE user_id = ?", (user.id,)).fetchone()
        if prev and prev["source_chat_id"] and prev["source_chat_id"] != chat.id:
            await msg.reply_text(
                "⚠️ <code>/setstart</code> kisi aur group me set kiya gaya tha! Dono same source group me set karein.",
                parse_mode="HTML",
            )
            return

        end_id = msg.reply_to_message.message_id
        conn.execute(
            """
            INSERT INTO transfer_state (user_id, source_chat_id, end_msg_id)
            VALUES (?, ?, ?)
            ON CONFLICT(user_id) DO UPDATE SET
                source_chat_id = excluded.source_chat_id,
                end_msg_id = excluded.end_msg_id
            """,
            (user.id, chat.id, end_id),
        )

    await safe_delete(msg)

    notice = await context.bot.send_message(
        chat_id=chat.id,
        message_thread_id=msg.message_thread_id,
        text=f"✅ End ID saved: <code>{end_id}</code>\nAb destination group me jaakar <code>/transfer</code> chalayein.",
        parse_mode="HTML",
    )
    await asyncio.sleep(4)
    await safe_delete(notice)


def _save_transfer_job_db(
    target_chat_id: int,
    source_chat_id: int,
    start_id: int,
    end_id: int,
    current_id: int,
    transferred: int,
    skipped: int,
    status_msg_id: int,
    running: int = 1,
):
    with db_ctx() as conn:
        conn.execute(
            """
            INSERT INTO active_transfer_jobs (
                target_chat_id, source_chat_id, start_msg_id, end_msg_id,
                current_msg_id, transferred, skipped, status_msg_id, running
            )
            VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?)
            ON CONFLICT(target_chat_id) DO UPDATE SET
                source_chat_id = excluded.source_chat_id,
                start_msg_id = excluded.start_msg_id,
                end_msg_id = excluded.end_msg_id,
                current_msg_id = excluded.current_msg_id,
                transferred = excluded.transferred,
                skipped = excluded.skipped,
                status_msg_id = excluded.status_msg_id,
                running = excluded.running
            """,
            (target_chat_id, source_chat_id, start_id, end_id, current_id, transferred, skipped, status_msg_id, running),
        )


def _delete_transfer_job_db(target_chat_id: int):
    with db_ctx() as conn:
        conn.execute("DELETE FROM active_transfer_jobs WHERE target_chat_id = ?", (target_chat_id,))


async def _transfer_worker(
    context_or_app,
    grp: dict,
    status_msg_id: int,
    src_chat_id: int,
    start_id: int,
    end_id: int,
    resume_from: int = None,
    init_transferred: int = 0,
    init_skipped: int = 0,
):
    bot = context_or_app.bot
    chat_id = grp["chat_id"]
    transferred = init_transferred
    skipped = init_skipped
    stopped_early = False
    mid = resume_from if resume_from is not None else start_id

    try:
        while mid <= end_id:
            if not active_transfers.get(chat_id, {}).get("running", False):
                stopped_early = True
                break

            active_transfers[chat_id]["current"] = mid

            try:
                temp = await bot.forward_message(
                    chat_id=chat_id,
                    from_chat_id=src_chat_id,
                    message_id=mid,
                )
                await safe_delete(temp)

                caption_text = temp.caption or ""

                if temp.photo:
                    photo = temp.photo[-1]
                    await route_media_item(
                        bot=bot,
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
                        bot=bot,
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

                mid += 1
                if mid % 10 == 0:
                    _save_transfer_job_db(chat_id, src_chat_id, start_id, end_id, mid, transferred, skipped, status_msg_id, 1)
                await asyncio.sleep(0.6)

            except RetryAfter as e:
                await asyncio.sleep(min(float(e.retry_after) + 1, MAX_RETRY_AFTER))
            except TelegramError:
                skipped += 1
                active_transfers[chat_id]["skipped"] = skipped
                mid += 1

        _delete_transfer_job_db(chat_id)
        header = "🛑 <b>Transfer Stopped!</b>" if stopped_early else "✅ <b>Transfer Complete!</b>"
        summary = (
            f"{header}\n"
            f"📥 Sorted Media: <b>{transferred}</b>\n"
            f"⏭ Skipped (text/deleted/duplicates): <b>{skipped}</b>"
        )
        if status_msg_id:
            try:
                await bot.edit_message_text(
                    chat_id=chat_id,
                    message_id=status_msg_id,
                    text=summary,
                    parse_mode="HTML",
                )
            except TelegramError:
                await bot.send_message(chat_id=chat_id, text=summary, parse_mode="HTML")
        else:
            await bot.send_message(chat_id=chat_id, text=summary, parse_mode="HTML")
    finally:
        active_transfers.pop(chat_id, None)


async def cmd_transfer(update: Update, context: ContextTypes.DEFAULT_TYPE):
    chat = update.effective_chat
    user = update.effective_user
    msg = update.effective_message

    if chat.type not in ("group", "supergroup") or not await is_user_admin(context, chat.id, user.id):
        return

    if active_transfers.get(chat.id, {}).get("running"):
        await msg.reply_text(
            "⏳ Is group me pehle se ek transfer chal raha hai. <code>/tstatus</code> se check karein.",
            parse_mode="HTML",
        )
        return

    with db_ctx() as conn:
        state = conn.execute("SELECT * FROM transfer_state WHERE user_id = ?", (user.id,)).fetchone()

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

    _save_transfer_job_db(chat.id, src_chat_id, start_id, end_id, start_id, 0, 0, status_msg.message_id, 1)
    asyncio.create_task(_transfer_worker(context, grp, status_msg.message_id, src_chat_id, start_id, end_id))


async def cmd_tstatus(update: Update, context: ContextTypes.DEFAULT_TYPE):
    chat = update.effective_chat
    user = update.effective_user
    msg = update.effective_message

    with db_ctx() as conn:
        state = conn.execute("SELECT * FROM transfer_state WHERE user_id = ?", (user.id,)).fetchone()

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
    if chat.type not in ("group", "supergroup") or not await is_user_admin(context, chat.id, update.effective_user.id):
        return
    if active_transfers.get(chat.id, {}).get("running"):
        active_transfers[chat.id]["running"] = False
        _delete_transfer_job_db(chat.id)
        await update.effective_message.reply_text("🛑 Transfer roka ja raha hai...")
    else:
        await update.effective_message.reply_text("Abhi koi active transfer nahi chal raha.")


# ==================== CORE ROUTING & ADMIN PRIORITY DEDUP ====================
async def route_media_item(
    bot,
    grp: dict,
    item_type: str,
    unique_key: str,
    file_id: str,
    caption: str,
    sender_is_admin: bool,
    fallback_general: bool = False,
) -> bool:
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

    if not target_topic and not fallback_general:
        return False

    with db_ctx() as conn:
        existing = conn.execute(
            "SELECT * FROM media_items WHERE chat_id = ? AND item_type = ? AND unique_key = ?",
            (chat_id, item_type, unique_key),
        ).fetchone()

    replaced_existing = False
    if existing:
        if sender_is_admin and existing["is_admin"] == 0:
            try:
                await bot.delete_message(chat_id=chat_id, message_id=existing["posted_msg_id"])
            except TelegramError:
                pass
            replaced_existing = True
        else:
            return True

    send_kwargs = {"chat_id": chat_id}
    if target_topic:
        send_kwargs["message_thread_id"] = target_topic

    try:
        if item_type == "photo":
            sent = await bot.send_photo(photo=file_id, **send_kwargs)
        else:
            sent = await bot.send_video(video=file_id, **send_kwargs)

        with db_ctx() as conn:
            conn.execute(
                """
                INSERT INTO media_items (chat_id, item_type, unique_key, topic_id, posted_msg_id, is_admin)
                VALUES (?, ?, ?, ?, ?, ?)
                ON CONFLICT(chat_id, item_type, unique_key) DO UPDATE SET
                    posted_msg_id = excluded.posted_msg_id,
                    is_admin = excluded.is_admin
                """,
                (chat_id, item_type, unique_key, target_topic or 0, sent.message_id, 1 if sender_is_admin else 0),
            )
        if not replaced_existing:
            increment_stat(chat_id, stat_col)
    except TelegramError as e:
        logger.warning(f"Failed sending {item_type} in {chat_id}: {e}")
        return False

    captions_topic = grp.get("captions_topic")
    if caption and caption.strip() and captions_topic:
        try:
            if item_type == "photo":
                await bot.send_photo(
                    chat_id=chat_id,
                    message_thread_id=captions_topic,
                    photo=file_id,
                    caption=caption,
                )
            else:
                await bot.send_video(
                    chat_id=chat_id,
                    message_thread_id=captions_topic,
                    video=file_id,
                    caption=caption,
                )
            if not replaced_existing:
                increment_stat(chat_id, "stats_captions")
        except TelegramError as e:
            logger.warning(f"Failed sending to Captions topic in {chat_id}: {e}")

    return True


async def route_link_item(
    bot,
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
    with db_ctx() as conn:
        existing = conn.execute(
            "SELECT * FROM media_items WHERE chat_id = ? AND item_type = 'link' AND unique_key = ?",
            (chat_id, norm),
        ).fetchone()

    replaced_existing = False
    if existing:
        if sender_is_admin and existing["is_admin"] == 0:
            try:
                await bot.delete_message(chat_id=chat_id, message_id=existing["posted_msg_id"])
            except TelegramError:
                pass
            replaced_existing = True
        else:
            return

    try:
        sent = await bot.send_message(
            chat_id=chat_id,
            message_thread_id=links_topic,
            text=full_text,
            disable_web_page_preview=False,
        )
        with db_ctx() as conn:
            conn.execute(
                """
                INSERT INTO media_items (chat_id, item_type, unique_key, topic_id, posted_msg_id, is_admin)
                VALUES (?, 'link', ?, ?, ?, ?)
                ON CONFLICT(chat_id, item_type, unique_key) DO UPDATE SET
                    posted_msg_id = excluded.posted_msg_id,
                    is_admin = excluded.is_admin
                """,
                (chat_id, norm, links_topic, sent.message_id, 1 if sender_is_admin else 0),
            )
        if not replaced_existing:
            increment_stat(chat_id, "stats_links")
    except TelegramError as e:
        logger.warning(f"Failed routing link in {chat_id}: {e}")


# ==================== BULK MEDIA SCHEDULER (GROUP ADMINS IN BHALU DM ONLY) ====================
def _get_selected_group_ids_for_user(user_id: int) -> list:
    with db_ctx() as conn:
        rows = conn.execute("""
            SELECT s.chat_id FROM user_schedule_groups s
            JOIN groups g ON s.chat_id = g.chat_id
            WHERE s.user_id = ? AND g.is_active = 1
            ORDER BY g.title ASC
        """, (user_id,)).fetchall()
        return [r["chat_id"] for r in rows]


def _build_schedule_keyboard(user_id: int, eligible_groups: list[dict]) -> InlineKeyboardMarkup:
    selected = set(_get_selected_group_ids_for_user(user_id))
    rows = []
    for g in eligible_groups:
        cid = g["chat_id"]
        mark = "✅" if cid in selected else "⬜"
        title = (g["title"] or str(cid))[:28]
        rows.append([InlineKeyboardButton(f"{mark} {title}", callback_data=f"sched:toggle:{cid}")])

    rows.append([
        InlineKeyboardButton("☑️ Select All", callback_data="sched:all"),
        InlineKeyboardButton("🔲 Clear All", callback_data="sched:none"),
    ])
    rows.append([
        InlineKeyboardButton("➕ New Batch (Start Adding Media)", callback_data="sched:newbatch"),
    ])
    return InlineKeyboardMarkup(rows)


async def cmd_schedule(update: Update, context: ContextTypes.DEFAULT_TYPE):
    chat = update.effective_chat
    user = update.effective_user

    # Strictly DM only
    if chat.type != "private":
        try:
            await update.effective_message.reply_text("⚠️ <code>/schedule</code> sirf Bhalu ke personal DM me use karein.", parse_mode="HTML")
        except TelegramError:
            pass
        return

    eligible_groups = await get_admin_groups_for_user(context.bot, user.id)
    if not eligible_groups:
        await update.message.reply_text(
            "❌ <b>Access Denied!</b>\n"
            "<code>/schedule</code> sirf Group Admins use kar sakte hain.\n"
            "Pehle kisi group me Bhalu ko add karke <code>/start</code> chalayein aur confirm karein ki aap us group ke Admin hain.",
            parse_mode="HTML",
        )
        return

    # Clean up selections for groups where user is no longer admin
    eligible_ids = {g["chat_id"] for g in eligible_groups}
    with db_ctx() as conn:
        for cid in _get_selected_group_ids_for_user(user.id):
            if cid not in eligible_ids:
                conn.execute("DELETE FROM user_schedule_groups WHERE user_id = ? AND chat_id = ?", (user.id, cid))

    selected_count = len(_get_selected_group_ids_for_user(user.id))
    paused = get_config(f"scheduler_paused_{user.id}", "0") == "1"
    state_label = "⏸️ Paused" if paused else "▶️ Active (Every 15 min)"

    await update.message.reply_text(
        f"🗓️ <b>Media Scheduler Setup (DM)</b>\n\n"
        f"• <b>Engine Status:</b> {state_label}\n"
        f"• <b>Your Admin Groups:</b> {len(eligible_groups)}\n"
        f"• <b>Selected Groups:</b> {selected_count}\n\n"
        f"Neeche se apne admin groups select/deselect karein, phir <b>New Batch</b> dabakar is DM me photos, videos, ya text bhejein:",
        reply_markup=_build_schedule_keyboard(user.id, eligible_groups),
        parse_mode="HTML",
    )


async def on_schedule_callback(update: Update, context: ContextTypes.DEFAULT_TYPE):
    query = update.callback_query
    user = query.from_user

    if query.message.chat.type != "private":
        await query.answer("DM only!", show_alert=True)
        return

    eligible_groups = await get_admin_groups_for_user(context.bot, user.id)
    if not eligible_groups:
        await query.answer("Sirf Group Admins use kar sakte hain!", show_alert=True)
        return

    eligible_ids = {g["chat_id"] for g in eligible_groups}
    parts = query.data.split(":")
    action = parts[1]

    if action == "toggle" and len(parts) == 3:
        cid = int(parts[2])
        if cid not in eligible_ids:
            await query.answer("Aap is group ke admin nahi hain!", show_alert=True)
            return
        await query.answer()
        with db_ctx() as conn:
            if conn.execute(
                "SELECT 1 FROM user_schedule_groups WHERE user_id = ? AND chat_id = ?", (user.id, cid)
            ).fetchone():
                conn.execute("DELETE FROM user_schedule_groups WHERE user_id = ? AND chat_id = ?", (user.id, cid))
            else:
                conn.execute(
                    "INSERT OR IGNORE INTO user_schedule_groups (user_id, chat_id) VALUES (?, ?)", (user.id, cid)
                )

    elif action == "all":
        await query.answer()
        with db_ctx() as conn:
            for cid in eligible_ids:
                conn.execute(
                    "INSERT OR IGNORE INTO user_schedule_groups (user_id, chat_id) VALUES (?, ?)", (user.id, cid)
                )

    elif action == "none":
        await query.answer()
        with db_ctx() as conn:
            conn.execute("DELETE FROM user_schedule_groups WHERE user_id = ?", (user.id,))

    elif action == "newbatch":
        selected_ids = [cid for cid in _get_selected_group_ids_for_user(user.id) if cid in eligible_ids]
        if not selected_ids:
            await query.answer("Pehle kam se kam 1 group select karein!", show_alert=True)
            return
        await query.answer()
        now_str = datetime.now(timezone.utc).strftime("%Y-%m-%d %H:%M UTC")
        with db_ctx() as conn:
            cur = conn.execute(
                "INSERT INTO schedule_batches (user_id, name, created_at, status) VALUES (?, ?, ?, 'active')",
                (user.id, f"Batch {now_str}", now_str),
            )
            batch_id = cur.lastrowid

        dm_draft_queues[user.id] = {"batch_id": batch_id, "count": 0}
        await query.edit_message_text(
            f"📥 <b>Batch #{batch_id} Ready!</b>\n"
            f"Selected Groups: <b>{len(selected_ids)}</b>\n\n"
            f"Ab is DM me apni photos, videos, ya text messages bhejte jayein (1 se 3,000+ tak).\n"
            f"Har 15 minute me next group me delivery hoti rahegi.\n"
            f"Status dekhne ke liye <code>/schedule_status</code> aur queue ke liye <code>/queue</code> bhejein.",
            parse_mode="HTML",
        )
        return

    try:
        await query.edit_message_reply_markup(reply_markup=_build_schedule_keyboard(user.id, eligible_groups))
    except TelegramError:
        pass


def _enqueue_dm_item(
    user_id: int,
    selected_ids: list[int],
    media_type: str,
    file_id: str = "",
    file_unique_id: str = "",
    caption: str = "",
    text_content: str = "",
) -> tuple[int, int]:
    if not selected_ids:
        return 0, 0

    now_str = datetime.now(timezone.utc).strftime("%Y-%m-%d %H:%M UTC")
    with db_ctx() as conn:
        draft = dm_draft_queues.get(user_id)
        if not draft:
            cur = conn.execute(
                "INSERT INTO schedule_batches (user_id, name, created_at, status) VALUES (?, ?, ?, 'active')",
                (user_id, f"Batch {now_str}", now_str),
            )
            batch_id = cur.lastrowid
            dm_draft_queues[user_id] = {"batch_id": batch_id, "count": 0}
        else:
            batch_id = draft["batch_id"]

        cur = conn.execute(
            """
            INSERT INTO schedule_items (batch_id, user_id, media_type, file_id, file_unique_id, caption, text_content, created_at)
            VALUES (?, ?, ?, ?, ?, ?, ?, ?)
            """,
            (batch_id, user_id, media_type, file_id, file_unique_id, caption, text_content, now_str),
        )
        item_id = cur.lastrowid

        for cid in selected_ids:
            conn.execute(
                """
                INSERT OR IGNORE INTO schedule_deliveries (batch_id, item_id, user_id, chat_id, status, updated_at)
                VALUES (?, ?, ?, ?, 'pending', ?)
                """,
                (batch_id, item_id, user_id, cid, now_str),
            )

    dm_draft_queues[user_id]["count"] += 1
    return batch_id, dm_draft_queues[user_id]["count"]


async def _check_dm_admin_access(update: Update, context: ContextTypes.DEFAULT_TYPE) -> bool:
    if update.effective_chat.type != "private":
        return False
    eligible = await get_admin_groups_for_user(context.bot, update.effective_user.id)
    return bool(eligible)


async def cmd_pause(update: Update, context: ContextTypes.DEFAULT_TYPE):
    if not await _check_dm_admin_access(update, context):
        return
    uid = update.effective_user.id
    set_config(f"scheduler_paused_{uid}", "1")
    await update.message.reply_text("⏸️ <b>Aapka Scheduler Paused!</b>\nQueue safe hai; resume karne ke liye <code>/resume</code> bhejein.", parse_mode="HTML")


async def cmd_resume(update: Update, context: ContextTypes.DEFAULT_TYPE):
    if not await _check_dm_admin_access(update, context):
        return
    uid = update.effective_user.id
    set_config(f"scheduler_paused_{uid}", "0")
    await update.message.reply_text("▶️ <b>Aapka Scheduler Resumed!</b>\nPending queue har 15 minute me deliver hogi.", parse_mode="HTML")


async def cmd_queue(update: Update, context: ContextTypes.DEFAULT_TYPE):
    if not await _check_dm_admin_access(update, context):
        return
    uid = update.effective_user.id

    with db_ctx() as conn:
        rows = conn.execute("""
            SELECT b.batch_id, b.name,
                   COUNT(DISTINCT i.item_id) AS total_items,
                   SUM(CASE WHEN d.status = 'pending' THEN 1 ELSE 0 END) AS pending_cnt,
                   SUM(CASE WHEN d.status = 'sent' THEN 1 ELSE 0 END) AS sent_cnt,
                   SUM(CASE WHEN d.status = 'skipped' THEN 1 ELSE 0 END) AS skipped_cnt
            FROM schedule_batches b
            LEFT JOIN schedule_items i ON b.batch_id = i.batch_id
            LEFT JOIN schedule_deliveries d ON b.batch_id = d.batch_id
            WHERE b.user_id = ?
            GROUP BY b.batch_id
            ORDER BY b.batch_id DESC
            LIMIT 15
        """, (uid,)).fetchall()

    if not rows:
        await update.message.reply_text("📭 Aapki queue abhi khaali hai.")
        return

    lines = ["📋 <b>Your Scheduler Batches &amp; Queue:</b>\n"]
    for r in rows:
        lines.append(
            f"• <b>Batch #{r['batch_id']}</b> ({esc(r['name'])})\n"
            f"  📦 Items: {r['total_items']} | ⏳ Pending: {r['pending_cnt'] or 0} | "
            f"✅ Sent: {r['sent_cnt'] or 0} | ⚠️ Skipped: {r['skipped_cnt'] or 0}"
        )
    await update.message.reply_text("\n".join(lines), parse_mode="HTML")


async def cmd_scheduled(update: Update, context: ContextTypes.DEFAULT_TYPE):
    if not await _check_dm_admin_access(update, context):
        return
    uid = update.effective_user.id

    with db_ctx() as conn:
        rows = conn.execute("""
            SELECT d.delivery_id, d.batch_id, d.item_id, g.title, i.media_type
            FROM schedule_deliveries d
            LEFT JOIN groups g ON d.chat_id = g.chat_id
            LEFT JOIN schedule_items i ON d.item_id = i.item_id
            WHERE d.status = 'pending' AND d.user_id = ?
            ORDER BY d.item_id ASC, d.delivery_id ASC
            LIMIT 20
        """, (uid,)).fetchall()

    if not rows:
        await update.message.reply_text("✅ Koi pending scheduled delivery nahi bachi hai.")
        return

    lines = ["🕒 <b>Next 20 Pending Deliveries (15-min interval):</b>\n"]
    for idx, r in enumerate(rows, start=1):
        lines.append(
            f"{idx}. Batch #{r['batch_id']} | Item #{r['item_id']} ({r['media_type']}) ➡️ <b>{esc(r['title'] or 'Group')}</b>"
        )
    await update.message.reply_text("\n".join(lines), parse_mode="HTML")


async def cmd_schedule_status(update: Update, context: ContextTypes.DEFAULT_TYPE):
    if not await _check_dm_admin_access(update, context):
        return
    uid = update.effective_user.id

    with db_ctx() as conn:
        stats = conn.execute("""
            SELECT
                SUM(CASE WHEN status = 'pending' THEN 1 ELSE 0 END) AS pending_cnt,
                SUM(CASE WHEN status = 'sent' THEN 1 ELSE 0 END) AS sent_cnt,
                SUM(CASE WHEN status = 'skipped' THEN 1 ELSE 0 END) AS skipped_cnt
            FROM schedule_deliveries
            WHERE user_id = ?
        """, (uid,)).fetchone()

    paused = get_config(f"scheduler_paused_{uid}", "0") == "1"
    last_run = int(get_config("scheduler_last_run", "0") or "0")
    pending = stats["pending_cnt"] or 0
    sent = stats["sent_cnt"] or 0
    skipped = stats["skipped_cnt"] or 0

    if paused:
        next_info = "⏸️ Paused"
    elif pending == 0:
        next_info = "⚪ Queue empty"
    elif last_run == 0:
        next_info = "🚀 Ready (running shortly)"
    else:
        rem = max(0, (last_run + SCHEDULER_INTERVAL_SEC) - int(time.time()))
        mins, secs = divmod(rem, 60)
        next_info = f"⏳ ~{mins}m {secs}s me next delivery"

    await update.message.reply_text(
        f"📊 <b>Scheduler Live Status</b>\n\n"
        f"• <b>State:</b> {'Paused' if paused else 'Running'}\n"
        f"• <b>Next Delivery:</b> {next_info}\n"
        f"• <b>Selected Groups:</b> {len(_get_selected_group_ids_for_user(uid))}\n\n"
        f"⏳ <b>Pending Deliveries:</b> {pending}\n"
        f"✅ <b>Delivered:</b> {sent}\n"
        f"⚠️ <b>Skipped (Failed):</b> {skipped}",
        parse_mode="HTML",
    )


async def cmd_cancelqueue(update: Update, context: ContextTypes.DEFAULT_TYPE):
    if not await _check_dm_admin_access(update, context):
        return
    uid = update.effective_user.id

    with db_ctx() as conn:
        cur = conn.execute("DELETE FROM schedule_deliveries WHERE status = 'pending' AND user_id = ?", (uid,))
        deleted = cur.rowcount

    dm_draft_queues.pop(uid, None)
    await update.message.reply_text(
        f"🗑️ <b>Pending Queue Cleared!</b>\nAapki {deleted} pending deliveries cancel kar di gayi hain.",
        parse_mode="HTML",
    )


async def cmd_skipped(update: Update, context: ContextTypes.DEFAULT_TYPE):
    if not await _check_dm_admin_access(update, context):
        return
    uid = update.effective_user.id

    with db_ctx() as conn:
        rows = conn.execute("""
            SELECT d.delivery_id, d.batch_id, d.item_id, d.error_msg, g.title, i.media_type
            FROM schedule_deliveries d
            LEFT JOIN groups g ON d.chat_id = g.chat_id
            LEFT JOIN schedule_items i ON d.item_id = i.item_id
            WHERE d.status = 'skipped' AND d.user_id = ?
            ORDER BY d.delivery_id DESC
            LIMIT 25
        """, (uid,)).fetchall()

    if not rows:
        await update.message.reply_text("✅ Koi skipped/failed delivery nahi hai!")
        return

    lines = [f"⚠️ <b>Skipped Deliveries (Latest {len(rows)}):</b>\n"]
    for r in rows:
        lines.append(
            f"• ID #{r['delivery_id']} | Batch #{r['batch_id']} ({r['media_type']}) ➡️ <b>{esc(r['title'] or 'Group')}</b>\n"
            f"  Reason: <code>{esc(r['error_msg'][:80])}</code>"
        )
    lines.append("\nSabko retry karne ke liye <code>/restartskipped</code> bhejein.")
    await update.message.reply_text("\n".join(lines), parse_mode="HTML")


async def cmd_restartskipped(update: Update, context: ContextTypes.DEFAULT_TYPE):
    if not await _check_dm_admin_access(update, context):
        return
    uid = update.effective_user.id

    with db_ctx() as conn:
        cur = conn.execute(
            "UPDATE schedule_deliveries SET status = 'pending', error_msg = '' WHERE status = 'skipped' AND user_id = ?",
            (uid,),
        )
        count = cur.rowcount

    await update.message.reply_text(
        f"🔄 <b>{count} Skipped Deliveries Re-queued!</b>\n"
        f"Already delivered groups me duplicate nahi jayega; sirf failed deliveries retry hongi.",
        parse_mode="HTML",
    )


async def _deliver_single_scheduled_item(app: Application, delivery: dict) -> tuple[bool, str]:
    chat_id = delivery["chat_id"]
    sender_uid = delivery.get("user_id") or 0
    grp = get_group(chat_id)
    if not grp or grp.get("is_active") == 0:
        return False, "Group inactive or bot removed"

    # Verify sender is still admin of target group (or owner)
    if sender_uid and not is_owner(sender_uid):
        try:
            member = await app.bot.get_chat_member(chat_id, sender_uid)
            if member.status not in ("administrator", "creator"):
                return False, "Sender is no longer group admin"
        except TelegramError as e:
            return False, f"Admin check failed: {e}"

    mtype = delivery["media_type"]
    caption = delivery["caption"] or ""
    text_content = delivery["text_content"] or ""
    file_id = delivery["file_id"] or ""
    unique_key = delivery["file_unique_id"] or f"sched_{delivery['item_id']}"

    while True:
        try:
            if mtype == "text":
                await app.bot.send_message(chat_id=chat_id, text=text_content)
                return True, ""

            if grp.get("setup_mode") == "topics":
                ok = await route_media_item(
                    bot=app.bot,
                    grp=grp,
                    item_type=mtype,
                    unique_key=unique_key,
                    file_id=file_id,
                    caption=caption,
                    sender_is_admin=True,
                    fallback_general=True,
                )
                return (True, "") if ok else (False, "Topic routing send failed")
            else:
                if mtype == "photo":
                    await app.bot.send_photo(chat_id=chat_id, photo=file_id, caption=caption or None)
                    increment_stat(chat_id, "stats_pics")
                else:
                    await app.bot.send_video(chat_id=chat_id, video=file_id, caption=caption or None)
                    stat_col = "stats_long" if mtype == "long_video" else "stats_videos"
                    increment_stat(chat_id, stat_col)
                return True, ""

        except RetryAfter as e:
            await asyncio.sleep(min(float(e.retry_after) + 1, MAX_RETRY_AFTER))
        except TelegramError as e:
            return False, str(e)


async def scheduler_background_loop(app: Application):
    """Persistent DB queue worker: delivers 1 item to next selected group every 15 minutes."""
    await asyncio.sleep(15)
    while True:
        try:
            now_ts = int(time.time())
            last_run = int(get_config("scheduler_last_run", "0") or "0")

            if now_ts - last_run >= SCHEDULER_INTERVAL_SEC:
                with db_ctx() as conn:
                    pending_rows = conn.execute("""
                        SELECT d.delivery_id, d.batch_id, d.item_id, d.user_id, d.chat_id,
                               i.media_type, i.file_id, i.file_unique_id, i.caption, i.text_content
                        FROM schedule_deliveries d
                        JOIN schedule_items i ON d.item_id = i.item_id
                        WHERE d.status = 'pending'
                        ORDER BY d.item_id ASC, d.delivery_id ASC
                        LIMIT 25
                    """).fetchall()

                chosen = None
                for r in pending_rows:
                    uid = r["user_id"] or 0
                    if get_config(f"scheduler_paused_{uid}", "0") != "1":
                        chosen = dict(r)
                        break

                if chosen:
                    success, err = await _deliver_single_scheduled_item(app, chosen)
                    now_str = datetime.now(timezone.utc).strftime("%Y-%m-%d %H:%M UTC")
                    new_status = "sent" if success else "skipped"

                    with db_ctx() as conn:
                        conn.execute(
                            """
                            UPDATE schedule_deliveries
                            SET status = ?, error_msg = ?, updated_at = ?
                            WHERE delivery_id = ?
                            """,
                            (new_status, err, now_str, chosen["delivery_id"]),
                        )

                    set_config("scheduler_last_run", str(int(time.time())))
                    if not success:
                        logger.warning(f"Scheduled delivery #{chosen['delivery_id']} skipped: {err}")
        except Exception as e:
            logger.warning(f"Scheduler loop error: {e}")

        await asyncio.sleep(15)


# ==================== SAFE SQLITE BACKUP & VALIDATED RESTORE ====================
def _create_sqlite_snapshot() -> str:
    """Uses SQLite Online Backup API for a corruption-free snapshot even in WAL mode."""
    fd, path = tempfile.mkstemp(prefix="bhalu_backup_", suffix=".db")
    os.close(fd)
    src = sqlite3.connect(DB_PATH, timeout=30)
    dst = sqlite3.connect(path)
    try:
        src.backup(dst)
    finally:
        dst.close()
        src.close()
    return path


async def cmd_backupdb(update: Update, context: ContextTypes.DEFAULT_TYPE):
    if update.effective_chat.type != "private" or not is_owner(update.effective_user.id):
        return

    if not os.path.exists(DB_PATH):
        await update.message.reply_text("⚠️ Database file nahi mili.")
        return

    snap_path = _create_sqlite_snapshot()
    try:
        with open(snap_path, "rb") as f:
            await update.message.reply_document(
                document=f,
                filename=f"bhalu_backup_{datetime.now(timezone.utc).strftime('%Y%m%d_%H%M%S')}.db",
                caption=(
                    "💾 <b>Bhalu Safe Database Snapshot</b>\n"
                    "Restore karne ke liye is file par reply karke <code>/restoredb</code> likhein ya file DM me bhejein."
                ),
                parse_mode="HTML",
            )
    except Exception as e:
        await update.message.reply_text(f"❌ Backup failed: {esc(e)}", parse_mode="HTML")
    finally:
        if os.path.exists(snap_path):
            os.remove(snap_path)


async def _validate_and_prompt_restore(update: Update, context: ContextTypes.DEFAULT_TYPE, doc):
    if not doc or not (doc.file_name or "").lower().endswith((".db", ".sqlite", ".sqlite3")):
        await update.effective_message.reply_text("⚠️ Sirf valid <code>.db</code> / <code>.sqlite3</code> backup file bhejein.", parse_mode="HTML")
        return

    tg_file = await doc.get_file()
    fd, incoming = tempfile.mkstemp(prefix="bhalu_restore_", suffix=".db")
    os.close(fd)

    try:
        await tg_file.download_to_drive(incoming)
        chk_conn = sqlite3.connect(incoming)
        try:
            tables = {r[0] for r in chk_conn.execute("SELECT name FROM sqlite_master WHERE type='table'").fetchall()}
            if not {"bot_config", "groups", "media_items", "warnings"}.issubset(tables):
                await update.effective_message.reply_text("❌ Invalid backup file: Bhalu ke tables missing hain.")
                return
            integrity = chk_conn.execute("PRAGMA integrity_check").fetchone()[0]
            if integrity != "ok":
                await update.effective_message.reply_text("❌ Backup file corrupted hai (integrity check failed).")
                return
        finally:
            chk_conn.close()

        old_pending = context.user_data.get("pending_restore_path")
        if old_pending and os.path.exists(old_pending):
            os.remove(old_pending)
        context.user_data["pending_restore_path"] = incoming
        incoming = None

        keyboard = InlineKeyboardMarkup([[
            InlineKeyboardButton("✅ Confirm Restore", callback_data="restore:confirm"),
            InlineKeyboardButton("❌ Cancel", callback_data="restore:cancel"),
        ]])
        await update.effective_message.reply_text(
            "⚠️ <b>Backup File Verified!</b>\n"
            "Confirm dabane par current database replace ho jayega (ek safety copy server par save rahegi):",
            reply_markup=keyboard,
            parse_mode="HTML",
        )
    except Exception as e:
        await update.effective_message.reply_text(f"❌ Restore validation error: {esc(e)}", parse_mode="HTML")
    finally:
        if incoming and os.path.exists(incoming):
            os.remove(incoming)


async def cmd_restoredb(update: Update, context: ContextTypes.DEFAULT_TYPE):
    if update.effective_chat.type != "private" or not is_owner(update.effective_user.id):
        return

    msg = update.effective_message
    if msg.reply_to_message and msg.reply_to_message.document:
        await _validate_and_prompt_restore(update, context, msg.reply_to_message.document)
        return

    await msg.reply_text(
        "📥 Apni <code>.db</code> backup file is DM me bhejein (ya backup file par reply karke <code>/restoredb</code> likhein).",
        parse_mode="HTML",
    )


async def on_restore_document(update: Update, context: ContextTypes.DEFAULT_TYPE):
    if update.effective_chat.type != "private" or not is_owner(update.effective_user.id):
        return
    await _validate_and_prompt_restore(update, context, update.effective_message.document)


async def on_restore_callback(update: Update, context: ContextTypes.DEFAULT_TYPE):
    query = update.callback_query
    if not is_owner(query.from_user.id):
        await query.answer("Owner only!", show_alert=True)
        return

    action = query.data.split(":", 1)[1]
    pending_path = context.user_data.get("pending_restore_path")

    if action == "cancel":
        await query.answer("Cancelled")
        if pending_path and os.path.exists(pending_path):
            os.remove(pending_path)
        context.user_data.pop("pending_restore_path", None)
        await query.edit_message_text("❌ Restore cancel kar diya gaya. Purana database safe hai.")
        return

    if not pending_path or not os.path.exists(pending_path):
        await query.answer("Backup file expire ho gayi, dobara bhejein.", show_alert=True)
        return

    await query.answer("Restoring...")
    safety_snap = None
    try:
        if os.path.exists(DB_PATH):
            safety_snap = _create_sqlite_snapshot()
            shutil.copy2(safety_snap, f"{DB_PATH}.pre_restore.bak")

        for suffix in ("-wal", "-shm"):
            if os.path.exists(DB_PATH + suffix):
                os.remove(DB_PATH + suffix)

        shutil.move(pending_path, DB_PATH)
        init_db()
        await query.edit_message_text(
            "✅ <b>Database Successfully Restored!</b>\nSaara purana data aur queues wapas aa gayi hain.",
            parse_mode="HTML",
        )
    except Exception as e:
        await query.edit_message_text(f"❌ Restore failed: {esc(e)}", parse_mode="HTML")
    finally:
        if safety_snap and os.path.exists(safety_snap):
            os.remove(safety_snap)
        if pending_path and os.path.exists(pending_path):
            os.remove(pending_path)
        context.user_data.pop("pending_restore_path", None)


async def auto_db_backup_loop(app: Application):
    """Sends a corruption-free SQLite backup to Owner DM every 6 hours."""
    await asyncio.sleep(120)
    while True:
        try:
            owner_id = get_owner_id()
            if owner_id and os.path.exists(DB_PATH):
                last_bk = int(get_config("last_auto_backup", "0") or "0")
                if int(time.time()) - last_bk >= AUTO_BACKUP_INTERVAL_SEC:
                    snap_path = _create_sqlite_snapshot()
                    try:
                        with open(snap_path, "rb") as f:
                            await app.bot.send_document(
                                chat_id=owner_id,
                                document=f,
                                filename=f"bhalu_auto_{datetime.now(timezone.utc).strftime('%Y%m%d_%H%M')}.db",
                                caption="🔄 <b>Auto Database Backup (6-Hour Render Safety)</b>",
                                parse_mode="HTML",
                            )
                        set_config("last_auto_backup", str(int(time.time())))
                    finally:
                        if os.path.exists(snap_path):
                            os.remove(snap_path)
        except Exception as e:
            logger.warning(f"Auto DB backup error: {e}")
        await asyncio.sleep(900)


# ==================== NON-ADMIN COMMAND BLOCKER & PRIVATE DM HANDLER ====================
async def on_non_admin_group_command(update: Update, context: ContextTypes.DEFAULT_TYPE):
    """Blocks any /command sent by a non-admin in groups, issues a warning, and stops propagation."""
    msg = update.effective_message
    chat = update.effective_chat
    user = update.effective_user

    if not msg or not user or user.is_bot:
        return
    if chat.type not in ("group", "supergroup"):
        return

    if await is_user_admin(context, chat.id, user.id):
        return

    await safe_delete(msg)
    await issue_warning(update, context, chat.id, user, is_external_link=False)
    raise ApplicationHandlerStop


async def on_private_message(update: Update, context: ContextTypes.DEFAULT_TYPE):
    """Handles Group Admin DM media/text queueing for the scheduler."""
    msg = update.effective_message
    user = update.effective_user
    if not msg or not user or user.is_bot:
        return

    eligible_groups = await get_admin_groups_for_user(context.bot, user.id)
    if not eligible_groups:
        return

    eligible_ids = {g["chat_id"] for g in eligible_groups}
    selected = [cid for cid in _get_selected_group_ids_for_user(user.id) if cid in eligible_ids]

    if not selected:
        await msg.reply_text(
            "⚠️ Koi group selected nahi hai. Pehle <code>/schedule</code> bhejkar apne admin groups select karein.",
            parse_mode="HTML",
        )
        return

    batch_id = 0
    count = 0

    if msg.photo:
        photo = msg.photo[-1]
        batch_id, count = _enqueue_dm_item(
            user_id=user.id,
            selected_ids=selected,
            media_type="photo",
            file_id=photo.file_id,
            file_unique_id=photo.file_unique_id,
            caption=msg.caption or "",
        )
    elif msg.video:
        video = msg.video
        is_long = (video.duration or 0) > LONG_VIDEO_SECONDS
        mtype = "long_video" if is_long else "video"
        batch_id, count = _enqueue_dm_item(
            user_id=user.id,
            selected_ids=selected,
            media_type=mtype,
            file_id=video.file_id,
            file_unique_id=video.file_unique_id,
            caption=msg.caption or "",
        )
    elif msg.text:
        batch_id, count = _enqueue_dm_item(
            user_id=user.id,
            selected_ids=selected,
            media_type="text",
            text_content=msg.text,
        )
    else:
        return

    if batch_id and (count == 1 or count % 10 == 0):
        await msg.reply_text(
            f"✅ <b>Batch #{batch_id}:</b> {count} item(s) queued for <b>{len(selected)}</b> selected groups!",
            parse_mode="HTML",
        )


# ==================== MAIN GROUP MESSAGE HANDLER ====================
async def on_group_message(update: Update, context: ContextTypes.DEFAULT_TYPE):
    msg = update.effective_message
    chat = update.effective_chat
    user = update.effective_user

    if not msg or not user or user.is_bot or chat.type not in ("group", "supergroup"):
        return

    ensure_group(chat.id, chat.title or "Unnamed")
    grp = get_group(chat.id)
    sender_is_admin = await is_user_admin(context, chat.id, user.id)

    text_content = msg.text or msg.caption or ""
    thread_id = msg.message_thread_id

    # 0. HANDLE INTERACTIVE /setcount NUMERIC INPUT FROM ADMIN
    pending = awaiting_input.get((chat.id, user.id))
    if pending and pending.get("mode") == "setcount" and msg.text and sender_is_admin:
        raw_num = msg.text.strip()
        if raw_num.isdigit():
            val = int(raw_num)
            field = pending["field"]
            update_group_field(chat.id, field, val)
            awaiting_input.pop((chat.id, user.id), None)
            await safe_delete(msg)

            updated_grp = get_group(chat.id)
            total = (
                int(updated_grp.get("stats_pics") or 0)
                + int(updated_grp.get("stats_videos") or 0)
                + int(updated_grp.get("stats_long") or 0)
            )
            try:
                await context.bot.edit_message_text(
                    chat_id=chat.id,
                    message_id=pending["menu_msg_id"],
                    text=(
                        f"✅ Value updated!\n\n"
                        f"🔢 <b>Initial / Historical Media Count Setup</b>\n"
                        f"• <b>Total Media:</b> {total}\n"
                        f"Agli category select karein ya <b>Done</b> dabayein:"
                    ),
                    reply_markup=build_setcount_keyboard(updated_grp),
                    parse_mode="HTML",
                )
            except TelegramError:
                await context.bot.send_message(
                    chat_id=chat.id,
                    text="✅ Count updated! Agli category select karein:",
                    reply_markup=build_setcount_keyboard(updated_grp),
                    parse_mode="HTML",
                )
            return
        else:
            await msg.reply_text("⚠️ Sirf valid number bhejein (jaise <code>250</code>).", parse_mode="HTML")
            return

    # 1. ANTI-SPAM & EXTERNAL GROUP/BOT LINK CHECK (NON-ADMINS ONLY)
    if not sender_is_admin:
        if has_external_group_or_bot_link(text_content):
            await safe_delete(msg)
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
                await safe_delete(msg)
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
                await safe_delete(msg)
                await issue_warning(update, context, chat.id, user, is_external_link=False)
                return

    # 2. @Bhalu Hi -> REPLY WITH GROUP STATISTICS
    if msg.text:
        bot_username = (context.bot.username or "").lower()
        lowered = msg.text.strip().lower()
        tagged_bot = (bot_username and f"@{bot_username}" in lowered) or ("@bhalu" in lowered)
        if tagged_bot and re.search(r"\bhi\b", lowered):
            stats_text = await format_group_stats_message(context, chat.id)
            await msg.reply_text(stats_text, parse_mode="HTML")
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

    # 3. HANDLE PHOTOS
    if msg.photo:
        photo = msg.photo[-1]
        await safe_delete(msg)
        await route_media_item(
            bot=context.bot,
            grp=grp,
            item_type="photo",
            unique_key=photo.file_unique_id,
            file_id=photo.file_id,
            caption=msg.caption or "",
            sender_is_admin=sender_is_admin,
        )
        if urls:
            await route_link_item(context.bot, grp, urls[0], text_content, sender_is_admin)
        return

    # 4. HANDLE VIDEOS
    if msg.video:
        video = msg.video
        is_long = (video.duration or 0) > LONG_VIDEO_SECONDS
        item_type = "long_video" if is_long else "video"
        await safe_delete(msg)
        await route_media_item(
            bot=context.bot,
            grp=grp,
            item_type=item_type,
            unique_key=video.file_unique_id,
            file_id=video.file_id,
            caption=msg.caption or "",
            sender_is_admin=sender_is_admin,
        )
        if urls:
            await route_link_item(context.bot, grp, urls[0], text_content, sender_is_admin)
        return

    # 5. HANDLE LINKS (TEXT MESSAGES WITH URL)
    if urls:
        await safe_delete(msg)
        await route_link_item(context.bot, grp, urls[0], text_content, sender_is_admin)
        return

    # 6. AUTO-SHIFT PLAIN TEXT SENT INSIDE MANAGED MEDIA/LINKS TOPICS (NO WARNING)
    if msg.text and thread_id in managed_topics:
        await safe_delete(msg)
        try:
            await context.bot.send_message(
                chat_id=chat.id,
                text=f"💬 <b>{esc(user.full_name)}:</b> {esc(msg.text)}",
                parse_mode="HTML",
            )
        except TelegramError as e:
            logger.warning(f"Failed shifting text from topic to General: {e}")


# ==================== START, STOP & RESTART RECOVERY ====================
async def on_bot_startup(app: Application):
    with db_ctx() as conn:
        jobs = [dict(r) for r in conn.execute("SELECT * FROM active_transfer_jobs WHERE running = 1").fetchall()]

    for job in jobs:
        target_id = job["target_chat_id"]
        grp = get_group(target_id)
        if grp:
            active_transfers[target_id] = {
                "running": True,
                "current": job["current_msg_id"],
                "start": job["start_msg_id"],
                "end": job["end_msg_id"],
                "transferred": job["transferred"],
                "skipped": job["skipped"],
            }
            asyncio.create_task(
                _transfer_worker(
                    app,
                    grp,
                    job["status_msg_id"],
                    job["source_chat_id"],
                    job["start_msg_id"],
                    job["end_msg_id"],
                    resume_from=job["current_msg_id"],
                    init_transferred=job["transferred"],
                    init_skipped=job["skipped"],
                )
            )

    owner_id = get_owner_id()
    if owner_id:
        try:
            await app.bot.send_message(
                chat_id=owner_id,
                text="🟢 <b>Bhalu Bot Online!</b>\nServer start ho gaya hai aur pending queues/tasks restore kar diye gaye hain.",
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

    # Membership & Join Requests
    app.add_handler(ChatMemberHandler(on_my_chat_member, ChatMemberHandler.MY_CHAT_MEMBER))
    app.add_handler(ChatMemberHandler(on_chat_member_update, ChatMemberHandler.CHAT_MEMBER))
    app.add_handler(ChatJoinRequestHandler(on_chat_join_request))

    # Block non-admin slash commands in groups FIRST (Group -1)
    app.add_handler(
        MessageHandler(filters.ChatType.GROUPS & filters.COMMAND, on_non_admin_group_command),
        group=-1,
    )

    # Core & Group Commands
    app.add_handler(CommandHandler("setowner", cmd_setowner))
    app.add_handler(CommandHandler("start", cmd_start))
    app.add_handler(CommandHandler("help", cmd_help))
    app.add_handler(CommandHandler("groups", cmd_groups))
    app.add_handler(CommandHandler("id", cmd_id))
    app.add_handler(CommandHandler("lockname", cmd_lockname))
    app.add_handler(CommandHandler("setrules", cmd_setrules))
    app.add_handler(CommandHandler("setwelcome", cmd_setwelcome))
    app.add_handler(CommandHandler("setexit", cmd_setexit))

    # Topic Setup Commands
    app.add_handler(CommandHandler("setpics", cmd_setpics))
    app.add_handler(CommandHandler("setvideos", cmd_setvideos))
    app.add_handler(CommandHandler("setlongvideos", cmd_setlongvideos))
    app.add_handler(CommandHandler("setlinks", cmd_setlinks))
    app.add_handler(CommandHandler("setcaptions", cmd_setcaptions))

    # Statistics Commands
    app.add_handler(CommandHandler("latestcount", cmd_latestcount))
    app.add_handler(CommandHandler("setcount", cmd_setcount))

    # Transfer Commands
    app.add_handler(CommandHandler("setstart", cmd_setstart))
    app.add_handler(CommandHandler("setend", cmd_setend))
    app.add_handler(CommandHandler("transfer", cmd_transfer))
    app.add_handler(CommandHandler("tstatus", cmd_tstatus))
    app.add_handler(CommandHandler("stoptransfer", cmd_stoptransfer))

    # Scheduler Commands (Group Admins in Bhalu DM) & DB Backup Commands (Owner DM)
    app.add_handler(CommandHandler("schedule", cmd_schedule))
    app.add_handler(CommandHandler("pause", cmd_pause))
    app.add_handler(CommandHandler("resume", cmd_resume))
    app.add_handler(CommandHandler("queue", cmd_queue))
    app.add_handler(CommandHandler("scheduled", cmd_scheduled))
    app.add_handler(CommandHandler("schedule_status", cmd_schedule_status))
    app.add_handler(CommandHandler("cancelqueue", cmd_cancelqueue))
    app.add_handler(CommandHandler("skipped", cmd_skipped))
    app.add_handler(CommandHandler("restartskipped", cmd_restartskipped))
    app.add_handler(CommandHandler("backupdb", cmd_backupdb))
    app.add_handler(CommandHandler("restoredb", cmd_restoredb))

    # Inline Button Callbacks
    app.add_handler(CallbackQueryHandler(on_setup_callback, pattern="^setup_"))
    app.add_handler(CallbackQueryHandler(on_help_callback, pattern="^help:"))
    app.add_handler(CallbackQueryHandler(on_setcount_callback, pattern="^setcnt:"))
    app.add_handler(CallbackQueryHandler(on_joinreq_callback, pattern="^joinreq:"))
    app.add_handler(CallbackQueryHandler(on_schedule_callback, pattern="^sched:"))
    app.add_handler(CallbackQueryHandler(on_restore_callback, pattern="^restore:"))

    # Service Events (Name Lock + Join/Leave Notification Cleanup)
    app.add_handler(
        MessageHandler(
            filters.StatusUpdate.NEW_CHAT_TITLE
            | filters.StatusUpdate.FORUM_TOPIC_EDITED
            | filters.StatusUpdate.NEW_CHAT_MEMBERS
            | filters.StatusUpdate.LEFT_CHAT_MEMBER,
            on_service_events,
        )
    )

    # Restore DB Document Upload in Owner DM
    app.add_handler(
        MessageHandler(
            filters.ChatType.PRIVATE & filters.Document.ALL,
            on_restore_document,
        )
    )

    # Group Messages & Group Admin DM Scheduler Queue Input
    app.add_handler(
        MessageHandler(
            filters.ChatType.GROUPS & ~filters.COMMAND,
            on_group_message,
        )
    )
    app.add_handler(
        MessageHandler(
            filters.ChatType.PRIVATE & ~filters.COMMAND & ~filters.Document.ALL,
            on_private_message,
        )
    )

    logger.info("Bhalu Bot is starting...")
    await app.initialize()
    await app.start()
    await app.updater.start_polling(
        drop_pending_updates=False,
        allowed_updates=Update.ALL_TYPES,
    )
    await on_bot_startup(app)

    bg_tasks = [
        asyncio.create_task(scheduler_background_loop(app)),
        asyncio.create_task(auto_stats_background_loop(app)),
        asyncio.create_task(auto_db_backup_loop(app)),
    ]

    try:
        while True:
            await asyncio.sleep(3600)
    except (asyncio.CancelledError, KeyboardInterrupt):
        pass
    finally:
        for t in bg_tasks:
            t.cancel()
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

# ==================== BHALU BOT FINAL CODE END (YAHAN POORA HUA) ====================
