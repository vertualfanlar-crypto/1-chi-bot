"""
Reklama uchun to'lovli Telegram bot (ko'p guruhli).

- Har kim botni o'z guruhiga qo'shadi va admin qiladi.
- Guruh egasi botning lichkasida /panel orqali o'z guruhini sozlaydi:
  karta raqami, karta egasi, narx, muddat (kun).
- Guruhda to'lov qilmagan odam link tashlasa, bot o'chiradi va "to'lov qilish" tugmasini beradi.
- Odam to'lov qilib chek yuboradi -> chek o'sha guruh egasiga boradi -> u tasdiqlaydi.
- Tasdiqlangan odam o'sha guruhda belgilangan kun davomida link tashlay oladi.

Sozlamalar .env faylida (namunasi: .env.example). Faqat BOT_TOKEN majburiy.
"""
import asyncio
import html
import logging
import os
import re
import sqlite3
import tempfile
import time
from datetime import datetime

from aiogram import Bot, Dispatcher, F
from aiogram.client.default import DefaultBotProperties
from aiogram.enums import ChatType, ParseMode
from aiogram.filters import Command, CommandObject, CommandStart
from aiogram.types import (
    BufferedInputFile,
    CallbackQuery,
    ChatMemberUpdated,
    InlineKeyboardButton,
    InlineKeyboardMarkup,
    Message,
)
from aiogram.dispatcher.event.bases import SkipHandler
from aiohttp import ClientSession, ClientTimeout, web
from dotenv import load_dotenv

load_dotenv()

BOT_TOKEN = os.getenv("BOT_TOKEN", "")
# Bot egasi (siz / mijoz) — umumiy statistika uchun. Ixtiyoriy.
SUPER_ADMIN_IDS = [int(x) for x in os.getenv("SUPER_ADMIN_IDS", "").replace(" ", "").split(",") if x]
# Yangi guruh uchun boshlang'ich tariflar: "KUN:NARX,KUN:NARX"
DEFAULT_TARIFFS = os.getenv("DEFAULT_TARIFFS", "1:20000,15:50000")
WARN_DELETE_SECONDS = int(os.getenv("WARN_DELETE_SECONDS", "30"))
# Baza zaxirasi yuboriladigan chat (bo'sh bo'lsa — birinchi super admin).
# Render kabi diski o'chib ketadigan hostinglarda ma'lumot yo'qolmasligi uchun.
BACKUP_CHAT_ID = int(os.getenv("BACKUP_CHAT_ID") or (SUPER_ADMIN_IDS[0] if SUPER_ADMIN_IDS else 0))
# Render avtomatik beradi: PORT va RENDER_EXTERNAL_URL
PORT = int(os.getenv("PORT", "0"))
SELF_URL = os.getenv("SELF_URL") or os.getenv("RENDER_EXTERNAL_URL", "")

DB_PATH = os.path.join(os.path.dirname(os.path.abspath(__file__)), "bot.db")

logging.basicConfig(level=logging.INFO, format="%(asctime)s %(levelname)s %(message)s")

# ================================================================ baza
db: sqlite3.Connection = None  # init_db() da ochiladi
_db_dirty = False


def init_db():
    global db
    db = sqlite3.connect(DB_PATH)
    db.executescript(
        """
        CREATE TABLE IF NOT EXISTS users (
            user_id INTEGER PRIMARY KEY,
            name TEXT,
            username TEXT,
            waiting_chat INTEGER DEFAULT 0,     -- qaysi guruh uchun chek kutilmoqda
            waiting_tariff INTEGER DEFAULT 0    -- qaysi tarif tanlangan
        );
        CREATE TABLE IF NOT EXISTS tariffs (
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            chat_id INTEGER,
            days INTEGER,
            price INTEGER           -- so'mda
        );
        CREATE TABLE IF NOT EXISTS groups (
            chat_id INTEGER PRIMARY KEY,
            title TEXT,
            owner_id INTEGER,
            card_number TEXT DEFAULT '',
            card_owner TEXT DEFAULT '',
            price TEXT DEFAULT '',
            days INTEGER DEFAULT 30,
            enabled INTEGER DEFAULT 1,
            bot_is_admin INTEGER DEFAULT 0,
            added INTEGER
        );
        CREATE TABLE IF NOT EXISTS subs (
            user_id INTEGER,
            chat_id INTEGER,
            paid_until INTEGER,
            reminded INTEGER DEFAULT 0,
            PRIMARY KEY (user_id, chat_id)
        );
        CREATE TABLE IF NOT EXISTS payments (
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            user_id INTEGER,
            chat_id INTEGER,
            status TEXT,            -- pending / approved / rejected
            days INTEGER,
            price INTEGER,
            created INTEGER
        );
        CREATE TABLE IF NOT EXISTS ads (
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            user_id INTEGER,
            chat_id INTEGER,
            src_chat INTEGER,       -- reklama xabari qayerda (foydalanuvchi lichkasi)
            src_msg INTEGER,
            status TEXT,            -- pending / posted / rejected
            posted_msg INTEGER,
            created INTEGER
        );
        """
    )
    # Eski bazalar uchun yangi ustun
    try:
        db.execute("ALTER TABLE groups ADD COLUMN ad_moderation INTEGER DEFAULT 1")
    except sqlite3.OperationalError:
        pass
    db.commit()


def q1(sql, args=()):
    return db.execute(sql, args).fetchone()


def qall(sql, args=()):
    return db.execute(sql, args).fetchall()


def run(sql, args=()):
    global _db_dirty
    cur = db.execute(sql, args)
    db.commit()
    _db_dirty = True
    return cur


def save_user(u):
    run(
        "INSERT INTO users(user_id, name, username) VALUES(?,?,?) "
        "ON CONFLICT(user_id) DO UPDATE SET name=excluded.name, username=excluded.username",
        (u.id, u.full_name, u.username or ""),
    )


def get_group(chat_id: int):
    r = q1(
        "SELECT chat_id, title, owner_id, card_number, card_owner, price, days, enabled, bot_is_admin, ad_moderation "
        "FROM groups WHERE chat_id=?",
        (chat_id,),
    )
    if not r:
        return None
    keys = ["chat_id", "title", "owner_id", "card_number", "card_owner", "price", "days", "enabled", "bot_is_admin",
            "ad_moderation"]
    return dict(zip(keys, r))


def get_tariffs(chat_id: int):
    return qall("SELECT id, days, price FROM tariffs WHERE chat_id=? ORDER BY days", (chat_id,))


def fmt_price(p: int) -> str:
    return f"{p:,}".replace(",", " ") + " so'm"


def tariff_label(days: int, price: int) -> str:
    return f"{days} kun — {fmt_price(price)}"


def group_ready(g) -> bool:
    """Guruh to'lov qabul qilishga tayyormi (karta va kamida bitta tarif bor)."""
    return bool(g and g["enabled"] and g["card_number"] and get_tariffs(g["chat_id"]))


def upsert_group(chat_id, title, owner_id=None, bot_is_admin=None):
    if q1("SELECT 1 FROM groups WHERE chat_id=?", (chat_id,)):
        run("UPDATE groups SET title=? WHERE chat_id=?", (title, chat_id))
        if owner_id:
            run("UPDATE groups SET owner_id=? WHERE chat_id=? AND (owner_id IS NULL OR owner_id=0)", (owner_id, chat_id))
    else:
        run(
            "INSERT INTO groups(chat_id, title, owner_id, added) VALUES(?,?,?,?)",
            (chat_id, title, owner_id or 0, int(time.time())),
        )
        for part in DEFAULT_TARIFFS.split(","):
            if ":" in part:
                d, p = part.split(":")
                run("INSERT INTO tariffs(chat_id, days, price) VALUES(?,?,?)", (chat_id, int(d), int(p)))
    if bot_is_admin is not None:
        run("UPDATE groups SET bot_is_admin=? WHERE chat_id=?", (int(bot_is_admin), chat_id))


def paid_until(user_id: int, chat_id: int) -> int:
    r = q1("SELECT paid_until FROM subs WHERE user_id=? AND chat_id=?", (user_id, chat_id))
    return r[0] if r else 0


def add_days(user_id: int, chat_id: int, days: int) -> int:
    start = max(paid_until(user_id, chat_id), int(time.time()))
    until = start + days * 86400
    run(
        "INSERT INTO subs(user_id, chat_id, paid_until, reminded) VALUES(?,?,?,0) "
        "ON CONFLICT(user_id, chat_id) DO UPDATE SET paid_until=excluded.paid_until, reminded=0",
        (user_id, chat_id, until),
    )
    return until


def fmt_date(ts: int) -> str:
    return datetime.fromtimestamp(ts).strftime("%d.%m.%Y %H:%M")


def esc(s) -> str:
    return html.escape(str(s or ""))


def enc_chat(chat_id: int) -> str:
    """Guruh ID sini deep-link uchun kodlash (-100123 -> g100123)."""
    return "g" + str(abs(chat_id))


def dec_chat(payload: str):
    if payload and payload.startswith("g") and payload[1:].isdigit():
        return -int(payload[1:])
    return None


# ================================================================ bot
bot = Bot(BOT_TOKEN, default=DefaultBotProperties(parse_mode=ParseMode.HTML))
dp = Dispatcher()
BOT_USERNAME = ""

# Admin panelda matn kiritish holati: user_id -> (chat_id, field)
pending_input: dict[int, tuple[int, str]] = {}
# Reklama yuborish holati: user_id -> chat_id (qaysi guruhga reklama kutilmoqda)
ad_waiting: dict[int, int] = {}

FIELDS = {
    "card_number": "💳 Karta raqamini yuboring (masalan: <code>8600 1234 5678 9012</code>)",
    "card_owner": "👤 Karta egasining ism-familiyasini yuboring",
    "tariff": "➕ Yangi tarif: <code>KUN NARX</code>\nMasalan: <code>30 80000</code> (30 kun — 80 000 so'm)",
    "manual": "➕ Odamga qo'lda ruxsat berish: <code>USER_ID KUN</code>\nMasalan: <code>123456789 30</code>",
}


def kb(rows):
    return InlineKeyboardMarkup(inline_keyboard=[[InlineKeyboardButton(**b) for b in row] for row in rows])


def start_menu():
    return kb([
        [{"text": "📝 Reklama joylash", "callback_data": "ads"}],
        [{"text": "📅 Mening obunalarim", "callback_data": "mysubs"}],
        [{"text": "➕ Botni o'z guruhimga qo'shish", "url": f"https://t.me/{BOT_USERNAME}?startgroup=true"}],
        [{"text": "⚙️ Admin panel (guruhlarim)", "callback_data": "panel"}],
    ])


def active_subs(user_id: int):
    return qall(
        "SELECT g.chat_id, g.title, s.paid_until FROM subs s JOIN groups g ON g.chat_id=s.chat_id "
        "WHERE s.user_id=? AND s.paid_until>? ORDER BY g.title",
        (user_id, int(time.time())),
    )


def msg_link(chat_id: int, msg_id: int) -> str:
    """Guruhdagi xabar havolasi (superguruh uchun)."""
    s = str(chat_id)
    return f"https://t.me/c/{s[4:]}/{msg_id}" if s.startswith("-100") else ""


# ---------------------------------------------------------------- /start
@dp.message(CommandStart(), F.chat.type == ChatType.PRIVATE)
async def cmd_start(m: Message, command: CommandObject):
    save_user(m.from_user)
    pending_input.pop(m.from_user.id, None)
    ad_waiting.pop(m.from_user.id, None)
    if command.args == "panel":
        await send_panel(m, m.from_user.id)
        return
    chat_id = dec_chat(command.args or "")
    if chat_id:
        await show_buy(m, chat_id)
        return
    await m.answer(
        f"Assalomu alaykum, <b>{esc(m.from_user.full_name)}</b>!\n\n"
        f"🤖 Bu bot guruhlarda <b>reklamani pullik</b> qiladi. Uni <b>istalgan odam</b> o'z guruhiga "
        f"qo'shib, <b>o'z kartasini</b> ulashi mumkin.\n\n"
        f"<b>👑 Guruh egalari uchun:</b>\n"
        f"1) «➕ Botni o'z guruhimga qo'shish» tugmasini bosing va guruhni tanlang.\n"
        f"2) Botni <b>admin</b> qiling (xabar o'chirish huquqi bilan).\n"
        f"3) «⚙️ Admin panel» da <b>kartangiz</b> va <b>tariflaringizni</b> kiriting.\n"
        f"4) Pul sizning kartangizga tushadi, cheklar sizga keladi.\n\n"
        f"<b>📣 Reklama beruvchilar uchun:</b>\n"
        f"Guruhdagi «💳 Reklama huquqini olish» tugmasini bosing, to'lov qiling, so'ng "
        f"«📝 Reklama joylash» orqali reklamangizni yuboring.",
        reply_markup=start_menu(),
    )


async def show_buy(m: Message, chat_id: int):
    g = get_group(chat_id)
    if not group_ready(g):
        await m.answer("❌ Bu guruhda hozircha to'lov qabul qilinmayapti. Guruh admini bilan bog'laning.")
        return
    until = paid_until(m.chat.id, chat_id)
    status = f"\n\n✅ Sizda faol obuna bor: <b>{fmt_date(until)}</b> gacha. To'lov qilsangiz uzayadi." if until > time.time() else ""
    rows = [[{"text": f"📅 {tariff_label(d, p)}", "callback_data": f"pay:{chat_id}:{tid}"}]
            for tid, d, p in get_tariffs(chat_id)]
    await m.answer(
        f"📢 Guruh: <b>{esc(g['title'])}</b>\n\n"
        f"Reklama (link) tashlash huquqi uchun <b>tarifni tanlang</b>:{status}",
        reply_markup=kb(rows),
    )


@dp.callback_query(F.data.startswith("buy:"))
async def cb_buy(c: CallbackQuery):
    await show_buy(c.message, int(c.data.split(":")[1]))
    await c.answer()


@dp.callback_query(F.data.startswith("pay:"))
async def cb_pay(c: CallbackQuery):
    _, chat_id, tid = c.data.split(":")
    chat_id, tid = int(chat_id), int(tid)
    g = get_group(chat_id)
    t = q1("SELECT days, price FROM tariffs WHERE id=? AND chat_id=?", (tid, chat_id))
    if not group_ready(g) or not t:
        await c.answer("Bu tarif hozir mavjud emas", show_alert=True)
        return
    save_user(c.from_user)
    run("UPDATE users SET waiting_chat=?, waiting_tariff=? WHERE user_id=?", (chat_id, tid, c.from_user.id))
    await c.message.answer(
        f"Tarif: <b>{tariff_label(*t)}</b>\n\n"
        f"💳 Quyidagi kartaga <b>{fmt_price(t[1])}</b> o'tkazing:\n\n"
        f"<code>{esc(g['card_number'])}</code>\n"
        f"👤 {esc(g['card_owner'])}\n\n"
        f"✅ To'lovdan so'ng <b>chek rasmini (skrinshot)</b> shu yerga yuboring.\n"
        f"Guruh admini tekshirib, tasdiqlaydi."
    )
    await c.answer()


@dp.callback_query(F.data == "mysubs")
async def cb_mysubs(c: CallbackQuery):
    rows = qall(
        "SELECT g.title, s.paid_until FROM subs s JOIN groups g ON g.chat_id=s.chat_id "
        "WHERE s.user_id=? AND s.paid_until>?",
        (c.from_user.id, int(time.time())),
    )
    if not rows:
        await c.message.answer("❌ Sizda faol obuna yo'q.")
    else:
        text = "📅 <b>Faol obunalaringiz:</b>\n\n" + "\n".join(
            f"• {esc(t)} — {fmt_date(u)} gacha" for t, u in rows
        )
        await c.message.answer(text, reply_markup=kb([[{"text": "📝 Reklama joylash", "callback_data": "ads"}]]))
    await c.answer()


# ---------------------------------------------------------------- reklama joylash
@dp.callback_query(F.data == "ads")
async def cb_ads(c: CallbackQuery):
    subs = active_subs(c.from_user.id)
    if not subs:
        await c.message.answer(
            "❌ Sizda faol obuna yo'q.\n\nAvval guruhdagi «💳 Reklama huquqini olish» tugmasini bosib, "
            "to'lov qiling. Shundan so'ng shu yerdan reklama joylay olasiz."
        )
    elif len(subs) == 1:
        await ask_ad(c.message, c.from_user.id, subs[0][0])
    else:
        rows = [[{"text": f"📢 {t}", "callback_data": f"ad:{cid}"}] for cid, t, _ in subs]
        await c.message.answer("Qaysi guruhga reklama joylaysiz?", reply_markup=kb(rows))
    await c.answer()


@dp.callback_query(F.data.startswith("ad:"))
async def cb_ad(c: CallbackQuery):
    await ask_ad(c.message, c.from_user.id, int(c.data.split(":")[1]))
    await c.answer()


async def ask_ad(target: Message, user_id: int, chat_id: int):
    g = get_group(chat_id)
    if not g or paid_until(user_id, chat_id) <= time.time():
        await target.answer("❌ Bu guruhda faol obunangiz yo'q.")
        return
    pending_input.pop(user_id, None)
    ad_waiting[user_id] = chat_id
    note = ("Guruh admini tekshirgach, bot uni guruhga joylaydi."
            if g["ad_moderation"] else "Bot uni darhol guruhga joylaydi.")
    await target.answer(
        f"📝 <b>{esc(g['title'])}</b> guruhi uchun reklamangizni yuboring.\n\n"
        f"Matn, rasm (izoh bilan), video yoki fayl bo'lishi mumkin — bitta xabar ko'rinishida.\n"
        f"{note}\n\nBekor qilish: /start"
    )


async def post_ad(ad_id: int):
    """Reklamani guruhga joylaydi. Muvaffaqiyatli bo'lsa guruhdagi xabar ID sini qaytaradi."""
    user_id, chat_id, src_chat, src_msg = q1(
        "SELECT user_id, chat_id, src_chat, src_msg FROM ads WHERE id=?", (ad_id,))
    res = await bot.copy_message(chat_id=chat_id, from_chat_id=src_chat, message_id=src_msg)
    run("UPDATE ads SET status='posted', posted_msg=? WHERE id=?", (res.message_id, ad_id))
    link = msg_link(chat_id, res.message_id)
    g = get_group(chat_id)
    try:
        await bot.send_message(
            user_id,
            f"✅ Reklamangiz <b>{esc(g['title'])}</b> guruhiga joylandi!" + (f"\n{link}" if link else ""),
            reply_markup=kb([[{"text": "📝 Yana reklama joylash", "callback_data": f"ad:{chat_id}"}]]),
        )
    except Exception:
        pass
    return res.message_id


@dp.message(F.chat.type == ChatType.PRIVATE, lambda m: m.from_user and m.from_user.id in ad_waiting)
async def got_ad(m: Message):
    if m.text and m.text.startswith("/"):
        ad_waiting.pop(m.from_user.id, None)
        raise SkipHandler()  # buyruqni oddiy tartibda bajarish
    chat_id = ad_waiting.pop(m.from_user.id)
    g = get_group(chat_id)
    if not g or paid_until(m.from_user.id, chat_id) <= time.time():
        await m.answer("❌ Bu guruhda faol obunangiz yo'q.")
        return
    ad_id = run(
        "INSERT INTO ads(user_id, chat_id, src_chat, src_msg, status, created) VALUES(?,?,?,?, 'pending', ?)",
        (m.from_user.id, chat_id, m.chat.id, m.message_id, int(time.time())),
    ).lastrowid

    if not g["ad_moderation"]:
        try:
            await post_ad(ad_id)
        except Exception as e:
            logging.warning("Reklama joylanmadi %s: %s", chat_id, e)
            run("UPDATE ads SET status='rejected' WHERE id=?", (ad_id,))
            await m.answer("⚠️ Reklamani guruhga joylab bo'lmadi (bot guruhda admin emas bo'lishi mumkin).")
        return

    u = m.from_user
    try:
        await bot.send_message(
            g["owner_id"],
            f"📝 <b>Yangi reklama #{ad_id}</b>\n"
            f"📢 Guruh: {esc(g['title'])}\n"
            f"👤 {esc(u.full_name)} {('@' + esc(u.username)) if u.username else ''} (<code>{u.id}</code>)\n\n"
            f"Reklama matni pastda 👇",
        )
        await m.copy_to(g["owner_id"], reply_markup=kb([[
            {"text": "✅ Joylash", "callback_data": f"adok:{ad_id}"},
            {"text": "❌ Rad etish", "callback_data": f"adno:{ad_id}"},
        ]]))
    except Exception as e:
        logging.warning("Reklama egasiga yuborilmadi %s: %s", g["owner_id"], e)
        run("UPDATE ads SET status='rejected' WHERE id=?", (ad_id,))
        await m.answer("⚠️ Guruh admini botga hali /start bosmagan. Unga xabar bering.")
        return
    await m.answer("⏳ Reklamangiz guruh adminiga yuborildi. Tasdiqlangach guruhga joylanadi.")


@dp.callback_query(F.data.startswith(("adok:", "adno:")))
async def cb_ad_decide(c: CallbackQuery):
    action, ad_id = c.data.split(":")
    ad_id = int(ad_id)
    a = q1("SELECT user_id, chat_id, status FROM ads WHERE id=?", (ad_id,))
    if not a:
        await c.answer("Reklama topilmadi", show_alert=True)
        return
    user_id, chat_id, status = a
    g = get_group(chat_id)
    if not g or (c.from_user.id != g["owner_id"] and c.from_user.id not in SUPER_ADMIN_IDS):
        await c.answer("Bu guruh sizniki emas", show_alert=True)
        return
    if status != "pending":
        await c.answer("Bu reklama allaqachon ko'rib chiqilgan", show_alert=True)
    elif action == "adok":
        try:
            await post_ad(ad_id)
            await c.message.reply("✅ Reklama guruhga joylandi.")
        except Exception as e:
            logging.warning("Reklama joylanmadi %s: %s", chat_id, e)
            await c.answer("Joylab bo'lmadi: bot guruhda admin emasmi?", show_alert=True)
            return
    else:
        run("UPDATE ads SET status='rejected' WHERE id=?", (ad_id,))
        await c.message.reply("❌ Reklama rad etildi.")
        try:
            await bot.send_message(
                user_id,
                f"❌ <b>{esc(g['title'])}</b> guruhi uchun reklamangiz rad etildi.\n"
                f"Matnni o'zgartirib qayta yuborishingiz mumkin.",
                reply_markup=kb([[{"text": "📝 Qayta yuborish", "callback_data": f"ad:{chat_id}"}]]),
            )
        except Exception:
            pass
    try:
        await c.message.edit_reply_markup(reply_markup=None)
    except Exception:
        pass
    await c.answer()


# ---------------------------------------------------------------- chek qabul qilish
@dp.message(F.chat.type == ChatType.PRIVATE, F.photo | F.document)
async def got_receipt(m: Message):
    save_user(m.from_user)
    r = q1("SELECT waiting_chat, waiting_tariff FROM users WHERE user_id=?", (m.from_user.id,))
    chat_id, tid = (r[0], r[1]) if r else (0, 0)
    g = get_group(chat_id) if chat_id else None
    t = q1("SELECT days, price FROM tariffs WHERE id=?", (tid,)) if tid else None
    if not g or not t:
        await m.answer("Avval guruhdagi «💳 Reklama huquqini olish» tugmasini bosing, so'ng to'lov qiling.")
        return
    if not g["owner_id"]:
        await m.answer("Guruh admini hali botni sozlamagan. Keyinroq urinib ko'ring.")
        return

    pay_id = run(
        "INSERT INTO payments(user_id, chat_id, status, days, price, created) VALUES(?,?, 'pending', ?,?,?)",
        (m.from_user.id, chat_id, t[0], t[1], int(time.time())),
    ).lastrowid
    run("UPDATE users SET waiting_chat=0, waiting_tariff=0 WHERE user_id=?", (m.from_user.id,))

    u = m.from_user
    caption = (
        f"🧾 <b>Yangi to'lov #{pay_id}</b>\n"
        f"📢 Guruh: {esc(g['title'])}\n\n"
        f"👤 {esc(u.full_name)}\n"
        f"🔗 {'@' + esc(u.username) if u.username else 'username yoq'}\n"
        f"🆔 <code>{u.id}</code>\n"
        f"💰 {tariff_label(*t)}"
    )
    markup = kb([[
        {"text": "✅ Tasdiqlash", "callback_data": f"ok:{pay_id}"},
        {"text": "❌ Rad etish", "callback_data": f"no:{pay_id}"},
    ]])
    try:
        await m.copy_to(g["owner_id"], caption=caption, reply_markup=markup)
    except Exception as e:
        logging.warning("Guruh egasiga yuborilmadi %s: %s", g["owner_id"], e)
        await m.answer("⚠️ Guruh admini botga hali /start bosmagan. Unga xabar bering.")
        return
    await m.answer("⏳ Chekingiz guruh adminiga yuborildi. Tasdiqlangach xabar beramiz.")


@dp.callback_query(F.data.startswith(("ok:", "no:")))
async def cb_decide(c: CallbackQuery):
    action, pay_id = c.data.split(":")
    p = q1("SELECT user_id, chat_id, status, days FROM payments WHERE id=?", (int(pay_id),))
    if not p:
        await c.answer("To'lov topilmadi", show_alert=True)
        return
    user_id, chat_id, status, days = p
    g = get_group(chat_id)
    if not g or (c.from_user.id != g["owner_id"] and c.from_user.id not in SUPER_ADMIN_IDS):
        await c.answer("Bu guruh sizniki emas", show_alert=True)
        return
    if status != "pending":
        await c.answer("Bu to'lov allaqachon ko'rib chiqilgan", show_alert=True)
        await c.message.edit_reply_markup(reply_markup=None)
        return

    if action == "ok":
        until = add_days(user_id, chat_id, days)
        run("UPDATE payments SET status='approved' WHERE id=?", (int(pay_id),))
        result = f"\n\n✅ <b>TASDIQLANDI</b>\nMuddat: {fmt_date(until)} gacha"
        msg = (f"🎉 To'lovingiz tasdiqlandi!\n\n"
               f"Endi <b>{esc(g['title'])}</b> guruhiga reklama (link) tashlashingiz mumkin.\n"
               f"Obuna tugashi: <b>{fmt_date(until)}</b>\n\n"
               f"Reklamani o'zingiz guruhga yozishingiz yoki pastdagi tugma orqali bot orqali joylashingiz mumkin.")
        markup = kb([[{"text": "📝 Reklama joylash", "callback_data": f"ad:{chat_id}"}]])
    else:
        run("UPDATE payments SET status='rejected' WHERE id=?", (int(pay_id),))
        result = "\n\n❌ <b>RAD ETILDI</b>"
        msg = "❌ To'lovingiz tasdiqlanmadi.\nSavol bo'lsa guruh admini bilan bog'laning."
        markup = None
    try:
        await bot.send_message(user_id, msg, reply_markup=markup)
    except Exception:
        pass
    try:
        await c.message.edit_caption(caption=(c.message.html_text or "") + result, reply_markup=None)
    except Exception:
        try:
            await c.message.edit_reply_markup(reply_markup=None)
        except Exception:
            pass
    await c.answer("Bajarildi")


# ---------------------------------------------------------------- admin panel
def my_groups(user_id: int):
    return qall("SELECT chat_id, title FROM groups WHERE owner_id=? ORDER BY added", (user_id,))


async def send_panel(target: Message, user_id: int):
    groups = my_groups(user_id)
    if not groups:
        await target.answer(
            "Sizda hali guruh yo'q.\n\n"
            "1) Botni guruhingizga qo'shing va admin qiling.\n"
            "2) Bot guruhga qo'shilganda u avtomatik bu yerda chiqadi.\n\n"
            "Agar bot oldinroq qo'shilgan bo'lsa, guruhda <code>/setup</code> deb yozing.",
            reply_markup=kb([[{"text": "➕ Botni guruhga qo'shish",
                               "url": f"https://t.me/{BOT_USERNAME}?startgroup=true"}]]),
        )
        return
    rows = [[{"text": f"📢 {t}", "callback_data": f"g:{cid}"}] for cid, t in groups]
    await target.answer("⚙️ <b>Admin panel</b>\nGuruhni tanlang:", reply_markup=kb(rows))


@dp.message(Command("panel"), F.chat.type == ChatType.PRIVATE)
async def cmd_panel(m: Message):
    save_user(m.from_user)
    pending_input.pop(m.from_user.id, None)
    ad_waiting.pop(m.from_user.id, None)
    await send_panel(m, m.from_user.id)


@dp.callback_query(F.data == "panel")
async def cb_panel(c: CallbackQuery):
    pending_input.pop(c.from_user.id, None)
    await send_panel(c.message, c.from_user.id)
    await c.answer()


def group_text_kb(g):
    now = int(time.time())
    active = q1("SELECT COUNT(*) FROM subs WHERE chat_id=? AND paid_until>?", (g["chat_id"], now))[0]
    pending = q1("SELECT COUNT(*) FROM payments WHERE chat_id=? AND status='pending'", (g["chat_id"],))[0]
    approved = q1("SELECT COUNT(*) FROM payments WHERE chat_id=? AND status='approved'", (g["chat_id"],))[0]
    ads_posted = q1("SELECT COUNT(*) FROM ads WHERE chat_id=? AND status='posted'", (g["chat_id"],))[0]
    warn = ""
    if not g["bot_is_admin"]:
        warn += "\n⚠️ Bot guruhda admin emas! Uni admin qiling (xabar o'chirish huquqi bilan).\n"
    if not group_ready(g):
        warn += "\n⚠️ Karta yoki tarif kiritilmagan — hozircha linklar o'chirilmaydi.\n"
    tariffs = get_tariffs(g["chat_id"])
    ttext = "\n".join(f"   • {tariff_label(d, p)}" for _, d, p in tariffs) or "   —"
    text = (
        f"📢 <b>{esc(g['title'])}</b>\n{warn}\n"
        f"💳 Karta: <code>{esc(g['card_number']) or '—'}</code>\n"
        f"👤 Egasi: {esc(g['card_owner']) or '—'}\n"
        f"📋 Tariflar:\n{ttext}\n"
        f"🔘 Holat: {'✅ Yoqilgan' if g['enabled'] else '⛔️ O`chirilgan'}\n"
        f"📝 Bot orqali reklama: {'avval men tekshiraman' if g['ad_moderation'] else 'darhol joylanadi'}\n\n"
        f"📊 Faol obunachilar: {active}\n"
        f"⏳ Kutilayotgan cheklar: {pending}\n"
        f"💵 Tasdiqlangan to'lovlar: {approved}\n"
        f"📝 Joylangan reklamalar: {ads_posted}"
    )
    cid = g["chat_id"]
    markup = kb([
        [{"text": "💳 Karta raqami", "callback_data": f"set:{cid}:card_number"},
         {"text": "👤 Karta egasi", "callback_data": f"set:{cid}:card_owner"}],
        [{"text": "➕ Tarif qo'shish", "callback_data": f"set:{cid}:tariff"}],
        *[[{"text": f"🗑 {tariff_label(d, p)}", "callback_data": f"deltar:{tid}"}] for tid, d, p in tariffs],
        [{"text": "👥 Obunachilar", "callback_data": f"subs:{cid}"},
         {"text": "➕ Qo'lda qo'shish", "callback_data": f"set:{cid}:manual"}],
        [{"text": "📝 Reklamani tekshirish: " + ("✅" if g["ad_moderation"] else "❌"),
          "callback_data": f"mod:{cid}"}],
        [{"text": "⛔️ O'chirish" if g["enabled"] else "✅ Yoqish", "callback_data": f"tog:{cid}"}],
        [{"text": "⬅️ Orqaga", "callback_data": "panel"}],
    ])
    return text, markup


def owned_group(c: CallbackQuery, chat_id: int):
    g = get_group(chat_id)
    if g and (g["owner_id"] == c.from_user.id or c.from_user.id in SUPER_ADMIN_IDS):
        return g
    return None


@dp.callback_query(F.data.startswith("g:"))
async def cb_group(c: CallbackQuery):
    g = owned_group(c, int(c.data.split(":")[1]))
    if not g:
        await c.answer("Ruxsat yo'q", show_alert=True)
        return
    pending_input.pop(c.from_user.id, None)
    text, markup = group_text_kb(g)
    await c.message.answer(text, reply_markup=markup)
    await c.answer()


@dp.callback_query(F.data.startswith("tog:"))
async def cb_toggle(c: CallbackQuery):
    g = owned_group(c, int(c.data.split(":")[1]))
    if not g:
        await c.answer("Ruxsat yo'q", show_alert=True)
        return
    run("UPDATE groups SET enabled=? WHERE chat_id=?", (0 if g["enabled"] else 1, g["chat_id"]))
    text, markup = group_text_kb(get_group(g["chat_id"]))
    await c.message.edit_text(text, reply_markup=markup)
    await c.answer("Saqlandi")


@dp.callback_query(F.data.startswith("mod:"))
async def cb_mod(c: CallbackQuery):
    g = owned_group(c, int(c.data.split(":")[1]))
    if not g:
        await c.answer("Ruxsat yo'q", show_alert=True)
        return
    run("UPDATE groups SET ad_moderation=? WHERE chat_id=?", (0 if g["ad_moderation"] else 1, g["chat_id"]))
    text, markup = group_text_kb(get_group(g["chat_id"]))
    await c.message.edit_text(text, reply_markup=markup)
    await c.answer("Saqlandi")


@dp.callback_query(F.data.startswith("deltar:"))
async def cb_deltar(c: CallbackQuery):
    tid = int(c.data.split(":")[1])
    r = q1("SELECT chat_id FROM tariffs WHERE id=?", (tid,))
    g = owned_group(c, r[0]) if r else None
    if not g:
        await c.answer("Ruxsat yo'q", show_alert=True)
        return
    run("DELETE FROM tariffs WHERE id=?", (tid,))
    text, markup = group_text_kb(get_group(g["chat_id"]))
    await c.message.edit_text(text, reply_markup=markup)
    await c.answer("Tarif o'chirildi")


@dp.callback_query(F.data.startswith("subs:"))
async def cb_subs(c: CallbackQuery):
    g = owned_group(c, int(c.data.split(":")[1]))
    if not g:
        await c.answer("Ruxsat yo'q", show_alert=True)
        return
    rows = qall(
        "SELECT s.user_id, u.name, u.username, s.paid_until FROM subs s LEFT JOIN users u ON u.user_id=s.user_id "
        "WHERE s.chat_id=? AND s.paid_until>? ORDER BY s.paid_until LIMIT 50",
        (g["chat_id"], int(time.time())),
    )
    if not rows:
        await c.message.answer("Faol obunachilar yo'q.")
    else:
        lines = [
            f"• {esc(n) or uid} {('@' + esc(un)) if un else ''} — <code>{uid}</code> — {fmt_date(t)}"
            for uid, n, un, t in rows
        ]
        await c.message.answer(
            "👥 <b>Faol obunachilar</b> (oxirgi 50):\n\n" + "\n".join(lines)
            + "\n\nObunani bekor qilish: <code>/remove USER_ID</code>"
        )
    await c.answer()


@dp.callback_query(F.data.startswith("set:"))
async def cb_set(c: CallbackQuery):
    _, cid, field = c.data.split(":")
    g = owned_group(c, int(cid))
    if not g or field not in FIELDS:
        await c.answer("Ruxsat yo'q", show_alert=True)
        return
    ad_waiting.pop(c.from_user.id, None)
    pending_input[c.from_user.id] = (g["chat_id"], field)
    await c.message.answer(FIELDS[field] + "\n\nBekor qilish: /panel")
    await c.answer()


@dp.message(Command("remove"), F.chat.type == ChatType.PRIVATE)
async def cmd_remove(m: Message, command: CommandObject):
    if not command.args or not command.args.strip().isdigit():
        await m.answer("Ishlatish: <code>/remove USER_ID</code>")
        return
    uid = int(command.args.strip())
    ids = [cid for cid, _ in my_groups(m.from_user.id)]
    if not ids:
        await m.answer("Sizda guruh yo'q.")
        return
    for cid in ids:
        run("UPDATE subs SET paid_until=0 WHERE user_id=? AND chat_id=?", (uid, cid))
    await m.answer(f"🚫 <code>{uid}</code> ning obunasi guruhlaringizda bekor qilindi.")


@dp.message(Command("id"))
async def cmd_id(m: Message):
    await m.answer(f"Sizning ID: <code>{m.from_user.id}</code>\nChat ID: <code>{m.chat.id}</code>")


@dp.message(Command("stat"), F.from_user.id.in_(SUPER_ADMIN_IDS))
async def cmd_stat(m: Message):
    now = int(time.time())
    await m.answer(
        "📊 <b>Umumiy statistika</b>\n\n"
        f"🏘 Guruhlar: {q1('SELECT COUNT(*) FROM groups')[0]}\n"
        f"👥 Foydalanuvchilar: {q1('SELECT COUNT(*) FROM users')[0]}\n"
        f"✅ Faol obunalar: {q1('SELECT COUNT(*) FROM subs WHERE paid_until>?', (now,))[0]}\n"
        f"💵 Tasdiqlangan to'lovlar: {q1("SELECT COUNT(*) FROM payments WHERE status='approved'")[0]}"
    )


# ---------------------------------------------------------------- lichkadagi matnlar
@dp.message(F.chat.type == ChatType.PRIVATE, F.text, ~F.text.startswith("/"))
async def private_text(m: Message):
    save_user(m.from_user)
    st = pending_input.get(m.from_user.id)
    if not st:
        r = q1("SELECT waiting_chat FROM users WHERE user_id=?", (m.from_user.id,))
        if r and r[0]:
            await m.answer("📸 Iltimos, to'lov chekini <b>rasm</b> ko'rinishida yuboring.")
        else:
            await m.answer("Quyidagi tugmalardan foydalaning:", reply_markup=start_menu())
        return

    chat_id, field = st
    g = get_group(chat_id)
    if not g or g["owner_id"] != m.from_user.id and m.from_user.id not in SUPER_ADMIN_IDS:
        pending_input.pop(m.from_user.id, None)
        return
    val = m.text.strip()

    if field == "tariff":
        parts = val.replace("'", "").split(maxsplit=1)
        price_digits = re.sub(r"\D", "", parts[1]) if len(parts) == 2 else ""
        if len(parts) != 2 or not parts[0].isdigit() or not price_digits or not 1 <= int(parts[0]) <= 3650:
            await m.answer("❗️ Format: <code>KUN NARX</code>, masalan: <code>30 80000</code>")
            return
        run("INSERT INTO tariffs(chat_id, days, price) VALUES(?,?,?)", (chat_id, int(parts[0]), int(price_digits)))
    elif field == "manual":
        parts = val.split()
        if len(parts) < 2 or not parts[0].isdigit() or not parts[1].isdigit():
            await m.answer("❗️ Format: <code>USER_ID KUN</code>, masalan: <code>123456789 30</code>")
            return
        days = int(parts[1])
        until = add_days(int(parts[0]), chat_id, days)
        await m.answer(f"✅ <code>{parts[0]}</code> ga {days} kun berildi ({fmt_date(until)} gacha).")
    elif field == "card_number":
        digits = re.sub(r"\D", "", val)
        if not 16 <= len(digits) <= 19:
            await m.answer("❗️ Karta raqami 16 ta raqamdan iborat bo'lishi kerak.")
            return
        run("UPDATE groups SET card_number=? WHERE chat_id=?",
            (" ".join(digits[i:i + 4] for i in range(0, len(digits), 4)), chat_id))
    else:  # card_owner
        run("UPDATE groups SET card_owner=? WHERE chat_id=?", (val[:100], chat_id))

    pending_input.pop(m.from_user.id, None)
    text, markup = group_text_kb(get_group(chat_id))
    await m.answer("✅ Saqlandi\n\n" + text, reply_markup=markup)


# ---------------------------------------------------------------- bot guruhga qo'shilganda
@dp.my_chat_member(F.chat.type.in_({ChatType.GROUP, ChatType.SUPERGROUP}))
async def on_my_member(e: ChatMemberUpdated):
    status = e.new_chat_member.status
    if status in ("left", "kicked"):
        run("UPDATE groups SET bot_is_admin=0 WHERE chat_id=?", (e.chat.id,))
        return
    is_admin = status == "administrator"
    was_new = not q1("SELECT 1 FROM groups WHERE chat_id=?", (e.chat.id,))
    upsert_group(e.chat.id, e.chat.title, owner_id=e.from_user.id, bot_is_admin=is_admin)
    g = get_group(e.chat.id)
    if was_new:
        try:
            await bot.send_message(
                e.chat.id,
                "👋 Salom! Men reklama nazoratchi botman.\n"
                + ("" if is_admin else "\n⚠️ Meni <b>admin</b> qiling (xabar o'chirish huquqi bilan).\n")
                + "\nGuruh egasi pastdagi tugmani bosib, o'z kartasi va tariflarini kiritsin.",
                reply_markup=kb([[{"text": "⚙️ Guruhni sozlash", "url": f"https://t.me/{BOT_USERNAME}?start=panel"}]]),
            )
        except Exception:
            pass
    try:
        text, markup = group_text_kb(g)
        await bot.send_message(g["owner_id"], "🔔 Bot guruhingizga qo'shildi/yangilandi.\n\n" + text, reply_markup=markup)
    except Exception:
        pass  # egasi botga hali /start bosmagan


@dp.message(Command("setup"), F.chat.type.in_({ChatType.GROUP, ChatType.SUPERGROUP}))
async def cmd_setup(m: Message):
    """Guruh adminlari guruhni o'ziga biriktirishi uchun (bot oldin qo'shilgan bo'lsa)."""
    if not m.from_user:
        return
    try:
        me_member = await bot.get_chat_member(m.chat.id, (await bot.get_me()).id)
        member = await bot.get_chat_member(m.chat.id, m.from_user.id)
    except Exception:
        return
    if member.status not in ("creator", "administrator"):
        return
    upsert_group(m.chat.id, m.chat.title, bot_is_admin=me_member.status == "administrator")
    g = get_group(m.chat.id)
    owner_ok = False
    if g["owner_id"] and g["owner_id"] != m.from_user.id:
        try:
            old = await bot.get_chat_member(m.chat.id, g["owner_id"])
            owner_ok = old.status in ("creator", "administrator")
        except Exception:
            pass
    if owner_ok and member.status != "creator":
        await m.reply("Bu guruh boshqa admin nomiga biriktirilgan. Faqat guruh egasi (creator) o'zgartira oladi.")
        return
    run("UPDATE groups SET owner_id=? WHERE chat_id=?", (m.from_user.id, m.chat.id))
    await m.reply(f"✅ Guruh sizga biriktirildi. Sozlash uchun @{BOT_USERNAME} ga kirib /panel bosing.")


# ---------------------------------------------------------------- guruh nazorati
LINK_RE = re.compile(
    r"(https?://|www\.|t\.me/|telegram\.me/|tg://|\b[\w-]+\.(com|uz|ru|net|org|me|io|link|shop|site)\b)",
    re.IGNORECASE,
)


def has_link(m: Message) -> bool:
    for e in (m.entities or []) + (m.caption_entities or []):
        if e.type in ("url", "text_link", "mention"):
            return True
    if LINK_RE.search((m.text or "") + " " + (m.caption or "")):
        return True
    if m.reply_markup and getattr(m.reply_markup, "inline_keyboard", None):
        return True
    if m.forward_origin is not None and m.forward_origin.type == "channel":
        return True
    return False


_admin_cache: dict[tuple[int, int], tuple[bool, float]] = {}


async def is_group_admin(chat_id: int, user_id: int) -> bool:
    key = (chat_id, user_id)
    hit = _admin_cache.get(key)
    if hit and time.time() - hit[1] < 600:
        return hit[0]
    try:
        member = await bot.get_chat_member(chat_id, user_id)
        res = member.status in ("creator", "administrator")
    except Exception:
        res = False
    _admin_cache[key] = (res, time.time())
    return res


async def delete_later(chat_id: int, message_id: int, delay: int):
    await asyncio.sleep(delay)
    try:
        await bot.delete_message(chat_id, message_id)
    except Exception:
        pass


@dp.message(F.chat.type.in_({ChatType.GROUP, ChatType.SUPERGROUP}))
async def group_guard(m: Message):
    g = get_group(m.chat.id)
    if not g:
        upsert_group(m.chat.id, m.chat.title)
        return
    if not group_ready(g):
        return  # guruh hali sozlanmagan yoki o'chirilgan

    if m.sender_chat is not None:
        if m.is_automatic_forward or m.sender_chat.id == m.chat.id:
            return
        if has_link(m):
            try:
                await m.delete()
            except Exception:
                pass
        return
    if not m.from_user or m.from_user.is_bot or not has_link(m):
        return
    uid = m.from_user.id
    if paid_until(uid, m.chat.id) > time.time() or await is_group_admin(m.chat.id, uid):
        return

    try:
        await m.delete()
    except Exception as e:
        logging.warning("O'chirib bo'lmadi (bot adminmi?) %s: %s", m.chat.id, e)
        run("UPDATE groups SET bot_is_admin=0 WHERE chat_id=?", (m.chat.id,))
        return

    warn = await m.answer(
        f"⚠️ <a href=\"tg://user?id={uid}\">{esc(m.from_user.full_name)}</a>, "
        f"bu guruhga link/reklama tashlash faqat <b>to'lovdan keyin</b> mumkin.\n\n"
        + "".join(f"📅 {tariff_label(d, p)}\n" for _, d, p in get_tariffs(m.chat.id))
        + "Pastdagi tugmani bosing 👇",
        reply_markup=kb([[{"text": "💳 Reklama huquqini olish",
                           "url": f"https://t.me/{BOT_USERNAME}?start={enc_chat(m.chat.id)}"}]]),
    )
    asyncio.create_task(delete_later(m.chat.id, warn.message_id, WARN_DELETE_SECONDS))


# ---------------------------------------------------------------- eslatma
async def expiry_reminder():
    """Obuna tugashiga 1 kun qolganda eslatadi."""
    while True:
        now = int(time.time())
        rows = qall(
            "SELECT s.user_id, s.chat_id, s.paid_until, g.title FROM subs s JOIN groups g ON g.chat_id=s.chat_id "
            "WHERE s.reminded=0 AND s.paid_until BETWEEN ? AND ?",
            (now, now + 86400),
        )
        for uid, cid, until, title in rows:
            run("UPDATE subs SET reminded=1 WHERE user_id=? AND chat_id=?", (uid, cid))
            try:
                await bot.send_message(
                    uid,
                    f"⏰ <b>{esc(title)}</b> guruhidagi obunangiz {fmt_date(until)} da tugaydi.\n"
                    f"Uzaytirish uchun to'lov qiling.",
                    reply_markup=kb([[{"text": "💳 Uzaytirish", "callback_data": f"buy:{cid}"}]]),
                )
            except Exception:
                pass
        await asyncio.sleep(3600)


# ---------------------------------------------------------------- zaxira (backup)
BACKUP_PREFIX = "bot_backup"
_last_backup_msg = 0


async def restore_backup():
    """Disk bo'sh bo'lsa (Render qayta ishga tushganda), bazani Telegramdagi oxirgi zaxiradan tiklaydi."""
    if os.path.exists(DB_PATH) and os.path.getsize(DB_PATH) > 0:
        return
    if not BACKUP_CHAT_ID:
        logging.warning("BACKUP_CHAT_ID yo'q — baza yangidan boshlanadi.")
        return
    try:
        chat = await bot.get_chat(BACKUP_CHAT_ID)
        pm = chat.pinned_message
        if pm and pm.document and (pm.document.file_name or "").startswith(BACKUP_PREFIX):
            await bot.download(pm.document, destination=DB_PATH)
            logging.info("Baza zaxiradan tiklandi (%s).", pm.document.file_name)
        else:
            logging.info("Zaxira topilmadi — baza yangidan boshlanadi.")
    except Exception as e:
        logging.warning("Zaxirani tiklab bo'lmadi: %s", e)


async def make_backup():
    """Bazani BACKUP_CHAT_ID ga fayl qilib yuboradi va pin qiladi."""
    global _db_dirty, _last_backup_msg
    if not BACKUP_CHAT_ID:
        return
    _db_dirty = False
    with tempfile.TemporaryDirectory() as d:
        tmp = os.path.join(d, "b.db")
        dst = sqlite3.connect(tmp)
        db.backup(dst)
        dst.close()
        data = open(tmp, "rb").read()
    name = f"{BACKUP_PREFIX}_{datetime.now().strftime('%Y%m%d_%H%M%S')}.db"
    try:
        msg = await bot.send_document(
            BACKUP_CHAT_ID, BufferedInputFile(data, filename=name),
            caption="🗄 Bot bazasi zaxirasi. O'chirmang va pindan olmang.",
            disable_notification=True,
        )
        await bot.pin_chat_message(BACKUP_CHAT_ID, msg.message_id, disable_notification=True)
        if _last_backup_msg:
            try:
                await bot.delete_message(BACKUP_CHAT_ID, _last_backup_msg)
            except Exception:
                pass
        _last_backup_msg = msg.message_id
    except Exception as e:
        _db_dirty = True
        logging.warning("Zaxira yuborilmadi (super admin botga /start bosganmi?): %s", e)


async def backup_loop():
    """O'zgarish bo'lsa har 2 daqiqada zaxira oladi."""
    while True:
        await asyncio.sleep(120)
        if _db_dirty:
            await make_backup()


# ---------------------------------------------------------------- veb-server (Render uchun)
async def start_web():
    """Render bepul Web Service port ochishni talab qiladi. Bu oddiy "ok" sahifa."""
    if not PORT:
        return
    async def home(_):
        return web.Response(text="Bot ishlayapti ✅")

    async def health(_):
        return web.Response(text="ok")

    app = web.Application()
    app.router.add_get("/", home)
    app.router.add_get("/health", health)
    runner = web.AppRunner(app)
    await runner.setup()
    await web.TCPSite(runner, "0.0.0.0", PORT).start()
    logging.info("Veb-server %s portda ishga tushdi", PORT)


async def keep_alive():
    """Render bepul tarifda 15 daqiqa so'rov bo'lmasa uxlaydi. Shuning uchun har 10 daqiqada o'zimizni chaqiramiz."""
    if not SELF_URL:
        return
    url = SELF_URL.rstrip("/") + "/health"
    async with ClientSession(timeout=ClientTimeout(total=30)) as s:
        while True:
            await asyncio.sleep(600)
            try:
                async with s.get(url) as r:
                    logging.info("Keep-alive ping: %s", r.status)
            except Exception as e:
                logging.warning("Keep-alive ping xato: %s", e)


async def main():
    global BOT_USERNAME
    if not BOT_TOKEN:
        raise SystemExit("BOT_TOKEN yozilmagan! (.env faylida yoki Render > Environment da)")
    await start_web()  # Render port tekshiruvidan o'tishi uchun eng birinchi
    await restore_backup()
    init_db()
    me = await bot.get_me()
    BOT_USERNAME = me.username
    logging.info("Bot ishga tushdi: @%s", BOT_USERNAME)
    asyncio.create_task(expiry_reminder())
    asyncio.create_task(backup_loop())
    asyncio.create_task(keep_alive())
    try:
        await dp.start_polling(bot, allowed_updates=dp.resolve_used_update_types(), close_bot_session=False)
    finally:
        if _db_dirty:
            await make_backup()  # o'chishdan oldin oxirgi zaxira
        await bot.session.close()


if __name__ == "__main__":
    asyncio.run(main())
