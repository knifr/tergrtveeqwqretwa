# Music channel bot

Автономный Telegram-бот для музыкального канала: сам придумывает темы, пишет посты (Groq),
публикует чарты Яндекс Музыки / Deezer и опросы с картинками по расписанию.

## Запуск локально
    pip install -r requirements.txt
    cp .env.example .env   # заполнить
    python bot.py

## Деплой на Render
1. Залей проект на GitHub.
2. Render → New → Blueprint (читает render.yaml) или New → Web Service.
3. Заполни переменные: BOT_TOKEN, CHANNEL_ID, GROQ_API_KEY, ADMIN_IDS.
4. Бот должен быть администратором канала с правом публикации.
