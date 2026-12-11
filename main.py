import os
import logging
from datetime import datetime, timedelta, timezone
import aiohttp
import asyncpg
from aiohttp import web
from aiogram import Bot, Dispatcher, F
from aiogram.filters import Command
from aiogram.types import Message, CallbackQuery, InlineKeyboardMarkup, InlineKeyboardButton
from aiogram.fsm.context import FSMContext
from aiogram.fsm.state import State, StatesGroup
from aiogram.webhook.aiohttp_server import SimpleRequestHandler, setup_application

logging.basicConfig(level=logging.INFO)

BOT_TOKEN = os.getenv("BOT_TOKEN")
ADMIN_ID = int(os.getenv("ADMIN_ID", "0"))
DATABASE_URL = os.getenv("DATABASE_URL")
WEBHOOK_URL = os.getenv("WEBHOOK_URL")  # Masalan: https://sizning-bot.onrender.com
SMM_API_URL = os.getenv("SMM_API_URL", "https://provayder.com/api/v2")
SMM_API_KEY = os.getenv("SMM_API_KEY", "")

# Xizmatlar ro'yxati (provayderdagi service_id va 1000 ta uchun narx)
SERVICES = {
    "tg_sub": {"name": "Telegram Obunachi", "service_id": 101, "price_per_1k": 8000},
    "tg_view": {"name": "Telegram Ko'rish (Prosmotr)", "service_id": 102, "price_per_1k": 2000},
    "ig_sub": {"name": "Instagram Obunachi", "service_id": 201, "price_per_1k": 10000},
    "ig_like": {"name": "Instagram Layk", "service_id": 202, "price_per_1k": 4000},
}

bot = Bot(token=BOT_TOKEN)
dp = Dispatcher()
db_pool: asyncpg.Pool | None = None


class OrderState(StatesGroup):
    waiting_link = State()
    waiting_qty = State()


async def init_db():
    global db_pool
    db_pool = await asyncpg.create_pool(DATABASE_URL)
    async with db_pool.acquire() as conn:
        await conn.execute("""
            CREATE TABLE IF NOT EXISTS users (
                user_id BIGINT PRIMARY KEY,
                username TEXT,
                balance BIGINT DEFAULT 0,
                orders_count INT DEFAULT 0,
                last_active TIMESTAMPTZ DEFAULT NOW()
            );
            CREATE TABLE IF NOT EXISTS orders (
                id SERIAL PRIMARY KEY,
                user_id BIGINT,
                service_key TEXT,
                link TEXT,
                quantity INT,
                provider_order_id TEXT,
                created_at TIMESTAMPTZ DEFAULT NOW()
            );
            CREATE TABLE IF NOT EXISTS settings (
                key TEXT PRIMARY KEY,
                value TEXT
            );
            INSERT INTO settings (key, value) VALUES ('payment_active', '0')
            ON CONFLICT (key) DO NOTHING;
        """)


async def touch_user(user_id: int, username: str | None):
    async with db_pool.acquire() as conn:
        await conn.execute("""
            INSERT INTO users (user_id, username, last_active)
            VALUES ($1, $2, NOW())
            ON CONFLICT (user_id) DO UPDATE
            SET last_active = NOW(), username = EXCLUDED.username
        """, user_id, username or "")


async def is_payment_active() -> bool:
    async with db_pool.acquire() as conn:
        val = await conn.fetchval("SELECT value FROM settings WHERE key='payment_active'")
        return val == "1"


async def send_smm_order(service_id: int, link: str, quantity: int) -> dict:
    payload = {
        "key": SMM_API_KEY,
        "action": "add",
        "service": service_id,
        "link": link,
        "quantity": quantity,
    }
    async with aiohttp.ClientSession() as session:
        async with session.post(SMM_API_URL, data=payload) as resp:
            return await resp.json()


def main_menu():
    return InlineKeyboardMarkup(inline_keyboard=[
        [InlineKeyboardButton(text="Telegram Obunachi", callback_data="srv:tg_sub"),
         InlineKeyboardButton(text="Telegram Prosmotr", callback_data="srv:tg_view")],
        [InlineKeyboardButton(text="Instagram Obunachi", callback_data="srv:ig_sub"),
         InlineKeyboardButton(text="Instagram Layk", callback_data="srv:ig_like")],
        [InlineKeyboardButton(text="Balansim", callback_data="profile")]
    ])


@dp.message(Command("start"))
async def cmd_start(message: Message):
    await touch_user(message.from_user.id, message.from_user.username)
    await message.answer(
        "Xush kelibsiz! Kerakli nakrutka xizmatini tanlang:",
        reply_markup=main_menu()
    )


@dp.callback_query(F.data == "profile")
async def show_profile(call: CallbackQuery):
    await touch_user(call.from_user.id, call.from_user.username)
    async with db_pool.acquire() as conn:
        row = await conn.fetchrow(
            "SELECT balance, orders_count FROM users WHERE user_id=$1", call.from_user.id
        )
    pay_on = await is_payment_active()
    pay_note = "To'lov tizimi faol. Balans to'ldirish uchun admin bilan bog'laning." if pay_on else "Hozircha sinov rejimi (to'lov tizimi tez orada yoqiladi)."
    await call.message.answer(
        f"Balansingiz: {row['balance']} so'm\n"
        f"Buyurtmalaringiz soni: {row['orders_count']} ta\n\n{pay_note}"
    )
    await call.answer()


@dp.callback_query(F.data.startswith("srv:"))
async def select_service(call: CallbackQuery, state: FSMContext):
    srv_key = call.data.split(":")[1]
    srv = SERVICES[srv_key]
    await state.update_data(srv_key=srv_key)
    await state.set_state(OrderState.waiting_link)
    await call.message.answer(f"Tanlandi: {srv['name']} (1000 tasi {srv['price_per_1k']} so'm).\n\nAkkaunt yoki post havolasini (link) yuboring:")
    await call.answer()


@dp.message(OrderState.waiting_link)
async def get_link(message: Message, state: FSMContext):
    await state.update_data(link=message.text.strip())
    await state.set_state(OrderState.waiting_qty)
    await message.answer("Nechta nakrutka kerak? (Masalan: 100)")


@dp.message(OrderState.waiting_qty)
async def get_qty(message: Message, state: FSMContext):
    if not message.text.isdigit():
        return await message.answer("Iltimos, faqat raqam kiriting (masalan: 100).")

    qty = int(message.text)
    data = await state.get_data()
    srv = SERVICES[data["srv_key"]]
    cost = int((qty / 1000) * srv["price_per_1k"])

    async with db_pool.acquire() as conn:
        balance = await conn.fetchval("SELECT balance FROM users WHERE user_id=$1", message.from_user.id)

    if await is_payment_active() and balance < cost:
        await state.clear()
        return await message.answer(f"Balans yetarli emas. Kerak: {cost} so'm, Sizda: {balance} so'm.")

    # Haqiqiy SMM API ga buyurtma yuborish
    res = await send_smm_order(srv["service_id"], data["link"], qty)
    if "order" in res:
        async with db_pool.acquire() as conn:
            if await is_payment_active():
                await conn.execute("UPDATE users SET balance = balance - $1, orders_count = orders_count + 1 WHERE user_id=$2", cost, message.from_user.id)
            else:
                await conn.execute("UPDATE users SET orders_count = orders_count + 1 WHERE user_id=$1", message.from_user.id)
            await conn.execute(
                "INSERT INTO orders (user_id, service_key, link, quantity, provider_order_id) VALUES ($1, $2, $3, $4, $5)",
                message.from_user.id, data["srv_key"], data["link"], qty, str(res["order"])
            )
        await message.answer(f"Buyurtma qabul qilindi! ID: {res['order']}\nTez orada akkauntingizga tushadi.")
    else:
        await message.answer(f"Xatolik yuz berdi: {res.get('error', 'API javob bermadi')}")

    await state.clear()


@dp.message(Command("admin"))
async def admin_panel(message: Message):
    if message.from_user.id != ADMIN_ID:
        return

    day_ago = datetime.now(timezone.utc) - timedelta(hours=24)
    async with db_pool.acquire() as conn:
        total_users = await conn.fetchval("SELECT COUNT(*) FROM users")
        active_users = await conn.fetchval("SELECT COUNT(*) FROM users WHERE last_active >= $1", day_ago)
        total_orders = await conn.fetchval("SELECT COALESCE(SUM(orders_count), 0) FROM users")
        pay_on = await is_payment_active()

    await message.answer(
        f"Admin Panel:\n"
        f"- Jami foydalanuvchilar: {total_users}\n"
        f"- Aktiv (oxirgi 24 soat): {active_users}\n"
        f"- Jami nakrutka buyurtmalari: {total_orders}\n"
        f"- To'lov tizimi: {'Yoqilgan' if pay_on else 'Ochirilgan'}\n\n"
        f"Buyruqlar:\n"
        f"/toggle_pay — to'lovni yoqish/o'chirish\n"
        f"/add_bal ID SUMMA — foydalanuvchiga balans qo'shish"
    )


@dp.message(Command("toggle_pay"))
async def toggle_pay(message: Message):
    if message.from_user.id != ADMIN_ID:
        return
    new_val = "0" if await is_payment_active() else "1"
    async with db_pool.acquire() as conn:
        await conn.execute("UPDATE settings SET value=$1 WHERE key='payment_active'", new_val)
    await message.answer(f"To'lov tizimi: {'Yoqildi' if new_val == '1' else 'Ochirildi'}")


@dp.message(Command("add_bal"))
async def add_balance(message: Message):
    if message.from_user.id != ADMIN_ID:
        return
    parts = message.text.split()
    if len(parts) != 3 or not parts[1].isdigit() or not parts[2].isdigit():
        return await message.answer("Namuna: /add_bal 123456789 50000")
    uid, amount = int(parts[1]), int(parts[2])
    async with db_pool.acquire() as conn:
        await conn.execute("UPDATE users SET balance = balance + $1 WHERE user_id=$2", amount, uid)
    await message.answer(f"{uid} hisobiga {amount} so'm qo'shildi.")


async def on_startup(bot: Bot):
    await init_db()
    if WEBHOOK_URL:
        await bot.set_webhook(f"{WEBHOOK_URL}/webhook")


async def health_check(request):
    return web.Response(text="Bot is alive!")


def main():
    dp.startup.register(on_startup)
    app = web.Application()
    app.router.add_get("/", health_check)
    SimpleRequestHandler(dispatcher=dp, bot=bot).register(app, path="/webhook")
    setup_application(app, dp, bot=bot)
    port = int(os.getenv("PORT", 10000))
    web.run_app(app, host="0.0.0.0", port=port)


if __name__ == "__main__":
    main()import os
import logging
from datetime import datetime, timedelta, timezone
import aiohttp
import asyncpg
from aiohttp import web
from aiogram import Bot, Dispatcher, F
from aiogram.filters import Command
from aiogram.types import Message, CallbackQuery, InlineKeyboardMarkup, InlineKeyboardButton
from aiogram.fsm.context import FSMContext
from aiogram.fsm.state import State, StatesGroup
from aiogram.webhook.aiohttp_server import SimpleRequestHandler, setup_application

logging.basicConfig(level=logging.INFO)

BOT_TOKEN = os.getenv("BOT_TOKEN")
ADMIN_ID = int(os.getenv("ADMIN_ID", "0"))
DATABASE_URL = os.getenv("DATABASE_URL")
WEBHOOK_URL = os.getenv("WEBHOOK_URL")  # Masalan: https://sizning-bot.onrender.com
SMM_API_URL = os.getenv("SMM_API_URL", "https://provayder.com/api/v2")
SMM_API_KEY = os.getenv("SMM_API_KEY", "")

# Xizmatlar ro'yxati (provayderdagi service_id va 1000 ta uchun narx)
SERVICES = {
    "tg_sub": {"name": "Telegram Obunachi", "service_id": 101, "price_per_1k": 8000},
    "tg_view": {"name": "Telegram Ko'rish (Prosmotr)", "service_id": 102, "price_per_1k": 2000},
    "ig_sub": {"name": "Instagram Obunachi", "service_id": 201, "price_per_1k": 10000},
    "ig_like": {"name": "Instagram Layk", "service_id": 202, "price_per_1k": 4000},
}

bot = Bot(token=BOT_TOKEN)
dp = Dispatcher()
db_pool: asyncpg.Pool | None = None


class OrderState(StatesGroup):
    waiting_link = State()
    waiting_qty = State()


async def init_db():
    global db_pool
    db_pool = await asyncpg.create_pool(DATABASE_URL)
    async with db_pool.acquire() as conn:
        await conn.execute("""
            CREATE TABLE IF NOT EXISTS users (
                user_id BIGINT PRIMARY KEY,
                username TEXT,
                balance BIGINT DEFAULT 0,
                orders_count INT DEFAULT 0,
                last_active TIMESTAMPTZ DEFAULT NOW()
            );
            CREATE TABLE IF NOT EXISTS orders (
                id SERIAL PRIMARY KEY,
                user_id BIGINT,
                service_key TEXT,
                link TEXT,
                quantity INT,
                provider_order_id TEXT,
                created_at TIMESTAMPTZ DEFAULT NOW()
            );
            CREATE TABLE IF NOT EXISTS settings (
                key TEXT PRIMARY KEY,
                value TEXT
            );
            INSERT INTO settings (key, value) VALUES ('payment_active', '0')
            ON CONFLICT (key) DO NOTHING;
        """)


async def touch_user(user_id: int, username: str | None):
    async with db_pool.acquire() as conn:
        await conn.execute("""
            INSERT INTO users (user_id, username, last_active)
            VALUES ($1, $2, NOW())
            ON CONFLICT (user_id) DO UPDATE
            SET last_active = NOW(), username = EXCLUDED.username
        """, user_id, username or "")


async def is_payment_active() -> bool:
    async with db_pool.acquire() as conn:
        val = await conn.fetchval("SELECT value FROM settings WHERE key='payment_active'")
        return val == "1"


async def send_smm_order(service_id: int, link: str, quantity: int) -> dict:
    payload = {
        "key": SMM_API_KEY,
        "action": "add",
        "service": service_id,
        "link": link,
        "quantity": quantity,
    }
    async with aiohttp.ClientSession() as session:
        async with session.post(SMM_API_URL, data=payload) as resp:
            return await resp.json()


def main_menu():
    return InlineKeyboardMarkup(inline_keyboard=[
        [InlineKeyboardButton(text="Telegram Obunachi", callback_data="srv:tg_sub"),
         InlineKeyboardButton(text="Telegram Prosmotr", callback_data="srv:tg_view")],
        [InlineKeyboardButton(text="Instagram Obunachi", callback_data="srv:ig_sub"),
         InlineKeyboardButton(text="Instagram Layk", callback_data="srv:ig_like")],
        [InlineKeyboardButton(text="Balansim", callback_data="profile")]
    ])


@dp.message(Command("start"))
async def cmd_start(message: Message):
    await touch_user(message.from_user.id, message.from_user.username)
    await message.answer(
        "Xush kelibsiz! Kerakli nakrutka xizmatini tanlang:",
        reply_markup=main_menu()
    )


@dp.callback_query(F.data == "profile")
async def show_profile(call: CallbackQuery):
    await touch_user(call.from_user.id, call.from_user.username)
    async with db_pool.acquire() as conn:
        row = await conn.fetchrow(
            "SELECT balance, orders_count FROM users WHERE user_id=$1", call.from_user.id
        )
    pay_on = await is_payment_active()
    pay_note = "To'lov tizimi faol. Balans to'ldirish uchun admin bilan bog'laning." if pay_on else "Hozircha sinov rejimi (to'lov tizimi tez orada yoqiladi)."
    await call.message.answer(
        f"Balansingiz: {row['balance']} so'm\n"
        f"Buyurtmalaringiz soni: {row['orders_count']} ta\n\n{pay_note}"
    )
    await call.answer()


@dp.callback_query(F.data.startswith("srv:"))
async def select_service(call: CallbackQuery, state: FSMContext):
    srv_key = call.data.split(":")[1]
    srv = SERVICES[srv_key]
    await state.update_data(srv_key=srv_key)
    await state.set_state(OrderState.waiting_link)
    await call.message.answer(f"Tanlandi: {srv['name']} (1000 tasi {srv['price_per_1k']} so'm).\n\nAkkaunt yoki post havolasini (link) yuboring:")
    await call.answer()


@dp.message(OrderState.waiting_link)
async def get_link(message: Message, state: FSMContext):
    await state.update_data(link=message.text.strip())
    await state.set_state(OrderState.waiting_qty)
    await message.answer("Nechta nakrutka kerak? (Masalan: 100)")


@dp.message(OrderState.waiting_qty)
async def get_qty(message: Message, state: FSMContext):
    if not message.text.isdigit():
        return await message.answer("Iltimos, faqat raqam kiriting (masalan: 100).")

    qty = int(message.text)
    data = await state.get_data()
    srv = SERVICES[data["srv_key"]]
    cost = int((qty / 1000) * srv["price_per_1k"])

    async with db_pool.acquire() as conn:
        balance = await conn.fetchval("SELECT balance FROM users WHERE user_id=$1", message.from_user.id)

    if await is_payment_active() and balance < cost:
        await state.clear()
        return await message.answer(f"Balans yetarli emas. Kerak: {cost} so'm, Sizda: {balance} so'm.")

    # Haqiqiy SMM API ga buyurtma yuborish
    res = await send_smm_order(srv["service_id"], data["link"], qty)
    if "order" in res:
        async with db_pool.acquire() as conn:
            if await is_payment_active():
                await conn.execute("UPDATE users SET balance = balance - $1, orders_count = orders_count + 1 WHERE user_id=$2", cost, message.from_user.id)
            else:
                await conn.execute("UPDATE users SET orders_count = orders_count + 1 WHERE user_id=$1", message.from_user.id)
            await conn.execute(
                "INSERT INTO orders (user_id, service_key, link, quantity, provider_order_id) VALUES ($1, $2, $3, $4, $5)",
                message.from_user.id, data["srv_key"], data["link"], qty, str(res["order"])
            )
        await message.answer(f"Buyurtma qabul qilindi! ID: {res['order']}\nTez orada akkauntingizga tushadi.")
    else:
        await message.answer(f"Xatolik yuz berdi: {res.get('error', 'API javob bermadi')}")

    await state.clear()


@dp.message(Command("admin"))
async def admin_panel(message: Message):
    if message.from_user.id != ADMIN_ID:
        return

    day_ago = datetime.now(timezone.utc) - timedelta(hours=24)
    async with db_pool.acquire() as conn:
        total_users = await conn.fetchval("SELECT COUNT(*) FROM users")
        active_users = await conn.fetchval("SELECT COUNT(*) FROM users WHERE last_active >= $1", day_ago)
        total_orders = await conn.fetchval("SELECT COALESCE(SUM(orders_count), 0) FROM users")
        pay_on = await is_payment_active()

    await message.answer(
        f"Admin Panel:\n"
        f"- Jami foydalanuvchilar: {total_users}\n"
        f"- Aktiv (oxirgi 24 soat): {active_users}\n"
        f"- Jami nakrutka buyurtmalari: {total_orders}\n"
        f"- To'lov tizimi: {'Yoqilgan' if pay_on else 'Ochirilgan'}\n\n"
        f"Buyruqlar:\n"
        f"/toggle_pay — to'lovni yoqish/o'chirish\n"
        f"/add_bal ID SUMMA — foydalanuvchiga balans qo'shish"
    )


@dp.message(Command("toggle_pay"))
async def toggle_pay(message: Message):
    if message.from_user.id != ADMIN_ID:
        return
    new_val = "0" if await is_payment_active() else "1"
    async with db_pool.acquire() as conn:
        await conn.execute("UPDATE settings SET value=$1 WHERE key='payment_active'", new_val)
    await message.answer(f"To'lov tizimi: {'Yoqildi' if new_val == '1' else 'Ochirildi'}")


@dp.message(Command("add_bal"))
async def add_balance(message: Message):
    if message.from_user.id != ADMIN_ID:
        return
    parts = message.text.split()
    if len(parts) != 3 or not parts[1].isdigit() or not parts[2].isdigit():
        return await message.answer("Namuna: /add_bal 123456789 50000")
    uid, amount = int(parts[1]), int(parts[2])
    async with db_pool.acquire() as conn:
        await conn.execute("UPDATE users SET balance = balance + $1 WHERE user_id=$2", amount, uid)
    await message.answer(f"{uid} hisobiga {amount} so'm qo'shildi.")


async def on_startup(bot: Bot):
    await init_db()
    if WEBHOOK_URL:
        await bot.set_webhook(f"{WEBHOOK_URL}/webhook")


async def health_check(request):
    return web.Response(text="Bot is alive!")


def main():
    dp.startup.register(on_startup)
    app = web.Application()
    app.router.add_get("/", health_check)
    SimpleRequestHandler(dispatcher=dp, bot=bot).register(app, path="/webhook")
    setup_application(app, dp, bot=bot)
    port = int(os.getenv("PORT", 10000))
    web.run_app(app, host="0.0.0.0", port=port)


if __name__ == "__main__":
    main()
