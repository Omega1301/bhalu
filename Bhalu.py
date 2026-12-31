import os
import re
import html
import time
import random
import secrets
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
    InputMediaPhoto,
    InputMediaVideo,
    InputFile,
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
FLOOD_LIMIT = 5                     # 5 text/sticker messages in 8 seconds
FLOOD_WINDOW = 8                    # in seconds
SCHEDULER_INTERVAL_SEC = 0          # No post-set cooldown; partial batches use a separate 60-second arrival timer
AUTO_STATS_INTERVAL_SEC = 6 * 3600  # 6 hours
AUTO_BACKUP_INTERVAL_SEC = 6 * 3600 # 6 hours
MAX_RETRY_AFTER = 3600

DEFAULT_RULES_TEXT = (
    "📜 𝐕𝐈𝐁𝐄 𝐂𝐇𝐄𝐂𝐊 — 𝐆𝐑𝐎𝐔𝐏 𝐑𝐔𝐋𝐄𝐒 ⚡\n\n"
    "🚫 No spam / same msg repeat (no yapping)\n"
    "🔗 No promo / external links\n"
    "🤖 No random / commands\n"
    "🙅‍♂️ No special request\n"
    "🎬 Add videos\n"
    "🤝 Be chill, respect everyone & listen to admins"
)

WELCOME_MESSAGES = [
    "🔥 SWAGAT H {user} {group} ME! ⚡",
    "🎉 AA GAYA {user}! {group} ME SWAGAT H! 🥂",
    "🚀 ENTRY MAAR DI {user} NE! SWAGAT H {group} ME! 😎",
    "👑 WELCOME {user}! MAJA KARO {group} ME! 💥",
    "⚡ SWAGAT H {user}! MOJ LO {group} ME! 🎯",
]

logging.basicConfig(
    format="%(asctime)s - %(name)s - %(levelname)s - %(message)s",
    level=logging.INFO,
)
logger = logging.getLogger("BhaluBot")
logger.info("[STARTUP 1/7] BHALU file loaded; Python imports completed.")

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
    logger.info("[STARTUP 3/7] Flask keep-alive server starting on port %s.", port)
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

        cur.execute(""" CREATE TABLE IF NOT EXISTS bot_config ( key TEXT PRIMARY KEY, value TEXT ) """)

        cur.execute(""" CREATE TABLE IF NOT EXISTS private_chat_map ( owner_message_id INTEGER, user_message_id INTEGER, user_id INTEGER NOT NULL, user_chat_id INTEGER NOT NULL, created_at TEXT, UNIQUE(owner_message_id), UNIQUE(user_message_id) ) """)
        cur.execute(""" CREATE TABLE IF NOT EXISTS private_chat_threads ( user_id INTEGER PRIMARY KEY, user_chat_id INTEGER NOT NULL, display_name TEXT DEFAULT 'User', username TEXT DEFAULT '', last_at TEXT, unread_count INTEGER DEFAULT 0 ) """)
        cur.execute(""" CREATE TABLE IF NOT EXISTS private_chat_messages ( id INTEGER PRIMARY KEY AUTOINCREMENT, owner_message_id INTEGER NOT NULL UNIQUE, user_message_id INTEGER NOT NULL, user_id INTEGER NOT NULL, user_chat_id INTEGER NOT NULL, direction TEXT NOT NULL, created_at TEXT NOT NULL ) """)
        cur.execute(""" CREATE TABLE IF NOT EXISTS private_chat_state ( owner_id INTEGER PRIMARY KEY, selected_user_id INTEGER DEFAULT 0 ) """)
        cur.execute(""" CREATE TABLE IF NOT EXISTS profile_shield ( user_id INTEGER PRIMARY KEY, status TEXT NOT NULL DEFAULT 'pending', alias TEXT DEFAULT '', photo_file_id TEXT DEFAULT '', requested_at TEXT, approved_at TEXT ) """)
        cur.execute(""" CREATE TABLE IF NOT EXISTS profile_shield_requests ( user_id INTEGER PRIMARY KEY, requested_at TEXT NOT NULL ) """)
        cur.execute(""" CREATE TABLE IF NOT EXISTS shield_chat_links ( token TEXT PRIMARY KEY, protected_user_id INTEGER NOT NULL, created_at TEXT NOT NULL ) """)
        cur.execute(""" CREATE TABLE IF NOT EXISTS shield_chat_sessions ( session_id INTEGER PRIMARY KEY AUTOINCREMENT, protected_user_id INTEGER NOT NULL, peer_user_id INTEGER NOT NULL, peer_name TEXT DEFAULT '', status TEXT NOT NULL DEFAULT 'pending', created_at TEXT NOT NULL, UNIQUE(protected_user_id, peer_user_id) ) """)
        cur.execute(""" CREATE TABLE IF NOT EXISTS shield_chat_audit ( audit_id INTEGER PRIMARY KEY AUTOINCREMENT, session_id INTEGER NOT NULL, owner_message_id INTEGER NOT NULL, created_at TEXT NOT NULL ) """)

        cur.execute(""" CREATE TABLE IF NOT EXISTS groups ( chat_id INTEGER PRIMARY KEY, title TEXT, locked_title TEXT, setup_mode TEXT DEFAULT 'pending', added_by TEXT, joined_at TEXT, pics_topic INTEGER, videos_topic INTEGER, long_videos_topic INTEGER, links_topic INTEGER, captions_topic INTEGER, pics_name TEXT DEFAULT 'Pics', videos_name TEXT DEFAULT 'Videos', long_videos_name TEXT DEFAULT 'Long Videos', links_name TEXT DEFAULT 'Links', captions_name TEXT DEFAULT 'Captions', stats_pics INTEGER DEFAULT 0, stats_videos INTEGER DEFAULT 0, stats_long INTEGER DEFAULT 0, stats_links INTEGER DEFAULT 0, stats_captions INTEGER DEFAULT 0 ) """)

        _add_column_if_missing(cur, "groups", "is_active INTEGER DEFAULT 1")
        _add_column_if_missing(cur, "groups", "rules_text TEXT DEFAULT ''")
        _add_column_if_missing(cur, "groups", "welcome_text TEXT DEFAULT ''")
        _add_column_if_missing(cur, "groups", "exit_text TEXT DEFAULT ''")
        _add_column_if_missing(cur, "groups", "last_stats_media_total INTEGER DEFAULT 0")
        _add_column_if_missing(cur, "groups", "last_stats_sent_at INTEGER DEFAULT 0")
        _add_column_if_missing(cur, "groups", "sticker_topic INTEGER")
        _add_column_if_missing(cur, "groups", "sticker_name TEXT DEFAULT 'Stickers'")
        cur.execute("UPDATE groups SET is_active = 1 WHERE is_active IS NULL")

        # Channels are stored separately: channels do not have forum topics or member moderation.
        cur.execute(""" CREATE TABLE IF NOT EXISTS channels ( chat_id INTEGER PRIMARY KEY, title TEXT, is_active INTEGER DEFAULT 1, added_by TEXT, joined_at TEXT, posts_total INTEGER DEFAULT 0, photos_total INTEGER DEFAULT 0, videos_total INTEGER DEFAULT 0, documents_total INTEGER DEFAULT 0, edited_total INTEGER DEFAULT 0, last_post_id INTEGER DEFAULT 0 ) """)
        cur.execute(""" CREATE TABLE IF NOT EXISTS channel_posts ( chat_id INTEGER NOT NULL, message_id INTEGER NOT NULL, media_type TEXT DEFAULT 'text', content_hash TEXT DEFAULT '', created_at TEXT, edited_at TEXT, PRIMARY KEY(chat_id, message_id) ) """)
        # Persist the activation cutoff so edits to older posts stay untouched.
        cur.execute("INSERT OR IGNORE INTO bot_config(key,value) VALUES(?,?)", ("channel_caption_remover_enabled_at", str(time.time())))

        cur.execute(""" CREATE TABLE IF NOT EXISTS media_items ( id INTEGER PRIMARY KEY AUTOINCREMENT, chat_id INTEGER, item_type TEXT, unique_key TEXT, topic_id INTEGER, posted_msg_id INTEGER, is_admin INTEGER DEFAULT 0, UNIQUE(chat_id, item_type, unique_key) ) """)

        cur.execute(""" CREATE TABLE IF NOT EXISTS warnings ( chat_id INTEGER, user_id INTEGER, count INTEGER DEFAULT 0, PRIMARY KEY (chat_id, user_id) ) """)
        cur.execute(""" CREATE TABLE IF NOT EXISTS spam_strikes (chat_id INTEGER NOT NULL, user_id INTEGER NOT NULL, strikes INTEGER DEFAULT 0, PRIMARY KEY(chat_id,user_id)) """)
        cur.execute(""" CREATE TABLE IF NOT EXISTS spam_burst_messages (chat_id INTEGER NOT NULL, user_id INTEGER NOT NULL, message_id INTEGER NOT NULL, sent_at REAL NOT NULL, PRIMARY KEY(chat_id,message_id)) """)
        cur.execute("CREATE INDEX IF NOT EXISTS idx_spam_burst_window ON spam_burst_messages(chat_id,user_id,sent_at)")
        cur.execute(""" CREATE TABLE IF NOT EXISTS command_warnings ( chat_id INTEGER, user_id INTEGER, count INTEGER DEFAULT 0, PRIMARY KEY (chat_id, user_id) ) """)


        cur.execute(""" CREATE TABLE IF NOT EXISTS warehouse_state (
            owner_id INTEGER PRIMARY KEY, source_chat_id INTEGER DEFAULT 0,
            cursor_id INTEGER DEFAULT 0, end_id INTEGER DEFAULT 0, mode TEXT DEFAULT 'idle',
            paused INTEGER DEFAULT 0, destination_chat_id INTEGER DEFAULT 0,
            batch_sent INTEGER DEFAULT 0, break_until INTEGER DEFAULT 0, status TEXT DEFAULT '', skipped INTEGER DEFAULT 0,
            collected INTEGER DEFAULT 0, delivered INTEGER DEFAULT 0, updated_at INTEGER DEFAULT 0
        ) """)
        _add_column_if_missing(cur, "warehouse_state", "break_until INTEGER DEFAULT 0")
        cur.execute(""" CREATE TABLE IF NOT EXISTS warehouse_items (
            owner_id INTEGER NOT NULL, source_msg_id INTEGER NOT NULL, dm_msg_id INTEGER NOT NULL,
            delivered INTEGER DEFAULT 0, size_bytes INTEGER,
            PRIMARY KEY(owner_id,source_msg_id), UNIQUE(owner_id,dm_msg_id)
        ) """)
        _add_column_if_missing(cur, "warehouse_items", "size_bytes INTEGER")

        cur.execute(""" CREATE TABLE IF NOT EXISTS transfer_state ( user_id INTEGER PRIMARY KEY, source_chat_id INTEGER, start_msg_id INTEGER, end_msg_id INTEGER ) """)

        cur.execute(""" CREATE TABLE IF NOT EXISTS active_transfer_jobs ( target_chat_id INTEGER PRIMARY KEY, source_chat_id INTEGER, start_msg_id INTEGER, end_msg_id INTEGER, current_msg_id INTEGER, transferred INTEGER DEFAULT 0, skipped INTEGER DEFAULT 0, status_msg_id INTEGER DEFAULT 0, running INTEGER DEFAULT 1 ) """)

        cur.execute(""" CREATE TABLE IF NOT EXISTS join_requests ( chat_id INTEGER, user_id INTEGER, created_at TEXT, PRIMARY KEY (chat_id, user_id) ) """)
        cur.execute(""" CREATE TABLE IF NOT EXISTS known_group_members (chat_id INTEGER NOT NULL, user_id INTEGER NOT NULL, display_name TEXT DEFAULT '', username TEXT DEFAULT '', first_seen TEXT, last_seen TEXT, PRIMARY KEY(chat_id,user_id)) """)
        cur.execute(""" CREATE TABLE IF NOT EXISTS removed_group_members (chat_id INTEGER NOT NULL, user_id INTEGER NOT NULL, display_name TEXT DEFAULT '', username TEXT DEFAULT '', removed_at TEXT, PRIMARY KEY(chat_id,user_id)) """)
        cur.execute(""" CREATE TABLE IF NOT EXISTS tracked_text_messages (chat_id INTEGER NOT NULL, topic_id INTEGER NOT NULL DEFAULT 0, message_id INTEGER NOT NULL, user_id INTEGER, created_at TEXT, PRIMARY KEY(chat_id,message_id)) """)


        cur.execute(""" CREATE TABLE IF NOT EXISTS user_schedule_groups ( user_id INTEGER, chat_id INTEGER, PRIMARY KEY (user_id, chat_id) ) """)

        cur.execute(""" CREATE TABLE IF NOT EXISTS schedule_batches ( batch_id INTEGER PRIMARY KEY AUTOINCREMENT, user_id INTEGER DEFAULT 0, name TEXT, created_at TEXT, status TEXT DEFAULT 'active' ) """)
        _add_column_if_missing(cur, "schedule_batches", "user_id INTEGER DEFAULT 0")

        cur.execute(""" CREATE TABLE IF NOT EXISTS schedule_items ( item_id INTEGER PRIMARY KEY AUTOINCREMENT, batch_id INTEGER, user_id INTEGER DEFAULT 0, media_type TEXT, file_id TEXT, file_unique_id TEXT, caption TEXT, text_content TEXT, created_at TEXT ) """)
        _add_column_if_missing(cur, "schedule_items", "user_id INTEGER DEFAULT 0")
        _add_column_if_missing(cur, "schedule_items", "source_chat_id INTEGER DEFAULT 0")
        _add_column_if_missing(cur, "schedule_items", "source_message_id INTEGER DEFAULT 0")

        cur.execute(""" CREATE TABLE IF NOT EXISTS schedule_deliveries ( delivery_id INTEGER PRIMARY KEY AUTOINCREMENT, batch_id INTEGER, item_id INTEGER, user_id INTEGER DEFAULT 0, chat_id INTEGER, status TEXT DEFAULT 'pending', error_msg TEXT DEFAULT '', updated_at TEXT, UNIQUE(item_id, chat_id) ) """)
        cur.execute(""" CREATE TABLE IF NOT EXISTS schedule_set_notifications ( batch_id INTEGER NOT NULL, set_number INTEGER NOT NULL, user_id INTEGER NOT NULL, status TEXT DEFAULT 'pending', updated_at TEXT, PRIMARY KEY(batch_id, set_number) ) """)
        # Safe migrations for databases created by older BHALU versions.
        # CREATE TABLE IF NOT EXISTS does not add columns to an existing table.
        _add_column_if_missing(cur, "schedule_deliveries", "user_id INTEGER DEFAULT 0")
        _add_column_if_missing(cur, "schedule_deliveries", "error_msg TEXT DEFAULT ''")
        _add_column_if_missing(cur, "schedule_deliveries", "updated_at TEXT")
        _add_column_if_missing(cur, "active_transfer_jobs", "delete_source INTEGER DEFAULT 0")
        cur.execute("UPDATE schedule_deliveries SET error_msg = '' WHERE error_msg IS NULL")


# ==================== HELPER FUNCTIONS ====================
URL_REGEX = re.compile(
    r"(?ix)"
    r"(?:\b(?:https?://|tg://|ton://|www\.)[^\s<>()]+)"
    r"|(?:\b(?:t\.me|telegram\.me|telegram\.dog|telegra\.ph|wa\.me|"
    r"chat\.whatsapp\.com|whatsapp\.com|instagram\.com|instagr\.am|"
    r"facebook\.com|fb\.com|youtube\.com|youtu\.be|twitter\.com|"
    r"x\.com|discord\.gg|discord\.com|bit\.ly|tinyurl\.com|"
    r"linktr\.ee)/[^\s<>()]+)"
    r"|(?:\b(?:[a-z0-9](?:[a-z0-9-]{0,61}[a-z0-9])?\.)+[a-z]{2,}"
    r"(?:/[^\s<>()]*)?)"
    r"|(?<![\w.])@[a-zA-Z0-9_]{5,}"
)
EXTERNAL_TG_REGEX = re.compile(
    r"(?i)(?:\b(?:t\.me|telegram\.me|telegram\.dog)/[^\s<>()]+|"
    r"@[a-zA-Z0-9_]{5,})"
)

# Runtime trackers
sorting_failure_reasons = {}  # (chat_id, item_type, unique_key) -> last routing failure
sorting_failure_notified = {} # (chat_id, message_id) -> notification timestamp
user_timestamps = {}      # (chat_id, user_id) -> [timestamps]
user_last_texts = {}      # (chat_id, user_id) -> (last_text, repeat_count)
active_transfers = {}     # chat_id -> {...}
pending_transfer_confirmations = {}  # user_id -> transfer awaiting confirmation
emergency_stop_active = False  # owner-controlled global operation kill switch


def operations_stopped() -> bool:
    return bool(emergency_stop_active)


async def emergency_block_message(update, text_override=None):
    msg = getattr(update, "effective_message", None)
    if msg:
        try:
            await msg.reply_text(text_override or "🛑 BHALU Emergency Kill Switch active hai. Saare operations roke hue hain.")
        except TelegramError:
            pass
awaiting_input = {}       # (chat_id, user_id) -> {"mode": str, ...}
dm_draft_queues = {}      # user_id -> {"batch_id": int, "count": int}


async def emergency_operation_gate(update: Update, context: ContextTypes.DEFAULT_TYPE):
    """When emergency stop is active, block every update except owner kill/resume commands."""
    if not operations_stopped():
        return
    msg = update.effective_message
    if msg and msg.text:
        command = msg.text.strip().split()[0].split('@')[0].lower()
        if command in ('/emergencykill', '/emergencyresume'):
            return
    if update.callback_query:
        try:
            await update.callback_query.answer('🛑 Emergency Kill Switch active hai.', show_alert=True)
        except TelegramError:
            pass
    raise ApplicationHandlerStop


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
                """ INSERT INTO groups (chat_id, title, locked_title, added_by, joined_at, is_active) VALUES (?, ?, ?, ?, ?, 1) """,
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
        "pics_topic", "videos_topic", "long_videos_topic", "links_topic", "captions_topic", "sticker_topic",
        "pics_name", "videos_name", "long_videos_name", "links_name", "captions_name", "sticker_name",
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
    """Return admin-managed groups and channels for the DM scheduler."""
    with db_ctx() as conn:
        groups = [dict(r) for r in conn.execute("SELECT * FROM groups WHERE is_active = 1 ORDER BY title ASC").fetchall()]
        channels = [dict(r) for r in conn.execute("SELECT * FROM channels WHERE is_active = 1 ORDER BY title ASC").fetchall()]
    targets = [{**g, "target_type": "group"} for g in groups]
    targets += [{**c, "target_type": "channel"} for c in channels]
    if is_owner(user_id):
        return targets
    eligible = []
    for target in targets:
        try:
            member = await bot.get_chat_member(target["chat_id"], user_id)
            if member.status in ("administrator", "creator"):
                eligible.append(target)
        except TelegramError:
            continue
    return eligible


async def safe_delete(message):
    if not message:
        return False
    try:
        await message.delete()
        return True
    except TelegramError as e:
        chat_id = getattr(getattr(message, "chat", None), "id", "unknown")
        message_id = getattr(message, "message_id", "unknown")
        logger.error(
            "MESSAGE DELETE FAILED | chat_id=%s | message_id=%s | error=%s. "
            "Check that Bhalu is an admin with Delete Messages permission.",
            chat_id, message_id, e,
        )
        return False

async def auto_delete_later(bot, chat_id: int, message_id: int, delay: int = 900):
    """Message ko 15 minute (900 sec) baad group se delete karta hai."""
    await asyncio.sleep(delay)
    try:
        await bot.delete_message(chat_id=chat_id, message_id=message_id)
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


async def notify_sorting_failure(context, chat_id: int, group_title: str, topic_name: str,
                                 media_type: str, message_id: int, reason: str):
    """DM the configured Bhalu owner once per failed source message."""
    owner_id = get_owner_id()
    if not owner_id:
        logger.warning("Sorting failure DM skipped: /setowner has not been configured.")
        return
    now = time.time()
    # Expire old keys so this in-memory guard stays bounded.
    for key, sent_at in list(sorting_failure_notified.items()):
        if now - sent_at > 3600:
            sorting_failure_notified.pop(key, None)
    key = (chat_id, message_id)
    if key in sorting_failure_notified:
        return
    sorting_failure_notified[key] = now
    report = (
        "⚠️ <b>BHALU SORTING FAILED</b>\n\n"
        f"👥 <b>Group:</b> {html.escape(group_title or str(chat_id))}\n"
        f"🧭 <b>Topic:</b> {html.escape(topic_name or 'General')}\n"
        f"📦 <b>Type:</b> {html.escape(media_type)}\n"
        f"🆔 <b>Message ID:</b> <code>{message_id}</code>\n"
        f"❌ <b>Reason:</b> {html.escape(str(reason)[:700])}\n\n"
        "Original message group mein safe rakha gaya hai."
    )
    try:
        await context.bot.send_message(chat_id=owner_id, text=report, parse_mode="HTML",
                                       disable_web_page_preview=True)
    except TelegramError as e:
        sorting_failure_notified.pop(key, None)
        logger.warning("Sorting failure DM could not be delivered: %s", e)


async def notify_group_owner(context: ContextTypes.DEFAULT_TYPE, chat_id: int, text: str, parse_mode: str = "HTML"):
    """Us specific group ke Creator/Owner ko DM bhejta hai (fallback: bot owner)."""
    target_id = 0
    try:
        admins = await context.bot.get_chat_administrators(chat_id)
        for admin in admins:
            if admin.status == "creator":
                target_id = admin.user.id
                break
    except TelegramError as e:
        logger.warning(f"Failed fetching group creator for {chat_id}: {e}")

    if not target_id:
        target_id = get_owner_id()

    if not target_id:
        return

    try:
        await context.bot.send_message(
            chat_id=target_id,
            text=text,
            parse_mode=parse_mode,
            disable_web_page_preview=True,
        )
    except TelegramError as e:
        logger.warning(f"Group owner DM failed (chat_id={chat_id}, owner_id={target_id}): {e}")


def extract_urls(text: str):
    if not text:
        return []
    return [m.group(0) for m in URL_REGEX.finditer(text)]


def extract_all_links(msg, text_content: str) -> list[str]:
    """Detect plain URLs, Telegram deep links, @handles and hidden clickable entities."""
    found = extract_urls(text_content)
    entities = list(msg.entities or ()) + list(msg.caption_entities or ())
    for entity in entities:
        entity_type = getattr(entity, "type", "")
        if entity_type == "text_link" and getattr(entity, "url", None):
            found.append(entity.url)
        elif entity_type in {"url", "mention", "text_mention"}:
            # Entity presence itself is authoritative. Telegram offsets are UTF-16,
            # so Python slicing can extract the wrong text after emoji characters.
            found.append(getattr(entity, "url", None) or f"[{entity_type}]")
    return list(dict.fromkeys(link for link in found if link))

def has_external_group_or_bot_link(text: str) -> bool:
    if not text:
        return False
    return bool(EXTERNAL_TG_REGEX.search(text))


# ==================== WARNING & PUNISHMENT SYSTEM (CLEAN MESSAGES) ====================
async def issue_warning( update: Update, context: ContextTypes.DEFAULT_TYPE, chat_id: int, user, is_external_link: bool = False, ):
    with db_ctx() as conn:
        row = conn.execute(
            "SELECT count FROM warnings WHERE chat_id = ? AND user_id = ?",
            (chat_id, user.id),
        ).fetchone()
        new_count = (row["count"] if row else 0) + 1
        conn.execute(
            """ INSERT INTO warnings (chat_id, user_id, count) VALUES (?, ?, ?) ON CONFLICT(chat_id, user_id) DO UPDATE SET count = excluded.count """,
            (chat_id, user.id, new_count),
        )

    mention = user.mention_html()
    thread_id = update.effective_message.message_thread_id if update.effective_message else None

    try:
        if new_count == 1:
            if is_external_link:
                text = f"⚠️🚨 {mention} <b>LINK MT DAAL LALA NHI TO GAND TOD DI JAYEGI!</b> 🚨⚠️"
            else:
                text = f"⚠️🚨 {mention} <b>Bhai repeat mat kar, BHALU notice kar raha hai!</b> 🚨⚠️"
            await context.bot.send_message(
                chat_id=chat_id,
                message_thread_id=thread_id,
                text=text,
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
            text = f"⚠️🚨 {mention} <b>Ab bas bhi kar, ye strict warning hai!</b> 🚨⚠️"
            await context.bot.send_message(
                chat_id=chat_id,
                message_thread_id=thread_id,
                text=text,
                parse_mode="HTML",
            )
        else:
            await context.bot.send_message(
                chat_id=chat_id,
                message_thread_id=thread_id,
                text=f"🚫🔥 {mention} <b>Repeated spam ke liye group se ban kiya gaya!</b> 🔥🚫",
                parse_mode="HTML",
            )
            try:
                await context.bot.ban_chat_member(chat_id=chat_id, user_id=user.id, revoke_messages=False)
            except TelegramError as ban_err:
                logger.error(f"BAN FAILED in chat {chat_id} for user {user.id}: {ban_err}")
    except TelegramError as e:
        logger.warning(f"Warning action error in {chat_id}: {e}")


# ==================== BOT & MEMBER UPDATES (WELCOME / EXIT / 15-MIN AUTO-DELETE) ====================
async def on_my_chat_member(update: Update, context: ContextTypes.DEFAULT_TYPE):
    result = update.my_chat_member
    if not result:
        return

    chat = result.chat
    if chat.type == "channel":
        new_status = result.new_chat_member.status
        old_status = result.old_chat_member.status
        if new_status in ("administrator", "member") and old_status in ("left", "kicked"):
            with db_ctx() as conn:
                conn.execute(
                    "INSERT INTO channels(chat_id,title,is_active,added_by,joined_at) VALUES(?,?,?,?,?) "
                    "ON CONFLICT(chat_id) DO UPDATE SET title=excluded.title,is_active=1",
                    (chat.id, chat.title or "Unnamed Channel", 1,
                     str(result.from_user.id), datetime.now(timezone.utc).isoformat()),
                )
            await notify_owner(
                context,
                f"📢 <b>BHALU added to channel</b>\n"
                f"Name: {esc(chat.title)}\nID: <code>{chat.id}</code>\n"
                f"Added by: <code>{result.from_user.id}</code>"
            )
        elif new_status in ("left", "kicked"):
            with db_ctx() as conn:
                conn.execute("UPDATE channels SET is_active=0 WHERE chat_id=?", (chat.id,))
            await notify_owner(context, f"⚠️ BHALU removed from channel: {esc(chat.title)} (<code>{chat.id}</code>)")
        return
    if chat.type not in ("group", "supergroup"):
        return

    new_status = result.new_chat_member.status
    old_status = result.old_chat_member.status

    if new_status in ("member", "administrator"):
        actor = result.from_user
        adder_info = f"{esc(actor.full_name)} (@{esc(actor.username or 'no_username')}, ID: <code>{actor.id}</code>)"
        # Register automatically whenever BHALU is present; /start is not required.
        is_new = ensure_group(chat.id, chat.title or "Unnamed", adder_info)

        # Notify only on a genuine first add/re-add, not on permission changes.
        if is_new or old_status in ("left", "kicked"):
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
    """Handles Random Welcome, Exit/Kick, Auto-Ban on Leave & 15-min Auto-Delete (No group Rule Book spam)."""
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
        # Random Welcome Message (Auto-delete after 15 min)
        custom_welcome = (grp.get("welcome_text") or "").strip()
        if custom_welcome:
            text = (
                esc(custom_welcome)
                .replace("{user}", mention)
                .replace("{name}", mention)
                .replace("{group}", group_name)
            )
        else:
            template = random.choice(WELCOME_MESSAGES)
            text = template.format(user=mention, group=f"<b>{group_name}</b>")

        try:
            sent_w = await context.bot.send_message(chat_id=chat.id, text=text, parse_mode="HTML")
            asyncio.create_task(auto_delete_later(context.bot, chat.id, sent_w.message_id, 900))
        except TelegramError as e:
            logger.warning(f"Welcome send failed in {chat.id}: {e}")

    elif was_member and not is_member and new_st in ("left", "kicked"):
        if new_st == "kicked":
            text = f"🚫🔥 {mention} <b>Repeated spam ke liye group se ban kiya gaya!</b> 🔥🚫"
            try:
                sent_e = await context.bot.send_message(chat_id=chat.id, text=text, parse_mode="HTML")
                asyncio.create_task(auto_delete_later(context.bot, chat.id, sent_e.message_id, 900))
            except TelegramError as e:
                logger.warning(f"Kick msg failed in {chat.id}: {e}")
        else:
            # Member left on their own -> msg (15 min auto-delete) + BAN + DM to Group Owner
            text = f"🏃💨 {mention} <b>Group chhod kar chale gaye. Bye!</b>"
            try:
                sent_e = await context.bot.send_message(chat_id=chat.id, text=text, parse_mode="HTML")
                asyncio.create_task(auto_delete_later(context.bot, chat.id, sent_e.message_id, 900))
            except TelegramError as e:
                logger.warning(f"Leave msg failed in {chat.id}: {e}")

            ban_status = "✅ Banned successfully"
            try:
                await context.bot.ban_chat_member(chat_id=chat.id, user_id=member.id)
            except TelegramError as ban_err:
                ban_status = f"❌ Ban failed ({esc(ban_err)})"
                logger.error(f"LEAVE AUTO-BAN FAILED in {chat.id} for {member.id}: {ban_err}")

            await notify_group_owner(
                context,
                chat.id,
                f"🚪 <b>Member Left &amp; Auto-Ban Report</b>\n"
                f"📌 <b>Group:</b> {group_name}\n"
                f"👤 <b>User:</b> {mention} (@{esc(member.username or 'no_username')}, ID: <code>{member.id}</code>)\n"
                f"🔨 <b>Status:</b> {ban_status}",
            )


# ==================== JOIN REQUEST & RULES AGREEMENT (DM ONLY) ====================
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
            "<code>/setrules &lt;aapke rules&gt;</code>\n"
            "Ya kisi rules message par reply karke <code>/setrules</code> likhein.",
            parse_mode="HTML",
        )
        return

    ensure_group(chat.id, chat.title or "Unnamed")
    update_group_field(chat.id, "rules_text", rules_body)
    await msg.reply_text(
        "✅ <b>Is group ke rules save ho gaye hain!</b>\n"
        "Join Request aane par Rule Book user ke DM me jayegi.",
        parse_mode="HTML",
    )


async def on_chat_join_request(update: Update, context: ContextTypes.DEFAULT_TYPE):
    req = update.chat_join_request
    if not req:
        return

    chat = req.chat
    user = req.from_user
    if chat.type == "channel":
        try:
            await context.bot.approve_chat_join_request(chat_id=chat.id, user_id=user.id)
            logger.info("CHANNEL JOIN REQUEST AUTO-APPROVED: %s / %s", chat.id, user.id)
        except TelegramError as e:
            logger.warning("Channel join request auto-approval failed for %s/%s: %s", chat.id, user.id, e)
        return
    ensure_group(chat.id, chat.title or "Unnamed")
    grp = get_group(chat.id) or {}

    rules = (grp.get("rules_text") or "").strip() or DEFAULT_RULES_TEXT

    with db_ctx() as conn:
        conn.execute(
            "INSERT OR REPLACE INTO join_requests (chat_id, user_id, created_at) VALUES (?, ?, ?)",
            (chat.id, user.id, datetime.now(timezone.utc).isoformat()),
        )

    keyboard = InlineKeyboardMarkup([
        [
            InlineKeyboardButton("✅ I Accept", callback_data=f"joinreq:agree:{chat.id}:{user.id}"),
            InlineKeyboardButton("❌ Decline", callback_data=f"joinreq:decline:{chat.id}:{user.id}"),
        ]
    ])

    try:
        target_dm = getattr(req, "user_chat_id", None) or user.id
        await context.bot.send_message(
            chat_id=target_dm,
            text=(
                f"📜 <b>{esc(chat.title)} — Rule Book</b>\n\n"
                f"{esc(rules)}\n\n"
                f"👇 <b>Tap I Accept to enter!</b>"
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
        "• <code>/setstickers</code> — Stickers topic set karne ke liye\n"
        "• <code>/setlinks</code> — Links topic set karne ke liye (optional)\n"
        "• <code>/lockname Naya Naam</code> — Group ya topic ka naam update &amp; lock karne ke liye\n"
        "• <code>/id</code> — Chat aur Topic ID dekhne ke liye"
    ),
    "moderation": (
        "🛡️ <b>Moderation &amp; Rules</b>\n\n"
        "• Non-admin members aur non-admin bots agar koi <code>/</code> command bhejenge toh delete hogi aur warning milegi.\n"
        "• Links sabke liye blocked hain, admins ke liye bhi. Link/scam/repeat spam/flood ki combined 3 strikes par ban.\n"
        "• Non-admin slash command delete hogi; 3 unauthorized commands par 24-hour mute (global strikes se alag).\n"
        "• Bot accounts ban honge; bot join requests pending rahengi."
    ),
    "sorting": (
        "🗂️ <b>Media Sorting &amp; Stats</b>\n\n"
        "• Photos, Videos, Long Videos (&gt;20 min), aur Stickers automatically apne locked topics me sort hote hain.\n"
        "• Captions auto-remove ho jaate hain aur duplicate media filter hota hai (Admin priority ke saath).\n"
        "• <code>@Bhalu Hi</code> — Group media stats dekhein.\n"
        "• <code>/setcount PICS VIDEOS LONG</code> — Teen historical counts ek saath set karein."
    ),
    "transfer": (
        "📦 <b>Media Transfer &amp; Scheduler</b>\n\n"
        "1. Source group me pehle media par reply karke <code>/setstart</code> bhejein.\n"
        "2. Aakhiri media par reply karke <code>/setend</code> bhejein.\n"
        "3. Destination group me jaakar <code>/transfer</code> chalayein.\n"
        "• <code>/selftransfer</code> — Isi group ke set kiye range ko topics me sort karein; successful original auto-delete hoga.\n"
        "• <code>/tstatus</code> — Kisi bhi waqt manual live status check karein (DM me apne active transfers bhi dikhenge).\n"
        "• <code>/stoptransfer</code> — Active transfer turant stop request karein (DM se apne transfers, group se us group ka transfer).\n"
        "• Transfer ke dauran BHALU DM aur destination group ke pinned status message par live progress auto-update hoti rahegi.\n"
        "• <b>DM Scheduler (Group Admins):</b> Bhalu ke DM me <code>/schedule</code> bhejkar media queue karein."
    ),
    "welcome": (
        "👋 <b>Welcome &amp; Exit Messages</b>\n\n"
        "• Welcome aur exit messages random templates se aate hain aur 2 minute baad delete hote hain.\n"
        "• <code>/setwelcome</code> aur <code>/setexit</code> se custom templates set karein; multiple templates ko <code>||</code> se separate karein."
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
            "Usage: <code>/setwelcome Welcome {user} || Hello {user}</code>",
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
            "Usage: <code>/setexit Bye {user} || See you {user}</code>",
            parse_mode="HTML",
        )
        return
    ensure_group(chat.id, chat.title or "Unnamed")
    update_group_field(chat.id, "exit_text", parts[1].strip())
    await msg.reply_text("✅ Custom Exit Message save ho gaya!", parse_mode="HTML")


# ==================== GROUP STATISTICS & /setcount & 6-HOUR AUTO UPDATE ====================
async def format_group_stats_message( context: ContextTypes.DEFAULT_TYPE, chat_id: int, header: str = "📊 <b>Group Media Statistics</b>", ) -> str:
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

    # Personal owner fallback: survives loss of owner_id in ephemeral storage.
    if user.id != 9191718674 and not await is_user_admin(context, chat.id, user.id):
        await query.answer("Sirf group admins aur Bhalu owner use kar sakte hain!", show_alert=True)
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


async def cmd_bhalu(update: Update, context: ContextTypes.DEFAULT_TYPE):
    """Let the configured owner post plain text as Bhalu in the current group/topic."""
    msg = update.effective_message
    chat = update.effective_chat
    user = update.effective_user
    if not msg or not chat or not user or chat.type not in ("group", "supergroup"):
        return
    if not is_owner(user.id):
        return

    body = msg.text.partition(" ")[2].strip() if msg.text else ""
    if not body:
        await msg.reply_text("Usage: <code>/bhalu Your message</code>", parse_mode="HTML")
        return

    try:
        kwargs = {"chat_id": chat.id, "text": body}
        if msg.message_thread_id:
            kwargs["message_thread_id"] = msg.message_thread_id
        await context.bot.send_message(**kwargs)
        await safe_delete(msg)
    except TelegramError as e:
        logger.warning("Owner /bhalu send failed in %s: %s", chat.id, e)
        await msg.reply_text("⚠️ Bhalu message send nahi kar paya. Bot permissions check karein.")



def get_or_create_shield_chat_token(user_id: int) -> str:
    with db_ctx() as conn:
        row = conn.execute(
            "SELECT token FROM shield_chat_links WHERE protected_user_id=? ORDER BY created_at DESC LIMIT 1",
            (user_id,),
        ).fetchone()
        if row:
            return row["token"]
        token = secrets.token_hex(10)
        conn.execute(
            "INSERT INTO shield_chat_links(token,protected_user_id,created_at) VALUES(?,?,?)",
            (token, user_id, datetime.now(timezone.utc).isoformat()),
        )
        return token


async def relay_shield_chat_message(update: Update, context: ContextTypes.DEFAULT_TYPE) -> bool:
    msg = update.effective_message
    user = update.effective_user
    if not msg or not user:
        return False
    with db_ctx() as conn:
        session = conn.execute(
            "SELECT * FROM shield_chat_sessions WHERE status='active' "
            "AND (protected_user_id=? OR peer_user_id=?) ORDER BY session_id DESC LIMIT 1",
            (user.id, user.id),
        ).fetchone()
    if not session:
        return False
    protected_id = int(session["protected_user_id"])
    peer_id = int(session["peer_user_id"])
    recipient_id = peer_id if user.id == protected_id else protected_id
    alias = "Protected member"
    with db_ctx() as conn:
        shield = conn.execute("SELECT alias FROM profile_shield WHERE user_id=?", (protected_id,)).fetchone()
    if shield and shield["alias"]:
        alias = shield["alias"]
    side = f"{alias} (protected member)" if user.id == protected_id else "Guest"
    try:
        await context.bot.copy_message(
            chat_id=recipient_id,
            from_chat_id=msg.chat_id,
            message_id=msg.message_id,
        )
    except TelegramError as e:
        logger.warning("Shield chat delivery failed: %s", e)
        await msg.reply_text("⚠️ Message deliver nahi hua. Bhalu ko DM mein start karke dobara try karein.")
        return True

    owner_id = get_owner_id()
    if owner_id:
        try:
            await context.bot.send_message(
                chat_id=owner_id,
                text=f"🛡 <b>Profile Shield chat</b> | {esc(alias)}\n"
                     f"From: <b>{esc(side)}</b>\n"
                     f"Conversation with: <b>{esc(session['peer_name'] or 'Guest')}</b>",
                parse_mode="HTML",
            )
            audit_copy = await context.bot.copy_message(
                chat_id=owner_id,
                from_chat_id=msg.chat_id,
                message_id=msg.message_id,
            )
            with db_ctx() as conn:
                conn.execute(
                    "INSERT INTO shield_chat_audit(session_id,owner_message_id,created_at) VALUES(?,?,?)",
                    (int(session["session_id"]), int(audit_copy.message_id), datetime.now(timezone.utc).isoformat()),
                )
        except TelegramError as e:
            logger.warning("Shield chat owner audit copy failed: %s", e)
    return True



# ==================== PRIVATE DM REDESIGN ====================
def _ui_btn(label, callback):
    return InlineKeyboardButton(label, callback_data=callback)


def get_selected_private_chat(owner_id: int) -> int:
    with db_ctx() as conn:
        row = conn.execute("SELECT selected_user_id FROM private_chat_state WHERE owner_id=?", (owner_id,)).fetchone()
    return int(row["selected_user_id"] or 0) if row else 0


def set_selected_private_chat(owner_id: int, user_id: int = 0):
    with db_ctx() as conn:
        conn.execute(
            "INSERT INTO private_chat_state(owner_id,selected_user_id) VALUES(?,?) "
            "ON CONFLICT(owner_id) DO UPDATE SET selected_user_id=excluded.selected_user_id",
            (owner_id, user_id),
        )
        if user_id:
            conn.execute("UPDATE private_chat_threads SET unread_count=0 WHERE user_id=?", (user_id,))


def record_private_thread(user_id: int, chat_id: int, display_name: str = "", username: str = "", unread_delta: int = 0):
    now = datetime.now(timezone.utc).isoformat()
    with db_ctx() as conn:
        conn.execute(
            "INSERT INTO private_chat_threads(user_id,user_chat_id,display_name,username,last_at,unread_count) "
            "VALUES(?,?,?,?,?,?) ON CONFLICT(user_id) DO UPDATE SET "
            "user_chat_id=excluded.user_chat_id,"
            "display_name=CASE WHEN excluded.display_name != '' THEN excluded.display_name ELSE private_chat_threads.display_name END,"
            "username=CASE WHEN excluded.username != '' THEN excluded.username ELSE private_chat_threads.username END,"
            "last_at=excluded.last_at,unread_count=MAX(0,private_chat_threads.unread_count+?)",
            (user_id, chat_id, display_name or "User", username or "", now, max(0, unread_delta), unread_delta),
        )


async def show_main_menu(update, context, edit=False):
    uid = update.effective_user.id
    rows = []
    if is_owner(uid):
        rows.append([_ui_btn("⚙️ CONTROL CENTRE", "ui:control")])
    rows.append([_ui_btn("💬 PERSONAL CHAT", "ui:chat")])
    markup = InlineKeyboardMarkup(rows)
    body = ("🐻 <b>BHALU</b>\\nMain Menu\\n\\n"
            "📌 Is message ko ek baar Telegram se Pin kar dein. Bhalu isi menu message ko update karega.")
    if edit and update.callback_query:
        await update.callback_query.edit_message_text(body, parse_mode="HTML", reply_markup=markup)
        message_id = update.callback_query.message.message_id
    else:
        message_id = 0
        if is_owner(uid):
            saved_id = get_config(f"dm_menu_message_{uid}", "0")
            if saved_id.isdigit() and int(saved_id) > 0:
                try:
                    await context.bot.edit_message_text(chat_id=uid, message_id=int(saved_id), text=body,
                                                        parse_mode="HTML", reply_markup=markup)
                    message_id = int(saved_id)
                except TelegramError:
                    message_id = 0
        if not message_id:
            sent = await context.bot.send_message(chat_id=update.effective_chat.id, text=body,
                                                  parse_mode="HTML", reply_markup=markup)
            message_id = sent.message_id
    if is_owner(uid) and message_id:
        set_config(f"dm_menu_message_{uid}", str(message_id))


async def on_dm_ui_callback(update: Update, context: ContextTypes.DEFAULT_TYPE):
    q=update.callback_query
    uid=q.from_user.id
    parts=(q.data or "").split(":")
    action=parts[1] if len(parts)>1 else ""
    owner_actions={"control","groups","shield","shieldmonitor","shieldview","scheduler","media","stats","settings","backup","groupinfo","schedpause","schedresume","schedselect","schedqueue","schedpending","schedskipped","schedhistory","schedretry","schedclearconfirm","schedclear","backupnow","restorehelp"}
    if action in owner_actions and not is_owner(uid):
        await q.answer("Sirf owner ke liye.", show_alert=True)
        return
    await q.answer()
    back_chat=InlineKeyboardMarkup([[_ui_btn("⬅️ Personal Chat","ui:chat")]])
    back_control=InlineKeyboardMarkup([[_ui_btn("💬 Personal Chat","ui:chat")],[_ui_btn("⬅️ Control Centre","ui:control")]])
    if action=="home":
        set_selected_private_chat(uid, 0)
        await show_main_menu(update,context,edit=True); return
    if action=="chat":
        set_selected_private_chat(uid, 0)
        if is_owner(uid):
            with db_ctx() as conn:
                rows=conn.execute("SELECT user_id,display_name,username,unread_count,last_at FROM private_chat_threads ORDER BY COALESCE(last_at,'') DESC LIMIT 40").fetchall()
                legacy=conn.execute("SELECT DISTINCT user_id FROM private_chat_map ORDER BY user_id DESC").fetchall()
            seen={int(r["user_id"]) for r in rows}
            kb=[]
            for r in rows:
                name=(r["display_name"] or "User").strip()
                unread=int(r["unread_count"] or 0)
                label=("🔴 " if unread else "👤 ")+name[:24]+(f" · {unread} new" if unread else "")
                kb.append([_ui_btn(label,"ui:person:"+str(r["user_id"]))])
            for r in legacy:
                member_id=int(r["user_id"])
                if member_id not in seen:
                    display_name="Member "+str(member_id)
                    try:
                        member_chat=await context.bot.get_chat(member_id)
                        display_name=((getattr(member_chat,"first_name","") or "")+" "+(getattr(member_chat,"last_name","") or "")).strip() or ("Member "+str(member_id))
                        if display_name:
                            record_private_thread(member_id,member_id,display_name,getattr(member_chat,"username","") or "",unread_delta=0)
                    except TelegramError:
                        pass
                    kb.append([_ui_btn("👤 "+display_name[:30],"ui:person:"+str(member_id))])
            kb.append([_ui_btn("⬅️ Main Menu","ui:home")])
            empty="\\n\\nAbhi koi chat nahi hai." if not rows and not legacy else ""
            await q.edit_message_text("💬 <b>PERSONAL CHAT</b>\\nHar person ka alag chat. Naam select karke history dekho aur normally type karke message bhejo."+empty,parse_mode="HTML",reply_markup=InlineKeyboardMarkup(kb)); return
        kb=InlineKeyboardMarkup([[_ui_btn("📨 Chat Requests","ui:requests")],[_ui_btn("🛡 Profile Shield Setup","ui:shieldsetup")],[_ui_btn("⬅️ Main Menu","ui:home")]])
        await q.edit_message_text("💬 <b>PERSONAL CHAT</b>\\nYahan aap Bhalu ke through owner se baat kar sakte hain.",parse_mode="HTML",reply_markup=kb); return
    if action=="control":
        set_selected_private_chat(uid, 0)
        kb=InlineKeyboardMarkup([
            [_ui_btn("👥 Group Management","ui:groups"),_ui_btn("🛡 Profile Shield","ui:shield")],
            [_ui_btn("⏱ Scheduler","ui:scheduler"),_ui_btn("🗂 Media Management","ui:media")],
            [_ui_btn("📊 Statistics","ui:stats"),_ui_btn("🔐 Settings & Protection","ui:settings")],
            [_ui_btn("💾 Backup & Restore","ui:backup")],
            [_ui_btn("💬 Personal Chat","ui:chat")],
            [_ui_btn("⬅️ Main Menu","ui:home")]])
        await q.edit_message_text("⚙️ <b>BHALU CONTROL CENTRE</b>\\nOwner-only dashboard.",parse_mode="HTML",reply_markup=kb); return
    if action=="incoming" or action=="active":
        await q.edit_message_text("📥 <b>Personal Chat</b>\\nHar person ka naam wala button select karein.",parse_mode="HTML",reply_markup=InlineKeyboardMarkup([[_ui_btn("💬 Open Personal Chat","ui:chat")],[_ui_btn("⬅️ Control Centre","ui:control")]]))
        return
    if action=="person" or action=="member":
        if not is_owner(uid) or len(parts)!=3 or not parts[2].isdigit(): return
        member_id=int(parts[2])
        with db_ctx() as conn:
            thread=conn.execute("SELECT display_name FROM private_chat_threads WHERE user_id=?",(member_id,)).fetchone()
            history=conn.execute("SELECT owner_message_id FROM private_chat_messages WHERE user_id=? ORDER BY created_at DESC LIMIT 20",(member_id,)).fetchall()
            if not history:
                history=conn.execute("SELECT owner_message_id FROM private_chat_map WHERE user_id=? ORDER BY created_at DESC LIMIT 20",(member_id,)).fetchall()
        if not thread and not history:
            await q.answer("Is person ki chat history nahi mili.",show_alert=True); return
        name=(thread["display_name"] if thread else "") or ("Member "+str(member_id))
        set_selected_private_chat(uid,member_id)
        await q.edit_message_text("💬 <b>"+esc(name)+"</b>\\nID: <code>"+str(member_id)+"</code>\\n🟢 Selected chat. Ab yahin normally type karo. Slash se shuru hone wala text bhi isi person ko message jayega.",parse_mode="HTML",reply_markup=InlineKeyboardMarkup([[_ui_btn("⬅️ Personal Chat","ui:chat")],[_ui_btn("⚙️ Control Centre","ui:control")]]))
        try:
            await context.bot.send_message(chat_id=uid,text="📜 <b>Recent conversation history · "+esc(name)+"</b>",parse_mode="HTML")
            for item in reversed(history):
                try:
                    await context.bot.copy_message(chat_id=uid,from_chat_id=uid,message_id=int(item["owner_message_id"]))
                except TelegramError:
                    continue
        except TelegramError as e:
            logger.warning("Could not display private chat history for %s: %s",member_id,e)
        return
    if action=="requests":
        with db_ctx() as conn:
            if is_owner(uid):
                rows=conn.execute("SELECT session_id,protected_user_id FROM shield_chat_sessions WHERE status='pending' ORDER BY session_id DESC LIMIT 25").fetchall()
            else:
                rows=conn.execute("SELECT session_id,protected_user_id FROM shield_chat_sessions WHERE protected_user_id=? AND status='pending' ORDER BY session_id DESC LIMIT 20",(uid,)).fetchall()
        kb=[]
        for r in rows:
            sid=int(r["session_id"])
            kb.append([_ui_btn("🛡 Request #"+str(sid),"ui:request:"+str(sid))])
        kb.append([_ui_btn("⬅️ Chat Box","ui:chat")])
        await q.edit_message_text("📨 <b>Chat Requests</b>"+("\\nNo pending requests." if not rows else ""),parse_mode="HTML",reply_markup=InlineKeyboardMarkup(kb)); return
    if action=="request":
        if len(parts)!=3 or not parts[2].isdigit(): return
        sid=int(parts[2])
        with db_ctx() as conn:
            row=conn.execute("SELECT * FROM shield_chat_sessions WHERE session_id=? AND protected_user_id=? AND status='pending'",(sid,uid)).fetchone()
        if not row:
            await q.answer("Request not found.",show_alert=True); return
        kb=InlineKeyboardMarkup([[_ui_btn("✅ Allow","shieldchat:accept:"+str(sid)),_ui_btn("❌ Decline","shieldchat:decline:"+str(sid))],[_ui_btn("⬅️ Requests","ui:requests")]])
        await q.edit_message_text("🛡 Anonymous chat request #"+str(sid),reply_markup=kb); return
    if action=="newchat":
        await q.edit_message_text("✉️ <b>Start New Chat</b>\\nNormal private message bhejne ke liye isi DM mein message type karein. Protected member se anonymous chat ke liye unke alias par tap karein.",parse_mode="HTML",reply_markup=back_chat); return
    if action=="shieldsetup":
        kb=InlineKeyboardMarkup([
            [_ui_btn("🛡 Request Profile Shield","profile:request")],
            [_ui_btn("👤 Set / Change Alias","profile:alias")],
            [_ui_btn("🖼 Upload Profile Picture","profile:photo")],
            [_ui_btn("⬅️ Chat Box","ui:chat")]])
        await q.edit_message_text("🛡 <b>PROFILE SHIELD SETUP</b>",parse_mode="HTML",reply_markup=kb); return
    if action=="member":
        if not is_owner(uid) or len(parts)!=3 or not parts[2].isdigit(): return
        await q.edit_message_text("👤 <b>Member conversation</b>\\nMember ID: <code>"+parts[2]+"</code>\\nUs member ke copied message par native Reply karke jawab dein. Har member ki mapping alag hai.",parse_mode="HTML",reply_markup=InlineKeyboardMarkup([[_ui_btn("⬅️ Active Chats","ui:active")]])); return
    if action=="shield":
        kb=InlineKeyboardMarkup([[_ui_btn("📥 Pending Requests","profile:inbox"),_ui_btn("👥 Protected Users","profile:users")],[_ui_btn("🔎 Shield Monitor","ui:shieldmonitor")],[_ui_btn("💬 Personal Chat","ui:chat")],[_ui_btn("⬅️ Control Centre","ui:control")]])
        await q.edit_message_text("🛡 <b>PROFILE SHIELD</b>",parse_mode="HTML",reply_markup=kb); return
    if action=="shieldmonitor":
        with db_ctx() as conn:
            rows=conn.execute("SELECT session_id,status,protected_user_id FROM shield_chat_sessions ORDER BY session_id DESC LIMIT 30").fetchall()
        kb=[[_ui_btn("Session #"+str(r["session_id"])+" · "+r["status"],"ui:shieldview:"+str(r["session_id"]))] for r in rows]
        kb.append([_ui_btn("💬 Personal Chat","ui:chat")])
        kb.append([_ui_btn("⬅️ Profile Shield","ui:shield")])
        await q.edit_message_text("🔐 <b>SHIELD MONITOR · OWNER ONLY</b>\\nProtected conversations, each in a separate session.",parse_mode="HTML",reply_markup=InlineKeyboardMarkup(kb)); return
    if action=="shieldview":
        if len(parts)!=3 or not parts[2].isdigit(): return
        sid=int(parts[2])
        with db_ctx() as conn:
            row=conn.execute("SELECT * FROM shield_chat_sessions WHERE session_id=?",(sid,)).fetchone()
            logs=conn.execute("SELECT owner_message_id FROM shield_chat_audit WHERE session_id=? ORDER BY audit_id DESC LIMIT 20",(sid,)).fetchall()
        if not row:
            await q.answer("Session not found.",show_alert=True); return
        await q.edit_message_text("🔐 <b>Shield session #"+str(sid)+"</b>\\nProtected ID: <code>"+str(row["protected_user_id"])+"</code>\\nPeer: "+esc(row["peer_name"] or "Guest")+"\\nStatus: "+esc(row["status"])+"\\nAudit copies: "+str(len(logs)),parse_mode="HTML",reply_markup=InlineKeyboardMarkup([[_ui_btn("💬 Personal Chat","ui:chat")],[_ui_btn("⬅️ Shield Monitor","ui:shieldmonitor")]]))
        for log in reversed(logs):
            try: await context.bot.copy_message(chat_id=uid,from_chat_id=uid,message_id=int(log["owner_message_id"]))
            except TelegramError: pass
        return
    if action=="groups":
        with db_ctx() as conn: rows=conn.execute("SELECT chat_id,title,is_active FROM groups ORDER BY title LIMIT 40").fetchall()
        kb=[[_ui_btn(("🟢 " if r["is_active"] else "⚪ ")+(r["title"] or str(r["chat_id"]))[:38],"ui:groupinfo:"+str(r["chat_id"]))] for r in rows]
        kb.append([_ui_btn("💬 Personal Chat","ui:chat")])
        kb.append([_ui_btn("⬅️ Control Centre","ui:control")])
        await q.edit_message_text("👥 <b>GROUP MANAGEMENT</b>\\nSelect group:",parse_mode="HTML",reply_markup=InlineKeyboardMarkup(kb)); return
    if action=="groupinfo":
        if len(parts)!=3 or not parts[2].lstrip("-").isdigit(): return
        with db_ctx() as conn: r=conn.execute("SELECT * FROM groups WHERE chat_id=?",(int(parts[2]),)).fetchone()
        if not r: await q.answer("Group not found.",show_alert=True); return
        body=f"👥 <b>{esc(r['title'])}</b>\\nStatus: {'Active' if r['is_active'] else 'Inactive'}\\nPics: {r['pics_topic'] or 'Not set'}\\nVideos: {r['videos_topic'] or 'Not set'}\\nLong Videos: {r['long_videos_topic'] or 'Not set'}\\nStickers: {r['sticker_topic'] or 'Not set'}"
        await q.edit_message_text(body,parse_mode="HTML",reply_markup=InlineKeyboardMarkup([[_ui_btn("💬 Personal Chat","ui:chat")],[_ui_btn("⬅️ Groups","ui:groups")]])); return
    if action=="scheduler":
        paused = get_config(f"scheduler_paused_{uid}", "0") == "1"
        with db_ctx() as conn:
            pending = conn.execute("SELECT COUNT(*) FROM schedule_deliveries WHERE user_id=? AND status='pending'", (uid,)).fetchone()[0]
            skipped = conn.execute("SELECT COUNT(*) FROM schedule_deliveries WHERE user_id=? AND status='skipped'", (uid,)).fetchone()[0]
            sent = conn.execute("SELECT COUNT(*) FROM schedule_deliveries WHERE user_id=? AND status='sent'", (uid,)).fetchone()[0]
        kb = [
            [_ui_btn("⏸ Pause Scheduler" if not paused else "▶️ Resume Scheduler", "ui:schedpause" if not paused else "ui:schedresume")],
            [_ui_btn("🎯 Select Destinations", "ui:schedselect"), _ui_btn("📊 Queue Status", "ui:schedqueue")],
            [_ui_btn("🕒 Pending Deliveries", "ui:schedpending"), _ui_btn("⚠️ Skipped Deliveries", "ui:schedskipped")],
            [_ui_btn("🔄 Retry Skipped", "ui:schedretry"), _ui_btn("📜 Delivery History", "ui:schedhistory")],
            [_ui_btn("🗑 Clear Pending Queue", "ui:schedclearconfirm")],
            [_ui_btn("💬 Personal Chat", "ui:chat")], [_ui_btn("⬅️ Control Centre", "ui:control")]
        ]
        await q.edit_message_text(
            "⏱ <b>SCHEDULER CONTROL</b>\\n"
            f"Status: {'⏸ Paused' if paused else '▶️ Running'}\\n"
            f"Pending: {pending} · Sent: {sent} · Skipped: {skipped}\\n\\n"
            "Destination select karne ke baad isi DM mein media bhejo. Existing delivery engine unchanged rahega.",
            parse_mode="HTML", reply_markup=InlineKeyboardMarkup(kb)); return
    if action in {"schedpause", "schedresume"}:
        eligible = await get_admin_groups_for_user(context.bot, uid)
        if not eligible:
            await q.edit_message_text("⚠️ Scheduler controls ke liye kam se kam ek active admin destination chahiye.", reply_markup=back_control); return
        set_config(f"scheduler_paused_{uid}", "1" if action=="schedpause" else "0")
        await q.edit_message_text("⏸ Scheduler paused. Queue safe hai." if action=="schedpause" else "▶️ Scheduler resumed. Pending queue process hogi.",
            reply_markup=InlineKeyboardMarkup([[_ui_btn("⏱ Scheduler", "ui:scheduler")],[_ui_btn("💬 Personal Chat","ui:chat")],[_ui_btn("⬅️ Control Centre","ui:control")]])); return
    if action=="schedselect":
        eligible = await get_admin_groups_for_user(context.bot, uid)
        if not eligible:
            await q.edit_message_text("⚠️ Bhalu ko pehle kisi group/channel mein admin banayein.", reply_markup=back_control); return
        kb = _build_schedule_keyboard(uid, eligible).inline_keyboard
        kb = list(kb) + [[_ui_btn("💬 Personal Chat","ui:chat")],[_ui_btn("⬅️ Scheduler","ui:scheduler")]]
        await q.edit_message_text("🎯 <b>SCHEDULER DESTINATIONS</b>\\nSelect/deselect destinations. Phir isi DM mein photos/videos bhejein.", parse_mode="HTML", reply_markup=InlineKeyboardMarkup(kb)); return
    if action=="schedqueue":
        await q.edit_message_text(_scheduler_status_text(uid), parse_mode="HTML", reply_markup=InlineKeyboardMarkup([[_ui_btn("🔄 Refresh","ui:scheduler")],[_ui_btn("💬 Personal Chat","ui:chat")],[_ui_btn("⬅️ Scheduler","ui:scheduler")]])); return
    if action in {"schedpending","schedskipped","schedhistory"}:
        status = {"schedpending":"pending","schedskipped":"skipped","schedhistory":"sent"}[action]
        with db_ctx() as conn:
            rows = conn.execute(
                "SELECT d.delivery_id,d.batch_id,d.item_id,d.error_msg,d.updated_at,COALESCE(g.title,c.title,'Destination') AS title,i.media_type "
                "FROM schedule_deliveries d LEFT JOIN groups g ON g.chat_id=d.chat_id LEFT JOIN channels c ON c.chat_id=d.chat_id "
                "LEFT JOIN schedule_items i ON i.item_id=d.item_id WHERE d.user_id=? AND d.status=? ORDER BY d.delivery_id DESC LIMIT 20",
                (uid,status)).fetchall()
        heading = {"pending":"🕒 PENDING DELIVERIES","skipped":"⚠️ SKIPPED DELIVERIES","sent":"📜 RECENT DELIVERY HISTORY"}[action]
        lines = [f"<b>{heading}</b>"]
        if rows:
            for r in rows:
                line=f"• #{r['delivery_id']} · Batch #{r['batch_id']} · {esc(r['media_type'] or 'item')} → <b>{esc(r['title'] or 'Destination')}</b>"
                if status=="skipped" and r["error_msg"]:
                    line += f"\\n  <code>{esc((r['error_msg'] or '')[:100])}</code>"
                lines.append(line)
        else:
            lines.append("Koi record nahi mila.")
        kb = [[_ui_btn("⏱ Scheduler","ui:scheduler")],[_ui_btn("💬 Personal Chat","ui:chat")],[_ui_btn("⬅️ Control Centre","ui:control")]]
        await q.edit_message_text("\\n".join(lines),parse_mode="HTML",reply_markup=InlineKeyboardMarkup(kb)); return
    if action=="schedretry":
        with db_ctx() as conn:
            cur=conn.execute("UPDATE schedule_deliveries SET status='pending',error_msg='',updated_at=? WHERE user_id=? AND status='skipped'",
                (datetime.now(timezone.utc).isoformat(),uid))
        await q.edit_message_text(f"🔄 {cur.rowcount} skipped deliveries queue mein wapas daal di. Already sent deliveries ko touch nahi kiya.",
            reply_markup=InlineKeyboardMarkup([[_ui_btn("⏱ Scheduler","ui:scheduler")],[_ui_btn("💬 Personal Chat","ui:chat")]])); return
    if action=="schedclearconfirm":
        await q.edit_message_text("⚠️ <b>Pending queue clear karni hai?</b> Sirf pending deliveries cancel hongi. Sent aur skipped records safe rahenge.",
            parse_mode="HTML",reply_markup=InlineKeyboardMarkup([[_ui_btn("🗑 Confirm Clear","ui:schedclear"),_ui_btn("❌ Cancel","ui:scheduler")],[_ui_btn("💬 Personal Chat","ui:chat")]])); return
    if action=="schedclear":
        with db_ctx() as conn:
            cur=conn.execute("DELETE FROM schedule_deliveries WHERE user_id=? AND status='pending'",(uid,))
        dm_draft_queues.pop(uid,None)
        await q.edit_message_text(f"🗑 {cur.rowcount} pending deliveries clear kar di.",
            reply_markup=InlineKeyboardMarkup([[_ui_btn("⏱ Scheduler","ui:scheduler")],[_ui_btn("💬 Personal Chat","ui:chat")]])); return
    if action=="media":
        with db_ctx() as conn:
            rows=conn.execute("SELECT item_type,COUNT(*) AS n FROM media_items GROUP BY item_type ORDER BY item_type").fetchall()
            group_rows=conn.execute("SELECT title,stats_pics,stats_videos,stats_long,stats_links,stats_captions FROM groups WHERE is_active=1 ORDER BY title LIMIT 12").fetchall()
        lines=["🗂 <b>MEDIA MANAGEMENT</b>","<b>Tracked media by type:</b>"]
        lines.extend([f"• {esc(r['item_type'] or 'Other')}: {r['n']}" for r in rows] or ["• Abhi media records nahi hain."])
        lines.append("\\n<b>Group counters:</b>")
        lines.extend([f"• {esc(r['title'] or 'Group')}: Pics {r['stats_pics'] or 0} · Videos {r['stats_videos'] or 0} · Long {r['stats_long'] or 0}" for r in group_rows] or ["• No active groups."])
        await q.edit_message_text("\\n".join(lines),parse_mode="HTML",reply_markup=InlineKeyboardMarkup([[_ui_btn("👥 Group Management","ui:groups")],[_ui_btn("💬 Personal Chat","ui:chat")],[_ui_btn("⬅️ Control Centre","ui:control")]])); return
    if action=="stats":
        with db_ctx() as conn:
            groups=conn.execute("SELECT COUNT(*) n FROM groups WHERE is_active=1").fetchone()["n"]
            channels=conn.execute("SELECT COUNT(*) n FROM channels WHERE is_active=1").fetchone()["n"]
            protected=conn.execute("SELECT COUNT(*) n FROM profile_shield WHERE status='approved'").fetchone()["n"]
            sessions=conn.execute("SELECT COUNT(*) n FROM shield_chat_sessions WHERE status='active'").fetchone()["n"]
            media=conn.execute("SELECT COUNT(*) n FROM media_items").fetchone()["n"]
        await q.edit_message_text(f"📊 <b>STATISTICS</b>\\nActive groups: {groups}\\nActive channels: {channels}\\nProtected members: {protected}\\nActive Shield chats: {sessions}\\nTracked media: {media}",parse_mode="HTML",reply_markup=back_control); return
    if action=="settings":
        with db_ctx() as conn:
            active_groups=conn.execute("SELECT COUNT(*) FROM groups WHERE is_active=1").fetchone()[0]
            shielded=conn.execute("SELECT COUNT(*) FROM profile_shield WHERE status='approved'").fetchone()[0]
            warning_rows=conn.execute("SELECT COUNT(*) FROM warnings WHERE count>0").fetchone()[0]
        body=("🔐 <b>SETTINGS & PROTECTION</b>\\n"
              "Protection modules are running from the existing group configuration. Is panel se current state dekhein; moderation engine ko yahan se change nahi kiya ja raha.\\n\\n"
              f"Active groups: {active_groups}\\nApproved Profile Shield users: {shielded}\\nUsers with warnings: {warning_rows}\\n\\n"
              "Group-wise welcome, exit, rules aur topic settings dekhne ke liye Group Management kholein.")
        await q.edit_message_text(body,parse_mode="HTML",reply_markup=InlineKeyboardMarkup([[_ui_btn("👥 Group Management","ui:groups")],[_ui_btn("🛡 Profile Shield","ui:shield")],[_ui_btn("💬 Personal Chat","ui:chat")],[_ui_btn("⬅️ Control Centre","ui:control")]])); return
    if action=="backup":
        await q.edit_message_text("💾 <b>BACKUP & RESTORE</b>\\nBackup se current Bhalu database ki safe copy milegi. Restore ke liye apni .db file yahin DM mein bhejein, phir confirmation button dabayein.",
            parse_mode="HTML",reply_markup=InlineKeyboardMarkup([[_ui_btn("📤 Create Backup Now","ui:backupnow")],[_ui_btn("📥 Restore Instructions","ui:restorehelp")],[_ui_btn("💬 Personal Chat","ui:chat")],[_ui_btn("⬅️ Control Centre","ui:control")]])); return
    if action=="backupnow":
        if not is_owner(uid): return
        if not os.path.exists(DB_PATH):
            await q.edit_message_text("⚠️ Database file nahi mili.",reply_markup=back_control); return
        snap=_create_sqlite_snapshot()
        try:
            with open(snap,"rb") as fh:
                await context.bot.send_document(chat_id=uid,document=fh,
                    filename=f"bhalu_backup_{datetime.now(timezone.utc).strftime('%Y%m%d_%H%M%S')}.db",
                    caption="💾 Bhalu Safe Database Snapshot. Restore ke liye ye file isi DM mein bhejein.")
            await q.edit_message_text("✅ Backup file aapke DM mein bhej di.",reply_markup=back_control)
        except Exception as e:
            await q.edit_message_text(f"❌ Backup failed: {esc(e)}",parse_mode="HTML",reply_markup=back_control)
        finally:
            if os.path.exists(snap): os.remove(snap)
        return
    if action=="restorehelp":
        await q.edit_message_text("📥 <b>RESTORE</b>\\nApni valid .db / .sqlite / .sqlite3 backup file Bhalu ke isi DM mein bhejein. File verify hone ke baad Confirm Restore ka button aayega.",
            parse_mode="HTML",reply_markup=InlineKeyboardMarkup([[_ui_btn("💬 Personal Chat","ui:chat")],[_ui_btn("⬅️ Backup & Restore","ui:backup")]])); return


async def cmd_start(update: Update, context: ContextTypes.DEFAULT_TYPE):
    chat = update.effective_chat
    user = update.effective_user

    if chat.type == "private":
        if context.args and context.args[0].startswith("shieldchat_"):
            token = context.args[0][11:]
            with db_ctx() as conn:
                link = conn.execute("SELECT protected_user_id FROM shield_chat_links WHERE token=?", (token,)).fetchone()
                if not link:
                    await update.message.reply_text("⚠️ Ye Profile Shield chat link valid nahi hai.")
                    return
                protected_id = int(link["protected_user_id"])
                if protected_id == user.id:
                    await update.message.reply_text("Ye aapka apna Profile Shield link hai.")
                    return
                existing = conn.execute(
                    "SELECT session_id,status FROM shield_chat_sessions WHERE protected_user_id=? AND peer_user_id=?",
                    (protected_id, user.id),
                ).fetchone()
                if existing and existing["status"] == "active":
                    await update.message.reply_text("✅ Aapki anonymous chat pehle se active hai. Yahin message bhejein.")
                    return
                if existing:
                    session_id = int(existing["session_id"])
                    conn.execute(
                        "UPDATE shield_chat_sessions SET status='pending',peer_name=?,created_at=? WHERE session_id=?",
                        (user.full_name or "Guest", datetime.now(timezone.utc).isoformat(), session_id),
                    )
                else:
                    cur = conn.execute(
                        "INSERT INTO shield_chat_sessions(protected_user_id,peer_user_id,peer_name,status,created_at) VALUES(?,?,?,'pending',?)",
                        (protected_id, user.id, user.full_name or "Guest", datetime.now(timezone.utc).isoformat()),
                    )
                    session_id = cur.lastrowid
            try:
                await context.bot.send_message(
                    chat_id=protected_id,
                    text=f"🛡 <b>Anonymous chat request</b>\n{esc(user.full_name or 'A group member')} aapse Bhalu ke through baat karna chahte hain. Aapki identity unhe nahi dikhegi. Owner ko dono taraf ke messages ki copies milengi.\n\nChat allow karni hai?",
                    parse_mode="HTML",
                    reply_markup=InlineKeyboardMarkup([[
                        InlineKeyboardButton("✅ Allow", callback_data=f"shieldchat:accept:{session_id}"),
                        InlineKeyboardButton("❌ Decline", callback_data=f"shieldchat:decline:{session_id}"),
                    ]]),
                )
                await update.message.reply_text("📨 Request protected member ko bhej di. Unki approval ke baad anonymous chat start hogi.")
            except TelegramError:
                with db_ctx() as conn:
                    conn.execute("UPDATE shield_chat_sessions SET status='failed' WHERE session_id=?", (session_id,))
                await update.message.reply_text("⚠️ Protected member ko request nahi bhej paya. Unhe pehle Bhalu DM start karna hoga.")
            return
        await show_main_menu(update, context, edit=False)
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

    # Seed the owner's supplied topic IDs only when no mapping exists. Never overwrite a saved hard-lock.
    seeded = {"videos_topic": 2, "pics_topic": 48, "sticker_topic": 9481, "long_videos_topic": 59}
    grp = get_group(chat.id) or {}
    for col, topic_id in seeded.items():
        if grp.get("setup_mode") != "topics":
            update_group_field(chat.id, col, topic_id)
    keyboard = [
        [InlineKeyboardButton("🔎 Verify Existing", callback_data="setup_verify")],
        [InlineKeyboardButton("➕ Create New", callback_data="setup_create")],
        [InlineKeyboardButton("🚫 No Topics", callback_data="setup_skip")],
    ]
    await update.message.reply_text(
        "🐻 <b>Bhalu Topic Manager</b>\n\n"
        "🔎 Verify Existing: saved topic IDs test karke Hard Lock karein.\n"
        "➕ Create New: Bhalu 4 topics khud banayega.\n"
        "🚫 No Topics: sorting band, saara content General mein rahega.",
        reply_markup=InlineKeyboardMarkup(keyboard),
        parse_mode="HTML",
    )
    # Keep only the interactive setup menu visible.
    await safe_delete(update.message)





async def on_shield_chat_callback(update: Update, context: ContextTypes.DEFAULT_TYPE):
    q = update.callback_query
    user = q.from_user
    parts = (q.data or "").split(":")
    if len(parts) != 3 or parts[1] not in ("accept", "decline"):
        await q.answer()
        return
    try:
        session_id = int(parts[2])
    except ValueError:
        await q.answer("Invalid request.", show_alert=True)
        return
    with db_ctx() as conn:
        row = conn.execute("SELECT * FROM shield_chat_sessions WHERE session_id=?", (session_id,)).fetchone()
        if not row or int(row["protected_user_id"]) != user.id or row["status"] != "pending":
            await q.answer("Ye request ab active nahi hai.", show_alert=True)
            return
        status = "active" if parts[1] == "accept" else "declined"
        conn.execute("UPDATE shield_chat_sessions SET status=? WHERE session_id=?", (status, session_id))
    await q.answer("Chat allowed." if status == "active" else "Request declined.")
    if status == "active":
        await q.edit_message_text("✅ Anonymous chat active. Aap yahin Bhalu ko message bhejein. Owner ko dono taraf ke messages ki copies milengi.")
        try:
            await context.bot.send_message(
                chat_id=int(row["peer_user_id"]),
                text="✅ Protected member ne request accept kar li. Ab yahin Bhalu ko message bhejkar anonymously baat karein.",
            )
        except TelegramError:
            pass
    else:
        await q.edit_message_text("❌ Anonymous chat request decline kar di.")
        try:
            await context.bot.send_message(chat_id=int(row["peer_user_id"]), text="ℹ️ Protected member ne abhi chat request accept nahi ki.")
        except TelegramError:
            pass


async def on_profile_callback(update: Update, context: ContextTypes.DEFAULT_TYPE):
    q = update.callback_query
    user = q.from_user
    data = q.data or ""
    owner_id = get_owner_id()
    await q.answer()
    if data == "profile:request":
        with db_ctx() as conn:
            row = conn.execute("SELECT status FROM profile_shield WHERE user_id=?", (user.id,)).fetchone()
            if row and row["status"] == "approved":
                await q.message.reply_text("🛡 Aapka Profile Shield already active hai.")
                return
            conn.execute("INSERT OR REPLACE INTO profile_shield(user_id,status,requested_at) VALUES(?,?,?)",
                         (user.id, "pending", datetime.now(timezone.utc).isoformat()))
        if owner_id:
            kb = InlineKeyboardMarkup([[
                InlineKeyboardButton("✅ Approve", callback_data=f"profile:approve:{user.id}"),
                InlineKeyboardButton("❌ Reject", callback_data=f"profile:reject:{user.id}")
            ]])
            try:
                await context.bot.send_message(owner_id,
                    f"🛡 <b>Profile Shield request</b>\nName: {esc(user.full_name)}\n"
                    f"Username: @{esc(user.username or 'none')}\nID: <code>{user.id}</code>",
                    parse_mode="HTML", reply_markup=kb)
            except TelegramError:
                pass
        await q.message.reply_text("📨 Request owner ko bhej di. Approval ke baad alias aur photo set kar sakte hain.")
        return
    if data == "profile:panel":
        if not is_owner(user.id):
            await q.answer("Sirf owner ke liye.", show_alert=True)
            return
        kb = InlineKeyboardMarkup([
            [InlineKeyboardButton("📥 Pending requests", callback_data="profile:inbox")],
            [InlineKeyboardButton("👥 Protected users", callback_data="profile:users")],
            [InlineKeyboardButton("💬 Personal Chat", callback_data="ui:chat")]
        ])
        await q.message.reply_text("🛡 <b>Profile Shield Control</b>", parse_mode="HTML", reply_markup=kb)
        return
    if data == "profile:alias":
        with db_ctx() as conn:
            row=conn.execute("SELECT status FROM profile_shield WHERE user_id=?", (user.id,)).fetchone()
        if not row or row["status"] != "approved":
            await q.message.reply_text("Pehle Profile Shield approval request bhejein.")
            return
        context.user_data["profile_alias_pending"]=True
        await q.message.reply_text("Apna display alias bhejein (maximum 32 characters).")
        return
    if data == "profile:photo":
        with db_ctx() as conn:
            row=conn.execute("SELECT status FROM profile_shield WHERE user_id=?", (user.id,)).fetchone()
        if not row or row["status"] != "approved":
            await q.message.reply_text("Pehle Profile Shield approval request bhejein.")
            return
        context.user_data["profile_photo_pending"]=True
        await q.message.reply_text("Apni profile picture yahan photo ke roop mein bhejein.")
        return
    if data == "profile:inbox" or data == "profile:users":
        if not is_owner(user.id):
            await q.answer("Sirf owner ke liye.", show_alert=True)
            return
        status = "pending" if data.endswith("inbox") else "approved"
        with db_ctx() as conn:
            rows=conn.execute("SELECT user_id,alias FROM profile_shield WHERE status=? ORDER BY requested_at DESC LIMIT 30",(status,)).fetchall()
        if not rows:
            await q.message.reply_text("Is list mein abhi koi user nahi hai.")
            return
        for row in rows:
            uid=int(row["user_id"])
            if status == "pending":
                kb=InlineKeyboardMarkup([[InlineKeyboardButton("✅ Approve",callback_data=f"profile:approve:{uid}"),
                                          InlineKeyboardButton("❌ Reject",callback_data=f"profile:reject:{uid}")],
                                         [InlineKeyboardButton("💬 Personal Chat",callback_data="ui:chat")]])
                await q.message.reply_text(f"Pending request: <code>{uid}</code>",parse_mode="HTML",reply_markup=kb)
            else:
                kb=InlineKeyboardMarkup([[InlineKeyboardButton("🚫 Revoke access",callback_data=f"profile:revoke:{uid}")],
                                         [InlineKeyboardButton("💬 Personal Chat",callback_data="ui:chat")]])
                await q.message.reply_text(f"Protected user: <code>{uid}</code> | {esc(row['alias'] or 'Alias not set')}",
                                           parse_mode="HTML",reply_markup=kb)
        return
    parts=data.split(":")
    if len(parts)==3 and parts[1] in ("approve","reject","revoke"):
        if not is_owner(user.id):
            await q.answer("Sirf owner action le sakta hai.", show_alert=True)
            return
        uid=int(parts[2])
        action=parts[1]
        with db_ctx() as conn:
            if action=="approve":
                conn.execute("UPDATE profile_shield SET status='approved',approved_at=? WHERE user_id=?",
                             (datetime.now(timezone.utc).isoformat(),uid))
            else:
                conn.execute("UPDATE profile_shield SET status=? WHERE user_id=?",
                             ("rejected" if action=="reject" else "revoked",uid))
        try:
            await context.bot.send_message(uid,
                "✅ Profile Shield approved. /start ke buttons se alias aur profile picture set karein."
                if action=="approve" else "ℹ️ Profile Shield request/access reject ya revoke kar diya gaya hai.")
        except TelegramError:
            pass
        await q.edit_message_text(("✅ Approved" if action=="approve" else "❌ Rejected" if action=="reject" else "🚫 Access revoked"))

async def on_setup_callback(update: Update, context: ContextTypes.DEFAULT_TYPE):
    query = update.callback_query
    chat = query.message.chat
    user = query.from_user

    # The configured bot owner must always be allowed to operate Topic Manager,
    # even if Render's ephemeral SQLite has lost the saved owner_id.
    if user.id != 9191718674 and not await is_user_admin(context, chat.id, user.id):
        await query.answer("Sirf Admins use kar sakte hain!", show_alert=True)
        return

    await query.answer()
    ensure_group(chat.id, chat.title or "Unnamed")
    choice = query.data

    if choice == "setup_verify":
        grp = get_group(chat.id) or {}
        topic_map = [
            ("Pics", "pics_topic", 48),
            ("Videos", "videos_topic", 2),
            ("Long Videos", "long_videos_topic", 59),
            ("Stickers", "sticker_topic", 9481),
        ]
        checked = []
        failures = []
        for label, column, default_id in topic_map:
            topic_id = int(grp.get(column) or default_id)
            try:
                test_msg = await context.bot.send_message(
                    chat_id=chat.id, message_thread_id=topic_id,
                    text=f"🔎 Bhalu verification: <b>{label}</b> topic (ID <code>{topic_id}</code>)",
                    parse_mode="HTML",
                )
                checked.append((label, column, topic_id))
                try:
                    await test_msg.delete()
                except TelegramError:
                    pass
            except TelegramError as e:
                failures.append(f"❌ {label} (ID {topic_id}): {esc(e)}")
        if failures:
            update_group_field(chat.id, "setup_mode", "pending")
            await query.edit_message_text(
                "⚠️ <b>Verification incomplete</b>\n" + "\n".join(failures) +
                "\n\nIDs verify hone ke baad hi Hard Lock hoga.",
                parse_mode="HTML",
            )
            return
        for label, column, topic_id in checked:
            update_group_field(chat.id, column, topic_id)
        update_group_field(chat.id, "setup_mode", "verify_pending")
        await query.edit_message_text(
            "✅ <b>Chaaron existing topics verified!</b>\n\n" +
            "\n".join(f"• {label}: <code>{topic_id}</code>" for label, _, topic_id in checked) +
            "\n\nMapping lock karne ke liye button dabao.",
            reply_markup=InlineKeyboardMarkup([[InlineKeyboardButton("🔒 Hard Lock", callback_data="setup_hardlock")]]),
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
            ("sticker_topic", "sticker_name", "Stickers"),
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
            "🚫 <b>No Topics mode active!</b>\n"
            "Media sorting aur topic routing band hain. Saara content General mein rahega.\n"
            "Bhalu ki moderation, Shield, DM aur baaki features active rahenge.",
            parse_mode="HTML",
        )

    elif choice == "setup_hardlock":
        grp = get_group(chat.id) or {}
        required = ("pics_topic", "videos_topic", "long_videos_topic", "sticker_topic")
        if any(not grp.get(col) for col in required):
            await query.answer("Topic mapping incomplete hai.", show_alert=True)
            return
        update_group_field(chat.id, "setup_mode", "topics")
        await query.edit_message_text(
            "🔒 <b>HARD LOCK COMPLETE</b>\n\n"
            "Pics: <code>48</code>\nVideos: <code>2</code>\n"
            "Long Videos: <code>59</code>\nStickers: <code>9481</code>\n\n"
            "Sorting enabled. Saved mapping normal restart/update par overwrite nahi hogi.",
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


async def cmd_setstickers(update: Update, context: ContextTypes.DEFAULT_TYPE):
    await set_topic_handler(update, context, "sticker_topic", "sticker_name", "Stickers")


async def cmd_setlinks(update: Update, context: ContextTypes.DEFAULT_TYPE):
    await set_topic_handler(update, context, "links_topic", "links_name", "Links")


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
            grp.get("sticker_topic"): "sticker_name",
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
            f" 👥 Members: {m_count} | Mode: {r['setup_mode']}\n"
            f" 👤 Added by: {r['added_by']}\n"
            f" 📈 Sorted: Pics({r['stats_pics']}) | Vid({r['stats_videos']}) | Long({r['stats_long']})\n"
        )

    full_text = "\n".join(lines)
    for i in range(0, len(full_text), 4000):
        await update.message.reply_text(full_text[i : i + 4000], parse_mode="HTML")


# ==================== OWNER GROUP / CHANNEL ACCESS ====================
async def _owner_targets(kind):
    table = "groups" if kind == "group" else "channels"
    with db_ctx() as conn:
        return [dict(row) for row in conn.execute(
            f"SELECT chat_id,title FROM {table} WHERE is_active=1 ORDER BY title COLLATE NOCASE"
        ).fetchall()]


async def _send_owner_target_list(update, kind):
    user = update.effective_user
    if not user or not is_owner(user.id):
        return
    rows = await _owner_targets(kind)
    label = "Groups" if kind == "group" else "Channels"
    if not rows:
        await update.effective_message.reply_text(f"Abhi Bhalu ke paas koi active {label.lower()} registered nahi hai.")
        return
    lines = [f"🐻 <b>Bhalu {label} ({len(rows)})</b>", ""]
    for row in rows:
        lines.append(f"• <b>{esc(row.get('title') or label[:-1])}</b>\n  ID: <code>{int(row['chat_id'])}</code>")
    lines.append("\nInvite link: <code>/getlink CHAT_ID</code>")
    lines.append("Recorded content DM: <code>/getcontent CHAT_ID</code>")
    body = "\n".join(lines)
    for offset in range(0, len(body), 3900):
        await update.effective_message.reply_text(body[offset:offset + 3900], parse_mode="HTML")


async def cmd_mygroups(update: Update, context: ContextTypes.DEFAULT_TYPE):
    await _send_owner_target_list(update, "group")


async def cmd_mychannels(update: Update, context: ContextTypes.DEFAULT_TYPE):
    await _send_owner_target_list(update, "channel")


async def cmd_getlink(update: Update, context: ContextTypes.DEFAULT_TYPE):
    user, msg = update.effective_user, update.effective_message
    if not user or not is_owner(user.id):
        return
    if not context.args or not context.args[0].lstrip("-").isdigit():
        await msg.reply_text("Usage: <code>/getlink CHAT_ID</code>\nPehle /mygroups ya /mychannels dekhein.", parse_mode="HTML")
        return
    chat_id = int(context.args[0])
    with db_ctx() as conn:
        row = conn.execute(
            "SELECT title FROM groups WHERE chat_id=? AND is_active=1 UNION ALL "
            "SELECT title FROM channels WHERE chat_id=? AND is_active=1 LIMIT 1",
            (chat_id, chat_id),
        ).fetchone()
    if not row:
        await msg.reply_text("⚠️ Ye chat Bhalu ke active records mein nahi mili.")
        return
    try:
        chat = await context.bot.get_chat(chat_id)
        username = getattr(chat, "username", None)
        if username:
            link = f"https://t.me/{username}"
        else:
            invite = await context.bot.export_chat_invite_link(chat_id)
            link = invite
        await msg.reply_text(
            f"🔗 <b>{esc(row['title'] or 'Chat')} ka link</b>\n{esc(link)}",
            parse_mode="HTML", disable_web_page_preview=True,
        )
    except TelegramError as e:
        logger.warning("Owner invite-link request failed for %s: %s", chat_id, e)
        await msg.reply_text(
            "⚠️ Link generate nahi hua. Private chat ke liye Bhalu ko admin aur invite-user permission chahiye; "
            "channel/group ka invite-link restriction bhi check karein."
        )


async def cmd_getcontent(update: Update, context: ContextTypes.DEFAULT_TYPE):
    user, msg = update.effective_user, update.effective_message
    if not user or not is_owner(user.id):
        return
    if not context.args or not context.args[0].lstrip("-").isdigit():
        await msg.reply_text("Usage: <code>/getcontent CHAT_ID</code>\nPehle /mygroups ya /mychannels dekhein.", parse_mode="HTML")
        return
    chat_id = int(context.args[0])
    with db_ctx() as conn:
        is_group = conn.execute("SELECT 1 FROM groups WHERE chat_id=? AND is_active=1", (chat_id,)).fetchone()
        is_channel = conn.execute("SELECT 1 FROM channels WHERE chat_id=? AND is_active=1", (chat_id,)).fetchone()
        if is_channel:
            rows = conn.execute(
                "SELECT message_id FROM channel_posts WHERE chat_id=? ORDER BY message_id DESC LIMIT 10",
                (chat_id,),
            ).fetchall()
        elif is_group:
            rows = conn.execute(
                "SELECT message_id FROM tracked_text_messages WHERE chat_id=? ORDER BY message_id DESC LIMIT 10",
                (chat_id,),
            ).fetchall()
        else:
            rows = []
    if not is_group and not is_channel:
        await msg.reply_text("⚠️ Ye chat Bhalu ke active records mein nahi mili.")
        return
    if not rows:
        await msg.reply_text(
            "Is chat ka koi retrievable recorded message nahi mila. Bhalu Telegram ki purani history ko "
            "backfill/scan nahi kar sakta; sirf uske recorded aur abhi accessible messages copy ho sakte hain."
        )
        return
    sent = 0
    failed = 0
    for row in reversed(rows):
        try:
            await context.bot.copy_message(
                chat_id=msg.chat_id,
                from_chat_id=chat_id,
                message_id=int(row["message_id"]),
            )
            sent += 1
        except TelegramError as e:
            failed += 1
            logger.info("Owner content copy skipped %s/%s: %s", chat_id, row["message_id"], e)
    await msg.reply_text(
        f"📨 <b>Content delivery complete</b>\nCopied: {sent}\nUnavailable/protected: {failed}\n"
        "Note: ye latest recorded messages hain, complete chat history nahi.",
        parse_mode="HTML",
    )


# ==================== SERVICE EVENTS (NAME LOCK + JOIN/LEAVE CLEANUP) ====================
async def on_service_events(update: Update, context: ContextTypes.DEFAULT_TYPE):
    msg = update.effective_message
    chat = update.effective_chat
    if not msg or chat.type not in ("group", "supergroup"):
        return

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


# ==================== MEDIA TRANSFER ====================
async def _transfer_boundary_context(update, context):
    """Resolve the actor for transfer boundaries in groups and channels."""
    msg = update.effective_message
    chat = update.effective_chat
    user = update.effective_user
    if not msg or not chat:
        return None, None, None

    if chat.type == "channel":
        # Channel posts do not expose the human author. Only the configured
        # Bhalu owner may set boundaries, and that owner must be a channel admin.
        actor_id = get_owner_id()
        if not actor_id:
            await msg.reply_text("⚠️ Bhalu owner set nahi hai. Pehle /setowner configure karein.")
            return None, None, None
        try:
            member = await context.bot.get_chat_member(chat.id, actor_id)
            if member.status not in ("administrator", "creator"):
                await msg.reply_text("⚠️ Bhalu owner ko is channel ka admin hona zaroori hai.")
                return None, None, None
        except TelegramError:
            await msg.reply_text("⚠️ Channel access check fail hua. Bhalu ko channel admin banayein.")
            return None, None, None
        return msg, chat, actor_id

    if chat.type in ("group", "supergroup") and user and await is_user_admin(context, chat.id, user.id):
        return msg, chat, user.id

    return None, None, None


def _transfer_boundary_message_id(msg, context):
    if msg.reply_to_message:
        return int(msg.reply_to_message.message_id)
    # Channel posts may be standalone posts, so also accept an explicit ID:
    # /setstart 12345 or /setend 67890
    args = getattr(context, "args", None) or []
    if args:
        try:
            return int(args[0])
        except (TypeError, ValueError):
            return None
    raw = (msg.text or msg.caption or "").split()
    if len(raw) > 1:
        try:
            return int(raw[1])
        except (TypeError, ValueError):
            return None
    return None


async def cmd_setstart(update: Update, context: ContextTypes.DEFAULT_TYPE):
    msg, chat, actor_id = await _transfer_boundary_context(update, context)
    if not msg:
        return
    start_id = _transfer_boundary_message_id(msg, context)
    if not start_id:
        await msg.reply_text(
            "⚠️ Start message par reply karke /setstart bhejein, ya channel mein /setstart MESSAGE_ID use karein.",
            parse_mode="HTML",
        )
        return

    with db_ctx() as conn:
        conn.execute(
            """ INSERT INTO transfer_state (user_id, source_chat_id, start_msg_id) VALUES (?, ?, ?)
                ON CONFLICT(user_id) DO UPDATE SET source_chat_id = excluded.source_chat_id,
                start_msg_id = excluded.start_msg_id """,
            (actor_id, chat.id, start_id),
        )

    await safe_delete(msg)
    notice = await context.bot.send_message(
        chat_id=chat.id,
        message_thread_id=getattr(msg, "message_thread_id", None),
        text=f"✅ Start ID saved: <code>{start_id}</code>",
        parse_mode="HTML",
    )
    await asyncio.sleep(4)
    await safe_delete(notice)


async def cmd_setend(update: Update, context: ContextTypes.DEFAULT_TYPE):
    msg, chat, actor_id = await _transfer_boundary_context(update, context)
    if not msg:
        return
    end_id = _transfer_boundary_message_id(msg, context)
    if not end_id:
        await msg.reply_text(
            "⚠️ Last message par reply karke /setend bhejein, ya channel mein /setend MESSAGE_ID use karein.",
            parse_mode="HTML",
        )
        return

    with db_ctx() as conn:
        prev = conn.execute("SELECT source_chat_id FROM transfer_state WHERE user_id = ?", (actor_id,)).fetchone()
        if prev and prev["source_chat_id"] and prev["source_chat_id"] != chat.id:
            await msg.reply_text(
                "⚠️ <code>/setstart</code> kisi aur chat/channel mein set hai. Dono boundaries same source mein set karein.",
                parse_mode="HTML",
            )
            return
        conn.execute(
            """ INSERT INTO transfer_state (user_id, source_chat_id, end_msg_id) VALUES (?, ?, ?)
                ON CONFLICT(user_id) DO UPDATE SET source_chat_id = excluded.source_chat_id,
                end_msg_id = excluded.end_msg_id """,
            (actor_id, chat.id, end_id),
        )

    await safe_delete(msg)
    notice = await context.bot.send_message(
        chat_id=chat.id,
        message_thread_id=getattr(msg, "message_thread_id", None),
        text=f"✅ End ID saved: <code>{end_id}</code>\nAb Bhalu DM mein /store chalayein.",
        parse_mode="HTML",
    )
    await asyncio.sleep(4)
    await safe_delete(notice)


async def on_channel_transfer_boundary(update: Update, context: ContextTypes.DEFAULT_TYPE):
    """CommandHandler does not receive channel_post updates; route them explicitly."""
    msg = update.channel_post
    if not msg:
        return
    body = msg.text or msg.caption or ""
    first = body.strip().split(maxsplit=1)[0].split("@", 1)[0].lower() if body.strip() else ""
    if first == "/setstart":
        await cmd_setstart(update, context)
    elif first == "/setend":
        await cmd_setend(update, context)


def _save_transfer_job_db( target_chat_id: int, source_chat_id: int, start_id: int, end_id: int, current_id: int, transferred: int, skipped: int, status_msg_id: int, running: int = 1, delete_source: int = 0, ):
    with db_ctx() as conn:
        conn.execute(
            """ INSERT INTO active_transfer_jobs ( target_chat_id, source_chat_id, start_msg_id, end_msg_id, current_msg_id, transferred, skipped, status_msg_id, running, delete_source ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?) ON CONFLICT(target_chat_id) DO UPDATE SET source_chat_id = excluded.source_chat_id, start_msg_id = excluded.start_msg_id, end_msg_id = excluded.end_msg_id, current_msg_id = excluded.current_msg_id, transferred = excluded.transferred, skipped = excluded.skipped, status_msg_id = excluded.status_msg_id, running = excluded.running, delete_source = excluded.delete_source """,
            (target_chat_id, source_chat_id, start_id, end_id, current_id, transferred, skipped, status_msg_id, running, delete_source),
        )


def _delete_transfer_job_db(target_chat_id: int):
    with db_ctx() as conn:
        conn.execute("DELETE FROM active_transfer_jobs WHERE target_chat_id = ?", (target_chat_id,))


async def _transfer_worker( context_or_app, grp: dict, status_msg_id: int, src_chat_id: int, start_id: int, end_id: int, resume_from: int = None, init_transferred: int = 0, init_skipped: int = 0, ):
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

                if temp.photo:
                    photo = temp.photo[-1]
                    await route_media_item(
                        bot=bot,
                        grp=grp,
                        item_type="photo",
                        unique_key=photo.file_unique_id,
                        file_id=photo.file_id,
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


async def _channel_transfer_worker(bot, user_id: int, target_chat_id: int, source_chat_id: int, start_id: int, end_id: int, status_message_id: int):
    """Forward actual media to a channel; emergency kill stops between messages."""
    transferred = skipped = 0
    try:
        for message_id in range(start_id, end_id + 1):
            state = active_transfers.get(target_chat_id, {})
            if operations_stopped() or not state.get('running', False):
                break
            state['current'] = message_id
            temp = None
            try:
                temp = await bot.forward_message(chat_id=target_chat_id,
                                                  from_chat_id=source_chat_id,
                                                  message_id=message_id)
                is_media = bool(temp.photo or temp.video or temp.document or temp.audio or temp.voice
                                or temp.video_note or temp.animation or temp.sticker)
                if is_media:
                    transferred += 1
                else:
                    await safe_delete(temp)
                    skipped += 1
            except RetryAfter as e:
                await asyncio.sleep(min(float(e.retry_after) + 1, MAX_RETRY_AFTER))
                if operations_stopped() or not active_transfers.get(target_chat_id, {}).get('running', False):
                    break
                try:
                    temp = await bot.forward_message(chat_id=target_chat_id,
                                                      from_chat_id=source_chat_id,
                                                      message_id=message_id)
                    is_media = bool(temp.photo or temp.video or temp.document or temp.audio or temp.voice
                                    or temp.video_note or temp.animation or temp.sticker)
                    if is_media:
                        transferred += 1
                    else:
                        await safe_delete(temp)
                        skipped += 1
                except TelegramError as retry_error:
                    skipped += 1
                    logger.warning("Channel transfer retry failed for %s: %s", message_id, retry_error)
            except TelegramError as e:
                skipped += 1
                logger.warning("Channel transfer failed for %s: %s", message_id, e)
                if temp:
                    await safe_delete(temp)
            state['transferred'] = transferred
            state['skipped'] = skipped
            await asyncio.sleep(0.15)
            if (message_id - start_id + 1) % 100 == 0:
                try:
                    await bot.send_message(user_id,
                        f"📢 Channel transfer progress: {transferred} media sent, {skipped} skipped.")
                except TelegramError:
                    pass
        stopped = operations_stopped() or not active_transfers.get(target_chat_id, {}).get('running', False)
        try:
            label = '🛑 Channel transfer stopped' if stopped else '✅ Channel transfer complete'
            await bot.send_message(user_id,
                f"{label}\nMedia sent: <b>{transferred}</b>\nText/deleted/failed skipped: <b>{skipped}</b>",
                parse_mode="HTML")
        except TelegramError:
            pass
    finally:
        active_transfers.pop(target_chat_id, None)


async def _prepare_transfer_confirmation(bot, user_id, target_chat_id, source_chat_id, start_id, end_id, target_type, target_title, group_record=None, status_chat_id=None):
    """Ask for confirmation without probing/temporarily forwarding any source messages."""
    if operations_stopped():
        await bot.send_message(user_id, '🛑 Emergency Kill Switch active hai. Transfer start nahi ho sakta.')
        return
    if active_transfers.get(target_chat_id, {}).get('running'):
        await bot.send_message(user_id, 'Is destination mein pehle se transfer chal raha hai.')
        return
    pending_transfer_confirmations[user_id] = {
        'target_chat_id': target_chat_id, 'source_chat_id': source_chat_id,
        'start_id': start_id, 'end_id': end_id, 'target_type': target_type,
        'target_title': target_title, 'group_record': group_record,
        'status_chat_id': status_chat_id, 'media_count': None,
    }
    text = (f'📤 <b>Transfer confirmation</b>\nDestination: <b>{esc(target_title)}</b>\n'
            f'📍 Message range: <code>{start_id}–{end_id}</code>\n'
            f'⚡ Pre-scan disabled — koi temporary forwarded message nahi bheja jayega.\n'
            f'Live media count transfer ke dauran update hoga.\n\n'
            f'Confirm karne par actual transfer shuru hoga.')
    keyboard = InlineKeyboardMarkup([[InlineKeyboardButton('✅ Confirm Transfer', callback_data='xfer:confirm'),
                                      InlineKeyboardButton('❌ Cancel', callback_data='xfer:cancel')]])
    await bot.send_message(user_id, text, parse_mode='HTML', reply_markup=keyboard)


async def on_transfer_confirmation_callback(update: Update, context: ContextTypes.DEFAULT_TYPE):
    query = update.callback_query
    user_id = query.from_user.id
    if operations_stopped():
        await query.answer('Emergency Kill Switch active hai.', show_alert=True)
        return
    if query.message.chat.type != 'private':
        await query.answer('DM only!', show_alert=True)
        return
    pending = pending_transfer_confirmations.get(user_id)
    if not pending:
        await query.answer('Ye confirmation expire ho chuka hai. /transfer dobara chalayein.', show_alert=True)
        return
    if query.data == 'xfer:cancel':
        pending_transfer_confirmations.pop(user_id, None)
        await query.answer('Transfer cancelled.')
        await query.edit_message_text('❌ Transfer cancel kar diya gaya. Koi actual media transfer nahi hua.')
        return
    pending_transfer_confirmations.pop(user_id, None)
    await query.answer('Transfer starting…')
    target = pending['target_chat_id']
    source = pending['source_chat_id']
    start_id, end_id = pending['start_id'], pending['end_id']
    total = pending.get('media_count')
    if pending['target_type'] == 'channel':
        active_transfers[target] = {'running': True, 'current': start_id, 'start': start_id,
            'end': end_id, 'transferred': 0, 'skipped': 0, 'owner_id': user_id,
            'target_title': pending['target_title'], 'total_media': None}
        await query.edit_message_text('🚀 Channel transfer start ho raha hai. Live media count update hoga.')
        asyncio.create_task(_channel_transfer_worker(context.bot, user_id, target, source,
                                                     start_id, end_id, query.message.message_id))
        return
    grp = pending.get('group_record') or get_group(target)
    if not grp:
        await query.edit_message_text('Destination group record nahi mila. Transfer start nahi hua.')
        return
    active_transfers[target] = {'running': True, 'current': start_id, 'start': start_id,
        'end': end_id, 'transferred': 0, 'skipped': 0, 'owner_id': user_id,
        'target_title': pending['target_title'], 'total_media': total, 'media_scanned': 0}
    status_chat_id = pending.get('status_chat_id') or target
    status_msg = await context.bot.send_message(status_chat_id,
        '🚀 Transfer started. Pre-scan disabled; live media count yahin update hoga.')
    _save_transfer_job_db(target, source, start_id, end_id, start_id, 0, 0, status_msg.message_id, 1)
    asyncio.create_task(_transfer_worker(context, grp, status_msg.message_id, source, start_id, end_id))


async def cmd_emergencykill(update: Update, context: ContextTypes.DEFAULT_TYPE):
    global emergency_stop_active
    user = update.effective_user
    if not user or not is_owner(user.id):
        await update.effective_message.reply_text('⛔ Sirf bot owner emergency kill switch chala sakta hai.')
        return
    emergency_stop_active = True
    set_config('emergency_stop', '1')
    pending_transfer_confirmations.clear()
    stopped = 0
    for target_id, state in list(active_transfers.items()):
        if state.get('running'):
            state['running'] = False
            _delete_transfer_job_db(target_id)
            stopped += 1
    await update.effective_message.reply_text(
        '🛑 <b>EMERGENCY KILL SWITCH ON</b>\n'
        'Active transfers stop signal bhej diya. Auto-sorting aur scheduled deliveries pause hain.\n'
        'Pending scheduled items delete nahi hue; resume ke baad continue ho sakte hain.',
        parse_mode='HTML')


async def cmd_emergencyresume(update: Update, context: ContextTypes.DEFAULT_TYPE):
    global emergency_stop_active
    user = update.effective_user
    if not user or not is_owner(user.id):
        await update.effective_message.reply_text('⛔ Sirf bot owner emergency switch resume kar sakta hai.')
        return
    emergency_stop_active = False
    set_config('emergency_stop', '0')
    await update.effective_message.reply_text(
        '🟢 <b>Emergency Kill Switch OFF</b>\nNaye operations, auto-sorting aur scheduler dobara allow hain. '
        'Jo transfer beech mein ruka tha use zarurat ho to dobara start karein.',
        parse_mode='HTML')


async def cmd_transfer(update: Update, context: ContextTypes.DEFAULT_TYPE):
    if operations_stopped():
        await emergency_block_message(update)
        return
    chat = update.effective_chat
    user = update.effective_user
    msg = update.effective_message

    # In DM, show every automatically registered group/channel as a tap-to-select destination.
    # No manual chat ID, /start, or Render log lookup is required.
    if chat.type == "private" and not context.args:
        targets = await get_admin_groups_for_user(context.bot, user.id)
        if not targets:
            await msg.reply_text("Abhi koi registered group/channel nahi mila jahan aap admin hon. BHALU ko destination mein admin banayein.")
            return
        with db_ctx() as conn:
            state = conn.execute("SELECT * FROM transfer_state WHERE user_id=?", (user.id,)).fetchone()
        if not state or not state["source_chat_id"] or not state["start_msg_id"] or not state["end_msg_id"]:
            await msg.reply_text("Pehle source group mein pehle aur aakhiri media par reply karke /setstart aur /setend set karein.")
            return
        rows = []
        for target in targets:
            prefix = "📢" if target.get("target_type") == "channel" else "👥"
            title = (target.get("title") or str(target["chat_id"]))[:28]
            rows.append([InlineKeyboardButton(f"{prefix} {title}", callback_data=f"xfer:select:{target['chat_id']}")])
        await msg.reply_text(
            "📤 <b>Transfer destination chunein</b>\n"
            f"Source range: <code>{min(state['start_msg_id'], state['end_msg_id'])}</code>–<code>{max(state['start_msg_id'], state['end_msg_id'])}</code>",
            reply_markup=InlineKeyboardMarkup(rows), parse_mode="HTML")
        return

    # Backward-compatible manual ID option; the normal flow above needs no ID.
    if chat.type == "private" and context.args:
        try:
            target_chat_id = int(context.args[0])
        except (TypeError, ValueError):
            await msg.reply_text("⚠️ Channel ID number sahi nahi hai. Example: <code>/transfer -1001234567890</code>", parse_mode="HTML")
            return
        with db_ctx() as conn:
            channel = conn.execute("SELECT * FROM channels WHERE chat_id=? AND is_active=1", (target_chat_id,)).fetchone()
            state = conn.execute("SELECT * FROM transfer_state WHERE user_id=?", (user.id,)).fetchone()
        if not channel:
            await msg.reply_text("⚠️ Ye channel BHALU ke registered active channels mein nahi mila.")
            return
        if not state or not state["source_chat_id"] or not state["start_msg_id"] or not state["end_msg_id"]:
            await msg.reply_text("Pehle source group mein media range par reply karke /setstart aur /setend set karein.")
            return
        try:
            member = await context.bot.get_chat_member(target_chat_id, user.id)
            bot_member = await context.bot.get_chat_member(target_chat_id, context.bot.id)
            if member.status not in ("administrator", "creator") or bot_member.status != "administrator":
                await msg.reply_text("⚠️ Aap channel admin aur BHALU channel admin hona chahiye.")
                return
        except TelegramError as e:
            await msg.reply_text(f"⚠️ Channel admin check fail hua: <code>{esc(e)}</code>", parse_mode="HTML")
            return
        start_id = min(state["start_msg_id"], state["end_msg_id"])
        end_id = max(state["start_msg_id"], state["end_msg_id"])
        await _prepare_transfer_confirmation(context.bot, user.id, target_chat_id,
            state["source_chat_id"], start_id, end_id, 'channel',
            channel.get("title") or str(target_chat_id), group_record=None,
            status_chat_id=user.id)
        return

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
    if not grp:
        await msg.reply_text("⚠️ Destination group BHALU ke registered groups mein nahi mila. Pehle /start chalayein.", parse_mode="HTML")
        return

    src_chat_id = state["source_chat_id"]
    start_id = min(state["start_msg_id"], state["end_msg_id"])
    end_id = max(state["start_msg_id"], state["end_msg_id"])

    await _prepare_transfer_confirmation(context.bot, user.id, chat.id, src_chat_id,
        start_id, end_id, 'group', chat.title or str(chat.id), group_record=grp,
        status_chat_id=chat.id)


async def on_transfer_destination_callback(update: Update, context: ContextTypes.DEFAULT_TYPE):
    query = update.callback_query
    if operations_stopped():
        await query.answer('Emergency Kill Switch active hai.', show_alert=True)
        return
    user = query.from_user
    if query.message.chat.type != "private":
        await query.answer("DM only!", show_alert=True)
        return
    try:
        target_chat_id = int(query.data.split(":", 2)[2])
    except (ValueError, IndexError):
        await query.answer("Invalid destination", show_alert=True)
        return
    targets = await get_admin_groups_for_user(context.bot, user.id)
    target = next((t for t in targets if int(t["chat_id"]) == target_chat_id), None)
    if not target:
        await query.answer("Ye destination ab available nahi hai ya aap admin nahi hain.", show_alert=True)
        return
    with db_ctx() as conn:
        state = conn.execute("SELECT * FROM transfer_state WHERE user_id=?", (user.id,)).fetchone()
    if not state or not state["source_chat_id"] or not state["start_msg_id"] or not state["end_msg_id"]:
        await query.answer("Pehle /setstart aur /setend set karein.", show_alert=True)
        return
    start_id = min(state["start_msg_id"], state["end_msg_id"])
    end_id = max(state["start_msg_id"], state["end_msg_id"])
    await query.answer("Destination verify ho raha hai…")
    try:
        bot_member = await context.bot.get_chat_member(target_chat_id, context.bot.id)
        if target.get("target_type") == "channel":
            if bot_member.status != "administrator":
                await context.bot.send_message(user.id, "BHALU ko channel mein admin aur Post Messages permission dein.")
                return
        elif bot_member.status not in ("administrator", "creator"):
            await context.bot.send_message(user.id, "BHALU ko destination group mein admin banayein.")
            return
    except TelegramError as e:
        await context.bot.send_message(user.id, f"Destination permission check fail: {esc(e)}")
        return
    try:
        await query.edit_message_text("✅ Destination verify ho gaya. Ab transfer confirmation bhej raha hoon...")
    except TelegramError:
        pass
    grp = get_group(target_chat_id) if target.get("target_type") != "channel" else None
    await _prepare_transfer_confirmation(context.bot, user.id, target_chat_id,
        state["source_chat_id"], start_id, end_id,
        'channel' if target.get("target_type") == "channel" else 'group',
        target.get("title") or str(target_chat_id), group_record=grp,
        status_chat_id=(target_chat_id if target.get("target_type") != "channel" else user.id))


async def cmd_selftransfer(update: Update, context: ContextTypes.DEFAULT_TYPE):
    """Route media within this same group and delete each original only after successful routing."""
    chat = update.effective_chat
    user = update.effective_user
    msg = update.effective_message
    if chat.type not in ("group", "supergroup") or not await is_user_admin(context, chat.id, user.id):
        return
    if active_transfers.get(chat.id, {}).get("running"):
        await msg.reply_text("⏳ Is group me pehle se transfer chal raha hai. <code>/tstatus</code> check karein.", parse_mode="HTML")
        return
    with db_ctx() as conn:
        state = conn.execute("SELECT * FROM transfer_state WHERE user_id = ?", (user.id,)).fetchone()
    if not state or state["source_chat_id"] != chat.id or not state["start_msg_id"] or not state["end_msg_id"]:
        await msg.reply_text(
            "⚠️ Isi group me pehle media par reply karke <code>/setstart</code>, "
            "aur aakhiri media par reply karke <code>/setend</code> karein.", parse_mode="HTML"
        )
        return
    grp = get_group(chat.id)
    if not grp:
        await msg.reply_text("⚠️ Pehle is group me BHALU ka setup complete karein.", parse_mode="HTML")
        return
    start_id = min(state["start_msg_id"], state["end_msg_id"])
    end_id = max(state["start_msg_id"], state["end_msg_id"])
    active_transfers[chat.id] = {"running": True, "current": start_id, "start": start_id,
                                 "end": end_id, "transferred": 0, "skipped": 0, "delete_source": True,
                                 "owner_id": user.id, "target_title": chat.title or str(chat.id)}
    status = await msg.reply_text(
        f"♻️ <b>Self Transfer Started!</b>\nRange: <code>{start_id}</code> se <code>{end_id}</code> tak.\n"
        "Successful media ka original message transfer hote hi delete hoga.", parse_mode="HTML"
    )
    _save_transfer_job_db(chat.id, chat.id, start_id, end_id, start_id, 0, 0, status.message_id, 1, 1)
    asyncio.create_task(_transfer_worker(context, grp, status.message_id, chat.id, start_id, end_id, delete_source=True))


async def cmd_tstatus(update: Update, context: ContextTypes.DEFAULT_TYPE):
    chat = update.effective_chat
    user = update.effective_user
    msg = update.effective_message

    if chat.type == "private":
        rows = [
            (target_id, prog) for target_id, prog in active_transfers.items()
            if prog.get("running") and prog.get("owner_id", get_owner_id()) == user.id
        ]
        if not rows:
            await msg.reply_text("⚪ Aapka koi active group transfer nahi chal raha.")
            return
        parts = ["📊 <b>Live Transfer Status</b>"]
        for target_id, prog in rows:
            total = max(1, prog.get("end", 1) - prog.get("start", 1) + 1)
            processed = min(total, max(0, prog.get("current", prog.get("start", 1)) - prog.get("start", 1) + 1))
            pct = round(processed / total * 100, 1)
            bar = "█" * int(pct // 10) + "░" * (10 - int(pct // 10))
            parts.append(
                f"\n<b>{esc(prog.get('target_title') or target_id)}</b>\n"
                f"{bar} <b>{pct}%</b>\n"
                f"📦 Range messages: {total} | 📍 Current: <code>{prog.get('current')}</code>\n"
                f"✅ Transferred: <b>{prog.get('transferred', 0)}</b> | ⚠️ Failed/Skipped: <b>{prog.get('skipped', 0)}</b>"
            )
        await msg.reply_text("\n".join(parts), parse_mode="HTML")
        return

    prog = active_transfers.get(chat.id)
    if prog and prog.get("running"):
        total = max(1, prog.get("end", 1) - prog.get("start", 1) + 1)
        processed = min(total, max(0, prog.get("current", prog.get("start", 1)) - prog.get("start", 1) + 1))
        pct = round((processed / total) * 100, 1)
        bar = "█" * int(pct // 10) + "░" * (10 - int(pct // 10))
        live_info = (
            f"🟢 <b>Status:</b> Running\n{bar} <b>{pct}%</b>\n"
            f"📍 <b>Current ID:</b> <code>{prog.get('current')}</code> / <code>{prog.get('end')}</code>\n"
            f"📥 <b>Transferred:</b> {prog.get('transferred', 0)} | ⚠️ <b>Failed/Skipped:</b> {prog.get('skipped', 0)}"
        )
    else:
        live_info = "⚪ <b>Status:</b> Koi active transfer nahi chal raha."
    await msg.reply_text(f"📊 <b>Transfer Status</b>\n\n{live_info}", parse_mode="HTML")


async def cmd_stoptransfer(update: Update, context: ContextTypes.DEFAULT_TYPE):
    chat = update.effective_chat
    user = update.effective_user
    msg = update.effective_message

    if chat.type == "private":
        targets = [
            (target_id, prog) for target_id, prog in active_transfers.items()
            if prog.get("running") and prog.get("owner_id", get_owner_id()) == user.id
        ]
        if not targets:
            await msg.reply_text("⚪ Aapka koi active transfer nahi chal raha.")
            return
        for target_id, prog in targets:
            prog["running"] = False
            _delete_transfer_job_db(target_id)
        await msg.reply_text(f"🛑 {len(targets)} active transfer(s) roke ja rahe hain.")
        return

    if chat.type not in ("group", "supergroup") or not await is_user_admin(context, chat.id, user.id):
        return
    if active_transfers.get(chat.id, {}).get("running"):
        active_transfers[chat.id]["running"] = False
        _delete_transfer_job_db(chat.id)
        await msg.reply_text("🛑 Transfer roka ja raha hai...")
    else:
        await msg.reply_text("Abhi koi active transfer nahi chal raha.")


# ==================== CORE ROUTING & ADMIN PRIORITY DEDUP (NO CAPTIONS, 3 TOPICS ONLY) ====================
async def route_media_item( bot, grp: dict, item_type: str, unique_key: str, file_id: str, sender_is_admin: bool, fallback_general: bool = False, caption: str = None, send_as_document: bool = False, ) -> bool:
    if operations_stopped():
        return False
    chat_id = grp["chat_id"]
    if item_type in ("photo", "animation"):
        target_topic = grp.get("pics_topic")
        stat_col = "stats_pics"
    elif item_type == "sticker":
        target_topic = grp.get("sticker_topic")
        stat_col = None
    elif item_type == "long_video":
        target_topic = grp.get("long_videos_topic")
        stat_col = "stats_long"
    else:
        target_topic = grp.get("videos_topic")
        stat_col = "stats_videos"

    if not target_topic and not fallback_general:
        sorting_failure_reasons[(chat_id, item_type, unique_key)] = "Destination topic is not configured."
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

    attribution_msg = None
    try:
        if operations_stopped():
            return False
        if caption and item_type == "sticker":
            label_kwargs = {"chat_id": chat_id, "text": caption, "parse_mode": "HTML"}
            if target_topic:
                label_kwargs["message_thread_id"] = target_topic
            attribution_msg = await bot.send_message(**label_kwargs)
        elif caption:
            send_kwargs["caption"] = caption
            send_kwargs["parse_mode"] = "HTML"
        if item_type == "photo":
            sent = await bot.send_photo(photo=file_id, **send_kwargs)
        elif item_type == "animation":
            sent = await bot.send_animation(animation=file_id, **send_kwargs)
        elif item_type == "sticker":
            sent = await bot.send_sticker(sticker=file_id, **send_kwargs)
        elif send_as_document:
            # Telegram document file_ids must be reposted as documents, not videos.
            sent = await bot.send_document(document=file_id, **send_kwargs)
        else:
            sent = await bot.send_video(video=file_id, **send_kwargs)

        with db_ctx() as conn:
            conn.execute(
                """ INSERT INTO media_items (chat_id, item_type, unique_key, topic_id, posted_msg_id, is_admin) VALUES (?, ?, ?, ?, ?, ?) ON CONFLICT(chat_id, item_type, unique_key) DO UPDATE SET posted_msg_id = excluded.posted_msg_id, is_admin = excluded.is_admin """,
                (chat_id, item_type, unique_key, target_topic or 0, sent.message_id, 1 if sender_is_admin else 0),
            )
        if not replaced_existing and stat_col:
            increment_stat(chat_id, stat_col)
    except Exception as e:
        if attribution_msg:
            try:
                await bot.delete_message(chat_id=chat_id, message_id=attribution_msg.message_id)
            except TelegramError:
                pass
        sorting_failure_reasons[(chat_id, item_type, unique_key)] = f"{type(e).__name__}: {e}"
        logger.exception("Failed sending %s in group %s", item_type, chat_id)
        try:
            increment_daily_failed(chat_id, 1)
        except Exception:
            pass
        return False

    return True


# ==================== BULK MEDIA SCHEDULER (GROUP ADMINS IN BHALU DM ONLY) ====================
def _get_selected_group_ids_for_user(user_id: int) -> list:
    with db_ctx() as conn:
        rows = conn.execute(""" SELECT s.chat_id FROM user_schedule_groups s WHERE s.user_id = ? AND ( EXISTS (SELECT 1 FROM groups g WHERE g.chat_id=s.chat_id AND g.is_active=1) OR EXISTS (SELECT 1 FROM channels c WHERE c.chat_id=s.chat_id AND c.is_active=1) ) ORDER BY s.chat_id """, (user_id,)).fetchall()
        return [r["chat_id"] for r in rows]


def _build_schedule_keyboard(user_id: int, eligible_groups: list[dict]) -> InlineKeyboardMarkup:
    selected = set(_get_selected_group_ids_for_user(user_id))
    rows = []
    for g in eligible_groups:
        cid = g["chat_id"]
        mark = "✅" if cid in selected else "⬜"
        title = (g["title"] or str(cid))[:25]
        prefix = "📢" if g.get("target_type") == "channel" else "👥"
        rows.append([InlineKeyboardButton(f"{mark} {prefix} {title}", callback_data=f"sched:toggle:{cid}")])

    rows.append([
        InlineKeyboardButton("☑️ Select All", callback_data="sched:all"),
        InlineKeyboardButton("🔲 Clear All", callback_data="sched:none"),
    ])
    return InlineKeyboardMarkup(rows)


async def cmd_schedule(update: Update, context: ContextTypes.DEFAULT_TYPE):
    chat = update.effective_chat
    user = update.effective_user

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
            "<code>/schedule</code> group/channel admins use kar sakte hain.\n"
            "BHALU ko group ya channel mein admin banayein; phir DM se destinations select karein.",
            parse_mode="HTML",
        )
        return

    eligible_ids = {g["chat_id"] for g in eligible_groups}
    with db_ctx() as conn:
        for cid in _get_selected_group_ids_for_user(user.id):
            if cid not in eligible_ids:
                conn.execute("DELETE FROM user_schedule_groups WHERE user_id = ? AND chat_id = ?", (user.id, cid))

    selected_count = len(_get_selected_group_ids_for_user(user.id))
    state_label = "▶️ Active (10 items immediately; partial set after 60 sec)"

    await update.message.reply_text(
        f"🗓️ <b>Media Scheduler Setup (DM)</b>\n\n"
        f"• <b>Engine Status:</b> {state_label}\n"
        f"• <b>Your Admin Destinations:</b> {len(eligible_groups)}\n"
        f"• <b>Selected Destinations:</b> {selected_count}\n\n"
        f"Neeche se ek ya multiple groups select karein. Selection ke baad isi DM mein photos/videos bhej dein. BHALU har item alag bhejega. 10 items poore hote hi set dispatch hoga; partial set pehle item ke 60 seconds baad dispatch hoga. Sets ke beech koi cooldown nahi hai:",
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
            f"Ab isi DM mein apni photos/videos bhejte jayein.\n"
            f"BHALU har item alag bhejega. 10 items poore hote hi dispatch; partial set pehle item ke 60 seconds baad. Koi post-set cooldown nahi.",
            parse_mode="HTML",
        )
        return

    try:
        await query.edit_message_reply_markup(reply_markup=_build_schedule_keyboard(user.id, eligible_groups))
    except TelegramError:
        pass


def _enqueue_dm_item( user_id: int, selected_ids: list[int], media_type: str, file_id: str = "", file_unique_id: str = "", caption: str = "", text_content: str = "", source_message_id: int = 0, ) -> tuple[int, int]:
    if not selected_ids:
        return 0, 0

    now_str = datetime.now(timezone.utc).strftime("%Y-%m-%d %H:%M:%S UTC")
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
            """ INSERT INTO schedule_items (batch_id, user_id, media_type, file_id, file_unique_id, caption, text_content, created_at, source_chat_id, source_message_id) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?) """,
            (batch_id, user_id, media_type, file_id, file_unique_id, caption, text_content, now_str, user_id, source_message_id),
        )
        item_id = cur.lastrowid

        for cid in selected_ids:
            conn.execute(
                """ INSERT OR IGNORE INTO schedule_deliveries (batch_id, item_id, user_id, chat_id, status, updated_at) VALUES (?, ?, ?, ?, 'pending', ?) """,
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
    await update.message.reply_text("▶️ <b>Aapka Scheduler Resumed!</b>\n10 items poore hote hi delivery hogi; partial set 60 seconds baad. Koi extra cooldown nahi.", parse_mode="HTML")


def _scheduler_status_text(user_id: int) -> str:
    """Compute unique-item and per-batch set counts from persisted delivery rows."""
    with db_ctx() as conn:
        batches = conn.execute(
            "SELECT batch_id, COUNT(*) AS item_count FROM schedule_items WHERE user_id=? GROUP BY batch_id",
            (user_id,),
        ).fetchall()
        item_rows = conn.execute("""SELECT i.batch_id, i.item_id, COUNT(d.delivery_id) AS delivery_count, SUM(CASE WHEN d.status='sent' THEN 1 ELSE 0 END) AS sent_count, SUM(CASE WHEN d.status='pending' THEN 1 ELSE 0 END) AS pending_count FROM schedule_items i LEFT JOIN schedule_deliveries d ON d.item_id=i.item_id WHERE i.user_id=? GROUP BY i.item_id, i.batch_id""", (user_id,)).fetchall()
        destination_count = conn.execute(
            "SELECT COUNT(DISTINCT chat_id) FROM schedule_deliveries WHERE user_id=?",
            (user_id,),
        ).fetchone()[0]

    total_sets = sum((int(r['item_count']) + 9) // 10 for r in batches)
    per_batch = {}
    delivered_items = 0
    pending_items = 0
    for r in item_rows:
        bid = r['batch_id']
        stats = per_batch.setdefault(bid, {'delivered': 0, 'pending': 0})
        deliveries = int(r['delivery_count'] or 0)
        sent = int(r['sent_count'] or 0)
        pending = int(r['pending_count'] or 0)
        if deliveries > 0 and sent == deliveries:
            stats['delivered'] += 1
            delivered_items += 1
        elif pending > 0:
            stats['pending'] += 1
            pending_items += 1

    delivered_sets = sum((v['delivered'] + 9) // 10 for v in per_batch.values())
    pending_sets = sum((v['pending'] + 9) // 10 for v in per_batch.values())
    paused = get_config(f"scheduler_paused_{user_id}", "0") == "1"
    running = not paused and not operations_stopped()
    return (
        "📊 <b>SCHEDULER STATUS</b>\n\n"
        f"📦 <b>Total Sets:</b> {total_sets}\n"
        f"✅ <b>Delivered Sets:</b> {delivered_sets}\n"
        f"⏳ <b>Pending Sets:</b> {pending_sets}\n\n"
        f"📤 <b>Delivered Items:</b> {delivered_items}\n"
        f"📥 <b>Pending Items:</b> {pending_items}\n\n"
        f"🎯 <b>Destinations:</b> {destination_count}\n"
        f"⚙️ <b>Scheduler:</b> {'Running' if running else 'Stopped'}"
    )


async def cmd_queue(update: Update, context: ContextTypes.DEFAULT_TYPE):
    if not await _check_dm_admin_access(update, context):
        return
    await update.effective_message.reply_text(
        _scheduler_status_text(update.effective_user.id), parse_mode="HTML"
    )


async def cmd_scheduled(update: Update, context: ContextTypes.DEFAULT_TYPE):
    if not await _check_dm_admin_access(update, context):
        return
    uid = update.effective_user.id

    with db_ctx() as conn:
        rows = conn.execute(""" SELECT d.delivery_id, d.batch_id, d.item_id, g.title, i.media_type FROM schedule_deliveries d LEFT JOIN groups g ON d.chat_id = g.chat_id LEFT JOIN channels c ON d.chat_id = c.chat_id LEFT JOIN schedule_items i ON d.item_id = i.item_id WHERE d.status = 'pending' AND d.user_id = ? ORDER BY d.item_id ASC, d.delivery_id ASC LIMIT 20 """, (uid,)).fetchall()

    if not rows:
        await update.message.reply_text("✅ Koi pending scheduled delivery nahi bachi hai.")
        return

    lines = ["🕒 <b>Next 20 Pending Deliveries (10 items immediately; partial set after 60 seconds):</b>\n"]
    for idx, r in enumerate(rows, start=1):
        lines.append(
            f"{idx}. Batch #{r['batch_id']} | Item #{r['item_id']} ({r['media_type']}) ➡️ <b>{esc(r['title'] or 'Destination')}</b>"
        )
    await update.message.reply_text("\n".join(lines), parse_mode="HTML")


async def cmd_schedule_status(update: Update, context: ContextTypes.DEFAULT_TYPE):
    if not await _check_dm_admin_access(update, context):
        return
    await update.effective_message.reply_text(
        _scheduler_status_text(update.effective_user.id), parse_mode="HTML"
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
        rows = conn.execute(""" SELECT d.delivery_id, d.batch_id, d.item_id, d.error_msg, g.title, i.media_type FROM schedule_deliveries d LEFT JOIN groups g ON d.chat_id = g.chat_id LEFT JOIN channels c ON d.chat_id = c.chat_id LEFT JOIN schedule_items i ON d.item_id = i.item_id WHERE d.status = 'skipped' AND d.user_id = ? ORDER BY d.delivery_id DESC LIMIT 25 """, (uid,)).fetchall()

    if not rows:
        await update.message.reply_text("✅ Koi skipped/failed delivery nahi hai!")
        return

    lines = [f"⚠️ <b>Skipped Deliveries (Latest {len(rows)}):</b>\n"]
    for r in rows:
        lines.append(
            f"• ID #{r['delivery_id']} | Batch #{r['batch_id']} ({r['media_type']}) ➡️ <b>{esc(r['title'] or 'Destination')}</b>\n"
            f" Reason: <code>{esc(r['error_msg'][:80])}</code>"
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

    if sender_uid and not is_owner(sender_uid):
        try:
            member = await app.bot.get_chat_member(chat_id, sender_uid)
            if member.status not in ("administrator", "creator"):
                return False, "Sender is no longer group admin"
        except TelegramError as e:
            return False, f"Admin check failed: {e}"

    mtype = delivery["media_type"]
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
                    sender_is_admin=True,
                    fallback_general=True,
                )
                return (True, "") if ok else (False, "Topic routing send failed")
            else:
                if mtype == "photo":
                    await app.bot.send_photo(chat_id=chat_id, photo=file_id)
                    increment_stat(chat_id, "stats_pics")
                else:
                    await app.bot.send_video(chat_id=chat_id, video=file_id)
                    stat_col = "stats_long" if mtype == "long_video" else "stats_videos"
                    increment_stat(chat_id, stat_col)
                return True, ""

        except RetryAfter as e:
            await asyncio.sleep(min(float(e.retry_after) + 1, MAX_RETRY_AFTER))
        except TelegramError as e:
            return False, str(e)


# Legacy single-item cooldown worker removed; the batch scheduler below is the sole scheduler worker.

# ==================== SAFE SQLITE BACKUP & VALIDATED RESTORE ====================
def _create_sqlite_snapshot() -> str:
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


async def owner_selected_chat_gate(update: Update, context: ContextTypes.DEFAULT_TYPE):
    """Owner typing in a selected chat is forwarded as a message, including /commands."""
    msg = update.effective_message
    user = update.effective_user
    if not msg or not user or not is_owner(user.id):
        return
    selected_id = get_selected_private_chat(user.id)
    if not selected_id:
        return
    try:
        copied = await context.bot.copy_message(chat_id=selected_id, from_chat_id=msg.chat_id, message_id=msg.message_id)
        now = datetime.now(timezone.utc).isoformat()
        with db_ctx() as conn:
            conn.execute(
                "INSERT INTO private_chat_messages(owner_message_id,user_message_id,user_id,user_chat_id,direction,created_at) VALUES(?,?,?,?,?,?)",
                (msg.message_id, copied.message_id, selected_id, selected_id, "outgoing", now),
            )
            conn.execute(
                "INSERT OR IGNORE INTO private_chat_map(owner_message_id,user_message_id,user_id,user_chat_id,created_at) VALUES(?,?,?,?,?)",
                (msg.message_id, copied.message_id, selected_id, selected_id, now),
            )
        record_private_thread(selected_id, selected_id, unread_delta=0)
    except TelegramError as e:
        logger.warning("Selected personal chat delivery failed for %s: %s", selected_id, e)
        await msg.reply_text("⚠️ Is person ko message deliver nahi hua. Ho sakta hai unhone Bhalu ko block kiya ho.")
    raise ApplicationHandlerStop


# ==================== NON-ADMIN COMMAND BLOCKER & PRIVATE DM HANDLER ====================
async def on_non_admin_group_command(update: Update, context: ContextTypes.DEFAULT_TYPE):
    msg = update.effective_message
    chat = update.effective_chat
    user = update.effective_user

    if not msg or not user or user.id == context.bot.id:
        return
    if chat.type not in ("group", "supergroup"):
        return

    if await is_user_admin(context, chat.id, user.id):
        return

    await safe_delete(msg)
    await issue_warning(update, context, chat.id, user, is_external_link=False)
    raise ApplicationHandlerStop


async def on_private_message(update: Update, context: ContextTypes.DEFAULT_TYPE):
    msg = update.effective_message
    user = update.effective_user
    if not msg or not user or user.is_bot:
        return

    # Active Profile Shield anonymous conversations are relayed in both directions.
    if await relay_shield_chat_message(update, context):
        return

    # Profile Shield setup: alias and avatar are supplied privately by the member.
    with db_ctx() as conn:
        shield_row = conn.execute("SELECT * FROM profile_shield WHERE user_id=?", (user.id,)).fetchone()
    shield = dict(shield_row) if shield_row else None
    if shield and shield.get("status") == "approved":
        if context.user_data.get("profile_alias_pending"):
            alias = (msg.text or "").strip()
            if not alias or len(alias) > 32 or any(ord(c) < 32 for c in alias):
                await msg.reply_text("⚠️ Alias 1–32 characters ka hona chahiye. Dobara bhejein.")
                return
            with db_ctx() as conn:
                conn.execute("UPDATE profile_shield SET alias=? WHERE user_id=?", (alias, user.id))
            context.user_data.pop("profile_alias_pending", None)
            await msg.reply_text(f"✅ Alias set: <b>{esc(alias)}</b>\nAb apni profile picture bhejein.", parse_mode="HTML")
            return
        if context.user_data.get("profile_photo_pending"):
            if not msg.photo:
                await msg.reply_text("⚠️ Profile picture ke liye photo bhejein.")
                return
            with db_ctx() as conn:
                conn.execute("UPDATE profile_shield SET photo_file_id=? WHERE user_id=?", (msg.photo[-1].file_id, user.id))
            context.user_data.pop("profile_photo_pending", None)
            await msg.reply_text("✅ Profile picture save ho gayi. Profile Shield active hai.")
            return

    owner_id = get_owner_id()

    # Owner replies to a message copied from a user: deliver the reply back via Bhalu.
    if is_owner(user.id) and msg.reply_to_message and owner_id:
        with db_ctx() as conn:
            mapping = conn.execute(
                "SELECT user_id, user_chat_id FROM private_chat_messages WHERE owner_message_id = ? AND direction='incoming'",
                (msg.reply_to_message.message_id,),
            ).fetchone()
        if not mapping:
            with db_ctx() as conn:
                mapping = conn.execute("SELECT user_id,user_chat_id FROM private_chat_map WHERE owner_message_id=?",(msg.reply_to_message.message_id,)).fetchone()
        if mapping:
            try:
                copied = await context.bot.copy_message(
                    chat_id=int(mapping["user_chat_id"]),
                    from_chat_id=msg.chat_id,
                    message_id=msg.message_id,
                )
                with db_ctx() as conn:
                    now = datetime.now(timezone.utc).isoformat()
                    conn.execute(
                        "INSERT OR IGNORE INTO private_chat_map(owner_message_id,user_message_id,user_id,user_chat_id,created_at) VALUES(?,?,?,?,?)",
                        (msg.message_id, copied.message_id, int(mapping["user_id"]), int(mapping["user_chat_id"]), now),
                    )
                    conn.execute(
                        "INSERT INTO private_chat_messages(owner_message_id,user_message_id,user_id,user_chat_id,direction,created_at) VALUES(?,?,?,?,?,?)",
                        (msg.message_id, copied.message_id, int(mapping["user_id"]), int(mapping["user_chat_id"]), "outgoing", now),
                    )
            except TelegramError as e:
                logger.warning("Private owner reply delivery failed: %s", e)
                await msg.reply_text("⚠️ User ko reply deliver nahi ho paya.")
            return

    # A user replies to a message previously delivered by Bhalu: relay it to owner.
    if not is_owner(user.id) and msg.reply_to_message and owner_id:
        with db_ctx() as conn:
            mapping = conn.execute(
                "SELECT user_id, user_chat_id FROM private_chat_messages WHERE user_message_id = ? AND user_chat_id = ? AND direction='outgoing'",
                (msg.reply_to_message.message_id, msg.chat_id),
            ).fetchone()
        if not mapping:
            with db_ctx() as conn:
                mapping = conn.execute("SELECT user_id,user_chat_id FROM private_chat_map WHERE user_message_id=?",(msg.reply_to_message.message_id,)).fetchone()
        if mapping and int(mapping["user_id"]) == user.id:
            try:
                copied = await context.bot.copy_message(
                    chat_id=owner_id,
                    from_chat_id=msg.chat_id,
                    message_id=msg.message_id,
                )
                with db_ctx() as conn:
                    now = datetime.now(timezone.utc).isoformat()
                    conn.execute(
                        "INSERT OR IGNORE INTO private_chat_map(owner_message_id,user_message_id,user_id,user_chat_id,created_at) VALUES(?,?,?,?,?)",
                        (copied.message_id, msg.message_id, user.id, msg.chat_id, now),
                    )
                    conn.execute(
                        "INSERT INTO private_chat_messages(owner_message_id,user_message_id,user_id,user_chat_id,direction,created_at) VALUES(?,?,?,?,?,?)",
                        (copied.message_id, msg.message_id, user.id, msg.chat_id, "incoming", now),
                    )
                record_private_thread(user.id, msg.chat_id, user.full_name, user.username, unread_delta=1)
            except TelegramError as e:
                logger.warning("Private user reply relay failed: %s", e)
                await msg.reply_text("⚠️ Aapka reply owner tak nahi pahunch paya. Dobara try karein.")
            return

    eligible_groups = await get_admin_groups_for_user(context.bot, user.id)

    # Non-admin users use Bhalu as a private relay to the configured owner.
    # copy_message removes the sender's forward attribution and keeps their account private.
    if not eligible_groups and not is_owner(user.id):
        if not owner_id:
            await msg.reply_text("⚠️ Bhalu ka owner abhi configure nahi hua hai.")
            return
        try:
            sender = (
                f"👤 <b>New private message</b>\n"
                f"Name: {esc(user.full_name)}\n"
                f"Username: @{esc(user.username or 'none')}\n"
                f"User ID: <code>{user.id}</code>"
            )
            await context.bot.send_message(chat_id=owner_id, text=sender, parse_mode="HTML")
            copied = await context.bot.copy_message(
                chat_id=owner_id,
                from_chat_id=msg.chat_id,
                message_id=msg.message_id,
            )
            now = datetime.now(timezone.utc).isoformat()
            with db_ctx() as conn:
                conn.execute(
                    "INSERT OR IGNORE INTO private_chat_map(owner_message_id,user_message_id,user_id,user_chat_id,created_at) VALUES(?,?,?,?,?)",
                    (copied.message_id, msg.message_id, user.id, msg.chat_id, now),
                )
                conn.execute(
                    "INSERT INTO private_chat_messages(owner_message_id,user_message_id,user_id,user_chat_id,direction,created_at) VALUES(?,?,?,?,?,?)",
                    (copied.message_id, msg.message_id, user.id, msg.chat_id, "incoming", now),
                )
            record_private_thread(user.id, msg.chat_id, user.full_name, user.username, unread_delta=1)
        except TelegramError as e:
            logger.warning("Private user message relay failed for %s: %s", user.id, e)
            await msg.reply_text("⚠️ Message owner tak nahi pahunch paya. Thodi der baad try karein.")
        return

    # Existing admin/owner DM scheduler and link-repost workflow remains unchanged.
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

    if msg.text and extract_all_links(msg, msg.text):
        delivered = 0
        for target_id in selected:
            try:
                await context.bot.copy_message(
                    chat_id=target_id,
                    from_chat_id=msg.chat_id,
                    message_id=msg.message_id,
                )
                delivered += 1
            except TelegramError as e:
                logger.warning("DM link repost failed for destination %s: %s", target_id, e)
        await msg.reply_text(
            f"🔗 Link BHALU ke through {delivered}/{len(selected)} selected group(s) mein share ho gaya."
            if delivered else "⚠️ Link kisi selected group mein share nahi ho paya. Bot permissions check karein."
        )
        return

    batch_id = 0
    count = 0

    if msg.photo:
        photo = msg.photo[-1]
        batch_id, count = _enqueue_dm_item(
            user_id=user.id, selected_ids=selected, media_type="photo",
            file_id=photo.file_id, file_unique_id=photo.file_unique_id,
            caption=msg.caption or "", source_message_id=msg.message_id,
        )
    elif msg.video:
        video = msg.video
        is_long = (video.duration or 0) > LONG_VIDEO_SECONDS
        mtype = "long_video" if is_long else "video"
        batch_id, count = _enqueue_dm_item(
            user_id=user.id, selected_ids=selected, media_type=mtype,
            file_id=video.file_id, file_unique_id=video.file_unique_id,
            caption=msg.caption or "", source_message_id=msg.message_id,
        )
    elif msg.text:
        batch_id, count = _enqueue_dm_item(
            user_id=user.id, selected_ids=selected, media_type="text",
            text_content=msg.text, source_message_id=msg.message_id,
        )
    else:
        return

    if batch_id and (count == 1 or count % 10 == 0):
        await msg.reply_text(
            f"✅ <b>Batch #{batch_id}:</b> {count} item(s) queued for <b>{len(selected)}</b> selected groups!",
            parse_mode="HTML",
        )



# ==================== WAREHOUSE COLLECTION / DELIVERY ====================
def _wh_state(owner_id):
    with db_ctx() as conn:
        row = conn.execute("SELECT * FROM warehouse_state WHERE owner_id=?", (owner_id,)).fetchone()
        return dict(row) if row else None

def _wh_update(owner_id, **fields):
    allowed = {"source_chat_id","cursor_id","end_id","mode","paused","destination_chat_id","batch_sent","break_until","status","skipped","collected","delivered"}
    fields = {k:v for k,v in fields.items() if k in allowed}
    if not fields: return
    with db_ctx() as conn:
        old = conn.execute("SELECT owner_id FROM warehouse_state WHERE owner_id=?", (owner_id,)).fetchone()
        if not old:
            conn.execute("INSERT INTO warehouse_state(owner_id) VALUES(?)", (owner_id,))
        cols = ", ".join(f"{k}=?" for k in fields)
        conn.execute(f"UPDATE warehouse_state SET {cols}, updated_at=? WHERE owner_id=?",
                     (*fields.values(), int(time.time()), owner_id))

def _wh_items(owner_id):
    with db_ctx() as conn:
        return [dict(r) for r in conn.execute(
            """SELECT * FROM warehouse_items
               WHERE owner_id=? AND delivered=0
               ORDER BY CASE WHEN size_bytes IS NULL OR size_bytes<=0 THEN 1 ELSE 0 END,
                        size_bytes ASC, source_msg_id ASC""",
            (owner_id,)).fetchall()]

async def cmd_store(update: Update, context: ContextTypes.DEFAULT_TYPE):
    msg, user, chat = update.effective_message, update.effective_user, update.effective_chat
    if not user or not is_owner(user.id): return
    if chat.type != "private":
        await msg.reply_text("⚠️ /store sirf Bhalu DM mein use karein.")
        return
    with db_ctx() as conn:
        ts = conn.execute("SELECT * FROM transfer_state WHERE user_id=?", (user.id,)).fetchone()
    if not ts or not ts["source_chat_id"] or not ts["start_msg_id"] or not ts["end_msg_id"]:
        await msg.reply_text("Pehle source group mein reply karke /setstart aur /setend set karein.")
        return
    start_id, end_id = int(ts["start_msg_id"]), int(ts["end_msg_id"])
    if start_id > end_id: start_id, end_id = end_id, start_id
    old = _wh_state(user.id)
    if old and old.get("mode") in ("collecting","delivering","collecting_delivering"):
        await msg.reply_text("⚠️ Warehouse ka ek process pehle se active hai. /storestatus dekhein.")
        return
    pending_count = len(_wh_items(user.id))
    if pending_count:
        await msg.reply_text(
            f"⚠️ Warehouse mein abhi {pending_count} undelivered media pade hain. Pehle /empty se deliver karein; naya /store purana data overwrite nahi karega."
        )
        return
    with db_ctx() as conn:
        conn.execute("DELETE FROM warehouse_items WHERE owner_id=?", (user.id,))
    _wh_update(user.id, source_chat_id=int(ts["source_chat_id"]), cursor_id=start_id,
               end_id=end_id, mode="collecting", paused=0, destination_chat_id=0,
               batch_sent=0, break_until=0, status="Collecting", skipped=0, collected=0, delivered=0)
    context.application.create_task(_wh_collect_worker(context.application, user.id))
    await msg.reply_text(f"📦 <b>Warehouse collection started</b>\nSource range: <code>{start_id}–{end_id}</code>\n/setend se end ID process ke dauran bhi badal sakte ho.", parse_mode="HTML")

async def cmd_empty(update: Update, context: ContextTypes.DEFAULT_TYPE):
    msg, user, chat = update.effective_message, update.effective_user, update.effective_chat
    if not user or not is_owner(user.id): return
    if chat.type != "private":
        await msg.reply_text("⚠️ /empty sirf Bhalu DM mein use karein.")
        return
    state = _wh_state(user.id)
    pending_items = _wh_items(user.id)
    if not state or (not pending_items and state.get("mode") != "collecting"):
        await msg.reply_text("Warehouse khaali hai. Pehle /store chalayein.")
        return
    if state.get("mode") in ("delivering","collecting_delivering"):
        await msg.reply_text("⚠️ Warehouse delivery pehle se chal rahi hai. /storestatus dekhein.")
        return
    with db_ctx() as conn:
        rows = conn.execute("SELECT chat_id,title FROM groups WHERE COALESCE(is_active,1)=1 ORDER BY title").fetchall()
    if not rows:
        await msg.reply_text("Koi registered destination group nahi mila. Bhalu ko group mein add karke /start karein.")
        return
    buttons = [[InlineKeyboardButton("👥 "+((r["title"] or str(r["chat_id"]))[:35]), callback_data=f"wh:dest:{r['chat_id']}")] for r in rows]
    await msg.reply_text("📤 <b>Warehouse destination chunein</b>", reply_markup=InlineKeyboardMarkup(buttons), parse_mode="HTML")

async def on_wh_destination(update: Update, context: ContextTypes.DEFAULT_TYPE):
    q = update.callback_query
    user = q.from_user
    if not is_owner(user.id) or q.message.chat.type != "private":
        await q.answer("Owner DM only.", show_alert=True); return
    try: dest = int(q.data.split(":")[2])
    except Exception:
        await q.answer("Invalid group.", show_alert=True); return
    state = _wh_state(user.id)
    if not state or (not _wh_items(user.id) and state.get("mode") != "collecting"):
        await q.answer("Warehouse khaali hai.", show_alert=True); return
    if state.get("mode") in ("delivering","collecting_delivering"):
        await q.answer("Delivery pehle se chal rahi hai.", show_alert=True); return
    try:
        member = await context.bot.get_chat_member(dest, context.bot.id)
        if member.status in ("left","kicked"):
            await q.answer("Bhalu is group mein nahi hai.", show_alert=True); return
        if member.status == "restricted" and not getattr(member, "can_send_messages", False):
            await q.answer("Bhalu ke paas group mein send permission nahi hai.", show_alert=True); return
        target = await context.bot.get_chat(dest)
    except TelegramError as e:
        await q.answer("Group access check failed. Bhalu ko group mein add karein.", show_alert=True); return
    next_mode = "collecting_delivering" if state.get("mode") == "collecting" else "delivering"
    _wh_update(user.id, mode=next_mode, paused=0, destination_chat_id=dest,
               batch_sent=0, break_until=0, status="Collecting + delivering" if next_mode == "collecting_delivering" else "Delivering")
    await q.edit_message_text(f"📤 Delivery started: <b>{esc(target.title or str(dest))}</b>\n60 media ke baad 10 minute break.", parse_mode="HTML")
    context.application.create_task(_wh_deliver_worker(context.application, user.id))

async def cmd_storepause(update: Update, context: ContextTypes.DEFAULT_TYPE):
    user=update.effective_user; msg=update.effective_message
    if not user or not is_owner(user.id) or update.effective_chat.type!="private": return
    st=_wh_state(user.id)
    if not st or st.get("mode") not in ("collecting","delivering"):
        await msg.reply_text("Koi warehouse process active nahi hai."); return
    _wh_update(user.id, paused=1, status="Paused")
    await msg.reply_text("⏸️ Warehouse paused. /storeresume se continue hoga.")

async def cmd_storeresume(update: Update, context: ContextTypes.DEFAULT_TYPE):
    user=update.effective_user; msg=update.effective_message
    if not user or not is_owner(user.id) or update.effective_chat.type!="private": return
    st=_wh_state(user.id)
    if not st or st.get("mode") not in ("collecting","delivering"):
        await msg.reply_text("Resume karne ke liye active warehouse job nahi hai."); return
    if not st.get("paused"):
        await msg.reply_text("Warehouse already running hai."); return
    _wh_update(user.id, paused=0, status=st["mode"].title())
    if st["mode"] in ("collecting","collecting_delivering"):
        context.application.create_task(_wh_collect_worker(context.application,user.id))
    if st["mode"] in ("delivering","collecting_delivering"):
        context.application.create_task(_wh_deliver_worker(context.application,user.id))
    await msg.reply_text("▶️ Warehouse resumed.")

async def cmd_storestatus(update: Update, context: ContextTypes.DEFAULT_TYPE):
    user=update.effective_user; msg=update.effective_message
    if not user or not is_owner(user.id) or update.effective_chat.type!="private": return
    st=_wh_state(user.id)
    if not st:
        _wh_update(user.id, mode="idle", status="Ready")
        st=_wh_state(user.id)
    pending=len(_wh_items(user.id))
    await msg.reply_text(
        f"📦 <b>Warehouse status</b>\nMode: <code>{esc(st.get('mode','idle'))}</code>\n"
        f"Collected: <b>{st.get('collected',0)}</b>\nDelivered: <b>{st.get('delivered',0)}</b>\n"
        f"Pending: <b>{pending}</b>\nSkipped: <b>{st.get('skipped',0)}</b>\n"
        f"Paused: <b>{'Yes' if st.get('paused') else 'No'}</b>", parse_mode="HTML")

def _wh_is_media(m):
    return bool(m.photo or m.video or m.document or m.animation or m.audio or m.voice or m.video_note or m.sticker)


def _wh_file_size(m):
    """Return Telegram-reported media size in bytes, or None if unavailable."""
    media = (
        getattr(m, "document", None) or getattr(m, "video", None)
        or getattr(m, "animation", None) or getattr(m, "audio", None)
        or getattr(m, "voice", None) or getattr(m, "video_note", None)
        or getattr(m, "sticker", None)
    )
    if media is not None:
        size = getattr(media, "file_size", None)
        return int(size) if size is not None else None
    photos = getattr(m, "photo", None)
    if photos:
        size = getattr(photos[-1], "file_size", None)
        return int(size) if size is not None else None
    return None


def _wh_missing_source_message(error):
    value = str(error).lower()
    return any(term in value for term in (
        "message to forward not found", "message_id_invalid",
        "message can't be forwarded", "message cannot be forwarded",
        "protected content", "message is not modified",
    ))


def _wh_source_access_error(error):
    value = str(error).lower()
    return any(term in value for term in (
        "chat not found", "bot was blocked", "kicked from",
        "not enough rights", "have no rights", "peer_id_invalid",
        "bot is not a member", "forbidden",
    ))


def _wh_missing_dm_item(error):
    value = str(error).lower()
    return any(term in value for term in (
        "message to copy not found", "message_id_invalid",
        "message to forward not found", "message can't be copied",
    ))


def _wh_destination_access_error(error):
    value = str(error).lower()
    return any(term in value for term in (
        "chat not found", "bot was blocked", "kicked from",
        "not enough rights", "have no rights", "forbidden",
        "can't send messages", "cannot send messages",
        "bot is not a member",
    ))


def _wh_retry_delay(attempt):
    """Bounded exponential backoff for transient warehouse failures."""
    return min(60, 5 * (2 ** min(max(int(attempt) - 1, 0), 4)))


async def _wh_retry_notice(app, owner_id, phase, attempt):
    if attempt == 5:
        try:
            await app.bot.send_message(
                owner_id,
                f"⚠️ Warehouse {phase} mein repeated temporary error aa raha hai. "
                "Transfer checkpoint par safe wait karke auto-retry karega; "
                "successful items dobara queue nahi honge."
            )
        except TelegramError:
            pass


async def _wh_collect_worker(app, owner_id):
    retry_attempt = 0
    while True:
        st=_wh_state(owner_id)
        if not st or st.get("mode") not in ("collecting","collecting_delivering"): return
        if st.get("paused"): return
        # Read live /setend and /setstart values so the ending boundary remains editable.
        with db_ctx() as conn:
            ts=conn.execute("SELECT * FROM transfer_state WHERE user_id=?",(owner_id,)).fetchone()
        if ts and ts["source_chat_id"]==st["source_chat_id"] and ts["end_msg_id"]:
            end_id=int(ts["end_msg_id"])
            if ts["start_msg_id"]: _wh_update(owner_id,end_id=max(int(ts["start_msg_id"]),end_id))
            st=_wh_state(owner_id)
        mid=int(st.get("cursor_id") or 0); end_id=int(st.get("end_id") or 0)
        if mid>end_id:
            latest = _wh_state(owner_id) or {}
            if latest.get("mode") == "collecting_delivering":
                _wh_update(owner_id,mode="delivering",status="Collection complete; delivery continuing")
            else:
                _wh_update(owner_id,mode="ready",status="Collection complete")
            try: await app.bot.send_message(owner_id,f"✅ Collection complete.\nCollected: {st.get('collected',0)} | Skipped: {st.get('skipped',0)}\nAb /empty chalayein.")
            except TelegramError: pass
            return
        try:
            copied=await app.bot.forward_message(chat_id=owner_id,from_chat_id=st["source_chat_id"],message_id=mid)
            if _wh_is_media(copied):
                with db_ctx() as conn:
                    conn.execute(
                        """INSERT OR IGNORE INTO warehouse_items
                           (owner_id,source_msg_id,dm_msg_id,delivered,size_bytes)
                           VALUES(?,?,?,0,?)""",
                        (owner_id, mid, copied.message_id, _wh_file_size(copied)),
                    )
                _wh_update(owner_id,collected=int(st.get("collected",0))+1,cursor_id=mid+1)
            else:
                try: await copied.delete()
                except TelegramError: pass
                _wh_update(owner_id,cursor_id=mid+1,skipped=int(st.get("skipped",0))+1)
        except RetryAfter as e:
            await asyncio.sleep(float(e.retry_after)+1); continue
        except TelegramError as e:
            if _wh_missing_source_message(e):
                _wh_update(owner_id,cursor_id=mid+1,skipped=int(st.get("skipped",0))+1)
                logger.info("Warehouse skipped unavailable source message owner=%s msg=%s: %s", owner_id, mid, e)
            elif _wh_source_access_error(e):
                _wh_update(owner_id,paused=1,status="Paused: source access required")
                try:
                    await app.bot.send_message(
                        owner_id,
                        f"⏸️ Warehouse collection pause kar di. Source group access/permissions issue hai.\nMessage ID: {mid}\nError: {esc(e)}\nAccess fix karke /storeresume chalayein."
                    )
                except TelegramError:
                    pass
                return
            else:
                retry_attempt += 1
                logger.warning("Warehouse collection retry owner=%s msg=%s attempt=%s: %s", owner_id, mid, retry_attempt, e)
                await _wh_retry_notice(app, owner_id, "collection", retry_attempt)
                await asyncio.sleep(_wh_retry_delay(retry_attempt))
                continue
        except Exception:
            retry_attempt += 1
            logger.exception("Unexpected warehouse collection error owner=%s msg=%s attempt=%s", owner_id, mid, retry_attempt)
            await _wh_retry_notice(app, owner_id, "collection", retry_attempt)
            await asyncio.sleep(_wh_retry_delay(retry_attempt))
            continue
        retry_attempt = 0
        await asyncio.sleep(0.05)

async def _wh_deliver_worker(app, owner_id):
    retry_attempt = 0
    while True:
        st=_wh_state(owner_id)
        if not st or st.get("mode") not in ("delivering","collecting_delivering"): return
        if st.get("paused"): return
        break_until=int(st.get("break_until") or 0)
        if break_until > int(time.time()):
            await asyncio.sleep(min(5, break_until-int(time.time())))
            continue
        if break_until:
            _wh_update(owner_id, break_until=0, status="Delivering")
            st=_wh_state(owner_id)
        pending=_wh_items(owner_id)
        if not pending:
            if st.get("mode") == "collecting_delivering":
                await asyncio.sleep(1)
                continue
            _wh_update(owner_id,mode="complete",status="Delivery complete")
            try: await app.bot.send_message(owner_id,"✅ Warehouse delivery complete. Saare successfully delivered DM copies delete kar diye gaye.")
            except TelegramError: pass
            return
        if int(st.get("batch_sent") or 0)>=60:
            _wh_update(owner_id,batch_sent=0,break_until=int(time.time())+600,status="10-minute break")
            try: await app.bot.send_message(owner_id,"⏸️ 60 media delivered. 10-minute break shuru.")
            except TelegramError: pass
            continue
        item=pending[0]
        try:
            sent=await app.bot.copy_message(chat_id=st["destination_chat_id"],from_chat_id=owner_id,message_id=item["dm_msg_id"])
            try: await app.bot.delete_message(chat_id=owner_id,message_id=item["dm_msg_id"])
            except TelegramError: logger.warning("Warehouse DM cleanup failed: %s",item["dm_msg_id"])
            with db_ctx() as conn:
                conn.execute("UPDATE warehouse_items SET delivered=1 WHERE owner_id=? AND source_msg_id=?",(owner_id,item["source_msg_id"]))
            _wh_update(owner_id,delivered=int(st.get("delivered",0))+1,batch_sent=int(st.get("batch_sent",0))+1)
        except RetryAfter as e:
            await asyncio.sleep(float(e.retry_after)+1); continue
        except TelegramError as e:
            if _wh_missing_dm_item(e):
                with db_ctx() as conn:
                    conn.execute(
                        "UPDATE warehouse_items SET delivered=2 WHERE owner_id=? AND source_msg_id=?",
                        (owner_id, item["source_msg_id"]),
                    )
                _wh_update(owner_id, skipped=int(st.get("skipped", 0)) + 1)
                logger.warning("Warehouse skipped missing DM copy owner=%s source=%s: %s", owner_id, item["source_msg_id"], e)
                try:
                    await app.bot.send_message(owner_id, f"⚠️ Warehouse ka ek DM item nahi mila, isliye skip kiya. Source message: {item['source_msg_id']}")
                except TelegramError:
                    pass
            elif _wh_destination_access_error(e):
                _wh_update(owner_id, paused=1, status="Paused: destination access required")
                logger.error("Warehouse delivery paused; destination access issue owner=%s dest=%s: %s", owner_id, st.get("destination_chat_id"), e)
                try:
                    await app.bot.send_message(
                        owner_id,
                        f"⏸️ Warehouse delivery pause kar di. Destination group mein Bhalu ki send permission check karein.\nError: {esc(e)}\nPermission fix karke /storeresume chalayein."
                    )
                except TelegramError:
                    pass
                return
            else:
                retry_attempt += 1
                logger.warning("Warehouse delivery retry owner=%s source=%s attempt=%s: %s", owner_id, item["source_msg_id"], retry_attempt, e)
                await _wh_retry_notice(app, owner_id, "delivery", retry_attempt)
                await asyncio.sleep(_wh_retry_delay(retry_attempt))
                continue
        except Exception:
            retry_attempt += 1
            logger.exception("Unexpected warehouse delivery error owner=%s source=%s attempt=%s", owner_id, item["source_msg_id"], retry_attempt)
            await _wh_retry_notice(app, owner_id, "delivery", retry_attempt)
            await asyncio.sleep(_wh_retry_delay(retry_attempt))
            continue
        retry_attempt = 0
        await asyncio.sleep(0.08)

async def _wh_restore(app):
    with db_ctx() as conn:
        rows=[dict(r) for r in conn.execute("SELECT owner_id,mode FROM warehouse_state WHERE mode IN ('collecting','delivering','collecting_delivering')").fetchall()]
    for row in rows:
        if row["mode"] in ("collecting","collecting_delivering"):
            app.create_task(_wh_collect_worker(app,row["owner_id"]))
        if row["mode"] in ("delivering","collecting_delivering"):
            app.create_task(_wh_deliver_worker(app,row["owner_id"]))


# ==================== MAIN GROUP MESSAGE HANDLER ====================
# ==================== START, STOP & RESTART RECOVERY ====================
async def on_bot_startup(app: Application):
    with db_ctx() as conn:
        jobs = [dict(r) for r in conn.execute("SELECT * FROM active_transfer_jobs WHERE running = 1").fetchall()]
        if operations_stopped():
            conn.execute("DELETE FROM active_transfer_jobs")
            jobs = []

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
                "owner_id": get_owner_id(),
                "target_title": grp.get("title") or str(target_id),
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
                    delete_source=bool(job.get("delete_source", 0)),
                )
            )

    # Restore persisted warehouse jobs after Render restarts.
    if not operations_stopped():
        logger.info("Restoring persisted warehouse jobs.")
        await _wh_restore(app)

    owner_id = get_owner_id()
    if owner_id:
        try:
            await app.bot.send_message(
                chat_id=owner_id,
                text=("🟢 <b>Bhalu Bot Online!</b>\nEmergency Kill Switch active hai; operations paused hain."
                      if operations_stopped() else
                      "🟢 <b>Bhalu Bot Online!</b>\nServer start ho gaya hai aur pending queues/tasks restore kar diye gaye hain."),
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


# ==================== USER-APPROVED BEHAVIOUR OVERRIDES ====================
# Keep this single-file deployment based on the user's working Bhalu.py.

SCAM_REGEX = re.compile(
    r"(free\s*(gift|money|crypto)|double\s*your\s*(money|investment)|"
    r"guaranteed\s*(profit|return)|send\s*(otp|password|upi\s*pin)|"
    r"claim\s*(prize|reward)|urgent\s*payment|account\s*(blocked|suspended))",
    re.IGNORECASE,
)

async def issue_warning(update, context, chat_id, user, is_external_link=False):
    """Shared link/spam/flood strikes: warning, final warning, then ban."""
    with db_ctx() as conn:
        row = conn.execute(
            "SELECT count FROM warnings WHERE chat_id=? AND user_id=?",
            (chat_id, user.id),
        ).fetchone()
        count = (int(row["count"]) if row else 0) + 1
        conn.execute(
            "INSERT INTO warnings(chat_id,user_id,count) VALUES(?,?,?) "
            "ON CONFLICT(chat_id,user_id) DO UPDATE SET count=excluded.count",
            (chat_id, user.id, count),
        )
    mention = user.mention_html()
    msg = update.effective_message
    thread_id = getattr(msg, "message_thread_id", None) if msg else None
    silent = get_config(f"silent_{chat_id}", "0") == "1"
    if count == 1:
        text = f"⚠️ {mention} link/spam/flood allowed nahi hai. BHALU ki nazar hai! 🐻"
    elif count == 2:
        text = f"🚨 {mention} aakhri warning. Agli violation par ban hoga!"
    else:
        text = f"⛔ {mention} ko 3 combined strikes ke baad group se ban kiya gaya."
    try:
        if not silent:
            await context.bot.send_message(
                chat_id=chat_id, message_thread_id=thread_id,
                text=text, parse_mode="HTML",
            )
        if count >= 3:
            await context.bot.ban_chat_member(
                chat_id=chat_id, user_id=user.id, revoke_messages=False
            )
    except TelegramError as e:
        logger.warning("Warning/ban action failed in %s for %s: %s", chat_id, user.id, e)


async def on_non_admin_group_command(update, context):
    """Delete non-admin slash commands; 3 violations trigger a 24-hour mute."""
    msg, chat, user = update.effective_message, update.effective_chat, update.effective_user
    if not msg or not user or chat.type not in ("group", "supergroup"):
        return
    if user.id == context.bot.id or is_owner(user.id) or await is_user_admin(context, chat.id, user.id):
        return
    await safe_delete(msg)
    with db_ctx() as conn:
        row = conn.execute(
            "SELECT count FROM command_warnings WHERE chat_id=? AND user_id=?",
            (chat.id, user.id),
        ).fetchone()
        count = (int(row["count"]) if row else 0) + 1
        conn.execute(
            "INSERT INTO command_warnings(chat_id,user_id,count) VALUES(?,?,?) "
            "ON CONFLICT(chat_id,user_id) DO UPDATE SET count=excluded.count",
            (chat.id, user.id, count),
        )
    try:
        if count >= 3:
            until = datetime.now(timezone.utc) + timedelta(hours=24)
            await context.bot.restrict_chat_member(
                chat_id=chat.id, user_id=user.id,
                permissions=ChatPermissions(can_send_messages=False),
                until_date=until,
            )
            await context.bot.send_message(
                chat_id=chat.id, message_thread_id=msg.message_thread_id,
                text=f"🔇 {user.mention_html()} ne 3 baar unauthorized command use ki. 24 hours ke liye mute.",
                parse_mode="HTML",
            )
            with db_ctx() as conn:
                conn.execute(
                    "UPDATE command_warnings SET count=0 WHERE chat_id=? AND user_id=?",
                    (chat.id, user.id),
                )
        else:
            await context.bot.send_message(
                chat_id=chat.id, message_thread_id=msg.message_thread_id,
                text=f"⚠️ {user.mention_html()} ye command sirf admins ke liye hai. Warning {count}/3.",
                parse_mode="HTML",
            )
    except TelegramError as e:
        logger.warning("Unauthorized command moderation failed in %s: %s", chat.id, e)
    raise ApplicationHandlerStop


async def delete_command_after_reply(update, context):
    """Delete slash-command messages after their handler has produced its reply."""
    msg = update.effective_message
    if msg and msg.text and msg.text.lstrip().startswith('/'):
        await safe_delete(msg)


async def on_chat_join_request(update, context):
    req = update.chat_join_request
    if not req:
        return
    if req.chat.type == 'channel':
        try:
            await context.bot.approve_chat_join_request(chat_id=req.chat.id, user_id=req.from_user.id)
            logger.info('Channel join request auto-approved: %s / %s', req.chat.id, req.from_user.id)
        except TelegramError as e:
            logger.warning('Channel join request auto-approval failed: %s', e)
        return
    ensure_group(req.chat.id, req.chat.title or 'Unnamed')
    # Bot accounts deliberately remain pending in groups; human requests are auto-approved.
    if req.from_user.is_bot:
        with db_ctx() as conn:
            conn.execute(
                'INSERT OR REPLACE INTO join_requests(chat_id,user_id,created_at) VALUES(?,?,?)',
                (req.chat.id, req.from_user.id, datetime.now(timezone.utc).isoformat()),
            )
        return
    try:
        await context.bot.approve_chat_join_request(chat_id=req.chat.id, user_id=req.from_user.id)
    except TelegramError as e:
        logger.warning(f'Human join request auto-approval failed: {e}')


async def on_chat_member_update(update, context):
    """Welcome/exit messages expire in 2 minutes; bot members are banned."""
    result = update.chat_member
    if not result or result.chat.type not in ('group', 'supergroup'):
        return
    chat = result.chat
    member = result.new_chat_member.user
    old_st, new_st = result.old_chat_member.status, result.new_chat_member.status
    was_member = old_st in ('member', 'administrator', 'creator') or (old_st == 'restricted' and getattr(result.old_chat_member, 'is_member', False))
    is_member = new_st in ('member', 'administrator', 'creator') or (new_st == 'restricted' and getattr(result.new_chat_member, 'is_member', False))
    ensure_group(chat.id, chat.title or 'Unnamed')
    grp = get_group(chat.id) or {}
    if not was_member and is_member and member.is_bot and member.id != context.bot.id:
        try:
            await context.bot.ban_chat_member(chat_id=chat.id, user_id=member.id)
            await context.bot.send_message(
                chat_id=chat.id,
                text='🤖 Bot has been banned! Bots should keep at least a sun\'s distance from this group. ☀️😂',
            )
        except TelegramError as e:
            logger.warning(f'Anti-bot ban failed: {e}')
        return
    if member.is_bot:
        return
    mention = member.mention_html()
    group_name = esc(chat.title or 'Group')
    if not was_member and is_member:
        custom_raw = (grp.get('welcome_text') or '').strip()
        custom = random.choice([x.strip() for x in custom_raw.split('||') if x.strip()]) if custom_raw else ''
        if custom:
            txt = esc(custom).replace('{user}', mention).replace('{name}', mention).replace('{group}', group_name)
        else:
            txt = random.choice(WELCOME_MESSAGES).format(user=mention, group=f'<b>{group_name}</b>')
        try:
            sent = await context.bot.send_message(chat_id=chat.id, text=txt, parse_mode='HTML')
            asyncio.create_task(auto_delete_later(context.bot, chat.id, sent.message_id, 120))
        except TelegramError as e:
            logger.warning(f'Welcome send failed: {e}')
    elif was_member and not is_member and new_st in ('left', 'kicked'):
        custom_raw = (grp.get('exit_text') or '').strip()
        custom = random.choice([x.strip() for x in custom_raw.split('||') if x.strip()]) if custom_raw else ''
        if custom:
            txt = esc(custom).replace('{user}', mention).replace('{name}', mention).replace('{group}', group_name)
        else:
            txt = random.choice([
                f'👋 {mention} group se nikal gaye. Phir milenge!',
                f'🚪 {mention} ne group chhod diya. Take care!',
                f'🐻 {mention} ka exit ho gaya. Bye!',
            ])
        try:
            sent = await context.bot.send_message(chat_id=chat.id, text=txt, parse_mode='HTML')
            asyncio.create_task(auto_delete_later(context.bot, chat.id, sent.message_id, 120))
        except TelegramError as e:
            logger.warning(f'Exit message failed: {e}')


async def cmd_del(update, context):
    msg = update.effective_message
    chat = update.effective_chat
    if not msg or not msg.reply_to_message or not await is_user_admin(context, chat.id, update.effective_user.id):
        return
    await safe_delete(msg.reply_to_message)
    await safe_delete(msg)


async def cmd_pin(update, context):
    msg, chat = update.effective_message, update.effective_chat
    if not msg or not msg.reply_to_message:
        return
    if not await is_user_admin(context, chat.id, update.effective_user.id):
        return
    try:
        await context.bot.pin_chat_message(chat_id=chat.id, message_id=msg.reply_to_message.message_id, disable_notification=True)
        await safe_delete(msg)
    except TelegramError as e:
        await msg.reply_text(f'Pin nahi ho paya: {esc(e)}', parse_mode='HTML')


async def cmd_unpin(update, context):
    msg, chat = update.effective_message, update.effective_chat
    if not await is_user_admin(context, chat.id, update.effective_user.id) or not msg.reply_to_message:
        return
    try:
        await context.bot.unpin_chat_message(chat_id=chat.id, message_id=msg.reply_to_message.message_id)
        await safe_delete(msg)
    except TelegramError as e:
        await msg.reply_text(f'Unpin nahi ho paya: {esc(e)}', parse_mode='HTML')


async def cmd_warn(update, context):
    msg, chat, user = update.effective_message, update.effective_chat, update.effective_user
    if not await is_user_admin(context, chat.id, user.id) or not msg.reply_to_message or not msg.reply_to_message.from_user:
        return
    target = msg.reply_to_message.from_user
    if target.is_bot or await is_user_admin(context, chat.id, target.id):
        await safe_delete(msg)
        return
    await issue_warning(update, context, chat.id, target)
    await safe_delete(msg)


async def cmd_ban(update, context):
    msg, chat, user = update.effective_message, update.effective_chat, update.effective_user
    if not await is_user_admin(context, chat.id, user.id) or not msg.reply_to_message or not msg.reply_to_message.from_user:
        return
    target = msg.reply_to_message.from_user
    if target.id == user.id or target.id == context.bot.id:
        return
    try:
        await context.bot.ban_chat_member(chat_id=chat.id, user_id=target.id)
        await safe_delete(msg)
    except TelegramError as e:
        await msg.reply_text(f'Ban nahi ho paya: {esc(e)}', parse_mode='HTML')


async def cmd_unban(update, context):
    msg, chat, user = update.effective_message, update.effective_chat, update.effective_user
    if not await is_user_admin(context, chat.id, user.id) or not context.args:
        return
    try:
        await context.bot.unban_chat_member(chat_id=chat.id, user_id=int(context.args[0]), only_if_banned=True)
        await safe_delete(msg)
    except (ValueError, TelegramError) as e:
        await msg.reply_text(f'Unban nahi ho paya: {esc(e)}', parse_mode='HTML')



async def cmd_removeall(update, context):
    msg, chat, user = update.effective_message, update.effective_chat, update.effective_user
    if chat.type not in ("group", "supergroup") or not await is_user_admin(context, chat.id, user.id):
        return
    await safe_delete(msg)
    with db_ctx() as conn:
        rows = conn.execute("SELECT user_id,display_name,username FROM known_group_members WHERE chat_id=?", (chat.id,)).fetchall()
    kicked = skipped = 0
    for row in rows:
        uid = int(row["user_id"])
        if uid in (user.id, context.bot.id):
            skipped += 1
            continue
        try:
            member = await context.bot.get_chat_member(chat.id, uid)
            if member.status in ("left", "kicked"):
                continue
            if member.status in ("administrator", "creator"):
                skipped += 1
                continue
            await context.bot.ban_chat_member(chat_id=chat.id, user_id=uid)
            await context.bot.unban_chat_member(chat_id=chat.id, user_id=uid, only_if_banned=True)
            with db_ctx() as conn:
                conn.execute(
                    """INSERT INTO removed_group_members(chat_id,user_id,display_name,username,removed_at)
                       VALUES(?,?,?,?,?) ON CONFLICT(chat_id,user_id) DO UPDATE SET
                       display_name=excluded.display_name, username=excluded.username, removed_at=excluded.removed_at""",
                    (chat.id, uid, row["display_name"] or "", row["username"] or "", datetime.now(timezone.utc).isoformat()),
                )
            kicked += 1
        except TelegramError as e:
            skipped += 1
            logger.warning("REMOVE ALL failed chat=%s user=%s: %s", chat.id, uid, e)
    await context.bot.send_message(
        chat_id=chat.id,
        text=(f"🧹 <b>Remove All finished</b>\\n✅ Removed: <b>{kicked}</b>\\n⏭️ Skipped/failed: <b>{skipped}</b>\\n📋 Known users checked: <b>{len(rows)}</b>\\n\\n"
              f"Note: Bhalu can only remove users it has previously seen. Admins are protected.\\nUse /removedlist to view removed users."),
        parse_mode="HTML",
    )


async def cmd_removedlist(update, context):
    msg, chat, user = update.effective_message, update.effective_chat, update.effective_user
    if chat.type not in ("group", "supergroup") or not await is_user_admin(context, chat.id, user.id):
        return
    await safe_delete(msg)
    with db_ctx() as conn:
        rows = conn.execute("SELECT user_id,display_name,username FROM removed_group_members WHERE chat_id=? ORDER BY removed_at DESC LIMIT 100", (chat.id,)).fetchall()
    if not rows:
        await context.bot.send_message(chat.id, "📋 Is group ki removed-member list abhi khaali hai.")
        return
    lines = ["📋 <b>Removed Members (latest 100)</b>"]
    for row in rows:
        label = esc(row["display_name"] or "Unknown")
        handle = f" @{esc(row['username'])}" if row["username"] else ""
        lines.append(f"• {label}{handle} | <code>{row['user_id']}</code>")
    await context.bot.send_message(chat.id, "\\n".join(lines), parse_mode="HTML")


async def cmd_removetext(update, context):
    msg, chat, user = update.effective_message, update.effective_chat, update.effective_user
    if chat.type not in ("group", "supergroup") or not await is_user_admin(context, chat.id, user.id):
        return
    topic_id = int(msg.message_thread_id or 0)
    await safe_delete(msg)
    with db_ctx() as conn:
        rows = conn.execute("SELECT message_id FROM tracked_text_messages WHERE chat_id=? AND topic_id=? ORDER BY message_id", (chat.id, topic_id)).fetchall()
    deleted = 0
    for row in rows:
        try:
            await context.bot.delete_message(chat_id=chat.id, message_id=int(row["message_id"]))
            deleted += 1
        except TelegramError:
            pass
    with db_ctx() as conn:
        conn.execute("DELETE FROM tracked_text_messages WHERE chat_id=? AND topic_id=?", (chat.id, topic_id))
    await context.bot.send_message(
        chat_id=chat.id, message_thread_id=topic_id if topic_id else None,
        text=(f"🧹 Is topic mein track kiye gaye <b>{deleted}</b> text messages delete hue.\\n"
              f"Purane/untracked messages Telegram API se scan nahi ho sakte."),
        parse_mode="HTML",
    )


async def cmd_silent(update, context):
    msg, chat, user = update.effective_message, update.effective_chat, update.effective_user
    if chat.type not in ('group', 'supergroup') or not await is_user_admin(context, chat.id, user.id):
        return
    current = get_config(f'silent_{chat.id}', '0') == '1'
    set_config(f'silent_{chat.id}', '0' if current else '1')
    await msg.reply_text('🔕 Silent Mode OFF' if current else '🔕 Silent Mode ON')


async def cmd_dashboard(update, context):
    msg = update.effective_message
    if not msg:
        return
    await msg.reply_text(
        '🐻 <b>BHALU Dashboard</b>\n\n'
        '🧩 Setup: /start, /setpics, /setvideos, /setlongvideos\n'
        '🛡️ Moderation: /warn, /ban, /unban, /silent\n'
        '📦 Transfer: /setstart, /setend, /transfer, /selftransfer\n'
        '📊 Status: /tstatus or /transferstatus | 🛑 Stop: /stoptransfer\n'
        '🚨 Emergency: /emergencykill /emergencyresume\n'
        '📨 Scheduler: /schedule\n'
        '📊 Counts: /setcount\n'
        '📌 Messages: reply + /pin, /unpin, /del\n'
        '⚙️ Help: /help', parse_mode='HTML')


# Count daily activity for the 03:00 IST owner report.
_base_increment_stat = increment_stat
def increment_stat(chat_id: int, stat_col: str):
    _base_increment_stat(chat_id, stat_col)
    if stat_col not in {'stats_pics', 'stats_videos', 'stats_long'}:
        return
    day = datetime.now(timezone(timedelta(hours=5, minutes=30))).strftime('%Y-%m-%d')
    with db_ctx() as conn:
        conn.execute("""CREATE TABLE IF NOT EXISTS daily_media_stats ( chat_id INTEGER, day TEXT, pics INTEGER DEFAULT 0, videos INTEGER DEFAULT 0, long_videos INTEGER DEFAULT 0, PRIMARY KEY(chat_id, day))""")
        col = {'stats_pics':'pics', 'stats_videos':'videos', 'stats_long':'long_videos'}[stat_col]
        conn.execute(f'INSERT OR IGNORE INTO daily_media_stats(chat_id,day) VALUES(?,?)', (chat_id, day))
        conn.execute(f'UPDATE daily_media_stats SET {col}={col}+1 WHERE chat_id=? AND day=?', (chat_id, day))


async def auto_stats_background_loop(app):
    """Send owner one daily report at 03:00 Asia/Kolkata."""
    ist = timezone(timedelta(hours=5, minutes=30))
    while True:
        if operations_stopped():
            await asyncio.sleep(5)
            continue
        with db_ctx() as conn:
            conn.execute("""CREATE TABLE IF NOT EXISTS daily_media_stats ( chat_id INTEGER, day TEXT, pics INTEGER DEFAULT 0, videos INTEGER DEFAULT 0, long_videos INTEGER DEFAULT 0, failed INTEGER DEFAULT 0, PRIMARY KEY(chat_id, day))""")
            cols = {r[1] for r in conn.execute('PRAGMA table_info(daily_media_stats)').fetchall()}
            if 'failed' not in cols:
                conn.execute('ALTER TABLE daily_media_stats ADD COLUMN failed INTEGER DEFAULT 0')
        now = datetime.now(ist)
        target = now.replace(hour=3, minute=0, second=0, microsecond=0)
        if target <= now:
            target += timedelta(days=1)
        await asyncio.sleep(max(1, (target-now).total_seconds()))
        owner = get_owner_id()
        if not owner:
            continue
        day = (datetime.now(ist) - timedelta(days=1)).strftime('%Y-%m-%d')
        with db_ctx() as conn:
            groups = [dict(r) for r in conn.execute('SELECT * FROM groups WHERE is_active=1 ORDER BY title').fetchall()]
        for grp in groups:
            if operations_stopped():
                break
            with db_ctx() as conn:
                row = conn.execute('SELECT * FROM daily_media_stats WHERE chat_id=? AND day=?', (grp['chat_id'], day)).fetchone()
            pics = int(row['pics'] or 0) if row else 0
            vids = int(row['videos'] or 0) if row else 0
            longs = int(row['long_videos'] or 0) if row else 0
            failed = int(row['failed'] or 0) if row else 0
            total = int(grp.get('stats_pics') or 0)+int(grp.get('stats_videos') or 0)+int(grp.get('stats_long') or 0)
            try:
                await app.bot.send_message(owner,
                    f"📊 <b>Daily Group Report — {esc(grp.get('title'))}</b>\n"
                    f"Aaj ({day}): Pics {pics} | Videos {vids} | Long Videos {longs}\n"
                    f"Failed/Skipped: {failed}\n"
                    f"Total: Pics {grp.get('stats_pics',0)} | Videos {grp.get('stats_videos',0)} | Long Videos {grp.get('stats_long',0)}\n"
                    f"Grand Total: {total}", parse_mode='HTML')
            except TelegramError as e:
                logger.warning(f'Daily report DM failed: {e}')


async def _send_scheduled_album(app, batch_rows, chat_id):
    """Deliver each queued item separately and persist each confirmed send immediately."""
    if operations_stopped():
        return
    grp = get_group(chat_id) or {}
    with db_ctx() as conn:
        channel_row = conn.execute(
            "SELECT 1 FROM channels WHERE chat_id=? AND is_active=1", (chat_id,)
        ).fetchone()
    is_channel = bool(channel_row)

    for raw in batch_rows:
        if operations_stopped():
            return
        r = dict(raw)
        with db_ctx() as conn:
            state = conn.execute(
                "SELECT status FROM schedule_deliveries WHERE item_id=? AND chat_id=?",
                (r['item_id'], chat_id),
            ).fetchone()
        if not state or state['status'] != 'pending':
            continue

        key = r.get('file_unique_id') or f"schedule_{r['item_id']}"
        if r['media_type'] in ('photo', 'video', 'long_video') and r.get('file_unique_id'):
            with db_ctx() as conn:
                exists = conn.execute(
                    'SELECT 1 FROM media_items WHERE chat_id=? AND unique_key=? LIMIT 1',
                    (chat_id, r['file_unique_id']),
                ).fetchone()
            if exists:
                with db_ctx() as conn:
                    conn.execute(
                        "UPDATE schedule_deliveries SET status='skipped', error_msg='Duplicate media', updated_at=? WHERE item_id=? AND chat_id=? AND status='pending'",
                        (datetime.now(timezone.utc).isoformat(), r['item_id'], chat_id),
                    )
                continue

        typ = r.get('media_type')
        caption = (r.get('caption') or '').strip() or None
        kwargs = {'chat_id': chat_id}
        if not is_channel:
            topic_col = (
                'pics_topic' if typ == 'photo' else
                ('long_videos_topic' if typ == 'long_video' else 'videos_topic')
            )
            thread_id = grp.get(topic_col)
            if thread_id:
                kwargs['message_thread_id'] = thread_id

        try:
            if typ == 'text':
                await app.bot.send_message(text=r.get('text_content') or '', **kwargs)
            elif typ == 'photo':
                await app.bot.send_photo(photo=r['file_id'], caption=caption, **kwargs)
            elif typ in ('video', 'long_video'):
                await app.bot.send_video(video=r['file_id'], caption=caption, **kwargs)
            else:
                raise ValueError(f"Unsupported scheduled media type: {typ}")

            # Only mark sent after Telegram returns a successful Message result.
            now_s = datetime.now(timezone.utc).isoformat()
            with db_ctx() as conn:
                conn.execute(
                    "UPDATE schedule_deliveries SET status='sent', error_msg='', updated_at=? WHERE item_id=? AND chat_id=? AND status='pending'",
                    (now_s, r['item_id'], chat_id),
                )
                if typ in ('photo', 'video', 'long_video'):
                    conn.execute(
                        'INSERT OR IGNORE INTO media_items(chat_id,item_type,unique_key,topic_id,posted_msg_id,is_admin) VALUES(?,?,?,?,?,1)',
                        (chat_id, typ, key, kwargs.get('message_thread_id', 0), 0),
                    )
            if typ == 'photo':
                increment_stat(chat_id, 'stats_pics')
            elif typ == 'video':
                increment_stat(chat_id, 'stats_videos')
            elif typ == 'long_video':
                increment_stat(chat_id, 'stats_long')

        except RetryAfter as e:
            # Telegram explicitly rejected this attempt due to rate limiting; retry safely.
            await asyncio.sleep(min(float(e.retry_after) + 1, MAX_RETRY_AFTER))
            try:
                if typ == 'text':
                    await app.bot.send_message(text=r.get('text_content') or '', **kwargs)
                elif typ == 'photo':
                    await app.bot.send_photo(photo=r['file_id'], caption=caption, **kwargs)
                else:
                    await app.bot.send_video(video=r['file_id'], caption=caption, **kwargs)
                now_s = datetime.now(timezone.utc).isoformat()
                with db_ctx() as conn:
                    conn.execute(
                        "UPDATE schedule_deliveries SET status='sent', error_msg='', updated_at=? WHERE item_id=? AND chat_id=? AND status='pending'",
                        (now_s, r['item_id'], chat_id),
                    )
                    if typ in ('photo', 'video', 'long_video'):
                        conn.execute(
                            'INSERT OR IGNORE INTO media_items(chat_id,item_type,unique_key,topic_id,posted_msg_id,is_admin) VALUES(?,?,?,?,?,1)',
                            (chat_id, typ, key, kwargs.get('message_thread_id', 0), 0),
                        )
                if typ == 'photo': increment_stat(chat_id, 'stats_pics')
                elif typ == 'video': increment_stat(chat_id, 'stats_videos')
                elif typ == 'long_video': increment_stat(chat_id, 'stats_long')
            except TelegramError as retry_error:
                with db_ctx() as conn:
                    conn.execute(
                        "UPDATE schedule_deliveries SET status='skipped', error_msg=?, updated_at=? WHERE item_id=? AND chat_id=? AND status='pending'",
                        (str(retry_error)[:300], datetime.now(timezone.utc).isoformat(), r['item_id'], chat_id),
                    )
                increment_daily_failed(chat_id, 1)
        except (TelegramError, ValueError) as e:
            with db_ctx() as conn:
                conn.execute(
                    "UPDATE schedule_deliveries SET status='skipped', error_msg=?, updated_at=? WHERE item_id=? AND chat_id=? AND status='pending'",
                    (str(e)[:300], datetime.now(timezone.utc).isoformat(), r['item_id'], chat_id),
                )
            increment_daily_failed(chat_id, 1)
            logger.warning("Scheduled item %s failed for destination %s: %s", r['item_id'], chat_id, e)


async def _delete_dm_source_if_fully_delivered(bot, item_id: int):
    """Delete queued DM message only when every selected destination has succeeded."""
    with db_ctx() as conn:
        row = conn.execute("""SELECT i.user_id, i.source_chat_id, i.source_message_id, COUNT(d.delivery_id) AS total, SUM(CASE WHEN d.status='sent' THEN 1 ELSE 0 END) AS sent, SUM(CASE WHEN d.status IN ('pending','skipped') THEN 1 ELSE 0 END) AS unfinished FROM schedule_items i LEFT JOIN schedule_deliveries d ON d.item_id=i.item_id WHERE i.item_id=? GROUP BY i.item_id""", (item_id,)).fetchone()
    if not row or not row["source_message_id"] or not row["total"]:
        return
    if row["sent"] == row["total"] and not row["unfinished"]:
        try:
            await bot.delete_message(chat_id=row["source_chat_id"] or row["user_id"], message_id=row["source_message_id"])
        except TelegramError as e:
            logger.info(f"Could not delete completed DM source message {row['source_message_id']}: {e}")


async def _notify_completed_scheduler_sets(bot, batch_id: int, user_id: int):
    """Create/retry one DM notification per fully delivered, stable 10-item set."""
    with db_ctx() as conn:
        all_items = conn.execute(
            "SELECT item_id FROM schedule_items WHERE batch_id=? ORDER BY item_id", (batch_id,)
        ).fetchall()
        completed_sets = []
        for offset in range(0, len(all_items), 10):
            chunk = all_items[offset:offset + 10]
            ids = [r['item_id'] for r in chunk]
            if not ids:
                continue
            marks = ','.join('?' for _ in ids)
            state = conn.execute(f"""SELECT COUNT(*) AS item_count, SUM(CASE WHEN delivery_count>0 AND sent_count=delivery_count THEN 1 ELSE 0 END) AS done_count FROM ( SELECT i.item_id, COUNT(d.delivery_id) AS delivery_count, SUM(CASE WHEN d.status='sent' THEN 1 ELSE 0 END) AS sent_count FROM schedule_items i LEFT JOIN schedule_deliveries d ON d.item_id=i.item_id WHERE i.item_id IN ({marks}) GROUP BY i.item_id )""", ids).fetchone()
            if state and state['item_count'] == len(ids) and state['done_count'] == len(ids):
                set_number = offset // 10 + 1
                conn.execute(
                    "INSERT OR IGNORE INTO schedule_set_notifications(batch_id,set_number,user_id,status,updated_at) VALUES(?,?,?,'pending',?)",
                    (batch_id, set_number, user_id, datetime.now(timezone.utc).isoformat()),
                )
                pending_notice = conn.execute(
                    "SELECT status FROM schedule_set_notifications WHERE batch_id=? AND set_number=?",
                    (batch_id, set_number),
                ).fetchone()
                if pending_notice and pending_notice['status'] != 'sent':
                    completed_sets.append(set_number)

    if not completed_sets:
        return

    with db_ctx() as conn:
        batch_totals = conn.execute(
            "SELECT batch_id, COUNT(*) AS n FROM schedule_items WHERE user_id=? GROUP BY batch_id",
            (user_id,),
        ).fetchall()
        total_sets = sum((int(r['n']) + 9) // 10 for r in batch_totals)
        item_states = conn.execute("""SELECT i.batch_id,i.item_id,COUNT(d.delivery_id) AS n, SUM(CASE WHEN d.status='sent' THEN 1 ELSE 0 END) AS sent_n, SUM(CASE WHEN d.status='pending' THEN 1 ELSE 0 END) AS pending_n FROM schedule_items i LEFT JOIN schedule_deliveries d ON d.item_id=i.item_id WHERE i.user_id=? GROUP BY i.batch_id,i.item_id""", (user_id,)).fetchall()
        per_batch = {}
        for r in item_states:
            v = per_batch.setdefault(r['batch_id'], {'sent': 0, 'pending': 0})
            if r['n'] and r['sent_n'] == r['n']:
                v['sent'] += 1
            elif r['pending_n']:
                v['pending'] += 1
        delivered_sets = sum((v['sent'] + 9) // 10 for v in per_batch.values())
        pending_sets = sum((v['pending'] + 9) // 10 for v in per_batch.values())

    for set_number in completed_sets:
        try:
            await bot.send_message(
                chat_id=user_id,
                text=(f"✅ Set {set_number} Delivered\n\n"
                      f"📦 Total Sets: {total_sets}\n"
                      f"✅ Delivered Sets: {delivered_sets}\n"
                      f"⏳ Remaining Sets: {max(0, total_sets - delivered_sets)}"),
            )
            with db_ctx() as conn:
                conn.execute(
                    "UPDATE schedule_set_notifications SET status='sent',updated_at=? WHERE batch_id=? AND set_number=?",
                    (datetime.now(timezone.utc).isoformat(), batch_id, set_number),
                )
        except TelegramError as e:
            logger.warning("Scheduler set notification failed for batch %s set %s: %s", batch_id, set_number, e)


_scheduler_worker_lock = asyncio.Lock()


async def scheduler_background_loop(app):
    """Dispatch 10-item sets immediately; flush smaller sets 60s after their first item."""
    await asyncio.sleep(2)
    while True:
        try:
            if operations_stopped():
                await asyncio.sleep(1)
                continue
            if _scheduler_worker_lock.locked():
                await asyncio.sleep(0.25)
                continue

            async with _scheduler_worker_lock:
                with db_ctx() as conn:
                    first = conn.execute("""SELECT i.* FROM schedule_items i JOIN schedule_deliveries d ON d.item_id=i.item_id WHERE d.status='pending' AND COALESCE((SELECT value FROM bot_config WHERE key='scheduler_paused_' || i.user_id), '0') != '1' ORDER BY i.item_id LIMIT 1""").fetchone()
                    if not first:
                        batch_rows = []
                        pending_count = 0
                        first_created = None
                    else:
                        batch_rows = conn.execute("""SELECT i.* FROM schedule_items i WHERE i.batch_id=? AND EXISTS ( SELECT 1 FROM schedule_deliveries d WHERE d.item_id=i.item_id AND d.status='pending' ) ORDER BY i.item_id LIMIT 10""", (first['batch_id'],)).fetchall()
                        pending_count = conn.execute("""SELECT COUNT(DISTINCT i.item_id) FROM schedule_items i JOIN schedule_deliveries d ON d.item_id=i.item_id WHERE i.batch_id=? AND d.status='pending'""", (first['batch_id'],)).fetchone()[0]
                        first_created = batch_rows[0]['created_at'] if batch_rows else None

                if not batch_rows:
                    await asyncio.sleep(1)
                    continue

                # Exactly 10 pending items: dispatch now. A partial set uses the
                # timestamp of its own first pending item, not the batch's creation time.
                if pending_count < 10 and first_created:
                    created = None
                    for fmt in ('%Y-%m-%d %H:%M:%S UTC', '%Y-%m-%d %H:%M UTC'):
                        try:
                            created = datetime.strptime(first_created, fmt).replace(tzinfo=timezone.utc)
                            break
                        except (TypeError, ValueError):
                            continue
                    if created is not None:
                        remaining = 60 - (datetime.now(timezone.utc) - created).total_seconds()
                        if remaining > 0:
                            await asyncio.sleep(min(1.0, remaining))
                            continue

                rows = [dict(r) for r in batch_rows[:10]]
                item_ids = [r['item_id'] for r in rows]
                placeholders = ','.join('?' for _ in item_ids)
                with db_ctx() as conn:
                    destinations = [r['chat_id'] for r in conn.execute(
                        f"SELECT DISTINCT chat_id FROM schedule_deliveries WHERE item_id IN ({placeholders}) AND status='pending'",
                        item_ids,
                    ).fetchall()]

                # Work destination by destination; an individual failure is recorded
                # and does not abort other destinations or unrelated queue items.
                for cid in destinations:
                    try:
                        await _send_scheduled_album(app, rows, cid)
                    except Exception:
                        logger.exception("Scheduler destination pass failed for %s", cid)

                # DM source cleanup is item-specific and rechecks every destination
                # from SQLite. A single pending/skipped delivery prevents deletion.
                for item in rows:
                    await _delete_dm_source_if_fully_delivered(app.bot, item['item_id'])
                await _notify_completed_scheduler_sets(app.bot, rows[0]['batch_id'], rows[0]['user_id'])

                # Intentionally no sleep/cooldown here. The next ready set is picked
                # on the next loop iteration immediately.
        except asyncio.CancelledError:
            raise
        except Exception as e:
            logger.exception("Scheduler loop error: %s", e)
            await asyncio.sleep(1)


def increment_daily_failed(chat_id: int, amount: int = 1):
    day = datetime.now(timezone(timedelta(hours=5, minutes=30))).strftime('%Y-%m-%d')
    with db_ctx() as conn:
        conn.execute("""CREATE TABLE IF NOT EXISTS daily_media_stats ( chat_id INTEGER, day TEXT, pics INTEGER DEFAULT 0, videos INTEGER DEFAULT 0, long_videos INTEGER DEFAULT 0, failed INTEGER DEFAULT 0, PRIMARY KEY(chat_id, day))""")
        cols = {r[1] for r in conn.execute('PRAGMA table_info(daily_media_stats)').fetchall()}
        if 'failed' not in cols:
            conn.execute('ALTER TABLE daily_media_stats ADD COLUMN failed INTEGER DEFAULT 0')
        conn.execute('INSERT OR IGNORE INTO daily_media_stats(chat_id,day) VALUES(?,?)', (chat_id, day))
        conn.execute('UPDATE daily_media_stats SET failed=failed+? WHERE chat_id=? AND day=?', (amount, chat_id, day))


async def _transfer_worker(context_or_app, grp, status_msg_id, src_chat_id, start_id, end_id, resume_from=None, init_transferred=0, init_skipped=0, delete_source=False):
    """Transfer media with retry, owner-DM progress and destination pinned progress."""
    bot = context_or_app.bot
    target = grp['chat_id']
    current = resume_from if resume_from is not None else start_id
    transferred, skipped = init_transferred, init_skipped
    failed_ids = []
    retry_success = 0
    total_items = max(1, end_id - start_id + 1)
    total_media = active_transfers.get(target, {}).get('total_media')
    media_scanned_ids = set()
    owner_id = active_transfers.get(target, {}).get("owner_id") or get_owner_id()
    dm_status = None
    last_progress_update = 0.0

    def progress_text(done=False, stopped=False):
        processed = min(total_items, max(0, (active_transfers.get(target, {}).get('current', start_id) - start_id + 1)))
        if done:
            processed = total_items
        media_scanned = len(media_scanned_ids)
        pct = 100 if done else min(100, round((processed / max(1, total_items)) * 100))
        bar = '█' * (pct // 10) + '░' * (10 - pct // 10)
        remaining = str(max(0, total_media - transferred)) if total_media is not None else 'Live count'
        media_total_label = f'{media_scanned}/{total_media}' if total_media is not None else f'{media_scanned} found so far (pre-scan off)'
        heading = ('🛑 <b>Transfer Stopped</b>' if stopped else
                   '✅ <b>Transfer Complete</b>' if done else '🚀 <b>Transfer in progress</b>')
        current_id = active_transfers.get(target, {}).get('current', current)
        return (f'{heading}\n{bar} <b>{pct}%</b>\n'
                f'📦 Media found/scanned: <b>{media_total_label}</b>\n'
                f'📍 Current message ID: <code>{current_id}</code>\n'
                f'✅ Successfully transferred: <b>{transferred}</b>\n'
                f'⏳ Media remaining: <b>{remaining}</b>\n'
                f'⚠️ Failed/Skipped: <b>{skipped}</b>')

    async def update_progress(done=False, stopped=False):
        nonlocal last_progress_update
        now_progress = time.monotonic()
        if not done and now_progress - last_progress_update < 1.2:
            return
        last_progress_update = now_progress
        text = progress_text(done, stopped)
        if status_msg_id:
            try:
                await bot.edit_message_text(chat_id=target, message_id=status_msg_id,
                                            text=text, parse_mode='HTML')
            except TelegramError:
                pass
        if dm_status:
            try:
                await bot.edit_message_text(chat_id=owner_id, message_id=dm_status.message_id,
                                            text=text, parse_mode='HTML')
            except TelegramError:
                pass

    async def process(mid):
        nonlocal transferred, skipped
        if operations_stopped() or not active_transfers.get(target, {}).get('running', False):
            return False
        try:
            temp = await bot.forward_message(chat_id=target, from_chat_id=src_chat_id, message_id=mid)
            await safe_delete(temp)
            is_transferable = bool(temp.photo or temp.video or
                (temp.document and (temp.document.mime_type or '').lower().startswith('video/')))
            if is_transferable and mid not in media_scanned_ids:
                media_scanned_ids.add(mid)
                active_transfers.setdefault(target, {})['media_scanned'] = len(media_scanned_ids)
            if temp.photo:
                f = temp.photo[-1]
                ok = await route_media_item(bot, grp, 'photo', f.file_unique_id, f.file_id, True, fallback_general=True)
                if ok:
                    transferred += 1
                    if delete_source:
                        try: await bot.delete_message(chat_id=src_chat_id, message_id=mid)
                        except TelegramError as e: logger.warning('Self-transfer delete failed for %s: %s', mid, e)
                else: return False
            elif temp.video:
                v = temp.video
                typ = 'long_video' if (v.duration or 0) > LONG_VIDEO_SECONDS else 'video'
                ok = await route_media_item(bot, grp, typ, v.file_unique_id, v.file_id, True, fallback_general=True)
                if ok:
                    transferred += 1
                    if delete_source:
                        try: await bot.delete_message(chat_id=src_chat_id, message_id=mid)
                        except TelegramError as e: logger.warning('Self-transfer delete failed for %s: %s', mid, e)
                else: return False
            elif temp.document and (temp.document.mime_type or '').lower().startswith('video/'):
                # Telegram videos uploaded as files/documents must also be transferred.
                doc = temp.document
                remote = await bot.get_file(doc.file_id)
                raw = await remote.download_as_bytearray()
                video_input = InputFile(bytes(raw), filename=doc.file_name or 'video.mp4')
                ok = await route_media_item(bot, grp, 'video', doc.file_unique_id, video_input, True, fallback_general=True)
                if ok:
                    transferred += 1
                    if delete_source:
                        try: await bot.delete_message(chat_id=src_chat_id, message_id=mid)
                        except TelegramError as e: logger.warning('Self-transfer delete failed for %s: %s', mid, e)
                else: return False
            else:
                # Text/service messages are not media files; count them as skipped, not successful files.
                skipped += 1
            return True
        except RetryAfter as e:
            await asyncio.sleep(min(float(e.retry_after) + 1, MAX_RETRY_AFTER))
            return await process(mid)
        except TelegramError as e:
            logger.warning('Transfer message %s failed: %s', mid, e)
            return False

    try:
        if owner_id:
            try:
                dm_status = await bot.send_message(chat_id=owner_id, text=progress_text(), parse_mode='HTML')
            except TelegramError as e:
                logger.warning('Could not create DM transfer progress: %s', e)
        if status_msg_id:
            try:
                await bot.pin_chat_message(chat_id=target, message_id=status_msg_id, disable_notification=True)
            except TelegramError as e:
                logger.warning('Could not pin transfer progress in %s: %s', target, e)
        await update_progress()

        for mid in range(current, end_id + 1):
            if operations_stopped() or not active_transfers.get(target, {}).get('running', False):
                break
            active_transfers[target]['current'] = mid
            ok = await process(mid)
            if not ok:
                failed_ids.append(mid)
                skipped += 1
            active_transfers[target]['transferred'] = transferred
            active_transfers[target]['skipped'] = skipped
            _save_transfer_job_db(target, src_chat_id, start_id, end_id, mid + 1, transferred, skipped,
                                  status_msg_id, 1, 1 if delete_source else 0)
            await update_progress()
            await asyncio.sleep(0.15)

        if failed_ids and not operations_stopped() and active_transfers.get(target, {}).get('running', False):
            still_failed = []
            for mid in failed_ids:
                if operations_stopped() or not active_transfers.get(target, {}).get('running', False):
                    break
                if not await process(mid):
                    still_failed.append(mid)
                else:
                    retry_success += 1
                    if mid not in []:  # retry success is reflected in transferred by process()
                        pass
                active_transfers[target]['transferred'] = transferred
                active_transfers[target]['skipped'] = skipped
                await update_progress()
            skipped = max(0, skipped - retry_success)
            if still_failed:
                increment_daily_failed(target, len(still_failed))

        stopped = operations_stopped() or not active_transfers.get(target, {}).get('running', False)
        _delete_transfer_job_db(target)
        if not stopped:
            active_transfers.setdefault(target, {})['current'] = end_id
        active_transfers.setdefault(target, {})['transferred'] = transferred
        active_transfers[target]['skipped'] = skipped
        await update_progress(done=not stopped, stopped=stopped)
    except Exception as e:
        logger.exception('Transfer worker crashed for %s: %s', target, e)
        try:
            await notify_owner(context_or_app, f'⚠️ Transfer error in {esc(str(target))}: {esc(str(e))}')
        except Exception:
            pass
    finally:
        active_transfers.pop(target, None)


async def on_setup_callback(update: Update, context: ContextTypes.DEFAULT_TYPE):
    query = update.callback_query
    chat = query.message.chat
    user = query.from_user
    choice = query.data or ""

    # Owner bypass is explicit; all other users must be group admins.
    if user.id != 9191718674 and not await is_user_admin(context, chat.id, user.id):
        await query.answer("Sirf Admins use kar sakte hain!", show_alert=True)
        logger.warning("TOPIC SETUP DENIED | chat_id=%s | user_id=%s | data=%s", chat.id, user.id, choice)
        return

    await query.answer()
    logger.info("TOPIC SETUP CALLBACK | chat_id=%s | user_id=%s | data=%s", chat.id, user.id, choice)
    ensure_group(chat.id, chat.title or "Unnamed")

    if choice == "setup_verify":
        grp = get_group(chat.id) or {}
        topic_map = [
            ("Pics", "pics_topic", 48),
            ("Videos", "videos_topic", 2),
            ("Long Videos", "long_videos_topic", 59),
            ("Stickers", "sticker_topic", 9481),
        ]
        checked, failures = [], []
        for label, column, default_id in topic_map:
            topic_id = int(grp.get(column) or default_id)
            try:
                test_msg = await context.bot.send_message(
                    chat_id=chat.id, message_thread_id=topic_id,
                    text=f"🔎 Bhalu verification: <b>{label}</b> topic (ID <code>{topic_id}</code>)",
                    parse_mode="HTML",
                )
                checked.append((label, column, topic_id))
                try:
                    await test_msg.delete()
                except TelegramError:
                    pass
            except TelegramError as e:
                failures.append(f"❌ {label} (ID {topic_id}): {esc(e)}")

        if failures:
            update_group_field(chat.id, "setup_mode", "pending")
            await query.edit_message_text(
                "⚠️ <b>Verification incomplete</b>\n" + "\n".join(failures) +
                "\n\nIDs verify hone ke baad hi Hard Lock hoga.",
                parse_mode="HTML",
            )
            return

        for label, column, topic_id in checked:
            update_group_field(chat.id, column, topic_id)
        update_group_field(chat.id, "setup_mode", "verify_pending")
        await query.edit_message_text(
            "✅ <b>Chaaron existing topics verified!</b>\n\n" +
            "\n".join(f"• {label}: <code>{topic_id}</code>" for label, _, topic_id in checked) +
            "\n\nMapping lock karne ke liye button dabao.",
            reply_markup=InlineKeyboardMarkup([[InlineKeyboardButton("🔒 Hard Lock", callback_data="setup_hardlock")]]),
            parse_mode="HTML",
        )

    elif choice == "setup_create":
        if not getattr(chat, "is_forum", False):
            await query.edit_message_text(
                "⚠️ Is group me <b>Topics (Forum)</b> enable nahi hain!\n"
                "Pehle Group Settings → Edit → <b>Topics</b> ON karein, phir <code>/start</code> chalayein.",
                parse_mode="HTML",
            )
            return

        topics_to_create = [
            ("pics_topic", "pics_name", "Pics"),
            ("videos_topic", "videos_name", "Videos"),
            ("long_videos_topic", "long_videos_name", "Long Videos"),
            ("sticker_topic", "sticker_name", "Stickers"),
        ]
        created, failures = [], []
        for col_id, col_name, title in topics_to_create:
            try:
                topic = await context.bot.create_forum_topic(chat_id=chat.id, name=title)
                update_group_field(chat.id, col_id, topic.message_thread_id)
                update_group_field(chat.id, col_name, title)
                created.append(f"✅ <b>{title}</b>: <code>{topic.message_thread_id}</code>")
            except TelegramError as e:
                failures.append(f"❌ <b>{title}</b>: {esc(e)}")

        if failures:
            update_group_field(chat.id, "setup_mode", "pending")
            await query.edit_message_text(
                "⚠️ <b>Topic creation incomplete</b>\n" + "\n".join(created + failures) +
                "\n\nFix permissions and run Create New again.",
                parse_mode="HTML",
            )
            return

        update_group_field(chat.id, "setup_mode", "topics")
        await query.edit_message_text(
            "🔒 <b>Four topics created and mappings saved!</b>\n\n" + "\n".join(created),
            parse_mode="HTML",
        )

    elif choice == "setup_skip":
        update_group_field(chat.id, "setup_mode", "skip")
        await query.edit_message_text(
            "🚫 <b>No Topics mode active!</b>\n"
            "Media sorting aur topic routing band hain. Saara content General mein rahega.\n"
            "Bhalu ki moderation, Shield, DM aur baaki features active rahenge.",
            parse_mode="HTML",
        )

    elif choice == "setup_hardlock":
        grp = get_group(chat.id) or {}
        required = ("pics_topic", "videos_topic", "long_videos_topic", "sticker_topic")
        if any(not grp.get(col) for col in required):
            await query.answer("Topic mapping incomplete hai.", show_alert=True)
            return
        update_group_field(chat.id, "setup_mode", "topics")
        # Remove the entire setup conversation after Hard Lock, then briefly
        # show a final confirmation and auto-delete that too.
        await safe_delete(query.message)
        done_msg = await context.bot.send_message(
            chat_id=chat.id,
            text="✅ <b>Everything is set!</b>",
            parse_mode="HTML",
        )
        async def _delete_setup_confirmation():
            await asyncio.sleep(5)
            await safe_delete(done_msg)
        context.application.create_task(_delete_setup_confirmation())
    else:
        await query.edit_message_text("⚠️ Unknown Topic Manager action. /start dobara bhejein.")

async def cmd_setcount(update, context):
    msg, chat, user = update.effective_message, update.effective_chat, update.effective_user
    if chat.type not in ('group','supergroup') or not await is_user_admin(context, chat.id, user.id):
        return
    if len(context.args) != 3 or not all(x.isdigit() for x in context.args):
        await msg.reply_text(
            'Usage: <code>/setcount PICS VIDEOS LONG_VIDEOS</code>\n'
            'Example: <code>/setcount 5000 2000 500</code>', parse_mode='HTML')
        return
    pics, videos, longs = map(int, context.args)
    ensure_group(chat.id, chat.title or 'Unnamed')
    update_group_field(chat.id, 'stats_pics', pics)
    update_group_field(chat.id, 'stats_videos', videos)
    update_group_field(chat.id, 'stats_long', longs)
    total = pics + videos + longs
    await msg.reply_text(
        f'✅ <b>Historical counts saved</b>\n\n'
        f'<pre>Pics Videos Long Videos\n{pics:<6} {videos:<8} {longs}</pre>\n'
        f'\n'
        f'<b>Total:</b> {total}\nAage ke uploads automatically add honge.', parse_mode='HTML')


async def on_edited_group_message(update, context):
    # Edited links/scams go through the exact same moderation/router path.
    await on_group_message(update, context)



async def _register_spam_message(chat_id, user_id, message_id):
    now_ts=time.time()
    with db_ctx() as conn:
        conn.execute("DELETE FROM spam_burst_messages WHERE sent_at < ?",(now_ts-FLOOD_WINDOW,))
        conn.execute("INSERT OR IGNORE INTO spam_burst_messages(chat_id,user_id,message_id,sent_at) VALUES(?,?,?,?)",(chat_id,user_id,message_id,now_ts))
        rows=conn.execute("SELECT message_id FROM spam_burst_messages WHERE chat_id=? AND user_id=? AND sent_at>=? ORDER BY sent_at",(chat_id,user_id,now_ts-FLOOD_WINDOW)).fetchall()
        if len(rows)<FLOOD_LIMIT:return None
        ids=[int(x["message_id"]) for x in rows]
        conn.execute("DELETE FROM spam_burst_messages WHERE chat_id=? AND user_id=?",(chat_id,user_id))
        conn.execute("""INSERT INTO spam_strikes(chat_id,user_id,strikes) VALUES(?,?,1) ON CONFLICT(chat_id,user_id) DO UPDATE SET strikes=strikes+1""",(chat_id,user_id))
        strike=int(conn.execute("SELECT strikes FROM spam_strikes WHERE chat_id=? AND user_id=?",(chat_id,user_id)).fetchone()["strikes"])
    return ids,strike


async def _apply_spam_strike(context,chat,user,thread,strike):
    mention=user.mention_html()
    try:
        if strike==1:
            await context.bot.send_message(chat_id=chat.id,message_thread_id=thread,text=f"⚠️ {mention} <b>Spam warning: first strike.</b>",parse_mode="HTML")
        elif strike==2:
            until=datetime.now(timezone.utc)+timedelta(hours=1)
            await context.bot.restrict_chat_member(chat_id=chat.id,user_id=user.id,permissions=ChatPermissions(can_send_messages=False),until_date=until)
            await context.bot.send_message(chat_id=chat.id,message_thread_id=thread,text=f"🔇 {mention} <b>Second strike: 1-hour mute.</b>",parse_mode="HTML")
        else:
            await context.bot.send_message(chat_id=chat.id,message_thread_id=thread,text=f"🚫 {mention} <b>Repeated spam: permanently banned.</b>",parse_mode="HTML")
            await context.bot.ban_chat_member(chat_id=chat.id,user_id=user.id,revoke_messages=False)
    except TelegramError as e:
        logger.warning("Spam action failed in %s for %s: %s",chat.id,user.id,e)


async def on_group_message(update,context):
    """Single sorting pipeline: General text only, media routed to its matching topic."""
    if operations_stopped():return
    msg,chat,user=update.effective_message,update.effective_chat,update.effective_user
    if not msg or not user or not chat or chat.type not in ("group","supergroup") or user.id==context.bot.id:return
    ensure_group(chat.id,chat.title or "Unnamed",f"Auto-registered (seen user ID: {user.id})")
    grp=get_group(chat.id) or {}
    admin=await is_user_admin(context,chat.id,user.id)
    thread=msg.message_thread_id
    general=thread in (None,1)
    body=msg.text or msg.caption or ""
    links=extract_all_links(msg,body)
    has_link=bool(links) or has_external_group_or_bot_link(body)
    now_iso=datetime.now(timezone.utc).isoformat()
    with db_ctx() as conn:
        conn.execute("""INSERT INTO known_group_members(chat_id,user_id,display_name,username,first_seen,last_seen) VALUES(?,?,?,?,?,?) ON CONFLICT(chat_id,user_id) DO UPDATE SET display_name=excluded.display_name,username=excluded.username,last_seen=excluded.last_seen""",(chat.id,user.id,user.full_name or user.first_name or "",user.username or "",now_iso,now_iso))
        if msg.text and msg.text.strip() and not msg.text.lstrip().startswith("/"):
            conn.execute("INSERT OR IGNORE INTO tracked_text_messages(chat_id,topic_id,message_id,user_id,created_at) VALUES(?,?,?,?,?)",(chat.id,int(thread or 0),msg.message_id,user.id,now_iso))
    if has_link:
        await safe_delete(msg)
        report="\n".join(links) if links else body.strip()
        if report:await notify_group_owner(context,chat.id,report,parse_mode=None)
        await issue_warning(update,context,chat.id,user,is_external_link=True)
        return
    if not admin and ((msg.text and msg.text.strip()) or msg.sticker):
        burst=await _register_spam_message(chat.id,user.id,msg.message_id)
        if burst:
            ids,strike=burst
            for mid in ids:
                try:await context.bot.delete_message(chat_id=chat.id,message_id=mid)
                except TelegramError:pass
            await _apply_spam_strike(context,chat,user,thread,strike)
            return
    if not admin and SCAM_REGEX.search(body):
        await safe_delete(msg);await issue_warning(update,context,chat.id,user);return
    pending=awaiting_input.get((chat.id,user.id))
    if pending and pending.get("mode")=="setcount" and msg.text and admin:
        raw=msg.text.strip()
        if not raw.isdigit():
            await msg.reply_text("⚠️ Sirf valid number bhejein (jaise <code>250</code>).",parse_mode="HTML");return
        update_group_field(chat.id,pending["field"],int(raw));awaiting_input.pop((chat.id,user.id),None);await safe_delete(msg)
        updated=get_group(chat.id);total=sum(int(updated.get(k) or 0) for k in ("stats_pics","stats_videos","stats_long"))
        try:await context.bot.edit_message_text(chat_id=chat.id,message_id=pending["menu_msg_id"],text=f"✅ Value updated!\n\n🔢 <b>Total Media:</b> {total}\nAgli category select karein ya <b>Done</b> dabayein:",reply_markup=build_setcount_keyboard(updated),parse_mode="HTML")
        except TelegramError:await context.bot.send_message(chat_id=chat.id,text="✅ Count updated!",reply_markup=build_setcount_keyboard(updated),parse_mode="HTML")
        return
    pending=awaiting_input.get((chat.id,user.id))
    if pending and pending.get("mode")=="create_topics" and msg.text and admin:
        names=[x.strip() for x in msg.text.splitlines() if x.strip()]
        if len(names)!=4 or any(len(x)>128 for x in names):
            await msg.reply_text("⚠️ Chaar topic names alag-alag lines mein bhejein. Har naam 1–128 characters ka ho.");return
        fields=[("pics_topic","pics_name"),("videos_topic","videos_name"),("long_videos_topic","long_videos_name"),("sticker_topic","sticker_name")]
        made=[]
        try:
            for name,(id_col,name_col) in zip(names,fields):
                topic=await context.bot.create_forum_topic(chat_id=chat.id,name=name)
                update_group_field(chat.id,id_col,topic.message_thread_id);update_group_field(chat.id,name_col,name);made.append(f"✅ {esc(name)}")
            update_group_field(chat.id,"setup_mode","topics");awaiting_input.pop((chat.id,user.id),None);await safe_delete(msg)
            await context.bot.send_message(chat.id,"✨ <b>Topics created!</b>\n"+"\n".join(made),parse_mode="HTML")
        except TelegramError as e:await msg.reply_text(f"Topic create nahi ho paya: {esc(e)}",parse_mode="HTML")
        return
    display=user.full_name or user.first_name or "User"
    sender=f'<a href="tg://user?id={user.id}">{esc(display)}</a>'
    if msg.text and msg.text.strip():
        try:await context.bot.send_message(chat_id=chat.id,text=f"{sender}: {esc(msg.text.strip())}",parse_mode="HTML",disable_web_page_preview=True)
        except Exception as e: 
            logger.exception("Text sorting failed in %s/%s",chat.id,msg.message_id)
            await notify_sorting_failure(context,chat.id,chat.title,"General","Text",msg.message_id,f"{type(e).__name__}: {e}")
        finally:await safe_delete(msg)
        return
    if msg.photo:kind,media,target,name,label="photo",msg.photo[-1],grp.get("pics_topic"),grp.get("pics_name") or "Pics","Photo"
    elif msg.animation:kind,media,target,name,label="animation",msg.animation,grp.get("pics_topic"),grp.get("pics_name") or "Pics","GIF"
    elif msg.sticker:kind,media,target,name,label="sticker",msg.sticker,grp.get("sticker_topic"),grp.get("sticker_name") or "Stickers","Sticker"
    elif msg.video or (msg.document and (getattr(msg.document,"mime_type","") or "").lower().startswith("video/")):
        media=msg.video or msg.document
        kind="long_video" if (getattr(media,"duration",0) or 0)>LONG_VIDEO_SECONDS else "video"
        target=grp.get("long_videos_topic") if kind=="long_video" else grp.get("videos_topic")
        name=(grp.get("long_videos_name") or "Long Videos") if kind=="long_video" else (grp.get("videos_name") or "Videos")
        label="Long Video" if kind=="long_video" else "Video"
    else:
        if not general and (msg.document or msg.audio or msg.voice or msg.video_note):
            await notify_sorting_failure(context,chat.id,chat.title,"General","Unsupported media",msg.message_id,"No destination topic configured.")
        return
    if target and thread==target:return
    reason="Destination topic is not configured."
    try:
        if not target:raise RuntimeError(reason)
        caption=f"{sender}: {label}"
        if kind=="photo":await context.bot.send_photo(chat_id=chat.id,photo=media.file_id,message_thread_id=target,caption=caption,parse_mode="HTML")
        elif kind=="animation":await context.bot.send_animation(chat_id=chat.id,animation=media.file_id,message_thread_id=target,caption=caption,parse_mode="HTML")
        elif kind=="sticker":
            await context.bot.send_message(chat_id=chat.id,message_thread_id=target,text=f"{sender}: Sticker",parse_mode="HTML")
            await context.bot.send_sticker(chat_id=chat.id,sticker=media.file_id,message_thread_id=target)
        elif msg.document and not msg.video:await context.bot.send_document(chat_id=chat.id,document=media.file_id,message_thread_id=target,caption=caption,parse_mode="HTML")
        else:await context.bot.send_video(chat_id=chat.id,video=media.file_id,message_thread_id=target,caption=caption,parse_mode="HTML")
        if kind in ("photo","animation"):increment_stat(chat.id,"stats_pics")
        elif kind=="video":increment_stat(chat.id,"stats_videos")
        elif kind=="long_video":increment_stat(chat.id,"stats_long")
    except Exception as e:
        reason=f"{type(e).__name__}: {e}"
        logger.exception("Media sorting failed in %s/%s",chat.id,msg.message_id)
        await notify_sorting_failure(context,chat.id,chat.title,name,label,msg.message_id,reason)
    finally:
        await safe_delete(msg)


async def on_edited_group_message(update,context):
    await on_group_message(update,context)



# ==================== CHANNEL POSTS ====================
def _channel_post_kind(msg):
    if msg.photo:
        return "photo"
    if msg.video:
        return "video"
    if msg.document:
        return "document"
    if msg.animation:
        return "animation"
    if msg.audio:
        return "audio"
    if msg.voice:
        return "voice"
    return "text"


def _channel_post_fingerprint(msg):
    media = msg.photo[-1] if msg.photo else (msg.video or msg.document or msg.animation or msg.audio)
    file_id = getattr(media, "file_unique_id", "") if media else ""
    body = (msg.text or msg.caption or "").strip()
    return f"{_channel_post_kind(msg)}|{file_id}|{body}"[:4000]


async def remove_future_channel_caption(msg, context):
    """Remove captions only from channel media posted after this feature was first enabled."""
    if not msg or not getattr(msg, "caption", None):
        return False
    try:
        enabled_at = float(get_config("channel_caption_remover_enabled_at", "0"))
    except (TypeError, ValueError):
        enabled_at = 0
    posted_at = msg.date.timestamp() if getattr(msg, "date", None) else 0
    if not enabled_at or posted_at < enabled_at:
        return False
    try:
        await context.bot.edit_message_caption(
            chat_id=msg.chat_id,
            message_id=msg.message_id,
            caption="",
        )
        logger.info("CHANNEL CAPTION REMOVED: %s | %s", msg.chat_id, msg.message_id)
        return True
    except TelegramError as e:
        logger.warning(
            "Could not remove channel caption %s/%s. Check bot admin rights (can_edit_messages): %s",
            msg.chat_id, msg.message_id, e,
        )
        return False


async def on_channel_post(update: Update, context: ContextTypes.DEFAULT_TYPE):
    if operations_stopped():
        return
    """Record channel posts and media statistics. Channels have no ordinary member posts to moderate."""
    msg = update.channel_post
    if not msg:
        return
    chat = msg.chat
    await remove_future_channel_caption(msg, context)
    kind = _channel_post_kind(msg)
    fingerprint = _channel_post_fingerprint(msg)
    try:
        with db_ctx() as conn:
            conn.execute(
                "INSERT INTO channels(chat_id,title,is_active,joined_at) VALUES(?,?,1,?) "
                "ON CONFLICT(chat_id) DO UPDATE SET title=excluded.title,is_active=1",
                (chat.id, chat.title or "Unnamed Channel", datetime.now(timezone.utc).isoformat()),
            )
            conn.execute(
                "INSERT INTO channel_posts(chat_id,message_id,media_type,content_hash,created_at) "
                "VALUES(?,?,?,?,?) ON CONFLICT(chat_id,message_id) DO UPDATE SET "
                "media_type=excluded.media_type,content_hash=excluded.content_hash",
                (chat.id, msg.message_id, kind, fingerprint, datetime.now(timezone.utc).isoformat()),
            )
            count_col = {"photo":"photos_total", "video":"videos_total", "document":"documents_total"}.get(kind)
            if count_col:
                conn.execute(f"UPDATE channels SET posts_total=posts_total+1,{count_col}={count_col}+1,last_post_id=? WHERE chat_id=?", (msg.message_id, chat.id))
            else:
                conn.execute("UPDATE channels SET posts_total=posts_total+1,last_post_id=? WHERE chat_id=?", (msg.message_id, chat.id))
        logger.info("CHANNEL POST RECORDED: %s | %s | %s", chat.id, msg.message_id, kind)
    except Exception:
        logger.exception("Failed to record channel post %s/%s", chat.id, msg.message_id)


async def on_edited_channel_post(update: Update, context: ContextTypes.DEFAULT_TYPE):
    if operations_stopped():
        return
    msg = update.edited_channel_post
    if not msg:
        return
    await remove_future_channel_caption(msg, context)
    kind = _channel_post_kind(msg)
    fingerprint = _channel_post_fingerprint(msg)
    try:
        with db_ctx() as conn:
            conn.execute(
                "INSERT INTO channels(chat_id,title,is_active) VALUES(?,?,1) "
                "ON CONFLICT(chat_id) DO UPDATE SET title=excluded.title,is_active=1",
                (msg.chat.id, msg.chat.title or "Unnamed Channel"),
            )
            cur = conn.execute(
                "UPDATE channel_posts SET media_type=?,content_hash=?,edited_at=? WHERE chat_id=? AND message_id=?",
                (kind, fingerprint, datetime.now(timezone.utc).isoformat(), msg.chat.id, msg.message_id),
            )
            if cur.rowcount == 0:
                conn.execute(
                    "INSERT INTO channel_posts(chat_id,message_id,media_type,content_hash,created_at,edited_at) VALUES(?,?,?,?,?,?)",
                    (msg.chat.id, msg.message_id, kind, fingerprint, datetime.now(timezone.utc).isoformat(), datetime.now(timezone.utc).isoformat()),
                )
            conn.execute("UPDATE channels SET edited_total=edited_total+1 WHERE chat_id=?", (msg.chat.id,))
        logger.info("CHANNEL POST EDIT RECORDED: %s | %s", msg.chat.id, msg.message_id)
    except Exception:
        logger.exception("Failed to record edited channel post %s/%s", msg.chat.id, msg.message_id)


# ==================== MAIN ENTRYPOINT ====================
async def start_bot():
    logger.info("[STARTUP 4/7] Building Telegram application.")
    app = Application.builder().token(BOT_TOKEN).build()

    app.add_handler(MessageHandler(filters.ALL, emergency_operation_gate), group=-2)
    app.add_handler(MessageHandler(filters.ChatType.PRIVATE, owner_selected_chat_gate), group=-1)
    app.add_handler(ChatMemberHandler(on_my_chat_member, ChatMemberHandler.MY_CHAT_MEMBER))
    app.add_handler(ChatMemberHandler(on_chat_member_update, ChatMemberHandler.CHAT_MEMBER))
    app.add_handler(ChatJoinRequestHandler(on_chat_join_request))
    app.add_handler(MessageHandler(filters.UpdateType.CHANNEL_POST, on_channel_post))
    app.add_handler(MessageHandler(filters.UpdateType.EDITED_CHANNEL_POST, on_edited_channel_post), group=1)

    app.add_handler(
        MessageHandler(filters.ChatType.GROUPS & filters.COMMAND, on_non_admin_group_command),
        group=-1,
    )

    app.add_handler(CommandHandler("setowner", cmd_setowner))
    app.add_handler(CommandHandler("bhalu", cmd_bhalu))
    app.add_handler(CommandHandler("start", cmd_start))
    app.add_handler(CommandHandler("help", cmd_help))
    app.add_handler(CommandHandler("dashboard", cmd_dashboard))
    app.add_handler(CommandHandler("pin", cmd_pin))
    app.add_handler(CommandHandler("unpin", cmd_unpin))
    app.add_handler(CommandHandler("del", cmd_del))
    app.add_handler(CommandHandler("warn", cmd_warn))
    app.add_handler(CommandHandler("ban", cmd_ban))
    app.add_handler(CommandHandler("removeall", cmd_removeall))
    app.add_handler(CommandHandler("removedlist", cmd_removedlist))
    app.add_handler(CommandHandler("removetext", cmd_removetext))
    app.add_handler(CommandHandler("unban", cmd_unban))
    app.add_handler(CommandHandler("silent", cmd_silent))
    app.add_handler(CommandHandler("groups", cmd_groups))
    app.add_handler(CommandHandler("mygroups", cmd_mygroups))
    app.add_handler(CommandHandler("mychannels", cmd_mychannels))
    app.add_handler(CommandHandler("getlink", cmd_getlink))
    app.add_handler(CommandHandler("getcontent", cmd_getcontent))
    app.add_handler(CommandHandler("id", cmd_id))
    app.add_handler(CommandHandler("lockname", cmd_lockname))
    app.add_handler(CommandHandler("setwelcome", cmd_setwelcome))
    app.add_handler(CommandHandler("setexit", cmd_setexit))

    app.add_handler(CommandHandler(["setpic", "setpics"], cmd_setpics))
    app.add_handler(CommandHandler("setvideos", cmd_setvideos))
    app.add_handler(CommandHandler("setlongvideos", cmd_setlongvideos))
    app.add_handler(CommandHandler("setstickers", cmd_setstickers))
    app.add_handler(CommandHandler("setlinks", cmd_setlinks))

    app.add_handler(CommandHandler("setcount", cmd_setcount))

    app.add_handler(CommandHandler("store", cmd_store))
    app.add_handler(CommandHandler("empty", cmd_empty))
    app.add_handler(CommandHandler("storepause", cmd_storepause))
    app.add_handler(CommandHandler("storeresume", cmd_storeresume))
    app.add_handler(CommandHandler("storestatus", cmd_storestatus))
    app.add_handler(CallbackQueryHandler(on_wh_destination, pattern="^wh:dest:"))

    app.add_handler(CommandHandler("setstart", cmd_setstart))
    app.add_handler(CommandHandler("setend", cmd_setend))
    app.add_handler(MessageHandler(filters.UpdateType.CHANNEL_POST & filters.COMMAND, on_channel_transfer_boundary), group=1)
    app.add_handler(CommandHandler("transfer", cmd_transfer))
    app.add_handler(CallbackQueryHandler(on_transfer_destination_callback, pattern="^xfer:select:"))
    app.add_handler(CallbackQueryHandler(on_transfer_confirmation_callback, pattern="^xfer:(confirm|cancel)$"))
    app.add_handler(CommandHandler("selftransfer", cmd_selftransfer))
    app.add_handler(CommandHandler(["tstatus", "transferstatus"], cmd_tstatus))
    app.add_handler(CommandHandler("stoptransfer", cmd_stoptransfer))
    app.add_handler(CommandHandler("emergencykill", cmd_emergencykill))
    app.add_handler(CommandHandler("emergencyresume", cmd_emergencyresume))

    app.add_handler(CommandHandler("restoredb", cmd_restoredb))
    app.add_handler(MessageHandler(filters.ChatType.PRIVATE & filters.Document.ALL, on_restore_document), group=-3)
    app.add_handler(CommandHandler("schedule", cmd_schedule))
    app.add_handler(CommandHandler("pause", cmd_pause))
    app.add_handler(CommandHandler("resume", cmd_resume))
    app.add_handler(CommandHandler("queue", cmd_queue))
    app.add_handler(CommandHandler(["schedulestatus", "schedule_status"], cmd_schedule_status))
    app.add_handler(CommandHandler("scheduled", cmd_scheduled))
    app.add_handler(CommandHandler("cancelqueue", cmd_cancelqueue))
    app.add_handler(CommandHandler("skipped", cmd_skipped))
    app.add_handler(CommandHandler("restartskipped", cmd_restartskipped))

    app.add_handler(CallbackQueryHandler(on_setup_callback, pattern="^setup_"))
    app.add_handler(CallbackQueryHandler(on_help_callback, pattern="^help:"))
    app.add_handler(CallbackQueryHandler(on_setcount_callback, pattern="^setcnt:"))
    app.add_handler(CallbackQueryHandler(on_joinreq_callback, pattern="^joinreq:"))
    app.add_handler(CallbackQueryHandler(on_schedule_callback, pattern="^sched:"))
    app.add_handler(CallbackQueryHandler(on_profile_callback, pattern="^profile:"))
    app.add_handler(CallbackQueryHandler(on_dm_ui_callback, pattern="^ui:"))
    app.add_handler(CallbackQueryHandler(on_restore_callback, pattern="^restore:"))
    app.add_handler(CallbackQueryHandler(on_shield_chat_callback, pattern="^shieldchat:"))

    app.add_handler(
        MessageHandler(
            filters.StatusUpdate.NEW_CHAT_TITLE
            | filters.StatusUpdate.FORUM_TOPIC_EDITED
            | filters.StatusUpdate.NEW_CHAT_MEMBERS
            | filters.StatusUpdate.LEFT_CHAT_MEMBER,
            on_service_events,
        )
    )

    app.add_handler(
        MessageHandler(
            filters.UpdateType.MESSAGE & filters.ChatType.GROUPS & ~filters.COMMAND,
            on_group_message,
        )
    )
    app.add_handler(
        MessageHandler(
            filters.ChatType.GROUPS & filters.UpdateType.EDITED_MESSAGE & ~filters.COMMAND,
            on_edited_group_message,
        ),
        group=1,
    )
    # All slash commands are removed after the command handler has replied.
    app.add_handler(MessageHandler(filters.COMMAND, delete_command_after_reply), group=99)
    app.add_handler(
        MessageHandler(
            filters.UpdateType.MESSAGE & filters.ChatType.PRIVATE & ~filters.COMMAND,
            on_private_message,
        )
    )

    logger.info("[STARTUP 5/7] Telegram handlers registered; initializing application.")
    await app.initialize()
    logger.info("[STARTUP 6/7] Telegram application initialized; starting polling.")
    await app.start()
    await app.updater.start_polling(
        drop_pending_updates=False,
        allowed_updates=Update.ALL_TYPES,
    )
    logger.info("[STARTUP 7/7] Telegram polling is active; running startup tasks.")
    await on_bot_startup(app)
    logger.info("BHALU STARTED SUCCESSFULLY — bot is online.")

    bg_tasks = [
        asyncio.create_task(scheduler_background_loop(app)),
        asyncio.create_task(auto_stats_background_loop(app)),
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
    logger.info("[STARTUP 2/7] Initializing database at: %s", DB_PATH)
    init_db()
    global emergency_stop_active
    emergency_stop_active = get_config("emergency_stop", "0") == "1"
    logger.info("DATABASE INITIALIZED SUCCESSFULLY. Emergency stop: %s", emergency_stop_active)
    Thread(target=run_web, daemon=True, name="BhaluFlaskServer").start()
    logger.info("Flask server thread launched.")
    Thread(target=auto_ping_loop, daemon=True, name="BhaluAutoPing").start()
    logger.info("Keep-alive thread launched.")
    logger.info("Starting Telegram bot event loop now.")
    asyncio.run(start_bot())


if __name__ == "__main__":
    logger.info("========== BHALU BOOT SEQUENCE BEGIN ==========")
    try:
        if not BOT_TOKEN or BOT_TOKEN == "YOUR_BOT_TOKEN_HERE":
            raise RuntimeError(
                "BOT_TOKEN is missing. Set the BOT_TOKEN environment variable in Render Environment."
            )
        main()
    except Exception:
        # Print the complete startup traceback in Render logs instead of exiting silently.
        logger.exception("FATAL: BHALU failed during startup — check the FIRST error above this traceback.")
        raise

# ==================== BHALU BOT FINAL CODE END ====================
logger.info("BHALU PYTHON FILE REACHED ITS FINAL LINE.")

# ****CODE END HERE****
