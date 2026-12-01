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
import json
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
logging.basicConfig(format="%(asctime)s - %(name)s - %(levelname)s - %(message)s", level=logging.INFO)
logger = logging.getLogger("gdz_bot")

def clean_env(value: Optional[str]) -> str:
    if not value: return ""
    return "".join(ch for ch in value.strip() if ch.isprintable() and ch not in "\r\n\t")

TELEGRAM_TOKEN = clean_env(os.getenv("TELEGRAM_TOKEN"))
GEMINI_API_KEY = clean_env(os.getenv("GEMINI_API_KEY"))
ADMIN_ID_RAW = clean_env(os.getenv("ADMIN_ID"))
GEMINI_MODEL = clean_env(os.getenv("GEMINI_MODEL")) or "gemini-2.0-flash"
DB_PATH = os.getenv("DB_PATH", "users.db").strip() or "users.db"
BOT_NAME = "Гоша"
WATERMARK_NAME = "ГДЗ-Помощник"

FREE_DAILY_LIMIT = 2
MSK_TZ = timezone(timedelta(hours=3))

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

MORNING_PHRASES = [
    f"☀️ Доброе утро! Это {BOT_NAME}. Просыпайся! Если сегодня контроша — не паникуй, у меня есть решения. 😉",
    f"☕ Вставай! Это {BOT_NAME}. Кофе не налью, но домашку решу. Заглядывай в меню, если училка зверствует.",
    f"🚀 Утро добрым не бывает, но со мной ты сдашь всё вовремя. Что там у нас по списку?",
    f"😴 Просыпайся, соня! Пока ты спал, я прокачал свои нейросети. Скидывай задания, не парься.",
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
    if city_name in cities_lower: return RUSSIAN_CITIES[cities_lower.index(city_name)]
    matches = difflib.get_close_matches(city_name, cities_lower, n=1, cutoff=0.8)
    if matches: return RUSSIAN_CITIES[cities_lower.index(matches[0])]
    return None

def validate_class(class_name: str) -> Optional[str]:
    class_name = class_name.strip().upper().replace(" ", "")
    match = re.match(r'^(1[0-1]|[1-9])([А-Д]|[A-D])$', class_name)
    if match:
        num, letter = match.group(1), match.group(2)
        if letter in 'ABCD': letter = {'A':'А', 'B':'Б', 'C':'В', 'D':'Г'}.get(letter, letter)
        return f"{num}{letter}"
    return None

# -------------------- ОЧИСТКА ТЕКСТА --------------------
def clean_ai_text(text):
    """Убирает Markdown, HTML и LaTeX, оставляя чистый текст для чата."""
    text = re.sub(r'<[^>]+>', '', text)  # HTML
    text = re.sub(r'\\[a-zA-Z]+', '', text)  # LaTeX команды
    text = text.replace('$', '')  # LaTeX математика
    text = text.replace('**', '').replace('*', '')  # Жирный шрифт Markdown
    text = re.sub(r'^#{1,6}\s*', '', text, flags=re.MULTILINE)  # Заголовки
    text = re.sub(r'_([^_]+)_', r'\1', text)  # Подчеркивания (в чате они не нужны)
    text = re.sub(r'\[([а-яА-ЯёЁa-zA-Z\s\.]+)\]', r'\1', text)  # Квадратные скобки частей речи
    text = re.sub(r'\n{3,}', '\n\n', text)  # Лишние переносы строк
    return text.strip()

# -------------------- НЕЙРО-ХУДОЖНИК --------------------
def get_handwriting_font(size=32):
    # Используем стандартный шрифт Linux, который 100% поддерживает кириллицу
    font_path = "/usr/share/fonts/truetype/dejavu/DejaVuSans.ttf"
    try:
        return ImageFont.truetype(font_path, size)
    except:
        try:
            return ImageFont.truetype("DejaVuSans.ttf", size)
        except:
            return ImageFont.load_default()

def create_notebook_image(text, is_math=True, watermark=WATERMARK_NAME):
    width, height = 1000, 1400
    img = Image.new('RGB', (width, height), color=(255, 255, 255))
    draw = ImageDraw.Draw(img)
    
    if is_math:
        for x in range(0, width, 25): draw.line([(x, 0), (x, height)], fill=(200, 200, 255), width=1)
        for y in range(0, height, 25): draw.line([(0, y), (width, y)], fill=(200, 200, 255), width=1)
    else:
        for y in range(50, height, 40): draw.line([(0, y), (width, y)], fill=(200, 220, 200), width=1)
        draw.line([(80, 0), (80, height)], fill=(255, 150, 150), width=2)
        
    font_main = get_handwriting_font(32)
    font_small = get_handwriting_font(20)
    font_math = get_handwriting_font(28)

    wm_font = get_handwriting_font(24)
    wm_text = f"Решено в {watermark}"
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
        if y > height - 100: break
        x = margin_x
        # Ищем дроби, подчеркивания и подписи
        tokens = re.split(r'(\[[^\[\]]+?/[^\[\]]+?\]|_[^_]+_|\[[а-яА-ЯёЁa-zA-Z\s\.]+\]|\s+)', line)
        
        for token in tokens:
            if not token: continue
                
            # ДРОБИ
            if token.startswith('[') and token.endswith(']') and '/' in token:
                frac = token[1:-1]
                if '/' in frac:
                    num, den = frac.split('/', 1)
                    w_num = draw.textbbox((0, 0), num, font=font_math)[2]
                    w_den = draw.textbbox((0, 0), den, font=font_math)[2]
                    token_width = max(w_num, w_den) + 10
                    if x + token_width > width - 50: y += line_height; x = margin_x
                    
                    draw.text((x + (token_width - w_num)/2, y - 12), num, font=font_math, fill=(0, 0, 100))
                    draw.line([(x, y + 20), (x + token_width, y + 20)], fill=(0, 0, 100), width=2)
                    draw.text((x + (token_width - w_den)/2, y + 22), den, font=font_math, fill=(0, 0, 100))
                    x += token_width + 5
                else:
                    draw.text((x, y), token, font=font_math, fill=(0, 0, 100))
                    x += draw.textbbox((0, 0), token, font=font_math)[2]

            # ПОДЧЕРКИВАНИЯ (_слово_)
            elif token.startswith('_') and token.endswith('_') and len(token) > 2:
                word = token[1:-1]
                w = draw.textbbox((0, 0), word, font=font_main)[2]
                h = draw.textbbox((0, 0), word, font=font_main)[3]
                if x + w > width - 50: y += line_height; x = margin_x
                draw.text((x, y), word, font=font_main, fill=(0, 0, 100))
                draw.line([(x, y + h + 8), (x + w, y + h + 8)], fill=(0, 0, 100), width=2)
                x += w

            # ПОДПИСИ ([сущ.])
            elif token.startswith('[') and token.endswith(']') and '/' not in token:
                label = token[1:-1]
                w = draw.textbbox((0, 0), label, font=font_small)[2]
                if x + w > width - 50: y += line_height; x = margin_x
                draw.text((x, y - 15), label, font=font_small, fill=(200, 0, 0))
                x += w + 5
                
            # ОБЫЧНЫЙ ТЕКСТ
            else:
                current_x = x
                for char in token:
                    font = font_math if char in "△∠∥°²³" else font_main
                    w = draw.textbbox((0, 0), char, font=font)[2]
                    if current_x + w > width - 50: y += line_height; current_x = margin_x
                    draw.text((current_x, y), char, font=font, fill=(0, 0, 100))
                    current_x += w
                x = current_x
        y += line_height
        
    bio = io.BytesIO()
    bio.name = 'notebook.png'
    img.save(bio, 'PNG')
    bio.seek(0)
    return bio

# -------------------- WEB & DB --------------------
web_app = Flask(__name__)
@web_app.route("/")
def home(): return "GDZ bot is running", 200

def run_web():
    port = int(os.getenv("PORT", "8080"))
    web_app.run(host="0.0.0.0", port=port, use_reloader=False)

@contextmanager
def db_connect():
    conn = sqlite3.connect(DB_PATH, timeout=30)
    conn.execute("PRAGMA busy_timeout = 30000")
    conn.execute("PRAGMA foreign_keys = ON")
    try:
        yield conn; conn.commit()
    except Exception:
        conn.rollback(); raise
    finally:
        conn.close()

def init_db():
    folder = os.path.dirname(DB_PATH)
    if folder: os.makedirs(folder, exist_ok=True)
    with db_connect() as conn:
        conn.execute("""
            CREATE TABLE IF NOT EXISTS users (
                user_id INTEGER PRIMARY KEY, region TEXT DEFAULT '', school TEXT DEFAULT '',
                class_name TEXT DEFAULT '', bonus_requests INTEGER DEFAULT 0,
                registration_step TEXT DEFAULT '', sub_expires_at TEXT DEFAULT NULL, sub_type TEXT DEFAULT NULL,
                nickname TEXT DEFAULT ''
            )
        """)
        columns = {row[1] for row in conn.execute("PRAGMA table_info(users)")}
        if "registration_step" not in columns: conn.execute("ALTER TABLE users ADD COLUMN registration_step TEXT DEFAULT ''")
        if "bonus_requests" not in columns: conn.execute("ALTER TABLE users ADD COLUMN bonus_requests INTEGER DEFAULT 0")
        if "sub_expires_at" not in columns: conn.execute("ALTER TABLE users ADD COLUMN sub_expires_at TEXT DEFAULT NULL")
        if "sub_type" not in columns: conn.execute("ALTER TABLE users ADD COLUMN sub_type TEXT DEFAULT NULL")
        if "nickname" not in columns: conn.execute("ALTER TABLE users ADD COLUMN nickname TEXT DEFAULT ''")

        conn.execute("""
            CREATE TABLE IF NOT EXISTS user_works (
                id INTEGER PRIMARY KEY AUTOINCREMENT, user_id INTEGER NOT NULL,
                subject TEXT NOT NULL, work_type TEXT NOT NULL, photo_file_id TEXT NOT NULL
            )
        """)
        conn.execute("CREATE TABLE IF NOT EXISTS promos (code TEXT PRIMARY KEY, uses_left INTEGER NOT NULL, bonus_amount INTEGER NOT NULL, expires_at TEXT DEFAULT NULL)")
        conn.execute("CREATE TABLE IF NOT EXISTS promo_uses (user_id INTEGER NOT NULL, code TEXT NOT NULL, redeemed_at TEXT DEFAULT CURRENT_TIMESTAMP, PRIMARY KEY (user_id, code))")
        conn.execute("CREATE TABLE IF NOT EXISTS daily_usage (user_id INTEGER NOT NULL, usage_date TEXT NOT NULL, request_count INTEGER NOT NULL DEFAULT 0, PRIMARY KEY (user_id, usage_date))")
        conn.execute("CREATE TABLE IF NOT EXISTS shop_packages (package_id TEXT PRIMARY KEY, title TEXT NOT NULL, amount INTEGER NOT NULL, stars INTEGER NOT NULL, active INTEGER NOT NULL DEFAULT 1)")
        conn.execute("CREATE TABLE IF NOT EXISTS star_payments (id INTEGER PRIMARY KEY AUTOINCREMENT, user_id INTEGER NOT NULL, package_id TEXT NOT NULL, stars INTEGER NOT NULL, created_at TEXT DEFAULT CURRENT_TIMESTAMP)")
        
        conn.execute("DELETE FROM shop_packages")
        for package_id, package in DEFAULT_PACKAGES.items():
            conn.execute("INSERT OR REPLACE INTO shop_packages (package_id, title, amount, stars) VALUES (?, ?, ?, ?)", (package_id, package["title"], package["amount"], package["stars"]))
        conn.execute("INSERT OR IGNORE INTO promos (code, uses_left, bonus_amount) VALUES ('SLEEP', 25, 15)")

def get_user(user_id: int):
    with db_connect() as conn:
        return conn.execute("SELECT region, school, class_name, bonus_requests, registration_step, sub_expires_at, sub_type, nickname FROM users WHERE user_id = ?", (user_id,)).fetchone()

def get_all_registered_users():
    with db_connect() as conn:
        return [row[0] for row in conn.execute("SELECT user_id FROM users WHERE registration_step = ''").fetchall()]

def get_user_works(user_id: int):
    with db_connect() as conn:
        return conn.execute("SELECT id, subject, work_type FROM user_works WHERE user_id=? ORDER BY id DESC", (user_id,)).fetchall()

def add_user_work(user_id: int, subject: str, work_type: str, photo_file_id: str):
    with db_connect() as conn:
        conn.execute("INSERT INTO user_works (user_id, subject, work_type, photo_file_id) VALUES (?, ?, ?, ?)", (user_id, subject, work_type, photo_file_id))

def ensure_user(user_id: int):
    with db_connect() as conn: conn.execute("INSERT OR IGNORE INTO users (user_id) VALUES (?)", (user_id,))

def update_registration(user_id: int, field: str, value: str, next_step: str):
    with db_connect() as conn: conn.execute(f"UPDATE users SET {field} = ?, registration_step = ? WHERE user_id = ?", (value[:100], next_step, user_id))

def finish_registration(user_id: int):
    with db_connect() as conn: conn.execute("UPDATE users SET registration_step = '' WHERE user_id = ?", (user_id,))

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
    # Безлимит для админа
    if user_id == ADMIN_ID: return True, "OK"

    today = date.today().isoformat()
    with db_connect() as conn:
        conn.execute("BEGIN IMMEDIATE")
        row = conn.execute("SELECT bonus_requests, sub_expires_at, sub_type FROM users WHERE user_id=?", (user_id,)).fetchone()
        if not row: return False, "Сначала настрой профиль."
        bonus, sub_exp, sub_type = row
        
        if bonus >= 999999: return True, "OK"

        if sub_exp and datetime.now() < datetime.fromisoformat(sub_exp):
            if sub_type == "sub_1m_15":
                used = get_daily_used(user_id)
                if used >= 15: return False, "Дневной лимит по подписке исчерпан."
                conn.execute("INSERT INTO daily_usage (user_id, usage_date, request_count) VALUES (?, ?, 1) ON CONFLICT(user_id, usage_date) DO UPDATE SET request_count=request_count+1", (user_id, today))
                return True, "OK"
            return True, "OK (Безлимит)"

        if bonus >= cost:
            conn.execute("UPDATE users SET bonus_requests=bonus_requests-? WHERE user_id=?", (cost, user_id))
            return True, "OK"

        used = get_daily_used(user_id)
        if used + cost > FREE_DAILY_LIMIT: return False, f"Лимит. Осталось: {max(0, FREE_DAILY_LIMIT - used)}."
            
        conn.execute("INSERT INTO daily_usage (user_id, usage_date, request_count) VALUES (?, ?, ?) ON CONFLICT(user_id, usage_date) DO UPDATE SET request_count=request_count+?", (user_id, today, cost, cost))
        return True, "OK"

def redeem_promo(user_id: int, code: str):
    code = code.strip().upper()
    with db_connect() as conn:
        conn.execute("BEGIN IMMEDIATE")
        promo = conn.execute("SELECT uses_left, bonus_amount FROM promos WHERE code=?", (code,)).fetchone()
        if not promo or promo[0] <= 0: return False, "Промокод не найден или закончился."
        if conn.execute("SELECT 1 FROM promo_uses WHERE user_id=? AND code=?", (user_id, code)).fetchone(): return False, "Ты уже активировал этот промокод."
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

# -------------------- GEMINI (УМНЫЙ СИНДИКАТ) --------------------
async def generate_content(contents, system_instruction=None):
    if client is None: raise RuntimeError("Нет GEMINI_API_KEY.")
    for attempt in range(3):
        try:
            response = await client.aio.models.generate_content(
                model=GEMINI_MODEL, contents=contents,
                config=types.GenerateContentConfig(temperature=0.4, system_instruction=system_instruction),
            )
            if not response.text: raise RuntimeError("Пустой ответ.")
            return response.text.strip()
        except Exception as e:
            if "429" in str(e) or "503" in str(e):
                await asyncio.sleep(2); continue
            raise e

async def smart_solve(task, level, name):
    """Алгоритм тройной проверки (как Алиса, DeepSeek и Учитель)"""
    
    # 1. Первичное решение (как отличник)
    prompt_1 = (
        f"Ты — школьник по имени {name}. Уровень: {level}.\n"
        "ТВОЯ ГЛАВНАЯ ЗАДАЧА — РЕШИТЬ ЗАДАНИЕ (упростить, найти значение, сократить). НЕ ПРОСТО ПЕРЕПИСЫВАЙ ЕГО!\n"
        "Без воды. Сразу к делу. Если это математика, пиши дроби как [12/6].\n"
        "Если русский язык, пиши чистый текст."
    )
    answer_1 = await generate_content(f"Задание: {task}", prompt_1)
    
    # 2. Проверка и переписывание (как Алиса AI — понятным языком)
    prompt_2 = (
        "Ты — лучший репетитор (как Алиса AI или ChatGPT). Твоя задача — проверить решение и сделать его МАКСИМАЛЬНО ПОНЯТНЫМ.\n"
        f"Вот исходное задание: {task}\n"
        f"Вот черновое решение: {answer_1}\n\n"
        "Правила:\n"
        "1. Если в решении есть ошибка — исправь её.\n"
        "2. Оформи текст так, чтобы было приятно читать (списки, абзацы).\n"
        "3. Если это математика, дроби оставь в формате [12/6].\n"
        "4. Если это сочинение (письмо), проверь, чтобы были вступление, основная часть и концовка. Если чего-то нет — допиши.\n"
        "5. Выведи ТОЛЬКО финальный понятный текст, без лишних объяснений."
    )
    final_answer = await generate_content(prompt_2)
    
    return clean_ai_text(final_answer)

# -------------------- UI --------------------
def main_menu_keyboard(user_id: int):
    keyboard = [
        [InlineKeyboardButton("🚀 Решить задание", callback_data="menu_solve")],
        [InlineKeyboardButton("💬 Поболтать с Гошей", callback_data="menu_chat")],
        [InlineKeyboardButton("👤 Мой профиль", callback_data="menu_profile"), InlineKeyboardButton("💎 Баланс", callback_data="menu_balance")],
        [InlineKeyboardButton("🛒 Магазин", callback_data="shop_open"), InlineKeyboardButton("🎁 Промокод", callback_data="menu_promo")],
        [InlineKeyboardButton("📂 Мои работы (стиль)", callback_data="menu_works"), InlineKeyboardButton("🤖 О боте", callback_data="menu_about")],
        [InlineKeyboardButton("🆘 Поддержка", callback_data="menu_support")],
    ]
    if user_id == ADMIN_ID:
        keyboard.append([InlineKeyboardButton("👑 Админ-панель", callback_data="admin_panel")])
    return InlineKeyboardMarkup(keyboard)

def profile_keyboard():
    return InlineKeyboardMarkup([
        [InlineKeyboardButton("✏️ Изменить город", callback_data="edit_city"), InlineKeyboardButton("✏️ Изменить класс", callback_data="edit_class")],
        [InlineKeyboardButton("✏️ Изменить школу", callback_data="edit_school")],
        [InlineKeyboardButton("📂 Мои работы (стиль)", callback_data="menu_works")],
        [InlineKeyboardButton("⬅️ На главную", callback_data="menu_home")],
    ])

def shop_keyboard():
    rows = []
    for package_id, package in get_packages().items():
        rows.append([InlineKeyboardButton(f"{package['title']} — {package['stars']} ⭐", callback_data=f"buy:{package_id}")])
    rows.append([InlineKeyboardButton("⬅️ Назад", callback_data="menu_profile")])
    return InlineKeyboardMarkup(rows)

def balance_text(user_id: int, nickname: str):
    user = get_user(user_id)
    sub_info = "Нет активной"
    if user and user[5] and datetime.now() < datetime.fromisoformat(user[5]):
        sub_info = DEFAULT_PACKAGES.get(user[6], {}).get("title", "Активна")
    
    if user_id == ADMIN_ID or get_balance(user_id) >= 999999:
        limits = "♾ Безлимит (999999+)"
    else:
        limits = f"{get_balance(user_id)} шт."
        
    return (
        f"💎 {nickname}, твой баланс:\n\n🔥 Подписка: {sub_info}\n🪙 Куплено решений: {limits}\n"
        f"🎁 Бесплатных сегодня: {max(0, FREE_DAILY_LIMIT - get_daily_used(user_id))} из {FREE_DAILY_LIMIT}\n\n"
        "💡 Тарифы: Слабый/Средний = 1 шт. | Сильный PRO = 2 шт. | Листочек = 3 шт."
    )

# -------------------- BACKGROUND --------------------
async def send_morning_message(context: ContextTypes.DEFAULT_TYPE):
    users = get_all_registered_users()
    for user_id in users:
        try:
            kb = InlineKeyboardMarkup([[InlineKeyboardButton("🔥 Решить задачу", callback_data="menu_solve")], [InlineKeyboardButton("🛒 Купить пакет", callback_data="shop_open")]])
            user = get_user(user_id)
            name = user[7] if user and user[7] else "друг"
            phrase = random.choice(MORNING_PHRASES).replace("школьник", name)
            await context.bot.send_message(chat_id=user_id, text=phrase, reply_markup=kb)
            await asyncio.sleep(0.05)
        except Exception: pass

async def do_admin_broadcast(context: ContextTypes.DEFAULT_TYPE, text: str):
    users = get_all_registered_users()
    count = 0
    for user_id in users:
        try:
            await context.bot.send_message(chat_id=user_id, text=text)
            count += 1
            await asyncio.sleep(0.05)
        except Exception: pass
    if ADMIN_ID:
        await context.bot.send_message(chat_id=ADMIN_ID, text=f"✅ Рассылка завершена! Отправлено: {count} пользователям.")

# -------------------- HANDLERS --------------------
async def start(update: Update, context: ContextTypes.DEFAULT_TYPE):
    user_id = update.effective_user.id
    ensure_user(user_id)
    user = get_user(user_id)
    context.user_data.clear()
    
    if not user or user[4] or not user[0] or not user[2]:
        with db_connect() as conn: conn.execute("UPDATE users SET registration_step='nickname' WHERE user_id=?", (user_id,))
        await update.message.reply_text(f"👋 Здарова! Я {BOT_NAME}, твой карманный помощник по домахе.\n\nКак мне к тебе обращаться? (Напиши свое имя или ник):")
        return
    
    name = user[7] or "друг"
    await update.message.reply_text(f"👋 О, с возвращением, {name}! Выбирай, что будем делать:", reply_markup=main_menu_keyboard(user_id))

async def button_callback(update: Update, context: ContextTypes.DEFAULT_TYPE):
    query = update.callback_query
    await query.answer()
    data = query.data
    user_id = query.from_user.id
    user = get_user(user_id)
    name = user[7] if user and user[7] else "друг"

    context.user_data.pop('awaiting_promo', None)
    context.user_data.pop('awaiting_support', None)
    context.user_data.pop('admin_chat_mode', None)

    if data == "menu_home":
        await query.edit_message_text(f"Главное меню, {name}. Что делаем?", reply_markup=main_menu_keyboard(user_id))
        
    # --- АДМИНКА ИЗ ГЛАВНОГО МЕНЮ ---
    elif data == "admin_panel":
        if user_id != ADMIN_ID: return
        await query.edit_message_text("👑 Панель администратора:", reply_markup=InlineKeyboardMarkup([
            [InlineKeyboardButton("💬 Дать задачу Гоше", callback_data="admin_chat")],
            [InlineKeyboardButton("🎟 Промокоды", callback_data="admin_promos"), InlineKeyboardButton("🛍 Товары", callback_data="admin_packages")],
            [InlineKeyboardButton("💰 Выдать баланс", callback_data="admin_credit"), InlineKeyboardButton("♾ Выдать безлимит", callback_data="admin_unlimited")],
            [InlineKeyboardButton("📊 Статистика", callback_data="admin_stats")],
            [InlineKeyboardButton("⬅️ На главную", callback_data="menu_home")]
        ]))

    elif data == "admin_chat":
        await query.edit_message_text("💬 Напиши мне задачу или вопрос одним сообщением.\n\nНапример:\n`Сделай рассылку: Всем привет!`\n`Сколько у нас юзеров?`", parse_mode='Markdown')
        context.user_data['admin_chat_mode'] = True
    elif data == "admin_promos":
        await query.edit_message_text("Для создания промокода:\n`/create_promo КОД БОНУС АКТИВАЦИИ`", parse_mode='Markdown')
    elif data == "admin_packages":
        await query.edit_message_text("Отправь данные для нового товара (Название | Кол-во решений | Цена в звездах).\n\nПример:\n`Пакет 500 | 500 | 400`")
        context.user_data['admin_add_package'] = True
    elif data == "admin_stats":
        with db_connect() as conn:
            uc = conn.execute("SELECT COUNT(*) FROM users").fetchone()[0]
            pc = conn.execute("SELECT COUNT(*) FROM star_payments").fetchone()[0]
            rev = conn.execute("SELECT SUM(stars) FROM star_payments").fetchone()[0] or 0
        await query.edit_message_text(f"📊 Пользователей: {uc}\nПокупок: {pc}\nВыручка: {rev} ⭐", reply_markup=InlineKeyboardMarkup([[InlineKeyboardButton("⬅️ Назад", callback_data="admin_panel")]]))
    elif data == "admin_credit":
        await query.edit_message_text("Введи ID пользователя и количество решений через пробел.\n\nПример:\n`123456789 100`")
        context.user_data['admin_give_balance'] = True
    elif data == "admin_unlimited":
        await query.edit_message_text("Введи ID пользователя, которому нужно выдать БЕЗЛИМИТ (999999 решений).")
        context.user_data['admin_give_unlimited'] = True
        
    # --- ОСТАЛЬНОЕ МЕНЮ ---
    elif data == "menu_chat":
        await query.edit_message_text(f"💬 Я {BOT_NAME}, весь внимание! Спрашивай что угодно.")
        context.user_data['chat_mode'] = True
    elif data == "menu_profile":
        await query.edit_message_text(f"👤 Твой профиль:\n\n🧑 Имя: {name}\n🌍 Город: {user[0] or 'не указан'}\n🏫 Школа: {user[1] or 'не указана'}\n🎓 Класс: {user[2] or 'не указан'}", reply_markup=profile_keyboard())
    elif data == "menu_balance":
        await query.edit_message_text(balance_text(user_id, name), reply_markup=main_menu_keyboard(user_id))
    elif data == "menu_promo":
        await query.edit_message_text("🎁 Введи промокод (или /cancel для отмены):")
        context.user_data['awaiting_promo'] = True
    elif data == "menu_solve":
        context.user_data['chat_mode'] = False
        await query.edit_message_text("📸 Кидай фото или текст задания.")
    elif data == "menu_support":
        await query.edit_message_text("🆘 Опиши проблему одним сообщением. Я передам админу.")
        context.user_data['awaiting_support'] = True
    elif data == "menu_about":
        await query.edit_message_text(f"🤖 **Обо мне:**\nМеня зовут {BOT_NAME}. Я решаю домашки, пишу сочинения и рисую на листочках.\n\n✅ **Умею:** Решать задачи, оформлять как в тетради.\n💬 **Поболтать:** Спроси как у меня дела!", parse_mode='Markdown')
    elif data == "shop_open":
        await query.edit_message_text("🛒 Магазин решений:", reply_markup=shop_keyboard())
    elif data.startswith("buy:"):
        package_id = data.split(":")[1]
        package = get_package(package_id)
        if package:
            await context.bot.send_invoice(chat_id=user_id, title=package["title"], description="Покупка", payload=f"gdz:{package_id}", provider_token="", currency="XTR", prices=[LabeledPrice(label=package["title"], amount=package["stars"])])
            await query.edit_message_text("💳 Счёт отправлен в чат!")
    elif data == "menu_works":
        works = get_user_works(user_id)
        text = "📂 Твои сохраненные работы:\n\n" + ("Пока пусто." if not works else "\n".join([f"• {w[1]} ({w[2]})" for w in works]))
        kb = InlineKeyboardMarkup([[InlineKeyboardButton("➕ Добавить работу", callback_data="work_add")], [InlineKeyboardButton("⬅️ Назад", callback_data="menu_profile")]])
        await query.edit_message_text(text, reply_markup=kb)
    elif data == "work_add":
        await query.edit_message_text("Напиши название предмета (например, Алгебра):")
        context.user_data['work_step'] = 'subject'
    elif data == "edit_city":
        context.user_data['editing_profile'] = 'region'
        await query.edit_message_text("Напиши свой новый город:")
    elif data == "edit_class":
        context.user_data['editing_profile'] = 'class_name'
        await query.edit_message_text("Напиши свой новый класс (например, 9А):")
    elif data == "edit_school":
        context.user_data['editing_profile'] = 'school'
        await query.edit_message_text("Напиши свою школу:")
    elif data.startswith("style_"):
        context.user_data['chat_mode'] = False
        task = context.user_data.get("current_task")
        if not task: await query.edit_message_text("Задание потерялось. Отправь заново."); return
        
        cost = 2 if data == "style_strong" else 1
        allowed, msg = consume_request(user_id, cost)
        if not allowed: await query.edit_message_text(f"❌ {msg}", reply_markup=shop_keyboard()); return

        await query.edit_message_text("⏳ Решаю в 3 этапа (как Алиса, DeepSeek и Учитель)...")
        level = {"style_weak": "слабый", "style_medium": "средний", "style_strong": "сильный"}.get(data, "средний")
        is_math = any(k in task.lower() for k in ["дробь", "уравнени", "x", "y", "треугольник", "∠", "sin", "cos", "клетк"])
        
        try:
            final_answer = await smart_solve(task, level, name)
            if is_math: final_answer = f"(ВНИМАНИЕ! ² И ³ — СТЕПЕНИ, ДРОБИ ЧЕРЕЗ /)\n\n{final_answer}"

            context.user_data["last_solution"] = final_answer
            kb = InlineKeyboardMarkup([[InlineKeyboardButton("🖼 На листок: Клетка (-3)", callback_data="draw_grid")], [InlineKeyboardButton("🖼 На листок: Линейка (-3)", callback_data="draw_lines")]])
            chunks = [final_answer[i:i + 3900] for i in range(0, len(final_answer), 3900)]
            await query.message.edit_text(chunks[0], reply_markup=kb)
            for chunk in chunks[1:]: await query.message.reply_text(chunk)
        except Exception as e:
            await query.message.edit_text("Ошибка ИИ. Попробуй еще раз.")
    elif data in ["draw_grid", "draw_lines"]:
        solution = context.user_data.get("last_solution")
        if not solution: await query.answer("Сначала реши текстом.", show_alert=True); return
        allowed, msg = consume_request(user_id, 3)
        if not allowed: await query.message.reply_text(f"❌ {msg}"); return

        await query.message.reply_text("🖌 Рисую...")
        clean_sol = solution.replace("(ВНИМАНИЕ! ² И ³ — СТЕПЕНИ, ДРОБИ ЧЕРЕЗ /)", "")
        
        if data == "draw_lines":
            try:
                prompt = f"Оформи этот текст для тетради. Подчеркни главные члены предложения (_слово_) и подпиши части речи ([сущ.]). Текст:\n{clean_sol}"
                clean_sol = await generate_content(prompt, "Ты оформитель текста.")
            except: pass

        try:
            loop = asyncio.get_event_loop()
            img_io = await loop.run_in_executor(None, create_notebook_image, clean_sol, data == "draw_grid", WATERMARK_NAME)
            await query.message.reply_photo(photo=InputFile(img_io, filename="notebook.png"), caption="Держи! Перепиши своей рукой 😉")
        except Exception: await query.message.reply_text("Не удалось нарисовать.")

async def precheckout_callback(update: Update, context: ContextTypes.DEFAULT_TYPE): await update.pre_checkout_query.answer(ok=True)

async def successful_payment(update: Update, context: ContextTypes.DEFAULT_TYPE):
    payment = update.message.successful_payment; user_id = update.effective_user.id
    package_id = payment.invoice_payload.removeprefix("gdz:"); package = get_package(package_id)
    if package_id.startswith("sub_"):
        days = 30 if "1m" in package_id else (90 if "3m" in package_id else 180)
        expires = (datetime.now() + timedelta(days=days)).isoformat()
        with db_connect() as conn: conn.execute("UPDATE users SET sub_expires_at=?, sub_type=? WHERE user_id=?", (expires, package_id, user_id))
        await update.message.reply_text(f"✅ Огонь! Подписка активирована.", reply_markup=main_menu_keyboard(user_id))
    else:
        with db_connect() as conn: conn.execute("UPDATE users SET bonus_requests=bonus_requests+? WHERE user_id=?", (package["amount"], user_id))
        await update.message.reply_text(f"✅ Оплата прошла! Начислил {package['amount']} решений.", reply_markup=main_menu_keyboard(user_id))

async def admin_command(update: Update, context: ContextTypes.DEFAULT_TYPE):
    if update.effective_user.id != ADMIN_ID: return
    context.user_data.clear()
    await update.message.reply_text("👑 Панель администратора:", reply_markup=InlineKeyboardMarkup([
        [InlineKeyboardButton("💬 Дать задачу Гоше", callback_data="admin_chat")],
        [InlineKeyboardButton("🎟 Промокоды", callback_data="admin_promos"), InlineKeyboardButton("🛍 Товары", callback_data="admin_packages")],
        [InlineKeyboardButton("💰 Выдать баланс", callback_data="admin_credit"), InlineKeyboardButton("♾ Выдать безлимит", callback_data="admin_unlimited")],
        [InlineKeyboardButton("📊 Статистика", callback_data="admin_stats")]
    ]))

async def create_promo_command(update: Update, context: ContextTypes.DEFAULT_TYPE):
    if update.effective_user.id != ADMIN_ID: return
    try:
        code, bonus, uses = context.args[0].upper(), int(context.args[1]), int(context.args[2])
        with db_connect() as conn: conn.execute("INSERT OR REPLACE INTO promos (code, uses_left, bonus_amount) VALUES (?, ?, ?)", (code, uses, bonus))
        await update.message.reply_text(f"✅ Промокод {code} создан.")
    except: await update.message.reply_text("Формат: /create_promo КОД БОНУС АКТИВАЦИИ")

async def cancel_command(update: Update, context: ContextTypes.DEFAULT_TYPE):
    context.user_data.clear()
    await update.message.reply_text("Действие отменено.", reply_markup=main_menu_keyboard(update.effective_user.id))

async def handle_text(update: Update, context: ContextTypes.DEFAULT_TYPE):
    user_id = update.effective_user.id
    user = get_user(user_id)
    text = update.message.text.strip()

    # --- АДМИН ЗАДАЧИ ---
    if user_id == ADMIN_ID:
        if context.user_data.get('admin_chat_mode'):
            context.user_data['admin_chat_mode'] = False
            await update.message.reply_text("🧠 Анализирую твою задачу...")
            
            admin_prompt = (
                "Ты — Гоша, умный ИИ-ассистент администратора телеграм-бота. Твой создатель (админ) пишет тебе задачу.\n"
                "Тебе нужно проанализировать его сообщение и вернуть СТРОГО JSON (без ```json и т.д.):\n"
                '1. Если он просит сделать рассылку: {"action": "broadcast", "text": "Текст рассылки"}\n'
                '2. Если он спрашивает про статистику/пользователей/выручку: {"action": "stats"}\n'
                '3. Если он задает любой другой вопрос: {"action": "reply", "text": "Твой ответ"}\n'
            )
            
            try:
                ai_response = await generate_content(text, admin_prompt)
                ai_response = ai_response.replace("```json", "").replace("```", "").strip()
                data = json.loads(ai_response)
                
                if data.get("action") == "broadcast":
                    await update.message.reply_text(f"🚀 Запускаю рассылку:\n\n{data.get('text')}")
                    asyncio.create_task(do_admin_broadcast(context, data.get('text')))
                elif data.get("action") == "stats":
                    with db_connect() as conn:
                        uc = conn.execute("SELECT COUNT(*) FROM users").fetchone()[0]
                        pc = conn.execute("SELECT COUNT(*) FROM star_payments").fetchone()[0]
                        rev = conn.execute("SELECT SUM(stars) FROM star_payments").fetchone()[0] or 0
                    await update.message.reply_text(f"📊 Твоя статистика, босс:\n\n👥 Пользователей: {uc}\n💳 Покупок: {pc}\n💰 Выручка: {rev} ⭐")
                else:
                    await update.message.reply_text(f"🤖 {data.get('text', 'Я тебя понял.')}")
            except Exception as e:
                await update.message.reply_text(f"❌ Не смог распарсить задачу. Ошибка: {e}")
            return

        if context.user_data.get('admin_add_package'):
            context.user_data['admin_add_package'] = False
            try:
                parts = text.split('|')
                title = parts[0].strip()
                amount = int(parts[1].strip())
                stars = int(parts[2].strip())
                pkg_id = f"custom_{uuid.uuid4().hex[:6]}"
                with db_connect() as conn:
                    conn.execute("INSERT INTO shop_packages (package_id, title, amount, stars) VALUES (?, ?, ?, ?)", (pkg_id, title, amount, stars))
                await update.message.reply_text(f"✅ Товар '{title}' добавлен в магазин!")
            except:
                await update.message.reply_text("❌ Ошибка формата. Попробуй: `Название | 100 | 50`")
            return

        if context.user_data.get('admin_give_balance'):
            context.user_data['admin_give_balance'] = False
            try:
                target_id, amount = map(int, text.split())
                with db_connect() as conn:
                    conn.execute("UPDATE users SET bonus_requests=bonus_requests+? WHERE user_id=?", (amount, target_id))
                await update.message.reply_text(f"✅ Пользователю {target_id} начислено {amount} решений.")
            except:
                await update.message.reply_text("❌ Ошибка. Формат: `ID Количество`")
            return

        if context.user_data.get('admin_give_unlimited'):
            context.user_data['admin_give_unlimited'] = False
            try:
                target_id = int(text)
                with db_connect() as conn:
                    conn.execute("UPDATE users SET bonus_requests=999999 WHERE user_id=?", (target_id,))
                await update.message.reply_text(f"✅ Пользователю {target_id} выдан БЕЗЛИМИТ (999999).")
            except:
                await update.message.reply_text("❌ Ошибка. Введи только числовой ID.")
            return

    # РЕДАКТИРОВАНИЕ ПРОФИЛЯ
    if context.user_data.get('editing_profile'):
        field = context.user_data.pop('editing_profile')
        if field == 'region':
            city = validate_city(text)
            if city:
                update_registration(user_id, 'region', city, user[4] if user else '')
                await update.message.reply_text(f"✅ Город изменен на {city}.", reply_markup=main_menu_keyboard(user_id))
            else: await update.message.reply_text("Город не распознан. Попробуй ещё раз:")
        elif field == 'class_name':
            cls = validate_class(text)
            if cls:
                update_registration(user_id, 'class_name', cls, user[4] if user else '')
                await update.message.reply_text(f"✅ Класс изменен на {cls}.", reply_markup=main_menu_keyboard(user_id))
            else: await update.message.reply_text("Неверный формат. Напиши, например, 9А:")
        elif field == 'school':
            update_registration(user_id, 'school', text, user[4] if user else '')
            await update.message.reply_text(f"✅ Школа изменена на {text}.", reply_markup=main_menu_keyboard(user_id))
        return

    # РЕГИСТРАЦИЯ
    if user and user[4]:
        if user[4] == 'nickname':
            update_registration(user_id, 'nickname', text, 'region')
            await update.message.reply_text(f"Приятно познакомиться, {text}! 🌍 В каком городе живешь? (например, Москва):")
        elif user[4] == 'region':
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
                name = get_user(user_id)[7]
                await update.message.reply_text(f"✅ Профиль настроен, {name}!", reply_markup=main_menu_keyboard(user_id))
            else: await update.message.reply_text("Неверный формат. Напиши, например, 9А:")
        return

    # ПРОМО И ПОДДЕРЖКА
    if context.user_data.get('awaiting_promo'):
        context.user_data['awaiting_promo'] = False
        ok, msg = redeem_promo(user_id, text)
        await update.message.reply_text(("🎉 " if ok else "❌ ") + msg, reply_markup=main_menu_keyboard(user_id)); return

    if context.user_data.get('awaiting_support'):
        context.user_data['awaiting_support'] = False
        if ADMIN_ID: await context.bot.send_message(ADMIN_ID, f"🆘 Вопрос от {user_id}: {text}")
        await update.message.reply_text("✅ Вопрос отправлен админу.", reply_markup=main_menu_keyboard(user_id)); return

    if context.user_data.get('work_step') == 'subject':
        context.user_data['work_subject'] = text
        context.user_data['work_step'] = 'photo'
        await update.message.reply_text("Отправь фото этой работы:"); return

    # БОЛТОВНЯ ИЛИ ЗАДАЧА
    name = user[7] if user and user[7] else "друг"
    chat_keywords = ["привет", "как дела", "как жизнь", "что делаешь", "как настроение", "спасибо", "ты кто", "как тебя зовут", "гоша"]
    is_greeting = any(kw in text.lower() for kw in chat_keywords)
    
    if context.user_data.get('chat_mode') or is_greeting:
        context.user_data['chat_mode'] = False
        chat_prompt = (
            f"Ты — {BOT_NAME}, крутой, позитивный и немного дерзкий школьный ИИ-помощник. Твоего собеседника зовут {name}.\n"
            "Ты помогаешь с домашкой, но сейчас с тобой просто болтают. Ответь дружелюбно, с юмором, по-пацански (но без мата).\n"
            "Если тебя спрашивают про дела, расскажи, что 'решаешь домашки 24/7 и кайфуешь'. Будь краток (1-3 предложения)."
        )
        try:
            response = await generate_content(text, chat_prompt)
            await update.message.reply_text(response, reply_markup=main_menu_keyboard(user_id))
        except:
            await update.message.reply_text("Чет меня переклинило. Давай еще раз?", reply_markup=main_menu_keyboard(user_id))
        return

    context.user_data['current_task'] = text
    kb = InlineKeyboardMarkup([
        [InlineKeyboardButton("😴 Слабый (1 шт)", callback_data="style_weak")],
        [InlineKeyboardButton("🙃 Средний (1 шт)", callback_data="style_medium")],
        [InlineKeyboardButton("🧠 Сильный PRO (2 шт)", callback_data="style_strong")],
    ])
    await update.message.reply_text("Это задание? Выбери уровень решения:", reply_markup=kb)

async def handle_photo(update: Update, context: ContextTypes.DEFAULT_TYPE):
    user_id = update.effective_user.id
    user = get_user(user_id)
    
    if user and user[4]:
        await update.message.reply_text("Сначала закончи настройку профиля.")
        return

    if context.user_data.get('work_step') == 'photo':
        subject = context.user_data['work_subject']; photo = update.message.photo[-1]
        add_user_work(user_id, subject, "Фото", photo.file_id)
        context.user_data['work_step'] = None
        await update.message.reply_text("✅ Работа сохранена!", reply_markup=main_menu_keyboard(user_id)); return

    msg = await update.message.reply_text("👀 Смотрю на фото, распознаю...")
    try:
        photo = update.message.photo[-1]
        file = await context.bot.get_file(photo.file_id)
        file_bytes = bytes(await file.download_as_bytearray())
        
        task_hint = context.user_data.get('current_task', '')
        prompt = (
            "Распознай текст задания на изображении. Оформи текстом. Никакого LaTeX. Дроби [12/6].\n"
            f"Пользователь просил обратить внимание на: {task_hint}. Если видишь это задание на фото — распознай ТОЛЬКО его."
        )
        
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
    if app.job_queue:
        app.job_queue.run_daily(send_morning_message, time=time(hour=7, minute=0, tzinfo=MSK_TZ), days=(0, 1, 2, 3, 4))

    app.add_handler(CommandHandler("start", start))
    app.add_handler(CommandHandler("cancel", cancel_command))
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
