import os
import re
import json
import time
import threading
import urllib.request
import urllib.parse
from http.server import HTTPServer, BaseHTTPRequestHandler
import telebot

BOT_TOKEN = os.environ.get("BOT_TOKEN", "9046829605:AAHLzlSQjYiVQBM553q6rPr_BCR2G35nqsk")
RENDER_URL = os.environ.get("RENDER_EXTERNAL_URL", "https://bhalu.onrender.com")
DB_FILE = "groups_data.json"

# Optional: Set OWNER_ID in Render Environment Variables, or run /setowner once in Telegram
ENV_OWNER_ID = int(os.environ.get("OWNER_ID", "0"))

class HealthHandler(BaseHTTPRequestHandler):
    def do_GET(self):
        self.send_response(200)
        self.end_headers()
        self.wfile.write(b"Bhalu Multi-Group SaaS is alive!")
    def log_message(self, format, *args):
        pass

def run_web():
    port = int(os.environ.get("PORT", 10000))
    server = HTTPServer(("0.0.0.0", port), HealthHandler)
    server.serve_forever()

def keep_alive():
    """Pings Render URL every 5 mins so the free instance never sleeps."""
    while True:
        time.sleep(300)
        try:
            urllib.request.urlopen(RENDER_URL, timeout=10)
        except Exception:
            pass

threading.Thread(target=run_web, daemon=True).start()
threading.Thread(target=keep_alive, daemon=True).start()
time.sleep(15)

bot = telebot.TeleBot(BOT_TOKEN)
bot.remove_webhook()
time.sleep(2)

# --- MULTI-GROUP DATABASE ---
def default_db():
    return {
        "owner_id": ENV_OWNER_ID,
        "groups": {
            # Pre-configured Primary Group (Lifetime Active)
            "-1006060758703": {
                "title": "Crazy (Primary)",
                "expires_at": 4102444800,  # Year 2100
                "topics": {
                    "videos": 2,
                    "pics": 48,
                    "long_videos": 59,
                    "links": 232
                },
                "seen_media": [],
                "seen_links": []
            }
        }
    }

def load_db():
    if os.path.exists(DB_FILE):
        try:
            with open(DB_FILE, "r") as f:
                data = json.load(f)
                if ENV_OWNER_ID:
                    data["owner_id"] = ENV_OWNER_ID
                return data
        except Exception:
            pass
    return default_db()

db_lock = threading.Lock()
db = load_db()

def save_db():
    with db_lock:
        try:
            with open(DB_FILE, "w") as f:
                json.dump(db, f)
        except Exception:
            pass

def get_owner_id():
    return ENV_OWNER_ID or db.get("owner_id", 0)

def is_owner(user_id):
    oid = get_owner_id()
    return oid != 0 and user_id == oid

def get_group(chat_id, title="Group"):
    cid = str(chat_id)
    if cid not in db["groups"]:
        db["groups"][cid] = {
            "title": title,
            "expires_at": 0,
            "topics": {
                "videos": None,
                "pics": None,
                "long_videos": None,
                "links": None
            },
            "seen_media": [],
            "seen_links": []
        }
        save_db()
    elif title and title != "Group":
        db["groups"][cid]["title"] = title
    return db["groups"][cid]

def is_group_active(chat_id):
    grp = get_group(chat_id)
    return time.time() < grp.get("expires_at", 0)

# Per-group runtime state
user_last_text = {}    # (chat_id, user_id) -> str
user_spam_count = {}   # (chat_id, user_id) -> int
active_transfers = {}  # chat_id -> bool
transfer_stats = {}    # chat_id -> dict

LANG_ALIASES = {
    "hindi": "hi", "hi": "hi",
    "english": "en", "en": "en", "eng": "en",
    "punjabi": "pa", "pa": "pa",
    "urdu": "ur", "ur": "ur",
    "spanish": "es", "es": "es",
    "french": "fr", "fr": "fr",
    "german": "de", "de": "de",
    "russian": "ru", "ru": "ru",
    "arabic": "ar", "ar": "ar",
    "bengali": "bn", "bn": "bn",
    "tamil": "ta", "ta": "ta",
    "telugu": "te", "te": "te",
    "marathi": "mr", "mr": "mr",
    "gujarati": "gu", "gu": "gu"
}

def translate_text(text, target_lang="hi"):
    code = LANG_ALIASES.get(target_lang.lower().strip(), target_lang.lower().strip())
    url = (
        "https://translate.googleapis.com/translate_a/single?client=gtx&sl=auto&tl="
        + urllib.parse.quote(code)
        + "&dt=t&q="
        + urllib.parse.quote(text)
    )
    req = urllib.request.Request(url, headers={"User-Agent": "Mozilla/5.0"})
    with urllib.request.urlopen(req, timeout=10) as resp:
        data = json.loads(resp.read().decode("utf-8"))
        translated = "".join(part[0] for part in data[0] if part[0])
        detected_src = data[2] if len(data) > 2 else "auto"
        return translated, detected_src, code

# --- MEDIA FINGERPRINT & DUPLICATE CHECK (PER GROUP) ---
def get_media_keys(msg):
    keys = []
    if msg.content_type == 'video' and msg.video:
        v = msg.video
        keys.append(f"uid:{v.file_unique_id}")
        if v.duration and v.file_size:
            keys.append(f"v_exact:{v.duration}:{v.file_size}:{v.width}x{v.height}")
            approx_kb = round((v.file_size / 1024) / 150)
            keys.append(f"v_fuzzy:{v.duration}:{v.width}x{v.height}:{approx_kb}")
    elif msg.content_type == 'photo' and msg.photo:
        p = msg.photo[-1]
        keys.append(f"uid:{p.file_unique_id}")
        if p.file_size:
            keys.append(f"p_exact:{p.file_size}:{p.width}x{p.height}")
            approx_kb = round((p.file_size / 1024) / 25)
            keys.append(f"p_fuzzy:{p.width}x{p.height}:{approx_kb}")
    return keys

def is_duplicate_media_and_mark(chat_id, msg):
    grp = get_group(chat_id)
    seen_set = set(grp.get("seen_media", []))
    keys = get_media_keys(msg)
    if any(k in seen_set for k in keys):
        return True
    for k in keys:
        if k not in seen_set:
            grp["seen_media"].append(k)
    save_db()
    return False

# --- LINK EXTRACTION, REFERRAL STRIPPING & DUPLICATE CHECK (PER GROUP) ---
URL_REGEX = re.compile(
    r'(?:https?://|www\.|(?:t\.me|telegram\.me|telegram\.dog)/)[^\s<>"\'\)\]]+',
    re.IGNORECASE
)

def extract_urls(message):
    text = message.text or message.caption or ""
    entities = message.entities or message.caption_entities or []
    found = []

    for ent in entities:
        if ent.type == 'url':
            found.append(text[ent.offset:ent.offset + ent.length])
        elif ent.type == 'text_link' and getattr(ent, 'url', None):
            found.append(ent.url)

    for match in URL_REGEX.findall(text):
        if match not in found:
            found.append(match)

    return found

def normalize_url(raw_url):
    u = raw_url.strip().rstrip('.,;:!?)')
    if not u.lower().startswith(('http://', 'https://')):
        u = 'https://' + u

    parsed = urllib.parse.urlparse(u)
    netloc = parsed.netloc.lower()
    if netloc.startswith('www.'):
        netloc = netloc[4:]
    if netloc in ('telegram.me', 'telegram.dog'):
        netloc = 't.me'

    path = parsed.path.rstrip('/')

    if netloc == 't.me':
        return f"t.me{path.lower()}"

    if parsed.query:
        q_params = urllib.parse.parse_qsl(parsed.query, keep_blank_values=False)
        ignore_keys = {'ref', 'refer', 'referral', 'start', 'utm_source', 'utm_medium', 'utm_campaign', 'fbclid', 'igshid'}
        filtered = [(k.lower(), v) for k, v in q_params if k.lower() not in ignore_keys]
        filtered.sort()
        query_str = urllib.parse.urlencode(filtered)
        return f"{netloc}{path}?{query_str}" if query_str else f"{netloc}{path}"

    return f"{netloc}{path}"

def is_duplicate_link_and_mark(chat_id, urls):
    grp = get_group(chat_id)
    seen_set = set(grp.get("seen_links", []))
    norm_keys = [normalize_url(u) for u in urls if u.strip()]
    if not norm_keys:
        return False

    if any(k in seen_set for k in norm_keys):
        return True

    for k in norm_keys:
        if k not in seen_set:
            grp["seen_links"].append(k)
    save_db()
    return False

def is_admin(chat_id, user_id):
    if is_owner(user_id):
        return True
    try:
        member = bot.get_chat_member(chat_id, user_id)
        return member.status in ['creator', 'administrator']
    except Exception:
        return False

def auto_delete(chat_id, message_id, delay=6):
    def task():
        time.sleep(delay)
        try:
            bot.delete_message(chat_id, message_id)
        except Exception:
            pass
    threading.Thread(target=task, daemon=True).start()

# ==========================================
# OWNER & SUBSCRIPTION COMMANDS
# ==========================================

@bot.message_handler(commands=['myid'])
def my_id_cmd(message):
    reply = bot.reply_to(
        message,
        f"👤 **Your User ID:** `{message.from_user.id}`\n"
        f"💬 **Chat ID:** `{message.chat.id}`\n"
        f"🧵 **Topic ID:** `{message.message_thread_id}`",
        parse_mode="Markdown"
    )
    if message.chat.type != 'private':
        auto_delete(message.chat.id, message.message_id, 10)
        auto_delete(message.chat.id, reply.message_id, 10)

@bot.message_handler(commands=['setowner'])
def set_owner_cmd(message):
    current_owner = get_owner_id()
    if current_owner == 0:
        db["owner_id"] = message.from_user.id
        save_db()
        bot.reply_to(
            message,
            f"👑 **Owner Locked!**\nUser ID `{message.from_user.id}` ab Bhalu ka permanent Owner hai.",
            parse_mode="Markdown"
        )
    elif message.from_user.id == current_owner:
        bot.reply_to(message, "✅ Aap pehle se Bhalu ke Owner hain.")
    else:
        bot.reply_to(message, "❌ Owner pehle se set hai!")

@bot.message_handler(commands=['activate'])
def activate_group_cmd(message):
    if not is_owner(message.from_user.id):
        return

    parts = message.text.split()
    target_chat_id = None
    days = 30

    if message.chat.type == 'private':
        if len(parts) < 3:
            bot.reply_to(message, "❌ DM Format:\n`/activate <chat_id> <days>`", parse_mode="Markdown")
            return
        try:
            target_chat_id = int(parts[1])
            days = int(parts[2])
        except ValueError:
            bot.reply_to(message, "❌ Chat ID aur Days numbers hone chahiye.")
            return
    else:
        target_chat_id = message.chat.id
        if len(parts) >= 2:
            try:
                days = int(parts[1])
            except ValueError:
                bot.reply_to(message, "❌ Days number hona chahiye (e.g., `/activate 30`).", parse_mode="Markdown")
                return

    title = message.chat.title if message.chat.type != 'private' else f"Group {target_chat_id}"
    grp = get_group(target_chat_id, title)
    grp["expires_at"] = int(time.time()) + (days * 86400)
    save_db()

    bot.reply_to(
        message,
        f"✅ **Subscription Activated!**\n"
        f"• Group: `{grp['title']}` (`{target_chat_id}`)\n"
        f"• Validity: **{days} Days**\n\n"
        f"Ab group ke topics mein jaake `/setpics`, `/setvideos`, `/setlong`, `/setlinks` chala dein.",
        parse_mode="Markdown"
    )

@bot.message_handler(commands=['deactivate'])
def deactivate_group_cmd(message):
    if not is_owner(message.from_user.id):
        return

    parts = message.text.split()
    target_chat_id = message.chat.id if message.chat.type != 'private' else None
    if len(parts) >= 2:
        try:
            target_chat_id = int(parts[1])
        except ValueError:
            pass

    if not target_chat_id:
        bot.reply_to(message, "❌ Group mein `/deactivate` likhein ya DM mein `/deactivate <chat_id>`.", parse_mode="Markdown")
        return

    grp = get_group(target_chat_id)
    grp["expires_at"] = 0
    save_db()
    bot.reply_to(message, f"🛑 Group `{target_chat_id}` ka subscription band kar diya gaya hai.", parse_mode="Markdown")

@bot.message_handler(commands=['plan'])
def plan_status_cmd(message):
    if message.chat.type == 'private':
        return
    grp = get_group(message.chat.id, message.chat.title or "Group")
    rem_sec = grp.get("expires_at", 0) - time.time()
    if rem_sec <= 0:
        bot.reply_to(message, "🔒 **Plan Expired / Inactive!**\nBot activate karne ke liye Owner se contact karein.", parse_mode="Markdown")
    else:
        rem_days = round(rem_sec / 86400, 1)
        bot.reply_to(message, f"✅ **Plan Active:** `{rem_days} days` baaki hain.", parse_mode="Markdown")

@bot.message_handler(commands=['groups'])
def list_groups_cmd(message):
    if not is_owner(message.from_user.id):
        return
    if not db["groups"]:
        bot.reply_to(message, "ℹ️ Abhi koi group registered nahi hai.")
        return

    lines = ["📋 **Registered Client Groups:**\n"]
    now = time.time()
    for cid, g in db["groups"].items():
        rem = g.get("expires_at", 0) - now
        status = f"✅ {round(rem/86400, 1)}d left" if rem > 0 else "❌ Expired"
        lines.append(f"• **{g.get('title', 'Group')}**\n  ID: `{cid}` | {status}")
    bot.reply_to(message, "\n".join(lines), parse_mode="Markdown")

# ==========================================
# PER-GROUP TOPIC SETUP COMMANDS
# ==========================================

@bot.message_handler(commands=['setpics', 'setvideos', 'setlong', 'setlinks'])
def set_topic_cmd(message):
    if message.chat.type == 'private':
        return
    chat_id = message.chat.id
    if not is_admin(chat_id, message.from_user.id):
        return
    if not is_group_active(chat_id):
        bot.reply_to(message, "🔒 Pehle Owner se `/activate` karwayein!", parse_mode="Markdown")
        return

    tid = message.message_thread_id
    if not tid:
        msg = bot.reply_to(message, "⚠️ Yeh command **General** mein nahi, us specific **Topic** ke andar jaake likhein!")
        auto_delete(chat_id, msg.message_id, 6)
        return

    cmd = message.text.split()[0].lstrip("/").split("@")[0].lower()
    mapping = {
        "setpics": ("pics", "Pics 📸"),
        "setvideos": ("videos", "Videos 🎬"),
        "setlong": ("long_videos", "Long Videos 🎞️"),
        "setlinks": ("links", "Links 🔗")
    }
    key, label = mapping[cmd]
    grp = get_group(chat_id, message.chat.title or "Group")
    grp["topics"][key] = tid
    save_db()

    reply = bot.reply_to(message, f"✅ **{label}** topic set ho gaya! (Topic ID: `{tid}`)", parse_mode="Markdown")
    auto_delete(chat_id, message.message_id, 8)
    auto_delete(chat_id, reply.message_id, 8)

@bot.message_handler(commands=['setup'])
def setup_check_cmd(message):
    if message.chat.type == 'private':
        return
    chat_id = message.chat.id
    if not is_admin(chat_id, message.from_user.id):
        return

    grp = get_group(chat_id, message.chat.title or "Group")
    t = grp["topics"]
    active_str = "✅ Active" if is_group_active(chat_id) else "❌ Inactive (Owner se /activate karwayein)"
    text = (
        f"⚙️ **Group Setup Status**\n"
        f"• Subscription: {active_str}\n"
        f"• Pics Topic: `{t.get('pics') or 'Not Set (/setpics)'}`\n"
        f"• Videos Topic: `{t.get('videos') or 'Not Set (/setvideos)'}`\n"
        f"• Long Videos Topic: `{t.get('long_videos') or 'Not Set (/setlong)'}`\n"
        f"• Links Topic: `{t.get('links') or 'Not Set (/setlinks)'}`"
    )
    bot.reply_to(message, text, parse_mode="Markdown")

# ==========================================
# TRANSLATION, DM DETECTOR & ADMIN TOOLS
# ==========================================

@bot.message_handler(commands=['tr', 'translate', 'hindi', 'english', 'en'])
def handle_translation_cmd(message):
    if message.chat.type != 'private' and not is_group_active(message.chat.id):
        return

    parts = (message.text or "").split(maxsplit=2)
    cmd = parts[0].lstrip("/").split("@")[0].lower()

    target_lang = "hi"
    direct_text = ""

    if cmd == "hindi":
        target_lang = "hi"
        direct_text = " ".join(parts[1:]) if len(parts) > 1 else ""
    elif cmd in ["english", "en"]:
        target_lang = "en"
        direct_text = " ".join(parts[1:]) if len(parts) > 1 else ""
    else:
        if len(parts) == 2:
            if parts[1].lower() in LANG_ALIASES or len(parts[1]) == 2:
                target_lang = parts[1]
            else:
                direct_text = parts[1]
        elif len(parts) >= 3:
            if parts[1].lower() in LANG_ALIASES or len(parts[1]) == 2:
                target_lang = parts[1]
                direct_text = parts[2]
            else:
                direct_text = " ".join(parts[1:])

    source_text = ""
    if message.reply_to_message:
        source_text = message.reply_to_message.text or message.reply_to_message.caption or ""
    if not source_text:
        source_text = direct_text

    if not source_text.strip():
        msg = bot.reply_to(
            message,
            "ℹ️ Kisi message par reply karke `/tr`, `/hindi`, `/english` ya `/tr punjabi` likho!",
            parse_mode="Markdown"
        )
        auto_delete(message.chat.id, msg.message_id, 6)
        return

    try:
        translated, src_code, dst_code = translate_text(source_text, target_lang)
        bot.reply_to(
            message,
            f"🌐 **Translated ({src_code.upper()} → {dst_code.upper()}):**\n{translated}",
            parse_mode="Markdown"
        )
    except Exception:
        err = bot.reply_to(message, "⚠️ Translation failed, thodi der baad try karein.")
        auto_delete(message.chat.id, err.message_id, 5)

@bot.message_handler(chat_types=['private'], content_types=['video', 'photo', 'document', 'text', 'animation', 'audio'])
def dm_forward_detector(message):
    f_chat = getattr(message, 'forward_from_chat', None)
    f_msg_id = getattr(message, 'forward_from_message_id', None)
    if f_chat and f_chat.type == 'channel' and f_msg_id:
        bot.reply_to(
            message,
            f"✅ **Channel Detected!**\n"
            f"• Channel Name: `{f_chat.title}`\n"
            f"• Channel ID: `{f_chat.id}`\n"
            f"• Last Message ID: `{f_msg_id}`\n\n"
            f"Apne group mein jaakar yeh command bhej do:\n"
            f"`/transfer {f_chat.id} 1 {f_msg_id}`",
            parse_mode="Markdown"
        )
    else:
        bot.reply_to(
            message,
            "👋 **Bhalu Multi-Group Bot**\n"
            "• Apni ID dekhne ke liye: `/myid`\n"
            "• Owner banne ke liye (first time): `/setowner`\n"
            "• Channel ki aakhiri post forward karein ID nikalne ke liye.",
            parse_mode="Markdown"
        )

@bot.message_handler(commands=['resetdb'])
def reset_db_cmd(message):
    if message.chat.type == 'private' or not is_admin(message.chat.id, message.from_user.id):
        return
    grp = get_group(message.chat.id)
    grp["seen_media"] = []
    save_db()
    bot.reply_to(message, "🧹 Is group ki media duplicate memory saaf kar di gayi hai!")

@bot.message_handler(commands=['resetlinks'])
def reset_links_cmd(message):
    if message.chat.type == 'private' or not is_admin(message.chat.id, message.from_user.id):
        return
    grp = get_group(message.chat.id)
    grp["seen_links"] = []
    save_db()
    bot.reply_to(message, "🧹 Is group ki links duplicate memory saaf kar di gayi hai!")

@bot.message_handler(commands=['unban', 'resetwarn'])
def reset_user(message):
    if message.chat.type == 'private' or not is_admin(message.chat.id, message.from_user.id):
        return
    if message.reply_to_message:
        target_id = message.reply_to_message.from_user.id
        key = (message.chat.id, target_id)
        user_spam_count[key] = 0
        user_last_text.pop(key, None)
        try:
            bot.unban_chat_member(message.chat.id, target_id, only_if_banned=True)
            msg = bot.reply_to(message, "✅ User ki spam warnings reset aur unban kar diya gaya.")
            auto_delete(message.chat.id, msg.message_id, 5)
        except Exception:
            pass

@bot.message_handler(commands=['stoptransfer'])
def stop_transfer_cmd(message):
    if message.chat.type == 'private' or not is_admin(message.chat.id, message.from_user.id):
        return
    cid = message.chat.id
    if active_transfers.get(cid):
        active_transfers[cid] = False
        save_db()
        bot.reply_to(message, "🛑 Is group ka bulk transfer roka ja raha hai...")
    else:
        bot.reply_to(message, "ℹ️ Abhi koi transfer nahi chal raha hai.")

@bot.message_handler(commands=['status'])
def transfer_status_cmd(message):
    if message.chat.type == 'private' or not is_admin(message.chat.id, message.from_user.id):
        return
    cid = message.chat.id
    grp = get_group(cid)
    st = transfer_stats.get(cid, {"sent": 0, "skipped": 0, "current": 0, "end": 0})
    status_text = (
        f"📊 **Group Status**\n"
        f"• Plan Active: {'✅ Haan' if is_group_active(cid) else '❌ Nahi'}\n"
        f"• Transfer Active: {'✅ Haan' if active_transfers.get(cid) else '❌ Nahi'}\n"
        f"• Progress: `{st['current']} / {st['end']}`\n"
        f"• Saved Unique Media: `{len(grp.get('seen_media', []))}`\n"
        f"• Saved Unique Links: `{len(grp.get('seen_links', []))}`"
    )
    bot.reply_to(message, status_text, parse_mode="Markdown")

@bot.message_handler(commands=['transfer'])
def start_transfer_cmd(message):
    if message.chat.type == 'private':
        return
    chat_id = message.chat.id
    if not is_admin(chat_id, message.from_user.id):
        return
    if not is_group_active(chat_id):
        bot.reply_to(message, "🔒 Group subscription active nahi hai! Owner se `/activate` karwayein.", parse_mode="Markdown")
        return

    if active_transfers.get(chat_id):
        bot.reply_to(message, "⚠️ Ek transfer pehle se chal raha hai! Pehle `/stoptransfer` karein.", parse_mode="Markdown")
        return

    grp = get_group(chat_id)
    topics = grp["topics"]
    if not (topics.get("pics") and topics.get("videos") and topics.get("long_videos")):
        bot.reply_to(
            message,
            "⚠️ Pehle topics set karein (`/setpics`, `/setvideos`, `/setlong`). `/setup` se check karein.",
            parse_mode="Markdown"
        )
        return

    parts = message.text.split()
    if len(parts) != 4:
        bot.reply_to(
            message,
            "❌ Sahi format:\n`/transfer <channel_id> <start_id> <end_id>`",
            parse_mode="Markdown"
        )
        return

    try:
        source_channel = int(parts[1])
        start_id = int(parts[2])
        end_id = int(parts[3])
    except ValueError:
        bot.reply_to(message, "❌ Channel ID, Start ID aur End ID sirf numbers hone chahiye.")
        return

    active_transfers[chat_id] = True
    transfer_stats[chat_id] = {"sent": 0, "skipped": 0, "current": start_id, "end": end_id}
    bot.reply_to(
        message,
        f"🚀 **Bulk Transfer Shuru!**\n"
        f"• Source: `{source_channel}`\n"
        f"• Range: `{start_id}` se `{end_id}`\n"
        f"• Duplicate Filter & Anti-Sleep: **ON**",
        parse_mode="Markdown"
    )

    def worker():
        pics_tid = topics["pics"]
        vids_tid = topics["videos"]
        long_tid = topics["long_videos"]

        for msg_id in range(start_id, end_id + 1):
            if not active_transfers.get(chat_id):
                break
            transfer_stats[chat_id]["current"] = msg_id
            try:
                temp_msg = bot.forward_message(chat_id, source_channel, msg_id, disable_notification=True)
                try:
                    bot.delete_message(chat_id, temp_msg.message_id)
                except Exception:
                    pass

                if temp_msg.content_type == 'video':
                    if is_duplicate_media_and_mark(chat_id, temp_msg):
                        transfer_stats[chat_id]["skipped"] += 1
                    else:
                        fid = temp_msg.video.file_id
                        duration = temp_msg.video.duration or 0
                        target_tid = long_tid if duration > 1200 else vids_tid
                        bot.send_video(chat_id, fid, message_thread_id=target_tid, disable_notification=True)
                        transfer_stats[chat_id]["sent"] += 1
                        time.sleep(3.5)

                elif temp_msg.content_type == 'photo':
                    if is_duplicate_media_and_mark(chat_id, temp_msg):
                        transfer_stats[chat_id]["skipped"] += 1
                    else:
                        fid = temp_msg.photo[-1].file_id
                        bot.send_photo(chat_id, fid, message_thread_id=pics_tid, disable_notification=True)
                        transfer_stats[chat_id]["sent"] += 1
                        time.sleep(3.0)

                else:
                    time.sleep(0.4)

            except telebot.apihelper.ApiTelegramException as e:
                if e.error_code == 429:
                    retry_after = int(e.result_json.get("parameters", {}).get("retry_after", 15))
                    time.sleep(retry_after + 2)
                else:
                    time.sleep(0.3)
            except Exception:
                time.sleep(0.5)

        save_db()
        was_stopped = not active_transfers.get(chat_id)
        active_transfers[chat_id] = False
        st = transfer_stats[chat_id]
        summary = (
            f"{'🛑 **Transfer Roka Gaya**' if was_stopped else '✅ **Bulk Transfer Poora Hua!**'}\n"
            f"• Unique Sent: `{st['sent']}`\n"
            f"• Duplicates Blocked: `{st['skipped']}`\n"
            f"• Last ID Reached: `{st['current']}`"
        )
        try:
            bot.send_message(chat_id, summary, parse_mode="Markdown")
        except Exception:
            pass

    threading.Thread(target=worker, daemon=True).start()

# ==========================================
# MAIN MULTI-GROUP AUTO-SORTER & FILTER
# ==========================================

@bot.message_handler(func=lambda message: message.chat.type in ['group', 'supergroup'], content_types=[
    'text', 'photo', 'video', 'audio', 'document', 'sticker', 'voice',
    'video_note', 'animation', 'location', 'contact', 'poll',
    'forum_topic_created', 'forum_topic_edited'
])
def manage_group(message):
    if message.from_user and message.from_user.is_bot:
        return

    chat_id = message.chat.id
    # Subscription Lock: Inactive groups mein bot kaam nahi karega
    if not is_group_active(chat_id):
        return

    if message.content_type in ['forum_topic_created', 'forum_topic_edited']:
        return

    thread_id = message.message_thread_id
    user = message.from_user
    user_id = user.id
    sender_name = user.first_name or "Member"

    grp = get_group(chat_id, message.chat.title or "Group")
    topics = grp["topics"]
    pics_tid = topics.get("pics")
    vids_tid = topics.get("videos")
    long_tid = topics.get("long_videos")
    links_tid = topics.get("links")

    admin = is_admin(chat_id, user_id)
    is_forwarded = bool(getattr(message, 'forward_date', None) or getattr(message, 'forward_origin', None))

    # 0. AGAR TEXT YA PHOTO/VIDEO CAPTION MEIN LINK HAI -> LINKS TOPIC MEIN BHEJO
    urls = extract_urls(message)
    if urls and links_tid:
        raw_content = message.text or message.caption or ""
        if not is_duplicate_link_and_mark(chat_id, urls):
            if message.content_type == 'text' and thread_id == links_tid and not is_forwarded:
                return
            try:
                bot.send_message(
                    chat_id,
                    raw_content,
                    message_thread_id=links_tid,
                    disable_web_page_preview=False
                )
            except Exception:
                pass

        if message.content_type == 'text':
            try:
                bot.delete_message(chat_id, message.message_id)
            except Exception:
                pass
            return

    # 1. PHOTO -> HAMESHA PICS TOPIC MEIN JAYEGI (DUPLICATE BLOCK + CLEAN)
    if message.content_type == 'photo' and pics_tid:
        if is_duplicate_media_and_mark(chat_id, message):
            try:
                bot.delete_message(chat_id, message.message_id)
            except Exception:
                pass
            return

        file_id = message.photo[-1].file_id
        if thread_id != pics_tid or message.caption or is_forwarded:
            try:
                bot.delete_message(chat_id, message.message_id)
                bot.send_photo(chat_id, file_id, message_thread_id=pics_tid)
            except Exception:
                pass
        return

    # 2. VIDEO -> HAMESHA VIDEOS YA LONG VIDEOS TOPIC MEIN JAYEGI (DUPLICATE BLOCK + CLEAN)
    if message.content_type == 'video' and (vids_tid or long_tid):
        if is_duplicate_media_and_mark(chat_id, message):
            try:
                bot.delete_message(chat_id, message.message_id)
            except Exception:
                pass
            return

        file_id = message.video.file_id
        duration = message.video.duration or 0
        target_tid = (long_tid or vids_tid) if duration > 1200 else (vids_tid or long_tid)

        if thread_id != target_tid or message.caption or is_forwarded:
            try:
                bot.delete_message(chat_id, message.message_id)
                bot.send_video(chat_id, file_id, message_thread_id=target_tid)
            except Exception:
                pass
        return

    # 3. SPECIAL TOPICS MEIN NORMAL TEXT/CHAT AAYE TOH GENERAL MEIN MOVE KARO
    special_tids = [t for t in [pics_tid, vids_tid, long_tid, links_tid] if t]
    if thread_id in special_tids:
        try:
            bot.delete_message(chat_id, message.message_id)
            if message.content_type == 'text' and (message.text or "").strip():
                bot.send_message(chat_id, f"💬 **{sender_name}:** {message.text}", parse_mode="Markdown")
        except Exception:
            pass
        return

    # 4. ANTI-SPAM (IN GENERAL TOPIC)
    if not admin and message.content_type == 'text':
        clean_text = message.text.strip().lower()
        key = (chat_id, user_id)
        last_text = user_last_text.get(key)

        if last_text == clean_text:
            try:
                bot.delete_message(chat_id, message.message_id)
            except Exception:
                pass

            count = user_spam_count.get(key, 0) + 1
            user_spam_count[key] = count

            if count >= 4:
                try:
                    bot.ban_chat_member(chat_id, user_id)
                    user_spam_count[key] = 0
                    user_last_text.pop(key, None)
                    bot.send_message(
                        chat_id,
                        f"🚫 {sender_name} ko 4 baar same message spam karne par BAN kar diya gaya!",
                        message_thread_id=thread_id
                    )
                except Exception:
                    pass
            else:
                warn_msg = bot.send_message(
                    chat_id,
                    f"⚠️ {sender_name}, ek hi message baar-baar mat bhejo! Warning: {count}/3 (4th par Ban)",
                    message_thread_id=thread_id
                )
                auto_delete(chat_id, warn_msg.message_id, 6)
            return
        else:
            user_last_text[key] = clean_text
            user_spam_count[key] = 0

print("Bhalu Multi-Group SaaS started successfully!", flush=True)
bot.infinity_polling(skip_pending=True)
