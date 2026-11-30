import os
import logging
import google.generativeai as genai
from telegram import Update
from telegram.ext import Application, CommandHandler, MessageHandler, filters, ContextTypes

logging.basicConfig(level=logging.INFO)

# Берем ключи из переменных окружения (настроим на Render)
TELEGRAM_TOKEN = os.environ.get("TELEGRAM_TOKEN")
GEMINI_API_KEY = os.environ.get("GEMINI_API_KEY")

genai.configure(api_key=GEMINI_API_KEY)
model = genai.GenerativeModel("gemini-1.5-flash")

async def start(update: Update, context: ContextTypes.DEFAULT_TYPE):
    await update.message.reply_text("Привет! Кидай фото задания или пиши текст — решу!")

async def handle_text(update: Update, context: ContextTypes.DEFAULT_TYPE):
    await update.message.reply_text("Решаю... ⏳")
    try:
        prompt = f"Ты школьный помощник. Реши задание и дай краткий ответ: {update.message.text}"
        response = model.generate_content(prompt)
        await update.message.reply_text(response.text[:4000])
    except Exception as e:
        await update.message.reply_text(f"Ошибка: {e}")

async def handle_photo(update: Update, context: ContextTypes.DEFAULT_TYPE):
    await update.message.reply_text("Смотрю на задание... 👀")
    try:
        # Берем картинку в максимальном качестве
        photo = update.message.photo[-1]
        file = await photo.get_file()
        file_bytes = await file.download_as_bytearray()
        
        response = model.generate_content([
            "Ты школьный помощник. Реши задание с фото, дай краткий ответ и шаги.",
            {"mime_type": "image/jpeg", "data": bytes(file_bytes)}
        ])
        await update.message.reply_text(response.text[:4000])
    except Exception as e:
        await update.message.reply_text(f"Ошибка: {e}")

def main():
    app = Application.builder().token(TELEGRAM_TOKEN).build()
    app.add_handler(CommandHandler("start", start))
    app.add_handler(MessageHandler(filters.PHOTO, handle_photo))
    app.add_handler(MessageHandler(filters.TEXT & ~filters.COMMAND, handle_text))
    app.run_polling()

if __name__ == "__main__":
    main()
