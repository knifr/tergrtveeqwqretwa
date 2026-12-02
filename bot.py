"""
Автономный бот-админ музыкального Telegram-канала (Groq + Render).
Сам придумывает темы, пишет посты, постит чарты и опросы с картинками по расписанию.
"""
import asyncio
import html
import io
import json
import logging
import os
import random
import re
from dataclasses import dataclass
from pathlib import Path
from uuid import uuid4

import aiohttp
from aiogram import Bot, Dispatcher, F
from aiogram.client.default import DefaultBotProperties
from aiogram.enums import ParseMode
from aiogram.exceptions import TelegramBadRequest
from aiogram.filters import Command, CommandObject
from aiogram.types import (BufferedInputFile, CallbackQuery,
                           InlineKeyboardButton, InlineKeyboardMarkup, Message)
from apscheduler.schedulers.asyncio import AsyncIOScheduler
from apscheduler.triggers.cron import CronTrigger
from aiohttp import web
from dotenv import load_dotenv
from groq import AsyncGroq
from PIL import Image

load_dotenv()
logging.basicConfig(level=logging.INFO)
log = logging.getLogger("musicbot")

BOT_TOKEN = os.environ["BOT_TOKEN"]
CHANNEL_ID = os.environ["CHANNEL_ID"]
ADMINS = {int(x) for x in os.getenv("ADMIN_IDS", "").split(",") if x.strip()}
MODEL = os.getenv("GROQ_MODEL", "llama-3.3-70b-versatile")
YANDEX_TOKEN = os.getenv("YANDEX_MUSIC_TOKEN") or None
TZ = os.getenv("TZ", "Europe/Amsterdam")
MODERATE = os.getenv("MODERATE", "0") == "1"
THEME = os.getenv("CHANNEL_THEME", "музыка, чарты, новинки")
PORT = int(os.getenv("PORT", "10000"))
SELF_URL = os.getenv("RENDER_EXTERNAL_URL")  # Render задаёт сам

# Расписание: день недели (cron-формат) + время. Меняй под себя.
SCHEDULE = [
    # (задача, часы, минуты, дни недели)
    ("chart", 12, 0, "*"),
    ("post",  15, 0, "*"),
    ("poll",  19, 0, "mon,wed,fri,sun"),
    ("post",  21, 30, "tue,thu,sat"),
]

RUBRICS = [
    "трек дня: одна песня и короткое личное мнение, почему её стоит послушать",
    "интересный и точно известный факт об известном артисте или жанре",
    "подборка из 5 известных треков под настроение или занятие (спорт, работа, дорога, вечер)",
    "мини-история создания знаменитой песни или альбома (только то, что точно известно)",
    "вопрос-дискуссия к аудитории: лучший альбом, эпоха, дуэт, кавер",
    "забытый хит: трек 90-х или 2000-х, который стоит вспомнить",
    "сравнение двух артистов или двух песен и вопрос «кто лучше»",
    "как слушать музыку: плейлисты, наушники, форматы, лайфхак для меломана",
]

HISTORY_FILE = Path("history.json")
bot = Bot(BOT_TOKEN, default=DefaultBotProperties(parse_mode=ParseMode.HTML))
dp = Dispatcher()
ai = AsyncGroq()  # берёт GROQ_API_KEY из окружения

SYSTEM = (
    f"Ты автор и редактор Telegram-канала. Тематика: {THEME}. "
    "Пиши по-русски, живо и коротко, без воды и клише вроде «друзья!». "
    "Форматирование только HTML-тегами Telegram: <b>, <i>. Никакого Markdown. "
    "Пиши только о том, в чём уверен. Не выдумывай даты, цифры, цитаты и факты: "
    "если не уверен, лучше выскажи мнение или задай вопрос аудитории. "
    "Отвечай только готовым текстом, без вступлений вроде «Вот пост»."
)


# ---------- модели данных ----------
@dataclass
class Track:
    title: str
    artist: str
    cover: str | None
    url: str | None = None

    @property
    def label(self) -> str:
        return f"{self.artist} — {self.title}"


@dataclass
class Draft:
    kind: str                      # post | chart | poll
    text: str | None = None
    photo: bytes | None = None
    poll: dict | None = None       # {"q": str, "options": [str]}
    topic: str | None = None


DRAFTS: dict[str, Draft] = {}


# ---------- история тем (чтобы не повторяться) ----------
def load_history() -> list[str]:
    try:
        return json.loads(HISTORY_FILE.read_text("utf-8"))
    except Exception:
        return []


def remember(topic: str) -> None:
    try:
        h = (load_history() + [topic])[-40:]
        HISTORY_FILE.write_text(json.dumps(h, ensure_ascii=False), "utf-8")
    except Exception:
        log.warning("cannot write history")


# ---------- ИИ ----------
def clean(text: str) -> str:
    text = re.sub(r"\*\*(.+?)\*\*", r"<b>\1</b>", text, flags=re.S)
    text = re.sub(r"(?<!\*)\*(?!\*)(.+?)(?<!\*)\*(?!\*)", r"<i>\1</i>", text, flags=re.S)
    text = re.sub(r"^#+\s*", "", text, flags=re.M)
    return text.strip().strip('"«»')


async def ask(prompt: str, max_tokens: int = 700, temperature: float = 0.9) -> str:
    last = None
    for attempt in range(3):
        try:
            r = await ai.chat.completions.create(
                model=MODEL, max_tokens=max_tokens, temperature=temperature,
                messages=[{"role": "system", "content": SYSTEM},
                          {"role": "user", "content": prompt}],
            )
            return clean(r.choices[0].message.content)
        except Exception as e:
            last = e
            log.warning("groq attempt %s failed: %s", attempt + 1, e)
            await asyncio.sleep(3 * (attempt + 1))
    raise last


# ---------- источники чартов ----------
async def yandex_chart(limit: int = 10) -> list[Track]:
    from yandex_music import ClientAsync
    client = await ClientAsync(YANDEX_TOKEN).init()
    chart = await client.chart("russia")
    out = []
    for item in chart.chart.tracks[:limit]:
        t = item.track
        cover = "https://" + t.cover_uri.replace("%%", "400x400") if t.cover_uri else None
        url = (f"https://music.yandex.ru/album/{t.albums[0].id}/track/{t.id}"
               if t.albums else None)
        out.append(Track(t.title, t.artists_display_name, cover, url))
    return out


async def deezer_chart(limit: int = 10) -> list[Track]:
    async with aiohttp.ClientSession() as s:
        async with s.get(f"https://api.deezer.com/chart/0/tracks?limit={limit}") as r:
            data = (await r.json())["data"]
    return [Track(d["title"], d["artist"]["name"], d["album"]["cover_big"], d["link"])
            for d in data]


SOURCES = {"yandex": ("Яндекс Музыки", yandex_chart), "deezer": ("Deezer", deezer_chart)}
# ВК: у ВК Музыки нет публичного API для чартов. Добавь свой источник сюда,
# если найдёшь легальный: функция должна возвращать list[Track].


async def get_tracks(source: str) -> tuple[str, list[Track]]:
    """Берёт чарт; если источник упал (на Render Яндекс иногда блокирует), падает на Deezer."""
    name, fn = SOURCES[source]
    try:
        tracks = await fn(10)
        if tracks:
            return name, tracks
    except Exception as e:
        log.warning("%s chart failed: %s", source, e)
    name, fn = SOURCES["deezer"]
    return name, await fn(10)


async def fetch_image(url: str) -> Image.Image | None:
    try:
        async with aiohttp.ClientSession() as s:
            async with s.get(url, timeout=aiohttp.ClientTimeout(total=15)) as r:
                return Image.open(io.BytesIO(await r.read())).convert("RGB")
    except Exception as e:
        log.warning("image failed: %s", e)
        return None


def to_jpeg(img: Image.Image) -> bytes:
    buf = io.BytesIO()
    img.save(buf, "JPEG", quality=88)
    return buf.getvalue()


async def make_collage(urls: list[str]) -> bytes | None:
    imgs = [i for i in [await fetch_image(u) for u in urls] if i]
    imgs = [i.resize((400, 400)) for i in imgs]
    if not imgs:
        return None
    rows = (len(imgs) + 1) // 2
    canvas = Image.new("RGB", (800 if len(imgs) > 1 else 400, 400 * rows))
    for i, img in enumerate(imgs):
        canvas.paste(img, ((i % 2) * 400, (i // 2) * 400))
    return to_jpeg(canvas)


async def artist_photo(name: str) -> bytes | None:
    """Картинка артиста из Deezer для обычного поста."""
    try:
        async with aiohttp.ClientSession() as s:
            async with s.get("https://api.deezer.com/search/artist",
                             params={"q": name, "limit": 1}) as r:
                data = (await r.json()).get("data") or []
        if data and data[0].get("picture_xl"):
            img = await fetch_image(data[0]["picture_xl"])
            return to_jpeg(img) if img else None
    except Exception as e:
        log.warning("artist photo failed: %s", e)
    return None


# ---------- сборка контента ----------
async def build_ideas() -> str:
    return await ask(
        "Предложи 7 разных идей постов для канала на эту неделю. Каждая — одна строка: "
        "рубрика, тема, формат. Не повторяй недавнее:\n"
        + "\n".join(load_history()[-20:]), 600)


async def build_post(topic: str | None = None) -> Draft:
    recent = "\n".join(load_history()[-20:]) or "—"
    if not topic:
        rubric = random.choice(RUBRICS)
        topic = await ask(
            f"Придумай ОДНУ конкретную тему для поста в рубрике: {rubric}.\n"
            f"Недавние темы (не повторяй):\n{recent}\nОтветь только темой, одной строкой.",
            60)
    text = await ask(
        f"Напиши пост на тему: «{topic}». До 800 символов, цепляющее первое предложение, "
        "в конце вопрос к подписчикам, 1-3 уместных эмодзи.")
    photo = None
    name = await ask(
        f"Из текста выбери одного главного музыкального артиста или группу. "
        f"Ответь только именем, а если артиста нет, ответь NONE.\n\n{text}",
        20, 0.0)
    if name and name.upper() != "NONE" and len(name) < 60:
        photo = await artist_photo(name)
    return Draft("post", text=text, photo=photo, topic=topic)


async def build_chart(source: str = "yandex") -> Draft:
    name, tracks = await get_tracks(source)
    lines = []
    for i, t in enumerate(tracks, 1):
        label = html.escape(t.label)
        lines.append(f'{i}. <a href="{t.url}">{label}</a>' if t.url else f"{i}. {label}")
    hook = await ask(
        f"Топ-10 {name} сейчас:\n" + "\n".join(t.label for t in tracks)
        + "\nНапиши 1-2 коротких предложения-подводки к чарту. Не придумывай факты о треках.",
        150)
    text = f"🔥 <b>Чарт {name}</b>\n\n{hook}\n\n" + "\n".join(lines)
    photo = await make_collage([t.cover for t in tracks[:4] if t.cover])
    return Draft("chart", text=text, photo=photo, topic=f"чарт {name}")


async def build_poll(source: str = "yandex") -> Draft:
    name, tracks = await get_tracks(source)
    tracks = [t for t in tracks if t.cover]
    picked = random.sample(tracks, min(4, len(tracks)))
    photo = await make_collage([t.cover for t in picked])
    return Draft(
        "poll", photo=photo, topic=f"опрос по чарту {name}",
        text="🎧 <b>Голосуем!</b> Какой трек сегодня на повторе?",
        poll={"q": "Какой трек лучше?", "options": [t.label[:100] for t in picked]},
    )


# ---------- отправка ----------
TAG_RE = re.compile(r"<[^>]+>")


async def _send(chat_id, text: str | None, photo: bytes | None) -> None:
    """Отправка с запасным вариантом: если Telegram не разобрал HTML, шлём без форматирования."""
    for plain in (False, True):
        t = TAG_RE.sub("", html.unescape(text)) if (plain and text) else text
        pm = None if plain else ParseMode.HTML
        try:
            if photo and t and len(t) <= 1024:
                await bot.send_photo(chat_id, BufferedInputFile(photo, "img.jpg"),
                                     caption=t, parse_mode=pm)
            else:
                if photo:
                    await bot.send_photo(chat_id, BufferedInputFile(photo, "img.jpg"))
                if t:
                    await bot.send_message(chat_id, t, parse_mode=pm,
                                           disable_web_page_preview=True)
            return
        except TelegramBadRequest as e:
            if plain or "parse entities" not in str(e):
                raise


async def send_draft(chat_id, d: Draft, with_poll: bool = True) -> None:
    await _send(chat_id, d.text, d.photo)
    if d.poll and with_poll:
        await bot.send_poll(chat_id, d.poll["q"], d.poll["options"], is_anonymous=True)


async def publish(d: Draft) -> None:
    await send_draft(CHANNEL_ID, d)
    remember(d.topic or d.kind)


def kb(draft_id: str, regen: bool) -> InlineKeyboardMarkup:
    row = [InlineKeyboardButton(text="✅ Опубликовать", callback_data=f"pub:{draft_id}")]
    if regen:
        row.append(InlineKeyboardButton(text="🔄 Заново", callback_data=f"re:{draft_id}"))
    row.append(InlineKeyboardButton(text="🗑 Отмена", callback_data=f"del:{draft_id}"))
    return InlineKeyboardMarkup(inline_keyboard=[row])


async def deliver(d: Draft, to_chat: int | None = None) -> None:
    """Публикует сразу (автономный режим) или присылает админу на проверку."""
    if not MODERATE and to_chat is None:
        await publish(d)
        return
    targets = [to_chat] if to_chat else list(ADMINS)
    draft_id = uuid4().hex[:10]
    DRAFTS[draft_id] = d
    for chat in targets:
        await send_draft(chat, d, with_poll=False)
        info = "Черновик"
        if d.poll:
            info += "\n📊 Опрос: <b>" + html.escape(d.poll["q"]) + "</b>\n" + \
                    "\n".join(f"• {html.escape(o)}" for o in d.poll["options"])
        await bot.send_message(chat, info, reply_markup=kb(draft_id, d.kind == "post"))


# ---------- ручные команды (только админы) ----------
dp.message.filter(F.from_user.id.in_(ADMINS))
dp.callback_query.filter(F.from_user.id.in_(ADMINS))


@dp.message(Command("start", "help"))
async def cmd_start(m: Message):
    await m.answer(
        "Бот работает сам по расписанию. Ручные команды:\n"
        "/ideas — идеи постов\n/post [тема] — пост на проверку\n"
        "/chart [yandex|deezer] — чарт\n/poll [yandex|deezer] — опрос\n"
        "/now — опубликовать пост в канал прямо сейчас\n/plan — расписание")


@dp.message(Command("ideas"))
async def cmd_ideas(m: Message):
    await m.answer(html.escape(await build_ideas()))


@dp.message(Command("post"))
async def cmd_post(m: Message, command: CommandObject):
    await m.answer("Пишу…")
    await deliver(await build_post(command.args), to_chat=m.chat.id)


@dp.message(Command("now"))
async def cmd_now(m: Message):
    await m.answer("Публикую…")
    await publish(await build_post())
    await m.answer("✅ Готово")


@dp.message(Command("chart"))
async def cmd_chart(m: Message, command: CommandObject):
    src = (command.args or "yandex").strip().lower()
    if src not in SOURCES:
        return await m.answer("Источники: " + ", ".join(SOURCES))
    await deliver(await build_chart(src), to_chat=m.chat.id)


@dp.message(Command("poll"))
async def cmd_poll(m: Message, command: CommandObject):
    src = (command.args or "yandex").strip().lower()
    if src not in SOURCES:
        return await m.answer("Источники: " + ", ".join(SOURCES))
    await deliver(await build_poll(src), to_chat=m.chat.id)


@dp.message(Command("plan"))
async def cmd_plan(m: Message):
    names = {"chart": "чарт", "post": "пост", "poll": "опрос"}
    lines = [f"{h:02d}:{mi:02d} ({d}) — {names[k]}" for k, h, mi, d in SCHEDULE]
    await m.answer("\n".join(lines) + f"\nПояс: {TZ}. Модерация: {'вкл' if MODERATE else 'выкл'}")


@dp.callback_query(F.data.startswith(("pub:", "del:", "re:")))
async def on_button(c: CallbackQuery):
    action, draft_id = c.data.split(":")
    d = DRAFTS.get(draft_id)
    if not d:
        return await c.answer("Черновик устарел", show_alert=True)
    if action == "pub":
        await publish(d)
        DRAFTS.pop(draft_id, None)
        await c.message.edit_text("✅ Опубликовано")
    elif action == "del":
        DRAFTS.pop(draft_id, None)
        await c.message.edit_text("🗑 Отменено")
    elif action == "re":
        DRAFTS.pop(draft_id, None)
        await c.message.edit_text("🔄 Генерирую заново…")
        await deliver(await build_post(), to_chat=c.message.chat.id)
    await c.answer()


# ---------- автопостинг ----------
async def job(kind: str):
    try:
        builder = {"chart": build_chart, "post": build_post, "poll": build_poll}[kind]
        await deliver(await builder())
    except Exception as e:
        log.exception("job %s failed", kind)
        for a in ADMINS:
            try:
                await bot.send_message(a, f"⚠️ Задача «{kind}» не выполнена: {html.escape(str(e))[:300]}")
            except Exception:
                pass


# ---------- веб-сервер для Render + самопинг ----------
async def start_web() -> None:
    app = web.Application()
    app.router.add_get("/", lambda r: web.Response(text="ok"))
    app.router.add_get("/health", lambda r: web.Response(text="ok"))
    runner = web.AppRunner(app)
    await runner.setup()
    await web.TCPSite(runner, "0.0.0.0", PORT).start()


async def keep_alive() -> None:
    """Render Free засыпает без входящих запросов: бьём в свой публичный URL."""
    if not SELF_URL:
        return
    while True:
        await asyncio.sleep(600)
        try:
            async with aiohttp.ClientSession() as s:
                await s.get(f"{SELF_URL}/health", timeout=aiohttp.ClientTimeout(total=20))
        except Exception:
            pass


async def main():
    await start_web()
    sched = AsyncIOScheduler(timezone=TZ)
    for kind, h, mi, days in SCHEDULE:
        sched.add_job(job, CronTrigger(hour=h, minute=mi, day_of_week=days, timezone=TZ),
                      args=[kind], misfire_grace_time=600)
    sched.start()
    asyncio.create_task(keep_alive())
    await bot.delete_webhook(drop_pending_updates=True)
    await dp.start_polling(bot)


if __name__ == "__main__":
    asyncio.run(main())
