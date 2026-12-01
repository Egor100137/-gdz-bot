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
import random
from contextlib import contextmanager
from datetime import date, datetime, timedelta, time, timezone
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
BOT_USERNAME = clean_env(os.getenv("BOT_USERNAME")) or "GDZ-Помощник"

FREE_DAILY_LIMIT = 2
TERMS_VERSION = "2026-12-01"
MSK_TZ = timezone(timedelta(hours=3)) # Московское время для рассылки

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

# Смешные утренние фразы
MORNING_PHRASES = [
    "☀️ Доброе утро, школьник! Просыпайся. Если сегодня контроша — не паникуй, у меня есть решения. 😉",
    "☕ Вставай! Кофе не налью, но домашку решу. Заглядывай в меню, если училка зверствует.",
    "🚀 Утро добрым не бывает, но с моей помощью ты сдашь всё вовремя. Что там у нас по списку?",
    "😴 Просыпайся, соня! Пока ты спал, я прокачал свои нейросети. Скидывай задания, не парься.",
    "📚 Доброе утро! Не забудь почистить зубы и загрузить домашку. Если лимиты кончились — в магазине есть пакеты, чтобы не потеть за 5 минут до звонка.",
    "🏃‍♂️ Доброе утро! Опоздать на первый урок — это классика. А вот не сдать домашку — глупо. Я на связи, если что.",
]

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

# -------------------- ОЧИСТКА ТЕКСТА --------------------
def clean_ai_text(text):
    """Убирает Markdown, HTML, LaTeX и оставляет чистый текст."""
    text = re.sub(r'<[^>]+>', '', text) # HTML
    text = re.sub(r'\\[a-zA-Z]+', '', text) # LaTeX
    text = text.replace('$', '')
    text = re.sub(r'^#{1,6}\s*', '', text, flags=re.MULTILINE) # Markdown headers
    text = text.replace('**', '').replace('__', '') # Bold/Italic
    text = re.sub(r'\n{3,}', '\n\n', text) # Очистка переносов
    return text.strip()

# -------------------- НЕЙРО-ХУДОЖНИК --------------------
def get_handwriting_font(size=32):
    font_paths = ["Caveat-Regular.ttf", "/usr/share/fonts/truetype/dejavu/DejaVuSans.ttf", "DejaVuSans.ttf"]
    if not os.path.exists("Caveat-Regular.ttf"):
        try:
            url = "https://github.com/googlefonts/caveat/raw/master/fonts/ttf/Caveat-Regular.ttf"
            urllib.request.urlretrieve(url, "Caveat-Regular.ttf")
        except Exception as e:
            logger.error(f"Не удалось скачать шрифт: {e}")
    for fp in font_paths:
        try:
            return ImageFont.truetype(fp, size)
        except:
            continue
    return ImageFont.load_default()

def create_notebook_image(text, is_math=True, bot_name="GDZ"):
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
    font_small = get_handwriting_font(20)
    try:
        font_math = ImageFont.truetype("DejaVuSans.ttf", 28)
    except:
        font_math = font_main

    # Водяной знак
    wm_font = get_handwriting_font(24)
    wm_text = f"Решено в {bot_name}"
    bbox = draw.textbbox((0, 0), wm_text, font=wm_font)
    draw.text((width - (bbox[2] - bbox[0]) - 30, height - 40), wm_text, font=wm_font, fill=(180, 180, 180))

    margin_x = 100 if not is_math else 50
    margin_y = 50
    line_height = 65 if is_math else 50 
    
    lines = []
    for paragraph in text.split('\n'):
        if not paragraph.strip():
            lines.append("")
            continue
        wrapped = textwrap.wrap(paragraph, width=45 if is_math else 65)
        lines.extend(wrapped)
        
    y = margin_y
    for line in lines:
        if y > height - 100:
            break
        
        x = margin_x
        tokens = re.split(r'(\[\d+/\d+\]|_[^_]+_|\[[а-яА-ЯёЁa-zA-Z]+\]|\s+)', line)
        
        for token in tokens:
            if not token: continue
                
            # 1. ДРОБИ
            if token.startswith('[') and token.endswith(']') and '/' in token:
                frac = token[1:-1]
                num, den = frac.split('/')
                w_num = draw.textbbox((0, 0), num, font=font_math)[2]
                w_den = draw.textbbox((0, 0), den, font=font_math)[2]
                token_width = max(w_num, w_den) + 10
                
                if x + token_width > width - 50:
                    y += line_height; x = margin_x
                    
                draw.text((x + (token_width - w_num)/2, y - 12), num, font=font_math, fill=(0, 0, 100))
                draw.line([(x, y + 20), (x + token_width, y + 20)], fill=(0, 0, 100), width=2)
                draw.text((x + (token_width - w_den)/2, y + 22), den, font=font_math, fill=(0, 0, 100))
                x += token_width + 5

            # 2. ПОДЧЕРКИВАНИЕ (_слово_)
            elif token.startswith('_') and token.endswith('_') and len(token) > 2:
                word = token[1:-1]
                w = draw.textbbox((0, 0), word, font=font_main)[2]
                h = draw.textbbox((0, 0), word, font=font_main)[3]
                if x + w > width - 50:
                    y += line_height; x = margin_x
                draw.text((x, y), word, font=font_main, fill=(0, 0, 100))
                draw.line([(x, y + h + 8), (x + w, y + h + 8)], fill=(0, 0, 100), width=2)
                x += w

            # 3. ПОДПИСИ НАД СЛОВАМИ ([сущ.])
            elif token.startswith('[') and token.endswith(']') and '/' not in token:
                label = token[1:-1]
                w = draw.textbbox((0, 0), label, font=font_small)[2]
                if x + w > width - 50:
                    y += line_height; x = margin_x
                draw.text((x, y - 15), label, font=font_small, fill=(200, 0, 0))
                x += w + 5
                
            # 4. ОБЫЧНЫЙ ТЕКСТ
            else:
                current_x = x
                for char in token:
                    font = font_math if char in "△∠∥°²³" else font_main
                    w = draw.textbbox((0, 0), char, font=font)[2]
                    if current_x + w > width - 50:
                        y += line_height; current_x = margin_x
                    draw.text((current_x, y), char, font=font, fill=(0, 0, 100))
                    current_x += w
                x = current_x
        y += line_height
        
    bio = io.BytesIO()
    bio.name = 'notebook.png'
    img.save(bio, 'PNG')
    bio.seek(0)
    return bio

# -------------------- WEB SERVER --------------------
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
                user_id INTEGER PRIMARY KEY, region TEXT DEFAULT '', school TEXT DEFAULT '',
                class_name TEXT DEFAULT '', bonus_requests INTEGER DEFAULT 0,
                registration_step TEXT DEFAULT '', sub_expires_at TEXT DEFAULT NULL, sub_type TEXT DEFAULT NULL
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
                id INTEGER PRIMARY KEY AUTOINCREMENT, user_id INTEGER NOT NULL,
                subject TEXT NOT NULL, work_type TEXT NOT NULL, photo_file_id TEXT NOT NULL,
                created_at TEXT DEFAULT CURRENT_TIMESTAMP
            )
        """)
        conn.execute("""
            CREATE TABLE IF NOT EXISTS promos (
                code TEXT PRIMARY KEY, uses_left INTEGER NOT NULL, bonus_amount INTEGER NOT NULL, expires_at TEXT DEFAULT NULL
            )
        """)
        conn.execute("""
            CREATE TABLE IF NOT EXISTS promo_uses (
                user_id INTEGER NOT NULL, code TEXT NOT NULL, redeemed_at TEXT DEFAULT CURRENT_TIMESTAMP,
                PRIMARY KEY (user_id, code)
            )
        """)
        conn.execute("""
            CREATE TABLE IF NOT EXISTS daily_usage (
                user_id INTEGER NOT NULL, usage_date TEXT NOT NULL, request_count INTEGER NOT NULL DEFAULT 0,
                PRIMARY KEY (user_id, usage_date)
            )
        """)
        conn.execute("""
            CREATE TABLE IF NOT EXISTS shop_packages (
                package_id TEXT PRIMARY KEY, title TEXT NOT NULL, amount INTEGER NOT NULL,
                stars INTEGER NOT NULL, active INTEGER NOT NULL DEFAULT 1, created_at TEXT DEFAULT CURRENT_TIMESTAMP
            )
        """)
        
        conn.execute("DELETE FROM shop_packages")
        for package_id, package in DEFAULT_PACKAGES.items():
            conn.execute(
                "INSERT OR REPLACE INTO shop_packages (package_id, title, amount, stars) VALUES (?, ?, ?, ?)",
                (package_id, package["title"], package["amount"], package["stars"]),
            )
        conn.execute("INSERT OR IGNORE INTO promos (code, uses_left, bonus_amount) VALUES ('SLEEP', 25, 15)")

def get_user(user_id: int):
    with db_connect() as conn:
        return conn.execute(
            "SELECT region, school, class_name, bonus_requests, registration_step, sub_expires_at, sub_type FROM users WHERE user_id = ?",
            (user_id,),
        ).fetchone()

def get_all_registered_users():
    with db_connect() as conn:
        return [row[0] for row in conn.execute("SELECT user_id FROM users WHERE registration_step = ''").fetchall()]

def get_user_works(user_id: int, subject: str = None):
    with db_connect() as conn:
        if subject:
            return conn.execute("SELECT photo_file_id FROM user_works WHERE user_id=? AND subject=? ORDER BY id DESC LIMIT 3", (user_id, subject)).fetchall()
        return conn.execute("SELECT id, subject, work_type FROM user_works WHERE user_id=? ORDER BY id DESC", (user_id,)).fetchall()

def add_user_work(user_id: int, subject: str, work_type: str, photo_file_id: str):
    with db_connect() as conn:
        conn.execute("INSERT INTO user_works (user_id, subject, work_type, photo_file_id) VALUES (?, ?, ?, ?)", (user_id, subject, work_type, photo_file_id))

def ensure_user(user_id: int):
    with db_connect() as conn:
        conn.execute("INSERT OR IGNORE INTO users (user_id) VALUES (?)", (user_id,))

def update_registration(user_id: int, field: str, value: str, next_step: str):
    with db_connect() as conn:
        conn.execute(f"UPDATE users SET {field} = ?, registration_step = ? WHERE user_id = ?", (value[:100], next_step, user_id))

def finish_registration(user_id: int):
    with db_connect() as conn:
        conn.execute("UPDATE users SET registration_step = '' WHERE user_id = ?", (user_id,))

def get_daily_used(user_id: int) -> int:
    today = date.today().isoformat()
    with db_connect() as conn:
        row = conn.execute("SELECT request_count FROM daily_usage WHERE user_id=? AND usage_date=?", (user_id, today)).fetchone()
    return row[0] if row else 0

def get_balance(user_id: int) -> int:
    with db_connect() as conn:
        row = conn.execute("SELECT bonus_requests FROM users WHERE user_id=?", (user_id,)).fetchone()
    return max(0, int(row[0])) if row else 0

def consume_request(user_id: int, cost: int = 1):
    today = date.today().isoformat()
    with db_connect() as conn:
        conn.execute("BEGIN IMMEDIATE")
        row = conn.execute("SELECT bonus_requests, sub_expires_at, sub_type FROM users WHERE user_id=?", (user_id,)).fetchone()
        if not row:
            return False, "Сначала настрой профиль."
        
        bonus, sub_exp, sub_type = row
        
        if sub_exp and datetime.now() < datetime.fromisoformat(sub_exp):
            if sub_type == "sub_1m_15":
                used = get_daily_used(user_id)
                if used >= 15:
                    return False, "Дневной лимит по подписке (15 решений) исчерпан."
                conn.execute("""
                    INSERT INTO daily_usage (user_id, usage_date, request_count)
                    VALUES (?, ?, 1) ON CONFLICT(user_id, usage_date) DO UPDATE SET request_count=request_count+1
                """, (user_id, today))
                return True, "OK"
            return True, "OK (Безлимит)"

        if bonus >= cost:
            conn.execute("UPDATE users SET bonus_requests=bonus_requests-? WHERE user_id=?", (cost, user_id))
            return True, "OK"

        used = get_daily_used(user_id)
        if used + cost > FREE_DAILY_LIMIT:
            return False, f"Лимит исчерпан. Бесплатных осталось: {max(0, FREE_DAILY_LIMIT - used)}."
            
        conn.execute("""
            INSERT INTO daily_usage (user_id, usage_date, request_count) VALUES (?, ?, ?)
            ON CONFLICT(user_id, usage_date) DO UPDATE SET request_count=request_count+?
        """, (user_id, today, cost, cost))
        return True, "OK"

def redeem_promo(user_id: int, code: str):
    code = code.strip().upper()
    with db_connect() as conn:
        conn.execute("BEGIN IMMEDIATE")
        promo = conn.execute("SELECT uses_left, bonus_amount FROM promos WHERE code=?", (code,)).fetchone()
        if not promo or promo[0] <= 0:
            return False, "Промокод не найден или закончился."
        if conn.execute("SELECT 1 FROM promo_uses WHERE user_id=? AND code=?", (user_id, code)).fetchone():
            return False, "Ты уже активировал этот промокод."
            
        conn.execute("INSERT INTO promo_uses (user_id, code) VALUES (?, ?)", (user_id, code))
        conn.execute("UPDATE promos SET uses_left=uses_left-1 WHERE code=?", (code,))
        conn.execute("UPDATE users SET bonus_requests=bonus_requests+? WHERE user_id=?", (promo[1], user_id))
        return True, f"Начислено {promo[1]} решений."

def get_packages(active_only: bool = True):
    with db_connect() as conn:
        query = "SELECT package_id, title, amount, stars FROM shop_packages"
        if active_only: query += " WHERE active=1"
        rows = conn.execute(query).fetchall()
    return {row[0]: {"title": row[1], "amount": int(row[2]), "stars": int(row[3])} for row in rows}

def get_package(package_id: str):
    with db_connect() as conn:
        row = conn.execute("SELECT title, amount, stars FROM shop_packages WHERE package_id=? AND active=1", (package_id,)).fetchone()
    return {"title": row[0], "amount": int(row[1]), "stars": int(row[2])} if row else None

# -------------------- GEMINI --------------------
async def generate_content(contents, system_instruction=None):
    if client is None:
        raise RuntimeError("Нет GEMINI_API_KEY.")
    for attempt in range(3):
        try:
            response = await client.aio.models.generate_content(
                model=GEMINI_MODEL, contents=contents,
                config=types.GenerateContentConfig(temperature=0.4, system_instruction=system_instruction),
            )
            if not response.text:
                raise RuntimeError("Пустой ответ.")
            return response.text.strip()
        except Exception as e:
            if "429" in str(e) or "503" in str(e):
                await asyncio.sleep(2)
                continue
            raise e

def friendly_ai_error(error: Exception) -> str:
    return "Нейросеть приуныла. Попробуй позже."

# -------------------- UI --------------------
def main_menu_keyboard():
    return InlineKeyboardMarkup([
        [InlineKeyboardButton("🚀 Решить задание", callback_data="menu_solve")],
        [InlineKeyboardButton("👤 Мой профиль", callback_data="menu_profile"), InlineKeyboardButton("💎 Баланс", callback_data="menu_balance")],
        [InlineKeyboardButton("🛒 Магазин решений", callback_data="shop_open"), InlineKeyboardButton("🎁 Промокод", callback_data="menu_promo")],
        [InlineKeyboardButton("📂 Мои работы (стиль)", callback_data="menu_works"), InlineKeyboardButton("🤖 О боте", callback_data="menu_about")],
        [InlineKeyboardButton("🆘 Поддержка", callback_data="menu_support")],
    ])

def profile_keyboard():
    return InlineKeyboardMarkup([
        [InlineKeyboardButton("✏️ Изменить город", callback_data="edit_city"), InlineKeyboardButton("✏️ Изменить класс", callback_data="edit_class")],
        [InlineKeyboardButton("📂 Мои работы (стиль)", callback_data="menu_works")],
        [InlineKeyboardButton("⬅️ На главную", callback_data="menu_home")],
    ])

def shop_keyboard():
    rows = []
    for package_id, package in get_packages().items():
        rows.append([InlineKeyboardButton(f"{package['title']} — {package['stars']} ⭐", callback_data=f"buy:{package_id}")])
    rows.append([InlineKeyboardButton("⬅️ Назад", callback_data="menu_profile")])
    return InlineKeyboardMarkup(rows)

def balance_text(user_id: int):
    user = get_user(user_id)
    sub_info = "Нет активной"
    if user and user[5] and datetime.now() < datetime.fromisoformat(user[5]):
        sub_info = DEFAULT_PACKAGES.get(user[6], {}).get("title", "Активна")
    return (
        f"💎 Твой баланс:\n\n"
        f"🔥 Подписка: {sub_info}\n"
        f"🪙 Куплено решений: {get_balance(user_id)}\n"
        f"🎁 Бесплатных сегодня: {max(0, FREE_DAILY_LIMIT - get_daily_used(user_id))} из {FREE_DAILY_LIMIT}\n\n"
        "💡 Тарифы:\n"
        "• Слабый/Средний = 1 шт.\n"
        "• Сильный PRO = 2 шт.\n"
        "• Листочек с решением = 3 шт."
    )

# -------------------- BACKGROUND TASKS --------------------
async def send_morning_message(context: ContextTypes.DEFAULT_TYPE):
    """Рассылка в 7 утра по будням"""
    users = get_all_registered_users()
    phrase = random.choice(MORNING_PHRASES)
    
    kb = InlineKeyboardMarkup([
        [InlineKeyboardButton("🔥 Решить задачу", callback_data="menu_solve")],
        [InlineKeyboardButton("🛒 Купить пакет (чтобы не париться)", callback_data="shop_open")]
    ])
    
    for user_id in users:
        try:
            await context.bot.send_message(chat_id=user_id, text=phrase, reply_markup=kb)
            await asyncio.sleep(0.05) # Защита от блокировок Telegram
        except Exception:
            pass # Если юзер заблокировал бота, просто идем дальше

# -------------------- HANDLERS --------------------
async def start(update: Update, context: ContextTypes.DEFAULT_TYPE):
    user_id = update.effective_user.id
    ensure_user(user_id)
    user = get_user(user_id)
    if not user or user[4]:
        if not user or user[4] == '':
             with db_connect() as conn:
                 conn.execute("UPDATE users SET registration_step='region' WHERE user_id=?", (user_id,))
        await update.message.reply_text("👋 Здарова! Давай настроим профиль, чтобы я знал твой класс и город.\n\n🌍 В каком городе живешь? (например, Москва):")
        return
    await update.message.reply_text("👋 О, это снова ты! Выбирай, что будем делать:", reply_markup=main_menu_keyboard())

async def button_callback(update: Update, context: ContextTypes.DEFAULT_TYPE):
    query = update.callback_query
    await query.answer()
    data = query.data
    user_id = query.from_user.id

    if data == "menu_home":
        await query.edit_message_text("Главное меню:", reply_markup=main_menu_keyboard())
    elif data == "menu_profile":
        user = get_user(user_id)
        await query.edit_message_text(f"👤 Твой профиль:\n\n🌍 Город: {user[0]}\n🏫 Школа: {user[1]}\n🎓 Класс: {user[2]}", reply_markup=profile_keyboard())
    elif data == "menu_balance":
        await query.edit_message_text(balance_text(user_id), reply_markup=main_menu_keyboard())
    elif data == "menu_promo":
        await query.edit_message_text("🎁 Введи промокод (если он у тебя есть):")
        context.user_data['awaiting_promo'] = True
    elif data == "menu_solve":
        await query.edit_message_text("📸 Кидай сюда фото задания или просто напиши текст. Я быстро решу!")
    elif data == "menu_support":
        await query.edit_message_text("🆘 Опиши проблему одним сообщением. Я передам админу, он решит вопрос.")
        context.user_data['awaiting_support'] = True
    elif data == "menu_about":
        await query.edit_message_text(
            "🤖 **Что я умею?**\n\n"
            "✅ Решаю домашки, пишу сочинения, рисую решения на листочках.\n"
            "✅ Умею списывать как слабый, средний или сильный ученик (чтобы учитель не спалил).\n\n"
            "⚠️ **Чего я не умею?**\n"
            "Плохо вижу размытые фото и не рисую сложные чертежи.\n\n"
            "💡 **Лайфхак:** Выбирай PRO-уровень, если нужен идеальный ответ.", parse_mode='Markdown'
        )
    elif data == "shop_open":
        await query.edit_message_text("🛒 Магазин решений. Выбирай, что тебе по карману:", reply_markup=shop_keyboard())
    elif data.startswith("buy:"):
        package_id = data.split(":")[1]
        package = get_package(package_id)
        if package:
            await context.bot.send_invoice(
                chat_id=user_id, title=package["title"], description="Покупка решений", payload=f"gdz:{package_id}",
                provider_token="", currency="XTR", prices=[LabeledPrice(label=package["title"], amount=package["stars"])],
            )
            await query.edit_message_text("💳 Счёт отправлен в чат!")
    elif data == "menu_works":
        works = get_user_works(user_id)
        text = "📂 Твои сохраненные работы:\n\n" + ("Пока пусто. Загрузи свои работы, чтобы я писал в твоем стиле." if not works else "\n".join([f"• {w[1]} ({w[2]})" for w in works]))
        kb = InlineKeyboardMarkup([[InlineKeyboardButton("➕ Добавить работу", callback_data="work_add")], [InlineKeyboardButton("⬅️ Назад", callback_data="menu_profile")]])
        await query.edit_message_text(text, reply_markup=kb)
    elif data == "work_add":
        await query.edit_message_text("Напиши название предмета (например, Алгебра):")
        context.user_data['work_step'] = 'subject'
    elif data.startswith("style_"):
        task = context.user_data.get("current_task")
        if not task:
            await query.edit_message_text("Задание потерялось. Отправь заново."); return
        
        cost = 2 if data == "style_strong" else 1
        allowed, msg = consume_request(user_id, cost)
        if not allowed:
            await query.edit_message_text(f"❌ {msg}", reply_markup=shop_keyboard()); return

        await query.edit_message_text("⏳ Погоди, врубаю режим гения...")
        style_map = {"style_weak": "слабый", "style_medium": "средний", "style_strong": "сильный"}
        level = style_map.get(data, "средний")
        is_math = any(k in task.lower() for k in ["дробь", "уравнени", "x", "y", "треугольник", "∠", "sin", "cos", "клетк"])
        
        system_instruction = (
            f"Ты — школьник. Уровень: {level}.\n"
            "ПРАВИЛА:\n1. Без воды, приветствий. Сразу к делу.\n2. Без Markdown (**), HTML (<div>), LaTeX (\\frac).\n"
            "3. Математика: дроби [12/6], △ABC, ∠B.\n4. Русский: подчеркивай (_слово_), части речи ([сущ.]).\n"
            "5. Сочинения (особенно на 'сильном'): развернуто, со вступлением и концовкой.\n6. Оформляй списками. Читать должно быть легко.\n"
        )
        if data == "style_strong":
            system_instruction += "7. Дай ИДЕАЛЬНЫЙ, развернутый ответ отличника.\n"

        try:
            answer = await generate_content(f"Задание: {task}", system_instruction)
            answer = clean_ai_text(answer)

            check_prompt = f"Проверь ответ на ошибки и соответствие условиям. Задание: {task}\nОтвет: {answer}\nЕсли есть ошибки, перепиши. Если все идеально — верни исходный текст. Выведи только финальный текст."
            final_answer = await generate_content(check_prompt)
            final_answer = clean_ai_text(final_answer)

            if is_math:
                final_answer = f"(ВНИМАНИЕ! ² И ³ — ЭТО СТЕПЕНИ, А ДРОБИ ЗАПИСАНЫ ЧЕРЕЗ СЛЭШ /)\n\n{final_answer}"

            context.user_data["last_solution"] = final_answer
            kb = InlineKeyboardMarkup([
                [InlineKeyboardButton("🖼 На листок: Клетка (-3 шт)", callback_data="draw_grid")],
                [InlineKeyboardButton("🖼 На листок: Линейка (-3 шт)", callback_data="draw_lines")]
            ])
            chunks = [final_answer[i:i + 3900] for i in range(0, len(final_answer), 3900)]
            await query.message.edit_text(chunks[0], reply_markup=kb)
            for chunk in chunks[1:]: await query.message.reply_text(chunk)
        except Exception as e:
            await query.message.edit_text(f"Ошибка: {friendly_ai_error(e)}")
    elif data in ["draw_grid", "draw_lines"]:
        solution = context.user_data.get("last_solution")
        if not solution:
            await query.answer("Сначала реши текстом.", show_alert=True); return
        allowed, msg = consume_request(user_id, 3)
        if not allowed:
            await query.message.reply_text(f"❌ {msg}"); return

        await query.message.reply_text("🖌 Рисую, как настоящий художник...")
        clean_sol = solution.replace("(ВНИМАНИЕ! ² И ³ — ЭТО СТЕПЕНИ, А ДРОБИ ЗАПИСАНЫ ЧЕРЕЗ СЛЭШ /)", "")
        try:
            loop = asyncio.get_event_loop()
            img_io = await loop.run_in_executor(None, create_notebook_image, clean_sol, data == "draw_grid", BOT_USERNAME)
            await query.message.reply_photo(photo=InputFile(img_io, filename="notebook.png"), caption="Держи! Только перепиши своей рукой, чтобы палева не было 😉")
        except Exception:
            await query.message.reply_text("Кисти засохли. Не удалось нарисовать.")

    # Админка
    elif data == "admin_back":
        await query.edit_message_text("👑 Панель админа:", reply_markup=InlineKeyboardMarkup([[InlineKeyboardButton("🎟 Промокоды", callback_data="admin_promos")]]))
    elif data == "admin_promos":
        await query.edit_message_text("Для создания промокода:\n`/create_promo КОД БОНУС АКТИВАЦИИ`", parse_mode='Markdown')

async def precheckout_callback(update: Update, context: ContextTypes.DEFAULT_TYPE):
    await update.pre_checkout_query.answer(ok=True)

async def successful_payment(update: Update, context: ContextTypes.DEFAULT_TYPE):
    payment = update.message.successful_payment
    user_id = update.effective_user.id
    package_id = payment.invoice_payload.removeprefix("gdz:")
    package = get_package(package_id)
    if package_id.startswith("sub_"):
        days = 30 if "1m" in package_id else (90 if "3m" in package_id else 180)
        expires = (datetime.now() + timedelta(days=days)).isoformat()
        with db_connect() as conn:
            conn.execute("UPDATE users SET sub_expires_at=?, sub_type=? WHERE user_id=?", (expires, package_id, user_id))
        await update.message.reply_text(f"✅ Огонь! Подписка активирована. Теперь решай на здоровье!")
    else:
        with db_connect() as conn:
            conn.execute("UPDATE users SET bonus_requests=bonus_requests+? WHERE user_id=?", (package["amount"], user_id))
        await update.message.reply_text(f"✅ Оплата прошла! Начислил тебе {package['amount']} решений.")

async def admin_command(update: Update, context: ContextTypes.DEFAULT_TYPE):
    if update.effective_user.id != ADMIN_ID: return
    await update.message.reply_text("👑 Панель администратора:", reply_markup=InlineKeyboardMarkup([[InlineKeyboardButton("🎟 Промокоды", callback_data="admin_promos")]]))

async def create_promo_command(update: Update, context: ContextTypes.DEFAULT_TYPE):
    if update.effective_user.id != ADMIN_ID: return
    try:
        code, bonus, uses = context.args[0].upper(), int(context.args[1]), int(context.args[2])
        with db_connect() as conn:
            conn.execute("INSERT OR REPLACE INTO promos (code, uses_left, bonus_amount) VALUES (?, ?, ?)", (code, uses, bonus))
        await update.message.reply_text(f"✅ Промокод {code} создан.")
    except:
        await update.message.reply_text("Формат: /create_promo КОД БОНУС АКТИВАЦИИ")

async def handle_text(update: Update, context: ContextTypes.DEFAULT_TYPE):
    user_id = update.effective_user.id
    user = get_user(user_id)
    text = update.message.text.strip()

    if user and user[4]:
        if user[4] == 'region':
            city = validate_city(text)
            if city:
                update_registration(user_id, 'region', city, 'school')
                await update.message.reply_text("Отлично! Теперь напиши свою школу (или «нет»):")
            else: await update.message.reply_text("Город не распознан. Попробуй ещё раз:")
        elif user[4] == 'school':
            update_registration(user_id, 'school', text, 'class_name')
            await update.message.reply_text("Какой ты класс? (например, 9А):")
        elif user[4] == 'class_name':
            cls = validate_class(text)
            if cls:
                update_registration(user_id, 'class_name', cls, '')
                finish_registration(user_id)
                await update.message.reply_text("✅ Профиль настроен! Чем займемся?", reply_markup=main_menu_keyboard())
            else: await update.message.reply_text("Неверный формат. Напиши, например, 9А:")
        return

    if context.user_data.get('awaiting_promo'):
        context.user_data['awaiting_promo'] = False
        ok, msg = redeem_promo(user_id, text)
        await update.message.reply_text(("🎉 " if ok else "❌ ") + msg); return

    if context.user_data.get('awaiting_support'):
        context.user_data['awaiting_support'] = False
        if ADMIN_ID:
            await context.bot.send_message(ADMIN_ID, f"🆘 Вопрос от {user_id}: {text}")
        await update.message.reply_text("✅ Вопрос отправлен админу. Жди ответа!"); return

    if context.user_data.get('work_step') == 'subject':
        context.user_data['work_subject'] = text
        context.user_data['work_step'] = 'photo'
        await update.message.reply_text("Отправь фото этой работы (чтобы я запомнил твой стиль):"); return

    context.user_data['current_task'] = text
    kb = InlineKeyboardMarkup([
        [InlineKeyboardButton("😴 Слабый (1 шт)", callback_data="style_weak")],
        [InlineKeyboardButton("🙃 Средний (1 шт)", callback_data="style_medium")],
        [InlineKeyboardButton("🧠 Сильный PRO (2 шт)", callback_data="style_strong")],
    ])
    await update.message.reply_text("Как будем решать?", reply_markup=kb)

async def handle_photo(update: Update, context: ContextTypes.DEFAULT_TYPE):
    user_id = update.effective_user.id
    if context.user_data.get('work_step') == 'photo':
        subject = context.user_data['work_subject']
        photo = update.message.photo[-1]
        add_user_work(user_id, subject, "Фото", photo.file_id)
        context.user_data['work_step'] = None
        await update.message.reply_text("✅ Работа сохранена в профиль! Буду писать в твоем стиле.", reply_markup=main_menu_keyboard()); return

    msg = await update.message.reply_text("👀 Смотрю на фото, распознаю...")
    try:
        photo = update.message.photo[-1]
        file = await context.bot.get_file(photo.file_id)
        file_bytes = bytes(await file.download_as_bytearray())
        prompt = "Распознай текст задания. Оформи текстом. Никакого LaTeX. Дроби [12/6]."
        text = await generate_content([prompt, types.Part.from_bytes(data=file_bytes, mime_type="image/jpeg")])
        
        context.user_data['current_task'] = text
        kb = InlineKeyboardMarkup([
            [InlineKeyboardButton("😴 Слабый (1 шт)", callback_data="style_weak")],
            [InlineKeyboardButton("🙃 Средний (1 шт)", callback_data="style_medium")],
            [InlineKeyboardButton("🧠 Сильный PRO (2 шт)", callback_data="style_strong")],
        ])
        await msg.edit_text(f"Вот что я вижу:\n\n{text[:500]}...\n\nКак будем решать?", reply_markup=kb)
    except Exception:
        await msg.edit_text("Фото не читается. Сделай фотку почетче!")

def main():
    init_db()
    threading.Thread(target=run_web, daemon=True).start()

    app = Application.builder().token(TELEGRAM_TOKEN).build()
    
    # Добавляем ежедневную рассылку в 7:00 МСК (будни)
    job_queue = app.job_queue
    if job_queue:
        morning_time = time(hour=7, minute=0, tzinfo=MSK_TZ)
        job_queue.run_daily(
            send_morning_message, 
            time=morning_time, 
            days=(0, 1, 2, 3, 4) # Пн, Вт, Ср, Чт, Пт
        )

    app.add_handler(CommandHandler("start", start))
    app.add_handler(CommandHandler("admin", admin_command))
    app.add_handler(CommandHandler("create_promo", create_promo_command))
    
    app.add_handler(CallbackQueryHandler(button_callback))
    app.add_handler(PreCheckoutQueryHandler(precheckout_callback))
    app.add_handler(MessageHandler(filters.SUCCESSFUL_PAYMENT, successful_payment))
    
    app.add_handler(MessageHandler(filters.TEXT & ~filters.COMMAND, handle_text))
    app.add_handler(MessageHandler(filters.PHOTO, handle_photo))

    logger.info("Бот запущен и готов к труду!")
    app.run_polling()

if __name__ == "__main__":
    main()
