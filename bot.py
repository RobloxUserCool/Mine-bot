import os
import sqlite3
import asyncio
from aiogram import Bot, Dispatcher, F
from aiogram.filters import CommandStart
from aiogram.types import Message, ReplyKeyboardMarkup, KeyboardButton

TOKEN = os.getenv("BOT_TOKEN")
UNIT = 1  # 1 единица = 0.000001 BTC, храним целыми числами, чтобы не было ошибок float

db = sqlite3.connect("miner.db", check_same_thread=False)
db.execute("CREATE TABLE IF NOT EXISTS users (user_id INTEGER PRIMARY KEY, units INTEGER DEFAULT 0)")
db.commit()


def add_units(uid: int, n: int) -> None:
    db.execute(
        "INSERT INTO users(user_id, units) VALUES(?, ?) "
        "ON CONFLICT(user_id) DO UPDATE SET units = units + excluded.units",
        (uid, n),
    )
    db.commit()


def get_units(uid: int) -> int:
    row = db.execute("SELECT units FROM users WHERE user_id=?", (uid,)).fetchone()
    return row[0] if row else 0


def fmt(units: int) -> str:
    # 1 000 000 единиц = 1 BTC, выводим точно, без float
    return f"{units // 1_000_000}.{units % 1_000_000:06d}"


keyboard = ReplyKeyboardMarkup(
    keyboard=[[KeyboardButton(text="⛏ Клик"), KeyboardButton(text="🏦 Банк")]],
    resize_keyboard=True,
)

dp = Dispatcher()


@dp.message(CommandStart())
async def start(message: Message):
    await message.answer(
        "Добро пожаловать в майнер! Жми «⛏ Клик», чтобы добывать BTC.\n"
        "«🏦 Банк» покажет твой баланс.",
        reply_markup=keyboard,
    )


@dp.message(F.text == "⛏ Клик")
async def click(message: Message):
    add_units(message.from_user.id, UNIT)
    await message.answer("+ 0.000001 BTC прибавлен")


@dp.message(F.text == "🏦 Банк")
async def bank(message: Message):
    total = get_units(message.from_user.id)
    await message.answer(f"🏦 Твой банк: {fmt(total)} BTC")


async def main():
    if not TOKEN:
        raise RuntimeError("Не задана переменная окружения BOT_TOKEN")
    bot = Bot(token=TOKEN)
    await dp.start_polling(bot)


if __name__ == "__main__":
    asyncio.run(main())
