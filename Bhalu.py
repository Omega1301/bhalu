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
from telebot.types import InputMediaPhoto

# ================= CONFIG =================
BOT_TOKEN = os.environ.get("BOT_TOKEN", "").strip()
if not BOT_TOKEN:
    raise RuntimeError("BOT_TOKEN environment variable is missing")

RENDER_URL = os.environ.get("RENDER_EXTERNAL_URL", "https://bhalu.onrender.com")
DB_FILE = Path(os.environ.get("DB_FILE", "groups_data.json"))
BACKUP_FILE = Path(str(DB_FILE) + ".bak")
ENV_OWNER_ID = int(os.environ.get("OWNER_ID", "0"))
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
        self.wfile.write(b"Bhalu Multi-Group SaaS is alive!")
    def log_message(self, *_):
        pass

def run_web():
    port = int(os.environ.get("PORT", "10000"))
    ThreadingHTTPServer(("0.0.0.0", port), HealthHandler).serve_forever()

def keep_alive():
    # This health ping does not guarantee that a free Render service stays awake.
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

def default_db():
    return {
        "owner_id": ENV_OWNER_ID,
        "groups": {
            "-1006060758703": {
                "title": "Crazy (Primary)", "expires_at": 4102444800,
                "topics": {"videos": 2, "pics": 48, "long_videos": 59, "links": 232, "docs": None},
                "seen_media": [], "seen_links": [], "warnings": {}, "flood_mutes": {}
            }
        }
    }

def normalize_db(data):
    if not isinstance(data, dict):
        data = default_db()
    data.setdefault("owner_id", ENV_OWNER_ID)
    if ENV_OWNER_ID:
        data["owner_id"] = ENV_OWNER_ID
    data.setdefault("groups", {})
    primary = default_db()["groups"]["-1006060758703"]
    data["groups"].setdefault("-1006060758703", primary)
    for group in data["groups"].values():
        group.setdefault("title", "Group")
        group.setdefault("expires_at", 0)
        group.setdefault("topics", {})
        for key in ("videos", "pics", "long_videos", "links", "docs"):
            group["topics"].setdefault(key, None)
        group.setdefault("seen_media", [])
        group.setdefault("seen_links", [])
        group.setdefault("warnings", {})
        group.setdefault("flood_mutes", {})
    return data

def load_db():
    for candidate in (DB_FILE, BACKUP_FILE):
        if candidate.exists():
            try:
                with candidate.open("r", encoding="utf-8") as f:
                    return normalize_db(json.load(f))
            except Exception as exc:
                log.exception("Database read failed for %s: %s", candidate, exc)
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
    return ENV_OWNER_ID or db.get("owner_id", 0)

def is_owner(user_id):
    return bool(user_id and get_owner_id() and int(user_id) == int(get_owner_id()))

def get_group(chat_id, title="Group"):
    cid = str(chat_id)
    with db_lock:
        if cid not in db["groups"]:
            db["groups"][cid] = {
                "title": title, "expires_at": 0,
                "topics": {"videos": None, "pics": None, "long_videos": None, "links": None, "docs": None},
                "seen_media": [], "seen_links": [], "warnings": {}, "flood_mutes": {}
            }
            save_db()
        elif title and title != "Group":
            db["groups"][cid]["title"] = title
        return db["groups"][cid]

def is_group_active(chat_id):
    return time.time() < float(get_group(chat_id).get("expires_at", 0) or 0)

# Runtime state
user_last_text = {}
active_transfers = {}
transfer_stats = {}
flood_events = {}
album_buffers = {}
album_timers = {}
album_lock = threading.RLock()

# ================= COMMON HELPERS =================
def safe_send(chat_id, text, **kwargs):
    try:
        return bot.send_message(chat_id, text, **kwargs)
    except Exception:
        log.exception("Could not send message to %s", chat_id)
        return None

def auto_delete(chat_id, message_id, delay=6):
    def task():
        time.sleep(delay)
        try:
            bot.delete_message(chat_id, message_id)
        except Exception:
            pass
    threading.Thread(target=task, daemon=True).start()

def is_admin(chat_id, user_id):
    if is_owner(user_id):
        return True
    try:
        member = bot.get_chat_member(chat_id, user_id)
        return member.status in ("creator", "administrator")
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
    raw = raw.strip().rstrip(".,;:!?)\\]")
    if not raw.lower().startswith(("http://", "https://")):
        raw = "https://" + raw
    from urllib.parse import urlparse, parse_qsl, urlencode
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

def is_invite_or_external_group_link(url):
    u = url.lower()
    return ("t.me/+" in u or "t.me/joinchat/" in u or "telegram.me/+" in u or "telegram.me/joinchat/" in u or "telegram.dog/+" in u)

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

# ================= OWNER / SUBSCRIPTION COMMANDS =================
@bot.message_handler(commands=["myid"])
def my_id_cmd(message):
    uid = message.from_user.id if message.from_user else 0
    tid = getattr(message, "message_thread_id", None)
    reply = safe_send(message.chat.id, f"Your User ID: `{uid}`\nChat ID: `{message.chat.id}`\nTopic ID: `{tid}`", parse_mode="Markdown", reply_to_message_id=message.message_id)
    if message.chat.type != "private":
        auto_delete(message.chat.id, message.message_id, 10)
        if reply: auto_delete(message.chat.id, reply.message_id, 10)

@bot.message_handler(commands=["setowner"])
def set_owner_cmd(message):
    current = get_owner_id()
    if current == 0:
        db["owner_id"] = message.from_user.id
        save_db()
        safe_send(message.chat.id, "Owner locked successfully.", reply_to_message_id=message.message_id)
    elif message.from_user and message.from_user.id == current:
        safe_send(message.chat.id, "You are already the owner.")
    else:
        safe_send(message.chat.id, "Owner is already configured.")

@bot.message_handler(commands=["activate"])
def activate_cmd(message):
    if not message.from_user or not is_owner(message.from_user.id): return
    parts = (message.text or "").split()
    try:
        if message.chat.type == "private":
            if len(parts) < 3: raise ValueError
            target, days = int(parts[1]), int(parts[2])
        else:
            target = message.chat.id
            days = int(parts[1]) if len(parts) > 1 else 30
        if days < 1: raise ValueError
    except ValueError:
        safe_send(message.chat.id, "Format: /activate <chat_id> <days> in DM, or /activate <days> in group")
        return
    if str(target) not in db["groups"] and len(db["groups"]) >= MAX_GROUPS:
        safe_send(message.chat.id, f"Group limit reached ({MAX_GROUPS}).")
        return
    title = message.chat.title if message.chat.type != "private" else f"Group {target}"
    grp = get_group(target, title)
    grp["expires_at"] = int(time.time()) + days * 86400
    save_db()
    safe_send(message.chat.id, f"Subscription activated for {html.escape(grp['title'])} ({target}) for {days} days.")

@bot.message_handler(commands=["deactivate"])
def deactivate_cmd(message):
    if not message.from_user or not is_owner(message.from_user.id): return
    parts = (message.text or "").split()
    try: target = int(parts[1]) if message.chat.type == "private" and len(parts) > 1 else message.chat.id
    except ValueError: return
    get_group(target)["expires_at"] = 0
    save_db()
    safe_send(message.chat.id, f"Subscription deactivated for {target}.")

@bot.message_handler(commands=["plan"])
def plan_cmd(message):
    if message.chat.type == "private": return
    grp = get_group(message.chat.id, message.chat.title or "Group")
    remain = grp.get("expires_at", 0) - time.time()
    safe_send(message.chat.id, f"Plan active: {remain/86400:.1f} days remaining." if remain > 0 else "Plan expired / inactive.")

@bot.message_handler(commands=["groups"])
def groups_cmd(message):
    if not message.from_user or not is_owner(message.from_user.id): return
    lines = ["Registered groups:"]
    for cid, grp in db["groups"].items():
        rem = grp.get("expires_at", 0) - time.time()
        lines.append(f"{grp.get('title','Group')} | {cid} | {'Active '+str(round(rem/86400,1))+'d' if rem>0 else 'Expired'}")
    safe_send(message.chat.id, "\n".join(lines))

# ================= TOPIC SETUP =================
@bot.message_handler(commands=["setpics", "setvideos", "setlong", "setlinks", "setdocs"])
def set_topic_cmd(message):
    if message.chat.type == "private" or not message.from_user: return
    cid = message.chat.id
    if not is_admin(cid, message.from_user.id): return
    if not is_group_active(cid):
        safe_send(cid, "Subscription inactive. Ask the owner to activate it.")
        return
    tid = getattr(message, "message_thread_id", None)
    if not tid:
        reply = safe_send(cid, "Run this command inside the relevant forum topic.")
        if reply: auto_delete(cid, reply.message_id, 6)
        return
    cmd = message.text.split()[0].split("@")[0].lstrip("/").lower()
    mapping = {"setpics":"pics", "setvideos":"videos", "setlong":"long_videos", "setlinks":"links", "setdocs":"docs"}
    grp = get_group(cid, message.chat.title or "Group")
    grp["topics"][mapping[cmd]] = tid
    save_db()
    reply = safe_send(cid, f"{mapping[cmd]} topic saved: {tid}")
    auto_delete(cid, message.message_id, 8)
    if reply: auto_delete(cid, reply.message_id, 8)

@bot.message_handler(commands=["setup"])
def setup_cmd(message):
    if message.chat.type == "private" or not message.from_user or not is_admin(message.chat.id, message.from_user.id): return
    grp = get_group(message.chat.id)
    topics = grp["topics"]
    lines = [f"Subscription: {'Active' if is_group_active(message.chat.id) else 'Inactive'}"]
    for key in ("pics", "videos", "long_videos", "links", "docs"):
        lines.append(f"{key}: {topics.get(key) or 'Not set (/set'+('long' if key=='long_videos' else key)+')'}")
    safe_send(message.chat.id, "\n".join(lines))

# ================= ADMIN TOOLS =================
@bot.message_handler(commands=["resetdb", "resetlinks"])
def reset_seen_cmd(message):
    if message.chat.type == "private" or not message.from_user or not is_admin(message.chat.id, message.from_user.id): return
    grp = get_group(message.chat.id)
    if message.text.split()[0].split("@")[0] == "/resetdb": grp["seen_media"] = []
    else: grp["seen_links"] = []
    save_db()
    safe_send(message.chat.id, "Duplicate memory cleared.")

@bot.message_handler(commands=["unban", "resetwarn"])
def reset_user_cmd(message):
    if message.chat.type == "private" or not message.from_user or not is_admin(message.chat.id, message.from_user.id) or not message.reply_to_message: return
    target = message.reply_to_message.from_user
    if not target: return
    grp = get_group(message.chat.id)
    grp.setdefault("warnings", {}).pop(str(target.id), None)
    save_db()
    try: bot.unban_chat_member(message.chat.id, target.id, only_if_banned=True)
    except Exception: pass
    safe_send(message.chat.id, "User warnings reset; unban attempted.")

@bot.message_handler(commands=["stoptransfer"])
def stop_transfer_cmd(message):
    if message.chat.type == "private" or not message.from_user or not is_admin(message.chat.id, message.from_user.id): return
    cid = message.chat.id
    if active_transfers.get(cid):
        active_transfers[cid] = False
        safe_send(cid, "Transfer stop requested.")
    else:
        safe_send(cid, "No transfer is running.")

@bot.message_handler(commands=["status"])
def status_cmd(message):
    if message.chat.type == "private" or not message.from_user or not is_admin(message.chat.id, message.from_user.id): return
    cid = message.chat.id
    grp = get_group(cid)
    st = transfer_stats.get(cid, {"sent":0,"skipped":0,"current":0,"end":0})
    safe_send(cid, f"Plan active: {is_group_active(cid)}\nTransfer active: {bool(active_transfers.get(cid))}\nProgress: {st['current']}/{st['end']}\nUnique media: {len(grp.get('seen_media',[]))}\nUnique links: {len(grp.get('seen_links',[]))}")

# ================= CHANNEL TRANSFER =================
@bot.message_handler(commands=["transfer"])
def transfer_cmd(message):
    if message.chat.type == "private" or not message.from_user or not is_admin(message.chat.id, message.from_user.id): return
    cid = message.chat.id
    if not is_group_active(cid):
        safe_send(cid, "Subscription inactive.")
        return
    if active_transfers.get(cid):
        safe_send(cid, "A transfer is already running.")
        return
    parts = (message.text or "").split()
    if len(parts) != 4:
        safe_send(cid, "Format: /transfer <channel_id> <start_id> <end_id>")
        return
    try: source, start, end = map(int, parts[1:])
    except ValueError:
        safe_send(cid, "Channel ID and message IDs must be numbers.")
        return
    if start < 1 or end < start or end-start > 20000:
        safe_send(cid, "Invalid range. Maximum 20,000 messages per transfer.")
        return
    topics = get_group(cid)["topics"]
    if not all(topics.get(k) for k in ("pics", "videos", "long_videos")):
        safe_send(cid, "Set /setpics, /setvideos and /setlong first.")
        return
    active_transfers[cid] = True
    transfer_stats[cid] = {"sent":0,"skipped":0,"current":start,"end":end}
    safe_send(cid, f"Bulk transfer started: {source}, {start}-{end}")
    def worker():
        for mid in range(start, end+1):
            if not active_transfers.get(cid): break
            transfer_stats[cid]["current"] = mid
            temp = None
            try:
                temp = bot.forward_message(cid, source, mid, disable_notification=True)
                if temp.content_type in ("photo", "video"):
                    if is_duplicate_media(cid, temp):
                        transfer_stats[cid]["skipped"] += 1
                    else:
                        if temp.content_type == "photo":
                            bot.send_photo(cid, temp.photo[-1].file_id, message_thread_id=topics["pics"], disable_notification=True)
                        else:
                            tid = topics["long_videos"] if (temp.video.duration or 0) > 1200 else topics["videos"]
                            bot.send_video(cid, temp.video.file_id, message_thread_id=tid, disable_notification=True)
                        transfer_stats[cid]["sent"] += 1
                    delete_message(cid, temp.message_id)
                time.sleep(1.2)
            except telebot.apihelper.ApiTelegramException as exc:
                if getattr(exc, "error_code", None) == 429:
                    try: time.sleep(int(exc.result_json.get("parameters", {}).get("retry_after", 15)) + 1)
                    except Exception: time.sleep(15)
                else:
                    log.warning("Transfer message %s failed: %s", mid, exc)
                    if temp: delete_message(cid, temp.message_id)
                    time.sleep(0.5)
            except Exception:
                log.exception("Transfer message %s failed", mid)
                if temp: delete_message(cid, temp.message_id)
                time.sleep(0.5)
        active_transfers[cid] = False
        st = transfer_stats[cid]
        safe_send(cid, f"Transfer finished/stopped. Sent: {st['sent']} | Duplicates: {st['skipped']} | Last ID: {st['current']}")
    threading.Thread(target=worker, daemon=True).start()

# ================= PRIVATE CHANNEL DETECTOR =================
@bot.message_handler(chat_types=["private"], content_types=["video", "photo", "document", "text", "animation", "audio"])
def dm_detector(message):
    fc = getattr(message, "forward_from_chat", None)
    mid = getattr(message, "forward_from_message_id", None)
    if fc and fc.type == "channel" and mid:
        safe_send(message.chat.id, f"Channel detected: {fc.title}\nChannel ID: `{fc.id}`\nLast message ID: `{mid}`\nUse in group: `/transfer {fc.id} 1 {mid}`", parse_mode="Markdown")
    else:
        safe_send(message.chat.id, "Bhalu bot\n/myid: show IDs\nForward a channel post here to get transfer details.")

# ================= ALBUM HANDLING =================
def flush_album(key):
    with album_lock:
        items = album_buffers.pop(key, [])
        album_timers.pop(key, None)
    if not items: return
    chat_id = key[0]
    grp = get_group(chat_id)
    topic_id = grp["topics"].get("pics")
    if not topic_id or not is_group_active(chat_id):
        return
    unique = []
    for msg in items:
        if is_duplicate_media(chat_id, msg):
            delete_message(chat_id, msg.message_id)
        else:
            unique.append(msg)
    if not unique: return
    for msg in unique: delete_message(chat_id, msg.message_id)
    try:
        media = [InputMediaPhoto(msg.photo[-1].file_id) for msg in unique[:10]]
        if media:
            bot.send_media_group(chat_id, media, message_thread_id=topic_id)
    except Exception:
        log.exception("Album forwarding failed")
        # Fallback sends individual images without captions.
        for msg in unique:
            try: bot.send_photo(chat_id, msg.photo[-1].file_id, message_thread_id=topic_id)
            except Exception: log.exception("Album fallback photo failed")

def queue_album(message):
    key = (message.chat.id, message.media_group_id)
    with album_lock:
        album_buffers.setdefault(key, []).append(message)
        old = album_timers.get(key)
        if old: old.cancel()
        timer = threading.Timer(ALBUM_WAIT_SECONDS, flush_album, args=(key,))
        timer.daemon = True
        album_timers[key] = timer
        timer.start()

# ================= MAIN GROUP MODERATION / SORTER =================
@bot.message_handler(func=lambda m: m.chat.type in ("group", "supergroup"), content_types=["text", "photo", "video", "audio", "document", "sticker", "voice", "video_note", "animation", "location", "contact", "poll", "forum_topic_created", "forum_topic_edited"])
def manage_group(message):
    if not message.from_user or message.from_user.is_bot: return
    cid = message.chat.id
    if not is_group_active(cid): return
    if message.content_type in ("forum_topic_created", "forum_topic_edited"): return
    uid = message.from_user.id
    admin = is_admin(cid, uid)
    grp = get_group(cid, message.chat.title or "Group")
    topics = grp["topics"]
    thread_id = getattr(message, "message_thread_id", None)
    sender = message.from_user.first_name or "Member"

    # Persisted temporary flood mute state
    mute_until = float(grp.setdefault("flood_mutes", {}).get(str(uid), 0) or 0)
    if not admin and mute_until > time.time():
        delete_message(cid, message.message_id)
        return
    elif mute_until and mute_until <= time.time():
        grp["flood_mutes"].pop(str(uid), None)
        save_db()

    # Flood control: 7 messages within 8 seconds -> delete current and temporary mute.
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
            try: bot.restrict_chat_member(cid, uid, until_date=int(now + FLOOD_MUTE_SECONDS), can_send_messages=False)
            except Exception: log.warning("Could not mute flood user %s in %s", uid, cid)
            safe_send(cid, f"Flood protection: {html.escape(sender)} muted for {FLOOD_MUTE_SECONDS} seconds.", message_thread_id=thread_id)
            q.clear()
            return

    # All URLs from non-admins are prohibited. External Telegram invite links are explicitly covered.
    urls = message_urls(message)
    if urls and not admin:
        delete_message(cid, message.message_id)
        count = persistent_warning(cid, uid)
        safe_send(cid, f"{html.escape(sender)}, links are allowed for admins only. Warning {count}.", message_thread_id=thread_id)
        return

    # Admin links are routed to the configured Links topic, duplicates suppressed.
    if urls and admin and topics.get("links"):
        raw = message.text or message.caption or ""
        if not mark_link_seen(cid, urls):
            if raw:
                safe_send(cid, html.escape(raw), message_thread_id=topics["links"], disable_web_page_preview=False, parse_mode="HTML")
        if message.content_type == "text":
            delete_message(cid, message.message_id)
            return

    # Albums are collected and re-sent together without captions.
    if message.content_type == "photo" and getattr(message, "media_group_id", None) and topics.get("pics"):
        queue_album(message)
        return

    # Single photo routing, caption removed.
    if message.content_type == "photo" and topics.get("pics"):
        if thread_id == topics["pics"] and not message.caption: return
        if is_duplicate_media(cid, message):
            delete_message(cid, message.message_id)
            return
        delete_message(cid, message.message_id)
        try: bot.send_photo(cid, message.photo[-1].file_id, message_thread_id=topics["pics"])
        except Exception: log.exception("Photo routing failed")
        return

    # Video routing, caption removed.
    if message.content_type == "video" and (topics.get("videos") or topics.get("long_videos")):
        target = topics["long_videos"] if (message.video.duration or 0) > 1200 and topics.get("long_videos") else (topics.get("videos") or topics.get("long_videos"))
        if thread_id == target and not message.caption: return
        if is_duplicate_media(cid, message):
            delete_message(cid, message.message_id)
            return
        delete_message(cid, message.message_id)
        try: bot.send_video(cid, message.video.file_id, message_thread_id=target)
        except Exception: log.exception("Video routing failed")
        return

    # Documents (including PDFs) go to Documents topic, caption removed.
    if message.content_type == "document" and topics.get("docs"):
        if thread_id == topics["docs"] and not message.caption: return
        if is_duplicate_media(cid, message):
            delete_message(cid, message.message_id)
            return
        delete_message(cid, message.message_id)
        try: bot.send_document(cid, message.document.file_id, message_thread_id=topics["docs"])
        except Exception: log.exception("Document routing failed")
        return

    # Keep ordinary chat out of configured media/link/document topics.
    special = [topics.get(k) for k in ("pics", "videos", "long_videos", "links", "docs") if topics.get(k)]
    if thread_id in special:
        delete_message(cid, message.message_id)
        if message.content_type == "text" and (message.text or "").strip():
            safe_send(cid, f"💬 {html.escape(sender)}: {html.escape(message.text)}", parse_mode="HTML")
        return

    # Repeated identical text: persistent warnings; ban on 4th repeat.
    if not admin and message.content_type == "text":
        clean = (message.text or "").strip().lower()
        key = (cid, uid)
        if clean and user_last_text.get(key) == clean:
            delete_message(cid, message.message_id)
            count = persistent_warning(cid, uid)
            if count >= 4:
                try: bot.ban_chat_member(cid, uid)
                except Exception: log.exception("Could not ban spam user")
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
