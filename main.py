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
import matplotlib
matplotlib.use('Agg')
import matplotlib.pyplot as plt

# =========================================================================================
# -------------------- CONFIGURATION --------------------
# =========================================================================================
logging.basicConfig(format="%(asctime)s - %(name)s - %(levelname)s - %(message)s", level=logging.INFO)
logger = logging.getLogger("gdz_bot_ultimate")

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
    f"☕ Вставай! Это {BOT_NAME}. Кофе не налью, но домашку решу.",
    f"🚀 Утро добрым не бывает, но со мной ты сдашь всё вовремя.",
    f"😴 Просыпайся, соня! Скидывай задания, не парься.",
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

# =========================================================================================
# -------------------- TEXT CLEANING --------------------
# =========================================================================================
def clean_ai_text(text):
    text = re.sub(r'^#{1,6}\s*', '', text, flags=re.MULTILINE)
    text = text.replace('***', '').replace('**', '')
    text = re.sub(r'<[^>]+>', '', text)
    text = text.replace('$', '')
    text = re.sub(r'\n{3,}', '\n\n', text)
    return text.strip()

def prepare_text_for_notebook(text):
    text = re.sub(r'^#{1,6}\s*', '', text, flags=re.MULTILINE)
    text = text.replace('***', '').replace('**', '')
    text = re.sub(r'(?i)^Шаг \d+.*?\.\s*', '', text, flags=re.MULTILINE)
    text = re.sub(r'(?i)^Комментарий:.*?\n', '', text)
    return text.strip()

# =========================================================================================
# -------------------- MATPLOTLIB IMAGE & PDF GENERATOR --------------------
# =========================================================================================
def create_math_file(text, watermark=WATERMARK_NAME, file_format='png'):
    """Генерирует либо PNG, либо PDF с идеальным решением."""
    lines = text.split('\n')
    fig, ax = plt.subplots(figsize=(8, 11), dpi=150)
    ax.set_facecolor('white')
    fig.patch.set_facecolor('white')
    ax.axis('off')
    
    for x in range(0, 20): ax.axvline(x, color='#e0e0ff', linewidth=0.5, zorder=1)
    for y in range(0, 30): ax.axhline(y, color='#e0e0ff', linewidth=0.5, zorder=1)
        
    x_pos = 1
    y_pos = 25
    line_height = 2.5
    
    for line in lines:
        if not line.strip():
            y_pos -= line_height
            continue
            
        if any(c in line for c in ['=', '+', '-', '/', '^', 'x', 'y', '\\']):
            try: 
                ax.text(x_pos, y_pos, f"${line}$", fontsize=14, va='top', ha='left', color='#000033', zorder=2, usetex=False)
            except: 
                ax.text(x_pos, y_pos, line, fontsize=12, va='top', ha='left', color='#000033', zorder=2)
        else: 
            ax.text(x_pos, y_pos, line, fontsize=12, va='top', ha='left', color='#000033', zorder=2)
        y_pos -= line_height
        
    ax.text(19, 1, f"Решено в {watermark}", fontsize=8, color='#b0b0b0', ha='right', va='bottom', zorder=3)
    
    bio = io.BytesIO()
    if file_format == 'pdf':
        plt.savefig(bio, format='pdf', bbox_inches='tight', pad_inches=0.5, facecolor='white')
        bio.name = 'Решение.pdf'
    else:
        plt.savefig(bio, format='png', bbox_inches='tight', pad_inches=0.5, facecolor='white')
        bio.name = 'Решение.png'
        
    plt.close(fig)
    bio.seek(0)
    return bio

# =========================================================================================
# -------------------- PIL IMAGE GENERATOR (ДЛЯ РУССКОГО) --------------------
# =========================================================================================
FONT_URL_REGULAR = "https://github.com/googlefonts/roboto/raw/main/src/hinted/Roboto-Regular.ttf"

def download_fonts():
    if not os.path.exists("Roboto-Regular.ttf"):
        try: urllib.request.urlretrieve(FONT_URL_REGULAR, "Roboto-Regular.ttf")
        except Exception: pass

def get_font(size=32):
    try: return ImageFont.truetype("Roboto-Regular.ttf", size)
    except:
        try: return ImageFont.truetype("/usr/share/fonts/truetype/dejavu/DejaVuSans.ttf", size)
        except: return ImageFont.load_default()

def create_russian_image_pil(text, watermark=WATERMARK_NAME):
    width, height = 1200, 1600
    img = Image.new('RGB', (width, height), color=(255, 255, 255))
    draw = ImageDraw.Draw(img)
    
    for y in range(50, height, 40): draw.line([(0, y), (width, y)], fill=(200, 220, 200), width=1)
    draw.line([(80, 0), (80, height)], fill=(255, 150, 150), width=2)
        
    font_main = get_font(32)
    font_small = get_font(20)
    wm_font = get_font(20)
    wm_text = f"Решено в {watermark}"
    bbox = draw.textbbox((0, 0), wm_text, font=wm_font)
    draw.text((width - (bbox[2] - bbox[0]) - 30, height - 40), wm_text, font=wm_font, fill=(180, 180, 180))

    margin_x, margin_y, line_height = 100, 60, 50 
    
    lines = []
    for paragraph in text.split('\n'):
        if not paragraph.strip(): lines.append(""); continue
        lines.extend(textwrap.wrap(paragraph, width=65))
        
    y = margin_y
    for line in lines:
        if y > height - 150: break
        x = margin_x
        tokens = re.split(r'(_[^_]+_|\[[а-яА-ЯёЁa-zA-Z\s\.]+\]|\s+)', line)
        
        for token in tokens:
            if not token: continue
            if token.startswith('_') and token.endswith('_') and len(token) > 2:
                word = token[1:-1]
                w = draw.textbbox((0, 0), word, font=font_main)[2]
                h = draw.textbbox((0, 0), word, font=font_main)[3]
                if x + w > width - 50: y += line_height; x = margin_x
                draw.text((x, y), word, font=font_main, fill=(0, 0, 100))
                draw.line([(x, y + h + 8), (x + w, y + h + 8)], fill=(0, 0, 100), width=2)
                x += w
            elif token.startswith('[') and token.endswith(']'):
                label = token[1:-1]
                w = draw.textbbox((0, 0), label, font=font_small)[2]
                if x + w > width - 50: y += line_height; x = margin_x
                draw.text((x, y - 15), label, font=font_small, fill=(200, 0, 0))
                x += w + 5
            else:
                current_x = x
                for char in token:
                    w = draw.textbbox((0, 0), char, font=font_main)[2]
                    if current_x + w > width - 50: y += line_height; current_x = margin_x
                    draw.text((current_x, y), char, font=font_main, fill=(0, 0, 100))
                    current_x += w
                x = current_x
        y += line_height
        
    bio = io.BytesIO()
    bio.name = 'russian.png'
    img.save(bio, 'PNG')
    bio.seek(0)
    return bio

# =========================================================================================
# -------------------- WEB SERVER & DATABASE --------------------
# =========================================================================================
web_app = Flask(__name__)
@web_app.route("/")
def home(): return "OK", 200
def run_web():
    port = int(os.getenv("PORT", "8080"))
    web_app.run(host="0.0.0.0", port=port, use_reloader=False)

@contextmanager
def db_connect():
    conn = sqlite3.connect(DB_PATH, timeout=30)
    conn.execute("PRAGMA busy_timeout = 30000")
    try: yield conn; conn.commit()
    except Exception: conn.rollback(); raise
    finally: conn.close()

def init_db():
    with db_connect() as conn:
        conn.execute("""
            CREATE TABLE IF NOT EXISTS users (
                user_id INTEGER PRIMARY KEY, region TEXT DEFAULT '', school TEXT DEFAULT '',
                class_name TEXT DEFAULT '', bonus_requests INTEGER DEFAULT 0,
                registration_step TEXT DEFAULT '', sub_expires_at TEXT DEFAULT NULL, sub_type TEXT DEFAULT NULL,
                nickname TEXT DEFAULT ''
            )
        """)
        conn.execute("""
            CREATE TABLE IF NOT EXISTS user_works (
                id INTEGER PRIMARY KEY AUTOINCREMENT, user_id INTEGER NOT NULL,
                subject TEXT NOT NULL, work_type TEXT NOT NULL, photo_file_id TEXT NOT NULL
            )
        """)
        conn.execute("CREATE TABLE IF NOT EXISTS promos (code TEXT PRIMARY KEY, uses_left INTEGER NOT NULL, bonus_amount INTEGER NOT NULL)")
        conn.execute("CREATE TABLE IF NOT EXISTS promo_uses (user_id INTEGER NOT NULL, code TEXT NOT NULL, PRIMARY KEY (user_id, code))")
        conn.execute("CREATE TABLE IF NOT EXISTS daily_usage (user_id INTEGER NOT NULL, usage_date TEXT NOT NULL, request_count INTEGER DEFAULT 0, PRIMARY KEY (user_id, usage_date))")
        conn.execute("CREATE TABLE IF NOT EXISTS shop_packages (package_id TEXT PRIMARY KEY, title TEXT NOT NULL, amount INTEGER NOT NULL, stars INTEGER NOT NULL, active INTEGER DEFAULT 1)")
        conn.execute("CREATE TABLE IF NOT EXISTS star_payments (id INTEGER PRIMARY KEY AUTOINCREMENT, user_id INTEGER NOT NULL, package_id TEXT NOT NULL, stars INTEGER NOT NULL)")
        
        conn.execute("DELETE FROM shop_packages")
        for package_id, package in DEFAULT_PACKAGES.items():
            conn.execute(
                "INSERT OR REPLACE INTO shop_packages (package_id, title, amount, stars) VALUES (?, ?, ?, ?)", 
                (package_id, package["title"], package["amount"], package["stars"])
            )
        conn.execute("INSERT OR IGNORE INTO promos (code, uses_left, bonus_amount) VALUES ('SLEEP', 25, 15)")

def get_user(user_id: int):
    with db_connect() as conn:
        return conn.execute("SELECT region, school, class_name, bonus_requests, registration_step, sub_expires_at, sub_type, nickname FROM users WHERE user_id = ?", (user_id,)).fetchone()

def get_all_users():
    with db_connect() as conn:
        return [row[0] for row in conn.execute("SELECT user_id FROM users WHERE registration_step = ''").fetchall()]

def ensure_user(user_id: int):
    with db_connect() as conn: conn.execute("INSERT OR IGNORE INTO users (user_id) VALUES (?)", (user_id,))

def update_registration(user_id: int, field: str, value: str, next_step: str):
    with db_connect() as conn: conn.execute(f"UPDATE users SET {field} = ?, registration_step = ? WHERE user_id = ?", (value[:100], next_step, user_id))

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

# =========================================================================================
# -------------------- GEMINI & PROMPTS --------------------
# =========================================================================================
async def generate_content(contents, system_instruction=None):
    if client is None: raise RuntimeError("Нет GEMINI_API_KEY.")
    for attempt in range(3):
        try:
            response = await client.aio.models.generate_content(
                model=GEMINI_MODEL, contents=contents,
                config=types.GenerateContentConfig(temperature=0.1, system_instruction=system_instruction),
            )
            if not response.text: raise RuntimeError("Пустой ответ.")
            return response.text.strip()
        except Exception as e:
            if "429" in str(e) or "503" in str(e):
                await asyncio.sleep(2); continue
            raise e

async def smart_solve(task, level, name):
    prompt_1 = (
        f"Ты — математик. Твоя цель — решить задание.\n"
        "ПРАВИЛА:\n"
        "1. ВЫВОДИ ТОЛЬКО МАТЕМАТИЧЕСКОЕ РЕШЕНИЕ. Без слов 'Решение', 'Ответ'. Только формулы и шаги.\n"
        "2. КАЖДЫЙ ШАГ С НОВОЙ СТРОКИ.\n"
        "3. Дроби пиши СТРОГО в формате LaTeX: \\frac{числитель}{знаменатель}.\n"
        "4. Степени пиши через ^. Например: a^2.\n"
        "5. Умножение пиши через \\cdot."
    )
    answer_1 = await generate_content(f"Задание:\n{task}", prompt_1)
    
    prompt_2 = (
        "Ты — корректор. Проверь это решение на ошибки.\n"
        f"Задание: {task}\n"
        f"Черновик: {answer_1}\n\n"
        "Выведи ТОЛЬКО итоговое правильное решение в формате LaTeX. "
        "НИКАКИХ комментариев, оценок или обращений к ученику. "
        "Просто чистые формулы."
    )
    final_answer = await generate_content(prompt_2)
    return clean_ai_text(final_answer)

# =========================================================================================
# -------------------- UI KEYBOARDS --------------------
# =========================================================================================
def main_menu_keyboard(user_id: int):
    keyboard = [
        [InlineKeyboardButton("🚀 Решить задание", callback_data="menu_solve")],
        [InlineKeyboardButton("💬 Поболтать с Гошей", callback_data="menu_chat")],
        [InlineKeyboardButton("👤 Мой профиль", callback_data="menu_profile"), InlineKeyboardButton("💎 Баланс", callback_data="menu_balance")],
        [InlineKeyboardButton("🛒 Магазин", callback_data="shop_open"), InlineKeyboardButton("🎁 Промокод", callback_data="menu_promo")],
        [InlineKeyboardButton("📂 Мои работы", callback_data="menu_works"), InlineKeyboardButton("🤖 О боте", callback_data="menu_about")],
        [InlineKeyboardButton("🆘 Поддержка", callback_data="menu_support")],
    ]
    if user_id == ADMIN_ID: keyboard.append([InlineKeyboardButton("👑 Админ-панель", callback_data="admin_panel")])
    return InlineKeyboardMarkup(keyboard)

def profile_keyboard():
    return InlineKeyboardMarkup([
        [InlineKeyboardButton("✏️ Изменить город", callback_data="edit_city"), InlineKeyboardButton("✏️ Изменить класс", callback_data="edit_class")],
        [InlineKeyboardButton("✏️ Изменить школу", callback_data="edit_school")],
        [InlineKeyboardButton("⬅️ На главную", callback_data="menu_home")],
    ])

def shop_keyboard():
    rows = [[InlineKeyboardButton(f"{p['title']} — {p['stars']} ⭐", callback_data=f"buy:{k}")] for k, p in get_packages().items()]
    rows.append([InlineKeyboardButton("⬅️ Назад", callback_data="menu_profile")])
    return InlineKeyboardMarkup(rows)

def balance_text(user_id: int, nickname: str):
    user = get_user(user_id)
    sub_info = "Нет активной"
    if user and user[5] and datetime.now() < datetime.fromisoformat(user[5]):
        sub_info = DEFAULT_PACKAGES.get(user[6], {}).get("title", "Активна")
    
    limits = "♾ Безлимит" if (user_id == ADMIN_ID or get_balance(user_id) >= 999999) else f"{get_balance(user_id)} шт."
    return f"💎 {nickname}, твой баланс:\n\n🔥 Подписка: {sub_info}\n🪙 Куплено решений: {limits}\n🎁 Бесплатных сегодня: {max(0, FREE_DAILY_LIMIT - get_daily_used(user_id))} из {FREE_DAILY_LIMIT}"

# =========================================================================================
# -------------------- HANDLERS --------------------
# =========================================================================================
async def start(update: Update, context: ContextTypes.DEFAULT_TYPE):
    user_id = update.effective_user.id
    ensure_user(user_id)
    user = get_user(user_id)
    context.user_data.clear()
    
    if not user or user[4] or not user[0]:
        with db_connect() as conn: conn.execute("UPDATE users SET registration_step='nickname' WHERE user_id=?", (user_id,))
        await update.message.reply_text(f"👋 Здарова! Я {BOT_NAME}, твой помощник.\n\nКак мне к тебе обращаться? (Напиши свое имя):")
        return
    
    await update.message.reply_text(f"👋 О, с возвращением, {user[7] or 'друг'}! Выбирай:", reply_markup=main_menu_keyboard(user_id))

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
        
    # АДМИНКА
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
        await query.edit_message_text("💬 Напиши мне задачу:\n`Сделай рассылку: Всем привет!`\n`Сколько у нас юзеров?`", parse_mode='Markdown')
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
        await query.edit_message_text("Введи ID пользователя, которому нужно выдать БЕЗЛИМИТ.")
        context.user_data['admin_give_unlimited'] = True
        
    # МЕНЮ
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
        await query.edit_message_text(f"🤖 **Обо мне:**\nМеня зовут {BOT_NAME}. Я решаю домашки и рисую на листочках.", parse_mode='Markdown')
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
        text = "📂 Твои работы:\n\n" + ("Пока пусто." if not works else "\n".join([f"• {w[1]} ({w[2]})" for w in works]))
        kb = InlineKeyboardMarkup([[InlineKeyboardButton("➕ Добавить", callback_data="work_add")], [InlineKeyboardButton("⬅️ Назад", callback_data="menu_profile")]])
        await query.edit_message_text(text, reply_markup=kb)
    elif data == "work_add":
        await query.edit_message_text("Напиши название предмета:")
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
        if not task: await query.edit_message_text("Задание потерялось."); return
        
        cost = 2 if data == "style_strong" else 1
        allowed, msg = consume_request(user_id, cost)
        if not allowed: await query.edit_message_text(f"❌ {msg}", reply_markup=shop_keyboard()); return

        await query.edit_message_text("⏳ Решаю и готовлю PDF...")
        level = {"style_weak": "слабый", "style_medium": "средний", "style_strong": "сильный"}.get(data, "средний")
        is_math = any(k in task.lower() for k in ["дробь", "уравнени", "x", "y", "треугольник", "∠", "sin", "cos", "клетк", "^", "/", "a", "b", "c"])
        
        try:
            # 1. Получаем чистое LaTeX решение
            final_answer_latex = await smart_solve(task, level, name)
            
            if is_math:
                # 2. Для математики генерируем PDF и PNG
                loop = asyncio.get_event_loop()
                pdf_io = await loop.run_in_executor(None, create_math_file, final_answer_latex, WATERMARK_NAME, 'pdf')
                png_io = await loop.run_in_executor(None, create_math_file, final_answer_latex, WATERMARK_NAME, 'png')
                
                await query.message.edit_text("✅ Задание решено! Отправляю готовое решение.")
                
                # Отправляем картинку для быстрого просмотра
                await query.message.reply_photo(
                    photo=InputFile(png_io, filename="Решение.png"), 
                    caption="На листочке:"
                )
                # Отправляем PDF для скачивания/печати
                await query.message.reply_document(
                    document=InputFile(pdf_io, filename="Решение_Гоша.pdf"), 
                    caption="А вот PDF-файл с решением. Распечатай или перепиши в тетрадь!"
                )
            else:
                # 3. Для русского языка присылаем текст + кнопку
                context.user_data["last_solution"] = final_answer_latex
                kb = InlineKeyboardMarkup([[InlineKeyboardButton("🖼 На листок: Линейка (-3)", callback_data="draw_lines")]])
                
                chunks = [final_answer_latex[i:i + 3900] for i in range(0, len(final_answer_latex), 3900)]
                await query.message.edit_text(chunks[0], reply_markup=kb)
                for chunk in chunks[1:]: await query.message.reply_text(chunk)
                
        except Exception as e:
            logger.error(f"Ошибка решения: {e}")
            await query.message.edit_text("Не удалось решить задание. Попробуй еще раз.")

    elif data == "draw_lines":
        solution = context.user_data.get("last_solution")
        if not solution: await query.answer("Сначала реши текстом.", show_alert=True); return
        allowed, msg = consume_request(user_id, 3)
        if not allowed: await query.message.reply_text(f"❌ {msg}"); return

        await query.message.reply_text("🖌 Рисую...")
        
        try:
            loop = asyncio.get_event_loop()
            prompt = f"Оформи текст: подчеркни (_слово_) и подпиши части речи ([сущ.]). Текст:\n{solution}"
            raw_sol = await generate_content(prompt, "Ты оформитель.")
            clean_sol = prepare_text_for_notebook(raw_sol)
            img_io = await loop.run_in_executor(None, create_russian_image_pil, clean_sol, WATERMARK_NAME)
                
            await query.message.reply_photo(photo=InputFile(img_io, filename="notebook.png"), caption="Держи! Перепиши своей рукой 😉")
        except Exception as e: 
            logger.error(f"Ошибка рисования: {e}")
            await query.message.reply_text("Не удалось нарисовать.")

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

    if user_id == ADMIN_ID:
        if context.user_data.get('admin_chat_mode'):
            context.user_data['admin_chat_mode'] = False
            await update.message.reply_text("🧠 Анализирую...")
            admin_prompt = 'Ты — ИИ-ассистент. Верни СТРОГО JSON: {"action": "broadcast", "text": "..."} или {"action": "stats"} или {"action": "reply", "text": "..."}'
            try:
                ai_res = await generate_content(text, admin_prompt)
                data = json.loads(ai_res.replace("```json", "").replace("```", "").strip())
                if data.get("action") == "broadcast":
                    await update.message.reply_text("🚀 Рассылка пошла!")
                    for u in get_all_users():
                        try: await context.bot.send_message(u, data['text'])
                        except: pass
                elif data.get("action") == "stats":
                    with db_connect() as conn:
                        uc = conn.execute("SELECT COUNT(*) FROM users").fetchone()[0]
                    await update.message.reply_text(f"👥 Пользователей: {uc}")
                else: await update.message.reply_text(f"🤖 {data.get('text')}")
            except: await update.message.reply_text("❌ Ошибка парсинга.")
            return
        if context.user_data.get('admin_add_package'):
            context.user_data['admin_add_package'] = False
            try:
                parts = text.split('|'); title = parts[0].strip(); amount = int(parts[1].strip()); stars = int(parts[2].strip())
                pkg_id = f"custom_{uuid.uuid4().hex[:6]}"
                with db_connect() as conn: conn.execute("INSERT INTO shop_packages (package_id, title, amount, stars) VALUES (?, ?, ?, ?)", (pkg_id, title, amount, stars))
                await update.message.reply_text(f"✅ Товар '{title}' добавлен!")
            except: await update.message.reply_text("❌ Формат: `Название | 100 | 50`")
            return
        if context.user_data.get('admin_give_balance'):
            context.user_data['admin_give_balance'] = False
            try:
                target, amt = map(int, text.split())
                with db_connect() as conn: conn.execute("UPDATE users SET bonus_requests=bonus_requests+? WHERE user_id=?", (amt, target))
                await update.message.reply_text(f"✅ {target} начислено {amt}.")
            except: await update.message.reply_text("❌ Формат: `ID Количество`")
            return
        if context.user_data.get('admin_give_unlimited'):
            context.user_data['admin_give_unlimited'] = False
            try:
                target = int(text)
                with db_connect() as conn: conn.execute("UPDATE users SET bonus_requests=999999 WHERE user_id=?", (target,))
                await update.message.reply_text(f"✅ {target} получил безлимит.")
            except: await update.message.reply_text("❌ Введи только ID.")
            return

    if context.user_data.get('editing_profile'):
        field = context.user_data.pop('editing_profile')
        if field == 'region':
            city = validate_city(text)
            if city:
                update_registration(user_id, 'region', city, user[4] if user else '')
                await update.message.reply_text(f"✅ Город изменен на {city}.", reply_markup=main_menu_keyboard(user_id))
            else: await update.message.reply_text("Город не распознан:")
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

    if user and user[4]:
        if user[4] == 'nickname':
            update_registration(user_id, 'nickname', text, 'region')
            await update.message.reply_text(f"Приятно познакомиться, {text}! 🌍 В каком городе живешь?")
        elif user[4] == 'region':
            city = validate_city(text)
            if city:
                update_registration(user_id, 'region', city, 'school')
                await update.message.reply_text("Теперь напиши свою школу (или «нет»):")
            else: await update.message.reply_text("Город не распознан. Попробуй еще раз (например, Иваново, Москва):")
        elif user[4] == 'school':
            update_registration(user_id, 'school', text, 'class_name')
            await update.message.reply_text("Какой ты класс? (например, 9А):")
        elif user[4] == 'class_name':
            cls = validate_class(text)
            if cls:
                update_registration(user_id, 'class_name', cls, '')
                with db_connect() as conn: conn.execute("UPDATE users SET registration_step='' WHERE user_id=?", (user_id,))
                await update.message.reply_text(f"✅ Профиль настроен!", reply_markup=main_menu_keyboard(user_id))
            else: await update.message.reply_text("Неверный формат. Напиши, например, 9А:")
        return

    if context.user_data.get('awaiting_promo'):
        context.user_data['awaiting_promo'] = False
        with db_connect() as conn:
            promo = conn.execute("SELECT uses_left, bonus_amount FROM promos WHERE code=?", (text.upper(),)).fetchone()
            if promo and promo[0] > 0:
                conn.execute("UPDATE users SET bonus_requests=bonus_requests+? WHERE user_id=?", (promo[1], user_id))
                conn.execute("UPDATE promos SET uses_left=uses_left-1 WHERE code=?", (text.upper(),))
                await update.message.reply_text(f"🎉 Начислено {promo[1]} решений.")
            else: await update.message.reply_text("❌ Промокод не найден.")
        return

    if context.user_data.get('awaiting_support'):
        context.user_data['awaiting_support'] = False
        if ADMIN_ID: await context.bot.send_message(ADMIN_ID, f"🆘 Вопрос от {user_id}: {text}")
        await update.message.reply_text("✅ Вопрос отправлен админу.", reply_markup=main_menu_keyboard(user_id))
        return

    if context.user_data.get('work_step') == 'subject':
        context.user_data['work_subject'] = text
        context.user_data['work_step'] = 'photo'
        await update.message.reply_text("Отправь фото этой работы:")
        return

    name = user[7] if user and user[7] else "друг"
    chat_keywords = ["привет", "как дела", "как жизнь", "что делаешь", "как настроение", "спасибо", "гоша"]
    if context.user_data.get('chat_mode') or any(kw in text.lower() for kw in chat_keywords):
        context.user_data['chat_mode'] = False
        prompt = f"Ты — {BOT_NAME}, крутой ИИ-помощник. Общайся с {name} дружелюбно, с юмором. Будь краток (1-3 предложения)."
        try:
            res = await generate_content(text, prompt)
            await update.message.reply_text(res, reply_markup=main_menu_keyboard(user_id))
        except: await update.message.reply_text("Давай еще раз?", reply_markup=main_menu_keyboard(user_id))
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
        subject = context.user_data['work_subject']
        photo = update.message.photo[-1]
        with db_connect() as conn: conn.execute("INSERT INTO user_works (user_id, subject, work_type, photo_file_id) VALUES (?, ?, ?, ?)", (user_id, subject, "Фото", photo.file_id))
        context.user_data['work_step'] = None
        await update.message.reply_text("✅ Работа сохранена!", reply_markup=main_menu_keyboard(user_id))
        return

    msg = await update.message.reply_text("👀 Смотрю на фото, распознаю...")
    try:
        photo = update.message.photo[-1]
        file = await context.bot.get_file(photo.file_id)
        file_bytes = bytes(await file.download_as_bytearray())
        
        task_hint = context.user_data.get('current_task', '')
        prompt = f"Распознай текст задания. Никакого LaTeX. Дроби [12/6]. Если есть подсказка '{task_hint}', найди именно это задание."
        
        text = await generate_content([prompt, types.Part.from_bytes(data=file_bytes, mime_type="image/jpeg")])
        text = clean_ai_text(text)
        
        context.user_data['current_task'] = text
        kb = InlineKeyboardMarkup([
            [InlineKeyboardButton("😴 Слабый (1 шт)", callback_data="style_weak")],
            [InlineKeyboardButton("🙃 Средний (1 шт)", callback_data="style_medium")],
            [InlineKeyboardButton("🧠 Сильный PRO (2 шт)", callback_data="style_strong")],
        ])
        await msg.edit_text(f"Вот что я вижу:\n\n{text[:600]}...\n\nКак будем решать?", reply_markup=kb)
    except Exception:
        await msg.edit_text("Фото не читается. Сделай почетче!")

async def send_morning_message(context: ContextTypes.DEFAULT_TYPE):
    with db_connect() as conn:
        users = [row[0] for row in conn.execute("SELECT user_id FROM users WHERE registration_step = ''").fetchall()]
    for user_id in users:
        try:
            user = get_user(user_id)
            name = user[7] if user and user[7] else "друг"
            await context.bot.send_message(chat_id=user_id, text=random.choice(MORNING_PHRASES).replace("школьник", name), reply_markup=main_menu_keyboard(user_id))
            await asyncio.sleep(0.05)
        except Exception: pass

def main():
    download_fonts()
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

    logger.info("Бот запущен!")
    app.run_polling()

if __name__ == "__main__":
    main()
