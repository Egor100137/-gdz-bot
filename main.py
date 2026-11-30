import os
import logging
import sqlite3
import random
import google.generativeai as genai
from telegram import Update, InlineKeyboardButton, InlineKeyboardMarkup
from telegram.ext import (
    Application, CommandHandler, MessageHandler, filters, 
    ContextTypes, ConversationHandler, CallbackQueryHandler
)

logging.basicConfig(format='%(asctime)s - %(name)s - %(levelname)s - %(message)s', level=logging.INFO)

TELEGRAM_TOKEN = os.environ.get("TELEGRAM_TOKEN")
GEMINI_API_KEY = os.environ.get("GEMINI_API_KEY")

genai.configure(api_key=GEMINI_API_KEY)
model = genai.GenerativeModel("gemini-1.5-flash")

REGION, SCHOOL, CLASS_NAME, CHOOSE_STYLE = range(4)

def init_db():
    conn = sqlite3.connect('users.db')
    c = conn.cursor()
    c.execute('''CREATE TABLE IF NOT EXISTS users
                 (user_id INTEGER PRIMARY KEY, region TEXT, school TEXT, class_name TEXT)''')
    conn.commit()
    conn.close()

def save_user(user_id, region, school, class_name):
    conn = sqlite3.connect('users.db')
    c = conn.cursor()
    c.execute("REPLACE INTO users (user_id, region, school, class_name) VALUES (?, ?, ?, ?)",
              (user_id, region, school, class_name))
    conn.commit()
    conn.close()

def get_user(user_id):
    conn = sqlite3.connect('users.db')
    c = conn.cursor()
    c.execute("SELECT region, school, class_name FROM users WHERE user_id=?", (user_id,))
    res = c.fetchone()
    conn.close()
    return res

async def start(update: Update, context: ContextTypes.DEFAULT_TYPE):
    user_id = update.effective_user.id
    user = get_user(user_id)
    
    if user:
        await update.message.reply_text(f"Привет! Ты из {user[0]}, школа {user[1]}, класс {user[2]}.\nКидай фото задания или текст, чтобы решить!")
        return ConversationHandler.END
    
    await update.message.reply_text("Привет! Давай познакомимся. Напиши свой регион (например, Иваново):")
    return REGION

async def get_region(update: Update, context: ContextTypes.DEFAULT_TYPE):
    context.user_data['region'] = update.message.text
    await update.message.reply_text("Отлично. Теперь напиши номер своей школы (например, 42):")
    return SCHOOL

async def get_school(update: Update, context: ContextTypes.DEFAULT_TYPE):
    context.user_data['school'] = update.message.text
    await update.message.reply_text("И последнее. Напиши свой класс (например, 7А):")
    return CLASS_NAME

async def get_class(update: Update, context: ContextTypes.DEFAULT_TYPE):
    class_name = update.message.text
    user_id = update.effective_user.id
    save_user(user_id, context.user_data['region'], context.user_data['school'], class_name)
    await update.message.reply_text(f"Готово! Твой профиль сохранен. Теперь кидай фото задания или пиши текст.")
    return ConversationHandler.END

async def handle_photo(update: Update, context: ContextTypes.DEFAULT_TYPE):
    await update.message.reply_text("Смотрю на фото и распознаю текст... 👀")
    photo = update.message.photo[-1]
    file = await photo.get_file()
    file_bytes = await file.download_as_bytearray()
    
    try:
        prompt = "Распознай текст с этого изображения. Выведи ТОЛЬКО распознанный текст, без своих комментариев."
        response = model.generate_content([
            prompt,
            {"mime_type": "image/jpeg", "data": bytes(file_bytes)}
        ])
        recognized_text = response.text.strip()
        
        context.user_data['current_task'] = recognized_text
        
        keyboard = [
            [InlineKeyboardButton("✅ Все верно, решай", callback_data='ocr_yes')],
            [InlineKeyboardButton("✏️ Исправить текст", callback_data='ocr_edit')]
        ]
        reply_markup = InlineKeyboardMarkup(keyboard)
        
        await update.message.reply_text(
            f"Вот что я прочитал:\n\n_{recognized_text}_\n\nВсё верно?",
            reply_markup=reply_markup,
            parse_mode='Markdown'
        )
    except Exception as e:
        await update.message.reply_text(f"Ошибка при чтении фото: {e}")

async def handle_text_task(update: Update, context: ContextTypes.DEFAULT_TYPE):
    context.user_data['current_task'] = update.message.text
    await ask_style(update, context)

async def ask_style(update: Update, context: ContextTypes.DEFAULT_TYPE):
    keyboard = [
        [InlineKeyboardButton("😴 Как слабый ученик", callback_data='style_weak')],
        [InlineKeyboardButton("🙂 Как средний ученик", callback_data='style_medium')],
        [InlineKeyboardButton("🧠 Как сильный ученик", callback_data='style_strong')]
    ]
    reply_markup = InlineKeyboardMarkup(keyboard)
    text = "Выбери, как оформить решение:"
    
    if update.callback_query:
        await update.callback_query.message.edit_text(text, reply_markup=reply_markup)
    else:
        await update.message.reply_text(text, reply_markup=reply_markup)

async def handle_callback(update: Update, context: ContextTypes.DEFAULT_TYPE):
    query = update.callback_query
    await query.answer()
    
    if query.data == 'ocr_yes':
        await ask_style(update, context)
    elif query.data == 'ocr_edit':
        await query.message.edit_text("Ок, напиши правильный текст задания сообщением.")
        context.user_data['waiting_for_edit'] = True
    elif query.data.startswith('style_'):
        style = query.data.split('_')[1]
        task = context.user_data.get('current_task', '')
        
        style_prompt = {
            'weak': 'как слабый ученик (просто, коротко, минимум объяснений)',
            'medium': 'как средний ученик (стандартно, обычное оформление)',
            'strong': 'как сильный ученик (подробно, аккуратно, с пояснениями)'
        }
        
        await query.message.edit_text("Решаю... ⏳")
        
        user = get_user(query.from_user.id)
        class_info = f"Класс: {user[2]}" if user else ""
        
        prompt = f"""
        Ты школьный помощник. Реши задание.
        {class_info}
        Оформи решение {style_prompt[style]}.
        ВАЖНО: Сформулируй текст так, чтобы он отличался от того, как решили бы другие ученики. Используй разные синонимы, меняй порядок предложений, но сохраняй правильный математический/логический ответ.
        Задание: {task}
        """
        
        try:
            response = model.generate_content(prompt)
            context.user_data['solution'] = response.text
            
            keyboard = [[InlineKeyboardButton("🤔 А почему такой ответ?", callback_data='explain')]]
            reply_markup = InlineKeyboardMarkup(keyboard)
            
            await query.message.edit_text(response.text[:4000], reply_markup=reply_markup)
        except Exception as e:
            await query.message.edit_text(f"Ошибка: {e}")
            
    elif query.data == 'explain':
        task = context.user_data.get('current_task', '')
        await query.message.edit_text("Пишу объяснение... ✍️")
        
        prompt = f"Объясни ПОДРОБНО, почему такое решение правильное, какие правила применялись. Задание: {task}"
        
        try:
            response = model.generate_content(prompt)
            explanation_text = query.message.text + "\n\n💡 **Объяснение:**\n" + response.text
            await query.message.edit_text(explanation_text[:4000])
        except Exception as e:
            await query.message.edit_text(f"Ошибка: {e}")

async def handle_edit_text(update: Update, context: ContextTypes.DEFAULT_TYPE):
    if context.user_data.get('waiting_for_edit'):
        context.user_data['current_task'] = update.message.text
        context.user_data['waiting_for_edit'] = False
        await ask_style(update, context)
    else:
        await handle_text_task(update, context)

def main():
    init_db()
    app = Application.builder().token(TELEGRAM_TOKEN).build()

    conv_handler = ConversationHandler(
        entry_points=[CommandHandler('start', start)],
        states={
            REGION: [MessageHandler(filters.TEXT & ~filters.COMMAND, get_region)],
            SCHOOL: [MessageHandler(filters.TEXT & ~filters.COMMAND, get_school)],
            CLASS_NAME: [MessageHandler(filters.TEXT & ~filters.COMMAND, get_class)],
        },
        fallbacks=[]
    )

    app.add_handler(conv_handler)
    app.add_handler(MessageHandler(filters.PHOTO, handle_photo))
    app.add_handler(MessageHandler(filters.TEXT & ~filters.COMMAND, handle_edit_text))
    app.add_handler(CallbackQueryHandler(handle_callback))

    print("Бот запущен!")
    app.run_polling()

if __name__ == '__main__':
    main()
