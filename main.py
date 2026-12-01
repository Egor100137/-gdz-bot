import os
import logging
import sqlite3
import threading
import uuid
import asyncio
import difflib
import re
import io
import textwrap
import urllib.request
from contextlib import contextmanager
from datetime import date, datetime, timedelta
from typing import Optional

from flask import Flask
from google import genai
from google.genai import types
from telegram import (
    Update, InlineKeyboardButton, InlineKeyboardMarkup, LabeledPrice, InputFile
)
from telegram.ext import (
    Application, CommandHandler, MessageHandler, CallbackQueryHandler,
    PreCheckoutQueryHandler, ContextTypes, filters
)
from PIL import Image, ImageDraw, ImageFont

# -------------------- CONFIG --------------------

logging.basicConfig(
    format="%(asctime)s - %(name)s - %(levelname)s - %(message)s",
    level=logging.INFO,
)
logger = logging.getLogger("gdz_bot")

def clean_env(value: Optional[str]) -> str:
    if not value:
        return ""
    return "".join(ch for ch in value.strip() if ch.isprintable() and ch not in "\r\n\t")

TELEGRAM_TOKEN = clean_env(os.getenv("TELEGRAM_TOKEN"))
GEMINI_API_KEY = clean_env(os.getenv("GEMINI_API_KEY"))
ADMIN_ID_RAW = clean_env(os.getenv("ADMIN_ID"))
GEMINI_MODEL = clean_env(os.getenv("GEMINI_MODEL")) or "gemini-2.0-flash"
DB_PATH = os.getenv("DB_PATH", "users.db").strip() or "users.db"

FREE_DAILY_LIMIT = 2

try:
    ADMIN_ID: Optional[int] = int(ADMIN_ID_RAW) if ADMIN_ID_RAW else None
except ValueError:
    ADMIN_ID = None

client = genai.Client(api_key=GEMINI_API_KEY) if GEMINI_API_KEY else None

DEFAULT_PACKAGES = {
    "pack_10": {"title": "10 решений", "amount": 10, "stars": 20},
    "pack_50": {"title": "50 решений", "amount": 50, "stars": 75},
    "pack_200": {"title": "200 решений", "amount": 200, "stars": 250},
    "sub_1m_15": {"title": "Подписка 1 мес (15/день)", "amount": 0, "stars": 100},
    "sub_1m_unl": {"title": "Подписка 1 мес (Безлимит)", "amount": 0, "stars": 115},
    "sub_3m_unl": {"title": "Подписка 3 мес (Безлимит)", "amount": 0, "stars": 250},
    "sub_6m_unl": {"title": "Подписка 6 мес (Безлимит)", "amount": 0, "stars": 400},
}

RUSSIAN_CITIES = list(set([
    "Москва", "Санкт-Петербург", "Новосибирск", "Екатеринбург", "Казань", 
    "Нижний Новгород", "Челябинск", "Самара", "Омск", "Ростов-на-Дону", 
    "Уфа", "Красноярск", "Воронеж", "Пермь", "Волгоград", "Краснодар", 
    "Саратов", "Тюмень", "Тольятти", "Ижевск", "Барнаул", "Ульяновск", 
    "Иркутск", "Хабаровск", "Ярославль", "Владивосток", "Махачкала", 
    "Томск", "Оренбург", "Кемерово", "Новокузнецк", "Рязань", "Астрахань", 
    "Пенза", "Липецк", "Киров", "Чебоксары", "Тула", "Калининград", 
    "Балашиха", "Курск", "Севастополь", "Сочи", "Ставрополь", "Улан-Удэ", 
    "Тверь", "Магнитогорск", "Иваново", "Брянск", "Белгород", "Сургут", 
    "Владимир", "Нижний Тагил", "Архангельск", "Чита", "Калуга", 
    "Смоленск", "Волжский", "Курган", "Череповец", "Орёл", "Саранск", 
    "Вологда", "Владикавказ", "Мурманск", "Тамбов", "Стерлитамак", 
    "Грозный", "Якутск", "Кострома", "Комсомольск-на-Амуре", "Петрозаводск", 
    "Таганрог", "Нальчик", "Йошкар-Ола", "Шахты", "Дзержинск", "Братск", 
    "Орск", "Ангарск", "Благовещенск", "Энгельс", "Королёв", "Старый Оскол", 
    "Псков", "Бийск", "Прокопьевск", "Великий Новгород", "Рыбинск", 
    "Химки", "Подольск", "Люберцы", "Южно-Сахалинск", "Армавир", "Северодвинск"
]))

def validate_city(city_name: str) -> Optional[str]:
    city_name = city_name.strip().lower()
    cities_lower = [c.lower() for c in RUSSIAN_CITIES]
    if city_name in cities_lower:
        return RUSSIAN_CITIES[cities_lower.index(city_name)]
    matches = difflib.get_close_matches(city_name, cities_lower, n=1, cutoff=0.8)
    if matches:
        return RUSSIAN_CITIES[cities_lower.index(matches[0])]
    return None

def validate_class(class_name: str) -> Optional[str]:
    class_name = class_name.strip().upper().replace(" ", "")
    match = re.match(r'^(1[0-1]|[1-9])([А-Д]|[A-D])$', class_name)
    if match:
        num = match.group(1)
        letter = match.group(2)
        if letter in 'ABCD':
            letter = {'A':'А', 'B':'Б', 'C':'В', 'D':'Г'}.get(letter, letter)
        return f"{num}{letter}"
    return None

def clean_ai_text(text):
    """Убирает Markdown и странные символы, делает текст чистым"""
    text = re.sub(r'^#{1,6}\s*', '', text, flags=re.MULTILINE)  
    text = text.replace('**', '').replace('__', '')             
    text = re.sub(r'^>\s*', '', text, flags=re.MULTILINE)        
    text = re.sub(r'\[([a-zA-Z])\[(\d+)\]\]', r'\1^\2', text)   
    text = text.replace('[', '').replace(']', '')
    return text.strip()

async def send_long_message(message, text):
    for i in range(0, len(text), 4000):
        await message.reply_text(text[i:i+4000])

# -------------------- НЕЙРО-ХУДОЖНИК --------------------
def get_handwriting_font(size=32):
    font_paths = [
        "/usr/share/fonts/truetype/dejavu/DejaVuSans.ttf",
        "DejaVuSans.ttf",
        "handwriting.ttf"
    ]
    for fp in font_paths:
        try:
            return ImageFont.truetype(fp, size)
        except:
            continue
    return ImageFont.load_default()

def create_notebook_image(text, is_math=True):
    width, height = 1000, 1400
    img = Image.new('RGB', (width, height), color=(255, 255, 255))
    draw = ImageDraw.Draw(img)
    
    if is_math:
        for x in range(0, width, 25):
            draw.line([(x, 0), (x, height)], fill=(200, 200, 255), width=1)
        for y in range(0, height, 25):
            draw.line([(0, y), (width, y)], fill=(200, 200, 255), width=1)
    else:
        for y in range(50, height, 40):
            draw.line([(0, y), (width, y)], fill=(200, 220, 200), width=1)
        draw.line([(80, 0), (80, height)], fill=(255, 150, 150), width=2)
        
    font_main = get_handwriting_font(32)
    try:
        font_math = ImageFont.truetype("DejaVuSans.ttf", 28)
    except:
        font_math = font_main
        
    margin_x = 100 if not is_math else 50
    margin_y = 50
    line_height = 65 if is_math else 40 
    
    lines = []
    for paragraph in text.split('\n'):
        if not paragraph.strip():
            lines.append("")
            continue
        chars_per_line = 40 if is_math else 60
        wrapped = textwrap.wrap(paragraph, width=chars_per_line)
        lines.extend(wrapped)
        
    y = margin_y
    for line in lines:
        if y > height - 100:
            break
        x = margin_x
        tokens = re.split(r'(\[\d+/\d+\]|\s+)', line)
        for token in tokens:
            if not token:
                continue
            if token.startswith('[') and token.endswith(']') and '/' in token:
                frac = token[1:-1]
                num, den = frac.split('/')
                bbox_num = draw.textbbox((0, 0), num, font=font_main)
                w_num = bbox_num[2] - bbox_num[0]
                bbox_den = draw.textbbox((0, 0), den, font=font_main)
                w_den = bbox_den[2] - bbox_den[0]
                token_width = max(w_num, w_den) + 10
                if x + token_width > width - 50:
                    y += line_height
                    x = margin_x
                draw.text((x + (token_width - w_num)/2, y - 15), num, font=font_main, fill=(0, 0, 100))
                draw.line([(x, y + 20), (x + token_width, y + 20)], fill=(0, 0, 100), width=2)
                draw.text((x + (token_width - w_den)/2, y + 25), den, font=font_main, fill=(0, 0, 100))
                x += token_width + 5
            else:
                current_x = x
                for char in token:
                    if char in "△∠∥°²³":
                        font = font_math
                    else:
                        font = font_main
                    bbox = draw.textbbox((0, 0), char, font=font)
                    w = bbox[2] - bbox[0]
                    if current_x + w > width - 50:
                        y += line_height
                        current_x = margin_x
                    draw.text((current_x, y), char, font=font, fill=(0, 0, 100))
                    current_x += w
                x = current_x
        y += line_height
    bio = io.BytesIO()
    bio.name = 'notebook.png'
    img.save(bio, 'PNG')
    bio.seek(0)
    return bio

# -------------------- OPTIONAL WEB SERVER --------------------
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
                registration_step TEXT DEFAULT '',
                sub_expires_at TEXT DEFAULT NULL,
                sub_type TEXT DEFAULT NULL
            )
        """)
        columns = {row[1] for row in conn.execute("PRAGMA table_info(users)")}
        if "registration_step" not in columns:
            conn.execute("ALTER TABLE users ADD COLUMN registration_step TEXT DEFAULT ''")
        if "bonus_requests" not in columns:
            conn.execute("ALTER TABLE users ADD COLUMN bonus_requests INTEGER DEFAULT 0")
        if "sub_expires_at" not in columns:
            conn.execute("ALTER TABLE users ADD COLUMN sub_expires_at TEXT DEFAULT NULL")
        if "sub_type" not in columns:
            conn.execute("ALTER TABLE users ADD COLUMN sub_type TEXT DEFAULT NULL")

        conn.execute("""
            CREATE TABLE IF NOT EXISTS user_works (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                user_id INTEGER NOT NULL,
                subject TEXT NOT NULL,
                work_type TEXT NOT NULL,
                description TEXT DEFAULT '',
                photo_file_id TEXT NOT NULL,
                created_at TEXT DEFAULT CURRENT_TIMESTAMP
            )
        """)
        conn.execute("""
            CREATE TABLE IF NOT EXISTS promos (
                code TEXT PRIMARY KEY,
                uses_left INTEGER NOT NULL,
                bonus_amount INTEGER NOT NULL,
                expires_at TEXT DEFAULT NULL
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
            CREATE TABLE IF NOT EXISTS shop_packages (
                package_id TEXT PRIMARY KEY,
                title TEXT NOT NULL,
                amount INTEGER NOT NULL CHECK(amount >= 0),
                stars INTEGER NOT NULL CHECK(stars > 0),
                active INTEGER NOT NULL DEFAULT 1,
                created_at TEXT DEFAULT CURRENT_TIMESTAMP
            )
        """)
        
        conn.execute("DELETE FROM shop_packages")
        for package_id, package in DEFAULT_PACKAGES.items():
            conn.execute(
                "INSERT OR REPLACE INTO shop_packages (package_id, title, amount, stars) VALUES (?, ?, ?, ?)",
                (package_id, package["title"], package["amount"], package["stars"]),
            )
            
        conn.execute("""
            INSERT OR IGNORE INTO promos (code, uses_left, bonus_amount) 
            VALUES ('SLEEP', 25, 15)
        """)

def get_user(user_id: int):
    with db_connect() as conn:
        return conn.execute(
            """SELECT region, school, class_name, bonus_requests, registration_step, sub_expires_at, sub_type
               FROM users WHERE user_id = ?""",
            (user_id,),
        ).fetchone()

def get_user_works(user_id: int):
    with db_connect() as conn:
        return conn.execute(
            "SELECT id, subject, work_type, photo_file_id FROM user_works WHERE user_id=? ORDER BY id DESC",
            (user_id,)
        ).fetchall()

def add_user_work(user_id: int, subject: str, work_type: str, photo_file_id: str, description: str = ""):
    with db_connect() as conn:
        conn.execute(
            "INSERT INTO user_works (user_id, subject, work_type, photo_file_id, description) VALUES (?, ?, ?, ?, ?)",
            (user_id, subject, work_type, photo_file_id, description)
        )

def delete_user_work(work_id: int, user_id: int):
    with db_connect() as conn:
        conn.execute("DELETE FROM user_works WHERE id=? AND user_id=?", (work_id, user_id))

def ensure_user(user_id: int):
    with db_connect() as conn:
        conn.execute("INSERT OR IGNORE INTO users (user_id) VALUES (?)", (user_id,))

def begin_registration(user_id: int):
    with db_connect() as conn:
        conn.execute("""
            INSERT INTO users (user_id, region, school, class_name, bonus_requests, registration_step)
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
        conn.execute("UPDATE users SET registration_step = '' WHERE user_id = ?", (user_id,))

def get_daily_used(user_id: int) -> int:
    today = date.today().isoformat()
    with db_connect() as conn:
        row = conn.execute(
            "SELECT request_count FROM daily_usage WHERE user_id=? AND usage_date=?",
            (user_id, today),
        ).fetchone()
    return row[0] if row else 0

def get_balance(user_id: int) -> int:
    with db_connect() as conn:
        row = conn.execute("SELECT bonus_requests FROM users WHERE user_id=?", (user_id,)).fetchone()
    return max(0, int(row[0])) if row else 0

def add_balance(user_id: int, amount: int, reason: str, reference: Optional[str] = None):
    if amount <= 0:
        raise ValueError("Balance amount must be positive")
    with db_connect() as conn:
        conn.execute("BEGIN IMMEDIATE")
        exists = conn.execute("SELECT 1 FROM users WHERE user_id=?", (user_id,)).fetchone()
        if not exists:
            return False
        if reference:
            cur = conn.execute(
                "INSERT OR IGNORE INTO balance_ledger (user_id, amount, reason, reference) VALUES (?, ?, ?, ?)",
                (user_id, amount, reason, reference),
            )
            if cur.rowcount == 0:
                return False
        else:
            conn.execute(
                "INSERT INTO balance_ledger (user_id, amount, reason) VALUES (?, ?, ?)",
                (user_id, amount, reason),
            )
        conn.execute("UPDATE users SET bonus_requests = bonus_requests + ? WHERE user_id=?", (amount, user_id))
        return True

def consume_request(user_id: int, cost: int = 1, require_paid: bool = False):
    today = date.today().isoformat()
    with db_connect() as conn:
        conn.execute("BEGIN IMMEDIATE")
        row = conn.execute(
            "SELECT bonus_requests, sub_expires_at, sub_type FROM users WHERE user_id=?", (user_id,)
        ).fetchone()
        if not row:
            return False, "Сначала настрой профиль командой /start."
            
        bonus = row[0]
        sub_expires_at = row[1]
        sub_type = row[2]
        
        if sub_expires_at and datetime.now() < datetime.fromisoformat(sub_expires_at):
            if sub_type == "sub_1m_15":
                row_daily = conn.execute(
                    "SELECT request_count FROM daily_usage WHERE user_id=? AND usage_date=?",
                    (user_id, today),
                ).fetchone()
                used = row_daily[0] if row_daily else 0
                if used >= 15:
                    return False, "Дневной лимит по подписке (15 решений) исчерпан."
            return True, "OK (подписка)"

        if require_paid:
            if bonus < cost:
                return False, "Этот уровень доступен только с купленными решениями."
            conn.execute("UPDATE users SET bonus_requests=bonus_requests-? WHERE user_id=?", (cost, user_id))
            conn.execute("INSERT INTO balance_ledger (user_id, amount, reason) VALUES (?, ?, ?)", (user_id, -cost, "Использовано PRO-решений"))
            return True, "OK"
            
        if bonus >= cost:
            conn.execute("UPDATE users SET bonus_requests=bonus_requests-? WHERE user_id=?", (cost, user_id))
            conn.execute("INSERT INTO balance_ledger (user_id, amount, reason) VALUES (?, ?, ?)", (user_id, -cost, f"Использовано {cost} доп. решений"))
            return True, f"использовано {cost} доп. решений"

        row_daily = conn.execute(
            "SELECT request_count FROM daily_usage WHERE user_id=? AND usage_date=?",
            (user_id, today),
        ).fetchone()
        used = row_daily[0] if row_daily else 0
        
        if used + cost > FREE_DAILY_LIMIT:
            return False, f"Не хватает решений. Бесплатных осталось {max(0, FREE_DAILY_LIMIT - used)}. Купи в магазине."
            
        conn.execute("""
            INSERT INTO daily_usage (user_id, usage_date, request_count)
            VALUES (?, ?, ?)
            ON CONFLICT(user_id, usage_date)
            DO UPDATE SET request_count=request_count+?
        """, (user_id, today, cost, cost))
        return True, f"использовано {cost} бесплатных решений"

def redeem_promo(user_id: int, code: str):
    code = code.strip().upper()
    with db_connect() as conn:
        conn.execute("BEGIN IMMEDIATE")
        user = conn.execute("SELECT user_id FROM users WHERE user_id=? AND registration_step=''", (user_id,)).fetchone()
        if not user:
            return False, "Сначала закончи регистрацию через /start."
        
        promo = conn.execute("SELECT uses_left, bonus_amount, expires_at FROM promos WHERE code=?", (code,)).fetchone()
        if not promo or promo[0] <= 0:
            return False, "Промокод не найден или его активации закончились."
            
        if promo[2]:
            try:
                exp_date = datetime.fromisoformat(promo[2])
                if datetime.now() > exp_date:
                    return False, "Срок действия этого промокода истек."
            except ValueError:
                pass
                
        if conn.execute("SELECT 1 FROM promo_uses WHERE user_id=? AND code=?", (user_id, code)).fetchone():
            return False, "Ты уже активировал этот промокод."
            
        conn.execute("INSERT INTO promo_uses (user_id, code) VALUES (?, ?)", (user_id, code))
        conn.execute("UPDATE promos SET uses_left=uses_left-1 WHERE code=?", (code,))
        conn.execute("UPDATE users SET bonus_requests=bonus_requests+? WHERE user_id=?", (promo[1], user_id))
        conn.execute("INSERT INTO balance_ledger (user_id, amount, reason) VALUES (?, ?, ?)", (user_id, promo[1], f"Активация промокода {code}"))
        return True, f"Начислено дополнительных решений: {promo[1]}."

def get_packages(active_only: bool = True):
    query = "SELECT package_id, title, amount, stars FROM shop_packages"
    if active_only:
        query += " WHERE active=1"
    query += " ORDER BY stars, amount"
    with db_connect() as conn:
        rows = conn.execute(query).fetchall()
    return {row[0]: {"title": row[1], "amount": int(row[2]), "stars": int(row[3])} for row in rows}

def get_package(package_id: str):
    with db_connect() as conn:
        row = conn.execute("SELECT title, amount, stars FROM shop_packages WHERE package_id=? AND active=1", (package_id,)).fetchone()
    return {"title": row[0], "amount": int(row[1]), "stars": int(row[2])} if row else None

# -------------------- GEMINI --------------------
async def generate_content(contents, system_instruction=None, is_pro=False):
    if client is None:
        raise RuntimeError("На сервере не задан GEMINI_API_KEY.")
    for attempt in range(3):
        try:
            response = await client.aio.models.generate_content(
                model=GEMINI_MODEL,
                contents=contents,
                config=types.GenerateContentConfig(
                    temperature=0.6 if not is_pro else 0.4,
                    system_instruction=system_instruction
                ),
            )
            if not response.text:
                raise RuntimeError("Gemini вернул пустой ответ.")
            return response.text.strip()
        except Exception as e:
            raw_error = str(e).lower()
            if ("503" in raw_error or "unavailable" in raw_error or "429" in raw_error):
                if attempt < 2:
                    await asyncio.sleep(2)
                    continue
            raise e

def friendly_ai_error(error: Exception) -> str:
    logger.exception("Gemini error: %s", error)
    raw = str(error).lower()
    if "404" in raw or "not found" in raw:
        return "Не найдена модель Gemini. Проверь GEMINI_MODEL в настройках Railway."
    if "429" in raw or "resource_exhausted" in raw or "quota" in raw:
        return "Сейчас превышен лимит запросов к Gemini. Попробуй позже."
    if "api key" in raw or "401" in raw or "403" in raw or "permission" in raw:
        return "Не удалось авторизоваться в Gemini. Проверь GEMINI_API_KEY."
    if "503" in raw or "unavailable" in raw:
        return "Сервера Google перегружены. Попробуй через минуту."
    return "Не получилось обработать запрос. Попробуй ещё раз позже."

# -------------------- UI --------------------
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
        [
            InlineKeyboardButton("📂 Мои работы", callback_data="menu_works"),
            InlineKeyboardButton("ℹ️ О нас", callback_data="menu_about"),
        ],
        [InlineKeyboardButton("🆘 Хелпер (Поддержка)", callback_data="menu_help_support")],
    ])

def profile_keyboard():
    return InlineKeyboardMarkup([
        [InlineKeyboardButton("✏️ Изменить город", callback_data="edit_city"),
         InlineKeyboardButton("✏️ Изменить класс", callback_data="edit_class")],
        [InlineKeyboardButton("📂 Мои работы (стиль)", callback_data="menu_works")],
        [InlineKeyboardButton("⭐ Баланс и лимиты", callback_data="menu_balance")],
        [InlineKeyboardButton("🛒 Купить решения", callback_data="shop_open")],
        [InlineKeyboardButton("⬅️ Главное меню", callback_data="menu_home")],
    ])

def works_keyboard():
    return InlineKeyboardMarkup([
        [InlineKeyboardButton("➕ Добавить работу", callback_data="work_add_start")],
        [InlineKeyboardButton("⬅️ В профиль", callback_data="menu_profile")],
    ])

def shop_keyboard():
    rows = []
    for package_id, package in get_packages().items():
        price_text = f"{package['stars']} ⭐"
        rows.append([InlineKeyboardButton(f"{package['title']} — {price_text}", callback_data=f"buy:{package_id}")])
    rows.append([InlineKeyboardButton("⬅️ В профиль", callback_data="menu_profile")])
    return InlineKeyboardMarkup(rows)

def balance_text(user_id: int):
    user = get_user(user_id)
    if not user: return "Ошибка."
    sub_exp = user[5]
    sub_type = user[6]
    
    sub_info = "Нет активной подписки"
    if sub_exp and datetime.now() < datetime.fromisoformat(sub_exp):
        name = DEFAULT_PACKAGES.get(sub_type, {}).get("title", "Подписка")
        sub_info = f"Активна: {name}\nДействует до: {datetime.fromisoformat(sub_exp).strftime('%d.%m.%Y %H:%M')}"
        
    bonus = get_balance(user_id)
    used = get_daily_used(user_id)
    free_left = max(0, FREE_DAILY_LIMIT - used)
    return (
        "⭐ Твой баланс и лимиты\n\n"
        f"Подписка: {sub_info}\n\n"
        f"Дополнительные (PRO) решения: {bonus}\n"
        f"Бесплатные решения сегодня: {free_left} из {FREE_DAILY_LIMIT}\n\n"
        "💡 Тарифы:\n"
        "• Слабый/Средний ученик = 1 шт.\n"
        "• Сильный ученик (PRO) = 2 шт.\n"
        "• Листочек с решением = 3 шт.\n\n"
        "Дополнительные решения не сгорают."
    )

async def show_profile(message, user_id: int, first_name: str):
    user = get_user(user_id)
    if not user or user[4]:
        await message.reply_text("Сначала настрой профиль командой /start.")
        return
    region, school, class_name, bonus, _, sub_exp, sub_type = user
    
    sub_info = "Нет"
    if sub_exp and datetime.now() < datetime.fromisoformat(sub_exp):
        sub_info = DEFAULT_PACKAGES.get(sub_type, {}).get("title", "Подписка")
        
    await message.reply_text(
        "👤 Твой профиль\n\n"
        f"Никнейм: {first_name}\n"
        f"Город: {region or 'не указан'}\n"
        f"Школа: {school or 'не указана'}\n"
        f"Класс: {class_name or 'не указан'}\n"
        f"Подписка: {sub_info}\n"
        f"Дополнительные решения: {bonus}\n"
        f"Бесплатный лимит: {FREE_DAILY_LIMIT - get_daily_used(user_id)} из {FREE_DAILY_LIMIT}",
        reply_markup=profile_keyboard()
    )

# -------------------- HANDLERS --------------------
async def start(update: Update, context: ContextTypes.DEFAULT_TYPE):
    user_id = update.effective_user.id
    ensure_user(user_id)
    user = get_user(user_id)
    if not user or user[4]:
        begin_registration(user_id)
        await update.message.reply_text("👋 Привет! Давай познакомимся.\n\nВ каком городе ты живёшь? Напиши название.")
        return
    await update.message.reply_text("👋 С возвращением! Выбери действие:", reply_markup=main_menu_keyboard())

async def help_command(update: Update, context: ContextTypes.DEFAULT_TYPE):
    await update.message.reply_text(
        "📖 Помощь:\n"
        "/start - начать\n/menu - меню\n/profile - профиль\n/balance - лимиты\n"
        "/shop - магазин\n/promo - промокод\n/works - работы\n\n"
        "Чтобы решить задание, отправь фото или текст."
    )

async def menu_command(update: Update, context: ContextTypes.DEFAULT_TYPE):
    await update.message.reply_text("Главное меню:", reply_markup=main_menu_keyboard())

async def profile_command(update: Update, context: ContextTypes.DEFAULT_TYPE):
    await show_profile(update.message, update.effective_user.id, update.effective_user.first_name)

async def balance_command(update: Update, context: ContextTypes.DEFAULT_TYPE):
    await update.message.reply_text(balance_text(update.effective_user.id))

async def shop_command(update: Update, context: ContextTypes.DEFAULT_TYPE):
    await update.message.reply_text("🛒 Магазин решений:", reply_markup=shop_keyboard())

async def promo_command(update: Update, context: ContextTypes.DEFAULT_TYPE):
    await update.message.reply_text("Введи промокод:")

async def works_command(update: Update, context: ContextTypes.DEFAULT_TYPE):
    user_id = update.effective_user.id
    works = get_user_works(user_id)
    if not works:
        await update.message.reply_text("У тебя пока нет сохранённых работ.", reply_markup=works_keyboard())
        return
    text = "📂 Твои работы:\n\n"
    for work in works:
        text += f"• {work[1]} — {work[2]}\n"
    await update.message.reply_text(text, reply_markup=works_keyboard())

async def button_callback(update: Update, context: ContextTypes.DEFAULT_TYPE):
    query = update.callback_query
    await query.answer()
    data = query.data
    user_id = query.from_user.id

    if data == "menu_home":
        await query.edit_message_text("Главное меню:", reply_markup=main_menu_keyboard())
    elif data == "menu_profile":
        await query.edit_message_text("👤 Профиль", reply_markup=profile_keyboard())
        await show_profile(query.message, user_id, query.from_user.first_name)
    elif data == "menu_balance":
        await query.edit_message_text(balance_text(user_id), reply_markup=main_menu_keyboard())
    elif data == "menu_works":
        works = get_user_works(user_id)
        if not works:
            await query.edit_message_text("У тебя пока нет сохранённых работ.", reply_markup=works_keyboard())
        else:
            text = "📂 Твои работы:\n\n"
            for work in works:
                text += f"• {work[1]} — {work[2]}\n"
            await query.edit_message_text(text, reply_markup=works_keyboard())
    elif data == "menu_promo":
        await query.edit_message_text("Введи промокод:")
        context.user_data['awaiting_promo'] = True
    elif data == "menu_about":
        await query.edit_message_text("ℹ️ Бот-помощник с ИИ. 2 бесплатных решения в день.", reply_markup=main_menu_keyboard())
    elif data == "menu_help_support":
        await query.edit_message_text("🆘 Поддержка: @your_support_username", reply_markup=main_menu_keyboard())
    elif data == "menu_solve":
        await query.edit_message_text("Отправь мне фото задания или напиши текст. Я решу!", reply_markup=InlineKeyboardMarkup([[InlineKeyboardButton("⬅️ Назад", callback_data="menu_home")]]))
    elif data == "shop_open":
        await query.edit_message_text("🛒 Магазин решений:", reply_markup=shop_keyboard())
    elif data.startswith("buy:"):
        package_id = data.split(":")[1]
        package = get_package(package_id)
        if not package:
            await query.edit_message_text("Пакет не найден.")
            return
        await context.bot.send_invoice(
            chat_id=user_id,
            title=package["title"],
            description=f"Покупка: {package['title']}",
            payload=package_id,
            provider_token="",
            currency="XTR",
            prices=[LabeledPrice(label=package["title"], amount=package["stars"])],
        )
        await query.edit_message_text("Счёт отправлен. Проверь чат.")
    elif data == "edit_city":
        await query.edit_message_text("Введи новый город:")
        context.user_data['editing'] = 'city'
    elif data == "edit_class":
        await query.edit_message_text("Введи новый класс (например, 9А):")
        context.user_data['editing'] = 'class'
    elif data == "work_add_start":
        await query.edit_message_text("Отправь фото работы и в подписи укажи предмет и тип.")
        context.user_data['adding_work'] = True
    elif data.startswith("work_del:"):
        work_id = int(data.split(":")[1])
        delete_user_work(work_id, user_id)
        await query.edit_message_text("Работа удалена.", reply_markup=works_keyboard())

async def handle_message(update: Update, context: ContextTypes.DEFAULT_TYPE):
    try:
        user_id = update.effective_user.id
        user = get_user(user_id)
        if not user:
            await update.message.reply_text("Пожалуйста, начни с /start")
            return

        # --- РЕГИСТРАЦИЯ ---
        if user[4]:  
            step = user[4]
            text = update.message.text.strip() if update.message.text else ""
            if step == 'region':
                city = validate_city(text)
                if not city:
                    await update.message.reply_text("Город не найден. Попробуй ещё раз.")
                    return
                update_registration(user_id, 'region', city, 'school')
                await update.message.reply_text("Отлично! Теперь напиши свою школу (или «нет»).")
            elif step == 'school':
                school = text if text.lower() != 'нет' else ''
                update_registration(user_id, 'school', school, 'class_name')
                await update.message.reply_text("Какой ты класс? (например, 9А)")
            elif step == 'class_name':
                class_name = validate_class(text)
                if not class_name:
                    await update.message.reply_text("Не понял класс. Напиши в формате 9А, 10Б.")
                    return
                update_registration(user_id, 'class_name', class_name, '')
                finish_registration(user_id)
                await update.message.reply_text("✅ Регистрация завершена!", reply_markup=main_menu_keyboard())
            return

        # --- ПРОМОКОД ---
        if context.user_data.get('awaiting_promo'):
            context.user_data['awaiting_promo'] = False
            success, msg = redeem_promo(user_id, update.message.text)
            await update.message.reply_text(msg)
            return

        # --- РЕДАКТИРОВАНИЕ ПРОФИЛЯ ---
        if context.user_data.get('editing'):
            field = context.user_data.pop('editing')
            if field == 'city':
                city = validate_city(update.message.text)
                if not city:
                    await update.message.reply_text("Город не найден.")
                    return
                update_registration(user_id, 'region', city, '')
                await update.message.reply_text("Город обновлён.")
            elif field == 'class':
                class_name = validate_class(update.message.text)
                if not class_name:
                    await update.message.reply_text("Неверный формат класса.")
                    return
                update_registration(user_id, 'class_name', class_name, '')
                await update.message.reply_text("Класс обновлён.")
            return

        # --- ДОБАВЛЕНИЕ РАБОТЫ ---
        if context.user_data.get('adding_work'):
            if update.message.photo:
                caption = update.message.caption or "Без описания"
                parts = caption.split(maxsplit=1)
                subject = parts[0] if parts else "Другое"
                work_type = parts[1] if len(parts) > 1 else "Работа"
                photo_file_id = update.message.photo[-1].file_id
                add_user_work(user_id, subject, work_type, photo_file_id, caption)
                await update.message.reply_text("✅ Работа сохранена!")
                context.user_data['adding_work'] = False
            else:
                await update.message.reply_text("Пожалуйста, отправь фото работы.")
            return

        # --- РЕШЕНИЕ ЗАДАНИЯ ---
        text = update.message.text or update.message.caption
        photo = update.message.photo[-1] if update.message.photo else None

        if not text and not photo:
            await update.message.reply_text("Отправь текст или фото задания.")
            return

        success, msg = consume_request(user_id, cost=1)
        if not success:
            await update.message.reply_text(msg)
            return

        await update.message.reply_text("⏳ Решаю...")

        # Системный промпт с жесткими правилами
        system_instruction = (
            "Ты — умный школьный помощник. Выполняй задания строго по правилам:\n"
            "1. Пиши БЕЗ Markdown-разметки (никаких **, ##, --).\n"
            "2. Для степеней используй символы ², ³. Дроби пиши через слэш (1/2), без квадратных скобок.\n"
            "3. Если просят написать письмо, сочинение или серьезный текст, пиши развернуто, с вступлением, основной частью и заключением.\n"
            "4. Если нужно составить предложения или текст по параметрам, строго соблюдай количество и условия.\n"
            "5. Если это русский язык: объясняй, почему пропущена буква (проверочное слово), что подчеркнуть (грамматические основы, причастные обороты) и как это выделить.\n"
            "6. Если нужна таблица, создай её в виде текста.\n"
            "7. В САМОМ НАЧАЛЕ ОТВЕТА В СКОБКАХ БОЛЬШИМИ БУКВАМИ НАПИШИ ПОЯСНЕНИЕ: (ВНИМАНИЕ! СИМВОЛЫ ² И ³ ОЗНАЧАЮТ СТЕПЕНЬ, А ДРОБИ ЗАПИСАНЫ ЧЕРЕЗ СЛЭШ /).\n"
        )

        if photo:
            file = await context.bot.get_file(photo.file_id)
            file_path = f"temp_{user_id}.jpg"
            await file.download_to_drive(file_path)
            with open(file_path, "rb") as f:
                image_data = f.read()
            os.remove(file_path)
            contents = [
                types.Part.from_bytes(data=image_data, mime_type="image/jpeg"),
                "Реши задание на фото. Напиши подробное решение."
            ]
        else:
            contents = f"Реши задание: {text}. Напиши подробное решение."

        answer = await generate_content(contents, system_instruction=system_instruction)
        answer = clean_ai_text(answer)
        
        # ЖЕСТКАЯ ПРОВЕРКА: Если в ответе есть дроби или степени, и ИИ забыл написать пояснение, добавляем его принудительно.
        if '²' in answer or '³' in answer or re.search(r'\d+\s*/\s*\d+', answer):
            disclaimer = "(ВНИМАНИЕ! ЗНАКИ ² И ³ ОЗНАЧАЮТ СТЕПЕНЬ (КВАДРАТ И КУБ). ДРОБИ НАПИСАНЫ ЧЕРЕЗ СЛЭШ (/), НАПРИМЕР 1/2.)\n\n"
            # Если ИИ уже написал что-то похожее в начале, не дублируем
            if not answer.upper().startswith("(ВНИМАНИЕ"):
                answer = disclaimer + answer
        
        await send_long_message(update.message, answer)

    except Exception as e:
        logger.exception("Ошибка в handle_message")
        await update.message.reply_text(f"Произошла ошибка: {e}")

async def precheckout_callback(update: Update, context: ContextTypes.DEFAULT_TYPE):
    await update.pre_checkout_query.answer(ok=True)

async def successful_payment_callback(update: Update, context: ContextTypes.DEFAULT_TYPE):
    user_id = update.effective_user.id
    payment = update.message.successful_payment
    package_id = payment.invoice_payload
    stars = payment.total_amount
    charge_id = payment.telegram_payment_charge_id

    package = get_package(package_id)
    if not package:
        return

    with db_connect() as conn:
        conn.execute(
            "INSERT OR IGNORE INTO star_payments (user_id, package_id, stars, requests, telegram_charge_id) VALUES (?, ?, ?, ?, ?)",
            (user_id, package_id, stars, package["amount"], charge_id)
        )

    if package_id.startswith("sub_"):
        duration = None
        if "1m" in package_id:
            duration = timedelta(days=30)
        elif "3m" in package_id:
            duration = timedelta(days=90)
        elif "6m" in package_id:
            duration = timedelta(days=180)
        if duration:
            expires = (datetime.now() + duration).isoformat()
            with db_connect() as conn:
                conn.execute("UPDATE users SET sub_expires_at=?, sub_type=? WHERE user_id=?", (expires, package_id, user_id))
            await update.message.reply_text(f"✅ Подписка «{package['title']}» активирована!")
    else:
        add_balance(user_id, package["amount"], f"Покупка {package['title']}", charge_id)
        await update.message.reply_text(f"✅ Начислено {package['amount']} решений!")

def main():
    init_db()
    threading.Thread(target=run_web, daemon=True).start()

    application = Application.builder().token(TELEGRAM_TOKEN).build()

    application.add_handler(CommandHandler("start", start))
    application.add_handler(CommandHandler("help", help_command))
    application.add_handler(CommandHandler("menu", menu_command))
    application.add_handler(CommandHandler("profile", profile_command))
    application.add_handler(CommandHandler("balance", balance_command))
    application.add_handler(CommandHandler("shop", shop_command))
    application.add_handler(CommandHandler("promo", promo_command))
    application.add_handler(CommandHandler("works", works_command))

    application.add_handler(CallbackQueryHandler(button_callback))
    application.add_handler(PreCheckoutQueryHandler(precheckout_callback))
    application.add_handler(MessageHandler(filters.SUCCESSFUL_PAYMENT, successful_payment_callback))

    application.add_handler(MessageHandler(filters.TEXT & ~filters.COMMAND, handle_message))
    application.add_handler(MessageHandler(filters.PHOTO, handle_message))

    logger.info("Бот запущен")
    application.run_polling()

if __name__ == "__main__":
    main()
