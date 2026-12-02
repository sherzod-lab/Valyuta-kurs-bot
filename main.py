import asyncio, os, re, time
import aiohttp
from aiohttp import web
from aiogram import Bot, Dispatcher, F
from aiogram.filters import Command
from aiogram.types import Message, CallbackQuery, InlineKeyboardMarkup, InlineKeyboardButton

TOKEN = os.getenv("BOT_TOKEN")
if not TOKEN:
    raise SystemExit("BOT_TOKEN topilmadi")

bot = Bot(TOKEN)
dp = Dispatcher()

CBU_URL = "https://cbu.uz/uz/arkhiv-kursov-valyut/json/"
POPULAR = ["USD", "EUR", "RUB", "GBP", "CNY", "KZT", "TRY", "JPY", "CHF", "KRW", "AED"]
_cache = {"time": 0, "rates": {}, "date": ""}

MENU = InlineKeyboardMarkup(inline_keyboard=[
    [InlineKeyboardButton(text="💱 Asosiy kurslar", callback_data="popular")],
    [InlineKeyboardButton(text="📋 Barcha valyutalar", callback_data="all")],
    [InlineKeyboardButton(text="🔄 Konvertor", callback_data="convert")],
])

HELP_CONVERT = (
    "🔄 Konvertor\n\n"
    "Summa va valyuta kodlarini yozing:\n"
    "• 10 USD UZS: 10 dollar necha so'm\n"
    "• 10 USD RUB: 10 dollar necha rubl\n"
    "• 45000 UZS EUR: 45 000 so'm necha yevro\n"
    "• 45000 UZS: asosiy valyutalarning hammasida\n\n"
    "UZS = so'm. Kodlar: USD, EUR, RUB, GBP, CNY, KZT..."
)

PATTERN = re.compile(r"^([\d\s]+(?:[.,]\d+)?)\s*([A-Za-z]{3})(?:\s+([A-Za-z]{3}))?$")


def flag(code):
    # valyuta kodining dastlabki 2 harfi = davlat kodi (USD→US, RUB→RU, EUR→EU)
    if code.startswith("X"):
        return "🌐"
    return "".join(chr(0x1F1E6 + ord(c) - 65) for c in code[:2])


def fmt(x):
    return f"{x:,.2f}".replace(",", " ")


async def get_rates():
    if _cache["rates"] and time.time() - _cache["time"] < 600:
        return _cache["rates"], _cache["date"]
    try:
        async with aiohttp.ClientSession() as s:
            async with s.get(CBU_URL, timeout=aiohttp.ClientTimeout(total=15)) as r:
                data = await r.json(content_type=None)
    except Exception:
        if _cache["rates"]:
            return _cache["rates"], _cache["date"]
        raise
    rates = {"UZS": {"name": "O'zbekiston so'mi", "per_unit": 1.0, "diff": 0}}
    for d in data:
        rates[d["Ccy"]] = {
            "name": d["CcyNm_UZ"],
            "per_unit": float(d["Rate"]) / float(d["Nominal"]),
            "diff": float(d["Diff"] or 0),
        }
    _cache.update(time=time.time(), rates=rates, date=data[0]["Date"])
    return rates, data[0]["Date"]


def rate_line(code, info):
    arrow = "🔺" if info["diff"] > 0 else "🔻" if info["diff"] < 0 else "▫️"
    return f"{flag(code)} {code} {info['name']}: {fmt(info['per_unit'])} so'm {arrow}"


async def send_popular(msg: Message):
    rates, date = await get_rates()
    lines = [rate_line(k, rates[k]) for k in POPULAR if k in rates]
    await msg.answer(f"💱 Markaziy bank kursi ({date}):\n\n" + "\n".join(lines), reply_markup=MENU)


@dp.message(Command("start"))
async def start(m: Message):
    await m.answer("Salom! 👋 Men valyuta kurslari botiman.\nTugmalardan birini tanlang:", reply_markup=MENU)


@dp.message(Command("kurs"))
async def kurs(m: Message):
    await send_popular(m)


@dp.callback_query(F.data == "popular")
async def popular(c: CallbackQuery):
    await send_popular(c.message)
    await c.answer()


@dp.callback_query(F.data == "all")
async def all_rates(c: CallbackQuery):
    rates, date = await get_rates()
    chunk = f"📋 Barcha valyutalar ({date}):\n\n"
    for k, v in rates.items():
        if k == "UZS":
            continue
        line = rate_line(k, v) + "\n"
        if len(chunk) + len(line) > 3500:
            await c.message.answer(chunk)
            chunk = ""
        chunk += line
    await c.message.answer(chunk, reply_markup=MENU)
    await c.answer()


@dp.callback_query(F.data == "convert")
async def convert_help(c: CallbackQuery):
    await c.message.answer(HELP_CONVERT)
    await c.answer()


@dp.message(F.text)
async def convert(m: Message):
    mt = PATTERN.match(m.text.strip())
    if not mt:
        await m.answer(HELP_CONVERT, reply_markup=MENU)
        return
    amount = float(mt.group(1).replace(" ", "").replace(",", "."))
    src = mt.group(2).upper()
    dst = mt.group(3).upper() if mt.group(3) else None
    rates, date = await get_rates()
    if src not in rates or (dst and dst not in rates):
        await m.answer("Bunday valyuta kodi topilmadi. Kodlarni «📋 Barcha valyutalar» da ko'ring.", reply_markup=MENU)
        return
    targets = [dst] if dst else [c for c in POPULAR + ["UZS"] if c != src and c in rates]
    in_uzs = amount * rates[src]["per_unit"]
    lines = [f"{flag(src)} {fmt(amount)} {src} ="]
    for t in targets:
        lines.append(f"{flag(t)} {fmt(in_uzs / rates[t]['per_unit'])} {t}")
    lines.append(f"\nMarkaziy bank kursi, {date}")
    await m.answer("\n".join(lines), reply_markup=MENU)


async def health(request):
    return web.Response(text="OK")


async def main():
    app = web.Application()
    app.router.add_get("/", health)
    runner = web.AppRunner(app)
    await runner.setup()
    await web.TCPSite(runner, "0.0.0.0", int(os.getenv("PORT", 8080))).start()
    await dp.start_polling(bot)


asyncio.run(main())
