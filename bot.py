import os
import asyncio
import threading
from http.server import HTTPServer, BaseHTTPRequestHandler
import psycopg
from aiogram import Bot, Dispatcher, F
from aiogram.filters import CommandStart
from aiogram.types import (
    Message, CallbackQuery, ReplyKeyboardMarkup, KeyboardButton,
    InlineKeyboardMarkup, InlineKeyboardButton,
)

TOKEN = os.getenv("BOT_TOKEN")
DATABASE_URL = os.getenv("DATABASE_URL")
PORT = int(os.getenv("PORT", "10000"))
BASE_PRICE = 100  # 100 единиц = 0.000100 BTC

# Множители: уровень 0 = x1, после покупки 1-го улучшения x2 и т.д.
MULTS = [1, 2, 3, 4]
# Цены следующих множителей в единицах: x2 = 0.001000, x3 = 0.005000, x4 = 0.020000
MULT_PRICES = [1_000, 5_000, 20_000]

if not DATABASE_URL:
    raise RuntimeError("Не задана переменная окружения DATABASE_URL")

conn = psycopg.connect(DATABASE_URL, autocommit=True)
conn.execute(
    "CREATE TABLE IF NOT EXISTS players ("
    "user_id BIGINT PRIMARY KEY, units BIGINT DEFAULT 0, "
    "power BIGINT DEFAULT 1, bought INT DEFAULT 0)"
)
# добавляем колонку для множителя в уже существующую таблицу
conn.execute("ALTER TABLE players ADD COLUMN IF NOT EXISTS mult_level INT DEFAULT 0")
conn.execute(
    "CREATE TABLE IF NOT EXISTS chat_messages ("
    "user_id BIGINT NOT NULL, message_id BIGINT NOT NULL, "
    "PRIMARY KEY (user_id, message_id))"
)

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


def track(uid: int, *ids: int) -> None:
    for mid in ids:
        conn.execute(
            "INSERT INTO chat_messages(user_id, message_id) VALUES(%s, %s) "
            "ON CONFLICT DO NOTHING",
            (uid, mid),
        )


def pop_tracked(uid: int) -> list[int]:
    rows = conn.execute(
        "DELETE FROM chat_messages WHERE user_id=%s RETURNING message_id", (uid,)
    ).fetchall()
    return [r[0] for r in rows]


def get_player(uid: int) -> tuple[int, int, int, int]:
    """Возвращает (units, power, bought, mult_level)."""
    row = conn.execute(
        "SELECT units, power, bought, mult_level FROM players WHERE user_id=%s", (uid,)
    ).fetchone()
    return row if row else (0, 1, 0, 0)


def save_player(uid: int, units: int, power: int, bought: int, mult_level: int) -> None:
    conn.execute(
        "INSERT INTO players(user_id, units, power, bought, mult_level) "
        "VALUES(%s, %s, %s, %s, %s) "
        "ON CONFLICT (user_id) DO UPDATE SET units=EXCLUDED.units, "
        "power=EXCLUDED.power, bought=EXCLUDED.bought, mult_level=EXCLUDED.mult_level",
        (uid, units, power, bought, mult_level),
    )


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


def shop_view(power: int, bought: int, lvl: int) -> tuple[str, InlineKeyboardMarkup]:
    text = f"🛒 Магазин\nСила клика: {power}\nМножитель: x{MULTS[lvl]}"
    rows = [[
        InlineKeyboardButton(
            text=f"+ 1 сила клика - {fmt(upgrade_price(bought))} BTC",
            callback_data="buy_power",
        )
    ]]
    if lvl < len(MULT_PRICES):
        rows.append([
            InlineKeyboardButton(
                text=f"Х{MULTS[lvl + 1]} | BTC - {fmt(MULT_PRICES[lvl])}",
                callback_data="buy_mult",
            )
        ])
    rows.append([
        InlineKeyboardButton(text="Очистить всё", callback_data="clear", style="danger")
    ])
    return text, InlineKeyboardMarkup(inline_keyboard=rows)


async def wipe(bot, chat_id: int, ids: list[int]) -> None:
    ids = sorted(set(ids))
    for i in range(0, len(ids), 100):
        chunk = ids[i:i + 100]
        try:
            await bot.delete_messages(chat_id, chunk)
        except Exception:
            # если пакетное удаление не прошло, удаляем по одному
            for mid in chunk:
                try:
                    await bot.delete_message(chat_id, mid)
                except Exception:
                    pass


@dp.message(CommandStart())
async def start(message: Message):
    uid = message.from_user.id
    sent = await message.answer(
        "Добро пожаловать в майнер! Жми «⛏ Клик», чтобы добывать BTC.\n"
        "«🏦 Банк» покажет твой баланс, «🛒 Магазин» — улучшения.",
        reply_markup=keyboard,
    )
    track(uid, message.message_id, sent.message_id)


@dp.message(F.text == "⛏ Клик")
async def click(message: Message):
    uid = message.from_user.id
    units, power, bought, lvl = get_player(uid)
    gain = power * MULTS[lvl]
    units += gain
    save_player(uid, units, power, bought, lvl)

    old_id = last_click_msg.get(uid)
    if old_id:
        try:
            await message.bot.delete_message(message.chat.id, old_id)
        except Exception:
            pass

    sent = await message.answer(f"+ {fmt(gain)} BTC прибавлен")
    last_click_msg[uid] = sent.message_id
    track(uid, message.message_id, sent.message_id)


@dp.message(F.text == "🏦 Банк")
async def bank(message: Message):
    uid = message.from_user.id
    units, _, _, _ = get_player(uid)
    sent = await message.answer(f"🏦 Твой банк: {fmt(units)} BTC")
    track(uid, message.message_id, sent.message_id)


@dp.message(F.text == "🛒 Магазин")
async def shop(message: Message):
    uid = message.from_user.id
    _, power, bought, lvl = get_player(uid)
    text, markup = shop_view(power, bought, lvl)
    sent = await message.answer(text, reply_markup=markup)
    track(uid, message.message_id, sent.message_id)


@dp.callback_query(F.data == "buy_power")
async def buy_power(callback: CallbackQuery):
    uid = callback.from_user.id
    units, power, bought, lvl = get_player(uid)
    price = upgrade_price(bought)

    if units < price:
        await callback.answer("Недостаточно BTC", show_alert=True)
        return

    units -= price
    power += 1
    bought += 1
    save_player(uid, units, power, bought, lvl)

    text, markup = shop_view(power, bought, lvl)
    await callback.message.edit_text(text, reply_markup=markup)
    await callback.answer(f"Куплено! Сила клика: {power}")


@dp.callback_query(F.data == "buy_mult")
async def buy_mult(callback: CallbackQuery):
    uid = callback.from_user.id
    units, power, bought, lvl = get_player(uid)

    if lvl >= len(MULT_PRICES):
        await callback.answer("Максимальный множитель уже куплен", show_alert=True)
        return

    price = MULT_PRICES[lvl]
    if units < price:
        await callback.answer("Недостаточно BTC", show_alert=True)
        return

    units -= price
    lvl += 1
    save_player(uid, units, power, bought, lvl)

    text, markup = shop_view(power, bought, lvl)
    await callback.message.edit_text(text, reply_markup=markup)
    await callback.answer(f"Куплен множитель x{MULTS[lvl]}")


@dp.callback_query(F.data == "clear")
async def clear_chat(callback: CallbackQuery):
    uid = callback.from_user.id
    chat_id = callback.message.chat.id
    ids = pop_tracked(uid)
    ids.append(callback.message.message_id)
    last_click_msg.pop(uid, None)

    await callback.answer()
    await wipe(callback.bot, chat_id, ids)

    sent = await callback.bot.send_message(
        chat_id,
        "Чат очищен. Баланс на месте.",
        reply_markup=keyboard,
    )
    track(uid, sent.message_id)
    # баланс, покупки и множитель в базе не трогаем


async def main():
    threading.Thread(target=run_web_server, daemon=True).start()
    bot = Bot(token=TOKEN)
    await dp.start_polling(bot)


if __name__ == "__main__":
    asyncio.run(main())
