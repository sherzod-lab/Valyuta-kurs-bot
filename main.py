import asyncio, os
import aiohttp
from aiohttp import web
from aiogram import Bot, Dispatcher
from aiogram.filters import Command
from aiogram.types import Message

TOKEN = os.getenv("BOT_TOKEN")
if not TOKEN:
    raise SystemExit("BOT_TOKEN topilmadi")

bot = Bot(TOKEN)
dp = Dispatcher()
CBU_URL = "https://cbu.uz/oz/arkhiv-kursov-valyut/json/"

@dp.message(Command("start"))
async def start(m: Message):
    await m.answer("Salom! Valyuta kurslarini ko'rish uchun /kurs yozing.")

@dp.message(Command("kurs"))
async def kurs(m: Message):
    async with aiohttp.ClientSession() as s:
        async with s.get(CBU_URL) as r:
            data = await r.json()
    lines = [f"{d['Ccy']}: {d['Rate']} so'm" for d in data if d["Ccy"] in {"USD", "EUR", "RUB"}]
    await m.answer("Markaziy bank kursi:\n" + "\n".join(lines))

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
