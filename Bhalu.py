import os
import time
import threading
from http.server import HTTPServer, BaseHTTPRequestHandler
import telebot
from telebot.types import InlineKeyboardMarkup, InlineKeyboardButton

BOT_TOKEN = "9230609618:AAENSIiN8g6E8QQBkYgCS9XtEJZyT01kCtc"

bot = telebot.TeleBot(BOT_TOKEN)

topic_map = {}
seen_media = set()
user_last_text = {}
user_spam_count = {}
pending_links = {}
link_counter = 0

def is_admin(chat_id, user_id):
    try:
        member = bot.get_chat_member(chat_id, user_id)
        return member.status in ['creator', 'administrator']
    except Exception:
        return False

def has_link(message):
    text = (message.text or "") + " " + (message.caption or "")
    entities = (message.entities or []) + (message.caption_entities or [])
    for ent in entities:
        if ent.type in ['url', 'text_link', 'mention']:
            return True
    lower_text = text.lower()
    if any(k in lower_text for k in ['http://', 'https://', 't.me/', 'telegram.me/', 'www.', '@']):
        return True
    return False

def auto_delete(chat_id, message_id, delay=6):
    def task():
        time.sleep(delay)
        try:
            bot.delete_message(chat_id, message_id)
        except Exception:
            pass
    threading.Thread(target=task, daemon=True).start()

@bot.callback_query_handler(func=lambda call: call.data.startswith(("approve_", "reject_")))
def handle_link_verification(call):
    chat_id = call.message.chat.id
    if not is_admin(chat_id, call.from_user.id):
        bot.answer_callback_query(call.id, "❌ Sirf Admin verify kar sakta hai!", show_alert=True)
        return

    action, req_id = call.data.split("_", 1)
    data = pending_links.pop(req_id, None)

    if not data:
        bot.answer_callback_query(call.id, "⚠️ Yeh request expire ho chuki hai.")
        try:
            bot.delete_message(chat_id, call.message.message_id)
        except Exception:
            pass
        return

    if action == "approve":
        bot.send_message(
            chat_id,
            f"✅ Verified Link (by {data['sender_name']}):\n{data['text']}",
            message_thread_id=data['thread_id']
        )
        bot.answer_callback_query(call.id, "✅ Link Approve ho gaya!")
    else:
        bot.answer_callback_query(call.id, "🗑️ Link Reject kar diya gaya!")

    try:
        bot.delete_message(chat_id, call.message.message_id)
    except Exception:
        pass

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

@bot.message_handler(func=lambda message: True, content_types=[
    'text', 'photo', 'video', 'audio', 'document', 'sticker', 'voice',
    'video_note', 'animation', 'location', 'contact', 'poll',
    'forum_topic_created', 'forum_topic_edited'
])
def manage_group(message):
    global link_counter
    if message.from_user and message.from_user.is_bot:
        return

    thread_id = message.message_thread_id
    chat_id = message.chat.id
    user = message.from_user
    user_id = user.id
    sender_name = user.first_name or "Member"

    # Topic naam record karna
    if message.content_type == 'forum_topic_created':
        topic_map[thread_id] = message.forum_topic_created.name.lower()
        return
    if message.content_type == 'forum_topic_edited' and message.forum_topic_edited.name:
        topic_map[thread_id] = message.forum_topic_edited.name.lower()
        return
    if message.reply_to_message and message.reply_to_message.forum_topic_created:
        topic_map[thread_id] = message.reply_to_message.forum_topic_created.name.lower()

    admin = is_admin(chat_id, user_id)
    current_topic = topic_map.get(thread_id, "") if thread_id else ""

    # 1. Topic Rules Check (Pics / Videos / Long videos)
    if current_topic == "pics" and message.content_type != 'photo':
        try:
            bot.delete_message(chat_id, message.message_id)
        except Exception:
            pass
        return

    if current_topic in ["videos", "long videos"] and message.content_type != 'video':
        try:
            bot.delete_message(chat_id, message.message_id)
        except Exception:
            pass
        return

    # 2. Link Verification System (Non-admins ke liye)
    if not admin and has_link(message):
        raw_text = message.text or message.caption or ""
        try:
            bot.delete_message(chat_id, message.message_id)
        except Exception:
            pass

        if raw_text.strip():
            link_counter += 1
            req_id = str(link_counter)
            pending_links[req_id] = {
                'text': raw_text,
                'sender_name': sender_name,
                'thread_id': thread_id
            }
            markup = InlineKeyboardMarkup()
            markup.row(
                InlineKeyboardButton("✅ Approve", callback_data=f"approve_{req_id}"),
                InlineKeyboardButton("❌ Reject", callback_data=f"reject_{req_id}")
            )
            bot.send_message(
                chat_id,
                f"🔗 **{sender_name}** ne ek link bheja hai.\nAdmin verify karein:\n`{raw_text}`",
                parse_mode="Markdown",
                reply_markup=markup,
                message_thread_id=thread_id
            )
        return

    # 3. Duplicate Photo / Video (Sirf media delete hogi, koi warning/ban nahi)
    if message.content_type == 'photo':
        unique_id = message.photo[-1].file_unique_id
        file_id = message.photo[-1].file_id

        if unique_id in seen_media:
            try:
                bot.delete_message(chat_id, message.message_id)
            except Exception:
                pass
            return

        seen_media.add(unique_id)

        # Photo ka caption hatana
        if message.caption:
            try:
                bot.delete_message(chat_id, message.message_id)
                bot.send_photo(chat_id, file_id, message_thread_id=thread_id)
            except Exception:
                pass
            return

    elif message.content_type == 'video':
        unique_id = message.video.file_unique_id
        if unique_id in seen_media:
            try:
                bot.delete_message(chat_id, message.message_id)
            except Exception:
                pass
            return
        seen_media.add(unique_id)

    # 4. Same Text Spam (1, 2, 3 Warning -> 4th baar par Ban)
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

# Render ke liye dummy web server taaki port timeout error na aaye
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
    
