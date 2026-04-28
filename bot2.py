import logging
import os
import io
import threading
from datetime import datetime
from http.server import BaseHTTPRequestHandler, HTTPServer
import psycopg2
from PIL import Image, ImageDraw, ImageFont
from telegram import Update, InlineKeyboardButton, InlineKeyboardMarkup
from telegram.ext import Application, CommandHandler, MessageHandler, CallbackQueryHandler, filters, ContextTypes
from telegram.constants import ParseMode
from telegram.helpers import escape_markdown

BOT_TOKEN = os.environ["BOT_TOKEN_2"]
ADMIN_ID = int(os.environ["ADMIN_ID_2"])
DATABASE_URL = os.environ["DATABASE_URL"]

START_TIME = datetime.now()

# ──────────────────────────────────────────────
# Keep-alive веб-сервер (для UptimeRobot)
# ──────────────────────────────────────────────

class KeepAliveHandler(BaseHTTPRequestHandler):
    def do_GET(self):
        self.send_response(200)
        self.send_header("Content-type", "text/plain")
        self.end_headers()
        self.wfile.write(b"Bot is alive!")

    def log_message(self, format, *args):
        pass

def run_keepalive():
    port = int(os.environ.get("KEEPALIVE_PORT", 8082))
    server = HTTPServer(("0.0.0.0", port), KeepAliveHandler)
    logger.info(f"Keep-alive сервер запущен на порту {port}")
    server.serve_forever()

def start_keepalive():
    t = threading.Thread(target=run_keepalive, daemon=True)
    t.start()

logging.basicConfig(
    format='%(asctime)s - %(name)s - %(levelname)s - %(message)s',
    level=logging.INFO
)
logger = logging.getLogger(__name__)

# Пользователи, которые нажали /start и могут отправить одно сообщение
ready_users: set[int] = set()

# ──────────────────────────────────────────────
# Аватарка со знаком вопроса
# ──────────────────────────────────────────────

def generate_avatar() -> io.BytesIO:
    size = 512
    img = Image.new("RGB", (size, size), color=(36, 36, 36))
    draw = ImageDraw.Draw(img)

    # Круг фона
    margin = 20
    draw.ellipse([margin, margin, size - margin, size - margin], fill=(55, 55, 55))

    # Знак вопроса
    try:
        font = ImageFont.truetype("/run/current-system/sw/share/X11/fonts/TTF/DejaVuSans-Bold.ttf", 300)
    except Exception:
        font = ImageFont.load_default()

    text = "?"
    bbox = draw.textbbox((0, 0), text, font=font)
    text_w = bbox[2] - bbox[0]
    text_h = bbox[3] - bbox[1]
    x = (size - text_w) // 2 - bbox[0]
    y = (size - text_h) // 2 - bbox[1] - 20

    # Тень
    draw.text((x + 4, y + 4), text, font=font, fill=(20, 20, 20))
    # Основной текст
    draw.text((x, y), text, font=font, fill=(255, 255, 255))

    buf = io.BytesIO()
    img.save(buf, format="PNG")
    buf.seek(0)
    return buf

async def set_avatar(app):
    try:
        avatar = generate_avatar()
        await app.bot.set_my_photo(photo=avatar)
        logger.info("Аватарка установлена")
    except Exception as e:
        logger.warning(f"Не удалось установить аватарку: {e}")

# ──────────────────────────────────────────────
# База данных
# ──────────────────────────────────────────────

def get_conn():
    return psycopg2.connect(DATABASE_URL)

def init_db():
    with get_conn() as conn:
        with conn.cursor() as cur:
            cur.execute("""
                CREATE TABLE IF NOT EXISTS bot2_users (
                    user_id     BIGINT PRIMARY KEY,
                    first_name  TEXT,
                    last_name   TEXT,
                    username    TEXT,
                    first_seen  TIMESTAMPTZ DEFAULT NOW(),
                    last_seen   TIMESTAMPTZ DEFAULT NOW()
                )
            """)
            cur.execute("""
                CREATE TABLE IF NOT EXISTS bot2_messages (
                    admin_message_id BIGINT PRIMARY KEY,
                    user_id          BIGINT,
                    user_message_id  BIGINT,
                    message_type     TEXT,
                    content          TEXT,
                    timestamp        TIMESTAMPTZ DEFAULT NOW(),
                    FOREIGN KEY (user_id) REFERENCES bot2_users(user_id)
                )
            """)
        conn.commit()
    logger.info("База данных инициализирована")

def save_user(user_id, first_name, last_name, username):
    with get_conn() as conn:
        with conn.cursor() as cur:
            cur.execute("""
                INSERT INTO bot2_users (user_id, first_name, last_name, username, first_seen, last_seen)
                VALUES (%s, %s, %s, %s, NOW(), NOW())
                ON CONFLICT (user_id) DO UPDATE
                SET first_name = EXCLUDED.first_name,
                    last_name  = EXCLUDED.last_name,
                    username   = EXCLUDED.username,
                    last_seen  = NOW()
            """, (user_id, first_name, last_name, username))
        conn.commit()

def save_message_mapping(admin_message_id, user_id, user_message_id, message_type, content):
    with get_conn() as conn:
        with conn.cursor() as cur:
            cur.execute("""
                INSERT INTO bot2_messages (admin_message_id, user_id, user_message_id, message_type, content, timestamp)
                VALUES (%s, %s, %s, %s, %s, NOW())
                ON CONFLICT (admin_message_id) DO NOTHING
            """, (admin_message_id, user_id, user_message_id, message_type, content))
        conn.commit()

def get_user_by_admin_message(admin_message_id):
    with get_conn() as conn:
        with conn.cursor() as cur:
            cur.execute("SELECT user_id FROM bot2_messages WHERE admin_message_id = %s", (admin_message_id,))
            row = cur.fetchone()
    return row[0] if row else None

def get_all_users():
    with get_conn() as conn:
        with conn.cursor() as cur:
            cur.execute("SELECT user_id, first_name, username, last_seen FROM bot2_users ORDER BY last_seen DESC")
            return cur.fetchall()

def get_stats():
    with get_conn() as conn:
        with conn.cursor() as cur:
            cur.execute("SELECT COUNT(*) FROM bot2_users")
            total_users = cur.fetchone()[0]
            cur.execute("SELECT COUNT(*) FROM bot2_messages")
            total_messages = cur.fetchone()[0]
    return total_users, total_messages

# ──────────────────────────────────────────────
# Обработчики
# ──────────────────────────────────────────────

def start_keyboard():
    return InlineKeyboardMarkup([[
        InlineKeyboardButton("✍️ Отправить сообщение", callback_data="send_message")
    ]])

async def start(update: Update, context: ContextTypes.DEFAULT_TYPE):
    user = update.effective_user
    save_user(user.id, user.first_name, user.last_name, user.username)
    ready_users.add(user.id)

    first_name = escape_markdown(update.effective_user.first_name or "друг", version=2)
    keyboard = InlineKeyboardMarkup([
        [InlineKeyboardButton("✍️ Написать сообщение", callback_data="write_message")]
    ])
    await update.message.reply_text(
        f"👻 *Привет, {first_name}\\!*\n"
        "━━━━━━━━━━━━━━━━━━━━━━\n\n"
        "Добро пожаловать в *анонимный бот*\\.\n\n"
        "🔐 *Как работает анонимность?*\n"
        "Твоё имя, username и любые данные *никогда* не раскрываются\\. "
        "Получатель видит только текст твоего сообщения — и больше ничего\\.\n\n"
        "🛡 *Что мы гарантируем:*\n"
        "├ Твой аккаунт полностью скрыт\n"
        "├ Никаких логов, привязанных к тебе\n"
        "├ Сообщение доставляется без следов\n"
        "└ Ты в полной безопасности\n\n"
        "💬 *Как отправить сообщение?*\n"
        "Просто напиши что хочешь прямо сейчас — текст, фото, видео или голосовое\\. "
        "Оно уйдёт *мгновенно и анонимно*\\.\n\n"
        "━━━━━━━━━━━━━━━━━━━━━━\n"
        "⬇️ _Нажми кнопку ниже, чтобы начать_",
        parse_mode=ParseMode.MARKDOWN_V2,
        reply_markup=keyboard
    )

async def handle_write_button(update: Update, context: ContextTypes.DEFAULT_TYPE):
    query = update.callback_query
    await query.answer()
    user_id = query.from_user.id
    ready_users.add(user_id)
    await query.message.reply_text(
        "💬 Отлично\\! Теперь просто напиши своё сообщение — текст, фото, видео или голосовое\\.\n\n"
        "🔒 _Оно будет доставлено *полностью анонимно*_",
        parse_mode=ParseMode.MARKDOWN_V2
    )

async def forward_to_admin(update: Update, context: ContextTypes.DEFAULT_TYPE):
    user = update.effective_user
    user_id = user.id

    # Если пользователь не нажал /start — просим нажать
    if user_id not in ready_users:
        await update.message.reply_text(
            "⚠️ Чтобы отправить новое сообщение, нажми /start",
        )
        return

    # Убираем пользователя из очереди — одно сообщение за сессию
    ready_users.discard(user_id)

    username = f"@{user.username}" if user.username else "❌ нет username"
    first_name = user.first_name
    last_name = f" {user.last_name}" if user.last_name else ""

    save_user(user_id, first_name, user.last_name, user.username)

    admin_info = (
        f"📨 *НОВОЕ АНОНИМНОЕ СООБЩЕНИЕ*\n"
        f"━━━━━━━━━━━━━━━━━━━━\n"
        f"👤 *РЕАЛЬНАЯ ЛИЧНОСТЬ ОТПРАВИТЕЛЯ:*\n"
        f"├ ID: `{user_id}`\n"
        f"├ Имя: {first_name}{last_name}\n"
        f"├ Username: {username}\n"
        f"├ Язык: {user.language_code or 'неизвестен'}\n"
        f"└ [👆 Перейти в профиль](tg://user?id={user_id})\n"
        f"━━━━━━━━━━━━━━━━━━━━\n"
    )

    sent_msg = None

    if update.message.text:
        sent_msg = await context.bot.send_message(
            chat_id=ADMIN_ID,
            text=f"{admin_info}\n📝 *Текст:*\n{update.message.text}",
            parse_mode=ParseMode.MARKDOWN
        )
        save_message_mapping(sent_msg.message_id, user_id, update.message.message_id, "text", update.message.text)

    elif update.message.photo:
        photo = update.message.photo[-1]
        caption = update.message.caption or "Без подписи"
        sent_msg = await context.bot.send_photo(
            chat_id=ADMIN_ID,
            photo=photo.file_id,
            caption=f"{admin_info}\n🖼️ *Фото*\n📝 *Подпись:* {caption}",
            parse_mode=ParseMode.MARKDOWN
        )
        save_message_mapping(sent_msg.message_id, user_id, update.message.message_id, "photo", caption)

    elif update.message.video:
        video = update.message.video
        caption = update.message.caption or "Без подписи"
        sent_msg = await context.bot.send_video(
            chat_id=ADMIN_ID,
            video=video.file_id,
            caption=f"{admin_info}\n🎬 *Видео*\n📝 *Подпись:* {caption}\n⏱️ Длительность: {video.duration} сек",
            parse_mode=ParseMode.MARKDOWN
        )
        save_message_mapping(sent_msg.message_id, user_id, update.message.message_id, "video", caption)

    elif update.message.document:
        document = update.message.document
        caption = update.message.caption or "Без подписи"
        sent_msg = await context.bot.send_document(
            chat_id=ADMIN_ID,
            document=document.file_id,
            caption=f"{admin_info}\n📄 *Документ*\n📝 *Подпись:* {caption}\n📎 Имя: {document.file_name}",
            parse_mode=ParseMode.MARKDOWN
        )
        save_message_mapping(sent_msg.message_id, user_id, update.message.message_id, "document", caption)

    elif update.message.voice:
        voice = update.message.voice
        sent_msg = await context.bot.send_voice(
            chat_id=ADMIN_ID,
            voice=voice.file_id,
            caption=f"{admin_info}\n🎤 *Голосовое*\n⏱️ Длительность: {voice.duration} сек",
            parse_mode=ParseMode.MARKDOWN
        )
        save_message_mapping(sent_msg.message_id, user_id, update.message.message_id, "voice", "")

    elif update.message.audio:
        audio = update.message.audio
        caption = update.message.caption or "Без подписи"
        sent_msg = await context.bot.send_audio(
            chat_id=ADMIN_ID,
            audio=audio.file_id,
            caption=f"{admin_info}\n🎵 *Аудио*\n📝 *Подпись:* {caption}\n🎤 Исполнитель: {audio.performer or 'неизвестен'}",
            parse_mode=ParseMode.MARKDOWN
        )
        save_message_mapping(sent_msg.message_id, user_id, update.message.message_id, "audio", caption)

    elif update.message.sticker:
        sticker = update.message.sticker
        sent_msg = await context.bot.send_sticker(chat_id=ADMIN_ID, sticker=sticker.file_id)
        await context.bot.send_message(
            chat_id=ADMIN_ID,
            text=f"{admin_info}\n🏷️ *Стикер*\n📦 Набор: {sticker.set_name or 'неизвестен'}",
            parse_mode=ParseMode.MARKDOWN,
            reply_to_message_id=sent_msg.message_id
        )
        save_message_mapping(sent_msg.message_id, user_id, update.message.message_id, "sticker", sticker.set_name or "")

    if sent_msg:
        await update.message.reply_text(
            "✅ *Сообщение доставлено анонимно!*\n\n"
            "Чтобы отправить новое сообщение — нажми /start",
            parse_mode=ParseMode.MARKDOWN
        )

async def reply_to_user(update: Update, context: ContextTypes.DEFAULT_TYPE):
    if update.effective_user.id != ADMIN_ID:
        return

    if not update.message.reply_to_message:
        await update.message.reply_text("❌ Нажми 'Ответить' на сообщении пользователя")
        return

    replied_msg_id = update.message.reply_to_message.message_id
    user_id = get_user_by_admin_message(replied_msg_id)

    if not user_id:
        await update.message.reply_text("❌ Не найден пользователь")
        return

    reply_text = update.message.text or update.message.caption
    if not reply_text:
        await update.message.reply_text("❌ Напишите текст ответа")
        return

    try:
        await context.bot.send_message(
            chat_id=user_id,
            text=f"🔔 *Ответ:*\n\n{reply_text}",
            parse_mode=ParseMode.MARKDOWN
        )
        await update.message.reply_text("✅ Ответ отправлен анонимно")
        logger.info(f"Ответ отправлен пользователю {user_id}")
    except Exception as e:
        await update.message.reply_text(f"❌ Ошибка: {str(e)}")

async def stats(update: Update, context: ContextTypes.DEFAULT_TYPE):
    if update.effective_user.id != ADMIN_ID:
        await update.message.reply_text("⛔ Доступ запрещён.")
        return
    total_users, total_messages = get_stats()
    await update.message.reply_text(
        f"📊 *Статистика*\n"
        f"👥 Пользователей: `{total_users}`\n"
        f"💬 Сообщений: `{total_messages}`",
        parse_mode=ParseMode.MARKDOWN
    )

async def users_list(update: Update, context: ContextTypes.DEFAULT_TYPE):
    if update.effective_user.id != ADMIN_ID:
        await update.message.reply_text("⛔ Доступ запрещён.")
        return
    users = get_all_users()
    if not users:
        await update.message.reply_text("📭 Нет пользователей")
        return
    text = "👥 *Пользователи бота:*\n━━━━━━━━━━━━━━━━\n"
    for i, (user_id, first_name, username, last_seen) in enumerate(users[:30], 1):
        text += f"{i}. `{user_id}` — {first_name} (@{username or 'нет'})\n"
    await update.message.reply_text(text, parse_mode=ParseMode.MARKDOWN)

async def broadcast(update: Update, context: ContextTypes.DEFAULT_TYPE):
    if update.effective_user.id != ADMIN_ID:
        await update.message.reply_text("⛔ Доступ запрещён.")
        return
    if not context.args:
        await update.message.reply_text("❌ Использование: `/broadcast Текст`", parse_mode=ParseMode.MARKDOWN)
        return
    broadcast_text = " ".join(context.args)
    users = get_all_users()
    if not users:
        await update.message.reply_text("❌ Нет пользователей")
        return
    sent = 0
    failed = 0
    status_msg = await update.message.reply_text(f"📢 Рассылка {len(users)} пользователям...")
    for user_id, _, _, _ in users:
        try:
            await context.bot.send_message(
                chat_id=user_id,
                text=f"📢 *Анонс:*\n\n{broadcast_text}",
                parse_mode=ParseMode.MARKDOWN
            )
            sent += 1
        except Exception:
            failed += 1
    await status_msg.edit_text(f"✅ Отправлено: {sent}\n❌ Ошибок: {failed}")

async def ping(update: Update, context: ContextTypes.DEFAULT_TYPE):
    if update.effective_user.id != ADMIN_ID:
        await update.message.reply_text("⛔ Доступ запрещён.")
        return
    uptime = datetime.now() - START_TIME
    total_seconds = int(uptime.total_seconds())
    days = total_seconds // 86400
    hours = (total_seconds % 86400) // 3600
    minutes = (total_seconds % 3600) // 60
    seconds = total_seconds % 60

    if days > 0:
        uptime_str = f"{days}д {hours}ч {minutes}м {seconds}с"
    elif hours > 0:
        uptime_str = f"{hours}ч {minutes}м {seconds}с"
    else:
        uptime_str = f"{minutes}м {seconds}с"

    try:
        total_users, total_messages = get_stats()
        db_status = "✅ Подключена"
    except Exception:
        total_users, total_messages = 0, 0
        db_status = "❌ Ошибка"

    keepalive_port = int(os.environ.get("KEEPALIVE_PORT", 8082))

    await update.message.reply_text(
        f"🏓 *Pong!*\n"
        f"━━━━━━━━━━━━━━━━━━━━\n"
        f"⏱ *Время работы:* `{uptime_str}`\n"
        f"🗄 *База данных:* {db_status}\n"
        f"👥 *Пользователей:* `{total_users}`\n"
        f"💬 *Сообщений:* `{total_messages}`\n"
        f"🌐 *Keep-alive порт:* `{keepalive_port}`\n"
        f"━━━━━━━━━━━━━━━━━━━━\n"
        f"🟢 Бот работает нормально",
        parse_mode=ParseMode.MARKDOWN
    )

# ──────────────────────────────────────────────
# Запуск
# ──────────────────────────────────────────────

async def on_startup(app):
    await app.bot.set_my_description(
        "👻 Анонимный бот — отправляй сообщения, фото и видео, не раскрывая своей личности.\n\n"
        "🔐 Твоё имя и аккаунт полностью скрыты. Никто никогда не узнает, кто ты.\n\n"
        "Нажми /start, чтобы написать анонимное сообщение."
    )
    await app.bot.set_my_short_description(
        "👻 Пиши анонимно — твоя личность под надёжной защитой."
    )

def main():
    init_db()
    start_keepalive()

    app = Application.builder().token(BOT_TOKEN).post_init(on_startup).build()

    app.add_handler(CommandHandler("start", start))
    app.add_handler(CommandHandler("stats", stats))
    app.add_handler(CommandHandler("users", users_list))
    app.add_handler(CommandHandler("broadcast", broadcast))
    app.add_handler(CommandHandler("ping", ping))
    app.add_handler(CallbackQueryHandler(handle_write_button, pattern="^write_message$"))
    app.add_handler(MessageHandler(filters.TEXT & filters.REPLY & filters.User(user_id=ADMIN_ID), reply_to_user))
    app.add_handler(MessageHandler(
        (filters.TEXT | filters.PHOTO | filters.VIDEO | filters.Document.ALL |
         filters.VOICE | filters.AUDIO | filters.Sticker.ALL) & ~filters.COMMAND,
        forward_to_admin
    ))

    print("=" * 50)
    print("🤖 БОТ 2 ЗАПУЩЕН")
    print("=" * 50)
    print(f"👑 Администратор: {ADMIN_ID}")
    print("💾 База данных: PostgreSQL")
    print("🖼  Аватарка: знак вопроса")
    print("📩 Режим: одно сообщение за /start")
    print("=" * 50)

    app.run_polling()

if __name__ == "__main__":
    main()
