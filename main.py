import os
import logging
import sqlite3
import threading
import uuid
from contextlib import contextmanager
from datetime import date
from typing import Optional

from flask import Flask
from google import genai
from google.genai import types
from telegram import (
    Update, InlineKeyboardButton, InlineKeyboardMarkup, LabeledPrice
)
from telegram.ext import (
    Application, CommandHandler, MessageHandler, CallbackQueryHandler,
    PreCheckoutQueryHandler, ContextTypes, filters
)

# -------------------- CONFIG --------------------
logging.basicConfig(format="%(asctime)s - %(name)s - %(levelname)s - %(message)s", level=logging.INFO)
logger = logging.getLogger("gdz_bot")

def clean_env(value: Optional[str]) -> str:
    if not value: return ""
    return "".join(ch for ch in value.strip() if ch.isprintable() and ch not in "\r\n\t")

TELEGRAM_TOKEN = clean_env(os.getenv("TELEGRAM_TOKEN"))
GEMINI_API_KEY = clean_env(os.getenv("GEMINI_API_KEY"))
ADMIN_ID_RAW = clean_env(os.getenv("ADMIN_ID"))

# ИСПРАВЛЕНИЕ: Жестко прописываем актуальную модель
GEMINI_MODEL = "gemini-flash-latest" 
DB_PATH = os.getenv("DB_PATH", "users.db").strip() or "users.db"
FREE_DAILY_LIMIT = 3

try:
    ADMIN_ID: Optional[int] = int(ADMIN_ID_RAW) if ADMIN_ID_RAW else None
except ValueError:
    ADMIN_ID = None

# ИСПРАВЛЕНИЕ: Принудительно используем версию API v1beta для поддержки фото
client = genai.Client(api_key=GEMINI_API_KEY, http_options={'api_version': 'v1beta'}) if GEMINI_API_KEY else None

DEFAULT_PACKAGES = {
    "pack_10": {"title": "10 дополнительных решений", "amount": 10, "stars": 25},
    "pack_30": {"title": "30 дополнительных решений", "amount": 30, "stars": 60},
    "pack_100": {"title": "100 дополнительных решений", "amount": 100, "stars": 150},
}

# -------------------- WEB SERVER --------------------
web_app = Flask(__name__)

@web_app.route("/")
def home(): return "GDZ bot is running", 200

def run_web():
    port = int(os.getenv("PORT", "8080"))
    web_app.run(host="0.0.0.0", port=port, use_reloader=False)

# -------------------- DATABASE --------------------
@contextmanager
def db_connect():
    conn = sqlite3.connect(DB_PATH, timeout=30)
    conn.execute("PRAGMA busy_timeout = 30000")
    conn.execute("PRAGMA foreign_keys = ON")
    try:
        yield conn
        conn.commit()
    except Exception:
        conn.rollback()
        raise
    finally:
        conn.close()

def init_db():
    folder = os.path.dirname(DB_PATH)
    if folder: os.makedirs(folder, exist_ok=True)

    with db_connect() as conn:
        conn.execute("""CREATE TABLE IF NOT EXISTS users (user_id INTEGER PRIMARY KEY, region TEXT DEFAULT '', school TEXT DEFAULT '', class_name TEXT DEFAULT '', bonus_requests INTEGER DEFAULT 0, registration_step TEXT DEFAULT '')""")
        columns = {row[1] for row in conn.execute("PRAGMA table_info(users)")}
        if "registration_step" not in columns: conn.execute("ALTER TABLE users ADD COLUMN registration_step TEXT DEFAULT ''")
        if "bonus_requests" not in columns: conn.execute("ALTER TABLE users ADD COLUMN bonus_requests INTEGER DEFAULT 0")

        conn.execute("""CREATE TABLE IF NOT EXISTS promos (code TEXT PRIMARY KEY, uses_left INTEGER NOT NULL, bonus_amount INTEGER NOT NULL)""")
        conn.execute("""CREATE TABLE IF NOT EXISTS promo_uses (user_id INTEGER NOT NULL, code TEXT NOT NULL, redeemed_at TEXT DEFAULT CURRENT_TIMESTAMP, PRIMARY KEY (user_id, code))""")
        conn.execute("""CREATE TABLE IF NOT EXISTS daily_usage (user_id INTEGER NOT NULL, usage_date TEXT NOT NULL, request_count INTEGER NOT NULL DEFAULT 0, PRIMARY KEY (user_id, usage_date))""")
        conn.execute("""CREATE TABLE IF NOT EXISTS balance_ledger (id INTEGER PRIMARY KEY AUTOINCREMENT, user_id INTEGER NOT NULL, amount INTEGER NOT NULL, reason TEXT NOT NULL, reference TEXT UNIQUE, created_at TEXT DEFAULT CURRENT_TIMESTAMP)""")
        conn.execute("""CREATE TABLE IF NOT EXISTS star_payments (id INTEGER PRIMARY KEY AUTOINCREMENT, user_id INTEGER NOT NULL, package_id TEXT NOT NULL, stars INTEGER NOT NULL, requests INTEGER NOT NULL, telegram_charge_id TEXT NOT NULL UNIQUE, provider_charge_id TEXT, created_at TEXT DEFAULT CURRENT_TIMESTAMP)""")
        conn.execute("""CREATE TABLE IF NOT EXISTS terms_acceptances (user_id INTEGER PRIMARY KEY, terms_version TEXT NOT NULL, accepted_at TEXT DEFAULT CURRENT_TIMESTAMP)""")
        conn.execute("""CREATE TABLE IF NOT EXISTS shop_packages (package_id TEXT PRIMARY KEY, title TEXT NOT NULL, amount INTEGER NOT NULL CHECK(amount > 0), stars INTEGER NOT NULL CHECK(stars > 0), active INTEGER NOT NULL DEFAULT 1, created_at TEXT DEFAULT CURRENT_TIMESTAMP)""")
        
        for package_id, package in DEFAULT_PACKAGES.items():
            conn.execute("INSERT OR IGNORE INTO shop_packages (package_id, title, amount, stars) VALUES (?, ?, ?, ?)", (package_id, package["title"], package["amount"], package["stars"]))

def get_user(user_id: int):
    with db_connect() as conn: return conn.execute("SELECT region, school, class_name, bonus_requests, registration_step FROM users WHERE user_id = ?", (user_id,)).fetchone()

def ensure_user(user_id: int):
    with db_connect() as conn: conn.execute("INSERT OR IGNORE INTO users (user_id) VALUES (?)", (user_id,))

def begin_registration(user_id: int):
    with db_connect() as conn:
        conn.execute("""INSERT INTO users (user_id, region, school, class_name, bonus_requests, registration_step) VALUES (?, '', '', '', 0, 'region') ON CONFLICT(user_id) DO UPDATE SET registration_step = 'region', region = '', school = '', class_name = ''""", (user_id,))

def update_registration(user_id: int, field: str, value: str, next_step: str):
    if field not in {"region", "school", "class_name"}: return
    with db_connect() as conn: conn.execute(f"UPDATE users SET {field} = ?, registration_step = ? WHERE user_id = ?", (value[:100], next_step, user_id))

def finish_registration(user_id: int):
    with db_connect() as conn: conn.execute("UPDATE users SET registration_step = '' WHERE user_id = ?", (user_id,))

def get_daily_used(user_id: int) -> int:
    today = date.today().isoformat()
    with db_connect() as conn:
        row = conn.execute("SELECT request_count FROM daily_usage WHERE user_id=? AND usage_date=?", (user_id, today)).fetchone()
    return row[0] if row else 0

def get_balance(user_id: int) -> int:
    with db_connect() as conn: row = conn.execute("SELECT bonus_requests FROM users WHERE user_id=?", (user_id,)).fetchone()
    return max(0, int(row[0])) if row else 0

def consume_request(user_id: int):
    today = date.today().isoformat()
    with db_connect() as conn:
        conn.execute("BEGIN IMMEDIATE")
        row = conn.execute("SELECT bonus_requests FROM users WHERE user_id=?", (user_id,)).fetchone()
        if not row: return False, "Сначала настрой профиль командой /start."
        if row[0] > 0:
            conn.execute("UPDATE users SET bonus_requests=bonus_requests-1 WHERE user_id=?", (user_id,))
            conn.execute("INSERT INTO balance_ledger (user_id, amount, reason) VALUES (?, -1, ?)", (user_id, "Использовано дополнительное решение"))
            return True, "дополнительное решение"
        row = conn.execute("SELECT request_count FROM daily_usage WHERE user_id=? AND usage_date=?", (user_id, today)).fetchone()
        used = row[0] if row else 0
        if used >= FREE_DAILY_LIMIT: return False, "Бесплатный лимит на сегодня закончился. Купи решения в магазине."
        conn.execute("""INSERT INTO daily_usage (user_id, usage_date, request_count) VALUES (?, ?, 1) ON CONFLICT(user_id, usage_date) DO UPDATE SET request_count=request_count+1""", (user_id, today))
        return True, "бесплатное решение"

def redeem_promo(user_id: int, code: str):
    code = code.strip().upper()
    with db_connect() as conn:
        conn.execute("BEGIN IMMEDIATE")
        user = conn.execute("SELECT user_id FROM users WHERE user_id=? AND registration_step=''", (user_id,)).fetchone()
        if not user: return False, "Сначала закончи регистрацию через /start."
        promo = conn.execute("SELECT uses_left, bonus_amount FROM promos WHERE code=?", (code,)).fetchone()
        if not promo or promo[0] <= 0: return False, "Промокод не найден или его активации закончились."
        if conn.execute("SELECT 1 FROM promo_uses WHERE user_id=? AND code=?", (user_id, code)).fetchone(): return False, "Ты уже активировал этот промокод."
        conn.execute("INSERT INTO promo_uses (user_id, code) VALUES (?, ?)", (user_id, code))
        conn.execute("UPDATE promos SET uses_left=uses_left-1 WHERE code=?", (code,))
        conn.execute("UPDATE users SET bonus_requests=bonus_requests+? WHERE user_id=?", (promo[1], user_id))
        conn.execute("INSERT INTO balance_ledger (user_id, amount, reason) VALUES (?, ?, ?)", (user_id, promo[1], f"Активация промокода {code}"))
        return True, f"Начислено дополнительных решений: {promo[1]}."

def get_packages(active_only: bool = True):
    query = "SELECT package_id, title, amount, stars FROM shop_packages"
    if active_only: query += " WHERE active=1"
    query += " ORDER BY amount, stars"
    with db_connect() as conn: rows = conn.execute(query).fetchall()
    return {row[0]: {"title": row[1], "amount": int(row[2]), "stars": int(row[3])} for row in rows}

def get_package(package_id: str):
    with db_connect() as conn: row = conn.execute("SELECT title, amount, stars FROM shop_packages WHERE package_id=? AND active=1", (package_id,)).fetchone()
    return {"title": row[0], "amount": int(row[1]), "stars": int(row[2])} if row else None

# -------------------- GEMINI --------------------
async def generate_content(contents):
    if client is None: raise RuntimeError("На сервере не задан GEMINI_API_KEY.")
    response = await client.aio.models.generate_content(model=GEMINI_MODEL, contents=contents, config=types.GenerateContentConfig(temperature=0.4))
    if not response.text: raise RuntimeError("Gemini вернул пустой ответ.")
    return response.text.strip()

def friendly_ai_error(error: Exception) -> str:
    logger.exception("Gemini error: %s", error)
    raw = str(error).lower()
    if "404" in raw or "not found" in raw: return "Не найдена модель Gemini. Обратитесь к администратору."
    if "429" in raw or "resource_exhausted" in raw or "quota" in raw: return "Превышен лимит запросов к Gemini. Попробуй позже."
    if "api key" in raw or "401" in raw or "403" in raw or "permission" in raw: return "Не удалось авторизоваться в Gemini."
    return "Не получилось обработать запрос. Попробуй ещё раз позже."

# -------------------- UI: PROFILE / SHOP --------------------
def main_menu_keyboard():
    return InlineKeyboardMarkup([
        [InlineKeyboardButton("📝 Решить задание", callback_data="menu_solve")],
        [InlineKeyboardButton("👤 Профиль", callback_data="menu_profile"), InlineKeyboardButton("⭐ Баланс", callback_data="menu_balance")],
        [InlineKeyboardButton("🛒 Магазин", callback_data="shop_open"), InlineKeyboardButton("🎟 Промокод", callback_data="menu_promo")],
        [InlineKeyboardButton("❓ Помощь", callback_data="menu_help")],
    ])

def profile_keyboard():
    return InlineKeyboardMarkup([
        [InlineKeyboardButton("⭐ Баланс и лимиты", callback_data="menu_balance")],
        [InlineKeyboardButton("🛒 Купить решения", callback_data="shop_open")],
        [InlineKeyboardButton("⬅️ Главное меню", callback_data="menu_home")],
    ])

def shop_keyboard():
    rows = []
    for package_id, package in get_packages().items():
        rows.append([InlineKeyboardButton(f"{package['amount']} решений — {package['stars']} ⭐", callback_data=f"buy:{package_id}")])
    rows.append([InlineKeyboardButton("⬅️ В профиль", callback_data="menu_profile")])
    return InlineKeyboardMarkup(rows)

def balance_text(user_id: int):
    bonus = get_balance(user_id)
    used = get_daily_used(user_id)
    free_left = max(0, FREE_DAILY_LIMIT - used)
    return ("⭐ Твой баланс и лимиты\n\n"
            f"Дополнительные решения: {bonus}\n"
            f"Бесплатные решения сегодня: {free_left} из {FREE_DAILY_LIMIT}\n\n"
            "Дополнительные решения не сгорают по окончании дня.")

async def show_profile(message, user_id: int):
    user = get_user(user_id)
    if not user or user[4]:
        await message.reply_text("Сначала настрой профиль командой /start.")
        return
    region, school, class_name, bonus, _ = user
    await message.reply_text(
        f"👤 Твой профиль\n\nРегион: {region or 'не указан'}\nШкола: {school or 'не указана'}\nКласс: {class_name or 'не указан'}\nДополнительные решения: {bonus}\nБесплатный лимит: {FREE_DAILY_LIMIT} в день",
        reply_markup=profile_keyboard(),
    )

TERMS_VERSION = "2026-11-30"

def has_accepted_terms(user_id: int) -> bool:
    with db_connect() as conn: row = conn.execute("SELECT terms_version FROM terms_acceptances WHERE user_id=?", (user_id,)).fetchone()
    return bool(row and row[0] == TERMS_VERSION)

def accept_terms(user_id: int):
    with db_connect() as conn:
        conn.execute("""INSERT INTO terms_acceptances (user_id, terms_version) VALUES (?, ?) ON CONFLICT(user_id) DO UPDATE SET terms_version=excluded.terms_version, accepted_at=CURRENT_TIMESTAMP""", (user_id, TERMS_VERSION))

async def show_shop(message, user_id: int):
    user = get_user(user_id)
    if not user or user[4]:
        await message.reply_text("Сначала закончи регистрацию через /start.")
        return
    if not has_accepted_terms(user_id):
        keyboard = InlineKeyboardMarkup([[InlineKeyboardButton("✅ Принимаю условия", callback_data="terms_accept")], [InlineKeyboardButton("📄 Условия покупки", callback_data="terms_show")], [InlineKeyboardButton("⬅️ В профиль", callback_data="menu_profile")]])
        await message.reply_text("Перед первой покупкой прочитай условия и подтверди согласие.", reply_markup=keyboard)
        return
    await message.reply_text("🛒 Магазин дополнительных решений\n\nВыбери пакет. Оплата проходит внутри Telegram за Stars.", reply_markup=shop_keyboard())

# -------------------- ADMIN PANEL --------------------
def is_admin(user_id: int) -> bool: return ADMIN_ID is not None and user_id == ADMIN_ID

async def admin_panel(update: Update, context: ContextTypes.DEFAULT_TYPE):
    if not is_admin(update.effective_user.id):
        await update.effective_message.reply_text("⛔ Нет доступа.")
        return
    with db_connect() as conn:
        users_count = conn.execute("SELECT COUNT(*) FROM users").fetchone()[0]
        payment_count = conn.execute("SELECT COUNT(*) FROM star_payments").fetchone()[0]
        stars_total = conn.execute("SELECT COALESCE(SUM(stars), 0) FROM star_payments").fetchone()[0]
    keyboard = InlineKeyboardMarkup([
        [InlineKeyboardButton("🛍 Товары и цены магазина", callback_data="admin_packages")],
        [InlineKeyboardButton("➕ Начислить баланс пользователю", callback_data="admin_credit")],
        [InlineKeyboardButton("📊 Статистика", callback_data="admin_stats")],
    ])
    await update.effective_message.reply_text(f"👑 Панель администратора\n\nПользователей: {users_count}\nОплаченных покупок: {payment_count}\nПолучено Stars: {stars_total} ⭐\n\nВыбери действие:", reply_markup=keyboard)

async def show_admin_packages(message):
    with db_connect() as conn: rows = conn.execute("SELECT package_id, title, amount, stars, active FROM shop_packages ORDER BY created_at").fetchall()
    lines = ["🛍 Товары магазина", ""]
    keyboard_rows = []
    for package_id, title, amount, stars, active in rows:
        status = "🟢" if active else "🔴 выключен"
        lines.append(f"{status} {title}: {amount} решений за {stars} ⭐")
        if active: keyboard_rows.append([InlineKeyboardButton(f"❌ Убрать: {title[:28]}", callback_data=f"admin_pkg_off:{package_id}")])
    if not rows: lines.append("Товаров пока нет.")
    keyboard_rows.insert(0, [InlineKeyboardButton("➕ Создать товар", callback_data="admin_pkg_add")])
    keyboard_rows.append([InlineKeyboardButton("⬅️ В админ-панель", callback_data="admin_back")])
    await message.reply_text("\n".join(lines), reply_markup=InlineKeyboardMarkup(keyboard_rows))

async def create_promo(update: Update, context: ContextTypes.DEFAULT_TYPE):
    if not is_admin(update.effective_user.id): return
    try:
        if len(context.args) != 3: raise ValueError
        code, bonus, uses = context.args[0].strip().upper(), int(context.args[1]), int(context.args[2])
        if not code or len(code) > 40 or bonus < 1 or uses < 1: raise ValueError
        with db_connect() as conn:
            conn.execute("INSERT INTO promos (code, uses_left, bonus_amount) VALUES (?, ?, ?) ON CONFLICT(code) DO UPDATE SET uses_left=excluded.uses_left, bonus_amount=excluded.bonus_amount", (code, uses, bonus))
        await update.effective_message.reply_text(f"Промокод {code} создан: +{bonus} решений, активаций: {uses}.")
    except (ValueError, IndexError):
        await update.effective_message.reply_text("Формат: /create_promo КОД БОНУС КОЛИЧЕСТВО\nПример: /create_promo SCHOOL 10 5")

# -------------------- COMMANDS --------------------
async def start(update: Update, context: ContextTypes.DEFAULT_TYPE):
    user_id = update.effective_user.id
    user = get_user(user_id)
    if user and not user[4]:
        await update.effective_message.reply_text("Привет! Твой профиль уже сохранён. Выбирай действие в меню.", reply_markup=main_menu_keyboard())
        return
    if not user: ensure_user(user_id)
    begin_registration(user_id)
    context.user_data.clear()
    await update.effective_message.reply_text("Привет! Давай настроим профиль.\nНапиши свой регион (например, Иваново):")

async def help_command(update: Update, context: ContextTypes.DEFAULT_TYPE):
    await update.effective_message.reply_text("🎓 GDZ-Помощник\n\nОтправь текст задания или фотографию. Затем выбери формат решения.\n\n/start — запуск и регистрация\n/profile — профиль, баланс и лимиты\n/shop — магазин решений\n/promo — активировать промокод\n/help — помощь\n/cancel — отменить ввод")

async def profile_command(update: Update, context: ContextTypes.DEFAULT_TYPE): await show_profile(update.effective_message, update.effective_user.id)

async def balance_command(update: Update, context: ContextTypes.DEFAULT_TYPE):
    user = get_user(update.effective_user.id)
    if not user or user[4]:
        await update.effective_message.reply_text("Сначала закончи регистрацию через /start.")
        return
    await update.effective_message.reply_text(balance_text(update.effective_user.id), reply_markup=InlineKeyboardMarkup([[InlineKeyboardButton("🛒 Купить решения", callback_data="shop_open")], [InlineKeyboardButton("⬅️ Профиль", callback_data="menu_profile")]]))

async def shop_command(update: Update, context: ContextTypes.DEFAULT_TYPE):
    user = get_user(update.effective_user.id)
    if not user or user[4]:
        await update.effective_message.reply_text("Сначала закончи регистрацию через /start.")
        return
    await show_shop(update.effective_message, update.effective_user.id)

async def cancel_command(update: Update, context: ContextTypes.DEFAULT_TYPE):
    context.user_data.clear()
    user = get_user(update.effective_user.id)
    if user and user[4]: finish_registration(update.effective_user.id)
    await update.effective_message.reply_text("Ввод отменён. Чтобы продолжить, используй меню или /start.")

async def enter_promo(update: Update, context: ContextTypes.DEFAULT_TYPE):
    user = get_user(update.effective_user.id)
    if not user or user[4]:
        await update.effective_message.reply_text("Сначала закончи регистрацию через /start.")
        return
    context.user_data["awaiting_promo"] = True
    await update.effective_message.reply_text("Введи промокод одним сообщением. Для отмены — /cancel.")

# -------------------- REGISTRATION AND TEXT INPUT --------------------
async def handle_registration_text(update: Update, user):
    user_id = update.effective_user.id
    step = user[4]
    value = update.effective_message.text.strip()
    if not value: return
    if step == "region":
        update_registration(user_id, "region", value, "school")
        await update.effective_message.reply_text("Теперь напиши номер своей школы:")
    elif step == "school":
        update_registration(user_id, "school", value, "class_name")
        await update.effective_message.reply_text("И последнее: напиши свой класс (например, 7А):")
    elif step == "class_name":
        update_registration(user_id, "class_name", value, "")
        finish_registration(user_id)
        await update.effective_message.reply_text("Готово! Профиль сохранён. Теперь отправь текст или фото задания.", reply_markup=main_menu_keyboard())

async def handle_text_task(update: Update, context: ContextTypes.DEFAULT_TYPE):
    user_id = update.effective_user.id
    text = (update.effective_message.text or "").strip()
    if not text: return

    if text.startswith("http") or text.startswith("www."):
        await update.effective_message.reply_text("Я не умею открывать ссылки. Пожалуйста, скачай файл или сделай скриншот задания и отправь сюда!")
        return

    if context.user_data.get("awaiting_support"):
        context.user_data["awaiting_support"] = False
        if ADMIN_ID:
            try:
                await context.bot.send_message(chat_id=ADMIN_ID, text=f"🆘 Обращение по оплате\nПользователь: {update.effective_user.full_name}\nID: {user_id}\n\nСообщение: {text}")
                await update.effective_message.reply_text("Обращение отправлено администратору.")
            except Exception: await update.effective_message.reply_text("Не удалось передать обращение.")
        return

    package_step = context.user_data.get("admin_package_step")
    if package_step and is_admin(user_id):
        if package_step == "title":
            context.user_data["new_package_title"] = text[:64]
            context.user_data["admin_package_step"] = "amount"
            await update.effective_message.reply_text("Сколько решений будет в товаре? Введи целое число:")
            return
        if package_step == "amount":
            try: amount = int(text)
            except ValueError: return await update.effective_message.reply_text("Введи число:")
            context.user_data["new_package_amount"] = amount
            context.user_data["admin_package_step"] = "stars"
            await update.effective_message.reply_text("Сколько Telegram Stars будет стоить товар? Введи число:")
            return
        if package_step == "stars":
            try: stars = int(text)
            except ValueError: return await update.effective_message.reply_text("Введи число:")
            package_id = "p_" + uuid.uuid4().hex[:16]
            title = context.user_data.pop("new_package_title")
            amount = context.user_data.pop("new_package_amount")
            with db_connect() as conn: conn.execute("INSERT INTO shop_packages (package_id, title, amount, stars) VALUES (?, ?, ?, ?)", (package_id, title, amount, stars))
            context.user_data.pop("admin_package_step", None)
            await update.effective_message.reply_text(f"✅ Товар создан!\nНазвание: {title}\nРешений: {amount}\nЦена: {stars} ⭐")
            await show_admin_packages(update.effective_message)
            return

    admin_balance_step = context.user_data.get("admin_balance_step")
    if admin_balance_step and is_admin(user_id):
        if admin_balance_step == "user_id":
            try: target_id = int(text)
            except ValueError: return await update.effective_message.reply_text("Введи корректный числовой ID:")
            user_exists = get_user(target_id)
            if not user_exists: return await update.effective_message.reply_text("Пользователь не найден в базе.")
            context.user_data["admin_target_id"] = target_id
            context.user_data["admin_balance_step"] = "amount"
            await update.effective_message.reply_text("Сколько решений начислить? Введи целое число:")
            return
        if admin_balance_step == "amount":
            try: amount = int(text)
            except ValueError: return await update.effective_message.reply_text("Введи число:")
            target_id = context.user_data.pop("admin_target_id")
            context.user_data.pop("admin_balance_step", None)
            with db_connect() as conn:
                conn.execute("UPDATE users SET bonus_requests=bonus_requests+? WHERE user_id=?", (amount, target_id))
            await update.effective_message.reply_text(f"✅ Начислено {amount} решений пользователю {target_id}.")
            return

    user = get_user(user_id)
    if not user:
        ensure_user(user_id)
        begin_registration(user_id)
        await update.effective_message.reply_text("Начнём регистрацию. Напиши свой регион:")
        return
    if user[4]:
        await handle_registration_text(update, user)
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

# -------------------- PHOTO OCR --------------------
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
        contents = ["Распознай текст задания на изображении. Сохрани формулы, числа, знаки и нумерацию. Выведи только распознанный текст, не решай задание.", types.Part.from_bytes(data=file_bytes, mime_type="image/jpeg")]
        recognized_text = await generate_content(contents)
        context.user_data["current_task"] = recognized_text
        keyboard = InlineKeyboardMarkup([[InlineKeyboardButton("✅ Всё верно, продолжить", callback_data="ocr_yes")], [InlineKeyboardButton("✏️ Исправить текст", callback_data="ocr_edit")]])
        await status.edit_text(f"Вот что удалось распознать:\n\n{recognized_text[:3000]}\n\nПроверь текст.", reply_markup=keyboard)
    except Exception as error:
        await status.edit_text(f"Не получилось прочитать фото.\n{friendly_ai_error(error)}")

# -------------------- PAYMENTS --------------------
async def send_package_invoice(query, context: ContextTypes.DEFAULT_TYPE, package_id: str):
    user = get_user(query.from_user.id)
    if not user or user[4]: return await query.message.reply_text("Сначала закончи регистрацию через /start.")
    package = get_package(package_id)
    if not package: return await query.message.reply_text("Пакет не найден.")
    if not has_accepted_terms(query.from_user.id): return await query.message.reply_text("Перед покупкой сначала прочитай и прими условия через /terms.")
    await context.bot.send_invoice(chat_id=query.from_user.id, title=package["title"], description=f"{package['amount']} дополнительных решений.", payload=f"gdz:{package_id}", provider_token="", currency="XTR", prices=[LabeledPrice(label=package["title"], amount=package["stars"])])

async def precheckout_callback(update: Update, context: ContextTypes.DEFAULT_TYPE):
    query = update.pre_checkout_query
    package = get_package((query.invoice_payload or "").removeprefix("gdz:"))
    if not package or query.currency != "XTR" or query.total_amount != package["stars"]:
        await query.answer(ok=False, error_message="Не удалось проверить заказ.")
        return
    await query.answer(ok=True)

async def successful_payment(update: Update, context: ContextTypes.DEFAULT_TYPE):
    payment = update.effective_message.successful_payment
    user_id = update.effective_user.id
    package = get_package((payment.invoice_payload or "").removeprefix("gdz:"))
    if not package or payment.currency != "XTR" or payment.total_amount != package["stars"]:
        return await update.effective_message.reply_text("Оплата получена, но заказ требует проверки. Напиши /paysupport.")
    charge_id = payment.telegram_payment_charge_id
    inserted = False
    with db_connect() as conn:
        conn.execute("BEGIN IMMEDIATE")
        cur = conn.execute("INSERT OR IGNORE INTO star_payments (user_id, package_id, stars, requests, telegram_charge_id, provider_charge_id) VALUES (?, ?, ?, ?, ?, ?)", (user_id, payment.invoice_payload.removeprefix("gdz:"), payment.total_amount, package["amount"], charge_id, payment.provider_payment_charge_id))
        inserted = cur.rowcount == 1
        if inserted:
            conn.execute("UPDATE users SET bonus_requests=bonus_requests+? WHERE user_id=?", (package["amount"], user_id))
            conn.execute("INSERT INTO balance_ledger (user_id, amount, reason, reference) VALUES (?, ?, ?, ?)", (user_id, package["amount"], f"Покупка за {payment.total_amount} Telegram Stars", f"payment:{charge_id}"))
    if inserted: await update.effective_message.reply_text(f"⭐ Оплата прошла успешно!\nНачислено {package['amount']} решений.", reply_markup=main_menu_keyboard())
    else: await update.effective_message.reply_text("Этот платёж уже был обработан.")

async def paysupport_command(update: Update, context: ContextTypes.DEFAULT_TYPE):
    context.user_data["awaiting_support"] = True
    await update.effective_message.reply_text("Опиши проблему с оплатой одним сообщением. Для отмены напиши /cancel.")

async def terms_command(update: Update, context: ContextTypes.DEFAULT_TYPE):
    keyboard = InlineKeyboardMarkup([[InlineKeyboardButton("✅ Принимаю условия", callback_data="terms_accept")], [InlineKeyboardButton("⬅️ В магазин", callback_data="shop_open")]])
    await update.effective_message.reply_text("Условия: начисление только после оплаты Telegram. Покупки не переводятся между аккаунтами. Вопросы: /paysupport.", reply_markup=keyboard)

# -------------------- CALLBACKS --------------------
async def handle_callback(update: Update, context: ContextTypes.DEFAULT_TYPE):
    query = update.callback_query
    await query.answer()
    data = query.data or ""
    user_id = query.from_user.id

    if data == "menu_home": await query.message.reply_text("Главное меню:", reply_markup=main_menu_keyboard())
    elif data == "menu_profile": await show_profile(query.message, user_id)
    elif data == "menu_balance": await query.message.reply_text(balance_text(user_id), reply_markup=InlineKeyboardMarkup([[InlineKeyboardButton("🛒 Купить решения", callback_data="shop_open")], [InlineKeyboardButton("⬅️ Профиль", callback_data="menu_profile")]]))
    elif data == "shop_open": await show_shop(query.message, user_id)
    elif data == "terms_show": await terms_command(Update(update.update_id, message=query.message), context)
    elif data == "terms_accept":
        accept_terms(user_id)
        await query.message.reply_text("Спасибо! Условия приняты.")
        await show_shop(query.message, user_id)
    elif data == "menu_promo":
        context.user_data["awaiting_promo"] = True
        await query.message.reply_text("Введи промокод одним сообщением. Для отмены — /cancel.")
    elif data == "menu_help": await query.message.reply_text("Отправь текст или фото задания. Выбери формат решения. В профиле доступны баланс, лимит и магазин.")
    elif data == "menu_solve": await query.message.reply_text("Отправь фотографию или текст задания.")
    elif data.startswith("buy:"): await send_package_invoice(query, context, data.split(":", 1)[1])
    elif data == "admin_back":
        if is_admin(user_id): await admin_panel(Update(update.update_id, message=query.message), context)
    elif data == "admin_packages":
        if is_admin(user_id): await show_admin_packages(query.message)
    elif data == "admin_pkg_add":
        if is_admin(user_id):
            context.user_data["admin_package_step"] = "title"
            await query.message.reply_text("Создание товара.\nШаг 1: введи название товара (например, «Пакет 50 решений»).\nДля отмены — /cancel.")
    elif data.startswith("admin_pkg_off:"):
        if is_admin(user_id):
            with db_connect() as conn: conn.execute("UPDATE shop_packages SET active=0 WHERE package_id=?", (data.split(":", 1)[1],))
            await query.message.reply_text("Товар скрыт из магазина.")
            await show_admin_packages(query.message)
    elif data == "admin_credit":
        if is_admin(user_id):
            context.user_data["admin_balance_step"] = "user_id"
            await query.message.reply_text("Введи Telegram ID пользователя для начисления решений.\nДля отмены — /cancel.")
    elif data == "admin_stats":
        if is_admin(user_id):
            with db_connect() as conn:
                users_count = conn.execute("SELECT COUNT(*) FROM users").fetchone()[0]
                payments_count = conn.execute("SELECT COUNT(*) FROM star_payments").fetchone()[0]
                stars_total = conn.execute("SELECT COALESCE(SUM(stars),0) FROM star_payments").fetchone()[0]
                requests_sold = conn.execute("SELECT COALESCE(SUM(requests),0) FROM star_payments").fetchone()[0]
            await query.message.reply_text(f"📊 Статистика\n\nПользователей: {users_count}\nПокупок: {payments_count}\nПолучено Stars: {stars_total} ⭐\nПродано решений: {requests_sold}")
    elif data == "ocr_yes":
        if context.user_data.get("current_task"): await ask_style(query.message)
        else: await query.message.reply_text("Задание не найдено. Отправь фото ещё раз.")
    elif data == "ocr_edit":
        context.user_data["waiting_for_edit"] = True
        await query.message.edit_text("Напиши исправленный текст задания одним сообщением.")
    elif data.startswith("style_"):
        task = context.user_data.get("current_task", "")
        if not task: return await query.message.reply_text("Сначала отправь задание.")
        styles = {"style_short": "Дай краткое решение.", "style_normal": "Дай понятное решение.", "style_detailed": "Дай подробное пошаговое решение."}
        instruction = styles.get(data)
        allowed, reason = consume_request(user_id)
        if not allowed: return await query.message.reply_text(reason, reply_markup=InlineKeyboardMarkup([[InlineKeyboardButton("⭐ Баланс", callback_data="menu_balance")], [InlineKeyboardButton("🛒 Магазин", callback_data="shop_open")]]))
        await query.message.edit_text("Решаю задание... ⏳")
        user = get_user(user_id)
        prompt = f"Ты школьный помощник. Реши задание точно. {user[2] if user else ''} {instruction}\n\nЗадание:\n{task}"
        try:
            answer = await generate_content(prompt)
            context.user_data["last_solution"] = answer
            keyboard = InlineKeyboardMarkup([[InlineKeyboardButton("🤔 Почему такой ответ?", callback_data="explain")]])
            await send_solution_after_edit(query, answer, keyboard)
        except Exception as error: await query.message.edit_text(friendly_ai_error(error))
    elif data == "explain":
        task = context.user_data.get("current_task", "")
        solution = context.user_data.get("last_solution", "")
        if not task or not solution: return await query.message.reply_text("Сначала получи решение задания.")
        await query.message.edit_text("Готовлю подробное объяснение... ✍️")
        try:
            explanation = await generate_content(f"Объясни ученику, почему решение верно. Разбери логику по шагам.\n\nЗадание:\n{task}\n\nРешение:\n{solution}")
            await send_long_text(query.message, "💡 Подробное объяснение:\n\n" + explanation)
        except Exception as error: await query.message.edit_text(friendly_ai_error(error))

async def send_solution_after_edit(query, text, reply_markup=None):
    text = (text or "").strip() or "Gemini не вернул ответ."
    chunks = [text[i:i + 3900] for i in range(0, len(text), 3900)]
    await query.message.edit_text(chunks[0], reply_markup=reply_markup)
    for chunk in chunks[1:]: await query.message.reply_text(chunk)

async def send_long_text(message, text, reply_markup=None):
    text = (text or "").strip() or "Не удалось получить ответ."
    chunks = [text[i:i + 3900] for i in range(0, len(text), 3900)]
    await message.reply_text(chunks[0], reply_markup=reply_markup)
    for chunk in chunks[1:]: await message.reply_text(chunk)

async def ask_style(message):
    keyboard = InlineKeyboardMarkup([[InlineKeyboardButton("Краткое", callback_data="style_short")], [InlineKeyboardButton("Обычное", callback_data="style_normal")], [InlineKeyboardButton("Подробное", callback_data="style_detailed")]])
    await message.reply_text("Как объяснить задание?", reply_markup=keyboard)

async def error_handler(update: object, context: ContextTypes.DEFAULT_TYPE):
    logger.error("Unhandled update error: %s", context.error)

def main():
    if not TELEGRAM_TOKEN or not GEMINI_API_KEY:
        raise RuntimeError("Не заданы TELEGRAM_TOKEN или GEMINI_API_KEY.")
    init_db()
    threading.Thread(target=run_web, daemon=True).start()
    application = Application.builder().token(TELEGRAM_TOKEN).build()
    application.add_handler(CommandHandler("start", start))
    application.add_handler(CommandHandler("help", help_command))
    application.add_handler(CommandHandler("profile", profile_command))
    application.add_handler(CommandHandler("balance", balance_command))
    application.add_handler(CommandHandler("shop", shop_command))
    application.add_handler(CommandHandler("cancel", cancel_command))
    application.add_handler(CommandHandler("promo", enter_promo))
    application.add_handler(CommandHandler("admin", admin_panel))
    application.add_handler(CommandHandler("create_promo", create_promo))
    application.add_handler(CommandHandler("paysupport", paysupport_command))
    application.add_handler(CommandHandler("terms", terms_command))
    application.add_handler(PreCheckoutQueryHandler(precheckout_callback))
    application.add_handler(MessageHandler(filters.SUCCESSFUL_PAYMENT, successful_payment))
    application.add_handler(CallbackQueryHandler(handle_callback))
    application.add_handler(MessageHandler(filters.PHOTO, handle_photo))
    application.add_handler(MessageHandler(filters.TEXT & ~filters.COMMAND, handle_text_task))
    application.add_error_handler(error_handler)
    application.run_polling()

if __name__ == "__main__":
    main()
