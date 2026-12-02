import os
import logging
import sqlite3
import threading
import uuid
import asyncio
import difflib
import re
import io
import urllib.request
import random
from contextlib import contextmanager
from datetime import date, datetime, timedelta, timezone, time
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
from telegram.error import Forbidden
from PIL import Image, ImageDraw, ImageFont

# -------------------- CONFIG --------------------

logging.basicConfig(
    format="%(asctime)s - %(name)s - %(levelname)s - %(message)s",
    level=logging.INFO,
)
logger = logging.getLogger("gdz_bot")

# Московское время для лимитов и рассылок
MSK = timezone(timedelta(hours=3))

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
    return (datetime.now(MSK) + delta).isoformat()

# -------------------- FONT MANAGEMENT --------------------

_FONT_LOCK = threading.Lock()
_FONT_CACHE: dict = {}
_FONT_NAME = "Roboto-Full-Regular.ttf"

_FONT_MIRRORS = [
    "https://github.com/googlefonts/roboto-2/raw/main/src/hinted/Roboto-Regular.ttf",
    "https://raw.githubusercontent.com/googlefonts/roboto-2/main/src/hinted/Roboto-Regular.ttf",
]

def _font_search_paths():
    return [
        _FONT_NAME,
        os.path.join(os.path.dirname(os.path.abspath(__file__)), _FONT_NAME),
        os.path.join("/tmp", _FONT_NAME),
    ]

def _is_valid_font(path: str) -> bool:
    if not os.path.exists(path):
        return False
    try:
        if os.path.getsize(path) < 50_000:
            return False
        font = ImageFont.truetype(path, 20)
        font.getbbox("Я") 
        return True
    except Exception:
        return False

def _download_font(target_path: str) -> bool:
    tmp_path = f"{target_path}.tmp"
    for url in _FONT_MIRRORS:
        try:
            req = urllib.request.Request(
                url, headers={"User-Agent": "Mozilla/5.0 (compatible; GDZ-Bot/1.0)"}
            )
            with urllib.request.urlopen(req, timeout=25) as response:
                data = response.read()
            if len(data) < 50_000:
                continue
            with open(tmp_path, "wb") as handle:
                handle.write(data)
            if not _is_valid_font(tmp_path):
                try:
                    os.remove(tmp_path)
                except OSError:
                    pass
                continue
            os.replace(tmp_path, target_path)
            logger.info("Font saved to %s (source=%s)", target_path, url)
            return True
        except Exception as error:
            logger.warning("Font download failed from %s: %s", url, error)
            if os.path.exists(tmp_path):
                try:
                    os.remove(tmp_path)
                except OSError:
                    pass
    return False

def _ensure_font_file() -> Optional[str]:
    for path in _font_search_paths():
        if _is_valid_font(path):
            return path
    with _FONT_LOCK:
        for path in _font_search_paths():
            if _is_valid_font(path):
                return path
        primary = _font_search_paths()[0]
        if _download_font(primary):
            return primary
    return None

def get_font(size: int = 42):
    cached = _FONT_CACHE.get(size)
    if cached is not None:
        return cached

    font_path = _ensure_font_file()
    if font_path:
        try:
            font = ImageFont.truetype(font_path, size)
            _FONT_CACHE[size] = font
            return font
        except Exception as error:
            logger.warning("Failed to load font at size %d: %s", size, error)

    for fallback in (
        "/usr/share/fonts/truetype/dejavu/DejaVuSans.ttf",
        "/usr/share/fonts/truetype/liberation/LiberationSans-Regular.ttf",
        "/usr/share/fonts/TTF/DejaVuSans.ttf",
    ):
        if os.path.exists(fallback):
            try:
                return ImageFont.truetype(fallback, size)
            except Exception:
                continue

    logger.error("No usable font found, falling back to PIL default")
    return ImageFont.load_default()

def preload_font_async():
    try:
        path = _ensure_font_file()
        if path:
            get_font(42)
            logger.info("Font preloaded: %s", path)
        else:
            logger.error("Font preload failed — will fall back to system fonts")
    except Exception:
        logger.exception("Unexpected error during font preload")

# -------------------- НЕЙРО-ХУДОЖНИК (ГЕНЕРАЦИЯ ЛИСТА) --------------------

def tokenize_text_for_draw(text):
    tokens = []
    current = ""
    in_bracket = False
    for char in text:
        if char == '[':
            if current: tokens.append(current)
            current = "["
            in_bracket = True
        elif char == ']':
            current += "]"
            tokens.append(current)
            current = ""
            in_bracket = False
        elif char == ' ' and not in_bracket:
            if current: tokens.append(current)
            tokens.append(" ")
            current = ""
        else:
            current += char
    if current: tokens.append(current)
    return tokens

def create_notebook_images(text, is_math=True) -> list[io.BytesIO]:
    width, height = 1000, 1400
    margin_x = 80 if not is_math else 60
    margin_y = 60
    line_height = 75 if is_math else 65 
    
    font_main = get_font(42)
    font_math = get_font(36)

    text = text.replace("^2", "²").replace("^3", "³")

    pages = []
    img = Image.new('RGB', (width, height), color=(255, 255, 255))
    draw = ImageDraw.Draw(img)

    def draw_bg(draw_obj):
        if is_math:
            for x in range(0, width, 25):
                draw_obj.line([(x, 0), (x, height)], fill=(200, 200, 255), width=1)
            for y in range(0, height, 25):
                draw_obj.line([(0, y), (width, y)], fill=(200, 200, 255), width=1)
        else:
            for y in range(50, height, 40):
                draw_obj.line([(0, y), (width, y)], fill=(200, 220, 200), width=1)
            draw_obj.line([(80, 0), (80, height)], fill=(255, 150, 150), width=2)

    draw_bg(draw)
    y = margin_y

    def finish_page():
        watermark_font = get_font(24)
        draw.text((width - 280, height - 40), "@vyruchalka_gdz_bot", font=watermark_font, fill=(180, 180, 180))
        bio = io.BytesIO()
        bio.name = 'notebook.png'
        img.save(bio, 'PNG')
        bio.seek(0)
        pages.append(bio)

    for paragraph in text.split('\n'):
        if not paragraph.strip():
            y += line_height // 2
            continue

        tokens = tokenize_text_for_draw(paragraph)
        current_x = margin_x
        
        for token in tokens:
            if not token: continue

            if token == " ":
                current_x += 15
                continue

            if token.startswith('[') and token.endswith(']') and '/' in token:
                frac = token[1:-1]
                num, den = frac.split('/', 1)
                
                bbox_num = draw.textbbox((0, 0), num, font=font_main)
                w_num = bbox_num[2] - bbox_num[0]
                bbox_den = draw.textbbox((0, 0), den, font=font_main)
                w_den = bbox_den[2] - bbox_den[0]

                token_width = max(w_num, w_den) + 20
                
                if current_x + token_width > width - 50:
                    y += line_height
                    current_x = margin_x
                
                if y > height - 100:
                    finish_page()
                    img = Image.new('RGB', (width, height), color=(255, 255, 255))
                    draw = ImageDraw.Draw(img)
                    draw_bg(draw)
                    y = margin_y
                    current_x = margin_x

                draw.text((current_x + (token_width - w_num)/2, y - 25), num, font=font_main, fill=(0, 0, 100))
                draw.line([(current_x + 5, y + 15), (current_x + token_width - 5, y + 15)], fill=(0, 0, 100), width=3)
                draw.text((current_x + (token_width - w_den)/2, y + 20), den, font=font_main, fill=(0, 0, 100))
                
                current_x += token_width + 15
                continue

            word_str = token
            is_underline = False
            if token.startswith('_') and token.endswith('_') and len(token) > 1:
                word_str = token[1:-1]
                is_underline = True

            start_x = current_x
            
            for char in word_str:
                font = font_math if char in "△∠∥°²³" else font_main
                bbox = draw.textbbox((0, 0), char, font=font)
                w = bbox[2] - bbox[0]

                if current_x + w > width - 50:
                    y += line_height
                    current_x = margin_x
                    start_x = current_x
                
                if y > height - 100:
                    finish_page()
                    img = Image.new('RGB', (width, height), color=(255, 255, 255))
                    draw = ImageDraw.Draw(img)
                    draw_bg(draw)
                    y = margin_y
                    current_x = margin_x
                    start_x = current_x

                draw.text((current_x, y), char, font=font, fill=(0, 0, 100))
                current_x += w
            
            if is_underline and current_x > start_x:
                draw.line([(start_x, y + 40), (current_x, y + 40)], fill=(0, 0, 100), width=2)

            current_x += 5

        y += line_height

    finish_page()
    return pages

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

        # ИСПРАВЛЕНИЕ 1: БЕЗОПАСНОЕ ДОБАВЛЕНИЕ ПАКЕТОВ (БЕЗ УДАЛЕНИЯ)
        for package_id, package in DEFAULT_PACKAGES.items():
            conn.execute(
                "INSERT OR IGNORE INTO shop_packages (package_id, title, amount, stars) VALUES (?, ?, ?, ?)",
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
    today = datetime.now(MSK).date().isoformat()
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

# ИСПРАВЛЕНИЕ 2: ФИКС ПОДПИСОК И PRO-РЕЖИМА
def consume_request(user_id: int, cost: int = 1, require_paid: bool = False):
    today = datetime.now(MSK).date().isoformat()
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

        # 1. Проверка require_paid (PRO) должна быть ВЫШЕ проверки подписки!
        if require_paid:
            if bonus < cost:
                return False, "Этот уровень доступен только с купленными решениями (нужно хотя бы 1 на балансе)."
            conn.execute("UPDATE users SET bonus_requests=bonus_requests-? WHERE user_id=?", (cost, user_id))
            conn.execute("INSERT INTO balance_ledger (user_id, amount, reason) VALUES (?, ?, ?)", (user_id, -cost, "Использовано PRO-решений"))
            return True, "OK"

        # 2. Проверка подписки
        if sub_expires_at and datetime.now(MSK) < datetime.fromisoformat(sub_expires_at):
            if sub_type == "sub_1m_15":
                row_daily = conn.execute(
                    "SELECT request_count FROM daily_usage WHERE user_id=? AND usage_date=?",
                    (user_id, today),
                ).fetchone()
                used = row_daily[0] if row_daily else 0
                if used + cost > 15:
                    return False, "Дневной лимит по подписке (15 решений) исчерпан."
                
                # ВАЖНО: Инкрементируем счетчик использований для подписки!
                conn.execute("""
                    INSERT INTO daily_usage (user_id, usage_date, request_count)
                    VALUES (?, ?, ?)
                    ON CONFLICT(user_id, usage_date) DO UPDATE SET request_count=request_count+?
                """, (user_id, today, cost, cost))
            return True, "OK (подписка)"

        # 3. Списание купленных решений
        if bonus >= cost:
            conn.execute("UPDATE users SET bonus_requests=bonus_requests-? WHERE user_id=?", (cost, user_id))
            conn.execute("INSERT INTO balance_ledger (user_id, amount, reason) VALUES (?, ?, ?)", (user_id, -cost, f"Использовано {cost} доп. решений"))
            return True, f"использовано {cost} доп. решений"

        # 4. Бесплатные решения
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
                if datetime.now(MSK) > exp_date:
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

def get_package_any(package_id: str):
    with db_connect() as conn:
        row = conn.execute(
            "SELECT title, amount, stars FROM shop_packages WHERE package_id=?",
            (package_id,),
        ).fetchone()
    return {"title": row[0], "amount": int(row[1]), "stars": int(row[2])} if row else None

def get_all_user_ids():
    with db_connect() as conn:
        return [row[0] for row in conn.execute("SELECT user_id FROM users").fetchall()]

def get_admin_stats_text():
    with db_connect() as conn:
        users_count = conn.execute("SELECT COUNT(*) FROM users").fetchone()[0]
        today = datetime.now(MSK).date().isoformat()
        active_today = conn.execute("SELECT COUNT(DISTINCT user_id) FROM daily_usage WHERE usage_date=?", (today,)).fetchone()[0]
        payments_count = conn.execute("SELECT COUNT(*) FROM star_payments").fetchone()[0]
        stars_total = conn.execute("SELECT COALESCE(SUM(stars),0) FROM star_payments").fetchone()[0]
        requests_sold = conn.execute("SELECT COALESCE(SUM(requests),0) FROM star_payments").fetchone()[0]
        subs_count = conn.execute("SELECT COUNT(*) FROM users WHERE sub_expires_at > ?", (datetime.now(MSK).isoformat(),)).fetchone()[0]
        
    return (
        f"Текущая статистика бота:\n"
        f"- Всего пользователей: {users_count}\n"
        f"- Активных сегодня: {active_today}\n"
        f"- Активных подписок: {subs_count}\n"
        f"- Всего покупок: {payments_count}\n"
        f"- Получено Stars: {stars_total} ⭐\n"
        f"- Продано PRO-решений: {requests_sold}\n"
        f"Сегодняшняя дата (МСК): {datetime.now(MSK).strftime('%d.%m.%Y %H:%M')}"
    )

async def do_broadcast(context: ContextTypes.DEFAULT_TYPE, text: str):
    user_ids = get_all_user_ids()
    success = 0
    blocked = 0
    
    for uid in user_ids:
        try:
            await context.bot.send_message(chat_id=uid, text=text, parse_mode="HTML")
            success += 1
        except Forbidden:
            blocked += 1
        except Exception as e:
            logger.warning(f"Ошибка рассылки для {uid}: {e}")
        await asyncio.sleep(0.05)
        
    return success, blocked

async def daily_morning_broadcast(context: ContextTypes.DEFAULT_TYPE):
    messages = [
        "☀️ <b>Доброе утро!</b>\n\nНе забудь, сегодня может быть контрольная или самостоятельная. На всякий случай лучше приобрети пакет решений, чтобы бот всегда был под рукой! 🛒 /shop",
        "📚 <b>Утро доброе!</b>\n\nГотов к новому учебному дню? Если накопилась домашка, просто скинь фото боту, и он всё решит за пару секунд. 🚀",
        "⚡️ <b>Всем привет!</b>\n\nНапоминаю: у тебя есть бесплатные решения на сегодня. Если они закончатся — загляни в магазин, там есть выгодные пакеты! ⭐ /shop",
        "🎓 <b>Продуктивного дня!</b>\n\nЕсли учитель задал что-то сложное — не переживай. Отправь задание мне, и я оформлю его как твоя личная работа. 😉"
    ]
    msg = random.choice(messages)
    success, blocked = await do_broadcast(context, msg)
    logger.info(f"Утренняя рассылка завершена. Успешно: {success}, Заблокировали: {blocked}")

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
                    temperature=0.85 if is_pro else 0.95,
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

# -------------------- HUMANITIES SENTENCE-COUNT CHECK --------------------

_SENTENCE_COUNT_PATTERNS = [
    r'(\d+)\s+(?:сложных\s+|простых\s+|распространённых\s+|распространенных\s+|полных\s+|кратких\s+)?предложени[йяе]',
    r'состав[ьите]{1,3}\s+(\d+)\s+предложени',
    r'напиши[те]{0,2}\s+(\d+)\s+предложени',
    r'придума[йть]{0,2}\s+(\d+)\s+предложени',
]

def extract_expected_sentence_count(task_text: str) -> Optional[int]:
    if not task_text:
        return None
    lowered = task_text.lower()
    for pattern in _SENTENCE_COUNT_PATTERNS:
        match = re.search(pattern, lowered)
        if match:
            try:
                value = int(match.group(1))
                if 1 <= value <= 200:
                    return value
            except (ValueError, IndexError):
                continue
    return None

def count_numbered_sentences(text: str) -> int:
    if not text:
        return 0
    return sum(1 for line in text.splitlines() if re.match(r'^\s*\d+[\.\)]\s*\S', line))

# -------------------- UI: PROFILE / SHOP / WORKS --------------------

def main_menu_keyboard(user_id: Optional[int] = None):
    keyboard = [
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
    ]
    if ADMIN_ID is not None and user_id is not None and user_id == ADMIN_ID:
        keyboard.append([InlineKeyboardButton("👑 Админ-панель", callback_data="admin_back")])
    return InlineKeyboardMarkup(keyboard)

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
    if sub_exp and datetime.now(MSK) < datetime.fromisoformat(sub_exp):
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
        "• Листочек с решением = 2 шт. (за одно фото)\n\n"
        "Дополнительные решения не сгорают по окончании дня."
    )

async def show_profile(message, user_id: int, first_name: str):
    user = get_user(user_id)
    if not user or user[4]:
        await message.reply_text("Сначала настрой профиль командой /start.")
        return
    region, school, class_name, bonus, _, sub_exp, sub_type = user

    sub_info = "Нет"
    if sub_exp and datetime.now(MSK) < datetime.fromisoformat(sub_exp):
        sub_info = DEFAULT_PACKAGES.get(sub_type, {}).get("title", "Подписка")

    await message.reply_text(
        "👤 Твой профиль\n\n"
        f"Никнейм: {first_name}\n"
        f"Город: {region or 'не указан'}\n"
        f"Школа: {school or 'не указана'}\n"
        f"Класс: {class_name or 'не указан'}\n"
        f"Подписка: {sub_info}\n"
        f"Дополнительные решения: {bonus}\n"
        f"Бесплатный лимит: {FREE_DAILY_LIMIT} в день",
        reply_markup=profile_keyboard(),
    )

async def show_works_menu(message, user_id: int):
    works = get_user_works(user_id)
    if not works:
        await message.reply_text(
            "📂 У тебя пока нет сохранённых работ.\n\n"
            "Загрузи фото своих старых контрольных или классных работ, и я подстроюсь под твой стиль оформления, чтобы учитель ничего не заподозрил!",
            reply_markup=works_keyboard()
        )
        return

    text = "📂 Твои сохранённые работы:\n\n"
    for w in works:
        text += f"• {w[1]} ({w[2]})\n"

    text += "\nКогда ты просишь решить задание, я смотрю на эти работы и пишу в таком же стиле."

    keyboard = []
    for w in works:
        keyboard.append([InlineKeyboardButton(f"❌ Удалить {w[1]} ({w[2]})", callback_data=f"work_del:{w[0]}")])
    keyboard.append([InlineKeyboardButton("➕ Добавить работу", callback_data="work_add_start")])
    keyboard.append([InlineKeyboardButton("⬅️ В профиль", callback_data="menu_profile")])

    await message.reply_text(text, reply_markup=InlineKeyboardMarkup(keyboard))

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
    first_name = update.effective_user.first_name or "друг"
    user = get_user(user_id)
    if user and not user[4]:
        await update.effective_message.reply_text(
            f"Привет, {first_name}! Твой профиль уже сохранён. Выбирай действие в меню.",
            reply_markup=main_menu_keyboard(user_id),
        )
        return
    if not user:
        ensure_user(user_id)
    begin_registration(user_id)
    context.user_data.clear()
    await update.effective_message.reply_text(
        f"Привет, {first_name}! Давай настроим профиль.\nНапиши свой город (например, Москва):"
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
    await show_profile(update.effective_message, update.effective_user.id, update.effective_user.first_name or "друг")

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

async def works_command(update: Update, context: ContextTypes.DEFAULT_TYPE):
    user = get_user(update.effective_user.id)
    if not user or user[4]:
        await update.effective_message.reply_text("Сначала закончи регистрацию через /start.")
        return
    await show_works_menu(update.effective_message, update.effective_user.id)

async def cancel_command(update: Update, context: ContextTypes.DEFAULT_TYPE):
    context.user_data.clear()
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
        [InlineKeyboardButton("🎟 Управление промокодами", callback_data="admin_promos")],
        [InlineKeyboardButton("➕ Начислить баланс пользователю", callback_data="admin_credit")],
        [InlineKeyboardButton("📢 Сделать рассылку", callback_data="admin_broadcast_start")],
        [InlineKeyboardButton("🤖 ИИ-Аналитик (Спросить бота)", callback_data="admin_ai_chat")],
        [InlineKeyboardButton("📊 Статистика", callback_data="admin_stats")],
        [InlineKeyboardButton("⬅️ Главное меню", callback_data="menu_home")],
    ])
    await update.effective_message.reply_text(
        "👑 Панель администратора\n\n"
        f"Пользователей: {users_count}\n"
        f"Оплаченных покупок: {payment_count}\n"
        f"Получено Stars: {stars_total} ⭐\n\n"
        "Выбери действие:",
        reply_markup=keyboard,
    )

async def show_admin_promos(message):
    with db_connect() as conn:
        rows = conn.execute("SELECT code, uses_left, bonus_amount, expires_at FROM promos ORDER BY code").fetchall()

    lines = ["🎟 Управление промокодами\n"]
    keyboard_rows = []

    for row in rows:
        code, uses_left, bonus, expires = row
        exp_text = "бессрочно"
        if expires:
            try:
                exp_text = datetime.fromisoformat(expires).strftime("%d.%m.%Y %H:%M")
            except:
                exp_text = "ошибка даты"

        lines.append(f"Код: {code} | Осталось: {uses_left} | Бонус: {bonus} решений | До: {exp_text}")
        keyboard_rows.append([InlineKeyboardButton(f"❌ Удалить {code}", callback_data=f"admin_promo_del:{code}")])

    if not rows:
        lines.append("Промокодов пока нет.")

    keyboard_rows.insert(0, [InlineKeyboardButton("➕ Создать промокод", callback_data="admin_promo_add")])
    keyboard_rows.append([InlineKeyboardButton("⬅️ В админ-панель", callback_data="admin_back")])

    await message.reply_text("\n".join(lines), reply_markup=InlineKeyboardMarkup(keyboard_rows))

async def show_admin_packages(message):
    with db_connect() as conn:
        rows = conn.execute(
            "SELECT package_id, title, amount, stars, active FROM shop_packages ORDER BY created_at"
        ).fetchall()
    lines = ["🛍 Товары магазина", ""]
    keyboard_rows = []
    for package_id, title, amount, stars, active in rows:
        status = "🟢" if active else "🔴 выключен"
        lines.append(f"{status} {title}: {amount} решений за {stars} ⭐")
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
        validated_city = validate_city(value)
        if validated_city:
            update_registration(user_id, "region", validated_city, "school")
            if validated_city.lower() != value.lower():
                await update.effective_message.reply_text(f"Исправил написание на «{validated_city}». Теперь напиши номер своей школы:")
            else:
                await update.effective_message.reply_text("Теперь напиши номер своей школы:")
        else:
            await update.effective_message.reply_text(
                "Город не распознан. Пожалуйста, введи правильное название города России (например, Иваново, Москва, Пенза):"
            )
            return

    elif step == "school":
        update_registration(user_id, "school", value, "class_name")
        await update.effective_message.reply_text("И последнее: напиши свой класс (строго от 1 до 11, с буквой А, Б, В, Г или Д. Например: 7А):")

    elif step == "class_name":
        validated_class = validate_class(value)
        if not validated_class:
            await update.effective_message.reply_text("Неверный формат класса. Введи строго от 1 до 11 с буквой А, Б, В, Г или Д (например, 8Б):")
            return

        update_registration(user_id, "class_name", validated_class, "")
        finish_registration(user_id)
        first_name = update.effective_user.first_name or "друг"

        keyboard = InlineKeyboardMarkup([
            [InlineKeyboardButton("📂 Да, добавлю работы", callback_data="work_add_start")],
            [InlineKeyboardButton("Позже (в профиле)", callback_data="menu_home")]
        ])
        await update.effective_message.reply_text(
            f"Готово, {first_name}! Профиль сохранён.\n\n"
            "💡 Совет: если ты загрузишь фото своих старых контрольных или классных работ, "
            "я смогу подстроиться под твой стиль оформления, чтобы учитель ничего не заподозрил. Сделать это сейчас?",
            reply_markup=keyboard
        )

async def handle_text_task(update: Update, context: ContextTypes.DEFAULT_TYPE):
    user_id = update.effective_user.id
    first_name = update.effective_user.first_name or "друг"
    text = (update.effective_message.text or "").strip()
    if not text:
        return

    # --- АДМИН РАССЫЛКА ---
    if context.user_data.get("admin_broadcast_step") == "text" and is_admin(user_id):
        context.user_data.pop("admin_broadcast_step", None)
        status_msg = await update.effective_message.reply_text("⏳ Начинаю рассылку...")
        success, blocked = await do_broadcast(context, text)
        await status_msg.edit_text(f"✅ Рассылка завершена!\nДоставлено: {success}\nЗаблокировали бота: {blocked}")
        return

    # --- АДМИН ИИ-АНАЛИТИК ---
    if context.user_data.get("admin_ai_mode") and is_admin(user_id):
        status_msg = await update.effective_message.reply_text("🤔 Анализирую данные...")
        stats = get_admin_stats_text()
        
        system_instruction = (
            "Ты — ИИ-аналитик Telegram-бота. Отвечай кратко, по делу, как профессиональный разработчик. "
            "Используй предоставленную статистику для ответа на вопрос админа. "
            "Если данных не хватает, скажи об этом. Не выдумывай цифры."
        )
        
        try:
            answer = await generate_content(
                f"{stats}\n\nВопрос администратора: {text}",
                system_instruction
            )
            await status_msg.edit_text(f"🤖 <b>Ответ ИИ:</b>\n\n{answer}", parse_mode="HTML")
        except Exception as e:
            await status_msg.edit_text(f"Ошибка ИИ: {friendly_ai_error(e)}")
        return

    # --- СОЗДАНИЕ ПРОМОКОДА (АДМИН) ---
    promo_step = context.user_data.get("admin_promo_step")
    if promo_step and is_admin(user_id):
        if promo_step == "code":
            code = text.strip().upper()
            if not code or len(code) > 20:
                await update.effective_message.reply_text("Код должен быть от 1 до 20 символов. Введи код (например, GIFT100):")
                return
            context.user_data["new_promo_code"] = code
            context.user_data["admin_promo_step"] = "bonus"
            await update.effective_message.reply_text("Сколько дополнительных решений будет давать этот промокод? Введи число:")
            return
        elif promo_step == "bonus":
            try:
                bonus = int(text)
                if bonus < 1:
                    raise ValueError
            except ValueError:
                await update.effective_message.reply_text("Введи целое число больше 0:")
                return
            context.user_data["new_promo_bonus"] = bonus
            context.user_data["admin_promo_step"] = "uses"
            await update.effective_message.reply_text("Сколько человек могут использовать этот промокод? Введи число (например, 100):")
            return
        elif promo_step == "uses":
            try:
                uses = int(text)
                if uses < 1:
                    raise ValueError
            except ValueError:
                await update.effective_message.reply_text("Введи целое число больше 0:")
                return
            context.user_data["new_promo_uses"] = uses
            context.user_data["admin_promo_step"] = "time"
            await update.effective_message.reply_text(
                "Сколько времени будет действовать промокод?\n"
                "Введи: 1h (1 час), 24h (1 день), 7d (7 дней) или inf (бессрочно):"
            )
            return
        elif promo_step == "time":
            expires_at = parse_duration(text)
            if expires_at == "error":
                await update.effective_message.reply_text("Неверный формат. Введи, например: 1h, 24h, 7d или inf:")
                return

            code = context.user_data.pop("new_promo_code")
            bonus = context.user_data.pop("new_promo_bonus")
            uses = context.user_data.pop("new_promo_uses")
            context.user_data.pop("admin_promo_step", None)

            with db_connect() as conn:
                conn.execute("""
                    INSERT INTO promos (code, uses_left, bonus_amount, expires_at)
                    VALUES (?, ?, ?, ?)
                    ON CONFLICT(code) DO UPDATE SET
                        uses_left=excluded.uses_left,
                        bonus_amount=excluded.bonus_amount,
                        expires_at=excluded.expires_at
                """, (code, uses, bonus, expires_at))

            await update.effective_message.reply_text(f"✅ Промокод {code} успешно создан/обновлён!")
            await show_admin_promos(update.effective_message)
            return

    # --- ДОБАВЛЕНИЕ РАБОТЫ (ТЕКСТОВЫЕ ШАГИ) ---
    work_step = context.user_data.get("work_step")
    if work_step:
        if work_step == "subject":
            subject = text
            count = get_work_count(user_id, subject)
            if count >= 3:
                await update.effective_message.reply_text(
                    f"❌ У тебя уже есть 3 работы по предмету «{subject}». Больше добавлять нельзя.\n"
                    "Если хочешь заменить старую, удали её через «Мои работы»."
                )
                context.user_data.pop("work_step")
                return

            context.user_data["work_subject"] = subject
            context.user_data["work_step"] = "type"
            keyboard = InlineKeyboardMarkup([
                [InlineKeyboardButton("Контрольная", callback_data="wtype_Контрольная")],
                [InlineKeyboardButton("Классная", callback_data="wtype_Классная")],
                [InlineKeyboardButton("Домашняя", callback_data="wtype_Домашняя")],
                [InlineKeyboardButton("Другое", callback_data="wtype_Другое")],
            ])
            await update.effective_message.reply_text("Выбери тип работы:", reply_markup=keyboard)
            return
        elif work_step == "photo":
            await update.effective_message.reply_text("Пожалуйста, отправь именно ФОТОГРАФИЮ работы, а не текст.")
            return

    # --- ХЕЛПЕР (ПОДДЕРЖКА) ---
    if context.user_data.get("awaiting_support"):
        context.user_data["awaiting_support"] = False
        if ADMIN_ID is not None:
            try:
                await context.bot.send_message(
                    chat_id=ADMIN_ID,
                    text=(
                        "🆘 Обращение в Хелпер\n"
                        f"Пользователь: {update.effective_user.full_name} (@{update.effective_user.username})\n"
                        f"Telegram ID: {user_id}\n\n"
                        f"Сообщение: {text}"
                    ),
                )
                await update.effective_message.reply_text(
                    "Обращение отправлено создателю бота. Он ответит тебе в Telegram в ближайшее время."
                )
            except Exception:
                logger.exception("Could not forward support request")
                await update.effective_message.reply_text(
                    "Не удалось передать обращение. Попробуй позже."
                )
        else:
            await update.effective_message.reply_text(
                "Поддержка временно недоступна: ADMIN_ID не настроен."
            )
        return

    package_step = context.user_data.get("admin_package_step")
    if package_step and is_admin(user_id):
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
            package_id = "p_" + uuid.uuid4().hex[:16]
            title = context.user_data.pop("new_package_title")
            amount = context.user_data.pop("new_package_amount")
            with db_connect() as conn:
                conn.execute(
                    "INSERT INTO shop_packages (package_id, title, amount, stars) VALUES (?, ?, ?, ?)",
                    (package_id, title, amount, stars),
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
        await update.effective_message.reply_text(f"Привет, {first_name}! Начнём регистрацию. Напиши свой город:")
        return

    editing = context.user_data.get("editing_profile")
    if editing:
        if editing == "region":
            validated_city = validate_city(text)
            if validated_city:
                update_registration(user_id, "region", validated_city, user[4])
                await update.effective_message.reply_text(f"Город изменён на «{validated_city}».")
            else:
                await update.effective_message.reply_text("Город не распознан. Попробуй ещё раз (например, Иваново, Москва):")
                return
        elif editing == "class_name":
            validated_class = validate_class(text)
            if validated_class:
                update_registration(user_id, "class_name", validated_class, user[4])
                await update.effective_message.reply_text(f"Класс изменён на «{validated_class}».")
            else:
                await update.effective_message.reply_text("Неверный формат. Введи строго от 1 до 11 с буквой (например, 8Б):")
                return

        context.user_data.pop("editing_profile")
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
    
    # -------------------- PHOTO HANDLERS (OCR & WORKS) --------------------

async def handle_photo(update: Update, context: ContextTypes.DEFAULT_TYPE):
    user_id = update.effective_user.id

    work_step = context.user_data.get("work_step")
    if work_step == "photo":
        photo = update.effective_message.photo[-1]
        subject = context.user_data.get("work_subject")
        work_type = context.user_data.get("work_type")

        add_user_work(user_id, subject, work_type, photo.file_id)

        context.user_data.pop("work_step", None)
        context.user_data.pop("work_subject", None)
        context.user_data.pop("work_type", None)

        await update.effective_message.reply_text(
            f"✅ Работа по предмету «{subject}» ({work_type}) сохранена!\n"
            "Теперь я буду учитывать её стиль при решении новых заданий.",
            reply_markup=works_keyboard()
        )
        return

    user = get_user(user_id)
    if not user or user[4]:
        await update.effective_message.reply_text("Сначала настрой профиль командой /start.")
        return
    status = await update.effective_message.reply_text("Смотрю на фото и распознаю текст... 👀")
    try:
        photo = update.effective_message.photo[-1]
        telegram_file = await photo.get_file()
        file_bytes = bytes(await telegram_file.download_as_bytearray())
        prompt = (
            "Распознай текст задания на изображении. Оформи всё обычным текстом, как в тетради. "
            "ЗАПРЕЩЕНО использовать LaTeX (никаких \\triangle, \\frac, \\angle, \\circ, $). "
            "Используй символы: △ для треугольника, ∠ для угла, ∥ для параллельности, ° для градусов. "
            "Дроби пиши строго в формате [12/6]. "
            "Если на фото тест с вариантами ответов (1, 2, 3, 4 или А, Б, В, Г, Д), обязательно распознай и включи ВСЕ варианты ответов в текст. "
            "Если есть таблица, оформи её текстом. Выведи только распознанный текст, не решай задание. "
            "Если на фото несколько заданий, распознай их ВСЕ по порядку."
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

    if package_id.startswith("sub_"):
        payload = f"sub:{package_id}"
    else:
        payload = f"gdz:{package_id}"

    await context.bot.send_invoice(
        chat_id=query.from_user.id,
        title=package["title"],
        description=f"Оплата тарифа: {package['title']}.",
        payload=payload,
        provider_token="",
        currency="XTR",
        prices=[LabeledPrice(label=package["title"], amount=package["stars"])],
    )

async def precheckout_callback(update: Update, context: ContextTypes.DEFAULT_TYPE):
    query = update.pre_checkout_query
    payload = query.invoice_payload or ""

    if payload.startswith("gdz:"):
        package_id = payload.removeprefix("gdz:")
    elif payload.startswith("sub:"):
        package_id = payload.removeprefix("sub:")
    else:
        await query.answer(ok=False, error_message="Неизвестный тип платежа.")
        return

    package = get_package_any(package_id)
    if not package or query.currency != "XTR" or query.total_amount != package["stars"]:
        await query.answer(ok=False, error_message="Не удалось проверить заказ. Открой магазин и попробуй снова.")
        return
    await query.answer(ok=True)

async def successful_payment(update: Update, context: ContextTypes.DEFAULT_TYPE):
    payment = update.effective_message.successful_payment
    user_id = update.effective_user.id
    payload = payment.invoice_payload or ""

    if payload.startswith("gdz:"):
        package_id = payload.removeprefix("gdz:")
    elif payload.startswith("sub:"):
        package_id = payload.removeprefix("sub:")
    else:
        return

    package = get_package_any(package_id)

    if not package or payment.currency != "XTR" or payment.total_amount != package["stars"]:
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
            (user_id, package_id, payment.total_amount, package["amount"], charge_id, payment.provider_payment_charge_id),
        )
        inserted = cur.rowcount == 1
        if inserted:
            if package_id.startswith("sub_"):
                days = 30
                if package_id == "sub_3m_unl": days = 90
                elif package_id == "sub_6m_unl": days = 180

                expires_at = (datetime.now(MSK) + timedelta(days=days)).isoformat()
                conn.execute(
                    "UPDATE users SET sub_expires_at=?, sub_type=? WHERE user_id=?",
                    (expires_at, package_id, user_id)
                )
            else:
                conn.execute("UPDATE users SET bonus_requests=bonus_requests+? WHERE user_id=?", (package["amount"], user_id))
                conn.execute(
                    """INSERT INTO balance_ledger
                       (user_id, amount, reason, reference)
                       VALUES (?, ?, ?, ?)""",
                    (user_id, package["amount"], f"Покупка за {payment.total_amount} Telegram Stars", f"payment:{charge_id}"),
                )

    if inserted:
        if package_id.startswith("sub_"):
            await update.effective_message.reply_text(
                f"⭐ Подписка успешно оформлена!\n"
                f"Тариф: {package['title']}\n"
                f"Приятного пользования!",
                reply_markup=main_menu_keyboard(user_id),
            )
        else:
            await update.effective_message.reply_text(
                f"⭐ Оплата прошла успешно!\n"
                f"На баланс начислено {package['amount']} дополнительных решений.\n"
                f"Текущий дополнительный баланс: {get_balance(user_id)}.",
                reply_markup=main_menu_keyboard(user_id),
            )
    else:
        await update.effective_message.reply_text("Этот платёж уже был обработан. Повторного начисления не произошло.")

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
        "4. Бесплатный дневной лимит составляет 2 решения.\n"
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
    first_name = query.from_user.first_name or "друг"

    if data == "menu_home":
        await query.message.reply_text("Главное меню:", reply_markup=main_menu_keyboard(user_id))
        return
    if data == "menu_profile":
        await show_profile(query.message, user_id, first_name)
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
        await terms_command(update, context)
        return
    if data == "terms_accept":
        accept_terms(user_id)
        await query.message.reply_text("Спасибо! Условия приняты. Теперь можно выбрать пакет.")
        await show_shop(query.message, user_id)
        return
    if data == "menu_promo":
        context.user_data["awaiting_promo"] = True
        await query.message.reply_text("Введи промокод одним сообщением. Для отмены — /cancel.")
        return

    if data == "menu_about":
        about_text = (
            "🎓 <b>О проекте GDZ-Помощник</b>\n\n"
            "Мы создали этого бота, чтобы школьники тратили меньше времени на рутину и больше — на отдых. "
            "Бот решает задания по фото и тексту, подстраивается под твой стиль оформления и помогает понять тему.\n\n"
            "❓ <b>Частые вопросы (FAQ):</b>\n\n"
            "<b>1. Учитель узнает, что я списал?</b>\n"
            "Нет. Бот использует твои загруженные работы (раздел «Мои работы») и режимы «Слабый/Средний/Сильный», чтобы ответ выглядел как твоя личная работа.\n\n"
            "<b>2. Почему есть платные решения?</b>\n"
            "Бесплатных решений (2 в день) хватает для ознакомления. Пакеты помогают оплачивать работу серверов и нейросетей, чтобы бот работал 24/7 без сбоев.\n\n"
            "<b>3. Как добавить свой стиль оформления?</b>\n"
            "Зайди в Профиль → Мои работы. Загрузи до 3 фото своих старых контрольных по предмету. Бот будет писать решения точно так же, как ты в тетради.\n\n"
            "<b>4. Как получить решение на листочке?</b>\n"
            "После получения текстового ответа нажми кнопку «🖼 На листок: Клетка» (для математики) или «Линейка» (для русского/литературы). Стоимость — 2 лимита за одно фото.\n\n"
            "<b>5. Что делать, если бот ошибся?</b>\n"
            "Нажми кнопку «🤔 Почему такой ответ?». Бот покажет, где ошибся (если имитировал слабого ученика), и объяснит правильное решение.\n\n"
            "<b>6. Как открыть Высокий (Сильный) уровень?</b>\n"
            "Сильный уровень (идеальное решение как у отличника) стоит 2 решения и доступен <b>только</b> тем, у кого есть купленные решения на балансе. На бесплатном тарифе он заблокирован.\n\n"
            "<b>7. Если я удалю бота, мои данные пропадут?</b>\n"
            "Нет. Твой профиль, класс и загруженные работы сохраняются в нашей базе навсегда. При повторном входе бот сразу узнает тебя.\n\n"
            "<b>8. Как купить решения?</b>\n"
            "Нажми «🛒 Магазин» в главном меню. Оплата проходит безопасно через Telegram Stars."
        )
        await query.message.reply_text(about_text, parse_mode='HTML')
        return

    if data == "menu_help_support":
        context.user_data["awaiting_support"] = True
        await query.message.reply_text(
            "🆘 <b>Хелпер (Поддержка)</b>\n\n"
            "Опиши свою проблему или вопрос одним сообщением. Я передам его создателю бота, и он ответит тебе в Telegram.\n"
            "Для отмены напиши /cancel.",
            parse_mode='HTML'
        )
        return

    if data == "menu_help":
        await query.message.reply_text("Отправь текст или фото задания. Выбери формат решения. В профиле доступны баланс, бесплатный лимит и магазин.")
        return
    if data == "menu_solve":
        await query.message.reply_text("Отправь фотографию или текст задания.")
        return

    if data == "menu_works":
        await show_works_menu(query.message, user_id)
        return

    if data == "work_add_start":
        context.user_data["work_step"] = "subject"
        await query.message.reply_text("Напиши название предмета (например, Алгебра, Русский язык):")
        return

    if data.startswith("wtype_"):
        work_type = data.split("_", 1)[1]
        context.user_data["work_type"] = work_type
        context.user_data["work_step"] = "photo"
        await query.message.reply_text("Отлично! Теперь отправь фотографию этой работы:")
        return

    if data.startswith("work_del:"):
        work_id = int(data.split(":", 1)[1])
        delete_user_work(work_id, user_id)
        await query.message.reply_text("Работа удалена.")
        await show_works_menu(query.message, user_id)
        return

    if data == "edit_city":
        context.user_data["editing_profile"] = "region"
        await query.message.reply_text("Напиши свой новый город (например, Москва):")
        return
    if data == "edit_class":
        context.user_data["editing_profile"] = "class_name"
        await query.message.reply_text("Напиши свой новый класс (например, 7А):")
        return

    if data.startswith("buy:"):
        package_id = data.split(":", 1)[1]
        await send_package_invoice(query, context, package_id)
        return

    if data == "admin_back":
        if not is_admin(user_id):
            await query.message.reply_text("⛔ Нет доступа.")
            return
        await admin_panel(update, context)
        return

    if data == "admin_promos":
        if not is_admin(user_id):
            await query.message.reply_text("⛔ Нет доступа.")
            return
        await show_admin_promos(query.message)
        return

    if data == "admin_promo_add":
        if not is_admin(user_id):
            await query.message.reply_text("⛔ Нет доступа.")
            return
        context.user_data["admin_promo_step"] = "code"
        await query.message.reply_text("Создание промокода.\n\nШаг 1 из 4: введи название кода (например, GIFT100).\nДля отмены — /cancel.")
        return

    if data.startswith("admin_promo_del:"):
        if not is_admin(user_id):
            await query.message.reply_text("⛔ Нет доступа.")
            return
        code = data.split(":", 1)[1]
        with db_connect() as conn:
            conn.execute("DELETE FROM promos WHERE code=?", (code,))
        await query.message.reply_text(f"Промокод {code} удалён.")
        await show_admin_promos(query.message)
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
        await query.message.reply_text("Создание товара.\n\nШаг 1 из 3: введи название товара (например, «Пакет 50 решений»).\nДля отмены — /cancel.")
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
        await query.message.reply_text("Введи Telegram ID пользователя, которому нужно начислить решения.\nПользователь должен хотя бы один раз запустить бота. Для отмены — /cancel.")
        return

    if data == "admin_broadcast_start":
        if not is_admin(user_id):
            return
        context.user_data["admin_broadcast_step"] = "text"
        await query.message.reply_text("📢 Введи текст рассылки для всех пользователей. Можно использовать HTML (например, <b>жирный</b>).\nДля отмены — /cancel.")
        return

    if data == "admin_ai_chat":
        if not is_admin(user_id):
            return
        context.user_data["admin_ai_mode"] = True
        await query.message.reply_text("🤖 Режим ИИ-Аналитика включён.\nЗадай мне любой вопрос по боту (например: 'Сколько заработали за неделю?', 'Сколько у нас подписчиков?').\nДля выхода — /cancel.")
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
            f"📊 Статистика\n\nПользователей: {users_count}\nПокупок: {payments_count}\nПолучено Stars: {stars_total} ⭐\nПродано решений: {requests_sold}"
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
            "style_weak":   ("На тройку (слабый ученик)", "слабый (на тройку)"),
            "style_medium": ("На четвёрку (средний ученик)", "средний хорошист (на четвёрку)"),
            "style_strong": ("На пятёрку (отличник PRO)", "сильный отличник (на пятёрку)"),
        }
        entry = styles.get(data)
        if not entry:
            return
        level, level_name = entry

        if data == "style_strong":
            allowed, reason = consume_request(user_id, cost=2, require_paid=True)
            if not allowed:
                await query.message.reply_text(
                    f"🔒 {reason}",
                    reply_markup=InlineKeyboardMarkup([
                        [InlineKeyboardButton("🛒 Купить решения", callback_data="shop_open")],
                        [InlineKeyboardButton("⬅️ Назад", callback_data="menu_home")]
                    ])
                )
                return
        else:
            allowed, reason = consume_request(user_id, cost=1, require_paid=False)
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

        # Уникальность: одинаковые задания у разных юзеров → разные ответы
        unique_seed = (user_id * 9973 + datetime.now(MSK).toordinal()) % 100000
        uniqueness_instruction = (
            f"\n\n🎲 УНИКАЛЬНОСТЬ ОТВЕТА (КРИТИЧНО):\n"
            f"Твой персональный seed для вариативности: {unique_seed}.\n"
            f"Если одноклассник отправит ТОЧНО ТАКОЕ ЖЕ задание — твой ответ должен выглядеть иначе. "
            f"Используй seed, чтобы выбрать:\n"
            f"  • другие синонимы и формулировки (например: 'найти'/'вычислить'/'определить');\n"
            f"  • другой порядок шагов (где это возможно);\n"
            f"  • другие вводные слова ('Итак', 'Значит', 'Следовательно', 'Получаем');\n"
            f"  • для сочинений/эссе — другой стиль изложения, другие примеры, другие аргументы;\n"
            f"  • для задач — другие буквенные обозначения (если не заданы в условии: a/b/c → x/y/z или m/n/k);\n"
            f"  • для тестов — ответ обязан быть ПРАВИЛЬНЫМ, но краткое обоснование можно сформулировать по-разному.\n"
            f"НИКОГДА не копируй шаблонные решения — каждый раз пиши по-новому, но так, чтобы это было ПРАВИЛЬНО для выбранного уровня.\n"
        )

        system_instruction = (
            "Ты — школьник, выполняющий домашнее задание. Твоя задача — написать решение так, "
            "чтобы одноклассники и учитель не догадались, что его писал ИИ.\n"
            f"УРОВЕНЬ ТВОИХ ЗНАНИЙ: {level_name} ученик.\n"
            f"{class_info}\n"
            "ВНИМАНИЕ: На фото может быть НЕСКОЛЬКО заданий (например, 3-5). Ты ОБЯЗАН решить ВСЕ задания с фото по порядку. "
            "Каждое задание начинай с его номера, как в оригинале (например, '1.', '2.', '3.'). Если задание большое — разбей на пункты 'а)', 'б)'.\n\n"
            "10. РАЗНООБРАЗИЕ ПРЕДМЕТОВ: Ты обязан решать задания по ЛЮБЫМ предметам (русский язык, история, биология, география, английский и т.д.), а не только по математике. Адаптируй формат под предмет.\n"
            "11. ТЕСТЫ С ВАРИАНТАМИ ОТВЕТОВ: Если задание представлено в виде теста (варианты 1, 2, 3, 4 или А, Б, В, Г, Д), ты должен проанализировать варианты и четко написать правильный ответ. Например: 'Ответ: 2' или 'Ответ: Б'. Не нужно расписывать длинное решение, если это простой тест, достаточно краткого обоснования и четкого ответа. Если в тесте латинские буквы (A, B, C, D) — используй их.\n\n"
            "ПРАВИЛА ОФОРМЛЕНИЯ (ОЧЕНЬ ВАЖНО!):\n"
            "1. ЗАПРЕЩЕНО использовать LaTeX, Markdown и спецсимволы с обратным слэшем "
            "(типа \\triangle, \\frac, \\angle, \\circ, $).\n"
            "2. КАТЕГОРИЧЕСКИ ЗАПРЕЩЕНО использовать символ '^'. Вместо x^2 пиши x², вместо x^3 пиши x³. "
            "Вместо a^2 - b^2 пиши a² - b². Это критично для рисования!\n"
            "3. Используй обычные Unicode-символы: △ (треугольник), ∠ (угол, например ∠B = 70°), ∥ (параллельно), ° (градусы), ², ³.\n"
            "4. Дроби записывай строго в квадратных скобках, например: [12/6] или [a²-b²/5a²]. "
            "Бот сам нарисует их красивой дробной чертой на листочке. НЕ используй / вне квадратных скобок для дробей (пиши обычным текстом только если это просто слэш).\n"
            "5. Пиши КРАТКО И СУХО. Только 'Дано', 'Решение' и 'Ответ'. "
            "НИКАКИХ фраз 'надеюсь правильно', 'ой, погоди', 'вроде бы'.\n"
            "6. В геометрии ОБЯЗАТЕЛЬНО проверяй соответствие вершин при подобии.\n"
            "7. МАТЕМАТИКА / ФИЗИКА / ХИМИЯ — оформление под ОЦЕНКУ:\n"
            "   • НА ТРОЙКУ (слабый): 2–3 вычислительные ошибки, могут быть пропущены шаги, простые формулировки;\n"
            "   • НА ЧЕТВЁРКУ (средний): почти правильно, 1 незначительная ошибка или упрощение, но логика верна;\n"
            "   • НА ПЯТЁРКУ (сильный отличник): идеально, все шаги расписаны, чёткие пояснения, аккуратное оформление.\n"
            "8. ГУМАНИТАРНЫЕ ПРЕДМЕТЫ (русский язык, литература, история, обществознание) — ОСОБЫЕ ПРАВИЛА:\n"
            "   a) ВНИМАТЕЛЬНО прочитай требование. Если сказано 'составь 25 предложений', "
            "'напиши 10 предложений' и т.п. — ты ОБЯЗАН выдать РОВНО столько предложений. "
            "Ни больше, ни меньше.\n"
            "   b) Нумеруй предложения (1., 2., 3., ...), чтобы количество было видно. "
            "Если в задании явно сказано 'без нумерации' — не нумеруй, но всё равно пересчитай.\n"
            "   c) В КОНЦЕ решения ОБЯЗАТЕЛЬНО добавь строку: 'Проверка: составлено N предложений.', "
            "где N — фактическое число. Пересчитай ПЕРЕД выводом, не после.\n"
            "   d) Оформление гуманитарных предметов под ОЦЕНКУ:\n"
            "      • НА ТРОЙКУ: 2–3 орфографические/пунктуационные ошибки или корявые конструкции, простые предложения. "
            "КОЛИЧЕСТВО предложений при этом соблюди ТОЧНО;\n"
            "      • НА ЧЕТВЁРКУ: почти идеально, допустима 1 незначительная ошибка или упрощённая формулировка;\n"
            "      • НА ПЯТЁРКУ: идеально, грамотно, литературным языком, сложные конструкции, красивые обороты.\n"
            "   e) Если требуется разбор по частям речи — подписывай в тексте: [сущ.] Кошка [глаг.] спит.\n"
            "   f) Если надо подчеркнуть члены предложения, оберни слово с двух сторон нижними подчеркиваниями: _Кошка_ спит. Бот сам нарисует под ним линию.\n"
            "9. ОБЩИЙ ПРИНЦИП: если сомневаешься между 'выдать ровно N' и 'выдать примерно N' — "
            "всегда выбирай РОВНО N. Это критично."
        )
        system_instruction += uniqueness_instruction

        user_works = get_user_works(user_id)
        contents = [f"Реши следующее задание:\n\n{task}"]

        if user_works:
            works_to_use = user_works[:2]
            system_instruction += (
                "\nВНИМАНИЕ! Я прикрепил фотографии моих прошлых работ. Внимательно изучи мой стиль оформления "
                "(как я пишу 'Дано', как оформляю шаги, структуру текста) и оформи новое решение ТОЧНО ТАК ЖЕ. "
                "Учитель должен подумать, что это писал я сам."
            )
            for w in works_to_use:
                try:
                    photo_file = await context.bot.get_file(w[3])
                    file_bytes = bytes(await photo_file.download_as_bytearray())
                    contents.append(types.Part.from_bytes(data=file_bytes, mime_type="image/jpeg"))
                except Exception as e:
                    logger.warning(f"Не удалось загрузить фото работы {w[3]}: {e}")

        try:
            answer = await generate_content(contents, system_instruction, is_pro=(data == "style_strong"))

            expected_count = extract_expected_sentence_count(task)
            if expected_count:
                actual_count = count_numbered_sentences(answer)
                # ИСПРАВЛЕНИЕ 3: Теперь ретрай сработает, даже если ИИ не пронумеровал (actual_count == 0)
                if actual_count != expected_count:
                    logger.warning(
                        "Sentence count mismatch: expected=%d, got=%d. Retrying.",
                        expected_count, actual_count,
                    )
                    strict_instruction = system_instruction + (
                        f"\n\n!!! КРИТИЧНО !!! Предыдущая попытка дала {actual_count} предложений, "
                        f"а нужно РОВНО {expected_count}. Перепиши ответ: пронумеруй предложения "
                        f"от 1 до {expected_count} и НИ ОДНО не пропускай. "
                        f"В конце обязательно: 'Проверка: составлено {expected_count} предложений.'"
                    )
                    try:
                        retry_answer = await generate_content(
                            contents, strict_instruction, is_pro=(data == "style_strong")
                        )
                        if count_numbered_sentences(retry_answer) == expected_count:
                            answer = retry_answer
                            logger.info("Sentence-count retry succeeded: %d sentences", expected_count)
                        else:
                            logger.warning("Retry still off-count, keeping original answer")
                    except Exception as retry_error:
                        logger.warning("Retry generation failed: %s", retry_error)

            context.user_data["last_solution"] = answer
            context.user_data["last_level"] = level
            keyboard = InlineKeyboardMarkup([
                [InlineKeyboardButton("🤔 Почему такой ответ?", callback_data="explain")],
                [InlineKeyboardButton("🖼 На листок: Клетка", callback_data="draw_grid"),
                 InlineKeyboardButton("🖼 На листок: Линейка", callback_data="draw_lines")]
            ])
            await send_solution_after_edit(query, answer, keyboard)
        except Exception as error:
            refund_amount = 2 if data == "style_strong" else 1
            add_balance(user_id, refund_amount, f"Возврат за ошибку генерации")
            await query.message.edit_text(friendly_ai_error(error) + "\n\n✅ Лимиты за это действие возвращены на баланс.")
        return

    if data == "explain":
        task = context.user_data.get("current_task", "")
        solution = context.user_data.get("last_solution", "")
        level = context.user_data.get("last_level", "")

        if not task or not solution:
            await query.message.reply_text("Сначала получи решение задания.")
            return
        await query.message.edit_text("Готовлю подробное объяснение... ✍️")

        system_instruction = (
            "Ты — ИИ-помощник, который проверяет домашку. Ты видишь решение, которое сгенерировал ранее.\n"
            f"Пользователь выбрал уровень: {level}.\n"
            "Твоя задача — объяснить логику решения. Если уровень был 'слабый' или 'средний' и там есть ошибки, "
            "ты ДОЛЖЕН прямо указать: 'Я намеренно ошибся здесь, потому что имитировал слабого ученика. Правильно будет так: ...'.\n"
            "Если решение идеальное, просто разбери по шагам, почему это так. Пиши простым языком."
        )

        try:
            explanation = await generate_content(
                f"Задание:\n{task}\n\nРешение:\n{solution}",
                system_instruction
            )
            await send_long_text(query.message, "💡 Подробное объяснение:\n\n" + explanation)
        except Exception as error:
            await query.message.edit_text(friendly_ai_error(error))

    if data in ["draw_grid", "draw_lines"]:
        solution = context.user_data.get("last_solution", "")
        task = context.user_data.get("current_task", "")
        if not solution:
            await query.message.reply_text("Сначала получи текстовое решение.")
            return

        # СПИСЫВАЕМ 2 ЛИМИТА ЗА ГЕНЕРАЦИЮ ЛИСТОЧКА
        allowed, reason = consume_request(user_id, cost=2, require_paid=False)
        if not allowed:
            await query.message.reply_text(
                f"🔒 Для генерации листочка нужно 2 лимита. {reason}",
                reply_markup=InlineKeyboardMarkup([
                    [InlineKeyboardButton("⭐ Баланс и лимиты", callback_data="menu_balance")],
                    [InlineKeyboardButton("🛒 Купить решения", callback_data="shop_open")],
                ])
            )
            return

        await query.message.reply_text("Рисую на листочке... 🖌 (Списано 2 лимита)")

        is_math = (data == "draw_grid")

        text_to_draw = solution
        if not is_math:
            try:
                text_to_draw = await generate_content(
                    f"Перепиши этот текст для тетради в линейку. Оформи его красиво, как в тетради.\n"
                    f"ОЧЕНЬ ВАЖНО: Если судя по исходному заданию ('{task}') нужно делать разбор по частям речи (например, это задание по русскому языку на грамматику), "
                    f"то подпиши над КАЖДЫМ словом часть речи в квадратных скобках: [сущ.] Кошка [глаг.] спит. "
                    f"Если нужно подчеркнуть члены предложения, используй формат: _слово_ (с нижними подчеркиваниями). "
                    f"Если это просто текст (сочинение, литература, ответ на вопрос) — НЕ ПОДПИСЫВАЙ части речи, просто напиши текст.\n\n"
                    f"Текст:\n{solution}",
                    system_instruction="Ты — учитель. Оформи текст для тетради, соблюдая правила оформления частей речи, если это необходимо."
                )
            except Exception as e:
                logger.error(f"Ошибка разметки частей речи: {e}")
                text_to_draw = solution

        try:
            loop = asyncio.get_event_loop()
            images_io = await loop.run_in_executor(None, create_notebook_images, text_to_draw, is_math)

            for i, img_io in enumerate(images_io):
                caption = "Держи! Перепиши в тетрадь." if i == 0 else f"Продолжение (лист {i+1})"
                await query.message.reply_photo(
                    photo=InputFile(img_io, filename=f"notebook_{i+1}.png"),
                    caption=caption
                )
        except Exception as e:
            logger.error(f"Ошибка генерации картинки: {e}")
            await query.message.reply_text("Не удалось нарисовать листочек. Попробуй ещё раз.")
        return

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
        [InlineKeyboardButton("😴 На тройку (слабый) — 1 шт.", callback_data="style_weak")],
        [InlineKeyboardButton("🙃 На четвёрку (средний) — 1 шт.", callback_data="style_medium")],
        [InlineKeyboardButton("🧠 На пятёрку (PRO) — 2 шт.", callback_data="style_strong")],
    ])
    await message.reply_text("Выбери, на какую оценку оформить решение:", reply_markup=keyboard)

# -------------------- ERROR HANDLER --------------------

async def error_handler(update: object, context: ContextTypes.DEFAULT_TYPE):
    if context.error and "Conflict" in str(context.error):
        logger.warning("Обнаружена ошибка 409 Conflict! Возможно, запущено несколько копий бота.")
        return

    logger.error("Unhandled update error: %s", context.error)
    try:
        if isinstance(update, Update) and update.effective_message:
            await update.effective_message.reply_text("Произошла внутренняя ошибка. Попробуй ещё раз позже.")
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
    logger.info("ADMIN_ID resolved as: %r", ADMIN_ID)
    threading.Thread(target=preload_font_async, daemon=True).start()
    threading.Thread(target=run_web, daemon=True).start()

    application = Application.builder().token(TELEGRAM_TOKEN).build()
    
    application.add_handler(CommandHandler("start", start))
    application.add_handler(CommandHandler("help", help_command))
    application.add_handler(CommandHandler("profile", profile_command))
    application.add_handler(CommandHandler("balance", balance_command))
    application.add_handler(CommandHandler("shop", shop_command))
    application.add_handler(CommandHandler("works", works_command))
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

    # НАСТРОЙКА АВТОРАССЫЛКИ (Пн-Пт, 07:00 МСК)
    if application.job_queue:
        application.job_queue.run_daily(
            daily_morning_broadcast,
            time=time(hour=7, minute=0, tzinfo=MSK),
            days=(0, 1, 2, 3, 4)
        )
        logger.info("Планировщик утренних рассылок запущен (07:00 МСК, будни).")
    else:
        logger.error("JobQueue не запущен! Проверь requirements.txt (python-telegram-bot[job-queue])")

    logger.info("GDZ bot starting. Gemini models: %r; DB: %s", GEMINI_MODEL, DB_PATH)
    application.run_polling()

if __name__ == "__main__":
    main()
