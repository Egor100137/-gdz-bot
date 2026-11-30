import os
import logging
import sqlite3
import threading
import uuid
from contextlib import contextmanager
from datetime import date, datetime, timedelta, timezone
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

logging.basicConfig(
    format="%(asctime)s - %(name)s - %(levelname)s - %(message)s",
    level=logging.INFO,
)
logger = logging.getLogger("gdz_bot")

TELEGRAM_TOKEN = os.getenv("TELEGRAM_TOKEN")
GEMINI_API_KEY = os.getenv("GEMINI_API_KEY")
ADMIN_ID_RAW = os.getenv("ADMIN_ID", "").strip()
# Railway Variables can accidentally contain tabs/newlines copied with the value.
# Strip surrounding whitespace and reject remaining control characters before
# the model name is used to build the Gemini request URL.
GEMINI_MODEL = os.getenv("GEMINI_MODEL", "gemini-3.8-flash").strip()
GEMINI_MODEL = "".join(ch for ch in GEMINI_MODEL if ch.isprintable() and ch not in "\r\n\t")
if not GEMINI_MODEL:
    GEMINI_MODEL = "gemini-3.8-flash"
DB_PATH = os.getenv("DB_PATH", "users.db")
DEFAULT_FREE_LIMIT = 3
DEFAULT_FREE_INTERVAL_HOURS = 24

try:
    ADMIN_ID: Optional[int] = int(ADMIN_ID_RAW) if ADMIN_ID_RAW else None
except ValueError:
    ADMIN_ID = None

client = genai.Client(api_key=GEMINI_API_KEY) if GEMINI_API_KEY else None

# Стартовые товары. После первого запуска ими можно управлять из админ-панели.
DEFAULT_PACKAGES = {
    "pack_10": {"title": "10 дополнительных решений", "amount": 10, "stars": 25},
    "pack_30": {"title": "30 дополнительных решений", "amount": 30, "stars": 60},
    "pack_100": {"title": "100 дополнительных решений", "amount": 100, "stars": 150},
}

# -------------------- OPTIONAL HEALTH-CHECK WEB SERVER --------------------

web_app = Flask(__name__)

@web_app.route("/")
def home():
    return "GDZ bot is running", 200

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
    # Create parent folder for a Railway Volume path such as /data/users.db.
    folder = os.path.dirname(DB_PATH)
    if folder:
        os.makedirs(folder, exist_ok=True)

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
        columns = {row[1] for row in conn.execute("PRAGMA table_info(users)")}
        if "registration_step" not in columns:
            conn.execute("ALTER TABLE users ADD COLUMN registration_step TEXT DEFAULT ''")
        if "bonus_requests" not in columns:
            conn.execute("ALTER TABLE users ADD COLUMN bonus_requests INTEGER DEFAULT 0")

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
        conn.execute("""
            CREATE TABLE IF NOT EXISTS bot_settings (
                key TEXT PRIMARY KEY,
                value TEXT NOT NULL
            )
        """)
        conn.executemany(
            "INSERT OR IGNORE INTO bot_settings (key, value) VALUES (?, ?)",
            [("free_limit", str(DEFAULT_FREE_LIMIT)),
             ("free_interval_hours", str(DEFAULT_FREE_INTERVAL_HOURS)),
             ("free_enabled", "1")],
        )
        conn.execute("""
            CREATE TABLE IF NOT EXISTS user_free_limits (
                user_id INTEGER PRIMARY KEY,
                remaining INTEGER NOT NULL,
                next_reset TEXT NOT NULL
            )
        """)
        conn.execute("""
            CREATE TABLE IF NOT EXISTS balance_ledger (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                user_id INTEGER NOT NULL,
                amount INTEGER NOT NULL,
                reason TEXT NOT NULL,
                reference TEXT UNIQUE,
                created_at TEXT DEFAULT CURRENT_TIMESTAMP
            )
        """)
        conn.execute("""
            CREATE TABLE IF NOT EXISTS star_payments (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                user_id INTEGER NOT NULL,
                package_id TEXT NOT NULL,
                stars INTEGER NOT NULL,
                requests INTEGER NOT NULL,
                telegram_charge_id TEXT NOT NULL UNIQUE,
                provider_charge_id TEXT,
                created_at TEXT DEFAULT CURRENT_TIMESTAMP
            )
        """)
        conn.execute("""
            CREATE TABLE IF NOT EXISTS terms_acceptances (
                user_id INTEGER PRIMARY KEY,
                terms_version TEXT NOT NULL,
                accepted_at TEXT DEFAULT CURRENT_TIMESTAMP
            )
        """)
        conn.execute("""
            CREATE TABLE IF NOT EXISTS shop_packages (
                package_id TEXT PRIMARY KEY,
                title TEXT NOT NULL,
                amount INTEGER NOT NULL CHECK(amount > 0),
                stars INTEGER NOT NULL CHECK(stars > 0),
                active INTEGER NOT NULL DEFAULT 1,
                created_at TEXT DEFAULT CURRENT_TIMESTAMP,
                expires_days INTEGER NOT NULL DEFAULT 30
            )
        """)
        pkg_columns = {row[1] for row in conn.execute("PRAGMA table_info(shop_packages)")}
        if "expires_days" not in pkg_columns:
            conn.execute("ALTER TABLE shop_packages ADD COLUMN expires_days INTEGER NOT NULL DEFAULT 30")
        conn.execute("""
            CREATE TABLE IF NOT EXISTS paid_credit_lots (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                user_id INTEGER NOT NULL,
                remaining INTEGER NOT NULL,
                expires_at TEXT,
                source TEXT NOT NULL,
                created_at TEXT NOT NULL DEFAULT CURRENT_TIMESTAMP
            )
        """)
        # Preserve old paid balances as permanent legacy credits; never erase existing user value.
        for uid, balance in conn.execute("SELECT user_id, bonus_requests FROM users WHERE bonus_requests > 0").fetchall():
            existing = conn.execute("SELECT COALESCE(SUM(remaining),0) FROM paid_credit_lots WHERE user_id=?", (uid,)).fetchone()[0]
            if existing < balance:
                conn.execute("INSERT INTO paid_credit_lots(user_id,remaining,expires_at,source) VALUES(?,?,NULL,'legacy balance')", (uid, balance-existing))
        for package_id, package in DEFAULT_PACKAGES.items():
            conn.execute(
                "INSERT OR IGNORE INTO shop_packages (package_id, title, amount, stars) VALUES (?, ?, ?, ?)",
                (package_id, package["title"], package["amount"], package["stars"]),
            )


def get_user(user_id: int):
    with db_connect() as conn:
        return conn.execute(
            """SELECT region, school, class_name, bonus_requests, registration_step
               FROM users WHERE user_id = ?""",
            (user_id,),
        ).fetchone()


def ensure_user(user_id: int):
    with db_connect() as conn:
        conn.execute(
            "INSERT OR IGNORE INTO users (user_id) VALUES (?)",
            (user_id,),
        )


def begin_registration(user_id: int):
    with db_connect() as conn:
        conn.execute("""
            INSERT INTO users
                (user_id, region, school, class_name, bonus_requests, registration_step)
            VALUES (?, '', '', '', 0, 'region')
            ON CONFLICT(user_id) DO UPDATE SET
                registration_step = 'region',
                region = '',
                school = '',
                class_name = ''
        """, (user_id,))


def update_registration(user_id: int, field: str, value: str, next_step: str):
    if field not in {"region", "school", "class_name"}:
        raise ValueError("Invalid profile field")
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


def get_free_settings():
    with db_connect() as conn:
        rows = dict(conn.execute("SELECT key, value FROM bot_settings" ).fetchall())
    return {
        "limit": max(0, int(rows.get("free_limit", DEFAULT_FREE_LIMIT))),
        "interval": max(1, int(rows.get("free_interval_hours", DEFAULT_FREE_INTERVAL_HOURS))),
        "enabled": rows.get("free_enabled", "1") == "1",
    }


def get_free_state(user_id: int):
    settings = get_free_settings()
    now = datetime.now(timezone.utc)
    with db_connect() as conn:
        conn.execute("BEGIN IMMEDIATE")
        row = conn.execute(
            "SELECT remaining, next_reset FROM user_free_limits WHERE user_id=?", (user_id,)
        ).fetchone()
        if row is None:
            remaining = settings["limit"] if settings["enabled"] else 0
            next_reset = now + timedelta(hours=settings["interval"])
            conn.execute(
                "INSERT INTO user_free_limits (user_id, remaining, next_reset) VALUES (?, ?, ?)",
                (user_id, remaining, next_reset.isoformat()),
            )
        else:
            remaining = int(row[0])
            try:
                due = datetime.fromisoformat(row[1]) <= now
            except (TypeError, ValueError):
                due = True
            if due:
                remaining = settings["limit"] if settings["enabled"] else 0
                next_reset = now + timedelta(hours=settings["interval"])
                conn.execute(
                    "UPDATE user_free_limits SET remaining=?, next_reset=? WHERE user_id=?",
                    (remaining, next_reset.isoformat(), user_id),
                )
            else:
                next_reset = datetime.fromisoformat(row[1])
    return remaining if settings["enabled"] else 0, next_reset, settings


def get_daily_used(user_id: int) -> int:
    remaining, _, settings = get_free_state(user_id)
    return max(0, settings["limit"] - remaining)

def sync_paid_balance(user_id: int) -> int:
    now = datetime.now(timezone.utc).isoformat()
    with db_connect() as conn:
        conn.execute("BEGIN IMMEDIATE")
        conn.execute("UPDATE paid_credit_lots SET remaining=0 WHERE user_id=? AND expires_at IS NOT NULL AND expires_at<=? AND remaining>0", (user_id, now))
        total = int(conn.execute("SELECT COALESCE(SUM(remaining),0) FROM paid_credit_lots WHERE user_id=?", (user_id,)).fetchone()[0])
        conn.execute("UPDATE users SET bonus_requests=? WHERE user_id=?", (total, user_id))
    return total


def get_balance(user_id: int) -> int:
    return sync_paid_balance(user_id)


def add_balance(user_id: int, amount: int, reason: str, reference: Optional[str] = None):
    if amount <= 0:
        raise ValueError("Balance amount must be positive")
    with db_connect() as conn:
        conn.execute("BEGIN IMMEDIATE")
        exists = conn.execute(
            "SELECT 1 FROM users WHERE user_id=?", (user_id,)
        ).fetchone()
        if not exists:
            return False
        if reference:
            cur = conn.execute(
                """INSERT OR IGNORE INTO balance_ledger
                   (user_id, amount, reason, reference) VALUES (?, ?, ?, ?)""",
                (user_id, amount, reason, reference),
            )
            if cur.rowcount == 0:
                return False
        else:
            conn.execute(
                "INSERT INTO balance_ledger (user_id, amount, reason) VALUES (?, ?, ?)",
                (user_id, amount, reason),
            )
        conn.execute(
            "INSERT INTO paid_credit_lots(user_id,remaining,expires_at,source) VALUES(?,?,NULL,?)",
            (user_id, amount, reason),
        )
        conn.execute(
            "UPDATE users SET bonus_requests = bonus_requests + ? WHERE user_id=?",
            (amount, user_id),
        )
        return True


def consume_request(user_id: int):
    settings = get_free_settings()
    with db_connect() as conn:
        conn.execute("BEGIN IMMEDIATE")
        row = conn.execute(
            "SELECT bonus_requests FROM users WHERE user_id=?", (user_id,)
        ).fetchone()
        if not row:
            return False, "Сначала настрой профиль командой /start."
        now_iso = datetime.now(timezone.utc).isoformat()
        conn.execute("UPDATE paid_credit_lots SET remaining=0 WHERE user_id=? AND expires_at IS NOT NULL AND expires_at<=? AND remaining>0", (user_id, now_iso))
        lot = conn.execute("SELECT id, remaining FROM paid_credit_lots WHERE user_id=? AND remaining>0 ORDER BY CASE WHEN expires_at IS NULL THEN 1 ELSE 0 END, expires_at, id LIMIT 1", (user_id,)).fetchone()
        if lot:
            conn.execute("UPDATE paid_credit_lots SET remaining=remaining-1 WHERE id=?", (lot[0],))
            conn.execute("UPDATE users SET bonus_requests=MAX(0,bonus_requests-1) WHERE user_id=?", (user_id,))
            conn.execute("INSERT INTO balance_ledger (user_id, amount, reason) VALUES (?, -1, ?)", (user_id, "Использовано дополнительное решение"))
            return True, "дополнительное решение"
        if not settings["enabled"] or settings["limit"] <= 0:
            return False, "Бесплатные решения сейчас отключены. Открой магазин, чтобы пополнить баланс."
        now = datetime.now(timezone.utc)
        free = conn.execute(
            "SELECT remaining, next_reset FROM user_free_limits WHERE user_id=?", (user_id,)
        ).fetchone()
        if free is None:
            remaining = settings["limit"]
            next_reset = now + timedelta(hours=settings["interval"])
            conn.execute(
                "INSERT INTO user_free_limits (user_id, remaining, next_reset) VALUES (?, ?, ?)",
                (user_id, remaining, next_reset.isoformat()),
            )
        else:
            remaining = int(free[0])
            try:
                expired = datetime.fromisoformat(free[1]) <= now
            except (TypeError, ValueError):
                expired = True
            if expired:
                remaining = settings["limit"]
                next_reset = now + timedelta(hours=settings["interval"])
                conn.execute(
                    "UPDATE user_free_limits SET remaining=?, next_reset=? WHERE user_id=?",
                    (remaining, next_reset.isoformat(), user_id),
                )
        if remaining <= 0:
            return False, "Бесплатные решения закончились. Они восстановятся по таймеру. Открой баланс, чтобы узнать время сброса или купить решения."
        conn.execute(
            "UPDATE user_free_limits SET remaining=remaining-1 WHERE user_id=?", (user_id,)
        )
        return True, "бесплатное решение"

def redeem_promo(user_id: int, code: str):
    code = code.strip().upper()
    with db_connect() as conn:
        conn.execute("BEGIN IMMEDIATE")
        user = conn.execute(
            "SELECT user_id FROM users WHERE user_id=? AND registration_step=''",
            (user_id,),
        ).fetchone()
        if not user:
            return False, "Сначала закончи регистрацию через /start."
        promo = conn.execute(
            "SELECT uses_left, bonus_amount FROM promos WHERE code=?", (code,)
        ).fetchone()
        if not promo or promo[0] <= 0:
            return False, "Промокод не найден или его активации закончились."
        if conn.execute(
            "SELECT 1 FROM promo_uses WHERE user_id=? AND code=?",
            (user_id, code),
        ).fetchone():
            return False, "Ты уже активировал этот промокод."
        conn.execute(
            "INSERT INTO promo_uses (user_id, code) VALUES (?, ?)", (user_id, code)
        )
        conn.execute("UPDATE promos SET uses_left=uses_left-1 WHERE code=?", (code,))
        conn.execute(
            "INSERT INTO paid_credit_lots(user_id,remaining,expires_at,source) VALUES(?,?,NULL,?)",
            (user_id, promo[1], f"Промокод {code}"),
        )
        conn.execute(
            "UPDATE users SET bonus_requests=bonus_requests+? WHERE user_id=?",
            (promo[1], user_id),
        )
        conn.execute(
            "INSERT INTO balance_ledger (user_id, amount, reason) VALUES (?, ?, ?)",
            (user_id, promo[1], f"Активация промокода {code}"),
        )
        return True, f"Начислено дополнительных решений: {promo[1]}."


def get_balance_history(user_id: int, limit: int = 8):
    with db_connect() as conn:
        return conn.execute(
            """SELECT amount, reason, created_at FROM balance_ledger
               WHERE user_id=? ORDER BY id DESC LIMIT ?""",
            (user_id, limit),
        ).fetchall()


def get_packages(active_only: bool = True):
    query = "SELECT package_id, title, amount, stars, expires_days FROM shop_packages"
    if active_only:
        query += " WHERE active=1"
    query += " ORDER BY amount, stars"
    with db_connect() as conn:
        rows = conn.execute(query).fetchall()
    return {
        row[0]: {"title": row[1], "amount": int(row[2]), "stars": int(row[3]), "expires_days": int(row[4])}
        for row in rows
    }


def get_package(package_id: str):
    with db_connect() as conn:
        row = conn.execute(
            "SELECT title, amount, stars, expires_days FROM shop_packages WHERE package_id=? AND active=1",
            (package_id,),
        ).fetchone()
    return {"title": row[0], "amount": int(row[1]), "stars": int(row[2]), "expires_days": int(row[3])} if row else None


# -------------------- GEMINI --------------------

async def generate_content(contents):
    if client is None:
        raise RuntimeError("На сервере не задан GEMINI_API_KEY.")
    response = await client.aio.models.generate_content(
        model=GEMINI_MODEL,
        contents=contents,
        config=types.GenerateContentConfig(temperature=0.4),
    )
    if not response.text:
        raise RuntimeError("Gemini вернул пустой ответ.")
    return response.text.strip()


def friendly_ai_error(error: Exception) -> str:
    logger.exception("Gemini error: %s", error)
    raw = str(error).lower()
    if "404" in raw or "not found" in raw:
        return "Не найдена модель Gemini. Проверь GEMINI_MODEL в Railway."
    if "429" in raw or "resource_exhausted" in raw or "quota" in raw:
        return "Сейчас превышен лимит запросов к Gemini. Попробуй немного позже."
    if "api key" in raw or "401" in raw or "403" in raw or "permission" in raw:
        return "Не удалось авторизоваться в Gemini. Проверь GEMINI_API_KEY в Railway."
    return "Не получилось обработать запрос. Попробуй ещё раз позже."


# -------------------- UI: PROFILE / SHOP --------------------

def main_menu_keyboard():
    return InlineKeyboardMarkup([
        [InlineKeyboardButton("📝 Решить задание", callback_data="menu_solve")],
        [
            InlineKeyboardButton("👤 Профиль", callback_data="menu_profile"),
            InlineKeyboardButton("⭐ Баланс и лимиты", callback_data="menu_balance"),
        ],
        [
            InlineKeyboardButton("🛒 Магазин", callback_data="shop_open"),
            InlineKeyboardButton("🎟 Промокод", callback_data="menu_promo"),
        ],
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
        rows.append([InlineKeyboardButton(
            f"{package['amount']} решений — {package['stars']} ⭐",
            callback_data=f"buy:{package_id}",
        )])
    rows.append([InlineKeyboardButton("⬅️ В профиль", callback_data="menu_profile")])
    return InlineKeyboardMarkup(rows)


def balance_text(user_id: int):
    bonus = get_balance(user_id)
    free_left, next_reset, settings = get_free_state(user_id)
    if settings["enabled"]:
        reset_text = next_reset.astimezone().strftime("%d.%m.%Y в %H:%M")
        free_text = f"Бесплатные решения: {free_left} из {settings['limit']}\nСледующее обновление: {reset_text}"
    else:
        free_text = "Бесплатные решения отключены администратором."
    return (
        "⭐ Твой баланс и лимиты\n\n"
        f"Дополнительные решения: {bonus}\n"
        f"{free_text}\n\n"
        "Дополнительные решения не сгорают."
    )


async def show_profile(message, user_id: int):
    user = get_user(user_id)
    if not user or user[4]:
        await message.reply_text("Сначала настрой профиль командой /start.")
        return
    region, school, class_name, bonus, _ = user
    await message.reply_text(
        "👤 Твой профиль\n\n"
        f"Регион: {region or 'не указан'}\n"
        f"Школа: {school or 'не указана'}\n"
        f"Класс: {class_name or 'не указан'}\n"
        f"Дополнительные решения: {bonus}\n"
        f"Бесплатный лимит: {get_free_settings()['limit']} за {get_free_settings()['interval']} ч.",
        reply_markup=profile_keyboard(),
    )


TERMS_VERSION = "2026-11-30"

def has_accepted_terms(user_id: int) -> bool:
    with db_connect() as conn:
        row = conn.execute(
            "SELECT terms_version FROM terms_acceptances WHERE user_id=?",
            (user_id,),
        ).fetchone()
    return bool(row and row[0] == TERMS_VERSION)


def accept_terms(user_id: int):
    with db_connect() as conn:
        conn.execute(
            """INSERT INTO terms_acceptances (user_id, terms_version)
               VALUES (?, ?)
               ON CONFLICT(user_id) DO UPDATE SET
               terms_version=excluded.terms_version, accepted_at=CURRENT_TIMESTAMP""",
            (user_id, TERMS_VERSION),
        )


async def show_shop(message, user_id: int):
    user = get_user(user_id)
    if not user or user[4]:
        await message.reply_text("Сначала закончи регистрацию через /start.")
        return
    if not has_accepted_terms(user_id):
        keyboard = InlineKeyboardMarkup([
            [InlineKeyboardButton("✅ Принимаю условия", callback_data="terms_accept")],
            [InlineKeyboardButton("📄 Условия покупки", callback_data="terms_show")],
            [InlineKeyboardButton("⬅️ В профиль", callback_data="menu_profile")],
        ])
        await message.reply_text(
            "Перед первой покупкой прочитай условия использования и подтверди согласие.\n\n"
            "Кратко: цифровые решения выдаются после подтверждения успешного платежа Telegram Stars; "
            "покупки привязаны к твоему аккаунту; по вопросам оплаты используй /paysupport.",
            reply_markup=keyboard,
        )
        return
    text = (
        "🛒 Магазин дополнительных решений\n\n"
        "Выбери пакет. Оплата проходит внутри Telegram за Stars.\n"
        "После подтверждения оплаты решения автоматически поступят на баланс."
    )
    await message.reply_text(text, reply_markup=shop_keyboard())


# -------------------- COMMANDS --------------------

async def start(update: Update, context: ContextTypes.DEFAULT_TYPE):
    user_id = update.effective_user.id
    user = get_user(user_id)
    if user and not user[4]:
        await update.effective_message.reply_text(
            "Привет! Твой профиль уже сохранён. Выбирай действие в меню.",
            reply_markup=main_menu_keyboard(),
        )
        return
    if not user:
        ensure_user(user_id)
    begin_registration(user_id)
    context.user_data.pop("awaiting_promo", None)
    context.user_data.pop("waiting_for_edit", None)
    await update.effective_message.reply_text(
        "Привет! Давай настроим профиль.\nНапиши свой регион (например, Иваново):"
    )


async def help_command(update: Update, context: ContextTypes.DEFAULT_TYPE):
    await update.effective_message.reply_text(
        "🎓 GDZ-Помощник\n\n"
        "Отправь текст задания или фотографию. Затем выбери формат решения.\n\n"
        "/start — запуск и регистрация\n"
        "/profile — профиль, баланс и лимиты\n"
        "/shop — магазин решений\n"
        "/balance — баланс и лимиты\n"
        "/promo — активировать промокод\n"
        "/help — помощь\n"
        "/cancel — отменить текущий ввод"
    )


async def profile_command(update: Update, context: ContextTypes.DEFAULT_TYPE):
    await show_profile(update.effective_message, update.effective_user.id)


async def balance_command(update: Update, context: ContextTypes.DEFAULT_TYPE):
    user = get_user(update.effective_user.id)
    if not user or user[4]:
        await update.effective_message.reply_text("Сначала закончи регистрацию через /start.")
        return
    await update.effective_message.reply_text(
        balance_text(update.effective_user.id),
        reply_markup=InlineKeyboardMarkup([
            [InlineKeyboardButton("🛒 Купить решения", callback_data="shop_open")],
            [InlineKeyboardButton("⬅️ Профиль", callback_data="menu_profile")],
        ]),
    )


async def shop_command(update: Update, context: ContextTypes.DEFAULT_TYPE):
    user = get_user(update.effective_user.id)
    if not user or user[4]:
        await update.effective_message.reply_text("Сначала закончи регистрацию через /start.")
        return
    await show_shop(update.effective_message, update.effective_user.id)


async def cancel_command(update: Update, context: ContextTypes.DEFAULT_TYPE):
    context.user_data.pop("awaiting_promo", None)
    context.user_data.pop("waiting_for_edit", None)
    context.user_data.pop("admin_balance_step", None)
    context.user_data.pop("admin_package_step", None)
    context.user_data.pop("admin_free_step", None)
    context.user_data.pop("new_package_title", None)
    context.user_data.pop("new_package_amount", None)
    context.user_data.pop("awaiting_support", None)
    user = get_user(update.effective_user.id)
    if user and user[4]:
        finish_registration(update.effective_user.id)
    await update.effective_message.reply_text("Ввод отменён. Чтобы продолжить, используй меню или /start.")


async def enter_promo(update: Update, context: ContextTypes.DEFAULT_TYPE):
    user = get_user(update.effective_user.id)
    if not user or user[4]:
        await update.effective_message.reply_text("Сначала закончи регистрацию через /start.")
        return
    context.user_data["awaiting_promo"] = True
    await update.effective_message.reply_text("Введи промокод одним сообщением. Для отмены — /cancel.")


# -------------------- ADMIN PANEL --------------------

def is_admin(user_id: int) -> bool:
    return ADMIN_ID is not None and user_id == ADMIN_ID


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
        [InlineKeyboardButton("⚙️ Бесплатные лимиты", callback_data="admin_free_settings")],
        [InlineKeyboardButton("➕ Начислить баланс пользователю", callback_data="admin_credit")],
        [InlineKeyboardButton("📊 Статистика", callback_data="admin_stats")],
    ])
    await update.effective_message.reply_text(
        "👑 Панель администратора\n\n"
        f"Пользователей: {users_count}\n"
        f"Оплаченных покупок: {payment_count}\n"
        f"Получено Stars: {stars_total} ⭐\n\n"
        "Выбери действие:",
        reply_markup=keyboard,
    )


async def show_admin_packages(message):
    packages = get_packages(active_only=False)
    with db_connect() as conn:
        rows = conn.execute(
            "SELECT package_id, title, amount, stars, active, expires_days FROM shop_packages ORDER BY created_at"
        ).fetchall()
    lines = ["🛍 Товары магазина", ""]
    keyboard_rows = []
    for package_id, title, amount, stars, active, expires_days in rows:
        status = "🟢" if active else "🔴 выключен"
        lines.append(f"{status} {title}: {amount} решений за {stars} ⭐ · срок {expires_days} дн.")
        keyboard_rows.append([InlineKeyboardButton(f"⏳ Срок: {title[:20]}", callback_data=f"admin_pkg_exp:{package_id}")])
        if active:
            keyboard_rows.append([InlineKeyboardButton(
                f"❌ Убрать: {title[:28]}", callback_data=f"admin_pkg_off:{package_id}"
            )])
    if not rows:
        lines.append("Товаров пока нет.")
    keyboard_rows.insert(0, [InlineKeyboardButton("➕ Создать товар", callback_data="admin_pkg_add")])
    keyboard_rows.append([InlineKeyboardButton("⬅️ В админ-панель", callback_data="admin_back")])
    await message.reply_text("\n".join(lines), reply_markup=InlineKeyboardMarkup(keyboard_rows))


async def create_promo(update: Update, context: ContextTypes.DEFAULT_TYPE):
    if not is_admin(update.effective_user.id):
        await update.effective_message.reply_text("⛔ Нет доступа.")
        return
    try:
        if len(context.args) != 3:
            raise ValueError
        code = context.args[0].strip().upper()
        bonus = int(context.args[1])
        uses = int(context.args[2])
        if not code or len(code) > 40 or bonus < 1 or uses < 1:
            raise ValueError
        with db_connect() as conn:
            conn.execute("""
                INSERT INTO promos (code, uses_left, bonus_amount)
                VALUES (?, ?, ?)
                ON CONFLICT(code) DO UPDATE SET
                    uses_left=excluded.uses_left,
                    bonus_amount=excluded.bonus_amount
            """, (code, uses, bonus))
        await update.effective_message.reply_text(
            f"Промокод {code} создан: +{bonus} решений, активаций: {uses}."
        )
    except (ValueError, IndexError):
        await update.effective_message.reply_text(
            "Формат: /create_promo КОД БОНУС КОЛИЧЕСТВО\n"
            "Пример: /create_promo SCHOOL 10 5"
        )


# -------------------- REGISTRATION AND TEXT INPUT --------------------

async def handle_registration_text(update: Update, user):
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
            "Готово! Профиль сохранён. Теперь отправь текст или фото задания.",
            reply_markup=main_menu_keyboard(),
        )


async def handle_text_task(update: Update, context: ContextTypes.DEFAULT_TYPE):
    user_id = update.effective_user.id
    text = (update.effective_message.text or "").strip()
    if not text:
        return

    # Admin credit flow must be handled before normal user registration/task flow.
    if context.user_data.get("awaiting_support"):
        context.user_data["awaiting_support"] = False
        if ADMIN_ID is not None:
            try:
                await context.bot.send_message(
                    chat_id=ADMIN_ID,
                    text=(
                        "🆘 Обращение по оплате\n"
                        f"Пользователь: {update.effective_user.full_name}\n"
                        f"Telegram ID: {user_id}\n\n"
                        f"Сообщение: {text}"
                    ),
                )
                await update.effective_message.reply_text(
                    "Обращение отправлено администратору. Он сможет связаться с тобой в Telegram."
                )
            except Exception:
                logger.exception("Could not forward payment support request")
                await update.effective_message.reply_text(
                    "Не удалось передать обращение. Попробуй позже."
                )
        else:
            await update.effective_message.reply_text(
                "Поддержка временно недоступна: ADMIN_ID не настроен."
            )
        return

    free_step = context.user_data.get("admin_free_step")
    if free_step and is_admin(user_id):
        try:
            value = int(text)
            if free_step == "limit" and not (0 <= value <= 1000):
                raise ValueError
            if free_step == "interval" and not (1 <= value <= 8760):
                raise ValueError
        except ValueError:
            await update.effective_message.reply_text("Некорректное число. Попробуй ещё раз или используй /cancel.")
            return
        key = "free_limit" if free_step == "limit" else "free_interval_hours"
        current_settings = get_free_settings()
        with db_connect() as conn:
            conn.execute("UPDATE bot_settings SET value=? WHERE key=?", (str(value), key))
            # Новый лимит/период начинает действовать сразу для всех: обновляем остаток и таймер.
            if free_step == "limit":
                conn.execute(
                    "UPDATE user_free_limits SET remaining=?, next_reset=?",
                    (value, (datetime.now(timezone.utc) + timedelta(hours=current_settings["interval"])).isoformat()),
                )
            else:
                conn.execute(
                    "UPDATE user_free_limits SET next_reset=?",
                    ((datetime.now(timezone.utc) + timedelta(hours=value)).isoformat(),),
                )
        context.user_data.pop("admin_free_step", None)
        await update.effective_message.reply_text(
            f"✅ {'Количество бесплатных решений' if free_step == 'limit' else 'Период обновления'} изменено: {value}{' решений' if free_step == 'limit' else ' ч.'}."
        )
        st = get_free_settings()
        await update.effective_message.reply_text(
            f"⚙️ Текущие настройки\nКоличество: {st['limit']}\nПериод: {st['interval']} ч.\nСтатус: {'включены' if st['enabled'] else 'отключены'}",
            reply_markup=InlineKeyboardMarkup([
                [InlineKeyboardButton("🔢 Изменить количество", callback_data="admin_free_limit")],
                [InlineKeyboardButton("⏱ Изменить период", callback_data="admin_free_interval")],
                [InlineKeyboardButton("🔄 Включить / выключить", callback_data="admin_free_toggle")],
                [InlineKeyboardButton("⬅️ В админ-панель", callback_data="admin_back")],
            ]),
        )
        return

    package_step = context.user_data.get("admin_package_step")
    if package_step and is_admin(user_id):
        if package_step == "edit_expiry":
            try:
                days = int(text)
                if not 1 <= days <= 3650:
                    raise ValueError
            except ValueError:
                await update.effective_message.reply_text("Введи срок от 1 до 3650 дней.")
                return
            package_id = context.user_data.pop("admin_package_expiry_id", "")
            with db_connect() as conn:
                conn.execute("UPDATE shop_packages SET expires_days=? WHERE package_id=?", (days, package_id))
            context.user_data.pop("admin_package_step", None)
            await update.effective_message.reply_text(f"✅ Срок действия товара изменён: {days} дней. Для уже купленных пакетов срок не меняется.")
            await show_admin_packages(update.effective_message)
            return
        if package_step == "title":
            title = text.strip()[:64]
            if not title:
                await update.effective_message.reply_text("Название не должно быть пустым. Введи название товара:")
                return
            context.user_data["new_package_title"] = title
            context.user_data["admin_package_step"] = "amount"
            await update.effective_message.reply_text("Сколько дополнительных решений будет в товаре? Введи целое число:")
            return
        if package_step == "amount":
            try:
                amount = int(text)
                if amount < 1 or amount > 1000000:
                    raise ValueError
            except ValueError:
                await update.effective_message.reply_text("Введи целое число от 1 до 1000000:")
                return
            context.user_data["new_package_amount"] = amount
            context.user_data["admin_package_step"] = "stars"
            await update.effective_message.reply_text("Сколько Telegram Stars будет стоить этот товар? Введи целое число:")
            return
        if package_step == "stars":
            try:
                stars = int(text)
                if stars < 1 or stars > 1000000:
                    raise ValueError
            except ValueError:
                await update.effective_message.reply_text("Введи целое число Stars от 1 до 1000000:")
                return
            context.user_data["new_package_stars"] = stars
            context.user_data["admin_package_step"] = "expiry"
            await update.effective_message.reply_text("Сколько дней действует купленный пакет? Введи число (1–3650).")
            return
        if package_step == "expiry":
            try:
                expires_days = int(text)
                if not 1 <= expires_days <= 3650:
                    raise ValueError
            except ValueError:
                await update.effective_message.reply_text("Введи срок от 1 до 3650 дней.")
                return
            package_id = "p_" + uuid.uuid4().hex[:16]
            title = context.user_data.pop("new_package_title")
            amount = context.user_data.pop("new_package_amount")
            stars = context.user_data.pop("new_package_stars")
            with db_connect() as conn:
                conn.execute(
                    "INSERT INTO shop_packages (package_id, title, amount, stars, expires_days) VALUES (?, ?, ?, ?, ?)",
                    (package_id, title, amount, stars, expires_days),
                )
            context.user_data.pop("admin_package_step", None)
            await update.effective_message.reply_text(
                f"✅ Товар создан!\nНазвание: {title}\nРешений: {amount}\nЦена: {stars} ⭐\nОн уже появился в магазине пользователей."
            )
            await show_admin_packages(update.effective_message)
            return

    admin_step = context.user_data.get("admin_balance_step")
    if admin_step and is_admin(user_id):
        if admin_step == "user_id":
            try:
                target_id = int(text)
                if target_id <= 0:
                    raise ValueError
            except ValueError:
                await update.effective_message.reply_text("Введи корректный числовой Telegram ID.")
                return
            target = get_user(target_id)
            if not target:
                await update.effective_message.reply_text(
                    "Пользователь не найден в базе. Он должен хотя бы один раз запустить бота."
                )
                return
            context.user_data["admin_target_id"] = target_id
            context.user_data["admin_balance_step"] = "amount"
            await update.effective_message.reply_text(
                f"Пользователь найден. Текущий дополнительный баланс: {target[3]}.\n"
                "Теперь введи, сколько решений начислить (целое число больше 0)."
            )
            return
        if admin_step == "amount":
            try:
                amount = int(text)
                if amount < 1 or amount > 100000:
                    raise ValueError
            except ValueError:
                await update.effective_message.reply_text("Введи число от 1 до 100000.")
                return
            target_id = context.user_data.get("admin_target_id")
            ok = add_balance(target_id, amount, f"Ручное начисление администратором {user_id}")
            context.user_data.pop("admin_balance_step", None)
            context.user_data.pop("admin_target_id", None)
            if not ok:
                await update.effective_message.reply_text("Не удалось начислить баланс: пользователь не найден.")
                return
            await update.effective_message.reply_text(
                f"✅ Начислено {amount} решений пользователю {target_id}."
            )
            try:
                await context.bot.send_message(
                    chat_id=target_id,
                    text=f"🎁 Администратор начислил тебе {amount} дополнительных решений!\n"
                         f"Твой дополнительный баланс: {get_balance(target_id)}.",
                )
            except Exception:
                logger.info("Не удалось отправить уведомление пользователю %s", target_id)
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
        prompt = (
            "Распознай текст задания на изображении. Сохрани формулы, числа, знаки и нумерацию. "
            "Если часть текста неразборчива, отметь её как [неразборчиво]. "
            "Выведи только распознанный текст, не решай задание."
        )
        recognized_text = await generate_content([
            prompt,
            types.Part.from_bytes(data=file_bytes, mime_type="image/jpeg"),
        ])
        context.user_data["current_task"] = recognized_text
        keyboard = InlineKeyboardMarkup([
            [InlineKeyboardButton("✅ Всё верно, продолжить", callback_data="ocr_yes")],
            [InlineKeyboardButton("✏️ Исправить текст", callback_data="ocr_edit")],
        ])
        await status.edit_text(
            f"Вот что удалось распознать:\n\n{recognized_text[:3000]}\n\nПроверь текст.",
            reply_markup=keyboard,
        )
    except Exception as error:
        await status.edit_text(f"Не получилось прочитать фото.\n{friendly_ai_error(error)}")


# -------------------- PAYMENTS: TELEGRAM STARS --------------------

async def send_package_invoice(query, context: ContextTypes.DEFAULT_TYPE, package_id: str):
    user = get_user(query.from_user.id)
    if not user or user[4]:
        await query.message.reply_text("Сначала закончи регистрацию через /start.")
        return
    package = get_package(package_id)
    if not package:
        await query.message.reply_text("Пакет не найден.")
        return
    if not has_accepted_terms(query.from_user.id):
        await query.message.reply_text(
            "Перед покупкой сначала прочитай и прими условия через /terms."
        )
        return
    await context.bot.send_invoice(
        chat_id=query.from_user.id,
        title=package["title"],
        description=f"{package['amount']} дополнительных решений для GDZ-помощника.",
        payload=f"gdz:{package_id}",
        provider_token="",  # Telegram Stars: provider token must be empty.
        currency="XTR",
        prices=[LabeledPrice(label=package["title"], amount=package["stars"])],
    )


async def precheckout_callback(update: Update, context: ContextTypes.DEFAULT_TYPE):
    query = update.pre_checkout_query
    payload = query.invoice_payload or ""
    package_id = payload.removeprefix("gdz:")
    package = get_package(package_id)
    if (
        not package
        or query.currency != "XTR"
        or query.total_amount != package["stars"]
    ):
        await query.answer(
            ok=False,
            error_message="Не удалось проверить заказ. Открой магазин и попробуй снова.",
        )
        return
    await query.answer(ok=True)


async def successful_payment(update: Update, context: ContextTypes.DEFAULT_TYPE):
    payment = update.effective_message.successful_payment
    user_id = update.effective_user.id
    payload = payment.invoice_payload or ""
    package_id = payload.removeprefix("gdz:")
    package = get_package(package_id)

    if (
        not package
        or payment.currency != "XTR"
        or payment.total_amount != package["stars"]
    ):
        logger.error("Unexpected successful payment payload/amount from user %s", user_id)
        await update.effective_message.reply_text(
            "Оплата получена, но заказ требует проверки администратором. Напиши /paysupport."
        )
        return

    charge_id = payment.telegram_payment_charge_id
    inserted = False
    with db_connect() as conn:
        conn.execute("BEGIN IMMEDIATE")
        cur = conn.execute(
            """INSERT OR IGNORE INTO star_payments
               (user_id, package_id, stars, requests, telegram_charge_id, provider_charge_id)
               VALUES (?, ?, ?, ?, ?, ?)""",
            (
                user_id, package_id, payment.total_amount, package["amount"],
                charge_id, payment.provider_payment_charge_id,
            ),
        )
        inserted = cur.rowcount == 1
        if inserted:
            expires_at = (datetime.now(timezone.utc) + timedelta(days=package["expires_days"])).isoformat()
            conn.execute(
                "INSERT INTO paid_credit_lots(user_id,remaining,expires_at,source) VALUES(?,?,?,?)",
                (user_id, package["amount"], expires_at, f"Покупка {package['title']}"),
            )
            conn.execute(
                "UPDATE users SET bonus_requests=bonus_requests+? WHERE user_id=?",
                (package["amount"], user_id),
            )
            conn.execute(
                """INSERT INTO balance_ledger
                   (user_id, amount, reason, reference)
                   VALUES (?, ?, ?, ?)""",
                (
                    user_id, package["amount"],
                    f"Покупка за {payment.total_amount} Telegram Stars",
                    f"payment:{charge_id}",
                ),
            )

    if inserted:
        await update.effective_message.reply_text(
            f"⭐ Оплата прошла успешно!\n"
            f"На баланс начислено {package['amount']} дополнительных решений.\n"
            f"Они действуют {package['expires_days']} дней с момента покупки.\n"
            f"Текущий дополнительный баланс: {get_balance(user_id)}.",
            reply_markup=main_menu_keyboard(),
        )
    else:
        await update.effective_message.reply_text(
            "Этот платёж уже был обработан. Повторного начисления не произошло."
        )


async def paysupport_command(update: Update, context: ContextTypes.DEFAULT_TYPE):
    context.user_data["awaiting_support"] = True
    await update.effective_message.reply_text(
        "Опиши проблему с оплатой или начислением решений одним сообщением. "
        "Я передам обращение администратору. Для отмены напиши /cancel."
    )


async def terms_command(update: Update, context: ContextTypes.DEFAULT_TYPE):
    keyboard = InlineKeyboardMarkup([
        [InlineKeyboardButton("✅ Принимаю условия", callback_data="terms_accept")],
        [InlineKeyboardButton("⬅️ В магазин", callback_data="shop_open")],
    ])
    await update.effective_message.reply_text(
        "Условия использования GDZ-помощника:\n"
        "1. Дополнительные решения — цифровой товар; они начисляются только после подтверждения successful_payment от Telegram.\n"
        "2. Покупки привязаны к Telegram-аккаунту, с которого совершена оплата, и не переводятся между аккаунтами.\n"
        "3. По вопросам оплаты используй /paysupport.\n"
        "4. Бесплатные решения и период их обновления устанавливаются администратором в настройках бота.\n"
        "5. После принятия условий можно выбрать пакет и оплатить его Telegram Stars.\n"
        "Нажимая «Принимаю условия», ты подтверждаешь, что прочитал и принимаешь эти условия.",
        reply_markup=keyboard,
    )


# -------------------- CALLBACKS --------------------

async def handle_callback(update: Update, context: ContextTypes.DEFAULT_TYPE):
    query = update.callback_query
    await query.answer()
    data = query.data or ""
    user_id = query.from_user.id

    if data == "menu_home":
        await query.message.reply_text("Главное меню:", reply_markup=main_menu_keyboard())
        return
    if data == "menu_profile":
        await show_profile(query.message, user_id)
        return
    if data == "menu_balance":
        await query.message.reply_text(
            balance_text(user_id),
            reply_markup=InlineKeyboardMarkup([
                [InlineKeyboardButton("🛒 Купить решения", callback_data="shop_open")],
                [InlineKeyboardButton("⬅️ Профиль", callback_data="menu_profile")],
            ]),
        )
        return
    if data == "shop_open":
        await show_shop(query.message, user_id)
        return
    if data == "terms_show":
        await terms_command(
            Update(update.update_id, message=query.message),
            context,
        )
        return
    if data == "terms_accept":
        accept_terms(user_id)
        await query.message.reply_text(
            "Спасибо! Условия приняты. Теперь можно выбрать пакет.",
        )
        await show_shop(query.message, user_id)
        return
    if data == "menu_promo":
        context.user_data["awaiting_promo"] = True
        await query.message.reply_text("Введи промокод одним сообщением. Для отмены — /cancel.")
        return
    if data == "menu_help":
        await query.message.reply_text(
            "Отправь текст или фото задания. Выбери формат решения. "
            "В профиле доступны баланс, бесплатный лимит и магазин."
        )
        return
    if data == "menu_solve":
        await query.message.reply_text("Отправь фотографию или текст задания.")
        return

    if data.startswith("buy:"):
        package_id = data.split(":", 1)[1]
        await send_package_invoice(query, context, package_id)
        return

    if data == "admin_back":
        if not is_admin(user_id):
            await query.message.reply_text("⛔ Нет доступа.")
            return
        with db_connect() as conn:
            users_count = conn.execute("SELECT COUNT(*) FROM users").fetchone()[0]
            payment_count = conn.execute("SELECT COUNT(*) FROM star_payments").fetchone()[0]
            stars_total = conn.execute("SELECT COALESCE(SUM(stars), 0) FROM star_payments").fetchone()[0]
        keyboard = InlineKeyboardMarkup([
            [InlineKeyboardButton("🛍 Товары и цены магазина", callback_data="admin_packages")],
        [InlineKeyboardButton("⚙️ Бесплатные лимиты", callback_data="admin_free_settings")],
            [InlineKeyboardButton("➕ Начислить баланс пользователю", callback_data="admin_credit")],
            [InlineKeyboardButton("📊 Статистика", callback_data="admin_stats")],
        ])
        await query.message.reply_text(
            "👑 Панель администратора\n\n"
            f"Пользователей: {users_count}\nОплаченных покупок: {payment_count}\n"
            f"Получено Stars: {stars_total} ⭐\n\nВыбери действие:",
            reply_markup=keyboard,
        )
        return

    if data == "admin_free_settings":
        if not is_admin(user_id):
            await query.message.reply_text("⛔ Нет доступа.")
            return
        st = get_free_settings()
        status = "включены" if st["enabled"] else "отключены"
        await query.message.reply_text(
            f"⚙️ Настройки бесплатных решений\n\nКоличество: {st['limit']}\n"
            f"Период обновления: каждые {st['interval']} ч.\nСтатус: {status}\n\n"
            "Выбери, что изменить:",
            reply_markup=InlineKeyboardMarkup([
                [InlineKeyboardButton("🔢 Изменить количество", callback_data="admin_free_limit")],
                [InlineKeyboardButton("⏱ Изменить период", callback_data="admin_free_interval")],
                [InlineKeyboardButton("🔄 Включить / выключить", callback_data="admin_free_toggle")],
                [InlineKeyboardButton("⬅️ В админ-панель", callback_data="admin_back")],
            ]),
        )
        return

    if data in {"admin_free_limit", "admin_free_interval"}:
        if not is_admin(user_id):
            await query.message.reply_text("⛔ Нет доступа.")
            return
        step = "limit" if data == "admin_free_limit" else "interval"
        context.user_data["admin_free_step"] = step
        prompt = "Введи новое количество бесплатных решений (0–1000):" if step == "limit" else "Введи период обновления в часах (1–8760):"
        await query.message.reply_text(prompt + "\nДля отмены — /cancel.")
        return

    if data == "admin_free_toggle":
        if not is_admin(user_id):
            await query.message.reply_text("⛔ Нет доступа.")
            return
        st = get_free_settings()
        enabled = not st["enabled"]
        with db_connect() as conn:
            conn.execute("UPDATE bot_settings SET value=? WHERE key='free_enabled'", ("1" if enabled else "0",))
        await query.message.reply_text("Бесплатные решения включены." if enabled else "Бесплатные решения отключены.")
        st = get_free_settings()
        await query.message.reply_text(
            f"Количество: {st['limit']}\nПериод: {st['interval']} ч.\nСтатус: {'включены' if st['enabled'] else 'отключены'}",
            reply_markup=InlineKeyboardMarkup([
                [InlineKeyboardButton("🔢 Изменить количество", callback_data="admin_free_limit")],
                [InlineKeyboardButton("⏱ Изменить период", callback_data="admin_free_interval")],
                [InlineKeyboardButton("🔄 Включить / выключить", callback_data="admin_free_toggle")],
                [InlineKeyboardButton("⬅️ В админ-панель", callback_data="admin_back")],
            ]),
        )
        return

    if data == "admin_packages":
        if not is_admin(user_id):
            await query.message.reply_text("⛔ Нет доступа.")
            return
        await show_admin_packages(query.message)
        return

    if data == "admin_pkg_add":
        if not is_admin(user_id):
            await query.message.reply_text("⛔ Нет доступа.")
            return
        context.user_data["admin_package_step"] = "title"
        context.user_data.pop("new_package_title", None)
        context.user_data.pop("new_package_amount", None)
        await query.message.reply_text(
            "Создание товара.\n\nШаг 1 из 3: введи название товара (например, «Пакет 50 решений»).\nДля отмены — /cancel."
        )
        return

    if data.startswith("admin_pkg_exp:"):
        if not is_admin(user_id):
            await query.message.reply_text("⛔ Нет доступа.")
            return
        package_id = data.split(":", 1)[1]
        context.user_data["admin_package_expiry_id"] = package_id
        context.user_data["admin_package_step"] = "edit_expiry"
        await query.message.reply_text("Введи новый срок действия пакета в днях (1–3650). Изменение действует на новые покупки.")
        return

    if data.startswith("admin_pkg_off:"):
        if not is_admin(user_id):
            await query.message.reply_text("⛔ Нет доступа.")
            return
        package_id = data.split(":", 1)[1]
        with db_connect() as conn:
            conn.execute("UPDATE shop_packages SET active=0 WHERE package_id=?", (package_id,))
        await query.message.reply_text("Товар скрыт из магазина. История уже совершённых покупок сохранена.")
        await show_admin_packages(query.message)
        return

    if data == "admin_credit":
        if not is_admin(user_id):
            await query.message.reply_text("⛔ Нет доступа.")
            return
        context.user_data["admin_balance_step"] = "user_id"
        context.user_data.pop("admin_target_id", None)
        await query.message.reply_text(
            "Введи Telegram ID пользователя, которому нужно начислить решения.\n"
            "Пользователь должен хотя бы один раз запустить бота. Для отмены — /cancel."
        )
        return

    if data == "admin_stats":
        if not is_admin(user_id):
            await query.message.reply_text("⛔ Нет доступа.")
            return
        with db_connect() as conn:
            users_count = conn.execute("SELECT COUNT(*) FROM users").fetchone()[0]
            payments_count = conn.execute("SELECT COUNT(*) FROM star_payments").fetchone()[0]
            stars_total = conn.execute("SELECT COALESCE(SUM(stars),0) FROM star_payments").fetchone()[0]
            requests_sold = conn.execute("SELECT COALESCE(SUM(requests),0) FROM star_payments").fetchone()[0]
        await query.message.reply_text(
            f"📊 Статистика\n\nПользователей: {users_count}\n"
            f"Покупок: {payments_count}\nПолучено Stars: {stars_total} ⭐\n"
            f"Продано решений: {requests_sold}"
        )
        return

    if data == "ocr_yes":
        if not context.user_data.get("current_task"):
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
        styles = {
            "style_short": "Дай краткое решение: основные шаги и итоговый ответ.",
            "style_normal": "Дай понятное решение с основными шагами и пояснениями.",
            "style_detailed": "Дай подробное пошаговое объяснение, поясни правила и проверь результат.",
        }
        instruction = styles.get(data)
        if not instruction:
            return

        allowed, reason = consume_request(user_id)
        if not allowed:
            await query.message.reply_text(
                reason,
                reply_markup=InlineKeyboardMarkup([
                    [InlineKeyboardButton("⭐ Баланс и лимиты", callback_data="menu_balance")],
                    [InlineKeyboardButton("🛒 Купить решения", callback_data="shop_open")],
                ]),
            )
            return

        await query.message.edit_text("Решаю задание... ⏳")
        user = get_user(user_id)
        class_info = f"Класс: {user[2]}." if user and user[2] else ""
        prompt = (
            "Ты школьный учебный помощник. Реши задание точно, не выдумывай условия. "
            "Если данных недостаточно, скажи об этом. Покажи ход решения и ответ. "
            f"{class_info} {instruction}\n\nЗадание:\n{task}"
        )
        try:
            answer = await generate_content(prompt)
            context.user_data["last_solution"] = answer
            keyboard = InlineKeyboardMarkup([[
                InlineKeyboardButton("🤔 Почему такой ответ?", callback_data="explain")
            ]])
            await send_solution_after_edit(query, answer, keyboard)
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
        try:
            explanation = await generate_content(
                "Объясни ученику, почему решение верно. Разбери логику по шагам, "
                "поясни правила и проверь вычисления. Если есть ошибка, укажи её.\n\n"
                f"Задание:\n{task}\n\nРешение:\n{solution}"
            )
            await send_long_text(query.message, "💡 Подробное объяснение:\n\n" + explanation)
        except Exception as error:
            await query.message.edit_text(friendly_ai_error(error))


async def send_solution_after_edit(query, text, reply_markup=None):
    text = (text or "").strip() or "Gemini не вернул текстовый ответ."
    chunks = [text[i:i + 3900] for i in range(0, len(text), 3900)]
    await query.message.edit_text(chunks[0], reply_markup=reply_markup)
    for chunk in chunks[1:]:
        await query.message.reply_text(chunk)


async def send_long_text(message, text, reply_markup=None):
    text = (text or "").strip() or "Не удалось получить ответ."
    chunks = [text[i:i + 3900] for i in range(0, len(text), 3900)]
    await message.reply_text(chunks[0], reply_markup=reply_markup)
    for chunk in chunks[1:]:
        await message.reply_text(chunk)


async def ask_style(message):
    keyboard = InlineKeyboardMarkup([
        [InlineKeyboardButton("Краткое решение", callback_data="style_short")],
        [InlineKeyboardButton("Обычное объяснение", callback_data="style_normal")],
        [InlineKeyboardButton("Подробное объяснение", callback_data="style_detailed")],
    ])
    await message.reply_text("Как объяснить задание?", reply_markup=keyboard)


# -------------------- ERROR HANDLER --------------------

async def error_handler(update: object, context: ContextTypes.DEFAULT_TYPE):
    logger.error("Unhandled update error: %s", context.error)
    try:
        if isinstance(update, Update) and update.effective_message:
            await update.effective_message.reply_text(
                "Произошла внутренняя ошибка. Попробуй ещё раз позже."
            )
    except Exception:
        logger.exception("Could not send error message")


# -------------------- MAIN --------------------

def main():
    if not TELEGRAM_TOKEN:
        raise RuntimeError("Не задана переменная окружения TELEGRAM_TOKEN.")
    if not GEMINI_API_KEY:
        raise RuntimeError("Не задана переменная окружения GEMINI_API_KEY.")
    if ADMIN_ID_RAW and ADMIN_ID is None:
        raise RuntimeError("ADMIN_ID должен содержать только цифры.")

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

    logger.info("GDZ bot starting. Gemini model: %r; DB: %s", GEMINI_MODEL, DB_PATH)
    application.run_polling()


if __name__ == "__main__":
    main()
