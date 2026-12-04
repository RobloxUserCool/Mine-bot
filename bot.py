import os
import json
import hmac
import time
import hashlib
import asyncio
import logging
import threading
from decimal import Decimal, InvalidOperation
from urllib.parse import parse_qsl
from http.server import HTTPServer, BaseHTTPRequestHandler
import psycopg
from aiogram import Bot, Dispatcher, F
from aiogram.filters import CommandStart, Command, StateFilter
from aiogram.fsm.context import FSMContext
from aiogram.fsm.state import State, StatesGroup
from aiogram.types import (
    Message, CallbackQuery, ReplyKeyboardMarkup, KeyboardButton,
    InlineKeyboardMarkup, InlineKeyboardButton, WebAppInfo,
)

logging.basicConfig(level=logging.INFO, format="%(asctime)s %(levelname)s %(message)s")
log = logging.getLogger("bot")

TOKEN = os.getenv("BOT_TOKEN")
DATABASE_URL = os.getenv("DATABASE_URL")
PORT = int(os.getenv("PORT", "10000"))
APP_URL = os.getenv("APP_URL", "https://mine-bot-pl86.onrender.com/app")
OWNER_ID = int(os.getenv("OWNER_ID", "0") or 0)

BASE_PRICE = 100  # 100 единиц = 0.000100 BTC
MULTS = [1, 2, 3, 4]
MULT_PRICES = [1_000, 5_000, 20_000]

FARM_BASE_PRICE = 500        # 0.000500 BTC за первую ферму, дальше цена x2
FARM_RATE = 10               # единиц в минуту с одной фермы (0.000010 BTC)
MAX_OFFLINE_SEC = 24 * 3600  # ферма копит максимум 24 часа без захода

BONUS_AMOUNT = 1_000         # 0.001 BTC
BONUS_COOLDOWN = 24 * 3600   # раз в 24 часа

REBIRTH_BASE_PRICE = 50_000  # 0.050000 BTC за первое перерождение, дальше x2
REBIRTH_MAX_MULT = 5

GROUP_TYPES = ("group", "supergroup")

if not TOKEN:
    raise RuntimeError("Не задана переменная окружения BOT_TOKEN")
if not DATABASE_URL:
    raise RuntimeError("Не задана переменная окружения DATABASE_URL")

# ---------- База данных с автопереподключением ----------

_conn = None


def _connect():
    return psycopg.connect(
        DATABASE_URL,
        autocommit=True,
        connect_timeout=10,
        keepalives=1,
        keepalives_idle=30,
        keepalives_interval=10,
        keepalives_count=3,
    )


def db(sql, params=None, fetch=None):
    """Выполняет запрос. При обрыве соединения переподключается и повторяет."""
    global _conn
    for attempt in range(6):
        try:
            if _conn is None or _conn.closed:
                _conn = _connect()
                log.info("Подключение к базе установлено")
            cur = _conn.execute(sql, params)
            if fetch == "one":
                return cur.fetchone()
            if fetch == "all":
                return cur.fetchall()
            return None
        except (psycopg.OperationalError, psycopg.InterfaceError) as e:
            log.warning("Ошибка базы (попытка %d): %s", attempt + 1, e)
            try:
                if _conn is not None:
                    _conn.close()
            except Exception:
                pass
            _conn = None
            time.sleep(min(2 ** attempt, 10))
    raise RuntimeError("База данных недоступна")


db("CREATE TABLE IF NOT EXISTS players ("
   "user_id BIGINT PRIMARY KEY, units BIGINT DEFAULT 0, "
   "power BIGINT DEFAULT 1, bought INT DEFAULT 0)")
for sql in [
    "ALTER TABLE players ADD COLUMN IF NOT EXISTS mult_level INT DEFAULT 0",
    "ALTER TABLE players ADD COLUMN IF NOT EXISTS farms INT DEFAULT 0",
    "ALTER TABLE players ADD COLUMN IF NOT EXISTS last_tick BIGINT DEFAULT 0",
    "ALTER TABLE players ADD COLUMN IF NOT EXISTS last_bonus BIGINT DEFAULT 0",
    "ALTER TABLE players ADD COLUMN IF NOT EXISTS name TEXT DEFAULT ''",
    "ALTER TABLE players ADD COLUMN IF NOT EXISTS verified BOOLEAN DEFAULT FALSE",
    "ALTER TABLE players ADD COLUMN IF NOT EXISTS rebirths INT DEFAULT 0",
]:
    db(sql)
db("CREATE TABLE IF NOT EXISTS chat_messages ("
   "user_id BIGINT NOT NULL, message_id BIGINT NOT NULL, "
   "PRIMARY KEY (user_id, message_id))")
db("CREATE TABLE IF NOT EXISTS muted ("
   "chat_id BIGINT NOT NULL, user_id BIGINT NOT NULL, "
   "PRIMARY KEY (chat_id, user_id))")
db("CREATE TABLE IF NOT EXISTS promo_codes ("
   "code TEXT PRIMARY KEY, amount BIGINT NOT NULL, "
   "created_by BIGINT, created_at BIGINT)")
db("CREATE TABLE IF NOT EXISTS promo_redeemed ("
   "code TEXT NOT NULL, user_id BIGINT NOT NULL, "
   "PRIMARY KEY (code, user_id))")

# id последнего сообщения «+ BTC прибавлен» у каждого пользователя
last_click_msg: dict[int, int] = {}

PLAYER_FIELDS = ["units", "power", "bought", "mult_level", "farms",
                 "last_tick", "last_bonus", "rebirths"]

# ---------- Страница проверки (мини-приложение) ----------

VERIFY_PAGE = r"""<!DOCTYPE html>
<html lang="ru">
<head>
<meta charset="UTF-8">
<meta name="viewport" content="width=device-width, initial-scale=1">
<script src="https://telegram.org/js/telegram-web-app.js"></script>
<style>
  body {
    margin: 0; min-height: 100vh; box-sizing: border-box; padding: 20px;
    display: flex; flex-direction: column; align-items: center; justify-content: center; gap: 24px;
    background: var(--tg-theme-bg-color, #111); color: var(--tg-theme-text-color, #fff);
    font-family: system-ui, sans-serif; text-align: center;
  }
  h1 { font-size: 22px; margin: 0; }
  p { margin: 0; opacity: .7; font-size: 14px; }
  #hold {
    position: relative; overflow: hidden; width: 220px; height: 220px; border-radius: 50%;
    border: none; background: #2ecc71; color: #fff; font-size: 18px; font-weight: 600;
    touch-action: none; user-select: none; -webkit-user-select: none; cursor: pointer;
  }
  #bar {
    position: absolute; left: 0; bottom: 0; height: 100%; width: 0%;
    background: rgba(255, 255, 255, .35);
  }
  #label { position: relative; }
  #go {
    display: none; padding: 14px 32px; border: none; border-radius: 14px;
    background: #2ecc71; color: #fff; font-size: 16px; font-weight: 600; cursor: pointer;
  }
  #go:disabled { opacity: .6; }
  #msg { min-height: 20px; font-size: 14px; }
</style>
</head>
<body>
<h1>Проверка</h1>
<p>Удерживайте зелёную кнопку 3 секунды</p>
<button id="hold"><div id="bar"></div><span id="label">Удерживать</span></button>
<button id="go">Проверить</button>
<div id="msg"></div>
<script>
  const tg = window.Telegram && window.Telegram.WebApp;
  if (tg) { tg.ready(); tg.expand(); }

  const HOLD_MS = 3000;
  const hold = document.getElementById("hold");
  const bar = document.getElementById("bar");
  const label = document.getElementById("label");
  const go = document.getElementById("go");
  const msg = document.getElementById("msg");
  let startT = 0, raf = 0, done = false;

  function tick(now) {
    const p = Math.min(1, (now - startT) / HOLD_MS);
    bar.style.width = (p * 100) + "%";
    if (p >= 1) { finish(); return; }
    raf = requestAnimationFrame(tick);
  }
  function startHold(e) {
    if (done) return;
    e.preventDefault();
    startT = performance.now();
    label.textContent = "Держите...";
    raf = requestAnimationFrame(tick);
  }
  function cancelHold() {
    if (done) return;
    cancelAnimationFrame(raf);
    bar.style.width = "0%";
    label.textContent = "Удерживать";
  }
  function finish() {
    done = true;
    cancelAnimationFrame(raf);
    hold.style.display = "none";
    go.style.display = "inline-block";
    msg.textContent = "";
  }

  hold.addEventListener("pointerdown", startHold);
  hold.addEventListener("pointerup", cancelHold);
  hold.addEventListener("pointerleave", cancelHold);
  hold.addEventListener("pointercancel", cancelHold);
  hold.addEventListener("contextmenu", e => e.preventDefault());

  go.addEventListener("click", async () => {
    go.disabled = true;
    msg.textContent = "Проверяем...";
    try {
      const r = await fetch("/verify", {
        method: "POST",
        headers: { "Content-Type": "application/json" },
        body: JSON.stringify({ initData: tg ? tg.initData : "" })
      });
      const d = await r.json();
      if (d.ok) {
        msg.textContent = "Готово! Вернитесь в чат и нажмите /start";
        if (tg) setTimeout(() => tg.close(), 1200);
      } else {
        msg.textContent = d.error || "Не получилось, попробуйте ещё раз";
        go.disabled = false;
      }
    } catch (err) {
      msg.textContent = "Нет связи с сервером, попробуйте ещё раз";
      go.disabled = false;
    }
  });
</script>
</body>
</html>
"""


def check_init_data(init_data: str):
    """Проверяет подпись Telegram. Возвращает id пользователя или None."""
    if not init_data:
        return None
    parsed = dict(parse_qsl(init_data, keep_blank_values=True))
    received_hash = parsed.pop("hash", None)
    if not received_hash:
        return None
    check_string = "\n".join(f"{k}={parsed[k]}" for k in sorted(parsed))
    secret = hmac.new(b"WebAppData", TOKEN.encode(), hashlib.sha256).digest()
    calc = hmac.new(secret, check_string.encode(), hashlib.sha256).hexdigest()
    if not hmac.compare_digest(calc, received_hash):
        return None
    # подпись не старше суток
    if time.time() - int(parsed.get("auth_date", 0)) > 86400:
        return None
    user = json.loads(parsed.get("user", "{}"))
    return user.get("id")


class PingHandler(BaseHTTPRequestHandler):
    def _send(self, code, body, ctype="text/html; charset=utf-8"):
        data = body.encode("utf-8")
        self.send_response(code)
        self.send_header("Content-Type", ctype)
        self.send_header("Content-Length", str(len(data)))
        self.end_headers()
        self.wfile.write(data)

    def do_GET(self):
        if self.path.startswith("/app"):
            self._send(200, VERIFY_PAGE)
        else:
            self._send(200, "Bot is running", "text/plain; charset=utf-8")

    def do_HEAD(self):
        self.send_response(200)
        self.send_header("Content-Type", "text/plain; charset=utf-8")
        self.end_headers()

    def do_POST(self):
        if not self.path.startswith("/verify"):
            self._send(404, "not found", "text/plain; charset=utf-8")
            return
        length = int(self.headers.get("Content-Length", 0) or 0)
        try:
            data = json.loads(self.rfile.read(length) or b"{}")
        except Exception:
            data = {}
        uid = check_init_data(data.get("initData", ""))
        if not uid:
            self._send(403, json.dumps({"ok": False, "error": "Проверка не прошла"}),
                       "application/json")
            return
        db("INSERT INTO players(user_id, verified) VALUES(%s, TRUE) "
           "ON CONFLICT (user_id) DO UPDATE SET verified=TRUE", (uid,))
        self._send(200, json.dumps({"ok": True}), "application/json")

    def log_message(self, *args):
        pass


def run_web_server():
    HTTPServer(("0.0.0.0", PORT), PingHandler).serve_forever()


def now() -> int:
    return int(time.time())


def is_verified(uid: int) -> bool:
    row = db("SELECT verified FROM players WHERE user_id=%s", (uid,), fetch="one")
    return bool(row and row[0])


def is_muted(chat_id: int, uid: int) -> bool:
    row = db("SELECT 1 FROM muted WHERE chat_id=%s AND user_id=%s",
             (chat_id, uid), fetch="one")
    return row is not None


def set_muted(chat_id: int, uid: int, muted: bool) -> None:
    if muted:
        db("INSERT INTO muted(chat_id, user_id) VALUES(%s, %s) ON CONFLICT DO NOTHING",
           (chat_id, uid))
    else:
        db("DELETE FROM muted WHERE chat_id=%s AND user_id=%s", (chat_id, uid))


def rebirth_mult(k: int) -> int:
    """Множитель дохода после k перерождений."""
    return 1 if k == 0 else min(k + 1, REBIRTH_MAX_MULT)


def rebirth_cost(k: int) -> int:
    """Стоимость следующего перерождения, когда уже сделано k."""
    return REBIRTH_BASE_PRICE * (2 ** k)


def save(uid: int, name: str, p: dict) -> None:
    db(
        "INSERT INTO players(user_id, units, power, bought, mult_level, farms, "
        "last_tick, last_bonus, rebirths, name) VALUES(%s,%s,%s,%s,%s,%s,%s,%s,%s,%s) "
        "ON CONFLICT (user_id) DO UPDATE SET units=EXCLUDED.units, power=EXCLUDED.power, "
        "bought=EXCLUDED.bought, mult_level=EXCLUDED.mult_level, farms=EXCLUDED.farms, "
        "last_tick=EXCLUDED.last_tick, last_bonus=EXCLUDED.last_bonus, "
        "rebirths=EXCLUDED.rebirths, name=EXCLUDED.name",
        (uid, p["units"], p["power"], p["bought"], p["mult_level"], p["farms"],
         p["last_tick"], p["last_bonus"], p["rebirths"], name),
    )


def load(uid: int, name: str) -> dict:
    """Загружает игрока и начисляет доход ферм за время отсутствия."""
    row = db(
        "SELECT units, power, bought, mult_level, farms, last_tick, last_bonus, rebirths "
        "FROM players WHERE user_id=%s", (uid,), fetch="one",
    )
    t = now()
    if row is None:
        p = {"units": 0, "power": 1, "bought": 0, "mult_level": 0,
             "farms": 0, "last_tick": t, "last_bonus": 0, "rebirths": 0}
    else:
        p = dict(zip(PLAYER_FIELDS, row))

    if p["farms"] > 0:
        elapsed = max(0, t - p["last_tick"])
        if elapsed > MAX_OFFLINE_SEC:
            minutes = MAX_OFFLINE_SEC // 60
            p["last_tick"] = t
        else:
            minutes = elapsed // 60
            p["last_tick"] += minutes * 60
        p["units"] += minutes * p["farms"] * FARM_RATE * rebirth_mult(p["rebirths"])
    else:
        # без ферм время не копим, чтобы покупка не начислила старый доход
        p["last_tick"] = t

    save(uid, name, p)
    return p


def track(uid: int, *ids: int) -> None:
    for mid in ids:
        db(
            "INSERT INTO chat_messages(user_id, message_id) VALUES(%s, %s) "
            "ON CONFLICT DO NOTHING",
            (uid, mid),
        )


def pop_tracked(uid: int) -> list[int]:
    rows = db(
        "DELETE FROM chat_messages WHERE user_id=%s RETURNING message_id",
        (uid,), fetch="all",
    )
    return [r[0] for r in rows]


def upgrade_price(bought: int) -> int:
    return BASE_PRICE * (2 ** bought)


def farm_price(farms: int) -> int:
    return FARM_BASE_PRICE * (2 ** farms)


def fmt(units: int) -> str:
    return f"{units // 1_000_000}.{units % 1_000_000:06d}"


def main_keyboard(uid: int) -> ReplyKeyboardMarkup:
    rows = [
        [KeyboardButton(text="⛏ Клик"), KeyboardButton(text="🏦 Банк"),
         KeyboardButton(text="🛒 Магазин")],
        [KeyboardButton(text="🎁 Бонус"), KeyboardButton(text="🏆 Топ")],
        [KeyboardButton(text="🎟 Промокод")],
    ]
    if uid == OWNER_ID:
        rows.append([KeyboardButton(text="➕ Создать промокод")])
    return ReplyKeyboardMarkup(keyboard=rows, resize_keyboard=True)


def reset_markup() -> InlineKeyboardMarkup:
    return InlineKeyboardMarkup(inline_keyboard=[[InlineKeyboardButton(
        text="🔁 Начать заново",
        callback_data="reset_game",
    )]])


dp = Dispatcher()

VERIFY_TEXT = (
    "Чтобы играть, пройдите короткую проверку.\n"
    "Нажмите зелёную кнопку, удерживайте её 3 секунды и подтвердите."
)


# ---------- Модерация в группах ----------

async def muted_sender(message: Message) -> bool:
    """Срабатывает только на сообщения замученных пользователей в группе."""
    if message.chat.type not in GROUP_TYPES or message.from_user is None:
        return False
    return is_muted(message.chat.id, message.from_user.id)


# Регистрируется первым, чтобы сообщения замученных удалялись до остальных обработчиков
@dp.message(muted_sender)
async def delete_muted_message(message: Message):
    try:
        await message.delete()
    except Exception:
        log.warning("Не удалось удалить сообщение замученного: нет прав администратора?")


async def is_group_owner(message: Message) -> bool:
    """Владелец группы — участник со статусом creator, по данным Telegram."""
    if message.from_user is None:
        return False
    try:
        member = await message.bot.get_chat_member(message.chat.id, message.from_user.id)
    except Exception:
        return False
    return member.status == "creator"


@dp.message(Command("mute"), F.chat.type.in_(GROUP_TYPES))
async def mute_user(message: Message):
    if not await is_group_owner(message):
        return
    target_msg = message.reply_to_message
    if target_msg is None or target_msg.from_user is None:
        await message.reply("Ответьте командой /mute на сообщение пользователя")
        return
    target = target_msg.from_user
    if target.is_bot:
        await message.reply("Ботов мутить нельзя")
        return
    try:
        target_member = await message.bot.get_chat_member(message.chat.id, target.id)
        if target_member.status == "creator":
            await message.reply("Владельца группы замутить нельзя")
            return
    except Exception:
        pass
    set_muted(message.chat.id, target.id, True)
    await message.reply(f"🔇 {target.first_name} замучен, его сообщения будут удаляться")


@dp.message(Command("unmute"), F.chat.type.in_(GROUP_TYPES))
async def unmute_user(message: Message):
    if not await is_group_owner(message):
        return
    target_msg = message.reply_to_message
    if target_msg is None or target_msg.from_user is None:
        await message.reply("Ответьте командой /unmute на сообщение пользователя")
        return
    target = target_msg.from_user
    set_muted(message.chat.id, target.id, False)
    await message.reply(f"🔈 {target.first_name} размучен")


# ---------- Игра и проверка ----------

def verify_markup() -> InlineKeyboardMarkup:
    return InlineKeyboardMarkup(inline_keyboard=[[InlineKeyboardButton(
        text="🟢 Пройти проверку",
        web_app=WebAppInfo(url=APP_URL),
        style="success",
    )]])


async def gate_msg(message: Message) -> bool:
    """Возвращает True, если пользователь прошёл проверку. Иначе шлёт кнопку."""
    if is_verified(message.from_user.id):
        return True
    await message.answer(VERIFY_TEXT, reply_markup=verify_markup())
    return False


async def gate_cb(callback: CallbackQuery) -> bool:
    if is_verified(callback.from_user.id):
        return True
    await callback.answer("Сначала пройдите проверку: нажмите /start", show_alert=True)
    return False


def shop_view(p: dict) -> tuple[str, InlineKeyboardMarkup]:
    lvl = p["mult_level"]
    text = (
        "🛒 Магазин\n"
        f"Сила клика: {p['power']}\n"
        f"Множитель: x{MULTS[lvl]}\n"
        f"Фермы: {p['farms']} (+{fmt(p['farms'] * FARM_RATE)} BTC/мин)\n"
        f"Перерождений: {p['rebirths']} (доход x{rebirth_mult(p['rebirths'])})"
    )
    rows = [[InlineKeyboardButton(
        text=f"+ 1 сила клика - {fmt(upgrade_price(p['bought']))} BTC",
        callback_data="buy_power",
    )]]
    if lvl < len(MULT_PRICES):
        rows.append([InlineKeyboardButton(
            text=f"x{MULTS[lvl + 1]} | BTC - {fmt(MULT_PRICES[lvl])}",
            callback_data="buy_mult",
        )])
    rows.append([InlineKeyboardButton(
        text=f"🏭 Ферма - {fmt(farm_price(p['farms']))} BTC",
        callback_data="buy_farm",
    )])
    rows.append([InlineKeyboardButton(
        text=f"🔄 Перерождение - {fmt(rebirth_cost(p['rebirths']))} BTC",
        callback_data="rebirth_ask",
        style="primary",
    )])
    rows.append([InlineKeyboardButton(
        text="Очистить всё", callback_data="clear", style="danger"
    )])
    return text, InlineKeyboardMarkup(inline_keyboard=rows)


async def wipe(bot, chat_id: int, ids: list[int]) -> None:
    ids = sorted(set(ids))
    for i in range(0, len(ids), 100):
        chunk = ids[i:i + 100]
        try:
            await bot.delete_messages(chat_id, chunk)
        except Exception:
            for mid in chunk:
                try:
                    await bot.delete_message(chat_id, mid)
                except Exception:
                    pass


@dp.message(CommandStart(), F.chat.type == "private")
async def start(message: Message):
    if not await gate_msg(message):
        return
    uid = message.from_user.id
    load(uid, message.from_user.first_name or "Игрок")
    sent = await message.answer(
        "Добро пожаловать в майнер! Жми «⛏ Клик», чтобы добывать BTC.\n"
        "«🏦 Банк» покажет баланс, «🛒 Магазин» — улучшения,\n"
        "«🎁 Бонус» — раз в сутки, «🏆 Топ» — лучшие игроки.",
        reply_markup=main_keyboard(uid),
    )
    track(uid, message.message_id, sent.message_id)


@dp.message(Command("cancel"), F.chat.type == "private")
async def cancel(message: Message, state: FSMContext):
    await state.clear()
    await message.answer("Отменено", reply_markup=main_keyboard(message.from_user.id))


@dp.message(F.text == "⛏ Клик", F.chat.type == "private")
async def click(message: Message):
    if not await gate_msg(message):
        return
    uid = message.from_user.id
    p = load(uid, message.from_user.first_name or "Игрок")
    gain = p["power"] * MULTS[p["mult_level"]] * rebirth_mult(p["rebirths"])
    p["units"] += gain
    save(uid, message.from_user.first_name or "Игрок", p)

    old_id = last_click_msg.get(uid)
    if old_id:
        try:
            await message.bot.delete_message(message.chat.id, old_id)
        except Exception:
            pass

    sent = await message.answer(f"+ {fmt(gain)} BTC прибавлен")
    last_click_msg[uid] = sent.message_id
    track(uid, message.message_id, sent.message_id)


@dp.message(F.text == "🏦 Банк", F.chat.type == "private")
async def bank(message: Message):
    if not await gate_msg(message):
        return
    uid = message.from_user.id
    p = load(uid, message.from_user.first_name or "Игрок")
    text = f"🏦 Твой банк: {fmt(p['units'])} BTC"
    if p["farms"]:
        text += f"\n🏭 Ферм: {p['farms']} (+{fmt(p['farms'] * FARM_RATE)} BTC/мин)"
    sent = await message.answer(text, reply_markup=reset_markup())
    track(uid, message.message_id, sent.message_id)


@dp.message(F.text == "🛒 Магазин", F.chat.type == "private")
async def shop(message: Message):
    if not await gate_msg(message):
        return
    uid = message.from_user.id
    p = load(uid, message.from_user.first_name or "Игрок")
    text, markup = shop_view(p)
    sent = await message.answer(text, reply_markup=markup)
    track(uid, message.message_id, sent.message_id)


@dp.message(Command("bonus"), F.chat.type == "private")
@dp.message(F.text == "🎁 Бонус", F.chat.type == "private")
async def bonus(message: Message):
    if not await gate_msg(message):
        return
    uid = message.from_user.id
    name = message.from_user.first_name or "Игрок"
    p = load(uid, name)
    t = now()
    left = BONUS_COOLDOWN - (t - p["last_bonus"])
    if p["last_bonus"] == 0 or left <= 0:
        p["units"] += BONUS_AMOUNT
        p["last_bonus"] = t
        save(uid, name, p)
        sent = await message.answer(f"🎁 Бонус получен: +{fmt(BONUS_AMOUNT)} BTC")
    else:
        h, m = left // 3600, (left % 3600) // 60
        sent = await message.answer(f"🎁 Бонус будет доступен через {h} ч {m} мин")
    track(uid, message.message_id, sent.message_id)


@dp.message(Command("top"), F.chat.type == "private")
@dp.message(F.text == "🏆 Топ", F.chat.type == "private")
async def top(message: Message):
    if not await gate_msg(message):
        return
    uid = message.from_user.id
    load(uid, message.from_user.first_name or "Игрок")
    rows = db(
        "SELECT name, units FROM players WHERE verified=TRUE "
        "ORDER BY units DESC LIMIT 10",
        fetch="all",
    )
    medals = ["🥇", "🥈", "🥉"]
    lines = ["🏆 Топ игроков по балансу:"]
    for i, (name, units) in enumerate(rows):
        place = medals[i] if i < 3 else f"{i + 1}."
        lines.append(f"{place} {name or 'Игрок'} — {fmt(units)} BTC")
    if not rows:
        lines.append("Пока никто не играет")
    sent = await message.answer("\n".join(lines))
    track(uid, message.message_id, sent.message_id)


# ---------- Промокоды ----------

class PromoCreate(StatesGroup):
    code = State()
    amount = State()


class PromoRedeem(StatesGroup):
    code = State()


@dp.message(F.text == "➕ Создать промокод", F.chat.type == "private")
async def promo_create_start(message: Message, state: FSMContext):
    if message.from_user.id != OWNER_ID:
        return
    await state.set_state(PromoCreate.code)
    await message.answer(
        "Придумай промокод: от 3 до 32 символов, без пробелов.\n/cancel — отмена"
    )


@dp.message(StateFilter(PromoCreate.code), F.chat.type == "private", F.text)
async def promo_create_code(message: Message, state: FSMContext):
    if message.from_user.id != OWNER_ID:
        await state.clear()
        return
    code = message.text.strip().upper()
    if not (3 <= len(code) <= 32) or any(c.isspace() for c in code):
        await message.answer("Некорректный промокод, попробуй ещё раз")
        return
    exists = db("SELECT 1 FROM promo_codes WHERE code=%s", (code,), fetch="one")
    if exists:
        await message.answer("Такой промокод уже есть, придумай другой")
        return
    await state.update_data(code=code)
    await state.set_state(PromoCreate.amount)
    await message.answer(
        f"Промокод «{code}». Теперь сумма в BTC, например 0.001 или 0.000100"
    )


@dp.message(StateFilter(PromoCreate.amount), F.chat.type == "private", F.text)
async def promo_create_amount(message: Message, state: FSMContext):
    if message.from_user.id != OWNER_ID:
        await state.clear()
        return
    try:
        btc = Decimal(message.text.strip().replace(",", "."))
    except InvalidOperation:
        await message.answer("Введи число, например 0.001")
        return
    units = int(btc * 1_000_000)
    if units <= 0 or units > 10**12:
        await message.answer("Сумма должна быть больше нуля и разумной")
        return
    data = await state.get_data()
    code = data["code"]
    db("INSERT INTO promo_codes(code, amount, created_by, created_at) "
       "VALUES(%s,%s,%s,%s)", (code, units, message.from_user.id, now()))
    await state.clear()
    await message.answer(
        f"✅ Промокод «{code}» создан: +{fmt(units)} BTC",
        reply_markup=main_keyboard(message.from_user.id),
    )


@dp.message(F.text == "🎟 Промокод", F.chat.type == "private")
async def promo_redeem_start(message: Message, state: FSMContext):
    if not await gate_msg(message):
        return
    await state.set_state(PromoRedeem.code)
    await message.answer("Введи промокод. /cancel — отмена")


@dp.message(StateFilter(PromoRedeem.code), F.chat.type == "private", F.text)
async def promo_redeem_code(message: Message, state: FSMContext):
    await state.clear()
    uid = message.from_user.id
    name = message.from_user.first_name or "Игрок"
    code = message.text.strip().upper()

    row = db("SELECT amount FROM promo_codes WHERE code=%s", (code,), fetch="one")
    if row is None:
        await message.answer("Такого промокода нет", reply_markup=main_keyboard(uid))
        return

    # Атомарно отмечаем использование: если уже был, ничего не вставится
    claimed = db(
        "INSERT INTO promo_redeemed(code, user_id) VALUES(%s,%s) "
        "ON CONFLICT DO NOTHING RETURNING 1",
        (code, uid), fetch="one",
    )
    if claimed is None:
        await message.answer("Ты уже использовал этот промокод",
                             reply_markup=main_keyboard(uid))
        return

    amount = row[0]
    p = load(uid, name)
    p["units"] += amount
    save(uid, name, p)
    await message.answer(
        f"🎟 Промокод активирован! +{fmt(amount)} BTC",
        reply_markup=main_keyboard(uid),
    )


# ---------- Магазин и кнопки ----------

@dp.callback_query(F.data == "buy_power")
async def buy_power(callback: CallbackQuery):
    if not await gate_cb(callback):
        return
    uid = callback.from_user.id
    name = callback.from_user.first_name or "Игрок"
    p = load(uid, name)
    price = upgrade_price(p["bought"])

    if p["units"] < price:
        await callback.answer("Недостаточно BTC", show_alert=True)
        return

    p["units"] -= price
    p["power"] += 1
    p["bought"] += 1
    save(uid, name, p)

    text, markup = shop_view(p)
    await callback.message.edit_text(text, reply_markup=markup)
    await callback.answer(f"Куплено! Сила клика: {p['power']}")


@dp.callback_query(F.data == "buy_mult")
async def buy_mult(callback: CallbackQuery):
    if not await gate_cb(callback):
        return
    uid = callback.from_user.id
    name = callback.from_user.first_name or "Игрок"
    p = load(uid, name)

    if p["mult_level"] >= len(MULT_PRICES):
        await callback.answer("Максимальный множитель уже куплен", show_alert=True)
        return

    price = MULT_PRICES[p["mult_level"]]
    if p["units"] < price:
        await callback.answer("Недостаточно BTC", show_alert=True)
        return

    p["units"] -= price
    p["mult_level"] += 1
    save(uid, name, p)

    text, markup = shop_view(p)
    await callback.message.edit_text(text, reply_markup=markup)
    await callback.answer(f"Куплен множитель x{MULTS[p['mult_level']]}")


@dp.callback_query(F.data == "buy_farm")
async def buy_farm(callback: CallbackQuery):
    if not await gate_cb(callback):
        return
    uid = callback.from_user.id
    name = callback.from_user.first_name or "Игрок"
    p = load(uid, name)
    price = farm_price(p["farms"])

    if p["units"] < price:
        await callback.answer("Недостаточно BTC", show_alert=True)
        return

    p["units"] -= price
    p["farms"] += 1
    save(uid, name, p)

    text, markup = shop_view(p)
    await callback.message.edit_text(text, reply_markup=markup)
    await callback.answer(f"Ферма куплена! Всего ферм: {p['farms']}")


# ---------- Перерождение ----------

@dp.callback_query(F.data == "rebirth_ask")
async def rebirth_ask(callback: CallbackQuery):
    if not await gate_cb(callback):
        return
    uid = callback.from_user.id
    p = load(uid, callback.from_user.first_name or "Игрок")
    cost = rebirth_cost(p["rebirths"])
    next_mult = rebirth_mult(p["rebirths"] + 1)
    text = (
        "Вы точно хотите сделать перерождение?\n"
        "Оно аннулирует ваш баланс и все покупки, "
        f"но множитель дохода станет x{next_mult}.\n"
        f"Стоимость: {fmt(cost)} BTC"
    )
    markup = InlineKeyboardMarkup(inline_keyboard=[
        [InlineKeyboardButton(
            text=f"🔄 Перерождение - {fmt(cost)} BTC",
            callback_data="rebirth_do",
            style="primary",
        )],
        [InlineKeyboardButton(text="Отмена", callback_data="rebirth_cancel")],
    ])
    sent = await callback.message.answer(text, reply_markup=markup)
    track(uid, sent.message_id)
    await callback.answer()


@dp.callback_query(F.data == "rebirth_do")
async def rebirth_do(callback: CallbackQuery):
    if not await gate_cb(callback):
        return
    uid = callback.from_user.id
    name = callback.from_user.first_name or "Игрок"
    p = load(uid, name)
    cost = rebirth_cost(p["rebirths"])

    if p["units"] < cost:
        await callback.answer("Недостаточно BTC для перерождения", show_alert=True)
        return

    p["units"] = 0
    p["power"] = 1
    p["bought"] = 0
    p["mult_level"] = 0
    p["farms"] = 0
    p["rebirths"] += 1
    p["last_tick"] = now()
    save(uid, name, p)

    await callback.answer()
    await callback.message.edit_text(
        f"🔄 Перерождение №{p['rebirths']} готово!\n"
        f"Доход теперь x{rebirth_mult(p['rebirths'])}. Баланс и покупки сброшены.",
    )


@dp.callback_query(F.data == "rebirth_cancel")
async def rebirth_cancel(callback: CallbackQuery):
    await callback.answer("Отменено")
    try:
        await callback.message.delete()
    except Exception:
        pass


# ---------- Начать заново (с подтверждением вводом ОК) ----------

class ResetConfirm(StatesGroup):
    waiting = State()


@dp.callback_query(F.data == "reset_game")
async def reset_ask(callback: CallbackQuery, state: FSMContext):
    if not await gate_cb(callback):
        return
    uid = callback.from_user.id
    await state.set_state(ResetConfirm.waiting)
    sent = await callback.message.answer(
        "⚠️ Это сбросит всё: баланс, покупки, фермы, перерождения и промокоды, "
        "а чат будет очищен.\n\n"
        "Чтобы подтвердить, напиши и отправь сообщение: ОК\n"
        "Любое другое сообщение отменит сброс."
    )
    track(uid, sent.message_id)
    await callback.answer()


async def do_reset(bot, chat_id: int, uid: int, extra_ids: list[int]) -> None:
    # Баланс, покупки, фермы, перерождения и бонус сбрасываются.
    # Проверка аккаунта (verified) сохраняется, заново проходить её не нужно.
    db("UPDATE players SET units=0, power=1, bought=0, mult_level=0, farms=0, "
       "rebirths=0, last_bonus=0, last_tick=%s WHERE user_id=%s", (now(), uid))
    db("DELETE FROM promo_redeemed WHERE user_id=%s", (uid,))
    last_click_msg.pop(uid, None)

    ids = pop_tracked(uid) + extra_ids
    await wipe(bot, chat_id, ids)

    sent = await bot.send_message(
        chat_id,
        "🔁 Игра начата заново. Баланс 0, покупки, фермы и перерождения сброшены.",
        reply_markup=main_keyboard(uid),
    )
    track(uid, sent.message_id)


@dp.message(StateFilter(ResetConfirm.waiting), F.chat.type == "private", F.text)
async def reset_confirm(message: Message, state: FSMContext):
    uid = message.from_user.id
    chat_id = message.chat.id
    await state.clear()

    if message.text.strip().upper() not in ("ОК", "OK"):
        sent = await message.answer(
            "Сброс отменён.", reply_markup=main_keyboard(uid)
        )
        track(uid, message.message_id, sent.message_id)
        return

    # Сообщение с «ОК» тоже удаляется вместе с чатом
    await do_reset(message.bot, chat_id, uid, [message.message_id])


@dp.callback_query(F.data == "clear")
async def clear_chat(callback: CallbackQuery):
    if not await gate_cb(callback):
        return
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
        reply_markup=main_keyboard(uid),
    )
    track(uid, sent.message_id)


async def main():
    threading.Thread(target=run_web_server, daemon=True).start()
    bot = Bot(token=TOKEN)
    # Если опрос Telegram упал из-за сети или ошибки, он перезапускается сам
    while True:
        try:
            await dp.start_polling(bot)
            break
        except Exception:
            log.exception("Опрос Telegram упал, перезапуск через 5 сек")
            await asyncio.sleep(5)


if __name__ == "__main__":
    asyncio.run(main())
