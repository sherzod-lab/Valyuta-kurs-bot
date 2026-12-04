import asyncio
import html
import logging
import os
import re
import sqlite3
import time

import aiohttp
from aiohttp import web
from aiogram import BaseMiddleware, Bot, Dispatcher, F
from aiogram.client.default import DefaultBotProperties
from aiogram.enums import ParseMode
from aiogram.exceptions import TelegramBadRequest
from aiogram.filters import Command
from aiogram.types import (
    BotCommand, CallbackQuery, ErrorEvent,
    InlineKeyboardButton, InlineKeyboardMarkup, Message,
)

# ---------- Sozlamalar ----------
TOKEN = os.getenv("BOT_TOKEN")
if not TOKEN:
    raise SystemExit("BOT_TOKEN topilmadi")

logging.basicConfig(level=logging.INFO)

CBU_URL = "https://cbu.uz/uz/arkhiv-kursov-valyut/json/"
CACHE_SECONDS = 600   # kursni 10 daqiqa xotirada saqlash
PAGE_SIZE = 10        # "Barcha valyutalar" sahifasida nechtadan
NBSP = "\u00a0"
POPULAR = ["USD", "EUR", "RUB", "GBP", "CNY", "KZT", "TRY", "JPY", "CHF", "KRW", "AED"]

ALIASES = {
    "som": "UZS", "sum": "UZS",
    "dollar": "USD", "$": "USD",
    "yevro": "EUR", "evro": "EUR", "euro": "EUR", "€": "EUR",
    "rubl": "RUB", "rubel": "RUB",
    "funt": "GBP", "yuan": "CNY", "tenge": "KZT", "lira": "TRY",
    "iyena": "JPY", "yena": "JPY", "yen": "JPY", "frank": "CHF",
}
STOP = {"ga", "to", "dan", "in", "necha", "qancha", "va", "bu"}
NUM_RE = re.compile(r"^\s*(\d[\d\s]*(?:[.,]\d+)?)\s*(.*)$", re.S)

bot = Bot(TOKEN, default=DefaultBotProperties(parse_mode=ParseMode.HTML))
dp = Dispatcher()

_cache = {"time": 0.0, "rates": {}, "date": ""}
_lock = asyncio.Lock()

# ---------- Statistika (foydalanuvchilarni hisoblash) ----------
DATABASE_URL = os.getenv("DATABASE_URL")   # Neon (Postgres) havolasi
ADMIN_ID = int(os.getenv("ADMIN_ID", "0"))  # sizning Telegram ID'ingiz
_pool = None   # Postgres ulanishi
_lite = None   # SQLite (zaxira, DATABASE_URL bo'lmasa)


async def db_init():
    global _pool, _lite
    if DATABASE_URL:
        import asyncpg
        # Neon havolasidagi channel_binding asyncpg'ga to'g'ri kelmaydi, olib tashlaymiz
        url = re.sub(r"([?&])channel_binding=[^&]*&?", r"\1", DATABASE_URL).rstrip("?&")
        _pool = await asyncpg.create_pool(url, min_size=1, max_size=3)
        await _pool.execute(
            "CREATE TABLE IF NOT EXISTS users ("
            "id BIGINT PRIMARY KEY, first_seen BIGINT, last_seen BIGINT, source TEXT)"
        )
    else:
        logging.warning("DATABASE_URL yo'q: SQLite ishlatilmoqda (deploy'da o'chib ketadi)")
        _lite = sqlite3.connect("users.db")
        _lite.execute(
            "CREATE TABLE IF NOT EXISTS users ("
            "id INTEGER PRIMARY KEY, first_seen INTEGER, last_seen INTEGER, source TEXT)"
        )
        _lite.commit()


async def touch_user(uid, source=None):
    """Foydalanuvchini yozadi. Yangi bo'lsa True qaytaradi."""
    now = int(time.time())
    if _pool:
        row = await _pool.fetchrow(
            "INSERT INTO users (id, first_seen, last_seen, source) VALUES ($1,$2,$2,$3) "
            "ON CONFLICT (id) DO UPDATE SET last_seen=EXCLUDED.last_seen "
            "RETURNING (xmax = 0) AS new",
            uid, now, source,
        )
        return bool(row["new"])
    exists = _lite.execute("SELECT 1 FROM users WHERE id=?", (uid,)).fetchone()
    if exists:
        _lite.execute("UPDATE users SET last_seen=? WHERE id=?", (now, uid))
    else:
        _lite.execute("INSERT INTO users VALUES (?,?,?,?)", (uid, now, now, source))
    _lite.commit()
    return not exists


async def q_one(sql_pg, sql_lite, *args):
    if _pool:
        return await _pool.fetchval(sql_pg, *args)
    return _lite.execute(sql_lite, args).fetchone()[0]


class TrackUsers(BaseMiddleware):
    async def __call__(self, handler, event, data):
        user = getattr(event, "from_user", None)
        if user and (_pool or _lite):
            try:
                source = None
                text = getattr(event, "text", None) or ""
                if text.startswith("/start ") and len(text.split(maxsplit=1)) == 2:
                    source = text.split(maxsplit=1)[1][:30]
                if await touch_user(user.id, source) and ADMIN_ID:
                    name = html.escape(user.first_name or "")
                    extra = f" ({html.escape(source)})" if source else ""
                    await bot.send_message(ADMIN_ID, f"🆕 Yangi foydalanuvchi: {name}{extra}")
            except Exception:
                logging.exception("Statistika xatosi")
        return await handler(event, data)


dp.message.outer_middleware(TrackUsers())
dp.callback_query.outer_middleware(TrackUsers())

# ---------- Matnlar va tugmalar ----------
def btn(text, data):
    return InlineKeyboardButton(text=text, callback_data=data)

MENU_KB = InlineKeyboardMarkup(inline_keyboard=[
    [btn("💱 Asosiy kurslar", "popular"), btn("📋 Barcha valyutalar", "all:0")],
    [btn("🔄 Konvertor", "convert"), btn("ℹ️ Yordam", "help")],
])
HOME_KB = InlineKeyboardMarkup(inline_keyboard=[[btn("🏠 Menyu", "menu")]])
RESULT_KB = InlineKeyboardMarkup(inline_keyboard=[
    [btn("🔄 Yana konvertatsiya", "convert")],
    [btn("🏠 Menyu", "menu")],
])

CONVERT_TEXT = (
    "🔄 <b>Konvertor</b>\n\n"
    "Summa va valyutani yozib yuboring:\n\n"
    "• <code>45000 UZS USD</code> — 45 000 so'm necha dollar\n"
    "• <code>10 USD UZS</code> — 10 dollar necha so'm\n"
    "• <code>10 USD RUB</code> — 10 dollar necha rubl\n"
    "• <code>100 EUR</code> — 100 yevro boshqa valyutalarda\n"
    "• <code>45000</code> — 45 000 so'm asosiy valyutalarda\n\n"
    "Valyutani kod (USD, EUR, RUB) yoki nom (dollar, yevro, rubl, so'm) "
    "bilan yozishingiz mumkin."
)
HELP_TEXT = (
    "ℹ️ <b>Yordam</b>\n\n"
    "💱 <b>Asosiy kurslar</b> — eng ko'p kerak bo'ladigan valyutalar.\n"
    "📋 <b>Barcha valyutalar</b> — to'liq ro'yxat (sahifalar bilan).\n"
    "🔄 <b>Konvertor</b> — summani istalgan valyutaga o'girish.\n\n"
    "⚠️ Kurslar O'zbekiston Markaziy bankining <b>rasmiy kursi</b> bo'lib, "
    "odatda kuniga bir marta yangilanadi. Banklar va almashtirish "
    "shoxobchalarida sotib olish/sotish kursi bundan farq qilishi mumkin."
)
FAIL_TEXT = "😔 Hozir Markaziy bank saytiga ulanib bo'lmadi. Birozdan so'ng qayta urinib ko'ring."

# ---------- Yordamchi funksiyalar ----------
def flag(code):
    # valyuta kodining dastlabki 2 harfi = davlat kodi (USD→US, RUB→RU, EUR→EU)
    if not code.isalpha() or code[0] == "X" or code == "ANG":
        return "🌐"
    return "".join(chr(0x1F1E6 + ord(c) - 65) for c in code[:2].upper())


def fmt(x):
    if abs(x) >= 1:
        return f"{x:,.2f}".replace(",", NBSP)
    s = f"{x:.6f}".rstrip("0").rstrip(".")
    return s if s else "0"


def fmt_in(x):
    return f"{int(x):,}".replace(",", NBSP) if x == int(x) else fmt(x)


def change(diff):
    if diff > 0:
        return f"🔺 +{fmt(diff)}"
    if diff < 0:
        return f"🔻 -{fmt(-diff)}"
    return "▫️ o'zgarmagan"


def rate_block(code, info):
    return (
        f"{flag(code)} <b>{code}</b> · {html.escape(info['name'])}\n"
        f"└ {fmt(info['per_unit'])} so'm  {change(info['diff'])}"
    )


def date_key(s):  # "02.12.2026" -> (2026, 12, 2)
    d, m, y = s.split(".")
    return (int(y), int(m), int(d))


def parse_amount(s):
    s = re.sub(r"\s+", "", s)
    if re.fullmatch(r"\d{1,3}(,\d{3})+(\.\d+)?", s):  # 1,500 -> 1500
        s = s.replace(",", "")
    else:
        s = s.replace(",", ".")                        # 1,5 -> 1.5
    return float(s)


def resolve(token, rates):
    t = re.sub(r"[’ʻʼ‘`´']", "", token.lower())
    code = ALIASES.get(t, t.upper())
    return code if code in rates else None


# ---------- Markaziy bankdan kurs olish ----------
async def load():
    """(kurslar, sana) qaytaradi. Ulanib bo'lmasa va xotira bo'sh bo'lsa None."""
    if _cache["rates"] and time.time() - _cache["time"] < CACHE_SECONDS:
        return _cache["rates"], _cache["date"]
    async with _lock:
        if _cache["rates"] and time.time() - _cache["time"] < CACHE_SECONDS:
            return _cache["rates"], _cache["date"]
        try:
            timeout = aiohttp.ClientTimeout(total=15)
            async with aiohttp.ClientSession(timeout=timeout) as s:
                async with s.get(CBU_URL) as r:
                    r.raise_for_status()
                    data = await r.json(content_type=None)
            best = {}  # har valyutaning eng yangi sanadagi kursi
            for d in data:
                try:
                    nominal = float(d["Nominal"]) or 1.0
                    per_unit = float(d["Rate"]) / nominal
                    if per_unit <= 0:
                        continue
                    info = {
                        "name": d["CcyNm_UZ"],
                        "per_unit": per_unit,
                        "diff": float(d.get("Diff") or 0) / nominal,
                    }
                    key = date_key(d["Date"])
                    code = d["Ccy"]
                except (KeyError, ValueError, TypeError, ZeroDivisionError):
                    continue
                if code not in best or key > best[code][0]:
                    best[code] = (key, info, d["Date"])
            if not best:
                raise ValueError("bo'sh javob")
            rates = {"UZS": {"name": "O'zbekiston so'mi", "per_unit": 1.0, "diff": 0.0}}
            for code, (_, info, _) in best.items():
                rates[code] = info
            latest = max(best.values(), key=lambda v: v[0])[2]
            _cache.update(time=time.time(), rates=rates, date=latest)
        except Exception:
            logging.exception("Markaziy bank ma'lumotini olib bo'lmadi")
            if not _cache["rates"]:
                return None
        return _cache["rates"], _cache["date"]


# ---------- Xabarni ko'rsatish ----------
async def show(target, text, kb=None):
    """Tugma bosilsa xabarni almashtiradi, oddiy xabarga yangi javob yuboradi."""
    if kb is None:
        kb = MENU_KB
    if isinstance(target, CallbackQuery):
        msg = target.message
        if not isinstance(msg, Message):
            return
        try:
            await msg.edit_text(text, reply_markup=kb)
        except TelegramBadRequest as e:
            if "not modified" not in str(e):
                await msg.answer(text, reply_markup=kb)
    else:
        await target.answer(text, reply_markup=kb)


async def view_popular(target):
    data = await load()
    if not data:
        return await show(target, FAIL_TEXT)
    rates, date = data
    blocks = [rate_block(c, rates[c]) for c in POPULAR if c in rates]
    text = (
        f"💱 <b>Markaziy bank kursi</b>\n📅 {date}\n\n"
        + "\n\n".join(blocks)
        + "\n\n<i>Banklarda sotib olish/sotish kursi farq qilishi mumkin.</i>"
    )
    await show(target, text, MENU_KB)


def page_kb(page, pages):
    nav = []
    if page > 0:
        nav.append(btn("◀️", f"all:{page - 1}"))
    nav.append(btn(f"{page + 1}/{pages}", "noop"))
    if page < pages - 1:
        nav.append(btn("▶️", f"all:{page + 1}"))
    return InlineKeyboardMarkup(inline_keyboard=[nav, [btn("🏠 Menyu", "menu")]])


async def view_all(target, page):
    data = await load()
    if not data:
        return await show(target, FAIL_TEXT)
    rates, date = data
    codes = [c for c in POPULAR if c in rates] + sorted(
        c for c in rates if c not in POPULAR and c != "UZS"
    )
    pages = max(1, -(-len(codes) // PAGE_SIZE))
    page = min(max(page, 0), pages - 1)
    chunk = codes[page * PAGE_SIZE:(page + 1) * PAGE_SIZE]
    text = (
        f"📋 <b>Barcha valyutalar</b>\n📅 {date}\n\n"
        + "\n\n".join(rate_block(c, rates[c]) for c in chunk)
    )
    await show(target, text, page_kb(page, pages))


# ---------- Buyruqlar ----------
@dp.message(Command("start"))
async def cmd_start(m: Message):
    name = html.escape(m.from_user.first_name) if m.from_user else "do'stim"
    await m.answer(
        f"Salom, <b>{name}</b>! 👋\n"
        "Men O'zbekiston Markaziy banki rasmiy kurslari bo'yicha valyuta botiman.\n\n"
        "Quyidagi tugmalardan birini tanlang 👇",
        reply_markup=MENU_KB,
    )


@dp.message(Command("kurs"))
async def cmd_kurs(m: Message):
    await view_popular(m)


@dp.message(Command("help"))
async def cmd_help(m: Message):
    await m.answer(HELP_TEXT + "\n\n" + CONVERT_TEXT, reply_markup=MENU_KB)


@dp.message(Command("stats"))
async def cmd_stats(m: Message):
    # Faqat admin uchun
    if not ADMIN_ID or not m.from_user or m.from_user.id != ADMIN_ID:
        return
    if not (_pool or _lite):
        return await m.answer("Statistika bazasi ulanmagan.")
    now = int(time.time())
    total = await q_one("SELECT COUNT(*) FROM users", "SELECT COUNT(*) FROM users")
    a1 = await q_one("SELECT COUNT(*) FROM users WHERE last_seen>$1",
                     "SELECT COUNT(*) FROM users WHERE last_seen>?", now - 86400)
    a7 = await q_one("SELECT COUNT(*) FROM users WHERE last_seen>$1",
                     "SELECT COUNT(*) FROM users WHERE last_seen>?", now - 7 * 86400)
    n1 = await q_one("SELECT COUNT(*) FROM users WHERE first_seen>$1",
                     "SELECT COUNT(*) FROM users WHERE first_seen>?", now - 86400)
    n7 = await q_one("SELECT COUNT(*) FROM users WHERE first_seen>$1",
                     "SELECT COUNT(*) FROM users WHERE first_seen>?", now - 7 * 86400)
    await m.answer(
        "📊 <b>Statistika</b>\n\n"
        f"👥 Jami: <b>{total}</b>\n"
        f"🆕 Yangi: 24 soatda <b>{n1}</b> · 7 kunda <b>{n7}</b>\n"
        f"🟢 Faol: 24 soatda <b>{a1}</b> · 7 kunda <b>{a7}</b>"
    )


# ---------- Tugmalar ----------
@dp.callback_query()
async def on_callback(c: CallbackQuery):
    try:
        await c.answer()  # darhol javob, aylanib turuvchi belgi qolmasin
    except TelegramBadRequest:
        pass
    d = c.data or ""
    if d == "menu":
        await show(c, "🏠 <b>Bosh menyu</b>\nTugmalardan birini tanlang 👇", MENU_KB)
    elif d == "popular":
        await view_popular(c)
    elif d.startswith("all:"):
        try:
            page = int(d.split(":")[1])
        except ValueError:
            page = 0
        await view_all(c, page)
    elif d == "convert":
        await show(c, CONVERT_TEXT, HOME_KB)
    elif d == "help":
        await show(c, HELP_TEXT, HOME_KB)


# ---------- Konvertor (oddiy matn) ----------
async def not_understood(m: Message):
    await m.answer("Tushunmadim 🤔\n\n" + CONVERT_TEXT, reply_markup=MENU_KB)


@dp.message(F.text)
async def on_text(m: Message):
    text = (m.text or "").strip()
    mt = NUM_RE.match(text) if len(text) <= 100 else None
    if not mt:
        return await not_understood(m)
    try:
        amount = parse_amount(mt.group(1))
    except ValueError:
        return await not_understood(m)
    if not 0 < amount < 1e12:
        return await m.answer(
            "Summa noto'g'ri. 0 dan katta va juda katta bo'lmagan son yozing.",
            reply_markup=MENU_KB,
        )

    words = [w.strip(".,?!:;") for w in re.split(r"[\s>→=\-]+", mt.group(2))]
    tokens = [w for w in words if w and w.lower() not in STOP]
    if len(tokens) > 2:
        return await not_understood(m)

    data = await load()
    if not data:
        return await m.answer(FAIL_TEXT, reply_markup=MENU_KB)
    rates, date = data

    codes = [resolve(t, rates) for t in tokens]
    for t, code in zip(tokens, codes):
        if code is None:
            return await m.answer(
                f"«{html.escape(t)}» valyutasi topilmadi 🤔\n"
                "Kod (USD, EUR, RUB) yoki nom (dollar, yevro, rubl, so'm) yozing.\n"
                "Barcha kodlar: «📋 Barcha valyutalar».",
                reply_markup=MENU_KB,
            )

    assumed = not codes
    src = codes[0] if codes else "UZS"
    if len(codes) == 2:
        targets = [codes[1]]
    else:
        targets = (["UZS"] if src != "UZS" else []) + [
            c for c in POPULAR if c in rates and c != src
        ]

    in_uzs = amount * rates[src]["per_unit"]
    lines = [f"{flag(src)} <b>{fmt_in(amount)} {src}</b> =", ""]
    for t in targets:
        lines.append(f"{flag(t)} <b>{fmt(in_uzs / rates[t]['per_unit'])}</b> {t}")
    lines += ["", f"📅 Markaziy bank kursi, {date}"]
    if assumed:
        lines.append("<i>Valyuta yozilmagani uchun so'm deb hisoblandi.</i>")
    await m.answer("\n".join(lines), reply_markup=RESULT_KB)


# ---------- Xatolar, server, ishga tushirish ----------
@dp.error()
async def on_error(event: ErrorEvent):
    logging.exception("Kutilmagan xato: %s", event.exception)
    return True


async def health(request):
    return web.Response(text="OK")


async def main():
    app = web.Application()
    app.router.add_get("/", health)
    runner = web.AppRunner(app)
    await runner.setup()
    await web.TCPSite(runner, "0.0.0.0", int(os.getenv("PORT", 8080))).start()

    try:
        await db_init()
    except Exception:
        logging.exception("Statistika bazasiga ulanib bo'lmadi (bot baribir ishlaydi)")

    await bot.delete_webhook(drop_pending_updates=True)
    try:
        await bot.set_my_commands([
            BotCommand(command="start", description="Bosh menyu"),
            BotCommand(command="kurs", description="Asosiy kurslar"),
            BotCommand(command="help", description="Yordam"),
        ])
    except Exception:
        logging.exception("Buyruqlar menyusini o'rnatib bo'lmadi")
    await dp.start_polling(bot)


asyncio.run(main())
