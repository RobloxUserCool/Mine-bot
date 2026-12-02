import os
import sqlite3
import asyncio
import threading
from http.server import HTTPServer, BaseHTTPRequestHandler
from aiogram import Bot, Dispatcher, F
from aiogram.filters import CommandStart
from aiogram.types import (
    Message, CallbackQuery, ReplyKeyboardMarkup, KeyboardButton,
    InlineKeyboardMarkup, InlineKeyboardButton,
)

TOKEN = os.getenv("BOT_TOKEN")
PORT = int(os.getenv("PORT", "10000"))
BASE_PRICE = 100  # 100 единиц = 0.000100 BTC

db = sqlite3.connect("miner.db", check_same_thread=False)
db.execute(
    "CREATE TABLE IF NOT EXISTS players ("
    "user_id INTEGER PRIMARY KEY, units INTEGER DEFAULT 0, "
    "power INTEGER DEFAULT 1, bought INTEGER DEFAULT 0)"
)
db.commit()

# id последнего сообщения «+ BTC прибавлен» у каждого пользователя
last_click_msg: dict[int, int] = {}


class PingHandler(BaseHTTPRequestHandler):
    def do_GET(self):
        self.send_response(200)
        self.send_header("Content-Type", "text/plain; charset=utf-8")
        self.end_headers()
        self.wfile.write("Bot is running".encode("utf-8"))

    def log_message(self, *args):
        pass


def run_web_server():
    HTTPServer(("0.0.0.0", PORT), PingHandler).serve_forever()


def get_player(uid: int) -> tuple[int, int, int]:
    row = db.execute(
        "SELECT units, power, bought FROM players WHERE user_id=?", (uid,)
    ).fetchone()
    return row if row else (0, 1, 0)


def save_player(uid: int, units: int, power: int, bought: int) -> None:
    db.execute(
        "INSERT INTO players(user_id, units, power, bought) VALUES(?, ?, ?, ?) "
        "ON CONFLICT(user_id) DO UPDATE SET units=excluded.units, "
        "power=excluded.power, bought=excluded.bought",
        (uid, units, power, bought),
    )
    db.commit()


def upgrade_price(bought: int) -> int:
    return BASE_PRICE * (2 ** bought)


def fmt(units: int) -> str:
    return f"{units // 1_000_000}.{units % 1_000_000:06d}"


keyboard = ReplyKeyboardMarkup(
    keyboard=[[
        KeyboardButton(text="⛏ Клик"),
        KeyboardButton(text="🏦 Банк"),
        KeyboardButton(text="🛒 Магазин"),
    ]],
    resize_keyboard=True,
)

dp = Dispatcher()


def shop_text(bought: int) -> str:
    return f"+ 1 сила клика - {fmt(upgrade_price(bought))} BTC"


def shop_markup() -> InlineKeyboardMarkup:
    return InlineKeyboardMarkup(inline_keyboard=[[
        InlineKeyboardButton(text="Купить", callback_data="buy")
    ]])


@dp.message(CommandStart())
async def start(message: Message):
    await message.answer(
        "Добро пожаловать в майнер! Жми «⛏ Клик», чтобы добывать BTC.\n"
        "«🏦 Банк» покажет твой баланс, «🛒 Магазин» — улучшения.",
        reply_markup=keyboard,
    )


@dp.message(F.text == "⛏ Клик")
async def click(message: Message):
    uid = message.from_user.id
    units, power, bought = get_player(uid)
    units += power
    save_player(uid, units, power, bought)

    # удаляем предыдущее сообщение о клике, чтобы не засорять чат
    old_id = last_click_msg.get(uid)
    if old_id:
        try:
            await message.bot.delete_message(message.chat.id, old_id)
        except Exception:
            pass

    sent = await message.answer(f"+ {fmt(power)} BTC прибавлен")
    last_click_msg[uid] = sent.message_id


@dp.message(F.text == "🏦 Банк")
async def bank(message: Message):
    units, _, _ = get_player(message.from_user.id)
    await message.answer(f"🏦 Твой банк: {fmt(units)} BTC")


@dp.message(F.text == "🛒 Магазин")
async def shop(message: Message):
    _, _, bought = get_player(message.from_user.id)
    await message.answer(shop_text(bought), reply_markup=shop_markup())


@dp.callback_query(F.data == "buy")
async def buy(callback: CallbackQuery):
    uid = callback.from_user.id
    units, power, bought = get_player(uid)
    price = upgrade_price(bought)

    if units < price:
        await callback.answer("Недостаточно BTC", show_alert=True)
        return

    units -= price
    power += 1
    bought += 1
    save_player(uid, units, power, bought)

    await callback.message.edit_text(shop_text(bought), reply_markup=shop_markup())
    await callback.answer(f"Куплено! Сила клика: {power}")


async def main():
    if not TOKEN:
        raise RuntimeError("Не задана переменная окружения BOT_TOKEN")
    threading.Thread(target=run_web_server, daemon=True).start()
    bot = Bot(token=TOKEN)
    await dp.start_polling(bot)


if __name__ == "__main__":
    asyncio.run(main())
