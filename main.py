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

# ОБНОВЛЕННЫЙ СПИСОК ПАКЕТОВ С ПОДПИСКАМИ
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

def parse_duration(text: str) -> Optional[str]:
    text = text.strip().lower()
    if text in ["inf", "бес", "бесконечно", "0"]:
        return None
    match = re.match(r'^(\d+)([hdm])$', text)
    if not match:
        return "error"
    amount = int(match.group(1))
    unit = match.group(2)
    if unit == 'h':
        delta = timedelta(hours=amount)
    elif unit == 'd':
        delta = timedelta(days=amount)
    elif unit == 'm':
        delta = timedelta(minutes=amount)
    else:
        return "error"
    return (datetime.now() + delta).isoformat()

# -------------------- НЕЙРО-ХУДОЖНИК (ГЕНЕРАЦИЯ ЛИСТА) --------------------

def get_handwriting_font(size=32):
    font_path = "handwriting.ttf"
    if not os.path.exists(font_path):
        try:
            url = "https://github.com/googlefonts/caveat/raw/master/fonts/ttf/Caveat-Regular.ttf"
            urllib.request.urlretrieve(url, font_path)
        except Exception as e:
            logger.error(f"Не удалось скачать шрифт: {e}")
            return ImageFont.load_default()
    try:
        return ImageFont.truetype(font_path, size)
    except:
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
                    if char in "△∠∥°":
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
        promo_cols = {row[1] for row in conn.execute("PRAGMA table_info(promos)")}
        if "expires_at" not in promo_cols:
            conn.execute("ALTER TABLE promos ADD COLUMN expires_at TEXT DEFAULT NULL")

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
                amount INTEGER NOT NULL CHECK(amount >= 0),
                stars INTEGER NOT NULL CHECK(stars > 0),
                active INTEGER NOT NULL DEFAULT 1,
                created_at TEXT DEFAULT CURRENT_TIMESTAMP
            )
        """)
        
        # Очищаем старые пакеты и ставим новые цены
        conn.execute("DELETE FROM shop_packages")
        for package_id, package in DEFAULT_PACKAGES.items():
            conn.execute(
                "INSERT OR REPLACE INTO shop_packages (package_id, title, amount, stars) VALUES (?, ?, ?, ?)",
                (package_id, package["title"], package["amount"], package["stars"]),
            )
            
        # Создаем твой стартовый промокод SLEEP (25 активаций, 15 решений)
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

def get_work_count(user_id: int, subject: str) -> int:
    with db_connect() as conn:
        row = conn.execute(
            "SELECT COUNT(*) FROM user_works WHERE user_id=? AND subject=?",
            (user_id, subject)
        ).fetchone()
        return row[0] if row else 0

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
        row = conn.execute(
            "SELECT bonus_requests FROM users WHERE user_id=?",
            (user_id,),
        ).fetchone()
    return max(0, int(row[0])) if row else 0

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
            "UPDATE users SET bonus_requests = bonus_requests + ? WHERE user_id=?",
            (amount, user_id),
        )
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
        
        # Проверка подписки
        if sub_expires_at and datetime.now() < datetime.fromisoformat(sub_expires_at):
            if sub_type == "sub_1m_15":
                # Лимит 15 в день
                row_daily = conn.execute(
                    "SELECT request_count FROM daily_usage WHERE user_id=? AND usage_date=?",
                    (user_id, today),
                ).fetchone()
                used = row_daily[0] if row_daily else 0
                if used >= 15:
                    return False, "Дневной лимит по подписке (15 решений) исчерпан."
            # Если безлимит — пропускаем проверку
            return True, "OK (подписка)"

        if require_paid:
            if bonus < cost:
                return False, "Этот уровень доступен только с купленными решениями (нужно хотя бы 1 на балансе)."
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
            return False, f"Не хватает решений. Для этого действия нужно {cost} шт., а бесплатных осталось {max(0, FREE_DAILY_LIMIT - used)}. Купи в магазине."
            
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
        user = conn.execute(
            "SELECT user_id FROM users WHERE user_id=? AND registration_step=''",
            (user_id,),
        ).fetchone()
        if not user:
            return False, "Сначала закончи регистрацию через /start."
        
        promo = conn.execute(
            "SELECT uses_left, bonus_amount, expires_at FROM promos WHERE code=?", (code,)
        ).fetchone()
        
        if not promo or promo[0] <= 0:
            return False, "Промокод не найден или его активации закончились."
            
        if promo[2]:
            try:
                exp_date = datetime.fromisoformat(promo[2])
                if datetime.now() > exp_date:
                    return False, "Срок действия этого промокода истек."
            except ValueError:
                pass
                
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
            "UPDATE users SET bonus_requests=bonus_requests+? WHERE user_id=?",
            (promo[1], user_id),
        )
        conn.execute(
            "INSERT INTO balance_ledger (user_id, amount, reason) VALUES (?, ?, ?)",
            (user_id, promo[1], f"Активация промокода {code}"),
        )
        return True, f"Начислено дополнительных решений: {promo[1]}."

def get_packages(active_only: bool = True):
    query = "SELECT package_id, title, amount, stars FROM shop_packages"
    if active_only:
        query += " WHERE active=1"
    query += " ORDER BY stars, amount"
    with db_connect() as conn:
        rows = conn.execute(query).fetchall()
    return {
        row[0]: {"title": row[1], "amount": int(row[2]), "stars": int(row[3])}
        for row in rows
    }

def get_package(package_id: str):
    with db_connect() as conn:
        row = conn.execute(
            "SELECT title, amount, stars FROM shop_packages WHERE package_id=? AND active=1",
            (package_id,),
        ).fetchone()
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
        return "Сейчас превышен лимит запросов к Gemini. Попробуй немного позже."
    if "api key" in raw or "401" in raw or "403" in raw or "permission" in raw:
        return "Не удалось авторизоваться в Gemini. Проверь GEMINI_API_KEY в Railway."
    if "503" in raw or "unavailable" in raw:
        return "Сервера Google сейчас перегружены. Пожалуйста, попробуй отправить задание ещё раз через минуту."
    return "Не получилось обработать запрос. Попробуй ещё раз позже."

# -------------------- UI: PROFILE / SHOP / WORKS --------------------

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
        rows.append([InlineKeyboardButton(
            f"{package['title']} — {price_text}",
            callback_data=f"buy:{package_id}",
        )])
    rows.append([InlineKeyboardButton("⬅️ В профиль", callback_data="menu_profile")])
    return InlineKeyboardMarkup(rows)

def balance_text(user_id: int):
    user = get_user(user_id)
    if not user:
        return "Ошибка."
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
        "Дополнительные решения не сгорают по окончании дня."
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
