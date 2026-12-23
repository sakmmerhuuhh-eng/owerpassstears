import asyncio, hashlib, hmac, logging, os, re, sqlite3
from decimal import Decimal, InvalidOperation

import aiohttp, pyfragment
from aiogram import Bot, Dispatcher, F
from aiogram.filters import Command
from aiogram.fsm.context import FSMContext
from aiogram.fsm.state import State, StatesGroup
from aiogram.types import CallbackQuery, Message, InlineKeyboardMarkup as Markup, InlineKeyboardButton as Btn, ReplyKeyboardMarkup, KeyboardButton, FSInputFile, CopyTextButton
from dotenv import load_dotenv
from pyXRocketAPI import xRocketPayAPI

load_dotenv()
env = {k: v.strip().strip('"') for k, v in os.environ.items()}  # убираем случайные пробелы и кавычки
ADMIN = int(env["ADMIN_ID"])
PRICE = Decimal(env["STAR_PRICE"])

def read_cookies(raw):
    """Принимает 'a=1; b=2' или JSON."""
    raw = raw.strip().strip('"')
    if raw.startswith("{"): return raw
    return dict(p.strip().split("=", 1) for p in raw.split(";") if "=" in p)

COOKIES = read_cookies(env["FRAGMENT_COOKIES"])
bot, dp = Bot(env["BOT_TOKEN"]), Dispatcher()
dp.message.filter(F.chat.type == "private")
fragment_lock = asyncio.Lock()  # один кошелёк: покупки строго по очереди

volume = env.get("RAILWAY_VOLUME_MOUNT_PATH")
if env.get("RAILWAY_ENVIRONMENT") and not volume:
    raise SystemExit("Подключите Volume в Railway, иначе балансы сотрутся при обновлении")
db = sqlite3.connect(os.path.join(volume or ".", "bot.db"), isolation_level=None)  # деньги храним в копейках
db.executescript("""
CREATE TABLE IF NOT EXISTS reviews(oid INTEGER PRIMARY KEY, user INT, rating INT, text TEXT, ok INT DEFAULT 0);
CREATE TABLE IF NOT EXISTS users(id INTEGER PRIMARY KEY, bal INTEGER NOT NULL DEFAULT 0);
CREATE TABLE IF NOT EXISTS pays(id INTEGER PRIMARY KEY, user INT, amt INT, method TEXT, ext TEXT, status TEXT DEFAULT 'new');
CREATE TABLE IF NOT EXISTS orders(id INTEGER PRIMARY KEY, user INT, target TEXT, stars INT, amt INT, status TEXT DEFAULT 'draft', tx TEXT);
""")

class S(StatesGroup):
    amount = State(); receipt = State(); target = State(); stars = State(); review = State(); cast = State()

def color(t):
    """Цветом выделяем только главное, остальные кнопки нейтральные."""
    if t.startswith(("✅", "💸")): return "success"
    if t.startswith("⭐ Купить"): return "primary"
    if t.startswith("❌"): return "danger"
    return None

def kb(*rows):
    return Markup(inline_keyboard=[[Btn(text=t, style=color(t), **({"url": d} if d.startswith("http") else {"callback_data": d})) for t, d in r] for r in rows])

CANCEL = [("❌ Отмена", "x")]
LINE = "━━━━━━━━━━━━━━"

def uah(k): return f"{k / 100:.2f} грн"
CHANNEL = env.get("CHANNEL", "@owerpass_store")
REVIEWS = env.get("REVIEWS_CHANNEL", "@OwerpassStarsReviews")
B_BUY, B_TOP, B_ME, B_REV, B_ADM = "⭐ Купить звёзды", "💰 Пополнить", "👤 Профиль", "📝 Отзывы", "⚙️ Админ-панель"
B_HELP = "🆘 Помощь"

def menu(uid):
    rows = [[B_BUY], [B_TOP, B_ME], [B_REV, B_HELP]] + ([[B_ADM]] if uid == ADMIN else [])
    return ReplyKeyboardMarkup(keyboard=[[KeyboardButton(text=t, style=color(t)) for t in r] for r in rows], resize_keyboard=True)

async def banner(msg, name, text, markup=None):
    path = os.path.join(os.path.dirname(os.path.abspath(__file__)), name + ".png")
    await msg.answer_photo(FSInputFile(path), caption=text, reply_markup=markup)

def move(table, rid, old, new):
    """Атомарная смена статуса: защищает от двойных нажатий."""
    return db.execute(f"UPDATE {table} SET status=? WHERE id=? AND status=?", (new, rid, old)).rowcount == 1

def credit(pid, old="new"):
    with db:
        db.execute("BEGIN")
        if not move("pays", pid, old, "paid"): return None
        user, amt = db.execute("SELECT user,amt FROM pays WHERE id=?", (pid,)).fetchone()
        db.execute("UPDATE users SET bal=bal+? WHERE id=?", (amt, user))
    return user, amt

def refund(oid, old):
    with db:
        db.execute("BEGIN")
        if not move("orders", oid, old, "refunded"): return None
        user, amt = db.execute("SELECT user,amt FROM orders WHERE id=?", (oid,)).fetchone()
        db.execute("UPDATE users SET bal=bal+? WHERE id=?", (amt, user))
    return user

# ---------- обязательная подписка ----------
async def subscribed(uid):
    if uid == ADMIN: return True
    try:
        m = await bot.get_chat_member(CHANNEL, uid)
        return m.status in ("creator", "administrator", "member") or getattr(m, "is_member", False)
    except Exception:
        logging.exception("Проверьте, что бот — админ канала")
        return False

async def gate(handler, event, data):
    msg = event.message if isinstance(event, CallbackQuery) else event
    if msg.chat.type == "private":
        db.execute("INSERT OR IGNORE INTO users(id) VALUES(?)", (event.from_user.id,))
    if await subscribed(event.from_user.id):
        if isinstance(event, CallbackQuery) and event.data == "sub":
            await event.answer("✅ Спасибо!")
            return await banner(msg, "menu", "⭐ Добро пожаловать в Owerpass Stars!", menu(event.from_user.id))
        return await handler(event, data)
    if msg.chat.type != "private": return
    await msg.answer(f"🔒 Для работы с ботом подпишитесь на {CHANNEL}", reply_markup=kb(
        [("📢 Подписаться", f"https://t.me/{CHANNEL.lstrip('@')}")], [("✅ Проверить", "sub")]))
    if isinstance(event, CallbackQuery): await event.answer()

dp.message.outer_middleware(gate)
dp.callback_query.outer_middleware(gate)

# ---------- меню ----------
@dp.message(Command("start", "cancel"))
async def start(m: Message, state: FSMContext):
    await state.clear()
    await banner(m, "menu", f"⭐ Добро пожаловать в Owerpass Stars!\n\n💎 Звёзды себе и друзьям\n💵 Цена: {PRICE} грн за 1 ⭐\n\n👇 Выберите действие", menu(m.from_user.id))

@dp.message(F.text == B_BUY)
async def buy(m: Message, state: FSMContext):
    await state.clear()
    await banner(m, "buy", "🎁 Кому звёзды?", kb([("🙋 Себе", "to:me"), ("👥 Другому", "to:other")]))

@dp.message(F.text == B_TOP)
async def top(m: Message, state: FSMContext):
    await state.set_state(S.amount)
    await banner(m, "top", f"💰 Пополнение баланса\n{LINE}\n👇 Выберите сумму или напишите свою (от 20 грн)",
                 kb([("💵 50 грн", "am:50"), ("💵 100 грн", "am:100")], [("💵 250 грн", "am:250"), ("💵 500 грн", "am:500")], CANCEL))

@dp.message(F.text == B_ME)
async def profile(m: Message, state: FSMContext):
    await state.clear()
    uid = m.from_user.id
    bal = db.execute("SELECT bal FROM users WHERE id=?", (uid,)).fetchone()[0]
    n, total = db.execute("SELECT COUNT(*), COALESCE(SUM(stars),0) FROM orders WHERE user=? AND status='done'", (uid,)).fetchone()
    await m.answer(f"👤 Профиль\n\n🆔 {uid}\n💳 Баланс: {uah(bal)}\n📦 Заказов: {n}\n⭐ Куплено звёзд: {total}", reply_markup=menu(uid))

@dp.message(F.text == B_HELP)
async def help_(m: Message, state: FSMContext):
    await state.clear()
    sup = env.get("SUPPORT", "").lstrip("@")
    await m.answer(f"🆘 Как купить звёзды\n{LINE}\n1️⃣ Нажмите «💰 Пополнить»\n2️⃣ Оплатите удобным способом\n3️⃣ Нажмите «⭐ Купить звёзды»\n4️⃣ Укажите получателя и количество\n{LINE}\n⚡ Звёзды приходят автоматически",
                   reply_markup=kb([("👨‍💻 Поддержка", f"https://t.me/{sup}")]) if sup else None)

@dp.callback_query(F.data == "x")
async def cancel(c: CallbackQuery, state: FSMContext):
    await state.clear(); await c.answer("Отменено")
    await c.message.delete()

# ---------- отзывы ----------
@dp.message(F.text == B_REV)
async def reviews(m: Message, state: FSMContext):
    await state.clear()
    rows = db.execute("SELECT rating,text FROM reviews WHERE ok=1 ORDER BY oid DESC LIMIT 5").fetchall()
    body = "\n\n".join(f"{'⭐' * r}\n{t}" for r, t in rows) or "Пока нет отзывов — станьте первым после покупки!"
    await m.answer("📝 Последние отзывы\n\n" + body, reply_markup=kb([("📢 Все отзывы", f"https://t.me/{REVIEWS.lstrip('@')}")]))

@dp.callback_query(F.data.startswith("rate:"))
async def rate(c: CallbackQuery, state: FSMContext):
    _, oid, r = c.data.split(":")
    if not db.execute("SELECT 1 FROM orders WHERE id=? AND user=? AND status='done'", (oid, c.from_user.id)).fetchone():
        return await c.answer("Недоступно")
    await state.set_state(S.review); await state.update_data(oid=int(oid), rating=int(r))
    await c.answer(); await c.message.edit_text("✍️ Напишите пару слов о покупке:")

@dp.message(S.review, F.text)
async def save_review(m: Message, state: FSMContext):
    d = await state.get_data(); await state.clear()
    text = m.text[:500]
    if db.execute("INSERT OR IGNORE INTO reviews(oid,user,rating,text) VALUES(?,?,?,?)", (d["oid"], m.from_user.id, d["rating"], text)).rowcount:
        await bot.send_message(ADMIN, f"📝 Отзыв {'⭐' * d['rating']}\n{text}", reply_markup=kb([("📢 Опубликовать", f"adm:pub:{d['oid']}")]))
    await m.answer("💜 Спасибо за отзыв!", reply_markup=menu(m.from_user.id))

# ---------- админ-панель ----------
@dp.message(F.text == B_ADM, F.from_user.id == ADMIN)
async def panel(m: Message, state: FSMContext):
    await state.clear()
    await m.answer("⚙️ Админ-панель", reply_markup=kb([("📊 Статистика", "p:stat"), ("👛 Кошелёк", "p:wallet")], [("📢 Рассылка", "p:cast"), ("⏳ Заявки", "p:queue")]))

@dp.callback_query(F.data.startswith("p:"), F.from_user.id == ADMIN)
async def panel_action(c: CallbackQuery, state: FSMContext):
    await c.answer(); what = c.data[2:]
    one = lambda q: db.execute(q).fetchone()[0]
    if what == "stat":
        await c.message.answer(f"📊 Пользователей: {one('SELECT COUNT(*) FROM users')}\n💳 На балансах: {uah(one('SELECT COALESCE(SUM(bal),0) FROM users'))}\n⭐ Продано: {one(chr(83)+'ELECT COALESCE(SUM(stars),0) FROM orders WHERE status=' + repr('done'))}\n💵 Выручка: {uah(one('SELECT COALESCE(SUM(amt),0) FROM orders WHERE status=' + repr('done')))}")
    elif what == "wallet":
        try:
            async with fragment() as f: info = await f.get_wallet()
            seed, kind = seed_info()
            await c.message.answer(f"👛 {info}\n\nФраза: {len(seed.split())} слов, формат {kind}\nСверьте адрес с кошельком в приложении!")
        except Exception as e:
            await c.message.answer(f"❌ {type(e).__name__}: {e}\n\n🔑 TONAPI_KEY: длина {len(env['TONAPI_KEY'])}, сервис {api_provider()}"[:1500])
    elif what == "cast":
        await state.set_state(S.cast)
        await c.message.answer("📢 Пришлите сообщение для рассылки (текст, фото, видео). Отмена: /cancel")
    else:
        pays = db.execute("SELECT id,amt FROM pays WHERE status='review'").fetchall()
        orders = db.execute("SELECT id FROM orders WHERE status='review'").fetchall()
        for pid, amt in pays:
            await c.message.answer(f"💳 Пополнение #{pid}: {uah(amt)}", reply_markup=kb([("✅ Пришло", f"adm:ok:{pid}"), ("❌ Нет", f"adm:no:{pid}")]))
        for (oid,) in orders:
            await c.message.answer(f"📦 Заказ #{oid}", reply_markup=kb([("Звёзды ушли", f"adm:done:{oid}"), ("Вернуть деньги", f"adm:ref:{oid}")]))
        if not pays and not orders: await c.message.answer("✅ Заявок нет")

@dp.message(S.cast, F.from_user.id == ADMIN)
async def cast(m: Message, state: FSMContext):
    await state.clear()
    sent = 0
    await m.answer("⏳ Рассылаю…")
    for (uid,) in db.execute("SELECT id FROM users").fetchall():
        try:
            await m.copy_to(uid); sent += 1
        except Exception:
            pass  # пользователь заблокировал бота
        await asyncio.sleep(0.05)
    await m.answer(f"✅ Доставлено: {sent}")

# ---------- пополнение ----------
@dp.message(S.amount, F.text)
async def amount(m: Message, state: FSMContext):
    try:
        value = Decimal(m.text.replace(",", ".")).quantize(Decimal("0.01"))
        assert 20 <= value <= 100000
    except (InvalidOperation, AssertionError):
        return await m.answer("Введите число от 20 до 100000")
    await choose_method(m, state, int(value * 100))

async def choose_method(msg, state, amt):
    await state.update_data(amt=amt)
    await msg.answer(f"🧾 Пополнение на {uah(amt)}\n{LINE}\n👇 Выберите способ оплаты",
                     reply_markup=kb([("💎 CryptoBot", "pay:cb"), ("🚀 xRocket", "pay:xr")], [("💳 Перевод на карту", "pay:card")], CANCEL))

@dp.callback_query(S.amount, F.data.startswith("am:"))
async def quick_amount(c: CallbackQuery, state: FSMContext):
    await c.answer()
    await choose_method(c.message, state, int(c.data[3:]) * 100)

async def cryptobot(method, **params):
    async with aiohttp.ClientSession(headers={"Crypto-Pay-API-Token": env["CRYPTOBOT_TOKEN"]}) as s:
        async with s.post(f"https://pay.crypt.bot/api/{method}", json=params) as r:
            data = await r.json()
    if not data["ok"]: raise RuntimeError(data)
    return data["result"]

@dp.callback_query(F.data.startswith("pay:"))
async def pay(c: CallbackQuery, state: FSMContext):
    amt = (await state.get_data()).get("amt")
    if not amt: return await c.answer("Начните заново: /start", show_alert=True)
    await state.clear(); await c.answer()
    method, value = c.data[4:], f"{amt / 100:.2f}"
    pid = db.execute("INSERT INTO pays(user,amt,method) VALUES(?,?,?)", (c.from_user.id, amt, method)).lastrowid
    if method == "card":
        await state.set_state(S.receipt); await state.update_data(pid=pid)
        digits = re.sub(r"\D", "", env["CARD"].split("(")[0])
        markup = kb(CANCEL)
        markup.inline_keyboard.insert(0, [Btn(text="📋 Скопировать карту", copy_text=CopyTextButton(text=digits or env["CARD"]))])
        return await c.message.answer(f"💳 Оплата на карту\n{LINE}\n💵 Сумма: {value} грн\n🏦 Карта: {env['CARD']}\n{LINE}\n📸 После перевода пришлите сюда скриншот чека", reply_markup=markup)
    try:
        if method == "cb":
            inv = await cryptobot("createInvoice", currency_type="fiat", fiat="UAH", amount=value)
            ext, url = inv["invoice_id"], inv["bot_invoice_url"]
        else:
            # счёт в USDT по курсу CryptoBot
            rates = await cryptobot("getExchangeRates")
            rate = next(Decimal(r["rate"]) for r in rates if r["source"] == "USDT" and r["target"] == "UAH" and r["is_valid"])
            usdt = str((Decimal(value) / rate).quantize(Decimal("0.01"), rounding="ROUND_UP"))
            client = xRocketPayAPI(token=env["XROCKET_TOKEN"])
            inv = await asyncio.to_thread(client.create_invoice, price_currency="USDT", price_amount=usdt)
            ext, url = inv.id, inv.links.telegramMiniAppLink or inv.links.telegramBotLink or inv.links.webLink
    except Exception as e:
        logging.exception("invoice")
        await bot.send_message(ADMIN, f"⚠️ Ошибка счёта {method}: {type(e).__name__}: {e}"[:1000])
        return await c.message.answer("😔 Не удалось создать счёт, попробуйте другой способ.")
    db.execute("UPDATE pays SET ext=? WHERE id=?", (str(ext), pid))
    await c.message.answer(f"🧾 Счёт #{pid}\n{LINE}\n💵 Сумма: {value} грн\n⏳ Статус: ожидает оплаты\n{LINE}\n1️⃣ Нажмите «Оплатить»\n2️⃣ Затем «Проверить оплату»",
                           reply_markup=kb([("💸 Оплатить", url)], [("🔄 Проверить оплату", f"chk:{pid}")], CANCEL))

@dp.callback_query(F.data.startswith("chk:"))
async def check(c: CallbackQuery):
    pid = int(c.data[4:])
    row = db.execute("SELECT method,ext FROM pays WHERE id=? AND user=? AND status='new'", (pid, c.from_user.id)).fetchone()
    if not row: return await c.answer("Счёт уже зачислен или не найден", show_alert=True)
    try:
        if row[0] == "cb":
            items = (await cryptobot("getInvoices", invoice_ids=row[1]))["items"]
            paid = any(str(i["invoice_id"]) == row[1] and i["status"] == "paid" for i in items)
        else:
            client = xRocketPayAPI(token=env["XROCKET_TOKEN"])
            paid = (await asyncio.to_thread(client.get_invoice_info, invoice_id=row[1])).status == "paid"
    except Exception:
        logging.exception("check")
        return await c.answer("Ошибка проверки, попробуйте позже", show_alert=True)
    if not paid: return await c.answer("Оплата пока не найдена", show_alert=True)
    if credit(pid): await c.message.edit_text(f"✅ Оплата получена!\n💰 Баланс пополнен. Можно покупать звёзды ⭐")

@dp.message(S.receipt, F.photo | F.document)
async def receipt(m: Message, state: FSMContext):
    pid = (await state.get_data())["pid"]
    await state.clear()
    if not move("pays", pid, "new", "review"): return
    amt = db.execute("SELECT amt FROM pays WHERE id=?", (pid,)).fetchone()[0]
    await m.copy_to(ADMIN)
    await bot.send_message(ADMIN, f"Пополнение #{pid}: {uah(amt)}, id {m.from_user.id}\nПроверьте поступление в банке!",
                           reply_markup=kb([("✅ Пришло", f"adm:ok:{pid}"), ("❌ Нет", f"adm:no:{pid}")]))
    await m.answer("🕐 Чек отправлен на проверку.\nМы сообщим, как только платёж подтвердят ✅")

# ---------- покупка ----------
def seed_info():
    """Чистит фразу и сам определяет её формат: TON или BIP-39 (multichain)."""
    words = re.findall(r"[a-z]+", env["TON_SEED"].lower())
    entropy = hmac.new(" ".join(words).encode(), b"", hashlib.sha512).digest()
    is_ton = len(words) == 24 and hashlib.pbkdf2_hmac("sha512", entropy, b"TON seed version", 390)[0] == 0
    return " ".join(words), "ton" if is_ton else "multichain"

def api_provider():
    """Ключ TON Center - это 64 символа 0-9/a-f, всё остальное считаем ключом TonAPI."""
    return "toncenter" if re.fullmatch(r"[0-9a-fA-F]{64}", env["TONAPI_KEY"]) else "tonapi"

def fragment():
    seed, kind = seed_info()
    return pyfragment.FragmentClient(seed=seed, api_key=env["TONAPI_KEY"], cookies=COOKIES,
        wallet_version=env.get("WALLET_VERSION", "V5R1"), mnemonic_type=kind, api_provider=api_provider())

async def ask_stars(msg, state, target):
    await state.update_data(target=target); await state.set_state(S.stars)
    packs = [(f"⭐ {n} • {PRICE * n:.0f} грн", f"st:{n}") for n in (50, 100, 250, 500, 1000, 2500)]
    await msg.answer(f"🎁 Получатель: @{target}\n💵 Цена: {PRICE} грн за 1 ⭐\n{LINE}\n👇 Выберите пакет или напишите число (от 50)",
                     reply_markup=kb(packs[:2], packs[2:4], packs[4:], CANCEL))

@dp.callback_query(F.data.startswith("to:"))
async def to(c: CallbackQuery, state: FSMContext):
    await c.answer()
    if c.data == "to:me":
        if c.from_user.username: return await ask_stars(c.message, state, c.from_user.username)
        return await c.message.answer("У вас нет username. Задайте его в настройках Telegram.")
    await state.set_state(S.target)
    await c.message.answer("Введите @username получателя:")

@dp.message(S.target, F.text)
async def target(m: Message, state: FSMContext):
    name = m.text.strip().removeprefix("https://t.me/").lstrip("@")
    if not re.fullmatch(r"[A-Za-z][A-Za-z0-9_]{3,31}", name): return await m.answer("Неверный username")
    await ask_stars(m, state, name)

@dp.message(S.stars, F.text)
async def stars(m: Message, state: FSMContext):
    if not re.fullmatch(r"\d{2,6}", m.text) or int(m.text) < 50: return await m.answer("Целое число от 50 до 999999")
    await make_order(m, state, m.from_user.id, int(m.text))

@dp.callback_query(S.stars, F.data.startswith("st:"))
async def quick_stars(c: CallbackQuery, state: FSMContext):
    await c.answer()
    await make_order(c.message, state, c.from_user.id, int(c.data[3:]))

async def make_order(msg, state, uid, n):
    name = (await state.get_data())["target"]
    amt = int((PRICE * n * 100).to_integral_value(rounding="ROUND_UP"))
    await state.clear()
    oid = db.execute("INSERT INTO orders(user,target,stars,amt) VALUES(?,?,?,?)", (uid, name, n, amt)).lastrowid
    await msg.answer(f"🧾 Заказ #{oid}\n{LINE}\n🎁 Получатель: @{name}\n⭐ Звёзд: {n}\n💵 К оплате: {uah(amt)}\n{LINE}\nПроверьте юз и подтвердите 👇", reply_markup=kb([("✅ Купить", f"ok:{oid}")], CANCEL))

@dp.callback_query(F.data.startswith("ok:"))
async def confirm(c: CallbackQuery):
    oid = int(c.data[3:])
    with db:
        db.execute("BEGIN")
        row = db.execute("SELECT target,stars,amt FROM orders WHERE id=? AND user=? AND status='draft'", (oid, c.from_user.id)).fetchone()
        if not row: return await c.answer("Заказ уже обработан")
        name, n, amt = row
        enough = db.execute("UPDATE users SET bal=bal-? WHERE id=? AND bal>=?", (amt, c.from_user.id, amt)).rowcount
        if enough: move("orders", oid, "draft", "pending")
    if not enough: return await c.answer("Недостаточно средств", show_alert=True)
    await c.answer(); await c.message.edit_text("⏳ Покупаем звёзды…")
    try:
        async with fragment_lock:
            async with fragment() as f:
                before = (await f.get_wallet()).gram_balance
                if before <= 0.1:
                    raise pyfragment.ConfigurationError("На кошельке бота нет TON")
                res = await f.purchase_stars("@" + name, amount=n)
                sent = False
                for _ in range(12):  # ждём списания до 1 минуты
                    await asyncio.sleep(5)
                    if (await f.get_wallet()).gram_balance < before:
                        sent = True
                        break
    except (pyfragment.RecipientError, pyfragment.TransactionError, pyfragment.CookieError,
            pyfragment.ConfigurationError, pyfragment.VerificationError) as e:
        # точно ничего не отправлено: возвращаем деньги
        refund(oid, "pending")
        await bot.send_message(ADMIN, f"Заказ #{oid} отменён: {type(e).__name__}: {e}")
        return await c.message.answer("❌ Не получилось, деньги возвращены на баланс.", reply_markup=menu(c.from_user.id))
    except Exception as e:
        if "Failed to fetch the wallet state" in str(e):  # сбой до отправки: возвращаем деньги
            refund(oid, "pending")
            await bot.send_message(ADMIN, f"Заказ #{oid} отменён, проверьте TONAPI_KEY: {e}"[:1000])
            return await c.message.answer("❌ Не получилось, деньги возвращены на баланс.", reply_markup=menu(c.from_user.id))
        # транзакция могла уйти: НЕ возвращаем автоматически
        logging.exception("purchase")
        await review(oid, f"{type(e).__name__}: {e}")
        return await c.message.answer("Заказ на ручной проверке, поддержка скоро ответит.")
    if not (sent and res.confirmed):
        await review(oid, f"Списание не подтверждено, tx {res.transaction_id}")
        return await c.message.answer("🕐 Заказ на проверке. Мы сообщим результат.")
    db.execute("UPDATE orders SET status='done', tx=? WHERE id=?", (res.transaction_id, oid))
    await c.message.answer(f"🎉 {n} ⭐ отправлены @{name}!\n\nОцените покупку 👇", reply_markup=kb([(f"{i}⭐", f"rate:{oid}:{i}") for i in range(1, 6)]))

# ---------- админ ----------
@dp.message(Command("refund"), F.from_user.id == ADMIN)
async def manual_refund(m: Message):
    """/refund 7 - вернуть деньги за заказ, ошибочно отмеченный выполненным."""
    oid = (m.text.split() + [""])[1]
    user = refund(int(oid), "done") if oid.isdigit() else None
    if not user: return await m.answer("Формат: /refund номер_заказа (только выполненные)")
    await bot.send_message(user, f"↩️ Заказ #{oid} не выполнен, деньги возвращены на баланс.")
    await m.answer("✅ Возвращено")

async def review(oid, reason):
    move("orders", oid, "pending", "review")
    info = db.execute("SELECT user,target,stars,amt FROM orders WHERE id=?", (oid,)).fetchone()
    await bot.send_message(ADMIN, f"⚠️ Заказ #{oid} {info}\n{reason}\nСначала проверьте историю кошелька!",
                           reply_markup=kb([("Звёзды ушли", f"adm:done:{oid}"), ("Вернуть деньги", f"adm:ref:{oid}")]))

@dp.callback_query(F.data.startswith("adm:"), F.from_user.id == ADMIN)
async def admin(c: CallbackQuery):
    _, act, rid = c.data.split(":"); rid = int(rid)
    if act == "pub":
        row = db.execute("SELECT rating,text FROM reviews WHERE oid=? AND ok=0", (rid,)).fetchone()
        if not row: return await c.answer("Уже опубликован")
        await bot.send_message(REVIEWS, f"📝 Отзыв клиента\n{'⭐' * row[0]}\n\n{row[1]}")
        db.execute("UPDATE reviews SET ok=1 WHERE oid=?", (rid,))
        await c.message.edit_reply_markup()
        return await c.answer("Опубликовано")
    user, text = None, ""
    if act == "ok" and (r := credit(rid, "review")): user, text = r[0], "✅ Баланс пополнен"
    elif act == "no" and move("pays", rid, "review", "rejected"):
        user, text = db.execute("SELECT user FROM pays WHERE id=?", (rid,)).fetchone()[0], "❌ Платёж не найден"
    elif act == "done" and move("orders", rid, "review", "done"):
        user, text = db.execute("SELECT user FROM orders WHERE id=?", (rid,)).fetchone()[0], "✅ Звёзды отправлены"
    elif act == "ref" and (user := refund(rid, "review")): text = "Деньги возвращены на баланс"
    if not user: return await c.answer("Уже обработано")
    await c.message.edit_reply_markup(); await c.answer("Готово")
    await bot.send_message(user, text, reply_markup=menu(user))

async def main():
    logging.basicConfig(level=logging.INFO)
    # заказы, прерванные перезапуском
    for (oid,) in db.execute("SELECT id FROM orders WHERE status IN ('pending','review')").fetchall():
        await review(oid, "Не завершён до перезапуска")
    await dp.start_polling(bot)

if __name__ == "__main__":
    asyncio.run(main())
