import os
import logging
import sqlite3
import threading
from contextlib import contextmanager
from datetime import date
from typing import Optional

from flask import Flask
from google import genai
from google.genai import types
from telegram import Update, InlineKeyboardButton, InlineKeyboardMarkup
from telegram.ext import (
    Application,
    CommandHandler,
    MessageHandler,
    CallbackQueryHandler,
    ContextTypes,
    filters,
)

# -------------------- НАСТРОЙКИ --------------------

logging.basicConfig(
    format="%(asctime)s - %(name)s - %(levelname)s - %(message)s",
    level=logging.INFO,
)
logger = logging.getLogger(__name__)

TELEGRAM_TOKEN = os.getenv("TELEGRAM_TOKEN")
GEMINI_API_KEY = os.getenv("GEMINI_API_KEY")
ADMIN_ID_RAW = os.getenv("ADMIN_ID", "")
GEMINI_MODEL = os.getenv("GEMINI_MODEL", "gemini-3.8-flash")
DB_PATH = os.getenv("DB_PATH", "users.db")
FREE_DAILY_LIMIT = 3

ADMIN_ID: Optional[int] = None
if ADMIN_ID_RAW.strip():
    try:
        ADMIN_ID = int(ADMIN_ID_RAW.strip())
    except ValueError:
        logger.error("ADMIN_ID должен быть числом.")

client = genai.Client(api_key=GEMINI_API_KEY) if GEMINI_API_KEY else None

# -------------------- FLASK ДЛЯ RENDER --------------------

web_app = Flask(__name__)

@web_app.route("/")
def home():
    return "GDZ bot is running", 200

def run_web():
    port = int(os.getenv("PORT", "8080"))
    web_app.run(host="0.0.0.0", port=port, use_reloader=False)


# -------------------- БАЗА ДАННЫХ --------------------

@contextmanager
def db_connect():
    conn = sqlite3.connect(DB_PATH, timeout=30)
    conn.execute("PRAGMA busy_timeout = 30000")
    try:
        yield conn
        conn.commit()
    except Exception:
        conn.rollback()
        raise
    finally:
        conn.close()


def init_db():
    with db_connect() as conn:
        conn.execute("""
            CREATE TABLE IF NOT EXISTS users (
                user_id INTEGER PRIMARY KEY,
                region TEXT DEFAULT '',
                school TEXT DEFAULT '',
                class_name TEXT DEFAULT '',
                bonus_requests INTEGER DEFAULT 0,
                registration_step TEXT DEFAULT ''
            )
        """)

        # Добавляем registration_step в старую базу, если его там ещё нет.
        columns = {
            row[1] for row in conn.execute("PRAGMA table_info(users)").fetchall()
        }
        if "registration_step" not in columns:
            conn.execute(
                "ALTER TABLE users ADD COLUMN registration_step TEXT DEFAULT ''"
            )

        conn.execute("""
            CREATE TABLE IF NOT EXISTS promos (
                code TEXT PRIMARY KEY,
                uses_left INTEGER NOT NULL,
                bonus_amount INTEGER NOT NULL
            )
        """)

        conn.execute("""
            CREATE TABLE IF NOT EXISTS promo_uses (
                user_id INTEGER NOT NULL,
                code TEXT NOT NULL,
                redeemed_at TEXT DEFAULT CURRENT_TIMESTAMP,
                PRIMARY KEY (user_id, code)
            )
        """)

        conn.execute("""
            CREATE TABLE IF NOT EXISTS daily_usage (
                user_id INTEGER NOT NULL,
                usage_date TEXT NOT NULL,
                request_count INTEGER NOT NULL DEFAULT 0,
                PRIMARY KEY (user_id, usage_date)
            )
        """)


def get_user(user_id: int):
    with db_connect() as conn:
        return conn.execute(
            """SELECT region, school, class_name, bonus_requests, registration_step
               FROM users WHERE user_id = ?""",
            (user_id,),
        ).fetchone()


def begin_registration(user_id: int):
    with db_connect() as conn:
        conn.execute("""
            INSERT INTO users (user_id, region, school, class_name, bonus_requests, registration_step)
            VALUES (?, '', '', '', 0, 'region')
            ON CONFLICT(user_id) DO UPDATE SET registration_step = 'region'
        """, (user_id,))


def update_registration(user_id: int, field: str, value: str, next_step: str):
    allowed_fields = {"region", "school", "class_name"}
    if field not in allowed_fields:
        raise ValueError("Недопустимое поле профиля")
    with db_connect() as conn:
        conn.execute(
            f"UPDATE users SET {field} = ?, registration_step = ? WHERE user_id = ?",
            (value[:100], next_step, user_id),
        )


def finish_registration(user_id: int):
    with db_connect() as conn:
        conn.execute(
            "UPDATE users SET registration_step = '' WHERE user_id = ?",
            (user_id,),
        )


def add_bonus(user_id: int, amount: int):
    with db_connect() as conn:
        conn.execute(
            "UPDATE users SET bonus_requests = bonus_requests + ? WHERE user_id = ?",
            (amount, user_id),
        )


def consume_request(user_id: int):
    """Сначала списывает бонусный запрос, затем дневной бесплатный лимит."""
    today = date.today().isoformat()
    with db_connect() as conn:
        conn.execute("BEGIN IMMEDIATE")

        row = conn.execute(
            "SELECT bonus_requests FROM users WHERE user_id = ?",
            (user_id,),
        ).fetchone()

        if row and row[0] > 0:
            conn.execute(
                "UPDATE users SET bonus_requests = bonus_requests - 1 WHERE user_id = ?",
                (user_id,),
            )
            return True, "бонусный запрос"

        row = conn.execute(
            "SELECT request_count FROM daily_usage WHERE user_id = ? AND usage_date = ?",
            (user_id, today),
        ).fetchone()

        used = row[0] if row else 0
        if used >= FREE_DAILY_LIMIT:
            return False, "Лимит бесплатных решений на сегодня закончился. Попробуй завтра или активируй промокод."

        conn.execute("""
            INSERT INTO daily_usage (user_id, usage_date, request_count)
            VALUES (?, ?, 1)
            ON CONFLICT(user_id, usage_date)
            DO UPDATE SET request_count = request_count + 1
        """, (user_id, today))
        return True, "бесплатный запрос"


def redeem_promo(user_id: int, code: str):
    code = code.strip().upper()
    with db_connect() as conn:
        conn.execute("BEGIN IMMEDIATE")

        user = conn.execute(
            "SELECT user_id FROM users WHERE user_id = ? AND registration_step = ''",
            (user_id,),
        ).fetchone()
        if not user:
            return False, "Сначала запусти бота командой /start и закончи регистрацию."

        promo = conn.execute(
            "SELECT uses_left, bonus_amount FROM promos WHERE code = ?",
            (code,),
        ).fetchone()

        if not promo or promo[0] <= 0:
            return False, "Такого промокода нет или все его активации уже использованы."

        already_used = conn.execute(
            "SELECT 1 FROM promo_uses WHERE user_id = ? AND code = ?",
            (user_id, code),
        ).fetchone()
        if already_used:
            return False, "Ты уже активировал этот промокод."

        conn.execute(
            "INSERT INTO promo_uses (user_id, code) VALUES (?, ?)",
            (user_id, code),
        )
        conn.execute(
            "UPDATE promos SET uses_left = uses_left - 1 WHERE code = ?",
            (code,),
        )
        conn.execute(
            "UPDATE users SET bonus_requests = bonus_requests + ? WHERE user_id = ?",
            (promo[1], user_id),
        )
        return True, f"Промокод активирован! Начислено дополнительных решений: {promo[1]}."


# -------------------- ВСПОМОГАТЕЛЬНЫЕ ФУНКЦИИ --------------------

async def send_long_text(message, text: str, reply_markup=None):
    text = (text or "").strip() or "Не удалось получить текстовый ответ. Попробуй ещё раз."
    chunks = [text[i:i + 3900] for i in range(0, len(text), 3900)]
    await message.reply_text(chunks[0], reply_markup=reply_markup)
    for chunk in chunks[1:]:
        await message.reply_text(chunk)


async def edit_long_text(query, text: str, reply_markup=None):
    text = (text or "").strip() or "Не удалось получить текстовый ответ. Попробуй ещё раз."
    chunks = [text[i:i + 3900] for i in range(0, len(text), 3900)]
    await query.message.edit_text(chunks[0], reply_markup=reply_markup)
    for chunk in chunks[1:]:
        await query.message.reply_text(chunk)


async def ask_style(message):
    keyboard = [
        [InlineKeyboardButton("Краткое решение", callback_data="style_short")],
        [InlineKeyboardButton("Обычное объяснение", callback_data="style_normal")],
        [InlineKeyboardButton("Подробное объяснение", callback_data="style_detailed")],
    ]
    await message.reply_text(
        "Как объяснить задание?",
        reply_markup=InlineKeyboardMarkup(keyboard),
    )


async def generate_content(contents):
    if client is None:
        raise RuntimeError("На сервере не задан GEMINI_API_KEY.")
    response = await client.aio.models.generate_content(
        model=GEMINI_MODEL,
        contents=contents,
        config=types.GenerateContentConfig(temperature=0.4),
    )
    result = response.text
    if not result:
        raise RuntimeError("Модель вернула пустой ответ.")
    return result.strip()


def friendly_ai_error(error: Exception) -> str:
    logger.exception("Ошибка Gemini: %s", error)
    raw = str(error).lower()
    if "404" in raw or "not found" in raw:
        return (
            "Не удалось найти выбранную модель Gemini. "
            "Проверь переменную GEMINI_MODEL в Render и доступность модели для API-ключа."
        )
    if "429" in raw or "resource_exhausted" in raw or "quota" in raw:
        return "Сейчас превышен лимит запросов к нейросети. Подожди немного и попробуй снова."
    if "api key" in raw or "401" in raw or "403" in raw or "permission" in raw:
        return "Не удалось авторизоваться в Gemini. Проверь GEMINI_API_KEY в настройках Render."
    return "Не получилось обработать запрос. Попробуй ещё раз немного позже."


# -------------------- КОМАНДЫ БОТА --------------------

async def start(update: Update, context: ContextTypes.DEFAULT_TYPE):
    user_id = update.effective_user.id
    user = get_user(user_id)

    if user and not user[4]:
        region, school, class_name = user[0], user[1], user[2]
        await update.effective_message.reply_text(
            f"Привет! Твой профиль уже сохранён.\n"
            f"Регион: {region or 'не указан'}\n"
            f"Школа: {school or 'не указана'}\n"
            f"Класс: {class_name or 'не указан'}\n\n"
            "Отправь текст или фото задания. Команда /help покажет подсказки."
        )
        return

    begin_registration(user_id)
    context.user_data.pop("awaiting_promo", None)
    context.user_data.pop("waiting_for_edit", None)
    await update.effective_message.reply_text(
        "Привет! Давай настроим профиль.\nНапиши свой регион (например, Иваново):"
    )


async def help_command(update: Update, context: ContextTypes.DEFAULT_TYPE):
    await update.effective_message.reply_text(
        "🎓 ГДЗ-Помощник\n\n"
        "Как пользоваться:\n"
        "• Отправь текст задания или фотографию.\n"
        "• Проверь распознанный текст на фото.\n"
        "• Выбери краткое, обычное или подробное объяснение.\n"
        "• При необходимости нажми «Почему такой ответ?».\n\n"
        "Команды:\n"
        "/start — запуск и регистрация\n"
        "/help — эта справка\n"
        "/profile — твой профиль\n"
        "/promo — активировать промокод\n"
        "/cancel — отменить текущий ввод"
    )


async def profile_command(update: Update, context: ContextTypes.DEFAULT_TYPE):
    user = get_user(update.effective_user.id)
    if not user or user[4]:
        await update.effective_message.reply_text(
            "Профиль ещё не заполнен. Напиши /start."
        )
        return

    region, school, class_name, bonus_requests, _ = user
    await update.effective_message.reply_text(
        "👤 Твой профиль:\n\n"
        f"Регион: {region or 'не указан'}\n"
        f"Школа: {school or 'не указана'}\n"
        f"Класс: {class_name or 'не указан'}\n"
        f"Бонусных решений: {bonus_requests}\n"
        f"Бесплатных решений в день: {FREE_DAILY_LIMIT}"
    )


async def cancel_command(update: Update, context: ContextTypes.DEFAULT_TYPE):
    context.user_data.pop("awaiting_promo", None)
    context.user_data.pop("waiting_for_edit", None)
    user = get_user(update.effective_user.id)
    if user and user[4]:
        finish_registration(update.effective_user.id)
    await update.effective_message.reply_text(
        "Текущий ввод отменён. Чтобы начать заново, напиши /start."
    )


async def admin_panel(update: Update, context: ContextTypes.DEFAULT_TYPE):
    if ADMIN_ID is None or update.effective_user.id != ADMIN_ID:
        await update.effective_message.reply_text("⛔ Нет доступа.")
        return

    with db_connect() as conn:
        users_count = conn.execute("SELECT COUNT(*) FROM users").fetchone()[0]
        promo_count = conn.execute("SELECT COUNT(*) FROM promos").fetchone()[0]

    await update.effective_message.reply_text(
        "👑 Админ-панель\n\n"
        f"Пользователей: {users_count}\n"
        f"Промокодов: {promo_count}\n\n"
        "Создать промокод:\n"
        "/create_promo КОД БОНУС КОЛИЧЕСТВО\n\n"
        "Пример: /create_promo SCHOOL 10 5"
    )


async def create_promo(update: Update, context: ContextTypes.DEFAULT_TYPE):
    if ADMIN_ID is None or update.effective_user.id != ADMIN_ID:
        await update.effective_message.reply_text("⛔ Нет доступа.")
        return

    try:
        if len(context.args) != 3:
            raise ValueError()
        code = context.args[0].strip().upper()
        bonus = int(context.args[1])
        uses = int(context.args[2])

        if not code or len(code) > 40 or bonus < 1 or uses < 1:
            raise ValueError()

        with db_connect() as conn:
            conn.execute(
                """INSERT INTO promos (code, uses_left, bonus_amount)
                   VALUES (?, ?, ?)
                   ON CONFLICT(code) DO UPDATE SET
                   uses_left = excluded.uses_left,
                   bonus_amount = excluded.bonus_amount""",
                (code, uses, bonus),
            )

        await update.effective_message.reply_text(
            f"Промокод {code} создан.\nБонус: {bonus} решений.\nАктиваций: {uses}."
        )
    except (ValueError, IndexError):
        await update.effective_message.reply_text(
            "Формат команды:\n/create_promo КОД БОНУС КОЛИЧЕСТВО\n"
            "Пример: /create_promo SCHOOL 10 5"
        )


async def enter_promo(update: Update, context: ContextTypes.DEFAULT_TYPE):
    user = get_user(update.effective_user.id)
    if not user or user[4]:
        await update.effective_message.reply_text("Сначала закончи регистрацию через /start.")
        return
    context.user_data["awaiting_promo"] = True
    await update.effective_message.reply_text(
        "Введи промокод одним сообщением. Для отмены напиши /cancel."
    )


# -------------------- РЕГИСТРАЦИЯ И ТЕКСТОВЫЕ СООБЩЕНИЯ --------------------

async def handle_registration_text(update: Update, context: ContextTypes.DEFAULT_TYPE, user):
    user_id = update.effective_user.id
    step = user[4]
    value = update.effective_message.text.strip()

    if not value:
        await update.effective_message.reply_text("Сообщение пустое. Попробуй ещё раз.")
        return

    if step == "region":
        update_registration(user_id, "region", value, "school")
        await update.effective_message.reply_text("Теперь напиши номер своей школы:")
    elif step == "school":
        update_registration(user_id, "school", value, "class_name")
        await update.effective_message.reply_text("И последнее: напиши свой класс (например, 7А):")
    elif step == "class_name":
        update_registration(user_id, "class_name", value, "")
        finish_registration(user_id)
        await update.effective_message.reply_text(
            "Готово! Профиль сохранён. Теперь отправь текст или фото задания.\n"
            "Команда /help — подсказки."
        )


async def handle_text_task(update: Update, context: ContextTypes.DEFAULT_TYPE):
    user_id = update.effective_user.id
    user = get_user(user_id)

    if not user or user[4]:
        await update.effective_message.reply_text("Сначала настрой профиль командой /start.")
        return

    text = update.effective_message.text.strip()
    if not text:
        return

    if context.user_data.get("awaiting_promo"):
        context.user_data["awaiting_promo"] = False
        ok, result = redeem_promo(user_id, text)
        await update.effective_message.reply_text(("🎉 " if ok else "❌ ") + result)
        return

    if context.user_data.get("waiting_for_edit"):
        context.user_data["waiting_for_edit"] = False
        context.user_data["current_task"] = text
        await ask_style(update.effective_message)
        return

    context.user_data["current_task"] = text
    await ask_style(update.effective_message)


# -------------------- ФОТО И РАСПОЗНАВАНИЕ --------------------

async def handle_photo(update: Update, context: ContextTypes.DEFAULT_TYPE):
    user = get_user(update.effective_user.id)
    if not user or user[4]:
        await update.effective_message.reply_text("Сначала настрой профиль командой /start.")
        return

    status = await update.effective_message.reply_text("Смотрю на фото и распознаю текст... 👀")
    try:
        photo = update.effective_message.photo[-1]
        telegram_file = await photo.get_file()
        file_bytes = bytes(await telegram_file.download_as_bytearray())

        prompt = (
            "Распознай текст задания на изображении. "
            "Сохрани формулы, числа, знаки и нумерацию. "
            "Если часть текста неразборчива, отметь её как [неразборчиво]. "
            "Выведи только распознанный текст, не решай задание."
        )
        recognized_text = await generate_content([
            prompt,
            types.Part.from_bytes(data=file_bytes, mime_type="image/jpeg"),
        ])

        context.user_data["current_task"] = recognized_text
        keyboard = [
            [InlineKeyboardButton("✅ Всё верно, продолжить", callback_data="ocr_yes")],
            [InlineKeyboardButton("✏️ Исправить текст", callback_data="ocr_edit")],
        ]
        await status.edit_text(
            "Вот что удалось распознать:\n\n"
            f"{recognized_text[:3000]}\n\n"
            "Проверь, правильно ли распознано задание.",
            reply_markup=InlineKeyboardMarkup(keyboard),
        )
    except Exception as error:
        await status.edit_text(f"Не получилось прочитать фото.\n{friendly_ai_error(error)}")


# -------------------- КНОПКИ И РЕШЕНИЕ --------------------

async def handle_callback(update: Update, context: ContextTypes.DEFAULT_TYPE):
    query = update.callback_query
    await query.answer()
    data = query.data or ""

    if data == "ocr_yes":
        task = context.user_data.get("current_task")
        if not task:
            await query.message.reply_text("Задание не найдено. Отправь фото ещё раз.")
            return
        await ask_style(query.message)
        return

    if data == "ocr_edit":
        context.user_data["waiting_for_edit"] = True
        await query.message.edit_text("Напиши исправленный текст задания одним сообщением.")
        return

    if data.startswith("style_"):
        task = context.user_data.get("current_task", "")
        if not task:
            await query.message.reply_text("Сначала отправь задание.")
            return

        allowed_styles = {
            "style_short": "Дай краткое решение: основные шаги и итоговый ответ.",
            "style_normal": "Дай понятное решение с основными шагами и пояснениями.",
            "style_detailed": "Дай подробное пошаговое объяснение, поясни используемые правила и проверь результат.",
        }
        style_instruction = allowed_styles.get(data)
        if not style_instruction:
            return

        allowed, reason = consume_request(query.from_user.id)
        if not allowed:
            await query.message.reply_text(reason)
            return

        await query.message.edit_text("Решаю задание... ⏳")
        user = get_user(query.from_user.id)
        class_info = f"Уровень обучения: {user[2]}." if user and user[2] else ""

        prompt = (
            "Ты учебный помощник. Помоги разобраться с заданием. "
            "Решай корректно, не выдумывай условия. "
            "Если данных недостаточно, скажи об этом. "
            "Покажи ход решения и итоговый ответ. "
            f"{class_info} {style_instruction}\n\n"
            f"Задание:\n{task}"
        )

        try:
            answer = await generate_content(prompt)
            context.user_data["last_solution"] = answer
            keyboard = [[
                InlineKeyboardButton("🤔 Почему такой ответ?", callback_data="explain")
            ]]
            await edit_long_text(query, answer, InlineKeyboardMarkup(keyboard))
        except Exception as error:
            await query.message.edit_text(friendly_ai_error(error))
        return

    if data == "explain":
        task = context.user_data.get("current_task", "")
        solution = context.user_data.get("last_solution", "")
        if not task or not solution:
            await query.message.reply_text("Сначала получи решение задания.")
            return

        await query.message.edit_text("Готовлю подробное объяснение... ✍️")
        prompt = (
            "Объясни ученику, почему приведённое решение верно. "
            "Разбери логику по шагам, поясни правила и проверь вычисления. "
            "Если в исходном решении есть ошибка, честно укажи на неё.\n\n"
            f"Задание:\n{task}\n\n"
            f"Полученное решение:\n{solution}"
        )
        try:
            explanation = await generate_content(prompt)
            await edit_long_text(query, "💡 Подробное объяснение:\n\n" + explanation)
        except Exception as error:
            await query.message.edit_text(friendly_ai_error(error))


# -------------------- ОБРАБОТЧИК НЕИЗВЕСТНЫХ ОШИБОК --------------------

async def error_handler(update: object, context: ContextTypes.DEFAULT_TYPE):
    logger.error("Необработанная ошибка при обработке обновления: %s", context.error)
    try:
        if isinstance(update, Update) and update.effective_message:
            await update.effective_message.reply_text(
                "Произошла внутренняя ошибка. Попробуй ещё раз позже."
            )
    except Exception:
        logger.exception("Не удалось отправить сообщение об ошибке.")


# -------------------- ЗАПУСК --------------------

def main():
    if not TELEGRAM_TOKEN:
        raise RuntimeError("Не задана переменная окружения TELEGRAM_TOKEN.")
    if not GEMINI_API_KEY:
        raise RuntimeError("Не задана переменная окружения GEMINI_API_KEY.")
    if ADMIN_ID_RAW and ADMIN_ID is None:
        raise RuntimeError("ADMIN_ID должен содержать только цифры.")

    init_db()

    # Flask нужен только если Render запускает приложение как Web Service.
    threading.Thread(target=run_web, daemon=True).start()

    application = Application.builder().token(TELEGRAM_TOKEN).build()

    application.add_handler(CommandHandler("start", start))
    application.add_handler(CommandHandler("help", help_command))
    application.add_handler(CommandHandler("profile", profile_command))
    application.add_handler(CommandHandler("cancel", cancel_command))
    application.add_handler(CommandHandler("promo", enter_promo))
    application.add_handler(CommandHandler("admin", admin_panel))
    application.add_handler(CommandHandler("create_promo", create_promo))

    application.add_handler(CallbackQueryHandler(handle_callback))
    application.add_handler(MessageHandler(filters.PHOTO, handle_photo))
    application.add_handler(MessageHandler(filters.TEXT & ~filters.COMMAND, handle_text_task))

    application.add_error_handler(error_handler)

    logger.info("Бот запускается. Модель Gemini: %s", GEMINI_MODEL)
    application.run_polling()


if __name__ == "__main__":
    main()
