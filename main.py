
import os
import re
import io
import uuid
import random
import logging
import sqlite3
import threading
import asyncio
from contextlib import contextmanager
from datetime import datetime, date, timedelta, timezone
from typing import Optional

from flask import Flask
from google import genai
from google.genai import types
from telegram import (
    Update, InlineKeyboardButton, InlineKeyboardMarkup,
    LabeledPrice, InputFile
)
from telegram.ext import (
    Application, CommandHandler, MessageHandler,
    CallbackQueryHandler, PreCheckoutQueryHandler,
    ContextTypes, filters
)
from PIL import Image, ImageDraw, ImageFont

# ================= CONFIG =================

logging.basicConfig(
    format="%(asctime)s - %(name)s - %(levelname)s - %(message)s",
    level=logging.INFO
)
logger = logging.getLogger("gosha_bot")

def env(name, default=""):
    return os.getenv(name, default).strip()

TELEGRAM_TOKEN = env("TELEGRAM_TOKEN")
GEMINI_API_KEY = env("GEMINI_API_KEY")
GEMINI_MODEL = env("GEMINI_MODEL", "gemini-2.0-flash")
DB_PATH = env("DB_PATH", "users.db")

try:
    ADMIN_ID = int(env("ADMIN_ID"))
except ValueError:
    ADMIN_ID = None

BOT_NAME = "Гоша"
FREE_DAILY_LIMIT = 2
MSK_TZ = timezone(timedelta(hours=3))

client = genai.Client(api_key=GEMINI_API_KEY) if GEMINI_API_KEY else None

PACKAGES = {
    "pack_10": {"title": "10 решений", "amount": 10, "stars": 20},
    "pack_50": {"title": "50 решений", "amount": 50, "stars": 75},
    "pack_200": {"title": "200 решений", "amount": 200, "stars": 250},
    "sub_1m_15": {"title": "Подписка на месяц", "amount": 0, "stars": 100},
    "sub_1m_unl": {"title": "Безлимит на месяц", "amount": 0, "stars": 115},
    "sub_3m_unl": {"title": "Безлимит на 3 месяца", "amount": 0, "stars": 250},
    "sub_6m_unl": {"title": "Безлимит на 6 месяцев", "amount": 0, "stars": 400},
}

CITIES = [
    "Москва", "Санкт-Петербург", "Иваново", "Казань",
    "Ярославль", "Владимир", "Нижний Новгород",
    "Екатеринбург", "Самара", "Воронеж", "Краснодар",
    "Тула", "Тверь", "Пермь", "Уфа", "Омск", "Тюмень"
]

# ================= DATABASE =================

@contextmanager
def db_connect():
    conn = sqlite3.connect(DB_PATH, timeout=30)
    conn.row_factory = sqlite3.Row
    conn.execute("PRAGMA busy_timeout=30000")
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
            registration_step TEXT DEFAULT '',
            sub_expires_at TEXT,
            sub_type TEXT,
            nickname TEXT DEFAULT ''
        )
        """)

        conn.execute("""
        CREATE TABLE IF NOT EXISTS daily_usage (
            user_id INTEGER,
            usage_date TEXT,
            request_count INTEGER DEFAULT 0,
            PRIMARY KEY(user_id, usage_date)
        )
        """)

        conn.execute("""
        CREATE TABLE IF NOT EXISTS promos (
            code TEXT PRIMARY KEY,
            uses_left INTEGER,
            bonus_amount INTEGER
        )
        """)

        conn.execute("""
        CREATE TABLE IF NOT EXISTS promo_uses (
            user_id INTEGER,
            code TEXT,
            PRIMARY KEY(user_id, code)
        )
        """)

        conn.execute("""
        CREATE TABLE IF NOT EXISTS user_works (
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            user_id INTEGER,
            subject TEXT,
            work_type TEXT,
            photo_file_id TEXT
        )
        """)

        conn.execute("""
        CREATE TABLE IF NOT EXISTS shop_packages (
            package_id TEXT PRIMARY KEY,
            title TEXT,
            amount INTEGER,
            stars INTEGER,
            active INTEGER DEFAULT 1
        )
        """)

        conn.execute("""
        CREATE TABLE IF NOT EXISTS star_payments (
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            user_id INTEGER,
            package_id TEXT,
            stars INTEGER,
            charge_id TEXT UNIQUE
        )
        """)

        for key, p in PACKAGES.items():
            conn.execute("""
            INSERT OR IGNORE INTO shop_packages
            (package_id, title, amount, stars)
            VALUES (?, ?, ?, ?)
            """, (key, p["title"], p["amount"], p["stars"]))

        conn.execute("""
        INSERT OR IGNORE INTO promos
        VALUES ('SLEEP', 25, 15)
        """)


def ensure_user(user_id):
    with db_connect() as conn:
        conn.execute(
            "INSERT OR IGNORE INTO users (user_id) VALUES (?)",
            (user_id,)
        )


def get_user(user_id):
    with db_connect() as conn:
        row = conn.execute(
            "SELECT region, school, class_name, bonus_requests, "
            "registration_step, sub_expires_at, sub_type, nickname "
            "FROM users WHERE user_id=?",
            (user_id,)
        ).fetchone()
        return tuple(row) if row else None


def update_user(user_id, field, value, step=""):
    allowed = {"nickname", "region", "school", "class_name"}
    if field not in allowed:
        raise ValueError("Недопустимое поле")
    with db_connect() as conn:
        conn.execute(
            f"UPDATE users SET {field}=?, registration_step=? WHERE user_id=?",
            (value[:100], step, user_id)
        )


def get_daily_used(user_id, conn=None):
    today = datetime.now(MSK_TZ).date().isoformat()
    if conn is None:
        with db_connect() as db:
            return get_daily_used(user_id, db)

    row = conn.execute(
        "SELECT request_count FROM daily_usage "
        "WHERE user_id=? AND usage_date=?",
        (user_id, today)
    ).fetchone()

    return int(row["request_count"]) if row else 0


def consume_request(user_id, cost=1):
    if user_id == ADMIN_ID:
        return True, "OK"

    today = datetime.now(MSK_TZ).date().isoformat()

    with db_connect() as conn:
        conn.execute("BEGIN IMMEDIATE")

        user = conn.execute(
            "SELECT bonus_requests, sub_expires_at, sub_type "
            "FROM users WHERE user_id=?",
            (user_id,)
        ).fetchone()

        if not user:
            return False, "Сначала настрой профиль."

        bonus = int(user["bonus_requests"] or 0)
        sub_exp = user["sub_expires_at"]
        sub_type = user["sub_type"]

        active = False
        if sub_exp:
            try:
                active = datetime.now() < datetime.fromisoformat(sub_exp)
            except ValueError:
                active = False

        if bonus >= 999999:
            return True, "OK"

        if active and sub_type == "sub_1m_15":
            used = get_daily_used(user_id, conn)
            if used + cost > 15:
                return False, "Дневной лимит подписки исчерпан."
            conn.execute("""
            INSERT INTO daily_usage VALUES (?, ?, ?)
            ON CONFLICT(user_id, usage_date)
            DO UPDATE SET request_count=request_count+excluded.request_count
            """, (user_id, today, cost))
            return True, "OK"

        if active:
            return True, "OK"

        if bonus >= cost:
            conn.execute(
                "UPDATE users SET bonus_requests=bonus_requests-? "
                "WHERE user_id=?",
                (cost, user_id)
            )
            return True, "OK"

        used = get_daily_used(user_id, conn)
        if used + cost > FREE_DAILY_LIMIT:
            return False, "Бесплатный дневной лимит исчерпан."

        conn.execute("""
        INSERT INTO daily_usage VALUES (?, ?, ?)
        ON CONFLICT(user_id, usage_date)
        DO UPDATE SET request_count=request_count+excluded.request_count
        """, (user_id, today, cost))

        return True, "OK"


def get_user_works(user_id):
    with db_connect() as conn:
        rows = conn.execute(
            "SELECT id, subject, work_type FROM user_works "
            "WHERE user_id=? ORDER BY id DESC LIMIT 20",
            (user_id,)
        ).fetchall()
        return [tuple(row) for row in rows]


def get_packages():
    with db_connect() as conn:
        rows = conn.execute(
            "SELECT package_id, title, amount, stars "
            "FROM shop_packages WHERE active=1"
        ).fetchall()

    return {
        r["package_id"]: {
            "title": r["title"],
            "amount": r["amount"],
            "stars": r["stars"]
        } for r in rows
    }


# ================= GEMINI =================

async def generate_content(contents, system_instruction=None):
    if client is None:
        raise RuntimeError("Не задан GEMINI_API_KEY")

    response = await client.aio.models.generate_content(
        model=GEMINI_MODEL,
        contents=contents,
        config=types.GenerateContentConfig(
            temperature=0.2,
            system_instruction=system_instruction
        )
    )

    if not response.text:
        raise RuntimeError("Пустой ответ Gemini")

    return response.text.strip()


async def solve_task(task, level, nickname):
    levels = {
        "weak": "Объясни максимально просто, короткими шагами.",
        "medium": "Дай обычное школьное решение с объяснениями.",
        "strong": "Дай подробное решение с проверкой и объяснением каждого шага."
    }

    prompt = f"""
Ты — школьный помощник.
Имя ученика: {nickname}.
Уровень: {levels.get(level, levels['medium'])}

Задание:
{task}

Отвечай на русском.
Не выдумывай данные.
Объясняй ход решения.
В конце обязательно напиши итоговый ответ.
"""

    return await generate_content(prompt)


# ================= IMAGE =================

def load_font(size):
    paths = [
        "/usr/share/fonts/truetype/dejavu/DejaVuSans.ttf",
        "DejaVuSans.ttf"
    ]

    for path in paths:
        try:
            return ImageFont.truetype(path, size)
        except OSError:
            pass

    return ImageFont.load_default()


def create_notebook_image(text):
    width, height = 1200, 1600
    img = Image.new("RGB", (width, height), "white")
    draw = ImageDraw.Draw(img)

    for y in range(45, height, 45):
        draw.line((0, y, width, y), fill=(215, 225, 235))

    draw.line((85, 0, 85, height), fill=(230, 160, 160), width=2)

    font = load_font(29)
    y = 65
    margin = 115
    max_width = width - margin - 50
    line_height = 44

    for paragraph in text.splitlines():
        words = paragraph.split()
        if not words:
            y += line_height
            continue

        current = ""
        for word in words:
            candidate = f"{current} {word}".strip()

            if draw.textbbox((0, 0), candidate, font=font)[2] <= max_width:
                current = candidate
            else:
                if y > height - 130:
                    break
                draw.text((margin, y), current, font=font, fill=(15, 30, 70))
                y += line_height
                current = word

        if y <= height - 130 and current:
            draw.text((margin, y), current, font=font, fill=(15, 30, 70))
            y += line_height

        if y > height - 130:
            break

    bio = io.BytesIO()
    bio.name = "solution.png"
    img.save(bio, format="PNG")
    bio.seek(0)
    return bio


def create_pdf(text):
    image = create_notebook_image(text)
    page = Image.open(image).convert("RGB")
    output = io.BytesIO()
    page.save(output, format="PDF", resolution=150)
    output.name = "solution.pdf"
    output.seek(0)
    return output


# ================= FLASK =================

web_app = Flask(__name__)

@web_app.route("/")
def home():
    return "OK", 200


def run_web():
    port = int(env("PORT", "8080"))
    web_app.run(host="0.0.0.0", port=port, use_reloader=False)


# ================= KEYBOARDS =================

def main_menu(user_id):
    rows = [
        [InlineKeyboardButton("🚀 Решить задание", callback_data="menu_solve")],
        [InlineKeyboardButton("💬 Поболтать", callback_data="menu_chat")],
        [
            InlineKeyboardButton("👤 Профиль", callback_data="menu_profile"),
            InlineKeyboardButton("💎 Баланс", callback_data="menu_balance")
        ],
        [
            InlineKeyboardButton("🛒 Магазин", callback_data="shop_open"),
            InlineKeyboardButton("🎁 Промокод", callback_data="menu_promo")
        ],
        [
            InlineKeyboardButton("📂 Мои работы", callback_data="menu_works"),
            InlineKeyboardButton("🤖 О боте", callback_data="menu_about")
        ],
        [InlineKeyboardButton("🆘 Поддержка", callback_data="menu_support")]
    ]

    if user_id == ADMIN_ID:
        rows.append([
            InlineKeyboardButton("👑 Админка", callback_data="admin_panel")
        ])

    return InlineKeyboardMarkup(rows)


def profile_keyboard():
    return InlineKeyboardMarkup([
        [
            InlineKeyboardButton("Изменить город", callback_data="edit_city"),
            InlineKeyboardButton("Изменить класс", callback_data="edit_class")
        ],
        [InlineKeyboardButton("Изменить школу", callback_data="edit_school")],
        [InlineKeyboardButton("⬅️ Назад", callback_data="menu_home")]
    ])


def shop_keyboard():
    rows = [
        [InlineKeyboardButton(
            f"{p['title']} — {p['stars']} ⭐",
            callback_data=f"buy:{key}"
        )]
        for key, p in get_packages().items()
    ]

    rows.append([
        InlineKeyboardButton("⬅️ Назад", callback_data="menu_home")
    ])

    return InlineKeyboardMarkup(rows)


# ================= COMMANDS =================

async def start(update: Update, context: ContextTypes.DEFAULT_TYPE):
    user_id = update.effective_user.id
    ensure_user(user_id)
    user = get_user(user_id)

    context.user_data.clear()

    if not user or user[4] or not user[0]:
        with db_connect() as conn:
            conn.execute(
                "UPDATE users SET registration_step='nickname' WHERE user_id=?",
                (user_id,)
            )

        await update.message.reply_text(
            f"👋 Привет! Я {BOT_NAME}.\n\nКак мне к тебе обращаться?"
        )
        return

    await update.message.reply_text(
        f"С возвращением, {user[7] or 'друг'}!",
        reply_markup=main_menu(user_id)
    )


async def help_command(update: Update, context: ContextTypes.DEFAULT_TYPE):
    await update.message.reply_text(
        "📚 Помощь:\n"
        "/start — главное меню\n"
        "/profile — профиль\n"
        "/help — помощь\n"
        "/cancel — отменить действие\n\n"
        "Отправь фото или текст задания, чтобы начать."
    )


async def profile_command(update: Update, context: ContextTypes.DEFAULT_TYPE):
    user = get_user(update.effective_user.id)

    if not user:
        await update.message.reply_text("Сначала нажми /start.")
        return

    await update.message.reply_text(
        f"👤 Профиль:\n"
        f"Имя: {user[7] or 'не указано'}\n"
        f"Город: {user[0] or 'не указан'}\n"
        f"Школа: {user[1] or 'не указана'}\n"
        f"Класс: {user[2] or 'не указан'}",
        reply_markup=profile_keyboard()
    )


async def cancel_command(update: Update, context: ContextTypes.DEFAULT_TYPE):
    context.user_data.clear()
    await update.message.reply_text(
        "Действие отменено.",
        reply_markup=main_menu(update.effective_user.id)
    )


async def admin_command(update: Update, context: ContextTypes.DEFAULT_TYPE):
    if ADMIN_ID is None or update.effective_user.id != ADMIN_ID:
        await update.message.reply_text("Нет доступа.")
        return

    await update.message.reply_text(
        "👑 Панель администратора",
        reply_markup=InlineKeyboardMarkup([
            [InlineKeyboardButton("📊 Статистика", callback_data="admin_stats")],
            [InlineKeyboardButton("💰 Выдать решения", callback_data="admin_credit")]
        ])
    )


async def create_promo_command(update: Update, context: ContextTypes.DEFAULT_TYPE):
    if ADMIN_ID is None or update.effective_user.id != ADMIN_ID:
        return

    try:
        if len(context.args) != 3:
            raise ValueError

        code = context.args[0].upper()
        bonus = int(context.args[1])
        uses = int(context.args[2])

        if not re.fullmatch(r"[A-Z0-9_-]{3,30}", code):
            raise ValueError

        if bonus <= 0 or uses <= 0:
            raise ValueError

        with db_connect() as conn:
            conn.execute(
                "INSERT OR REPLACE INTO promos VALUES (?, ?, ?)",
                (code, uses, bonus)
            )

        await update.message.reply_text("✅ Промокод создан.")

    except ValueError:
        await update.message.reply_text(
            "Формат: /create_promo КОД БОНУС АКТИВАЦИИ"
        )


# ================= TEXT HANDLER =================

async def handle_text(update: Update, context: ContextTypes.DEFAULT_TYPE):
    user_id = update.effective_user.id
    text = update.message.text.strip()

    ensure_user(user_id)
    user = get_user(user_id)

    if context.user_data.get("editing_profile"):
        field = context.user_data.pop("editing_profile")

        if field == "region":
            city = next(
                (c for c in CITIES if c.casefold() == text.casefold()),
                None
            )

            if not city:
                context.user_data["editing_profile"] = field
                await update.message.reply_text("Не нашёл город. Попробуй ещё раз.")
                return

            update_user(user_id, field, city)

        elif field == "class_name":
            match = re.fullmatch(r"(1[01]|[1-9])([А-Д])", text.upper().replace(" ", ""))

            if not match:
                context.user_data["editing_profile"] = field
                await update.message.reply_text("Напиши класс, например 8А.")
                return

            update_user(user_id, field, text.upper())

        else:
            update_user(user_id, field, text)

        await update.message.reply_text(
            "✅ Профиль обновлён.",
            reply_markup=main_menu(user_id)
        )
        return

    if user and user[4]:
        step = user[4]

        if step == "nickname":
            update_user(user_id, "nickname", text, "region")
            await update.message.reply_text("В каком городе ты живёшь?")

        elif step == "region":
            city = next(
                (c for c in CITIES if c.casefold() == text.casefold()),
                None
            )

            if not city:
                await update.message.reply_text("Напиши город из России, например Иваново.")
                return

            update_user(user_id, "region", city, "school")
            await update.message.reply_text("Напиши школу или слово «нет».")

        elif step == "school":
            school = "" if text.lower() == "нет" else text
            update_user(user_id, "school", school, "class_name")
            await update.message.reply_text("Какой ты класс? Например, 8А.")

        elif step == "class_name":
            match = re.fullmatch(r"(1[01]|[1-9])([А-Д])", text.upper().replace(" ", ""))

            if not match:
                await update.message.reply_text("Неверный формат. Например, 8А.")
                return

            update_user(user_id, "class_name", text.upper(), "")
            await update.message.reply_text(
                "✅ Регистрация завершена!",
                reply_markup=main_menu(user_id)
            )

        return

    if context.user_data.get("awaiting_promo"):
        context.user_data.pop("awaiting_promo", None)
        code = text.upper()

        with db_connect() as conn:
            conn.execute("BEGIN IMMEDIATE")

            promo = conn.execute(
                "SELECT uses_left, bonus_amount FROM promos WHERE code=?",
                (code,)
            ).fetchone()

            already = conn.execute(
                "SELECT 1 FROM promo_uses WHERE user_id=? AND code=?",
                (user_id, code)
            ).fetchone()

            if not promo or promo["uses_left"] <= 0:
                result = "❌ Промокод недействителен."

            elif already:
                result = "⚠️ Ты уже использовал этот промокод."

            else:
                conn.execute(
                    "INSERT INTO promo_uses VALUES (?, ?)",
                    (user_id, code)
                )

                conn.execute(
                    "UPDATE promos SET uses_left=uses_left-1 WHERE code=?",
                    (code,)
                )

                conn.execute(
                    "UPDATE users SET bonus_requests=bonus_requests+? WHERE user_id=?",
                    (promo["bonus_amount"], user_id)
                )

                result = f"🎉 Начислено {promo['bonus_amount']} решений!"

        await update.message.reply_text(result)
        return

    if context.user_data.get("awaiting_support"):
        context.user_data.pop("awaiting_support", None)

        if ADMIN_ID:
            await context.bot.send_message(
                ADMIN_ID,
                f"Обращение от {user_id}:\n{text[:3000]}"
            )

        await update.message.reply_text("Сообщение отправлено администратору.")
        return

    if context.user_data.get("work_step") == "subject":
        context.user_data["work_subject"] = text[:80]
        context.user_data["work_step"] = "photo"
        await update.message.reply_text("Теперь отправь фото работы.")
        return

    if context.user_data.get("chat_mode"):
        try:
            answer = await generate_content(
                text,
                f"Ты — дружелюбный помощник {BOT_NAME}. Отвечай кратко и понятно."
            )
            await update.message.reply_text(answer)
        except Exception:
            logger.exception("Chat error")
            await update.message.reply_text("Не получилось ответить. Попробуй позже.")
        return

    context.user_data["current_task"] = text

    await update.message.reply_text(
        "Как подробно объяснить задание?",
        reply_markup=InlineKeyboardMarkup([
            [InlineKeyboardButton("😴 Кратко", callback_data="style_weak")],
            [InlineKeyboardButton("🙂 Обычно", callback_data="style_medium")],
            [InlineKeyboardButton("🧠 Подробно", callback_data="style_strong")]
        ])
    )


# ================= PHOTO HANDLER =================

async def handle_photo(update: Update, context: ContextTypes.DEFAULT_TYPE):
    user_id = update.effective_user.id
    user = get_user(user_id)

    if not user or user[4]:
        await update.message.reply_text("Сначала закончи регистрацию через /start.")
        return

    photo = update.message.photo[-1]

    if context.user_data.get("work_step") == "photo":
        subject = context.user_data.get("work_subject", "Работа")

        with db_connect() as conn:
            conn.execute(
                "INSERT INTO user_works (user_id, subject, work_type, photo_file_id) "
                "VALUES (?, ?, ?, ?)",
                (user_id, subject, "Фото", photo.file_id)
            )

        context.user_data.pop("work_step", None)
        context.user_data.pop("work_subject", None)

        await update.message.reply_text("✅ Работа сохранена.")
        return

    status = await update.message.reply_text("👀 Читаю фото...")

    try:
        file = await context.bot.get_file(photo.file_id)
        image_bytes = bytes(await file.download_as_bytearray())

        prompt = (
            "Распознай школьное задание на изображении. "
            "Сохрани числа, формулы и знаки. "
            "Верни только условие, без решения."
        )

        recognized = await generate_content([
            prompt,
            types.Part.from_bytes(
                data=image_bytes,
                mime_type="image/jpeg"
            )
        ])

        context.user_data["current_task"] = recognized

        await status.edit_text(
            f"Распознанное задание:\n\n{recognized[:2500]}\n\nВыбери уровень:",
            reply_markup=InlineKeyboardMarkup([
                [InlineKeyboardButton("😴 Кратко", callback_data="style_weak")],
                [InlineKeyboardButton("🙂 Обычно", callback_data="style_medium")],
                [InlineKeyboardButton("🧠 Подробно", callback_data="style_strong")]
            ])
        )

    except Exception:
        logger.exception("Photo error")
        await status.edit_text("Не получилось прочитать фото. Попробуй отправить более чёткий снимок.")


# ================= CALLBACKS =================

async def button_callback(update: Update, context: ContextTypes.DEFAULT_TYPE):
    query = update.callback_query
    await query.answer()

    data = query.data
    user_id = query.from_user.id

    ensure_user(user_id)
    user = get_user(user_id)
    nickname = user[7] if user and user[7] else "друг"

    if data == "menu_home":
        context.user_data.clear()
        await query.edit_message_text(
            "Главное меню:",
            reply_markup=main_menu(user_id)
        )

    elif data == "menu_solve":
        context.user_data["chat_mode"] = False
        await query.edit_message_text("Отправь фото или текст задания.")

    elif data == "menu_chat":
        context.user_data["chat_mode"] = True
        await query.edit_message_text("Напиши сообщение Гоше.")

    elif data == "menu_profile":
        user = get_user(user_id)
        await query.edit_message_text(
            f"👤 Профиль:\nИмя: {user[7] or 'нет'}\n"
            f"Город: {user[0] or 'нет'}\n"
            f"Школа: {user[1] or 'нет'}\n"
            f"Класс: {user[2] or 'нет'}",
            reply_markup=profile_keyboard()
        )

    elif data == "menu_balance":
        await query.edit_message_text(
            f"💎 Бонусные решения: {get_balance(user_id)}\n"
            f"🎁 Бесплатно сегодня: "
            f"{max(0, FREE_DAILY_LIMIT-get_daily_used(user_id))}",
            reply_markup=main_menu(user_id)
        )

    elif data == "shop_open":
        await query.edit_message_text(
            "🛒 Магазин:",
            reply_markup=shop_keyboard()
        )

    elif data.startswith("buy:"):
        package_id = data.split(":", 1)[1]
        package = get_packages().get(package_id)

        if not package:
            await query.edit_message_text("Товар недоступен.")
            return

        await context.bot.send_invoice(
            chat_id=user_id,
            title=package["title"][:32],
            description="Покупка в учебном боте",
            payload=f"gdz:{package_id}",
            provider_token="",
            currency="XTR",
            prices=[
                LabeledPrice(
                    label=package["title"],
                    amount=package["stars"]
                )
            ]
        )

        await query.edit_message_text("Счёт отправлен в чат.")

    elif data == "menu_promo":
        context.user_data["awaiting_promo"] = True
        await query.edit_message_text("Введи промокод. Для отмены — /cancel.")

    elif data == "menu_works":
        works = get_user_works(user_id)

        if not works:
            message = "📂 Сохранённых работ пока нет."
        else:
            message = "📂 Твои работы:\n\n" + "\n".join(
                f"• {w[1]} ({w[2]})" for w in works
            )

        await query.edit_message_text(
            message,
            reply_markup=InlineKeyboardMarkup([
                [InlineKeyboardButton("➕ Добавить", callback_data="work_add")],
                [InlineKeyboardButton("⬅️ Назад", callback_data="menu_home")]
            ])
        )

    elif data == "work_add":
        context.user_data["work_step"] = "subject"
        await query.edit_message_text("Напиши название работы или предмет.")

    elif data == "menu_about":
        await query.edit_message_text(
            f"🤖 Я {BOT_NAME}, учебный помощник. "
            "Могу помогать разбирать задания по фото и тексту."
        )

    elif data == "menu_support":
        context.user_data["awaiting_support"] = True
        await query.edit_message_text("Опиши проблему одним сообщением.")

    elif data in ("edit_city", "edit_class", "edit_school"):
        field = {
            "edit_city": "region",
            "edit_class": "class_name",
            "edit_school": "school"
        }[data]

        context.user_data["editing_profile"] = field

        prompts = {
            "region": "Напиши новый город:",
            "class_name": "Напиши новый класс:",
            "school": "Напиши новую школу:"
        }

        await query.edit_message_text(prompts[field])

    elif data.startswith("style_"):
        task = context.user_data.get("current_task")

        if not task:
            await query.edit_message_text("Задание потерялось. Отправь его ещё раз.")
            return

        level = data.replace("style_", "")
        cost = 2 if level == "strong" else 1

        allowed, reason = consume_request(user_id, cost)

        if not allowed:
            await query.edit_message_text(f"❌ {reason}")
            return

        await query.edit_message_text("⏳ Решаю задание...")

        try:
            answer = await solve_task(task, level, nickname)
            context.user_data["last_solution"] = answer

            loop = asyncio.get_running_loop()
            png = await loop.run_in_executor(
                None, create_notebook_image, answer
            )
            pdf = await loop.run_in_executor(
                None, create_pdf, answer
            )

            await query.message.reply_text(answer[:3900])

            await query.message.reply_photo(
                photo=InputFile(png, filename="solution.png"),
                caption="📝 Решение на листе"
            )

            await query.message.reply_document(
                document=InputFile(pdf, filename="solution.pdf"),
                caption="PDF с решением"
            )

        except Exception:
            logger.exception("Solve error")
            await query.message.reply_text(
                "Не удалось решить задание. Проверь настройки Gemini и попробуй позже."
            )

    elif data == "admin_panel":
        if user_id != ADMIN_ID or ADMIN_ID is None:
            return

        await query.edit_message_text(
            "👑 Админ-панель:",
            reply_markup=InlineKeyboardMarkup([
                [InlineKeyboardButton("📊 Статистика", callback_data="admin_stats")],
                [InlineKeyboardButton("💰 Выдать баланс", callback_data="admin_credit")]
            ])
        )

    elif data == "admin_stats":
        if user_id != ADMIN_ID or ADMIN_ID is None:
            return

        with db_connect() as conn:
            count = conn.execute(
                "SELECT COUNT(*) AS n FROM users"
            ).fetchone()["n"]

        await query.edit_message_text(f"Пользователей: {count}")

    elif data == "admin_credit":
        if user_id != ADMIN_ID or ADMIN_ID is None:
            return

        context.user_data["admin_give_balance"] = True
        await query.edit_message_text("Отправь ID пользователя и количество решений.")


# ================= PAYMENT =================

async def precheckout_callback(update: Update, context: ContextTypes.DEFAULT_TYPE):
    query = update.pre_checkout_query

    package_id = query.invoice_payload.removeprefix("gdz:")
    package = get_packages().get(package_id)

    if (
        not package
        or query.currency != "XTR"
        or query.total_amount != package["stars"]
    ):
        await query.answer(
            ok=False,
            error_message="Счёт устарел. Открой магазин заново."
        )
        return

    await query.answer(ok=True)


async def successful_payment(update: Update, context: ContextTypes.DEFAULT_TYPE):
    payment = update.message.successful_payment
    user_id = update.effective_user.id

    package_id = payment.invoice_payload.removeprefix("gdz:")
    package = get_packages().get(package_id)

    if not package:
        await update.message.reply_text("Не удалось определить товар. Обратись в поддержку.")
        return

    if payment.currency != "XTR" or payment.total_amount != package["stars"]:
        await update.message.reply_text("Не удалось проверить платёж.")
        return

    try:
        with db_connect() as conn:
            conn.execute("BEGIN IMMEDIATE")

            conn.execute(
                "INSERT INTO star_payments "
                "(user_id, package_id, stars, charge_id) VALUES (?, ?, ?, ?)",
                (
                    user_id,
                    package_id,
                    payment.total_amount,
                    payment.telegram_payment_charge_id
                )
            )

            if package_id.startswith("sub_"):
                days = 30 if "1m" in package_id else 90 if "3m" in package_id else 180

                expiry = (
                    datetime.now() + timedelta(days=days)
                ).isoformat()

                conn.execute(
                    "UPDATE users SET sub_expires_at=?, sub_type=? WHERE user_id=?",
                    (expiry, package_id, user_id)
                )
            else:
                conn.execute(
                    "UPDATE users SET bonus_requests=bonus_requests+? WHERE user_id=?",
                    (package["amount"], user_id)
                )

    except sqlite3.IntegrityError:
        await update.message.reply_text("Этот платёж уже обработан.")
        return

    await update.message.reply_text("✅ Оплата успешно обработана!")


# ================= ADMIN TEXT =================

async def admin_text(update: Update, context: ContextTypes.DEFAULT_TYPE):
    if update.effective_user.id != ADMIN_ID:
        return False

    text = update.message.text.strip()

    if context.user_data.get("admin_give_balance"):
        context.user_data.pop("admin_give_balance", None)

        try:
            target, amount = map(int, text.split())

            if amount <= 0:
                raise ValueError

            with db_connect() as conn:
                conn.execute(
                    "UPDATE users SET bonus_requests=bonus_requests+? WHERE user_id=?",
                    (amount, target)
                )

            await update.message.reply_text("✅ Баланс обновлён.")

        except ValueError:
            await update.message.reply_text("Формат: ID количество")

        return True

    return False


# ================= SCHEDULE =================

async def morning_message(context: ContextTypes.DEFAULT_TYPE):
    with db_connect() as conn:
        users = conn.execute(
            "SELECT user_id, nickname FROM users WHERE registration_step=''"
        ).fetchall()

    for user in users:
        try:
            await context.bot.send_message(
                user["user_id"],
                random.choice([
                    "☀️ Доброе утро, {name}! Удачного дня!",
                    "🚀 С добрым утром, {name}! Пусть всё получится!"
                ]).format(name=user["nickname"] or "друг")
            )
            await asyncio.sleep(0.05)
        except Exception:
            logger.warning("Не удалось отправить утреннее сообщение")


# ================= MAIN =================

async def text_router(update: Update, context: ContextTypes.DEFAULT_TYPE):
    if await admin_text(update, context):
        return

    await handle_text(update, context)


def main():
    if not TELEGRAM_TOKEN:
        raise RuntimeError("Не задан TELEGRAM_TOKEN")

    if not GEMINI_API_KEY:
        raise RuntimeError("Не задан GEMINI_API_KEY")

    init_db()

    threading.Thread(target=run_web, daemon=True).start()

    app = Application.builder().token(TELEGRAM_TOKEN).build()

    if app.job_queue:
        app.job_queue.run_daily(
            morning_message,
            time=datetime.strptime("07:00", "%H:%M").time().replace(tzinfo=MSK_TZ),
            days=(0, 1, 2, 3, 4)
        )

    app.add_handler(CommandHandler("start", start))
    app.add_handler(CommandHandler("help", help_command))
    app.add_handler(CommandHandler("profile", profile_command))
    app.add_handler(CommandHandler("cancel", cancel_command))
    app.add_handler(CommandHandler("admin", admin_command))
    app.add_handler(CommandHandler("create_promo", create_promo_command))

    app.add_handler(CallbackQueryHandler(button_callback))
    app.add_handler(PreCheckoutQueryHandler(precheckout_callback))
    app.add_handler(MessageHandler(filters.SUCCESSFUL_PAYMENT, successful_payment))
    app.add_handler(MessageHandler(filters.TEXT & ~filters.COMMAND, text_router))
    app.add_handler(MessageHandler(filters.PHOTO, handle_photo))

    logger.info("Гоша запущен. Модель: %s", GEMINI_MODEL)
    app.run_polling(drop_pending_updates=True)


if __name__ == "__main__":
    main()

