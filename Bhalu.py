import telebot

BOT_TOKEN = "9230609618:AAENSIiN8g6E8QQBkYgCS9XtEJZyT01kCtc"

bot = telebot.TeleBot(BOT_TOKEN)
topic_map = {}

@bot.message_handler(func=lambda message: True, content_types=[
    'text', 'photo', 'video', 'audio', 'document', 'sticker', 'voice', 
    'video_note', 'animation', 'location', 'contact', 'poll', 
    'forum_topic_created', 'forum_topic_edited'
])
def check_topic(message):
    thread_id = message.message_thread_id

    if message.content_type == 'forum_topic_created':
        topic_map[thread_id] = message.forum_topic_created.name.lower()
        return
    if message.content_type == 'forum_topic_edited' and message.forum_topic_edited.name:
        topic_map[thread_id] = message.forum_topic_edited.name.lower()
        return
    if message.reply_to_message and message.reply_to_message.forum_topic_created:
        topic_map[thread_id] = message.reply_to_message.forum_topic_created.name.lower()

    if not thread_id:
        return

    current_topic = topic_map.get(thread_id, "")

    if current_topic == "pics":
        if message.content_type != 'photo':
            try:
                bot.delete_message(message.chat.id, message.message_id)
            except Exception:
                pass

    elif current_topic in ["videos", "long videos"]:
        if message.content_type != 'video':
            try:
                bot.delete_message(message.chat.id, message.message_id)
            except Exception:
                pass

bot.infinity_polling()
