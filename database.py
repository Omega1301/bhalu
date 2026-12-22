
import os
import sqlite3
import logging
from contextlib import contextmanager
from pathlib import Path

DB_PATH = os.getenv("DB_PATH", "bhalu_bot.db")

logger = logging.getLogger("BhaluDatabase")


@contextmanager
def get_db():
    conn = sqlite3.connect(
        DB_PATH,
        timeout=30,
        check_same_thread=False
    )
    conn.row_factory = sqlite3.Row

    try:
        conn.execute("PRAGMA busy_timeout=30000")
        conn.execute("PRAGMA foreign_keys=ON")
        yield conn
        conn.commit()
    except Exception:
        conn.rollback()
        raise
    finally:
        conn.close()


SCHEMA = [

    # Permanent bot configuration
    """
    CREATE TABLE IF NOT EXISTS bot_config (
        key TEXT PRIMARY KEY,
        value TEXT
    )
    """,

    # Independent group configuration
    """
    CREATE TABLE IF NOT EXISTS groups (
        chat_id INTEGER PRIMARY KEY,
        title TEXT,
        is_active INTEGER DEFAULT 1,
        setup_completed INTEGER DEFAULT 0,
        topics_enabled INTEGER DEFAULT 0,
        pics_topic INTEGER,
        videos_topic INTEGER,
        long_videos_topic INTEGER,
        links_topic INTEGER,
        rules_text TEXT DEFAULT '',
        welcome_enabled INTEGER DEFAULT 1,
        goodbye_enabled INTEGER DEFAULT 1,
        created_at TEXT DEFAULT CURRENT_TIMESTAMP
    )
    """,

    # Group members
    """
    CREATE TABLE IF NOT EXISTS members (
        chat_id INTEGER,
        user_id INTEGER,
        username TEXT,
        full_name TEXT,
        joined_at TEXT,
        left_at TEXT,
        is_active INTEGER DEFAULT 1,
        PRIMARY KEY(chat_id, user_id)
    )
    """,

    # Warnings
    """
    CREATE TABLE IF NOT EXISTS warnings (
        id INTEGER PRIMARY KEY AUTOINCREMENT,
        chat_id INTEGER,
        user_id INTEGER,
        reason TEXT,
        created_at TEXT DEFAULT CURRENT_TIMESTAMP
    )
    """,

    # Moderation history
    """
    CREATE TABLE IF NOT EXISTS moderation_logs (
        id INTEGER PRIMARY KEY AUTOINCREMENT,
        chat_id INTEGER,
        user_id INTEGER,
        action TEXT,
        reason TEXT,
        created_at TEXT DEFAULT CURRENT_TIMESTAMP
    )
    """,

    # Media index
    """
    CREATE TABLE IF NOT EXISTS media_items (
        id INTEGER PRIMARY KEY AUTOINCREMENT,
        chat_id INTEGER,
        user_id INTEGER,
        media_type TEXT,
        file_id TEXT,
        file_unique_id TEXT,
        message_id INTEGER,
        topic_id INTEGER,
        caption TEXT,
        created_at TEXT DEFAULT CURRENT_TIMESTAMP,
        UNIQUE(chat_id, file_unique_id)
    )
    """,

    # Removed media and dump references
    """
    CREATE TABLE IF NOT EXISTS dump_records (
        id INTEGER PRIMARY KEY AUTOINCREMENT,
        source_chat_id INTEGER,
        source_message_id INTEGER,
        dump_chat_id INTEGER,
        dump_message_id INTEGER,
        media_id INTEGER,
        reason TEXT,
        created_at TEXT DEFAULT CURRENT_TIMESTAMP
    )
    """,

    # Member upload tracking
    """
    CREATE TABLE IF NOT EXISTS upload_stats (
        chat_id INTEGER,
        user_id INTEGER,
        week_start TEXT,
        photos INTEGER DEFAULT 0,
        videos INTEGER DEFAULT 0,
        long_videos INTEGER DEFAULT 0,
        PRIMARY KEY(chat_id, user_id, week_start)
    )
    """,

    # Scheduled media
    """
    CREATE TABLE IF NOT EXISTS scheduled_items (
        id INTEGER PRIMARY KEY AUTOINCREMENT,
        owner_id INTEGER,
        media_type TEXT,
        file_id TEXT,
        caption TEXT,
        scheduled_at TEXT,
        status TEXT DEFAULT 'pending',
        created_at TEXT DEFAULT CURRENT_TIMESTAMP
    )
    """,

    # Scheduled delivery targets
    """
    CREATE TABLE IF NOT EXISTS scheduled_targets (
        id INTEGER PRIMARY KEY AUTOINCREMENT,
        item_id INTEGER,
        chat_id INTEGER,
        status TEXT DEFAULT 'pending',
        error TEXT DEFAULT '',
        UNIQUE(item_id, chat_id)
    )
    """,

    # Join requests
    """
    CREATE TABLE IF NOT EXISTS join_requests (
        chat_id INTEGER,
        user_id INTEGER,
        status TEXT DEFAULT 'pending',
        created_at TEXT DEFAULT CURRENT_TIMESTAMP,
        PRIMARY KEY(chat_id, user_id)
    )
    """,

    # Daily statistics
    """
    CREATE TABLE IF NOT EXISTS daily_stats (
        id INTEGER PRIMARY KEY AUTOINCREMENT,
        chat_id INTEGER,
        report_date TEXT,
        new_members INTEGER DEFAULT 0,
        members_left INTEGER DEFAULT 0,
        photos INTEGER DEFAULT 0,
        videos INTEGER DEFAULT 0,
        long_videos INTEGER DEFAULT 0,
        deleted_media INTEGER DEFAULT 0,
        banned_users INTEGER DEFAULT 0,
        UNIQUE(chat_id, report_date)
    )
    """,

    # Admin activity
    """
    CREATE TABLE IF NOT EXISTS admin_logs (
        id INTEGER PRIMARY KEY AUTOINCREMENT,
        chat_id INTEGER,
        admin_id INTEGER,
        action TEXT,
        details TEXT,
        created_at TEXT DEFAULT CURRENT_TIMESTAMP
    )
    """,

    # Backup history
    """
    CREATE TABLE IF NOT EXISTS backup_logs (
        id INTEGER PRIMARY KEY AUTOINCREMENT,
        filename TEXT,
        status TEXT,
        created_at TEXT DEFAULT CURRENT_TIMESTAMP
    )
    """
]


def initialize_database():
    Path(DB_PATH).parent.mkdir(parents=True, exist_ok=True)

    with get_db() as conn:
        for statement in SCHEMA:
            conn.execute(statement)

        conn.execute(
            "INSERT OR IGNORE INTO bot_config (key, value) VALUES (?, ?)",
            ("database_version", "1")
        )

    logger.info("BHALU database initialized successfully.")


def get_config(key, default=None):
    with get_db() as conn:
        row = conn.execute(
            "SELECT value FROM bot_config WHERE key = ?",
            (key,)
        ).fetchone()

        return row["value"] if row else default


def set_config(key, value):
    with get_db() as conn:
        conn.execute(
            """
            INSERT INTO bot_config (key, value)
            VALUES (?, ?)
            ON CONFLICT(key) DO UPDATE SET value = excluded.value
            """,
            (key, str(value))
        )


def register_group(chat_id, title):
    with get_db() as conn:
        conn.execute(
            """
            INSERT INTO groups (chat_id, title)
            VALUES (?, ?)
            ON CONFLICT(chat_id)
            DO UPDATE SET title = excluded.title, is_active = 1
            """,
            (chat_id, title)
        )


def get_groups():
    with get_db() as conn:
        rows = conn.execute(
            "SELECT * FROM groups WHERE is_active = 1"
        ).fetchall()

        return [dict(row) for row in rows]


def database_health():
    try:
        with get_db() as conn:
            result = conn.execute("PRAGMA integrity_check").fetchone()
            return result[0] == "ok"
    except Exception:
        logger.exception("Database health check failed")
        return False
