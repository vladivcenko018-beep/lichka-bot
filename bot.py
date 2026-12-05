import asyncio
import os
import sqlite3
import re
from datetime import datetime, timedelta
from typing import List, Tuple, Dict, Optional

import pytz
from aiogram import Bot, Dispatcher, F, types
from aiogram.filters import Command, CommandStart
from aiogram.fsm.context import FSMContext
from aiogram.fsm.state import State, StatesGroup
from aiogram.fsm.storage.memory import MemoryStorage
from aiogram.types import InlineKeyboardMarkup, InlineKeyboardButton

# ============================================================
# КОНФИГ
# ============================================================
BOT_TOKEN = os.environ.get("BOT_TOKEN", "")
GROUP_ID_RAW = os.environ.get("GROUP_ID")
ADMIN_IDS_RAW = os.environ.get("ADMIN_IDS", "")

if not BOT_TOKEN:
    raise ValueError("BOT_TOKEN not set")
if not GROUP_ID_RAW:
    raise ValueError("GROUP_ID not set")
GROUP_ID = int(GROUP_ID_RAW)

ADMIN_IDS = [int(x) for x in ADMIN_IDS_RAW.split(",") if x.strip()]
if not ADMIN_IDS:
    raise ValueError("ADMIN_IDS not set")

DB_PATH = "breaks.db"

BREAK_LIMIT_MIN = 15          # личка за раз
BREAK_DAILY_LIMIT_MIN = 60    # личка в день
SMOKE_DURATION_MIN = 4        # перекур за раз
SMOKE_DAILY_COUNT = 2         # перекуров в день
WARN_BEFORE_MIN = 1           # предупреждение за N минут до конца

KIEV_TZ = pytz.timezone("Europe/Kiev")


def now_kiev() -> datetime:
    return datetime.now(KIEV_TZ).replace(tzinfo=None)


# ============================================================
# БОТ
# ============================================================
bot = Bot(token=BOT_TOKEN)
storage = MemoryStorage()
dp = Dispatcher(storage=storage)

# Кэш id контрольного сообщения на чат (персистится в settings)
# auto_return_tasks: user_id -> asyncio.Task
auto_return_tasks: Dict[int, asyncio.Task] = {}
auto_smoke_tasks: Dict[int, asyncio.Task] = {}


# ============================================================
# БД
# ============================================================
def db_conn() -> sqlite3.Connection:
    return sqlite3.connect(DB_PATH)


def init_db():
    conn = db_conn()
    c = conn.cursor()
    c.execute("""CREATE TABLE IF NOT EXISTS users (
        user_id INTEGER PRIMARY KEY,
        username TEXT,
        full_name TEXT,
        today_minutes INTEGER DEFAULT 0,
        last_break_date TEXT
    )""")
    c.execute("""CREATE TABLE IF NOT EXISTS active_breaks (
        user_id INTEGER PRIMARY KEY,
        start_time TEXT,
        username TEXT,
        full_name TEXT
    )""")
    c.execute("""CREATE TABLE IF NOT EXISTS active_smoke (
        user_id INTEGER PRIMARY KEY,
        start_time TEXT,
        username TEXT,
        full_name TEXT
    )""")
    c.execute("""CREATE TABLE IF NOT EXISTS smoke_breaks (
        user_id INTEGER,
        date TEXT,
        count_used INTEGER DEFAULT 0,
        PRIMARY KEY (user_id, date)
    )""")
    c.execute("""CREATE TABLE IF NOT EXISTS settings (
        key TEXT PRIMARY KEY,
        value TEXT
    )""")
    c.execute("INSERT OR IGNORE INTO settings VALUES ('max_before_12', '3')")
    c.execute("INSERT OR IGNORE INTO settings VALUES ('max_after_12', '2')")
    c.execute("INSERT OR IGNORE INTO settings VALUES ('forbidden_windows', '09:00-10:00,10:45-12:00,17:00-18:00,20:45-22:00')")
    c.execute("INSERT OR IGNORE INTO settings VALUES ('manual_closed', '0')")
    conn.commit()
    conn.close()


init_db()


# ============================================================
# НАСТРОЙКИ
# ============================================================
def get_setting(key: str) -> str:
    conn = db_conn()
    c = conn.cursor()
    c.execute("SELECT value FROM settings WHERE key = ?", (key,))
    row = c.fetchone()
    conn.close()
    return row[0] if row else ""


def set_setting(key: str, value: str):
    conn = db_conn()
    c = conn.cursor()
    c.execute("REPLACE INTO settings VALUES (?, ?)", (key, value))
    conn.commit()
    conn.close()


def get_forbidden_windows() -> List[Tuple[str, str]]:
    raw = get_setting("forbidden_windows")
    windows = []
    for w in raw.split(","):
        w = w.strip()
        if "-" in w:
            parts = w.split("-")
            if len(parts) == 2:
                windows.append((parts[0].strip(), parts[1].strip()))
    return windows


def _time_in_window(now_hm: str, start: str, end: str) -> bool:
    """Поддержка окон, переходящих через полночь (например 23:00-01:00)."""
    if start <= end:
        return start <= now_hm <= end
    # через полночь
    return now_hm >= start or now_hm <= end


def is_forbidden_now() -> bool:
    if get_setting("manual_closed") == "1":
        return True
    now_hm = now_kiev().strftime("%H:%M")
    for start, end in get_forbidden_windows():
        if _time_in_window(now_hm, start, end):
            return True
    return False


def get_max_concurrent() -> int:
    now = now_kiev()
    key = "max_before_12" if now.hour < 12 else "max_after_12"
    try:
        return int(get_setting(key))
    except ValueError:
        return 0


# ============================================================
# ПОЛЬЗОВАТЕЛИ
# ============================================================
def get_user_today_minutes(user_id: int) -> int:
    today = now_kiev().date().isoformat()
    conn = db_conn()
    c = conn.cursor()
    c.execute("SELECT today_minutes, last_break_date FROM users WHERE user_id = ?", (user_id,))
    row = c.fetchone()
    if not row:
        conn.close()
        return 0
    if row[1] != today:
        c.execute("UPDATE users SET today_minutes = 0, last_break_date = ? WHERE user_id = ?", (today, user_id))
        conn.commit()
        conn.close()
        return 0
    conn.close()
    return row[0] or 0


def add_user_minutes(user_id: int, minutes: int):
    today = now_kiev().date().isoformat()
    conn = db_conn()
    c = conn.cursor()
    c.execute("INSERT OR IGNORE INTO users (user_id, today_minutes, last_break_date) VALUES (?, 0, ?)",
              (user_id, today))
    c.execute("UPDATE users SET today_minutes = today_minutes + ? WHERE user_id = ?", (minutes, user_id))
    conn.commit()
    conn.close()


def update_user_info(user_id: int, username: str, full_name: str):
    conn = db_conn()
    c = conn.cursor()
    c.execute("UPDATE users SET username = ?, full_name = ? WHERE user_id = ?", (username, full_name, user_id))
    conn.commit()
    conn.close()


# ============================================================
# АКТИВНЫЕ ПЕРЕРЫВЫ (ЛИЧКА)
# ============================================================
def get_active_breaks() -> List[dict]:
    conn = db_conn()
    c = conn.cursor()
    c.execute("SELECT user_id, start_time, username, full_name FROM active_breaks")
    rows = c.fetchall()
    conn.close()
    return [
        {"user_id": r[0], "start": datetime.fromisoformat(r[1]), "username": r[2], "full_name": r[3]}
        for r in rows
    ]


def start_break(user_id: int, username: str, full_name: str):
    conn = db_conn()
    c = conn.cursor()
    c.execute("INSERT OR IGNORE INTO users (user_id, username, full_name) VALUES (?, ?, ?)",
              (user_id, username, full_name))
    c.execute("REPLACE INTO active_breaks VALUES (?, ?, ?, ?)",
              (user_id, now_kiev().isoformat(), username, full_name))
    conn.commit()
    conn.close()


async def safe_end_break(user_id: int, chat_id: Optional[int] = None) -> int:
    task = auto_return_tasks.pop(user_id, None)
    if task and not task.done():
        task.cancel()
    conn = db_conn()
    c = conn.cursor()
    c.execute("SELECT start_time FROM active_breaks WHERE user_id = ?", (user_id,))
    row = c.fetchone()
    if not row:
        conn.close()
        return 0
    start = datetime.fromisoformat(row[0])
    duration = int((now_kiev() - start).total_seconds() / 60)
    duration = max(0, min(duration, BREAK_LIMIT_MIN))
    c.execute("DELETE FROM active_breaks WHERE user_id = ?", (user_id,))
    conn.commit()
    conn.close()
    add_user_minutes(user_id, duration)
    if chat_id:
        await update_control_message(chat_id)
    return duration


# ============================================================
# ПЕРЕКУР
# ============================================================
def get_active_smoke() -> List[dict]:
    conn = db_conn()
    c = conn.cursor()
    c.execute("SELECT user_id, start_time, username, full_name FROM active_smoke")
    rows = c.fetchall()
    conn.close()
    return [
        {"user_id": r[0], "start": datetime.fromisoformat(r[1]), "username": r[2], "full_name": r[3]}
        for r in rows
    ]


def get_smoke_count_today(user_id: int) -> int:
    today = now_kiev().date().isoformat()
    conn = db_conn()
    c = conn.cursor()
    c.execute("SELECT count_used FROM smoke_breaks WHERE user_id = ? AND date = ?", (user_id, today))
    row = c.fetchone()
    conn.close()
    return row[0] if row else 0


def inc_smoke_count_today(user_id: int):
    today = now_kiev().date().isoformat()
    conn = db_conn()
    c = conn.cursor()
    c.execute("INSERT OR IGNORE INTO smoke_breaks (user_id, date, count_used) VALUES (?, ?, 0)",
              (user_id, today))
    c.execute("UPDATE smoke_breaks SET count_used = count_used + 1 WHERE user_id = ? AND date = ?",
              (user_id, today))
    conn.commit()
    conn.close()


def start_smoke(user_id: int, username: str, full_name: str):
    conn = db_conn()
    c = conn.cursor()
    c.execute("INSERT OR IGNORE INTO users (user_id, username, full_name) VALUES (?, ?, ?)",
              (user_id, username, full_name))
    c.execute("REPLACE INTO active_smoke VALUES (?, ?, ?, ?)",
              (user_id, now_kiev().isoformat(), username, full_name))
    conn.commit()
    conn.close()


async def safe_end_smoke(user_id: int, chat_id: Optional[int] = None) -> int:
    task = auto_smoke_tasks.pop(user_id, None)
    if task and not task.done():
        task.cancel()
    conn = db_conn()
    c = conn.cursor()
    c.execute("SELECT start_time FROM active_smoke WHERE user_id = ?", (user_id,))
    row = c.fetchone()
    if not row:
        conn.close()
        return 0
    start = datetime.fromisoformat(row[0])
    duration = int((now_kiev() - start).total_seconds() / 60)
    duration = max(0, min(duration, SMOKE_DURATION_MIN))
    c.execute("DELETE FROM active_smoke WHERE user_id = ?", (user_id,))
    conn.commit()
    conn.close()
    if duration > 0:
        inc_smoke_count_today(user_id)
    if chat_id:
        await update_control_message(chat_id)
    return duration


# ============================================================
# ОТОБРАЖЕНИЕ
# ============================================================
def get_user_display_name(user_id: int, username: str, full_name: str) -> str:
    if username:
        return f"@{username}"
    if full_name:
        return full_name
    return str(user_id)


def get_status_text() -> str:
    active = get_active_breaks()
    active_smoke = get_active_smoke()
    max_concurrent = get_max_concurrent()
    now = now_kiev()

    conn = db_conn()
    c = conn.cursor()
    c.execute("SELECT SUM(today_minutes) FROM users WHERE last_break_date = ?",
              (now.date().isoformat(),))
    total = c.fetchone()[0] or 0
    conn.close()

    forbidden_now = is_forbidden_now()

    active_list = []
    for a in active:
        display = get_user_display_name(a["user_id"], a["username"], a["full_name"])
        elapsed = int((now - a["start"]).total_seconds() / 60)
        active_list.append(f"• {display} — {elapsed} мин")

    smoke_list = []
    for s in active_smoke:
        display = get_user_display_name(s["user_id"], s["username"], s["full_name"])
        elapsed = int((now - s["start"]).total_seconds() / 60)
        smoke_list.append(f"• {display} — {elapsed} мин")

    text = f"""
<b>🐯 Контроль личного перерыва</b>
<b>👥 Команда онлайн-продаж БАД</b>

<b>📅 Правила:</b>
• Личка: {BREAK_DAILY_LIMIT_MIN} мин/день, по {BREAK_LIMIT_MIN} мин за раз
• Перекур: {SMOKE_DAILY_COUNT} раза/день по {SMOKE_DURATION_MIN} мин
• Одновременно: до 12:00 — {get_setting('max_before_12')}, после 12:00 — {get_setting('max_after_12')}

<b>🚫 Личка закрыта:</b> {get_setting('forbidden_windows').replace(',', ', ') or '—'}

⏰ Сейчас на личке: {len(active)}/{max_concurrent}
🎟 Свободных мест: {max(0, max_concurrent - len(active))}
📊 Команда использовала сегодня: {total} мин

<b>🆔 Активные (личка):</b>
{chr(10).join(active_list) if active_list else "никого"}

<b>🚬 Активные (перекур):</b>
{chr(10).join(smoke_list) if smoke_list else "никого"}

{'🔴 СЕЙЧАС ЛИЧКА ЗАКРЫТА' if forbidden_now else '🟢 Личка открыта'}
    """
    return text.strip()


def get_keyboard():
    return InlineKeyboardMarkup(inline_keyboard=[
        [InlineKeyboardButton(text="🚶 Уйти на личку", callback_data="start_break"),
         InlineKeyboardButton(text="✅ Вернулся", callback_data="end_break")],
        [InlineKeyboardButton(text=f"🚬 Перекур ({SMOKE_DURATION_MIN} мин)", callback_data="start_smoke"),
         InlineKeyboardButton(text="✅ Вернулся с перекура", callback_data="end_smoke")],
    ])


# ============================================================
# КОНТРОЛЬНОЕ СООБЩЕНИЕ
# ============================================================
def _get_control_msg_key(chat_id: int) -> str:
    return f"control_msg_{chat_id}"


async def update_control_message(chat_id: int, force_new: bool = False):
    text = get_status_text()
    markup = get_keyboard()
    last_id_str = get_setting(_get_control_msg_key(chat_id))
    last_id = int(last_id_str) if last_id_str else None

    try:
        if last_id and not force_new:
            await bot.edit_message_text(
                text, chat_id=chat_id, message_id=last_id,
                reply_markup=markup, parse_mode="HTML"
            )
            return
    except Exception as e:
        err = str(e).lower()
        if "message is not modified" in err:
            return
        # иначе — пробуем создать новое

    try:
        msg = await bot.send_message(chat_id, text, reply_markup=markup, parse_mode="HTML")
        set_setting(_get_control_msg_key(chat_id), str(msg.message_id))
    except Exception:
        pass


# ============================================================
# АВТООБНОВЛЕНИЕ
# ============================================================
async def auto_updater():
    while True:
        await asyncio.sleep(60)
        try:
            await update_control_message(GROUP_ID)
        except Exception:
            pass


# ============================================================
# FSM ДЛЯ АДМИНКИ
# ============================================================
class AdminStates(StatesGroup):
    waiting_max_before = State()
    waiting_max_after = State()
    waiting_add_window = State()
    waiting_remove_window = State()


def admin_menu():
    manual_closed = get_setting("manual_closed") == "1"
    return InlineKeyboardMarkup(inline_keyboard=[
        [InlineKeyboardButton(text=f"⚙️ Норма до 12:00 ({get_setting('max_before_12')})",
                              callback_data="adm_max_before")],
        [InlineKeyboardButton(text=f"⚙️ Норма после 12:00 ({get_setting('max_after_12')})",
                              callback_data="adm_max_after")],
        [InlineKeyboardButton(text="🕒 Добавить закрытое окно", callback_data="adm_add_window")],
        [InlineKeyboardButton(text="🗑 Удалить закрытое окно", callback_data="adm_remove_window")],
        [InlineKeyboardButton(text="📋 Список окон", callback_data="adm_list_windows")],
        [InlineKeyboardButton(
            text=("🔓 Открыть личку (снять ручной запрет)" if manual_closed
                  else "🔒 Закрыть личку вручную"),
            callback_data="adm_toggle_manual"
        )],
        [InlineKeyboardButton(text="🔙 Закрыть", callback_data="adm_exit")],
    ])


def is_admin(user_id: int) -> bool:
    return user_id in ADMIN_IDS


# ============================================================
# ХЕНДЛЕРЫ
# ============================================================
@dp.message(CommandStart())
async def cmd_start(message: types.Message):
    # в личке и в группе показываем актуальный статус
    if message.chat.id == GROUP_ID:
        await update_control_message(GROUP_ID)
    else:
        await message.answer(
            "Привет! Я бот контроля личных перерывов.\n"
            "Все действия — в группе команды."
        )


@dp.message(Command("admin"))
async def cmd_admin(message: types.Message, state: FSMContext):
    if not is_admin(message.from_user.id):
        return
    await state.clear()
    await message.answer(
        "<b>🔧 Админ-панель</b>\nВыбери действие:",
        reply_markup=admin_menu(),
        parse_mode="HTML"
    )


@dp.callback_query(F.data == "adm_exit")
async def adm_exit(cb: types.CallbackQuery, state: FSMContext):
    if not is_admin(cb.from_user.id):
        await cb.answer("Нет доступа", show_alert=True)
        return
    await state.clear()
    try:
        await cb.message.delete()
    except Exception:
        pass
    await cb.answer()


@dp.callback_query(F.data == "adm_max_before")
async def adm_max_before(cb: types.CallbackQuery, state: FSMContext):
    if not is_admin(cb.from_user.id):
        return
    await state.set_state(AdminStates.waiting_max_before)
    await cb.message.answer(f"Текущая норма до 12:00: <b>{get_setting('max_before_12')}</b>\n"
                            f"Введи новое целое число:", parse_mode="HTML")
    await cb.answer()


@dp.message(AdminStates.waiting_max_before)
async def set_max_before_state(message: types.Message, state: FSMContext):
    if not is_admin(message.from_user.id):
        return
    try:
        val = int(message.text.strip())
        if val < 0:
            raise ValueError
    except ValueError:
        await message.answer("❌ Нужно целое неотрицательное число. Попробуй ещё раз.")
        return
    set_setting("max_before_12", str(val))
    await state.clear()
    await message.answer(f"✅ Норма до 12:00 = <b>{val}</b>", reply_markup=admin_menu(), parse_mode="HTML")
    await update_control_message(GROUP_ID)


@dp.callback_query(F.data == "adm_max_after")
async def adm_max_after(cb: types.CallbackQuery, state: FSMContext):
    if not is_admin(cb.from_user.id):
        return
    await state.set_state(AdminStates.waiting_max_after)
    await cb.message.answer(f"Текущая норма после 12:00: <b>{get_setting('max_after_12')}</b>\n"
                            f"Введи новое целое число:", parse_mode="HTML")
    await cb.answer()


@dp.message(AdminStates.waiting_max_after)
async def set_max_after_state(message: types.Message, state: FSMContext):
    if not is_admin(message.from_user.id):
        return
    try:
        val = int(message.text.strip())
        if val < 0:
            raise ValueError
    except ValueError:
        await message.answer("❌ Нужно целое неотрицательное число. Попробуй ещё раз.")
        return
    set_setting("max_after_12", str(val))
    await state.clear()
    await message.answer(f"✅ Норма после 12:00 = <b>{val}</b>", reply_markup=admin_menu(), parse_mode="HTML")
    await update_control_message(GROUP_ID)


@dp.callback_query(F.data == "adm_add_window")
async def adm_add_window(cb: types.CallbackQuery, state: FSMContext):
    if not is_admin(cb.from_user.id):
        return
    await state.set_state(AdminStates.waiting_add_window)
    await cb.message.answer("Введи окно в формате <code>HH:MM-HH:MM</code>, например <code>13:00-14:00</code>:",
                            parse_mode="HTML")
    await cb.answer()


@dp.message(AdminStates.waiting_add_window)
async def add_window_state(message: types.Message, state: FSMContext):
    if not is_admin(message.from_user.id):
        return
    window = message.text.strip()
    if not re.fullmatch(r"\d{2}:\d{2}-\d{2}:\d{2}", window):
        await message.answer("❌ Неверный формат. Пример: <code>13:00-14:00</code>", parse_mode="HTML")
        return
    current = get_setting("forbidden_windows")
    parts = [w.strip() for w in current.split(",") if w.strip()]
    if window in parts:
        await message.answer("⚠️ Такое окно уже есть.")
        return
    parts.append(window)
    set_setting("forbidden_windows", ",".join(parts))
    await state.clear()
    await message.answer(f"✅ Добавлено окно: <b>{window}</b>", reply_markup=admin_menu(), parse_mode="HTML")
    await update_control_message(GROUP_ID)


@dp.callback_query(F.data == "adm_remove_window")
async def adm_remove_window(cb: types.CallbackQuery, state: FSMContext):
    if not is_admin(cb.from_user.id):
        return
    windows = get_forbidden_windows()
    if not windows:
        await cb.answer("Список окон пуст", show_alert=True)
        return
    buttons = [[InlineKeyboardButton(text=f"❌ {s}-{e}", callback_data=f"adm_rmw|{s}-{e}")]
               for s, e in windows]
    buttons.append([InlineKeyboardButton(text="🔙 Назад", callback_data="adm_back")])
    await cb.message.answer("Выбери окно для удаления:",
                            reply_markup=InlineKeyboardMarkup(inline_keyboard=buttons))
    await cb.answer()


@dp.callback_query(F.data.startswith("adm_rmw|"))
async def adm_rmw_apply(cb: types.CallbackQuery):
    if not is_admin(cb.from_user.id):
        return
    window = cb.data.split("|", 1)[1]
    current = get_setting("forbidden_windows")
    parts = [w.strip() for w in current.split(",") if w.strip() and w.strip() != window]
    set_setting("forbidden_windows", ",".join(parts))
    await cb.message.edit_text(f"✅ Удалено окно: <b>{window}</b>", parse_mode="HTML")
    await cb.answer()
    await update_control_message(GROUP_ID)


@dp.callback_query(F.data == "adm_list_windows")
async def adm_list_windows(cb: types.CallbackQuery):
    if not is_admin(cb.from_user.id):
        return
    windows = get_forbidden_windows()
    if not windows:
        text = "Список окон пуст."
    else:
        text = "<b>🚫 Закрытые окна:</b>\n" + "\n".join(f"• {s}-{e}" for s, e in windows)
    await cb.message.answer(text, parse_mode="HTML")
    await cb.answer()


@dp.callback_query(F.data == "adm_toggle_manual")
async def adm_toggle_manual(cb: types.CallbackQuery):
    if not is_admin(cb.from_user.id):
        return
    current = get_setting("manual_closed") == "1"
    set_setting("manual_closed", "0" if current else "1")
    await cb.message.edit_text(
        "<b>🔧 Админ-панель</b>\nВыбери действие:",
        reply_markup=admin_menu(),
        parse_mode="HTML"
    )
    await cb.answer("🔓 Личка открыта" if current else "🔒 Личка закрыта")
    await update_control_message(GROUP_ID)


@dp.callback_query(F.data == "adm_back")
async def adm_back(cb: types.CallbackQuery, state: FSMContext):
    if not is_admin(cb.from_user.id):
        return
    await state.clear()
    try:
        await cb.message.delete()
    except Exception:
        pass
    await cb.message.answer("<b>🔧 Админ-панель</b>\nВыбери действие:",
                            reply_markup=admin_menu(), parse_mode="HTML")
    await cb.answer()


# ============================================================
# СТАРТ ЛИЧКИ
# ============================================================
@dp.callback_query(F.data == "start_break")
async def start_break_callback(callback: types.CallbackQuery):
    user = callback.from_user
    update_user_info(user.id, user.username or "", user.full_name or user.first_name)
    chat_id = callback.message.chat.id

    active = get_active_breaks()
    if any(b["user_id"] == user.id for b in active):
        await callback.answer("❌ Ты уже на личке", show_alert=True)
        return

    max_concurrent = get_max_concurrent()
    if len(active) >= max_concurrent:
        await callback.answer(f"❌ Нет свободных мест (макс {max_concurrent})", show_alert=True)
        return

    used = get_user_today_minutes(user.id)
    if used >= BREAK_DAILY_LIMIT_MIN:
        await callback.answer(f"❌ Твой лимит {BREAK_DAILY_LIMIT_MIN} минут на сегодня, использовано {used}",
                              show_alert=True)
        return

    if is_forbidden_now():
        await callback.answer("❌ Сейчас личка закрыта", show_alert=True)
        return

    # нельзя одновременно быть и на личке, и на перекуре
    if any(s["user_id"] == user.id for s in get_active_smoke()):
        await callback.answer("❌ Сначала заверши перекур", show_alert=True)
        return

    start_break(user.id, user.username or "", user.full_name or user.first_name)
    await callback.answer("✅ Ты ушёл на личку! Не забудь вернуться через 15 мин", show_alert=True)
    await update_control_message(chat_id)

    old = auto_return_tasks.get(user.id)
    if old and not old.done():
        old.cancel()

    display = get_user_display_name(user.id, user.username or "", user.full_name or user.first_name)

    async def auto_return():
        try:
            # за WARN_BEFORE_MIN минут до конца — тег в группе
            pre_sleep = (BREAK_LIMIT_MIN - WARN_BEFORE_MIN) * 60
            await asyncio.sleep(pre_sleep)
            if any(b["user_id"] == user.id for b in get_active_breaks()):
                try:
                    await bot.send_message(
                        GROUP_ID,
                        f"⏰ {display}, возвращайся на рабочее место — перерыв подходит к концу "
                        f"(осталась {WARN_BEFORE_MIN} мин).",
                        parse_mode="HTML"
                    )
                except Exception:
                    pass

            await asyncio.sleep(WARN_BEFORE_MIN * 60)
            if any(b["user_id"] == user.id for b in get_active_breaks()):
                await safe_end_break(user.id, GROUP_ID)
                try:
                    await bot.send_message(
                        GROUP_ID,
                        f"⏰ {display} пробыл на личке {BREAK_LIMIT_MIN} минут. "
                        f"Проверить, возможно стоит поставить штраф.",
                        parse_mode="HTML"
                    )
                except Exception:
                    pass
        finally:
            auto_return_tasks.pop(user.id, None)

    auto_return_tasks[user.id] = asyncio.create_task(auto_return())


@dp.callback_query(F.data == "end_break")
async def end_break_callback(callback: types.CallbackQuery):
    user = callback.from_user
    chat_id = callback.message.chat.id
    if not any(b["user_id"] == user.id for b in get_active_breaks()):
        await callback.answer("❌ Ты не на личке", show_alert=True)
        return
    await safe_end_break(user.id, chat_id)
    await callback.answer("✅ Ты вернулся с лички", show_alert=True)


# ============================================================
# ПЕРЕКУР
# ============================================================
@dp.callback_query(F.data == "start_smoke")
async def start_smoke_callback(callback: types.CallbackQuery):
    user = callback.from_user
    update_user_info(user.id, user.username or "", user.full_name or user.first_name)
    chat_id = callback.message.chat.id

    if any(s["user_id"] == user.id for s in get_active_smoke()):
        await callback.answer("❌ Ты уже на перекуре", show_alert=True)
        return

    if any(b["user_id"] == user.id for b in get_active_breaks()):
        await callback.answer("❌ Сначала заверши личку", show_alert=True)
        return

    used = get_smoke_count_today(user.id)
    if used >= SMOKE_DAILY_COUNT:
        await callback.answer(f"❌ У тебя всего {SMOKE_DAILY_COUNT} перекура в день, использовано {used}",
                              show_alert=True)
        return

    start_smoke(user.id, user.username or "", user.full_name or user.first_name)
    await callback.answer(f"✅ Перекур начался ({SMOKE_DURATION_MIN} мин)", show_alert=True)
    await update_control_message(chat_id)

    old = auto_smoke_tasks.get(user.id)
    if old and not old.done():
        old.cancel()

    display = get_user_display_name(user.id, user.username or "", user.full_name or user.first_name)

    async def auto_return_smoke():
        try:
            pre_sleep = max(0, (SMOKE_DURATION_MIN - WARN_BEFORE_MIN) * 60)
            await asyncio.sleep(pre_sleep)
            if any(s["user_id"] == user.id for s in get_active_smoke()):
                try:
                    await bot.send_message(
                        GROUP_ID,
                        f"🚬 {display}, возвращайся на рабочее место — перекур подходит к концу "
                        f"(осталась {WARN_BEFORE_MIN} мин).",
                        parse_mode="HTML"
                    )
                except Exception:
                    pass

            await asyncio.sleep(WARN_BEFORE_MIN * 60)
            if any(s["user_id"] == user.id for s in get_active_smoke()):
                await safe_end_smoke(user.id, GROUP_ID)
                try:
                    await bot.send_message(
                        GROUP_ID,
                        f"🚬 {display} закончил перекур ({SMOKE_DURATION_MIN} мин).",
                        parse_mode="HTML"
                    )
                except Exception:
                    pass
        finally:
            auto_smoke_tasks.pop(user.id, None)

    auto_smoke_tasks[user.id] = asyncio.create_task(auto_return_smoke())


@dp.callback_query(F.data == "end_smoke")
async def end_smoke_callback(callback: types.CallbackQuery):
    user = callback.from_user
    chat_id = callback.message.chat.id
    if not any(s["user_id"] == user.id for s in get_active_smoke()):
        await callback.answer("❌ Ты не на перекуре", show_alert=True)
        return
    await safe_end_smoke(user.id, chat_id)
    await callback.answer("✅ Ты вернулся с перекура", show_alert=True)


# ============================================================
# АДМИН-КОМАНДЫ (совместимость со старыми)
# ============================================================
@dp.message(Command("force_end"))
async def force_end(message: types.Message):
    if not is_admin(message.from_user.id):
        return
    try:
        username = message.text.split()[1].replace("@", "")
    except IndexError:
        await message.answer("❌ Используй: /force_end @username")
        return
    conn = db_conn()
    c = conn.cursor()
    c.execute("SELECT user_id FROM users WHERE username = ?", (username,))
    row = c.fetchone()
    conn.close()
    if not row:
        await message.answer(f"❌ Пользователь @{username} не найден")
        return
    user_id = row[0]
    await safe_end_break(user_id, message.chat.id)
    await safe_end_smoke(user_id, message.chat.id)
    await message.answer(f"✅ Принудительно завершён перерыв для @{username}")


@dp.message(Command("stats"))
async def stats(message: types.Message):
    if not is_admin(message.from_user.id):
        return
    today = now_kiev().date().isoformat()
    conn = db_conn()
    c = conn.cursor()
    c.execute("SELECT username, full_name, today_minutes FROM users "
              "WHERE last_break_date = ? ORDER BY today_minutes DESC", (today,))
    rows = c.fetchall()
    c.execute("SELECT user_id, count_used FROM smoke_breaks WHERE date = ?", (today,))
    smoke_rows = c.fetchall()
    conn.close()

    smoke_map = {uid: cnt for uid, cnt in smoke_rows}

    if not rows and not smoke_map:
        await message.answer("📊 Сегодня никто не уходил на перерыв")
        return
    text = "<b>📊 Статистика за сегодня:</b>\n"
    for username, full_name, minutes in rows:
        display = username or full_name or "Без имени"
        if username:
            display = f"@{username}"
        text += f"• {display} — {minutes}/{BREAK_DAILY_LIMIT_MIN} мин лички\n"
    if smoke_map:
        text += "\n<b>🚬 Перекуры:</b>\n"
        for uid, cnt in smoke_map:
            text += f"• user {uid}: {cnt}/{SMOKE_DAILY_COUNT}\n"
    await message.answer(text, parse_mode="HTML")


@dp.message(Command("reset_user"))
async def reset_user(message: types.Message):
    if not is_admin(message.from_user.id):
        return
    try:
        username = message.text.split()[1].replace("@", "")
    except IndexError:
        await message.answer("❌ Используй: /reset_user @username")
        return
    today = now_kiev().date().isoformat()
    conn = db_conn()
    c = conn.cursor()
    c.execute("SELECT user_id FROM users WHERE username = ?", (username,))
    row = c.fetchone()
    if not row:
        conn.close()
        await message.answer(f"❌ Пользователь @{username} не найден")
        return
    uid = row[0]
    c.execute("UPDATE users SET today_minutes = 0 WHERE user_id = ?", (uid,))
    c.execute("UPDATE smoke_breaks SET count_used = 0 WHERE user_id = ? AND date = ?", (uid, today))
    conn.commit()
    conn.close()
    await message.answer(f"✅ Сброшены минуты и перекуры для @{username}")
    await update_control_message(message.chat.id)


# ============================================================
# НОВЫЕ УЧАСТНИКИ
# ============================================================
@dp.message(F.new_chat_members)
async def on_new_members(message: types.Message):
    if message.chat.id != GROUP_ID:
        return
    # принудительно создаём новое контрольное сообщение,
    # чтобы новый участник его увидел
    await update_control_message(GROUP_ID, force_new=True)


# ============================================================
# УДАЛЕНИЕ СООБЩЕНИЙ В ГРУППЕ ЧЕРЕЗ 2 СЕК
# ВАЖНО: регистрируется последним!
# ============================================================
@dp.message(F.chat.id == GROUP_ID, F.text, ~F.text.startswith("/"), ~F.from_user.is_bot)
async def delete_after_2s(message: types.Message):
    await asyncio.sleep(2)
    try:
        await message.delete()
    except Exception:
        pass


# ============================================================
# ВОССТАНОВЛЕНИЕ ТАЙМЕРОВ ПОСЛЕ ПЕРЕЗАПУСКА
# ============================================================
async def restore_timers():
    now = now_kiev()

    # личка
    for a in get_active_breaks():
        user_id = a["user_id"]
        elapsed = int((now - a["start"]).total_seconds() / 60)
        remaining = BREAK_LIMIT_MIN - elapsed
        display = get_user_display_name(user_id, a["username"], a["full_name"])

        if remaining <= 0:
            await safe_end_break(user_id, GROUP_ID)
            try:
                await bot.send_message(
                    GROUP_ID,
                    f"⏰ {display} пробыл на личке {BREAK_LIMIT_MIN} минут. "
                    f"Проверить, возможно стоит поставить штраф.",
                    parse_mode="HTML"
                )
            except Exception:
                pass
            continue

        async def delayed_end(uid, disp, rem):
            try:
                if rem > WARN_BEFORE_MIN:
                    await asyncio.sleep((rem - WARN_BEFORE_MIN) * 60)
                    if any(b["user_id"] == uid for b in get_active_breaks()):
                        try:
                            await bot.send_message(
                                GROUP_ID,
                                f"⏰ {disp}, возвращайся на рабочее место — перерыв подходит "
                                f"к концу (осталась {WARN_BEFORE_MIN} мин).",
                                parse_mode="HTML"
                            )
                        except Exception:
                            pass
                    await asyncio.sleep(WARN_BEFORE_MIN * 60)
                else:
                    await asyncio.sleep(rem * 60)

                if any(b["user_id"] == uid for b in get_active_breaks()):
                    await safe_end_break(uid, GROUP_ID)
                    try:
                        await bot.send_message(
                            GROUP_ID,
                            f"⏰ {disp} пробыл на личке {BREAK_LIMIT_MIN} минут. "
                            f"Проверить, возможно стоит поставить штраф.",
                            parse_mode="HTML"
                        )
                    except Exception:
                        pass
            finally:
                auto_return_tasks.pop(uid, None)

        auto_return_tasks[user_id] = asyncio.create_task(delayed_end(user_id, display, remaining))

    # перекур
    for s in get_active_smoke():
        user_id = s["user_id"]
        elapsed = int((now - s["start"]).total_seconds() / 60)
        remaining = SMOKE_DURATION_MIN - elapsed
        display = get_user_display_name(user_id, s["username"], s["full_name"])

        if remaining <= 0:
            await safe_end_smoke(user_id, GROUP_ID)
            try:
                await bot.send_message(
                    GROUP_ID,
                    f"🚬 {display} закончил перекур ({SMOKE_DURATION_MIN} мин).",
                    parse_mode="HTML"
                )
            except Exception:
                pass
            continue

        async def delayed_end_smoke(uid, disp, rem):
            try:
                if rem > WARN_BEFORE_MIN:
                    await asyncio.sleep((rem - WARN_BEFORE_MIN) * 60)
                    if any(x["user_id"] == uid for x in get_active_smoke()):
                        try:
                            await bot.send_message(
                                GROUP_ID,
                                f"🚬 {disp}, возвращайся на рабочее место — перекур подходит "
                                f"к концу (осталась {WARN_BEFORE_MIN} мин).",
                                parse_mode="HTML"
                            )
                        except Exception:
                            pass
                    await asyncio.sleep(WARN_BEFORE_MIN * 60)
                else:
                    await asyncio.sleep(rem * 60)

                if any(x["user_id"] == uid for x in get_active_smoke()):
                    await safe_end_smoke(uid, GROUP_ID)
                    try:
                        await bot.send_message(
                            GROUP_ID,
                            f"🚬 {disp} закончил перекур ({SMOKE_DURATION_MIN} мин).",
                            parse_mode="HTML"
                        )
                    except Exception:
                        pass
            finally:
                auto_smoke_tasks.pop(uid, None)

        auto_smoke_tasks[user_id] = asyncio.create_task(delayed_end_smoke(user_id, display, remaining))


# ============================================================
# ЗАПУСК
# ============================================================
async def main():
    await bot.delete_webhook(drop_pending_updates=True)
    await restore_timers()
    asyncio.create_task(auto_updater())
    await dp.start_polling(bot, handle_signals=False)


if __name__ == "__main__":
    asyncio.run(main())
