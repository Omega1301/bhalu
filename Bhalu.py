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
SEEN_FILE = "seen_media.json"
SEEN_LINKS_FILE = "seen_links.json"

class HealthHandler(BaseHTTPRequestHandler):
    def do_GET(self):
        self.send_response(200)
        self.end_headers()
        self.wfile.write(b"Bhalu is alive!")
    def log_message(self, format, *args):
        pass

def run_web():
    port = int(os.environ.get("PORT", 10000))
    server = HTTPServer(("0.0.0.0", port), HealthHandler)
    server.serve_forever()

def keep_alive():
    """Pings Render URL every 5 mins so the free instance never sleeps mid-transfer."""
    while True:
        time.sleep(300)
        try:
            urllib.request.urlopen(RENDER_URL, timeout=10)
        except Exception:
            pass

threading.Thread(target=run_web, daemon=True).start()
threading.Thread(target=keep_alive, daemon=True).start()
time.sleep(20)

bot = telebot.TeleBot(BOT_TOKEN)
bot.remove_webhook()
time.sleep(2)

topic_map = {}         # thread_id -> topic_name
topic_id_by_name = {}  # topic_name -> thread_id
user_last_text = {}
user_spam_count = {}

transfer_active = False
transfer_stats = {"sent": 0, "skipped": 0, "current": 0, "end": 0}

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
    """Translates text into target_lang using free Google Translate endpoint."""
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

def load_json_set(filepath):
    if os.path.exists(filepath):
        try:
            with open(filepath, "r") as f:
                return set(json.load(f))
        except Exception:
            pass
    return set()

def save_json_set(filepath, data_set):
    try:
        with open(filepath, "w") as f:
            json.dump(list(data_set), f)
    except Exception:
        pass

seen_media = load_json_set(SEEN_FILE)
seen_links = load_json_set(SEEN_LINKS_FILE)

def save_seen():
    save_json_set(SEEN_FILE, seen_media)

def save_links():
    save_json_set(SEEN_LINKS_FILE, seen_links)

def get_media_keys(msg):
    """3-Layer Fingerprint: catches exact files, re-uploads, and slightly re-compressed copies."""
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
    return keys

def is_duplicate_and_mark(msg):
    keys = get_media_keys(msg)
    if any(k in seen_media for k in keys):
        return True
    for k in keys:
        seen_media.add(k)
    if len(seen_media) % 20 == 0:
        save_seen()
    return False

# --- LINK EXTRACTION, REFERRAL STRIPPING & DUPLICATE CHECK ---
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
    """Normalizes URLs and strips ?start= / referral query params from Telegram bots & links."""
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

def is_duplicate_link_and_mark(urls):
    norm_keys = [normalize_url(u) for u in urls if u.strip()]
    if not norm_keys:
        return False

    if any(k in seen_links for k in norm_keys):
        return True

    for k in norm_keys:
        seen_links.add(k)
    save_links()
    return False

def is_admin(chat_id, user_id):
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

def register_topic(thread_id, name):
    if thread_id and name:
        clean_name = name.strip().lower()
        topic_map[thread_id] = clean_name
        topic_id_by_name[clean_name] = thread_id
        # Agar naam mein 'links' hai (jaise 'Links 🔗'), toh 'links' key pe bhi save karo
        if "links" in clean_name:
            topic_id_by_name["links"] = thread_id

# --- /id OR /ID COMMAND TO CHECK TOPIC ID ---
@bot.message_handler(func=lambda m: m.text and m.text.strip().lower().split()[0].split("@")[0] in ['/id', '/topicid'])
def get_topic_id_cmd(message):
    if message.reply_to_message and message.reply_to_message.forum_topic_created:
        register_topic(message.message_thread_id, message.reply_to_message.forum_topic_created.name)
    tid = message.message_thread_id
    tname = topic_map.get(tid, "Unknown")
    reply = bot.reply_to(
        message,
        f"🆔 **Topic Info:**\n• Chat ID: `{message.chat.id}`\n• Topic ID: `{tid}`\n• Registered Name: `{tname}`",
        parse_mode="Markdown"
    )
    auto_delete(message.chat.id, message.message_id, 10)
    auto_delete(message.chat.id, reply.message_id, 10)

# TRANSLATION COMMANDS (/tr, /hindi, /english, /en)
@bot.message_handler(commands=['tr', 'translate', 'hindi', 'english', 'en'])
def handle_translation_cmd(message):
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
            f"Ab apne group mein jaakar yeh command bhej do:\n"
            f"`/transfer {f_chat.id} 1 {f_msg_id}`",
            parse_mode="Markdown"
        )
    else:
        bot.reply_to(message, "ℹ️ Apne channel ki sabse aakhiri post mujhe yahan forward karo, main uska ID nikal dunga!")

@bot.message_handler(commands=['resetdb'])
def reset_db_cmd(message):
    if not is_admin(message.chat.id, message.from_user.id):
        return
    seen_media.clear()
    save_seen()
    bot.reply_to(message, "🧹 Media duplicate memory poori tarah saaf kar di gayi hai!", parse_mode="Markdown")

@bot.message_handler(commands=['resetlinks'])
def reset_links_cmd(message):
    if not is_admin(message.chat.id, message.from_user.id):
        return
    seen_links.clear()
    save_links()
    bot.reply_to(message, "🧹 Links duplicate memory poori tarah saaf kar di gayi hai!", parse_mode="Markdown")

@bot.message_handler(commands=['unban', 'resetwarn'])
def reset_user(message):
    if not is_admin(message.chat.id, message.from_user.id):
        return
    if message.reply_to_message:
        target_id = message.reply_to_message.from_user.id
        user_spam_count[target_id] = 0
        user_last_text.pop(target_id, None)
        try:
            bot.unban_chat_member(message.chat.id, target_id, only_if_banned=True)
            msg = bot.reply_to(message, "✅ User ki spam warnings reset aur unban kar diya gaya.")
            auto_delete(message.chat.id, msg.message_id, 5)
        except Exception:
            pass

@bot.message_handler(commands=['stoptransfer'])
def stop_transfer_cmd(message):
    global transfer_active
    if not is_admin(message.chat.id, message.from_user.id):
        return
    if transfer_active:
        transfer_active = False
        save_seen()
        bot.reply_to(message, "🛑 Bulk transfer roka ja raha hai...")
    else:
        bot.reply_to(message, "ℹ️ Abhi koi transfer nahi chal raha hai.")

@bot.message_handler(commands=['status'])
def transfer_status_cmd(message):
    if not is_admin(message.chat.id, message.from_user.id):
        return
    topics_ready = [t for t in ["pics", "videos", "long videos", "links"] if t in topic_id_by_name]
    status_text = (
        f"📊 **Bhalu Status**\n"
        f"• Transfer Active: {'✅ Haan' if transfer_active else '❌ Nahi'}\n"
        f"• Progress: `{transfer_stats['current']} / {transfer_stats['end']}`\n"
        f"• Sent: `{transfer_stats['sent']}` | Media Dupes: `{transfer_stats['skipped']}`\n"
        f"• Saved Unique Links: `{len(seen_links)}`\n"
        f"• Detected Topics: `{', '.join(topics_ready) if topics_ready else 'None'}`"
    )
    bot.reply_to(message, status_text, parse_mode="Markdown")

@bot.message_handler(commands=['transfer'])
def start_transfer_cmd(message):
    global transfer_active, transfer_stats
    chat_id = message.chat.id
    if not is_admin(chat_id, message.from_user.id):
        return

    if transfer_active:
        bot.reply_to(message, "⚠️ Ek transfer pehle se chal raha hai! Pehle `/stoptransfer` karein.", parse_mode="Markdown")
        return

    missing_topics = [t for t in ["pics", "videos", "long videos"] if t not in topic_id_by_name]
    if missing_topics:
        bot.reply_to(
            message,
            f"⚠️ Pehle in topics mein ek-ek message bhejein taaki bot unhe pehchan le:\n`{', '.join(missing_topics)}`",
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

    transfer_active = True
    transfer_stats = {"sent": 0, "skipped": 0, "current": start_id, "end": end_id}
    bot.reply_to(
        message,
        f"🚀 **Bulk Transfer Shuru!**\n"
        f"• Source: `{source_channel}`\n"
        f"• Range: `{start_id}` se `{end_id}`\n"
        f"• 3-Layer Duplicate Filter & Anti-Sleep: **ON**",
        parse_mode="Markdown"
    )

    def worker():
        global transfer_active
        pics_tid = topic_id_by_name["pics"]
        vids_tid = topic_id_by_name["videos"]
        long_tid = topic_id_by_name["long videos"]

        for msg_id in range(start_id, end_id + 1):
            if not transfer_active:
                break
            transfer_stats["current"] = msg_id
            try:
                temp_msg = bot.forward_message(chat_id, source_channel, msg_id, disable_notification=True)
                try:
                    bot.delete_message(chat_id, temp_msg.message_id)
                except Exception:
                    pass

                if temp_msg.content_type == 'video':
                    if is_duplicate_and_mark(temp_msg):
                        transfer_stats["skipped"] += 1
                    else:
                        fid = temp_msg.video.file_id
                        duration = temp_msg.video.duration or 0
                        target_tid = long_tid if duration > 1200 else vids_tid
                        bot.send_video(chat_id, fid, message_thread_id=target_tid, disable_notification=True)
                        transfer_stats["sent"] += 1
                        time.sleep(3.5)

                elif temp_msg.content_type == 'photo':
                    if is_duplicate_and_mark(temp_msg):
                        transfer_stats["skipped"] += 1
                    else:
                        fid = temp_msg.photo[-1].file_id
                        bot.send_photo(chat_id, fid, message_thread_id=pics_tid, disable_notification=True)
                        transfer_stats["sent"] += 1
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

        save_seen()
        was_stopped = not transfer_active
        transfer_active = False
        summary = (
            f"{'🛑 **Transfer Roka Gaya**' if was_stopped else '✅ **Bulk Transfer Poora Hua!**'}\n"
            f"• Unique Sent: `{transfer_stats['sent']}`\n"
            f"• Duplicates Blocked: `{transfer_stats['skipped']}`\n"
            f"• Last ID Reached: `{transfer_stats['current']}`"
        )
        try:
            bot.send_message(chat_id, summary, parse_mode="Markdown")
        except Exception:
            pass

    threading.Thread(target=worker, daemon=True).start()

@bot.message_handler(func=lambda message: True, content_types=[
    'text', 'photo', 'video', 'audio', 'document', 'sticker', 'voice',
    'video_note', 'animation', 'location', 'contact', 'poll',
    'forum_topic_created', 'forum_topic_edited'
])
def manage_group(message):
    if message.from_user and message.from_user.is_bot:
        return

    thread_id = message.message_thread_id
    chat_id = message.chat.id
    user = message.from_user
    user_id = user.id
    sender_name = user.first_name or "Member"

    if message.content_type == 'forum_topic_created':
        register_topic(thread_id, message.forum_topic_created.name)
        return
    if message.content_type == 'forum_topic_edited' and message.forum_topic_edited.name:
        register_topic(thread_id, message.forum_topic_edited.name)
        return
    if message.reply_to_message and message.reply_to_message.forum_topic_created:
        register_topic(thread_id, message.reply_to_message.forum_topic_created.name)

    admin = is_admin(chat_id, user_id)
    current_topic = topic_map.get(thread_id, "") if thread_id else ""

    # 1. PHOTO AUTO-SORTING, DUPLICATE BLOCKING & CAPTION/LINK STRIPPING
    if message.content_type == 'photo':
        if is_duplicate_and_mark(message):
            try:
                bot.delete_message(chat_id, message.message_id)
            except Exception:
                pass
            return

        file_id = message.photo[-1].file_id
        target_tid = topic_id_by_name.get("pics", thread_id)
        is_forwarded = bool(getattr(message, 'forward_date', None) or getattr(message, 'forward_origin', None))

        if (target_tid and thread_id != target_tid) or message.caption or is_forwarded:
            try:
                bot.delete_message(chat_id, message.message_id)
                bot.send_photo(chat_id, file_id, message_thread_id=target_tid)
            except Exception:
                pass
        return

    # 2. VIDEO AUTO-SORTING, DUPLICATE BLOCKING & CAPTION/LINK STRIPPING
    if message.content_type == 'video':
        if is_duplicate_and_mark(message):
            try:
                bot.delete_message(chat_id, message.message_id)
            except Exception:
                pass
            return

        file_id = message.video.file_id
        duration = message.video.duration or 0
        target_tid = topic_id_by_name.get("long videos", thread_id) if duration > 1200 else topic_id_by_name.get("videos", thread_id)
        is_forwarded = bool(getattr(message, 'forward_date', None) or getattr(message, 'forward_origin', None))

        if (target_tid and thread_id != target_tid) or message.caption or is_forwarded:
            try:
                bot.delete_message(chat_id, message.message_id)
                bot.send_video(chat_id, file_id, message_thread_id=target_tid)
            except Exception:
                pass
        return

    # 3. MEDIA-ONLY TOPICS GUARD
    if current_topic in ["pics", "videos", "long videos"]:
        try:
            bot.delete_message(chat_id, message.message_id)
        except Exception:
            pass
        return

    # 4. LINK AUTO-MOVER TO 'LINKS' TOPIC & GLOBAL DUPLICATE/REFERRAL BLOCKER
    if message.content_type == 'text':
        urls = extract_urls(message)
        if urls:
            if is_duplicate_link_and_mark(urls):
                try:
                    bot.delete_message(chat_id, message.message_id)
                except Exception:
                    pass
                return

            links_tid = topic_id_by_name.get("links")
            is_forwarded = bool(getattr(message, 'forward_date', None) or getattr(message, 'forward_origin', None))
            raw_text = message.text or ""

            if links_tid:
                if thread_id != links_tid or is_forwarded:
                    try:
                        bot.delete_message(chat_id, message.message_id)
                        bot.send_message(
                            chat_id,
                            raw_text,
                            message_thread_id=links_tid,
                            disable_web_page_preview=False
                        )
                    except Exception:
                        pass
            return

    # 5. LINKS-ONLY TOPIC GUARD (Delete non-link messages inside 'Links' topic)
    if "links" in current_topic:
        try:
            bot.delete_message(chat_id, message.message_id)
        except Exception:
            pass
        return

    # 6. ANTI-SPAM
    if not admin and message.content_type == 'text':
        clean_text = message.text.strip().lower()
        last_text = user_last_text.get(user_id)

        if last_text == clean_text:
            try:
                bot.delete_message(chat_id, message.message_id)
            except Exception:
                pass

            count = user_spam_count.get(user_id, 0) + 1
            user_spam_count[user_id] = count

            if count >= 4:
                try:
                    bot.ban_chat_member(chat_id, user_id)
                    user_spam_count[user_id] = 0
                    user_last_text.pop(user_id, None)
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
            user_last_text[user_id] = clean_text
            user_spam_count[user_id] = 0

print("Bhalu started successfully!", flush=True)
bot.infinity_polling(skip_pending=True)
