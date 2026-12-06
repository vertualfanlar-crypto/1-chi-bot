"""
To'lov chekini tekshirish va obuna muddatini tanlash uchun Telegram bot.

- Oddiy foydalanuvchi /start bosganda obuna muddatlari (tariflar) va "Admin orqali" chiqadi.
- Tarif tanlanganda karta raqami, karta egasi, "Kartani nusxalash", "To'lov qildim" va
  "Bekor qilish" tugmalari ko'rsatiladi.
- Foydalanuvchi chek (rasm yoki PDF) yuborganda adminga tasdiqlash/bekor qilish uchun boradi.
- Admin /start bosganda avtomatik boshqaruv paneli ochiladi (foydalanuvchilar, cheklar,
  karta raqami/egasi va tariflarni sozlash).
"""
import asyncio
import html
import logging
import os
import re
import sqlite3
import time
from datetime import datetime

from aiogram import Bot, Dispatcher, F
from aiogram.client.default import DefaultBotProperties
from aiogram.enums import ChatType, ParseMode
from aiogram.filters import Command, CommandStart
from aiogram.types import (
    CallbackQuery,
    CopyTextButton,
    InlineKeyboardButton,
    InlineKeyboardMarkup,
    Message,
)
from dotenv import load_dotenv
from aiohttp import web

load_dotenv()

BOT_TOKEN = os.getenv("BOT_TOKEN", "").strip()
_raw_admins = os.getenv("ADMIN_IDS") or os.getenv("SUPER_ADMIN_IDS", "")
ADMIN_IDS = [int(x) for x in _raw_admins.replace(" ", "").split(",") if x.isdigit()]

DB_PATH = os.getenv("DB_PATH") or os.path.join(os.path.dirname(os.path.abspath(__file__)), "chek_bot.db")
PAGE_SIZE = 10
ALLOWED_EXTS = (".pdf", ".jpg", ".jpeg", ".png", ".webp", ".bmp", ".heic")
DEFAULT_TARIFFS = ((7, 15000), (15, 30000), (30, 45000))

logging.basicConfig(level=logging.INFO, format="%(asctime)s %(levelname)s %(message)s")

# ================================================================ baza
db = sqlite3.connect(DB_PATH)
db.executescript(
    """
    CREATE TABLE IF NOT EXISTS users (
        user_id INTEGER PRIMARY KEY,
        name TEXT,
        username TEXT,
        waiting_tariff INTEGER DEFAULT 0,
        waiting_receipt INTEGER DEFAULT 0,
        first_seen INTEGER,
        last_seen INTEGER
    );
    CREATE TABLE IF NOT EXISTS settings (
        key TEXT PRIMARY KEY,
        value TEXT DEFAULT ''
    );
    CREATE TABLE IF NOT EXISTS tariffs (
        id INTEGER PRIMARY KEY AUTOINCREMENT,
        days INTEGER,
        price INTEGER
    );
    CREATE TABLE IF NOT EXISTS checks (
        id INTEGER PRIMARY KEY AUTOINCREMENT,
        user_id INTEGER,
        tariff_id INTEGER DEFAULT 0,
        days INTEGER DEFAULT 0,
        price INTEGER DEFAULT 0,
        status TEXT,            -- pending / approved / rejected
        file_type TEXT,         -- photo / document
        file_name TEXT DEFAULT '',
        created INTEGER,
        decided_at INTEGER DEFAULT 0,
        decided_by INTEGER DEFAULT 0
    );
    """
)
db.commit()


def q1(sql: str, args=()):
    return db.execute(sql, args).fetchone()


def qall(sql: str, args=()):
    return db.execute(sql, args).fetchall()


def run(sql: str, args=()):
    cur = db.execute(sql, args)
    db.commit()
    return cur


def init_defaults() -> None:
    defaults = {
        "card_number": os.getenv("CARD_NUMBER", "8600 0000 0000 0000"),
        "card_owner": os.getenv("CARD_OWNER", "KARTA EGASI"),
        "admin_contact": os.getenv("ADMIN_CONTACT", ""),
    }
    for k, v in defaults.items():
        run("INSERT OR IGNORE INTO settings(key, value) VALUES(?, ?)", (k, v))
    if q1("SELECT COUNT(*) FROM tariffs")[0] == 0:
        for days, price in DEFAULT_TARIFFS:
            run("INSERT INTO tariffs(days, price) VALUES(?, ?)", (days, price))


init_defaults()


def get_setting(key: str, default: str = "") -> str:
    r = q1("SELECT value FROM settings WHERE key=?", (key,))
    return r[0] if r and r[0] is not None else default


def set_setting(key: str, value: str) -> None:
    run(
        "INSERT INTO settings(key, value) VALUES(?, ?) "
        "ON CONFLICT(key) DO UPDATE SET value=excluded.value",
        (key, value),
    )


def get_tariffs():
    return qall("SELECT id, days, price FROM tariffs ORDER BY days, id")


def save_user(u) -> None:
    now = int(time.time())
    run(
        "INSERT INTO users(user_id, name, username, first_seen, last_seen) VALUES(?,?,?,?,?) "
        "ON CONFLICT(user_id) DO UPDATE SET name=excluded.name, username=excluded.username, last_seen=excluded.last_seen",
        (u.id, u.full_name, u.username or "", now, now),
    )


def esc(val) -> str:
    return html.escape(str(val or ""))


def fmt_price(p: int) -> str:
    return f"{p:,}".replace(",", ".") + " so‘m"


def tariff_label(days: int, price: int) -> str:
    return f"{days} kun - {fmt_price(price)}"


def fmt_date(ts: int) -> str:
    return datetime.fromtimestamp(ts).strftime("%d.%m.%Y %H:%M")


def is_admin(user_id: int) -> bool:
    return user_id in ADMIN_IDS


def kb(rows) -> InlineKeyboardMarkup:
    return InlineKeyboardMarkup(inline_keyboard=[[InlineKeyboardButton(**b) for b in row] for row in rows])


def admin_contact_url() -> str | None:
    raw = get_setting("admin_contact").strip()
    if raw:
        if raw.startswith(("http://", "https://", "tg://")):
            return raw
        return f"https://t.me/{raw.lstrip('@')}"
    if ADMIN_IDS:
        return f"tg://user?id={ADMIN_IDS[0]}"
    return None


def is_receipt_document(m: Message) -> bool:
    if not m.document:
        return False
    mime = (m.document.mime_type or "").lower()
    name = (m.document.file_name or "").lower()
    return mime == "application/pdf" or mime.startswith("image/") or name.endswith(ALLOWED_EXTS)


# ================================================================ user menyular
def tariffs_menu_view():
    tariffs = get_tariffs()
    rows = [
        [{"text": tariff_label(d, p), "callback_data": f"pick:{tid}", "style": "primary"}]
        for tid, d, p in tariffs
    ]
    contact = admin_contact_url()
    if contact:
        rows.append([{"text": "Admin orqali", "url": contact, "style": "primary"}])
    text = "Obuna muddatini tanlang:"
    return text, kb(rows)


def payment_card_view(tid: int, days: int, price: int):
    card_num = get_setting("card_number", "8600 0000 0000 0000")
    card_owner = get_setting("card_owner", "KARTA EGASI")
    clean_card = re.sub(r"\s+", "", card_num)
    text = (
        f"Ko‘rsatilgan kartaga <b>{fmt_price(price)}</b> to‘lov qiling!\n\n"
        f"<code>{esc(clean_card)}</code>\n\n"
        f"<b>{esc(card_owner)}</b>\n\n"
        "To‘lov qilganingizdan so‘ng «To‘lov qildim ✅» tugmasini bosing."
    )
    markup = kb([
        [{"text": "Kartani nusxalash 📋", "copy_text": CopyTextButton(text=clean_card), "style": "primary"}],
        [{"text": "To‘lov qildim ✅", "callback_data": f"paid:{tid}", "style": "success"}],
        [{"text": "Bekor qilish 🚫", "callback_data": "cancel_pick", "style": "danger"}],
    ])
    return text, markup


# ================================================================ admin panel
admin_pending_input: dict[int, str] = {}

ADMIN_INPUT_PROMPTS = {
    "card_number": "💳 Yangi karta raqamini yuboring (masalan: <code>5614684900828029</code>):",
    "card_owner": "👤 Karta egasining ism-familiyasini yuboring (masalan: <code>AXMADOV ALISHER</code>):",
    "admin_contact": "🔗 Admin username yoki havolasini yuboring (masalan: <code>@username</code>):",
    "add_tariff": "➕ Yangi tarif yuboring: <code>KUN NARX</code>\nMasalan: <code>30 45000</code>",
}


def pager_kb(section: str, page: int, total: int, extra_rows=None) -> InlineKeyboardMarkup:
    rows = list(extra_rows or [])
    nav = []
    if page > 0:
        nav.append({"text": "⬅️ Oldingi", "callback_data": f"adm:{section}:{page - 1}"})
    if (page + 1) * PAGE_SIZE < total:
        nav.append({"text": "Keyingi ➡️", "callback_data": f"adm:{section}:{page + 1}"})
    if nav:
        rows.append(nav)
    rows.append([{"text": "⬅️ Bosh menyu", "callback_data": "adm:home"}])
    return kb(rows)


def admin_home_view():
    total_users = q1("SELECT COUNT(*) FROM users")[0]
    pending_cnt = q1("SELECT COUNT(*) FROM checks WHERE status='pending'")[0]
    approved_cnt, approved_sum = q1(
        "SELECT COUNT(*), COALESCE(SUM(price), 0) FROM checks WHERE status='approved'"
    )
    rejected_cnt = q1("SELECT COUNT(*) FROM checks WHERE status='rejected'")[0]
    total_checks = pending_cnt + approved_cnt + rejected_cnt
    card_num = get_setting("card_number")
    card_owner = get_setting("card_owner")
    contact = get_setting("admin_contact") or "Standart (Admin ID)"
    tariffs_cnt = q1("SELECT COUNT(*) FROM tariffs")[0]

    text = (
        "👑 <b>Admin boshqaruv paneli</b>\n\n"
        f"👥 Foydalanuvchilar: <b>{total_users}</b>\n"
        f"🧾 Jami cheklar: <b>{total_checks}</b>\n"
        f"⏳ Kutilayotgan cheklar: <b>{pending_cnt}</b>\n"
        f"✅ Tasdiqlangan cheklar: <b>{approved_cnt}</b> ({fmt_price(approved_sum)})\n"
        f"❌ Bekor qilingan cheklar: <b>{rejected_cnt}</b>\n\n"
        f"💳 Karta: <code>{esc(card_num)}</code>\n"
        f"👤 Karta egasi: <b>{esc(card_owner)}</b>\n"
        f"🔗 Admin orqali: <code>{esc(contact)}</code>\n"
        f"📋 Tariflar soni: <b>{tariffs_cnt}</b> ta"
    )
    markup = kb([
        [{"text": f"👥 Foydalanuvchilar ({total_users})", "callback_data": "adm:users:0"}],
        [{"text": f"✅ Tasdiqlanganlar ({approved_cnt})", "callback_data": "adm:approved:0"}],
        [{"text": f"⏳ Kutilayotganlar ({pending_cnt})", "callback_data": "adm:pending:0"}],
        [{"text": f"❌ Bekor qilinganlar ({rejected_cnt})", "callback_data": "adm:rejected:0"}],
        [{"text": "💳 Karta raqami", "callback_data": "adm_set:card_number"},
         {"text": "👤 Karta egasi", "callback_data": "adm_set:card_owner"}],
        [{"text": "📋 Tariflarni boshqarish", "callback_data": "adm:tariffs:0"},
         {"text": "🔗 Admin havolasi", "callback_data": "adm_set:admin_contact"}],
        [{"text": "🔄 Yangilash", "callback_data": "adm:home"}],
    ])
    return text, markup


def admin_users_view(page: int):
    total = q1("SELECT COUNT(*) FROM users")[0]
    rows = qall(
        "SELECT u.user_id, u.name, u.username, u.last_seen, "
        "(SELECT COUNT(*) FROM checks c WHERE c.user_id=u.user_id) AS total_c, "
        "(SELECT COUNT(*) FROM checks c WHERE c.user_id=u.user_id AND c.status='approved') AS ok_c, "
        "(SELECT COUNT(*) FROM checks c WHERE c.user_id=u.user_id AND c.status='rejected') AS no_c "
        "FROM users u ORDER BY u.last_seen DESC LIMIT ? OFFSET ?",
        (PAGE_SIZE, page * PAGE_SIZE),
    )
    if not rows:
        return "👥 Hozircha foydalanuvchilar yo‘q.", pager_kb("users", 0, 0)
    lines = []
    start_idx = page * PAGE_SIZE + 1
    for idx, (uid, name, un, last_seen, total_c, ok_c, no_c) in enumerate(rows, start=start_idx):
        uname = f" (@{esc(un)})" if un else ""
        role = " 👑" if is_admin(uid) else ""
        lines.append(
            f"{idx}. <b>{esc(name)}</b>{uname}{role} — <code>{uid}</code>\n"
            f"    └ Cheklar: {total_c} ta (✅ {ok_c} | ❌ {no_c}) | {fmt_date(last_seen)}"
        )
    total_pages = max(1, (total + PAGE_SIZE - 1) // PAGE_SIZE)
    text = f"👥 <b>Foydalanuvchilar</b> ({total} ta, sahifa {page + 1}/{total_pages}):\n\n" + "\n".join(lines)
    return text, pager_kb("users", page, total)


def admin_checks_view(status: str, title: str, page: int):
    total = q1("SELECT COUNT(*) FROM checks WHERE status=?", (status,))[0]
    rows = qall(
        "SELECT c.id, c.user_id, u.name, u.username, c.days, c.price, c.file_type, c.file_name, c.created "
        "FROM checks c LEFT JOIN users u ON u.user_id=c.user_id "
        "WHERE c.status=? ORDER BY c.id DESC LIMIT ? OFFSET ?",
        (status, PAGE_SIZE, page * PAGE_SIZE),
    )
    if not rows:
        return f"{title}\n\nHozircha ma’lumot yo‘q.", pager_kb(status, 0, 0)
    lines = []
    for cid, uid, name, un, days, price, ftype, fname, created in rows:
        uname = f" (@{esc(un)})" if un else ""
        finfo = esc(fname) if fname else ("Rasm" if ftype == "photo" else "Hujjat")
        tinfo = f" | {tariff_label(days, price)}" if days and price else ""
        lines.append(
            f"• <b>#{cid}</b> {esc(name) or uid}{uname} — <code>{uid}</code>\n"
            f"   📎 {finfo}{tinfo} | 🕒 {fmt_date(created)}"
        )
    total_pages = max(1, (total + PAGE_SIZE - 1) // PAGE_SIZE)
    text = f"{title} ({total} ta, sahifa {page + 1}/{total_pages}):\n\n" + "\n".join(lines)
    return text, pager_kb(status, page, total)


def admin_tariffs_view():
    tariffs = get_tariffs()
    tlines = "\n".join(f"• {tariff_label(d, p)}" for _, d, p in tariffs) or "Tariflar yo‘q."
    text = f"📋 <b>Tariflar</b>\n\n{tlines}"
    rows = [
        [{"text": f"🗑 {tariff_label(d, p)}", "callback_data": f"adm_deltar:{tid}"}]
        for tid, d, p in tariffs
    ]
    rows.append([{"text": "➕ Yangi tarif qo‘shish", "callback_data": "adm_set:add_tariff"}])
    rows.append([{"text": "⬅️ Bosh menyu", "callback_data": "adm:home"}])
    return text, kb(rows)


# ================================================================ bot
bot = Bot(BOT_TOKEN, default=DefaultBotProperties(parse_mode=ParseMode.HTML))
dp = Dispatcher()


@dp.message(CommandStart(), F.chat.type == ChatType.PRIVATE)
async def cmd_start(m: Message):
    save_user(m.from_user)
    if is_admin(m.from_user.id):
        admin_pending_input.pop(m.from_user.id, None)
        text, markup = admin_home_view()
        await m.answer(text, reply_markup=markup)
        return
    run("UPDATE users SET waiting_tariff=0, waiting_receipt=0 WHERE user_id=?", (m.from_user.id,))
    text, markup = tariffs_menu_view()
    await m.answer(text, reply_markup=markup)


@dp.message(Command("id"))
async def cmd_id(m: Message):
    if m.from_user:
        await m.answer(f"Sizning ID: <code>{m.from_user.id}</code>")


@dp.callback_query(F.data.startswith("pick:"))
async def cb_pick_tariff(c: CallbackQuery):
    if is_admin(c.from_user.id):
        await c.answer()
        return
    save_user(c.from_user)
    tid = int(c.data.split(":")[1])
    t = q1("SELECT days, price FROM tariffs WHERE id=?", (tid,))
    if not t:
        await c.answer("Bu tarif topilmadi", show_alert=True)
        return
    run("UPDATE users SET waiting_tariff=?, waiting_receipt=0 WHERE user_id=?", (tid, c.from_user.id))
    text, markup = payment_card_view(tid, t[0], t[1])
    try:
        await c.message.edit_text(text, reply_markup=markup)
    except Exception:
        await c.message.answer(text, reply_markup=markup)
    await c.answer()


@dp.callback_query(F.data == "cancel_pick")
async def cb_cancel_pick(c: CallbackQuery):
    if is_admin(c.from_user.id):
        await c.answer()
        return
    run("UPDATE users SET waiting_tariff=0, waiting_receipt=0 WHERE user_id=?", (c.from_user.id,))
    text, markup = tariffs_menu_view()
    try:
        await c.message.edit_text(text, reply_markup=markup)
    except Exception:
        await c.message.answer(text, reply_markup=markup)
    await c.answer("Bekor qilindi")


@dp.callback_query(F.data.startswith("paid:"))
async def cb_paid(c: CallbackQuery):
    if is_admin(c.from_user.id):
        await c.answer()
        return
    save_user(c.from_user)
    tid = int(c.data.split(":")[1])
    run("UPDATE users SET waiting_tariff=?, waiting_receipt=1 WHERE user_id=?", (tid, c.from_user.id))
    await c.message.answer("To‘lov chekini yuboring:")
    await c.answer()


@dp.callback_query(F.data.startswith("adm:"))
async def cb_admin(c: CallbackQuery):
    if not is_admin(c.from_user.id):
        await c.answer("Ruxsat yo‘q", show_alert=True)
        return
    admin_pending_input.pop(c.from_user.id, None)
    parts = c.data.split(":")
    section = parts[1]
    page = int(parts[2]) if len(parts) > 2 and parts[2].isdigit() else 0
    if section == "home":
        text, markup = admin_home_view()
    elif section == "users":
        text, markup = admin_users_view(page)
    elif section == "approved":
        text, markup = admin_checks_view("approved", "✅ <b>Tasdiqlangan cheklar</b>", page)
    elif section == "pending":
        text, markup = admin_checks_view("pending", "⏳ <b>Kutilayotgan cheklar</b>", page)
    elif section == "rejected":
        text, markup = admin_checks_view("rejected", "❌ <b>Bekor qilingan cheklar</b>", page)
    elif section == "tariffs":
        text, markup = admin_tariffs_view()
    else:
        await c.answer()
        return
    try:
        await c.message.edit_text(text, reply_markup=markup)
    except Exception:
        pass
    await c.answer()


@dp.callback_query(F.data.startswith("adm_set:"))
async def cb_admin_set(c: CallbackQuery):
    if not is_admin(c.from_user.id):
        await c.answer("Ruxsat yo‘q", show_alert=True)
        return
    field = c.data.split(":", 1)[1]
    if field not in ADMIN_INPUT_PROMPTS:
        await c.answer()
        return
    admin_pending_input[c.from_user.id] = field
    await c.message.answer(ADMIN_INPUT_PROMPTS[field] + "\n\nBekor qilish: /start")
    await c.answer()


@dp.callback_query(F.data.startswith("adm_deltar:"))
async def cb_admin_deltar(c: CallbackQuery):
    if not is_admin(c.from_user.id):
        await c.answer("Ruxsat yo‘q", show_alert=True)
        return
    tid = int(c.data.split(":")[1])
    run("DELETE FROM tariffs WHERE id=?", (tid,))
    text, markup = admin_tariffs_view()
    try:
        await c.message.edit_text(text, reply_markup=markup)
    except Exception:
        pass
    await c.answer("Tarif o‘chirildi")


@dp.message(F.chat.type == ChatType.PRIVATE, F.photo | F.document)
async def handle_receipt(m: Message):
    save_user(m.from_user)
    if is_admin(m.from_user.id):
        text, markup = admin_home_view()
        await m.answer(text, reply_markup=markup)
        return

    if m.document and not is_receipt_document(m):
        await m.answer("❗️ Iltimos, chekni <b>rasm</b> (JPG/PNG) yoki <b>PDF</b> formatida yuboring.")
        return

    if not ADMIN_IDS:
        await m.answer("⚠️ Hozircha admin sozlanmagan. Keyinroq urinib ko‘ring.")
        return

    u_row = q1("SELECT waiting_tariff FROM users WHERE user_id=?", (m.from_user.id,))
    tid = u_row[0] if u_row else 0
    t = q1("SELECT days, price FROM tariffs WHERE id=?", (tid,)) if tid else None
    days, price = (t[0], t[1]) if t else (0, 0)

    file_type = "photo" if m.photo else "document"
    file_name = m.document.file_name if (m.document and m.document.file_name) else ""
    now = int(time.time())
    check_id = run(
        "INSERT INTO checks(user_id, tariff_id, days, price, status, file_type, file_name, created) "
        "VALUES(?,?,?,?,?,?,?,?)",
        (m.from_user.id, tid, days, price, "pending", file_type, file_name, now),
    ).lastrowid
    run("UPDATE users SET waiting_tariff=0, waiting_receipt=0 WHERE user_id=?", (m.from_user.id,))

    u = m.from_user
    uname = f"@{esc(u.username)}" if u.username else "username yo‘q"
    tariff_line = f"\n💰 Tarif: <b>{tariff_label(days, price)}</b>" if days and price else ""
    caption = (
        f"🧾 <b>Yangi chek #{check_id}</b>\n\n"
        f"👤 {esc(u.full_name)}\n"
        f"🔗 {uname}\n"
        f"🆔 <code>{u.id}</code>"
        f"{tariff_line}\n"
        f"🕒 {fmt_date(now)}"
    )
    markup = kb([[
        {"text": "✅ Tasdiqlash", "callback_data": f"chk:ok:{check_id}", "style": "success"},
        {"text": "❌ Bekor qilish", "callback_data": f"chk:no:{check_id}", "style": "danger"},
    ]])

    sent_any = False
    for admin_id in ADMIN_IDS:
        try:
            await m.copy_to(admin_id, caption=caption, reply_markup=markup)
            sent_any = True
        except Exception as e:
            logging.warning("Adminga (%s) chek yuborilmadi: %s", admin_id, e)

    if not sent_any:
        await m.answer("⚠️ Chekni adminga yuborib bo‘lmadi. Admin botga /start bosmagan bo‘lishi mumkin.")
        return

    await m.answer("So‘rov adminga yuborildi ✅\n\nAdmin tasdiqlashini kuting ❕")


@dp.callback_query(F.data.startswith("chk:"))
async def cb_check_decision(c: CallbackQuery):
    if not is_admin(c.from_user.id):
        await c.answer("Ruxsat yo‘q", show_alert=True)
        return
    _, action, raw_id = c.data.split(":")
    check_id = int(raw_id)
    row = q1("SELECT user_id, status FROM checks WHERE id=?", (check_id,))
    if not row:
        await c.answer("Chek topilmadi", show_alert=True)
        return
    user_id, status = row
    if status != "pending":
        await c.answer("Bu chek allaqachon ko‘rib chiqilgan", show_alert=True)
        try:
            await c.message.edit_reply_markup(reply_markup=None)
        except Exception:
            pass
        return

    now = int(time.time())
    if action == "ok":
        new_status = "approved"
        admin_badge = f"\n\n✅ <b>TASDIQLANDI</b> ({fmt_date(now)})"
        user_msg = "✅ <b>Chekingiz tasdiqlandi!</b>\n\nYuborgan chekingiz haqiqiy deb tasdiqlandi."
    else:
        new_status = "rejected"
        admin_badge = f"\n\n❌ <b>BEKOR QILINDI</b> ({fmt_date(now)})"
        user_msg = "❌ <b>Bu chek tasdiqlanmadi.</b>\n\nIltimos, qaytadan haqiqiy chek yuboring."

    run(
        "UPDATE checks SET status=?, decided_at=?, decided_by=? WHERE id=?",
        (new_status, now, c.from_user.id, check_id),
    )

    try:
        await bot.send_message(user_id, user_msg)
    except Exception as e:
        logging.warning("Foydalanuvchiga (%s) javob yuborilmadi: %s", user_id, e)

    try:
        await c.message.edit_caption(caption=(c.message.html_text or "") + admin_badge, reply_markup=None)
    except Exception:
        try:
            await c.message.edit_reply_markup(reply_markup=None)
        except Exception:
            pass

    await c.answer("Tasdiqlandi ✅" if action == "ok" else "Bekor qilindi ❌")


@dp.message(F.chat.type == ChatType.PRIVATE)
async def handle_other_private(m: Message):
    if not m.from_user:
        return
    save_user(m.from_user)
    if is_admin(m.from_user.id):
        field = admin_pending_input.get(m.from_user.id)
        if field and m.text:
            val = m.text.strip()
            if field == "card_number":
                digits = re.sub(r"\D", "", val)
                if not 16 <= len(digits) <= 19:
                    await m.answer("❗️ Karta raqami 16 ta raqamdan iborat bo‘lishi kerak.")
                    return
                set_setting("card_number", digits)
            elif field == "card_owner":
                set_setting("card_owner", val[:100])
            elif field == "admin_contact":
                set_setting("admin_contact", val[:100])
            elif field == "add_tariff":
                parts = val.replace("'", "").split(maxsplit=1)
                price_digits = re.sub(r"\D", "", parts[1]) if len(parts) == 2 else ""
                if len(parts) != 2 or not parts[0].isdigit() or not price_digits or not 1 <= int(parts[0]) <= 3650:
                    await m.answer("❗️ Format: <code>KUN NARX</code>, masalan: <code>30 45000</code>")
                    return
                run("INSERT INTO tariffs(days, price) VALUES(?, ?)", (int(parts[0]), int(price_digits)))
                admin_pending_input.pop(m.from_user.id, None)
                text, markup = admin_tariffs_view()
                await m.answer("✅ Tarif qo‘shildi!\n\n" + text, reply_markup=markup)
                return
            admin_pending_input.pop(m.from_user.id, None)
            text, markup = admin_home_view()
            await m.answer("✅ Saqlandi!\n\n" + text, reply_markup=markup)
            return

        text, markup = admin_home_view()
        await m.answer(text, reply_markup=markup)
        return

    u_row = q1("SELECT waiting_tariff, waiting_receipt FROM users WHERE user_id=?", (m.from_user.id,))
    waiting_tariff, waiting_receipt = u_row if u_row else (0, 0)
    if waiting_receipt:
        await m.answer("Iltimos, to‘lov chekini yuboring (<b>rasm</b> yoki <b>PDF</b> ko‘rinishida).")
    elif waiting_tariff:
        await m.answer("To‘lov qilgan bo‘lsangiz «To‘lov qildim ✅» tugmasini bosing yoki chekni yuboring.")
    else:
        text, markup = tariffs_menu_view()
        await m.answer("Iltimos, avval muddatni tanlang yoki chek yuboring:\n\n" + text, reply_markup=markup)


async def health(request):
    return web.Response(text="ok")


async def main():
    if not BOT_TOKEN:
        raise SystemExit("BOT_TOKEN .env faylida yozilmagan!")
    me = await bot.get_me()
    logging.info("Chek tekshiruv boti ishga tushdi: @%s", me.username)
    runner = None
    if os.getenv("PORT"):
        app = web.Application()
        app.router.add_get("/", health)
        app.router.add_get("/health", health)
        runner = web.AppRunner(app)
        await runner.setup()
        await web.TCPSite(runner, "0.0.0.0", int(os.environ["PORT"])).start()
    try:
        await dp.start_polling(bot, allowed_updates=dp.resolve_used_update_types())
    finally:
        if runner:
            await runner.cleanup()
        db.close()


if __name__ == "__main__":
    asyncio.run(main())
