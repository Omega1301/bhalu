import os
import re
import json
import time
import html
import shutil
import logging
import threading
import urllib.request
from pathlib import Path
from http.server import ThreadingHTTPServer, BaseHTTPRequestHandler

import telebot
from telebot.types import InputMediaPhoto, InlineKeyboardMarkup, InlineKeyboardButton

# ================= CONFIG =================
BOT_TOKEN = os.environ.get("BOT_TOKEN", "").strip()
if not BOT_TOKEN:
    raise RuntimeError("BOT_TOKEN environment variable is missing")

RENDER_URL = os.environ.get("RENDER_EXTERNAL_URL", "https://bhalu.onrender.com")
DB_FILE = Path(os.environ.get("DB_FILE", "groups_data.json"))
BACKUP_FILE = Path(str(DB_FILE) + ".bak")
ENV_OWNER_ID = int(os.environ.get("OWNER_ID", "0"))
PRIMARY_GROUP_ID = -1006060758703  # Original Crazy group
DEFAULT_NEW_GROUP_DAYS = 365
MAX_GROUPS = 100
FLOOD_WINDOW_SECONDS = 8
FLOOD_MESSAGE_LIMIT = 7
FLOOD_MUTE_SECONDS = 60
ALBUM_WAIT_SECONDS = 1.8

logging.basicConfig(level=logging.INFO, format="%(asctime)s %(levelname)s %(message)s")
log = logging.getLogger("bhalu")

# ================= WEB HEALTH =================
class HealthHandler(BaseHTTPRequestHandler):
    def do_GET(self):
        self.send_response(200)
        self.end_headers()
        self.wfile.write(b"Bhalu Multi-Group Bot is alive!")

    def log_message(self, *_):
        pass

def run_web():
    port = int(os.environ.get("PORT", "10000"))
    ThreadingHTTPServer(("0.0.0.0", port), HealthHandler).serve_forever()

def keep_alive():
    while True:
        time.sleep(300)
        try:
            with urllib.request.urlopen(RENDER_URL, timeout=10):
                pass
        except Exception as exc:
            log.warning("Health ping failed: %s", exc)

threading.Thread(target=run_web, daemon=True).start()
threading.Thread(target=keep_alive, daemon=True).start()

bot = telebot.TeleBot(BOT_TOKEN, threaded=True, num_threads=8)
try:
    bot.remove_webhook()
except Exception as exc:
    log.warning("Could not remove webhook: %s", exc)

# ================= DATABASE =================
db_lock = threading.RLock()

def blank_group(title="Group", expiry=0):
    return {
        "title": title,
        "expires_at": expiry,
        "topics": {"videos": None, "pics": None, "long_videos": None, "links": None, "docs": None},
        "seen_media": [],
        "seen_links": [],
        "warnings": {},
        "flood_mutes": {},
        "auto_setup_done": False,
        "forum_enabled": False,
        "topic_sorting_enabled": False,
        "setup_pending": False,
    }

def default_db():
    primary = blank_group("Crazy (Primary)", 4102444800)
    primary["topics"].update({"videos": 2, "pics": 48, "long_videos": 59, "links": 232})
    primary["auto_setup_done"] = True
    primary["forum_enabled"] = True
    primary["topic_sorting_enabled"] = True
    return {"owner_id": ENV_OWNER_ID, "groups": {str(PRIMARY_GROUP_ID): primary}}

def normalize_db(data):
    if not isinstance(data, dict):
        data = default_db()
    data.setdefault("owner_id", ENV_OWNER_ID)
    if ENV_OWNER_ID:
        data["owner_id"] = ENV_OWNER_ID
    data.setdefault("groups", {})
    primary = default_db()["groups"][str(PRIMARY_GROUP_ID)]
    data["groups"].setdefault(str(PRIMARY_GROUP_ID), primary)
    for grp in data["groups"].values():
        grp.setdefault("title", "Group")
        grp.setdefault("expires_at", 0)
        grp.setdefault("topics", {})
        for key in ("videos", "pics", "long_videos", "links", "docs"):
            grp["topics"].setdefault(key, None)
        grp.setdefault("seen_media", [])
        grp.setdefault("seen_links", [])
        grp.setdefault("warnings", {})
        grp.setdefault("flood_mutes", {})
        grp.setdefault("auto_setup_done", False)
        grp.setdefault("forum_enabled", any(grp["topics"].values()))
        grp.setdefault("topic_sorting_enabled", any(grp["topics"].values()))
        grp.setdefault("setup_pending", False)
    return data

def load_db():
    for candidate in (DB_FILE, BACKUP_FILE):
        if candidate.exists():
            try:
                with candidate.open("r", encoding="utf-8") as f:
                    return normalize_db(json.load(f))
            except Exception:
                log.exception("Database read failed: %s", candidate)
    return normalize_db(default_db())

db = load_db()

def save_db():
    with db_lock:
        tmp = Path(str(DB_FILE) + ".tmp")
        try:
            DB_FILE.parent.mkdir(parents=True, exist_ok=True)
            with tmp.open("w", encoding="utf-8") as f:
                json.dump(db, f, ensure_ascii=False, separators=(",", ":"))
                f.flush()
                os.fsync(f.fileno())
            if DB_FILE.exists():
                try:
                    shutil.copy2(DB_FILE, BACKUP_FILE)
                except Exception:
                    log.exception("Could not create database backup")
            os.replace(tmp, DB_FILE)
        except Exception:
            log.exception("Database save failed")
            try:
                tmp.unlink(missing_ok=True)
            except Exception:
                pass

def get_owner_id():
    return ENV_OWNER_ID or int(db.get("owner_id", 0) or 0)

def is_owner(user_id):
    return bool(user_id and get_owner_id() and int(user_id) == int(get_owner_id()))

def get_group(chat_id, title="Group"):
    cid = str(chat_id)
    with db_lock:
        if cid not in db["groups"]:
            db["groups"][cid] = blank_group(title)
            save_db()
        elif title and title != "Group":
            db["groups"][cid]["title"] = title
        return db["groups"][cid]

def is_group_active(chat_id):
    return time.time() < float(get_group(chat_id).get("expires_at", 0) or 0)

# ================= RUNTIME STATE =================
user_last_text = {}
active_transfers = {}
transfer_stats = {}
flood_events = {}
album_buffers = {}
album_timers = {}
album_lock = threading.RLock()

# ================= HELPERS =================
def safe_send(chat_id, text, **kwargs):
    try:
        return bot.send_message(chat_id, text, **kwargs)
    except Exception:
        log.exception("Could not send message to %s", chat_id)
        return None

def auto_delete(chat_id, message_id, delay=10):
    def task():
        time.sleep(delay)
        try:
            bot.delete_message(chat_id, message_id)
        except Exception:
            pass
    threading.Thread(target=task, daemon=True).start()

def command_reply(message, text, delay=10):
    reply = safe_send(message.chat.id, text, reply_to_message_id=message.message_id)
    if message.chat.type != "private":
        auto_delete(message.chat.id, message.message_id, delay)
        if reply:
            auto_delete(message.chat.id, reply.message_id, delay)
    return reply

def is_admin(chat_id, user_id):
    if is_owner(user_id):
        return True
    try:
        return bot.get_chat_member(chat_id, user_id).status in ("creator", "administrator")
    except Exception:
        return False

def message_urls(message):
    text = message.text or message.caption or ""
    entities = message.entities or message.caption_entities or []
    found = []
    for ent in entities:
        if ent.type == "url":
            found.append(text[ent.offset:ent.offset + ent.length])
        elif ent.type == "text_link" and getattr(ent, "url", None):
            found.append(ent.url)
    found.extend(re.findall(r"(?:https?://|www\.|t\.me/|telegram\.me/|telegram\.dog/)[^\s<>\"']+", text, re.I))
    return list(dict.fromkeys(found))

def normalize_url(raw):
    from urllib.parse import urlparse, parse_qsl, urlencode
    raw = raw.strip().rstrip(".,;:!?)\\]")
    if not raw.lower().startswith(("http://", "https://")):
        raw = "https://" + raw
    p = urlparse(raw)
    host = p.netloc.lower().removeprefix("www.")
    if host in ("telegram.me", "telegram.dog"):
        host = "t.me"
    path = p.path.rstrip("/")
    if host == "t.me":
        return "t.me" + path.lower()
    ignored = {"ref", "refer", "referral", "start", "utm_source", "utm_medium", "utm_campaign", "fbclid", "igshid"}
    query = sorted((k.lower(), v) for k, v in parse_qsl(p.query) if k.lower() not in ignored)
    return host + path + (("?" + urlencode(query)) if query else "")

def mark_link_seen(chat_id, urls):
    grp = get_group(chat_id)
    keys = [normalize_url(u) for u in urls if u.strip()]
    seen = set(grp.get("seen_links", []))
    if any(k in seen for k in keys):
        return True
    grp["seen_links"].extend(k for k in keys if k not in seen)
    save_db()
    return False

def media_keys(message):
    keys = []
    if message.content_type == "video" and message.video:
        v = message.video
        keys.append("uid:" + v.file_unique_id)
        if v.duration and v.file_size:
            keys.append(f"v_exact:{v.duration}:{v.file_size}:{v.width}x{v.height}")
    elif message.content_type == "photo" and message.photo:
        p = message.photo[-1]
        keys.append("uid:" + p.file_unique_id)
        if p.file_size:
            keys.append(f"p_exact:{p.file_size}:{p.width}x{p.height}")
    elif message.content_type == "document" and message.document:
        keys.append("doc:" + message.document.file_unique_id)
    return keys

def is_duplicate_media(chat_id, message):
    grp = get_group(chat_id)
    keys = media_keys(message)
    seen = set(grp.get("seen_media", []))
    if any(k in seen for k in keys):
        return True
    grp["seen_media"].extend(k for k in keys if k not in seen)
    save_db()
    return False

def delete_message(chat_id, message_id):
    try:
        bot.delete_message(chat_id, message_id)
    except Exception:
        pass

def persistent_warning(chat_id, user_id):
    grp = get_group(chat_id)
    warnings = grp.setdefault("warnings", {})
    key = str(user_id)
    warnings[key] = int(warnings.get(key, 0)) + 1
    save_db()
    return warnings[key]

# ================= AUTO GROUP SETUP =================
TOPIC_NAMES = [
    ("videos", "Videos"),
    ("pics", "Pics"),
    ("long_videos", "Long Videos"),
    ("links", "Links"),
    ("docs", "Documents"),
]

def automatic_group_setup(chat_id, title):
    """Register/activate group only. Never create topics automatically."""
    if str(chat_id) not in db["groups"] and len(db["groups"]) >= MAX_GROUPS:
        raise RuntimeError(f"Group limit reached ({MAX_GROUPS}).")
    grp = get_group(chat_id, title)
    chat = bot.get_chat(chat_id)
    forum = bool(getattr(chat, "is_forum", False))
    grp["forum_enabled"] = forum
    grp["title"] = title or grp.get("title", "Group")
    grp["expires_at"] = max(float(grp.get("expires_at", 0) or 0),
                            time.time() + DEFAULT_NEW_GROUP_DAYS * 86400)
    grp["auto_setup_done"] = True
    grp["setup_pending"] = forum
    if not forum:
        grp["topic_sorting_enabled"] = False
    save_db()
    return forum


@bot.message_handler(commands=["start"])
def start_cmd(message):
    if message.chat.type in ("group", "supergroup"):
        if not message.from_user or not is_admin(message.chat.id, message.from_user.id):
            auto_delete(message.chat.id, message.message_id, 3)
            return
        try:
            forum = automatic_group_setup(message.chat.id, message.chat.title or "Group")
            if forum:
                kb = InlineKeyboardMarkup(row_width=1)
                kb.add(InlineKeyboardButton("Use existing topics", callback_data=f"topic_existing:{message.chat.id}"))
                kb.add(InlineKeyboardButton("Create new topics", callback_data=f"topic_create:{message.chat.id}"))
                kb.add(InlineKeyboardButton("Skip topic sorting", callback_data=f"topic_skip:{message.chat.id}"))
                reply = safe_send(message.chat.id,
                    "✅ Group registered and activated.\n\nTopic sorting setup: choose one option.\n"
                    "• Existing topics: Bhalu will not create anything. Register each topic once using its /set command.\n"
                    "• Create new topics: Bhalu creates them only after your confirmation.\n"
                    "• Skip: all other bot features continue working.", reply_to_message_id=message.message_id, reply_markup=kb)
                auto_delete(message.chat.id, message.message_id, 15)
                if reply:
                    auto_delete(message.chat.id, reply.message_id, 300)
            else:
                grp = get_group(message.chat.id)
                grp["topic_sorting_enabled"] = False
                save_db()
                command_reply(message,
                    "✅ Group registered and activated.\nForum mode is OFF. Bhalu will not create topics.\n"
                    "Enable Forum mode in group settings and send /start again if you want topic sorting.\n"
                    "All other bot features remain active.", 15)
        except Exception as exc:
            log.exception("Group setup failed")
            command_reply(message, "❌ Setup error: " + html.escape(str(exc)), 15)
        return

    if message.chat.type == "private":
        safe_send(message.chat.id,
                  "👋 Bhalu Multi-Group Bot\n"
                  "• /myid: show User ID, Chat ID and Topic ID\n"
                  "• Send photo/video/document here to get File ID and message details\n"
                  "• Forward a channel post here to get original Channel ID and Message ID\n"
                  "• In your backup group: /transfer START_ID END_ID")
        auto_delete(message.chat.id, message.message_id, 2)

@bot.callback_query_handler(func=lambda call: (call.data or "").startswith(("topic_existing:", "topic_create:", "topic_skip:")))
def topic_setup_callback(call):
    try:
        action, raw_chat_id = call.data.split(":", 1)
        chat_id = int(raw_chat_id)
        if call.message.chat.id != chat_id or not call.from_user or not is_admin(chat_id, call.from_user.id):
            bot.answer_callback_query(call.id, "Only a group admin can choose this.", show_alert=True)
            return
        grp = get_group(chat_id)
        if action == "topic_existing":
            grp["topic_sorting_enabled"] = True
            grp["setup_pending"] = False
            save_db()
            response = ("Existing topics selected. Bhalu will NOT create new topics.\n"
                        "Register each existing topic by sending the matching command inside it:\n"
                        "/setpics  /setvideos  /setlong  /setlinks  /setdocs\n"
                        "Telegram does not provide bots an API to list all existing topics, so each topic must be registered once.")
        elif action == "topic_create":
            chat = bot.get_chat(chat_id)
            if not bool(getattr(chat, "is_forum", False)):
                response = "Forum mode is OFF. Enable it in group settings first, then send /start again."
            else:
                created = []
                for key, name in TOPIC_NAMES:
                    if grp["topics"].get(key):
                        continue
                    topic = bot.create_forum_topic(chat_id, name)
                    grp["topics"][key] = topic.message_thread_id
                    created.append(name)
                grp["forum_enabled"] = True
                grp["topic_sorting_enabled"] = True
                grp["setup_pending"] = False
                save_db()
                response = "Created after your approval: " + (", ".join(created) if created else "All required topics were already registered.")
        else:
            grp["topic_sorting_enabled"] = False
            grp["setup_pending"] = False
            save_db()
            response = "Topic sorting skipped. All other bot features remain active."
        try:
            bot.edit_message_reply_markup(chat_id, call.message.message_id, reply_markup=None)
        except Exception:
            pass
        bot.answer_callback_query(call.id, "Saved")
        safe_send(chat_id, response)
    except Exception:
        log.exception("Topic setup callback failed")
        bot.answer_callback_query(call.id, "Setup failed. Check bot permissions.", show_alert=True)

# ================= ID TOOLS =================
@bot.message_handler(commands=["myid"])
def my_id_cmd(message):
    uid = message.from_user.id if message.from_user else 0
    tid = getattr(message, "message_thread_id", None)
    reply = safe_send(message.chat.id,
                      f"Your User ID: `{uid}`\nChat ID: `{message.chat.id}`\nTopic ID: `{tid}`",
                      parse_mode="Markdown", reply_to_message_id=message.message_id)
    if message.chat.type != "private":
        auto_delete(message.chat.id, message.message_id, 10)
        if reply:
            auto_delete(message.chat.id, reply.message_id, 10)

def extract_media_details(message):
    kind = message.content_type
    obj = getattr(message, kind, None)
    if kind == "photo" and message.photo:
        obj = message.photo[-1]
    if kind == "video_note":
        obj = message.video_note
    if kind == "voice":
        obj = message.voice
    if kind == "animation":
        obj = message.animation
    if kind == "audio":
        obj = message.audio
    if kind == "document":
        obj = message.document
    if kind == "sticker":
        obj = message.sticker
    if kind == "video":
        obj = message.video
    if not obj or not getattr(obj, "file_id", None):
        return None
    return obj

def get_forward_source(message):
    source_chat = getattr(message, "forward_from_chat", None)
    source_message_id = getattr(message, "forward_from_message_id", None)
    origin = getattr(message, "forward_origin", None)
    if origin:
        origin_chat = getattr(origin, "chat", None)
        if origin_chat:
            source_chat = source_chat or origin_chat
            source_message_id = source_message_id or getattr(origin, "message_id", None)
    if source_chat and source_message_id:
        return source_chat, source_message_id
    return None, None

@bot.message_handler(
    chat_types=["private"],
    content_types=["photo", "video", "document", "animation", "audio", "voice", "video_note", "sticker"]
)
def private_media_id(message):
    obj = extract_media_details(message)
    if not obj:
        safe_send(message.chat.id, "Media details could not be read.")
        return
    lines = [
        "📦 Media details",
        f"File ID: `{obj.file_id}`",
        f"DM Message ID: `{message.message_id}`",
        f"DM Chat ID: `{message.chat.id}`",
        f"Media Type: `{message.content_type}`",
    ]
    if getattr(obj, "file_unique_id", None):
        lines.append(f"File Unique ID: `{obj.file_unique_id}`")
    source_chat, source_mid = get_forward_source(message)
    if source_chat and source_mid:
        lines.extend([
            "",
            "📨 Original forwarded post",
            f"Source Chat ID: `{source_chat.id}`",
            f"Original Message ID: `{source_mid}`",
            f"If source is Crazy: `/transfer {source_mid} {source_mid}`",
        ])
    safe_send(message.chat.id, "\n".join(lines), parse_mode="Markdown")

@bot.message_handler(chat_types=["private"], content_types=["text"])
def private_text_detector(message):
    if (message.text or "").startswith("/"):
        return
    source_chat, source_mid = get_forward_source(message)
    if source_chat and source_mid:
        safe_send(message.chat.id,
                  f"Forwarded source: {getattr(source_chat, 'title', 'Chat')}\n"
                  f"Source Chat ID: `{source_chat.id}`\nOriginal Message ID: `{source_mid}`\n"
                  f"If source is Crazy, run in the backup group:\n`/transfer {source_mid} {source_mid}`",
                  parse_mode="Markdown")
    else:
        safe_send(message.chat.id,
                  "Bhalu bot\n/myid: show IDs\nSend media here to get File ID.\n"
                  "Forward a channel/group post here to get its original source and message IDs.")

# ================= OWNER / SUBSCRIPTION COMMANDS =================
@bot.message_handler(commands=["setowner"])
def set_owner_cmd(message):
    if not message.from_user:
        return
    current = get_owner_id()
    if current == 0:
        db["owner_id"] = message.from_user.id
        save_db()
        safe_send(message.chat.id, "Owner locked successfully.")
    elif message.from_user.id == current:
        safe_send(message.chat.id, "You are already the owner.")
    else:
        safe_send(message.chat.id, "Owner is already configured.")
    if message.chat.type != "private":
        auto_delete(message.chat.id, message.message_id, 8)

@bot.message_handler(commands=["activate"])
def activate_cmd(message):
    if not message.from_user or not is_owner(message.from_user.id):
        return
    parts = (message.text or "").split()
    try:
        if message.chat.type == "private":
            if len(parts) < 3:
                raise ValueError
            target, days = int(parts[1]), int(parts[2])
        else:
            target = message.chat.id
            days = int(parts[1]) if len(parts) > 1 else 30
        if days < 1:
            raise ValueError
    except ValueError:
        command_reply(message, "Format: /activate <chat_id> <days> in DM, or /activate <days> in group")
        return
    grp = get_group(target, message.chat.title if message.chat.type != "private" else f"Group {target}")
    grp["expires_at"] = int(time.time()) + days * 86400
    save_db()
    command_reply(message, f"Subscription activated for {html.escape(grp['title'])} ({target}) for {days} days.")

@bot.message_handler(commands=["deactivate"])
def deactivate_cmd(message):
    if not message.from_user or not is_owner(message.from_user.id):
        return
    try:
        target = int(message.text.split()[1]) if message.chat.type == "private" else message.chat.id
    except Exception:
        target = message.chat.id
    get_group(target)["expires_at"] = 0
    save_db()
    command_reply(message, f"Subscription deactivated for {target}.")

@bot.message_handler(commands=["plan"])
def plan_cmd(message):
    if message.chat.type == "private":
        return
    grp = get_group(message.chat.id, message.chat.title or "Group")
    remain = grp.get("expires_at", 0) - time.time()
    command_reply(message, f"Plan active: {remain/86400:.1f} days remaining." if remain > 0 else "Plan expired / inactive.")

@bot.message_handler(commands=["groups"])
def groups_cmd(message):
    if not message.from_user or not is_owner(message.from_user.id):
        return
    lines = ["Registered groups:"]
    for cid, grp in db["groups"].items():
        rem = grp.get("expires_at", 0) - time.time()
        lines.append(f"{grp.get('title','Group')} | {cid} | {'Active '+str(round(rem/86400,1))+'d' if rem>0 else 'Expired'}")
    safe_send(message.chat.id, "\n".join(lines))

# ================= TOPIC COMMANDS =================
@bot.message_handler(commands=["setpics", "setvideos", "setlong", "setlinks", "setdocs"])
def set_topic_cmd(message):
    if message.chat.type == "private" or not message.from_user or not is_admin(message.chat.id, message.from_user.id):
        return
    tid = getattr(message, "message_thread_id", None)
    if not tid:
        command_reply(message, "Run this command inside the relevant forum topic.")
        return
    cmd = message.text.split()[0].split("@")[0].lstrip("/").lower()
    mapping = {"setpics": "pics", "setvideos": "videos", "setlong": "long_videos", "setlinks": "links", "setdocs": "docs"}
    grp = get_group(message.chat.id, message.chat.title or "Group")
    grp["topics"][mapping[cmd]] = tid
    grp["forum_enabled"] = True
    grp["topic_sorting_enabled"] = True
    grp["setup_pending"] = False
    save_db()
    command_reply(message, f"{mapping[cmd]} topic saved: {tid}")

@bot.message_handler(commands=["setup"])
def setup_cmd(message):
    if message.chat.type == "private" or not message.from_user or not is_admin(message.chat.id, message.from_user.id):
        return
    grp = get_group(message.chat.id)
    lines = [f"Subscription: {'Active' if is_group_active(message.chat.id) else 'Inactive'}",
             f"Forum mode: {'ON' if grp.get('forum_enabled') else 'OFF (topic sorting skipped)'}",
             f"Topic sorting: {'ON' if grp.get('topic_sorting_enabled') else 'OFF'}"]
    for key in ("pics", "videos", "long_videos", "links", "docs"):
        lines.append(f"{key}: {grp['topics'].get(key) or 'Not set / not applicable'}")
    command_reply(message, "\n".join(lines))

# ================= ADMIN TOOLS =================
@bot.message_handler(commands=["resetdb", "resetlinks"])
def reset_seen_cmd(message):
    if message.chat.type == "private" or not message.from_user or not is_admin(message.chat.id, message.from_user.id):
        return
    grp = get_group(message.chat.id)
    if message.text.split()[0].split("@")[0] == "/resetdb":
        grp["seen_media"] = []
    else:
        grp["seen_links"] = []
    save_db()
    command_reply(message, "Duplicate memory cleared.")

@bot.message_handler(commands=["unban", "resetwarn"])
def reset_user_cmd(message):
    if message.chat.type == "private" or not message.from_user or not is_admin(message.chat.id, message.from_user.id) or not message.reply_to_message:
        return
    target = message.reply_to_message.from_user
    if not target:
        return
    grp = get_group(message.chat.id)
    grp.setdefault("warnings", {}).pop(str(target.id), None)
    save_db()
    try:
        bot.unban_chat_member(message.chat.id, target.id, only_if_banned=True)
    except Exception:
        pass
    command_reply(message, "User warnings reset; unban attempted.")

@bot.message_handler(commands=["stoptransfer"])
def stop_transfer_cmd(message):
    if message.chat.type == "private" or not message.from_user or not is_admin(message.chat.id, message.from_user.id):
        return
    cid = message.chat.id
    if active_transfers.get(cid):
        active_transfers[cid] = False
        command_reply(message, "Transfer stop requested.")
    else:
        command_reply(message, "No transfer is running.")

@bot.message_handler(commands=["status"])
def status_cmd(message):
    if message.chat.type == "private" or not message.from_user or not is_admin(message.chat.id, message.from_user.id):
        return
    cid = message.chat.id
    grp = get_group(cid)
    st = transfer_stats.get(cid, {"sent": 0, "skipped": 0, "current": 0, "end": 0})
    command_reply(message, f"Plan active: {is_group_active(cid)}\nTransfer active: {bool(active_transfers.get(cid))}\n"
                           f"Progress: {st['current']}/{st['end']}\nUnique media: {len(grp.get('seen_media', []))}\n"
                           f"Unique links: {len(grp.get('seen_links', []))}")

# ================= TRANSFER =================
def send_transferred_media(dest_id, topics, forwarded):
    kind = forwarded.content_type
    tid = None
    if kind == "photo":
        tid = topics.get("pics")
        if tid:
            bot.send_photo(dest_id, forwarded.photo[-1].file_id, message_thread_id=tid)
        else:
            bot.send_photo(dest_id, forwarded.photo[-1].file_id)
    elif kind == "video":
        is_long = (forwarded.video.duration or 0) > 1200
        tid = topics.get("long_videos") if is_long else topics.get("videos")
        tid = tid or topics.get("videos") or topics.get("long_videos")
        if tid:
            bot.send_video(dest_id, forwarded.video.file_id, message_thread_id=tid)
        else:
            bot.send_video(dest_id, forwarded.video.file_id)
    elif kind == "document":
        tid = topics.get("docs")
        if tid:
            bot.send_document(dest_id, forwarded.document.file_id, message_thread_id=tid)
        else:
            bot.send_document(dest_id, forwarded.document.file_id)
    elif kind == "animation":
        bot.send_animation(dest_id, forwarded.animation.file_id)
    elif kind == "audio":
        bot.send_audio(dest_id, forwarded.audio.file_id)
    elif kind == "voice":
        bot.send_voice(dest_id, forwarded.voice.file_id)
    elif kind == "video_note":
        bot.send_video_note(dest_id, forwarded.video_note.file_id)
    elif kind == "text":
        text = forwarded.text or ""
        urls = message_urls(forwarded)
        link_topic = topics.get("links")
        if urls and link_topic:
            bot.send_message(dest_id, html.escape(text), message_thread_id=link_topic, parse_mode="HTML")
        else:
            bot.send_message(dest_id, text)
    else:
        # Keep unsupported message types by forwarding them as-is to destination.
        bot.forward_message(dest_id, forwarded.chat.id, forwarded.message_id)

@bot.message_handler(commands=["transfer"])
def transfer_cmd(message):
    if message.chat.type == "private" or not message.from_user or not is_admin(message.chat.id, message.from_user.id):
        return
    cid = message.chat.id
    if not is_group_active(cid):
        command_reply(message, "Subscription inactive. Send /start as a group admin to register/activate.")
        return
    if active_transfers.get(cid):
        command_reply(message, "A transfer is already running.")
        return
    parts = (message.text or "").split()
    if len(parts) != 3:
        command_reply(message, "Format: /transfer <start_message_id> <end_message_id>\nSource: original Crazy group.")
        return
    try:
        start, end = map(int, parts[1:])
    except ValueError:
        command_reply(message, "Message IDs must be numbers.")
        return
    if start < 1 or end < start or end - start > 20000:
        command_reply(message, "Invalid range. Maximum 20,000 messages per transfer.")
        return
    if cid == PRIMARY_GROUP_ID:
        command_reply(message, "Run /transfer in the backup/destination group, not in the original Crazy group.")
        return

    active_transfers[cid] = True
    transfer_stats[cid] = {"sent": 0, "skipped": 0, "current": start, "end": end}
    command_reply(message, f"Transfer started from Crazy: {start}-{end}")

    def worker():
        topics = get_group(cid)["topics"]
        for mid in range(start, end + 1):
            if not active_transfers.get(cid):
                break
            transfer_stats[cid]["current"] = mid
            temp = None
            try:
                # Bot must be a member of the original Crazy source group and able
                # to access the source message. Bot API cannot fetch arbitrary
                # deleted/protected/inaccessible messages.
                temp = bot.forward_message(cid, PRIMARY_GROUP_ID, mid, disable_notification=True)
                if temp.content_type in ("photo", "video", "document") and is_duplicate_media(cid, temp):
                    transfer_stats[cid]["skipped"] += 1
                else:
                    delete_message(cid, temp.message_id)
                    send_transferred_media(cid, topics, temp)
                    transfer_stats[cid]["sent"] += 1
                if temp:
                    delete_message(cid, temp.message_id)
                time.sleep(1.0)
            except telebot.apihelper.ApiTelegramException as exc:
                if getattr(exc, "error_code", None) == 429:
                    try:
                        time.sleep(int(exc.result_json.get("parameters", {}).get("retry_after", 15)) + 1)
                    except Exception:
                        time.sleep(15)
                else:
                    log.warning("Transfer message %s failed: %s", mid, exc)
                    if temp:
                        delete_message(cid, temp.message_id)
                    time.sleep(0.5)
            except Exception:
                log.exception("Transfer message %s failed", mid)
                if temp:
                    delete_message(cid, temp.message_id)
                time.sleep(0.5)
        active_transfers[cid] = False
        st = transfer_stats[cid]
        safe_send(cid, f"Transfer finished/stopped.\nSent: {st['sent']} | Duplicates: {st['skipped']} | Last ID: {st['current']}")

    threading.Thread(target=worker, daemon=True).start()

# ================= ALBUM HANDLING =================
def flush_album(key):
    with album_lock:
        items = album_buffers.pop(key, [])
        album_timers.pop(key, None)
    if not items:
        return
    chat_id = key[0]
    grp = get_group(chat_id)
    topic_id = grp["topics"].get("pics")
    if not topic_id or not is_group_active(chat_id) or not grp.get("topic_sorting_enabled", False):
        return
    unique = []
    for msg in items:
        if is_duplicate_media(chat_id, msg):
            delete_message(chat_id, msg.message_id)
        else:
            unique.append(msg)
    if not unique:
        return
    for msg in unique:
        delete_message(chat_id, msg.message_id)
    try:
        media = [InputMediaPhoto(msg.photo[-1].file_id) for msg in unique[:10]]
        if media:
            bot.send_media_group(chat_id, media, message_thread_id=topic_id)
    except Exception:
        log.exception("Album forwarding failed")
        for msg in unique:
            try:
                bot.send_photo(chat_id, msg.photo[-1].file_id, message_thread_id=topic_id)
            except Exception:
                log.exception("Album fallback failed")

def queue_album(message):
    key = (message.chat.id, message.media_group_id)
    with album_lock:
        album_buffers.setdefault(key, []).append(message)
        old = album_timers.get(key)
        if old:
            old.cancel()
        timer = threading.Timer(ALBUM_WAIT_SECONDS, flush_album, args=(key,))
        timer.daemon = True
        album_timers[key] = timer
        timer.start()

# ================= GROUP MODERATION / SORTER =================
@bot.message_handler(
    func=lambda m: m.chat.type in ("group", "supergroup"),
    content_types=["text", "photo", "video", "audio", "document", "sticker", "voice",
                   "video_note", "animation", "location", "contact", "poll",
                   "forum_topic_created", "forum_topic_edited"]
)
def manage_group(message):
    if not message.from_user or message.from_user.is_bot:
        return
    cid = message.chat.id
    if not is_group_active(cid):
        return
    if message.content_type in ("forum_topic_created", "forum_topic_edited"):
        return

    uid = message.from_user.id
    admin = is_admin(cid, uid)
    grp = get_group(cid, message.chat.title or "Group")
    topics = grp["topics"] if grp.get("topic_sorting_enabled", False) else {}
    thread_id = getattr(message, "message_thread_id", None)
    sender = message.from_user.first_name or "Member"

    mute_until = float(grp.setdefault("flood_mutes", {}).get(str(uid), 0) or 0)
    if not admin and mute_until > time.time():
        delete_message(cid, message.message_id)
        return
    elif mute_until and mute_until <= time.time():
        grp["flood_mutes"].pop(str(uid), None)
        save_db()

    if not admin:
        now = time.time()
        q = flood_events.setdefault((cid, uid), [])
        q[:] = [t for t in q if now - t <= FLOOD_WINDOW_SECONDS]
        q.append(now)
        if len(q) > FLOOD_MESSAGE_LIMIT:
            delete_message(cid, message.message_id)
            grp["flood_mutes"][str(uid)] = now + FLOOD_MUTE_SECONDS
            persistent_warning(cid, uid)
            save_db()
            try:
                bot.restrict_chat_member(cid, uid, until_date=int(now + FLOOD_MUTE_SECONDS), can_send_messages=False)
            except Exception:
                log.warning("Could not mute flood user %s in %s", uid, cid)
            safe_send(cid, f"Flood protection: {html.escape(sender)} muted for {FLOOD_MUTE_SECONDS} seconds.",
                      message_thread_id=thread_id)
            q.clear()
            return

    urls = message_urls(message)
    if urls and not admin:
        delete_message(cid, message.message_id)
        count = persistent_warning(cid, uid)
        safe_send(cid, f"{html.escape(sender)}, links are allowed for admins only. Warning {count}.",
                  message_thread_id=thread_id)
        return

    # Admin links are routed only when a Links topic is configured.
    if urls and admin and topics.get("links"):
        raw = message.text or message.caption or ""
        if not mark_link_seen(cid, urls) and raw:
            safe_send(cid, html.escape(raw), message_thread_id=topics["links"],
                      disable_web_page_preview=False, parse_mode="HTML")
        if message.content_type == "text":
            delete_message(cid, message.message_id)
            return

    # Topic-dependent sorting is skipped in non-forum groups.
    if message.content_type == "photo" and getattr(message, "media_group_id", None) and topics.get("pics"):
        queue_album(message)
        return

    if message.content_type == "photo" and topics.get("pics"):
        if thread_id == topics["pics"] and not message.caption:
            return
        if is_duplicate_media(cid, message):
            delete_message(cid, message.message_id)
            return
        delete_message(cid, message.message_id)
        try:
            bot.send_photo(cid, message.photo[-1].file_id, message_thread_id=topics["pics"])
        except Exception:
            log.exception("Photo routing failed")
        return

    if message.content_type == "video" and (topics.get("videos") or topics.get("long_videos")):
        target = topics["long_videos"] if (message.video.duration or 0) > 1200 and topics.get("long_videos") else (topics.get("videos") or topics.get("long_videos"))
        if thread_id == target and not message.caption:
            return
        if is_duplicate_media(cid, message):
            delete_message(cid, message.message_id)
            return
        delete_message(cid, message.message_id)
        try:
            bot.send_video(cid, message.video.file_id, message_thread_id=target)
        except Exception:
            log.exception("Video routing failed")
        return

    if message.content_type == "document" and topics.get("docs"):
        if thread_id == topics["docs"] and not message.caption:
            return
        if is_duplicate_media(cid, message):
            delete_message(cid, message.message_id)
            return
        delete_message(cid, message.message_id)
        try:
            bot.send_document(cid, message.document.file_id, message_thread_id=topics["docs"])
        except Exception:
            log.exception("Document routing failed")
        return

    special = [topics.get(k) for k in ("pics", "videos", "long_videos", "links", "docs") if topics.get(k)]
    if thread_id in special:
        delete_message(cid, message.message_id)
        if message.content_type == "text" and (message.text or "").strip():
            safe_send(cid, f"💬 {html.escape(sender)}: {html.escape(message.text)}", parse_mode="HTML")
        return

    if not admin and message.content_type == "text":
        clean = (message.text or "").strip().lower()
        key = (cid, uid)
        if clean and user_last_text.get(key) == clean:
            delete_message(cid, message.message_id)
            count = persistent_warning(cid, uid)
            if count >= 4:
                try:
                    bot.ban_chat_member(cid, uid)
                except Exception:
                    log.exception("Could not ban spam user")
                grp["warnings"][str(uid)] = 0
                save_db()
                safe_send(cid, f"{html.escape(sender)} banned after repeated spam.")
            else:
                safe_send(cid, f"{html.escape(sender)}, repeated message detected. Warning {count}/4.")
            return
        user_last_text[key] = clean

# ================= STARTUP =================
if __name__ == "__main__":
    save_db()
    log.info("Bhalu Multi-Group Bot started")
    while True:
        try:
            bot.infinity_polling(skip_pending=True, timeout=30, long_polling_timeout=30)
        except Exception:
            log.exception("Polling stopped; restarting in 5 seconds")
            time.sleep(5)
