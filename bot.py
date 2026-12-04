import asyncio
import hashlib
import hmac
import html
import json
import logging
import os
import re
import sqlite3
import time
import uuid
from contextlib import asynccontextmanager, closing
from typing import Optional
from urllib.parse import parse_qsl

import uvicorn
from aiogram import Bot, Dispatcher, F, types
from aiogram.exceptions import TelegramAPIError, TelegramForbiddenError, TelegramRetryAfter
from aiogram.filters import Command, CommandStart
from aiogram.fsm.context import FSMContext
from aiogram.fsm.state import State, StatesGroup
from aiogram.types import (
    FSInputFile,
    InlineKeyboardButton,
    InlineKeyboardMarkup,
    WebAppInfo,
)
from fastapi import FastAPI, File, Form, HTTPException, UploadFile
from fastapi.middleware.cors import CORSMiddleware

# ---------------------------------------------------------------- настройки
BOT_TOKEN = os.environ["BOT_TOKEN"].strip()          # только из переменных Railway
ADMIN_ID = int(os.environ["ADMIN_ID"])               # админ «M» (как и раньше, из Railway)
SECOND_ADMIN_ID = int(os.getenv("SECOND_ADMIN_ID", "6987245942"))  # админ «F»

# id -> метка админа. Поменять метки местами: ADMIN_LABEL / SECOND_ADMIN_LABEL в Railway
ADMINS = {
    ADMIN_ID: os.getenv("ADMIN_LABEL", "M"),
    SECOND_ADMIN_ID: os.getenv("SECOND_ADMIN_LABEL", "F"),
}
WEBAPP_URL = os.getenv("WEBAPP_URL", "").strip()     # адрес index.html (необязательно)

# Для Railway: подключите Volume и укажите пути на него, например /data/...
DB_NAME = os.getenv("DB_PATH", "eco_khujand_v2.db")
UPLOAD_DIR = os.getenv("UPLOAD_DIR", "uploads")

ALLOWED_ORIGINS = [o.strip() for o in os.getenv("ALLOWED_ORIGINS", "*").split(",")]
# Когда index.html начнёт слать init_data, поставьте REQUIRE_INIT_DATA=1
REQUIRE_INIT_DATA = os.getenv("REQUIRE_INIT_DATA", "0") == "1"

MAX_POINTS = 100
MAX_PHOTO_SIZE = 10 * 1024 * 1024
ALLOWED_IMAGE_TYPES = {
    "image/jpeg": ".jpg",
    "image/png": ".png",
    "image/webp": ".webp",
}

logging.basicConfig(level=logging.INFO)
log = logging.getLogger("eco_bot")

bot = Bot(token=BOT_TOKEN)
dp = Dispatcher()


# ---------------------------------------------------------------- база данных
def db() -> sqlite3.Connection:
    return sqlite3.connect(DB_NAME, timeout=20.0)


def init_db() -> None:
    os.makedirs(os.path.dirname(DB_NAME) or ".", exist_ok=True)
    with closing(db()) as conn, conn:
        conn.execute("PRAGMA journal_mode=WAL;")
        conn.execute(
            """
            CREATE TABLE IF NOT EXISTS users (
                user_id INTEGER PRIMARY KEY,
                username TEXT,
                points INTEGER DEFAULT 0
            )
            """
        )
        conn.execute(
            """
            CREATE TABLE IF NOT EXISTS reports (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                user_id INTEGER,
                action_type TEXT,
                points INTEGER,
                comment TEXT,
                photo_path TEXT,
                latitude REAL,
                longitude REAL,
                status TEXT DEFAULT 'pending'
            )
            """
        )
        # кому из админов ушло сообщение с отчётом (чтобы закрыть кнопки у обоих)
        conn.execute(
            """
            CREATE TABLE IF NOT EXISTS report_messages (
                report_id INTEGER,
                chat_id INTEGER,
                message_id INTEGER,
                PRIMARY KEY (report_id, chat_id)
            )
            """
        )
        # поля для списка пользователей (старые базы дополняем)
        for col in ("first_name TEXT", "started_at TEXT", "hidden INTEGER DEFAULT 0"):
            try:
                conn.execute(f"ALTER TABLE users ADD COLUMN {col}")
            except sqlite3.OperationalError:
                pass
        # журнал всех изменений баллов
        conn.execute(
            """
            CREATE TABLE IF NOT EXISTS points_log (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                user_id INTEGER,
                delta INTEGER,
                reason TEXT,
                admin_label TEXT,
                created_at TEXT DEFAULT (datetime('now'))
            )
            """
        )
        conn.execute("CREATE INDEX IF NOT EXISTS idx_log_user ON points_log(user_id)")
        # кто из админов обработал отчёт (для старых баз добавляем колонку)
        try:
            conn.execute("ALTER TABLE reports ADD COLUMN moderator TEXT")
        except sqlite3.OperationalError:
            pass
        conn.execute("CREATE INDEX IF NOT EXISTS idx_reports_user ON reports(user_id, status)")
        conn.execute("CREATE INDEX IF NOT EXISTS idx_users_points ON users(points DESC)")


def db_create_report(user_id, username, action_type, points, comment, photo_path, lat, lon, first_name=None) -> int:
    with closing(db()) as conn, conn:
        conn.execute(
            """
            INSERT INTO users (user_id, username, points, first_name) VALUES (?, ?, 0, ?)
            ON CONFLICT(user_id) DO UPDATE SET
                username = excluded.username,
                first_name = COALESCE(excluded.first_name, users.first_name)
            """,
            (user_id, username, first_name),
        )
        cur = conn.execute(
            """
            INSERT INTO reports (user_id, action_type, points, comment, photo_path,
                                 latitude, longitude, status)
            VALUES (?, ?, ?, ?, ?, ?, ?, 'pending')
            """,
            (user_id, action_type, points, comment, photo_path, lat, lon),
        )
        return cur.lastrowid


def db_moderate(report_id: int, approve: bool, moderator: str):
    """Возвращает (результат, user_id, points).
    результат: 'ok' | 'not_found' | 'processed'.
    При 'processed' третьим значением возвращается метка админа, обработавшего отчёт."""
    new_status = "approved" if approve else "rejected"
    with closing(db()) as conn, conn:
        row = conn.execute(
            "SELECT user_id, points FROM reports WHERE id = ?", (report_id,)
        ).fetchone()
        if not row:
            return "not_found", None, None
        user_id, points = row

        # атомарно: сработает только если отчёт ещё pending (защита от двойного клика)
        cur = conn.execute(
            "UPDATE reports SET status = ? WHERE id = ? AND status = 'pending'",
            (new_status, report_id),
        )
        if cur.rowcount == 0:
            done = conn.execute(
                "SELECT moderator FROM reports WHERE id = ?", (report_id,)
            ).fetchone()
            return "processed", user_id, (done[0] if done and done[0] else None)

        conn.execute("UPDATE reports SET moderator = ? WHERE id = ?", (moderator, report_id))
        if approve:
            conn.execute(
                "INSERT INTO points_log (user_id, delta, reason, admin_label) VALUES (?, ?, ?, ?)",
                (user_id, points, f"Отчёт #{report_id}", moderator),
            )
            conn.execute(
                """
                INSERT INTO users (user_id, points) VALUES (?, ?)
                ON CONFLICT(user_id) DO UPDATE SET points = points + excluded.points
                """,
                (user_id, points),
            )
        return "ok", user_id, points


def db_save_admin_message(report_id: int, chat_id: int, message_id: int) -> None:
    with closing(db()) as conn, conn:
        conn.execute(
            "INSERT OR REPLACE INTO report_messages (report_id, chat_id, message_id) VALUES (?, ?, ?)",
            (report_id, chat_id, message_id),
        )


def db_get_admin_messages(report_id: int):
    with closing(db()) as conn:
        return conn.execute(
            "SELECT chat_id, message_id FROM report_messages WHERE report_id = ?", (report_id,)
        ).fetchall()


def db_register_user(user_id: int, username: str, first_name: str) -> None:
    """Запоминает каждого, кто нажал /start."""
    with closing(db()) as conn, conn:
        conn.execute(
            """
            INSERT INTO users (user_id, username, points, first_name, started_at)
            VALUES (?, ?, 0, ?, datetime('now'))
            ON CONFLICT(user_id) DO UPDATE SET
                username = excluded.username,
                first_name = excluded.first_name,
                started_at = COALESCE(users.started_at, excluded.started_at)
            """,
            (user_id, username, first_name),
        )


USERS_PER_PAGE = 8


def db_users_page(page: int):
    with closing(db()) as conn:
        total = conn.execute("SELECT COUNT(*) FROM users").fetchone()[0]
        rows = conn.execute(
            """
            SELECT user_id, username, first_name, points FROM users
            ORDER BY COALESCE(started_at, '0') DESC, user_id DESC
            LIMIT ? OFFSET ?
            """,
            (USERS_PER_PAGE, page * USERS_PER_PAGE),
        ).fetchall()
    return total, rows


def db_search_users(query: str):
    q = query.strip().lstrip("@")
    like = "%" + q.replace("\\", "\\\\").replace("%", "\\%").replace("_", "\\_") + "%"
    uid = int(q) if q.isdigit() else -1
    with closing(db()) as conn:
        return conn.execute(
            """
            SELECT user_id, username, first_name, points FROM users
            WHERE user_id = ? OR username LIKE ? ESCAPE '\\' OR first_name LIKE ? ESCAPE '\\'
            ORDER BY points DESC LIMIT 10
            """,
            (uid, like, like),
        ).fetchall()


def db_user_card(user_id: int):
    with closing(db()) as conn:
        u = conn.execute(
            """
            SELECT user_id, username, first_name, points,
                   strftime('%d.%m.%Y %H:%M', started_at, '+5 hours'),
                   COALESCE(hidden, 0)
            FROM users WHERE user_id = ?
            """,
            (user_id,),
        ).fetchone()
        if not u:
            return None
        approved = conn.execute(
            "SELECT COUNT(*) FROM reports WHERE user_id = ? AND status = 'approved'", (user_id,)
        ).fetchone()[0]
        pending = conn.execute(
            "SELECT COUNT(*) FROM reports WHERE user_id = ? AND status = 'pending'", (user_id,)
        ).fetchone()[0]
    return {
        "user_id": u[0], "username": u[1], "first_name": u[2], "points": u[3],
        "started": u[4], "approved": approved, "pending": pending,
        "hidden": bool(u[5]),
    }


def db_set_hidden(user_id: int, hidden: bool) -> bool:
    with closing(db()) as conn, conn:
        cur = conn.execute(
            "UPDATE users SET hidden = ? WHERE user_id = ?", (1 if hidden else 0, user_id)
        )
        return cur.rowcount > 0


def db_adjust_points(user_id: int, delta: int, reason: str, admin_label: str):
    """Начисляет (delta>0) или списывает (delta<0). Баллы не уходят ниже нуля.
    Возвращает (новый_баланс, реально_применённое_изменение) или None, если пользователя нет."""
    with closing(db()) as conn, conn:
        conn.execute("BEGIN IMMEDIATE")
        row = conn.execute("SELECT points FROM users WHERE user_id = ?", (user_id,)).fetchone()
        if not row:
            return None
        old = row[0] or 0
        new = max(0, old + delta)
        applied = new - old
        if applied != 0:
            conn.execute("UPDATE users SET points = ? WHERE user_id = ?", (new, user_id))
            conn.execute(
                "INSERT INTO points_log (user_id, delta, reason, admin_label) VALUES (?, ?, ?, ?)",
                (user_id, applied, reason, admin_label),
            )
        return new, applied


def db_points_log(limit: int = 20, user_id: Optional[int] = None):
    sql = """
        SELECT strftime('%d.%m %H:%M', l.created_at, '+5 hours'), l.admin_label,
               l.user_id, u.username, u.first_name, l.delta, l.reason
        FROM points_log l LEFT JOIN users u ON u.user_id = l.user_id
    """
    args = []
    if user_id is not None:
        sql += " WHERE l.user_id = ?"
        args.append(user_id)
    sql += " ORDER BY l.id DESC LIMIT ?"
    args.append(limit)
    with closing(db()) as conn:
        return conn.execute(sql, args).fetchall()


def db_users_without_name():
    """Пользователи без имени из Telegram: сначала те, у кого больше баллов (топ)."""
    with closing(db()) as conn:
        return [r[0] for r in conn.execute(
            "SELECT user_id FROM users WHERE first_name IS NULL ORDER BY points DESC"
        ).fetchall()]


def db_set_first_name(user_id: int, first_name: str) -> None:
    with closing(db()) as conn, conn:
        conn.execute(
            "UPDATE users SET first_name = ? WHERE user_id = ? AND first_name IS NULL",
            (first_name, user_id),
        )


def db_get_user(user_id: int):
    with closing(db()) as conn:
        row = conn.execute("SELECT points FROM users WHERE user_id = ?", (user_id,)).fetchone()
        cnt = conn.execute(
            "SELECT COUNT(*) FROM reports WHERE user_id = ? AND status = 'approved'",
            (user_id,),
        ).fetchone()
    return {"points": row[0] if row else 0, "reports_count": cnt[0] if cnt else 0}


def db_leaderboard():
    with closing(db()) as conn:
        return conn.execute(
            "SELECT user_id, first_name, points, COALESCE(hidden, 0) FROM users "
            "ORDER BY points DESC LIMIT 10"
        ).fetchall()


def db_total_users() -> int:
    with closing(db()) as conn:
        row = conn.execute("SELECT COUNT(*) FROM users").fetchone()
    return row[0] if row else 0


# ---------------------------------------------------------------- Telegram initData
def verify_init_data(init_data: str):
    """Проверка подписи Telegram WebApp. Возвращает (данные_пользователя, причина_ошибки)."""
    try:
        parsed = dict(parse_qsl(init_data, keep_blank_values=True))
        received_hash = parsed.pop("hash")
        check_string = "\n".join(f"{k}={v}" for k, v in sorted(parsed.items()))
        secret = hmac.new(b"WebAppData", BOT_TOKEN.encode(), hashlib.sha256).digest()
        calc_hash = hmac.new(secret, check_string.encode(), hashlib.sha256).hexdigest()
        if not hmac.compare_digest(calc_hash, received_hash):
            return None, "подпись не совпала"
        age = time.time() - int(parsed.get("auth_date", 0))
        if age > 24 * 3600:
            return None, "данные устарели, откройте приложение заново"
        return json.loads(parsed["user"]), ""
    except Exception as e:
        return None, f"ошибка разбора ({type(e).__name__}: {e}; длина init_data={len(init_data)})"


# ---------------------------------------------------------------- FastAPI
@asynccontextmanager
async def lifespan(_: FastAPI):
    init_db()
    polling_task = asyncio.create_task(start_telegram_bot())
    names_task = asyncio.create_task(backfill_names())
    yield
    polling_task.cancel()
    names_task.cancel()
    await bot.session.close()


app = FastAPI(lifespan=lifespan)
app.add_middleware(
    CORSMiddleware,
    allow_origins=ALLOWED_ORIGINS,
    allow_credentials=False,  # "*" вместе с credentials=True недопустимо
    allow_methods=["GET", "POST"],
    allow_headers=["*"],
)


async def backfill_names() -> None:
    """Один раз при запуске подтягивает имена из Telegram тем, у кого их ещё нет.
    Тем, чьё имя получить нельзя (заблокировали бота, удалили аккаунт), ставится пустое
    значение, чтобы не повторять попытку при каждом запуске; настоящее имя запишется,
    когда человек снова нажмёт /start или отправит отчёт."""
    try:
        user_ids = await asyncio.to_thread(db_users_without_name)
        if not user_ids:
            return
        log.info("Подтягиваю имена из Telegram для %d пользователей", len(user_ids))
        done = 0
        for uid in user_ids:
            for attempt in range(3):
                try:
                    chat = await bot.get_chat(uid)
                    name = (chat.first_name or "").strip()[:64]
                    await asyncio.to_thread(db_set_first_name, uid, name)
                    done += 1
                    break
                except TelegramRetryAfter as e:
                    await asyncio.sleep(e.retry_after + 1)
                except TelegramForbiddenError:
                    await asyncio.to_thread(db_set_first_name, uid, "")
                    break
                except TelegramAPIError:
                    # например «chat not found» — получить имя нельзя
                    await asyncio.to_thread(db_set_first_name, uid, "")
                    break
                except Exception as e:
                    # сетевой сбой — оставляем NULL, попробуем при следующем запуске
                    log.warning("Имя пользователя %s не получено: %s", uid, e)
                    break
            await asyncio.sleep(0.05)  # укладываемся в лимиты Telegram
        log.info("Имена подтянуты: %d из %d", done, len(user_ids))
    except asyncio.CancelledError:
        raise
    except Exception:
        log.exception("Ошибка при подтягивании имён")


async def start_telegram_bot() -> None:
    try:
        await bot.delete_webhook(drop_pending_updates=True)
        log.info("Telegram-бот запущен (polling).")
        await dp.start_polling(bot)
    except asyncio.CancelledError:
        raise
    except Exception:
        log.exception("Ошибка polling")


# ---------------------------------------------------------------- команды бота
@dp.message(CommandStart())
async def cmd_start(message: types.Message, state: FSMContext):
    await state.clear()
    fu = message.from_user
    try:
        await asyncio.to_thread(
            db_register_user, fu.id,
            f"@{fu.username}" if fu.username else (fu.first_name or "Активист"),
            fu.first_name or "",
        )
    except Exception:
        log.exception("Не удалось сохранить пользователя при /start")
    name = html.escape(message.from_user.first_name or "друг")
    text = (
        f"👋 <b>Привет, {name}! Добро пожаловать в Eco Khujand!</b> 🌿\n\n"
        "Мы создаём чистое будущее Худжанда вместе! Вот что ты можешь делать с помощью этого бота:\n\n"
        "🗺️ <b>Карта эко-точек:</b> находи близлежащие контейнеры и урны.\n"
        "📸 <b>Эко-отчёты:</b> убирай территорию или сдавай пластик/стекло, отправляй фото и получай баллы!\n"
        "🏆 <b>Ранги и достижения:</b> зарабатывай очки и расти от <i>Новичка</i> до <i>Эко-Героя</i>!\n\n"
        "Открывай мини-приложение через меню, чтобы начать! 👇"
    )
    rows = []
    if WEBAPP_URL.startswith("https://"):
        rows.append([InlineKeyboardButton(text="🌿 Открыть Eco Khujand", web_app=WebAppInfo(url=WEBAPP_URL))])
    if fu.id in ADMINS:
        rows.append([InlineKeyboardButton(text="🛠 Админ-панель", callback_data="adm:menu")])
    markup = InlineKeyboardMarkup(inline_keyboard=rows) if rows else None
    if WEBAPP_URL and not WEBAPP_URL.startswith("https://"):
        log.warning("WEBAPP_URL должен начинаться с https://, сейчас: %r", WEBAPP_URL)
    try:
        await message.answer(text, parse_mode="HTML", reply_markup=markup)
    except Exception:
        log.exception("Не удалось отправить /start с кнопкой")
        await message.answer(text, parse_mode="HTML")


# ---------------------------------------------------------------- API
@app.post("/api/report")
async def api_receive_report(
    user_id: Optional[int] = Form(None),
    username: str = Form("Эко Активист"),
    action_type: str = Form(...),
    points: int = Form(...),
    comment: str = Form(""),
    latitude: Optional[float] = Form(None),
    longitude: Optional[float] = Form(None),
    init_data: str = Form(""),
    photo: UploadFile = File(...),
):
    # --- кто отправитель
    tg_first_name = None
    if init_data:
        tg_user, reason = verify_init_data(init_data)
        if not tg_user:
            log.warning("initData отклонён: %s", reason)
            raise HTTPException(401, f"Неверные данные Telegram: {reason}")
        user_id = int(tg_user["id"])
        tg_first_name = (tg_user.get("first_name") or "").strip()[:64] or None
        username = tg_user.get("username") or tg_user.get("first_name") or username
    elif REQUIRE_INIT_DATA or user_id is None:
        raise HTTPException(401, "Нужна авторизация через Telegram")

    # --- валидация
    action_type = action_type.strip()[:64]
    comment = comment.strip()[:500]
    points = max(0, min(points, MAX_POINTS))
    if latitude is not None and not -90 <= latitude <= 90:
        latitude = None
    if longitude is not None and not -180 <= longitude <= 180:
        longitude = None
    if latitude is None or longitude is None:
        latitude = longitude = None

    username = username.strip()[:64]
    if username and not username.startswith(("@", "Активист", "Эко")):
        username = f"@{username}"

    # --- фото
    ext = ALLOWED_IMAGE_TYPES.get(photo.content_type)
    if not ext:
        raise HTTPException(400, "Разрешены только JPG, PNG, WEBP")
    content = await photo.read()
    if len(content) > MAX_PHOTO_SIZE:
        raise HTTPException(413, "Фото больше 10 МБ")

    os.makedirs(UPLOAD_DIR, exist_ok=True)
    file_path = os.path.join(UPLOAD_DIR, f"{uuid.uuid4().hex}{ext}")
    with open(file_path, "wb") as f:
        f.write(content)

    report_id = await asyncio.to_thread(
        db_create_report, user_id, username, action_type, points, comment,
        file_path, latitude, longitude, tg_first_name,
    )

    # --- уведомление админу
    try:
        keyboard = InlineKeyboardMarkup(
            inline_keyboard=[[
                InlineKeyboardButton(text="✅ Одобрить", callback_data=f"approve_report:{report_id}"),
                InlineKeyboardButton(text="❌ Отклонить", callback_data=f"reject_report:{report_id}"),
            ]]
        )
        geo = (
            f"{latitude}, {longitude}" if latitude is not None else "Не указаны"
        )
        caption = (
            f"📥 <b>Новый эко-отчёт #{report_id}</b>\n\n"
            f"👤 <b>Пользователь:</b> {html.escape(username)} (ID: <code>{user_id}</code>)\n"
            f"📌 <b>Действие:</b> {html.escape(action_type)}\n"
            f"🏅 <b>Баллы:</b> +{points}\n"
            f"💬 <b>Комментарий:</b> {html.escape(comment) or 'Отсутствует'}\n"
            f"📍 <b>Координаты:</b> {geo}"
        )
        # каждому админу отдельно: если один недоступен, второй всё равно получит отчёт
        for admin_id, label in ADMINS.items():
            try:
                msg = await bot.send_photo(
                    chat_id=admin_id,
                    photo=FSInputFile(file_path),
                    caption=caption,
                    parse_mode="HTML",
                    reply_markup=keyboard,
                )
                await asyncio.to_thread(db_save_admin_message, report_id, admin_id, msg.message_id)
            except Exception:
                log.exception("Не удалось отправить отчёт админу %s (%s)", label, admin_id)
    except Exception:
        log.exception("Не удалось подготовить отчёт для администраторов")

    return {"status": "success", "report_id": report_id}


@app.get("/api/user/{user_id}")
async def api_get_user(user_id: int):
    return await asyncio.to_thread(db_get_user, user_id)


@app.get("/api/leaderboard")
async def api_get_leaderboard():
    rows = await asyncio.to_thread(db_leaderboard)
    result = []
    for rank, (user_id, first_name, points, hidden) in enumerate(rows, start=1):
        # в топе — имя из Telegram; скрытым и тем, у кого имени нет, — безликий ник
        name = (first_name or "").strip()[:24]
        if hidden or not name:
            name = f"Эко Активист #{str(user_id)[-4:]}"
        result.append({"rank": rank, "username": name, "points": points})
    return result


@app.get("/api/stats")
async def api_get_stats():
    return {"total_users": await asyncio.to_thread(db_total_users)}


# ---------------------------------------------------------------- модерация
@dp.callback_query(F.data.regexp(r"^(approve|reject)_report:\d+$"))
async def handle_report_moderation(callback: types.CallbackQuery):
    moderator = ADMINS.get(callback.from_user.id)
    if moderator is None:
        await callback.answer("⛔ Нет доступа", show_alert=True)
        return

    prefix, report_id_str = callback.data.split(":")
    approve = prefix.startswith("approve")
    report_id = int(report_id_str)

    result, user_id, points = await asyncio.to_thread(db_moderate, report_id, approve, moderator)

    if result == "not_found":
        await callback.answer("❌ Отчёт не найден в базе данных!", show_alert=True)
        return
    if result == "processed":
        who = f" админом {points}" if points else ""
        await callback.answer(f"⚠️ Этот отчёт уже обработан{who}", show_alert=True)
        try:
            await callback.message.edit_reply_markup(reply_markup=None)
        except Exception:
            pass
        return

    if approve:
        note = f"\n\n<b>✅ ОДОБРЕНО админом {moderator}! Зачислено +{points} баллов.</b>"
        user_text = (
            f"🎉 <b>Ваш эко-отчёт #{report_id} одобрен!</b>\n"
            f"Вам зачислено <b>+{points} баллов</b>. Посмотреть свой статус можно в Профиле! 🏆"
        )
        await callback.answer("✅ Отчёт одобрен, баллы зачислены!")
    else:
        note = f"\n\n<b>❌ ОТКЛОНЕНО админом {moderator}.</b>"
        user_text = (
            f"❌ <b>Ваш эко-отчёт #{report_id} был отклонён модератором.</b>\n"
            "Попробуйте отправить более чёткое фото."
        )
        await callback.answer("❌ Отчёт отклонён.")

    # html_text сохраняет форматирование исходной подписи; подпись у обоих админов одинакова
    base = callback.message.html_text if callback.message.caption else ""
    targets = await asyncio.to_thread(db_get_admin_messages, report_id)
    targets = set(targets) | {(callback.message.chat.id, callback.message.message_id)}
    for chat_id, message_id in targets:
        try:
            await bot.edit_message_caption(
                chat_id=chat_id,
                message_id=message_id,
                caption=base + note,
                parse_mode="HTML",
                reply_markup=None,
            )
        except Exception:
            log.exception("Не удалось обновить сообщение у админа %s", chat_id)

    try:
        await bot.send_message(chat_id=user_id, text=user_text, parse_mode="HTML")
    except Exception as e:
        log.warning("Не удалось написать пользователю %s: %s", user_id, e)


# ---------------------------------------------------------------- админ-панель
class AdminStates(StatesGroup):
    waiting_amount = State()
    waiting_search = State()


def _btn(text: str, data: str) -> InlineKeyboardButton:
    return InlineKeyboardButton(text=text, callback_data=data)


def _name(username, first_name, user_id) -> str:
    return html.escape(username or first_name or f"ID {user_id}")


def admin_menu_kb() -> InlineKeyboardMarkup:
    return InlineKeyboardMarkup(inline_keyboard=[
        [_btn("👥 Все пользователи", "adm:users:0")],
        [_btn("🔎 Поиск пользователя", "adm:search")],
        [_btn("📜 Журнал баллов", "adm:log")],
    ])


MENU_TEXT = "🛠 <b>Админ-панель</b>\nВыберите действие:"


async def _show(callback: types.CallbackQuery, text: str, kb: InlineKeyboardMarkup) -> None:
    try:
        await callback.message.edit_text(text, parse_mode="HTML", reply_markup=kb)
    except Exception as e:  # например «message is not modified»
        log.debug("edit_text: %s", e)


def users_list_kb(total: int, rows, page: int) -> InlineKeyboardMarkup:
    kb = [
        [_btn(f"{_plain(u, f, i)[:22]} · {p} XP", f"adm:u:{i}")]
        for i, u, f, p in rows
    ]
    pages = max(1, -(-total // USERS_PER_PAGE))
    nav = []
    if page > 0:
        nav.append(_btn("◀", f"adm:users:{page - 1}"))
    nav.append(_btn(f"{page + 1}/{pages}", "adm:noop"))
    if page + 1 < pages:
        nav.append(_btn("▶", f"adm:users:{page + 1}"))
    kb.append(nav)
    kb.append([_btn("⬅ В меню", "adm:menu")])
    return InlineKeyboardMarkup(inline_keyboard=kb)


def _plain(username, first_name, user_id) -> str:
    return username or first_name or f"ID {user_id}"


def user_card_text(c: dict) -> str:
    title = html.escape(c["first_name"] or c["username"] or f"ID {c['user_id']}")
    uname = f" ({html.escape(c['username'])})" if c["username"] and c["username"] != c["first_name"] else ""
    hidden = "\n🙈 <b>Скрыт из топа</b> (показывается как «Эко Активист»)" if c.get("hidden") else ""
    return (
        f"👤 <b>{title}</b>{uname}\n"
        f"🆔 <code>{c['user_id']}</code>\n"
        f"🏆 Баллы: <b>{c['points']}</b>\n"
        f"📋 Одобрено отчётов: {c['approved']} (на проверке: {c['pending']})\n"
        f"📅 Нажал /start: {c['started'] or '—'}"
        f"{hidden}"
    )


def user_card_kb(user_id: int, hidden: bool = False) -> InlineKeyboardMarkup:
    hide_btn = (
        _btn("👁 Вернуть в топ", f"adm:unhide:{user_id}")
        if hidden else _btn("🙈 Скрыть из топа", f"adm:hide:{user_id}")
    )
    return InlineKeyboardMarkup(inline_keyboard=[
        [_btn("➕ Начислить", f"adm:add:{user_id}"), _btn("➖ Списать", f"adm:sub:{user_id}")],
        [hide_btn, _btn("📜 История", f"adm:hist:{user_id}")],
        [_btn("⬅ К списку", "adm:users:0"), _btn("🏠 Меню", "adm:menu")],
    ])


def format_log(rows) -> str:
    if not rows:
        return "Записей пока нет."
    lines = []
    for ts, admin, uid, uname, fname, delta, reason in rows:
        lines.append(
            f"{ts} · <b>{html.escape(admin or '?')}</b> · {_name(uname, fname, uid)} · "
            f"<b>{delta:+d}</b>" + (f" · {html.escape(reason)}" if reason else "")
        )
    return "\n".join(lines)


@dp.message(Command("admin"))
async def cmd_admin(message: types.Message, state: FSMContext):
    if message.from_user.id not in ADMINS:
        return
    await state.clear()
    await message.answer(MENU_TEXT, parse_mode="HTML", reply_markup=admin_menu_kb())


@dp.callback_query(F.data.startswith("adm:"))
async def handle_admin_panel(callback: types.CallbackQuery, state: FSMContext):
    if callback.from_user.id not in ADMINS:
        await callback.answer("⛔ Нет доступа", show_alert=True)
        return

    parts = callback.data.split(":")
    action = parts[1]
    arg = parts[2] if len(parts) > 2 else None

    if action == "noop":
        await callback.answer()
        return

    if action == "menu":
        await state.clear()
        await _show(callback, MENU_TEXT, admin_menu_kb())

    elif action == "users":
        await state.clear()
        total_pages_page = int(arg or 0)
        total, rows = await asyncio.to_thread(db_users_page, max(0, total_pages_page))
        text = f"👥 <b>Пользователи</b> (всего: {total})\nНажмите на пользователя, чтобы открыть карточку."
        await _show(callback, text, users_list_kb(total, rows, max(0, total_pages_page)))

    elif action == "u":
        await state.clear()
        card = await asyncio.to_thread(db_user_card, int(arg))
        if not card:
            await callback.answer("Пользователь не найден", show_alert=True)
            return
        await _show(callback, user_card_text(card), user_card_kb(card["user_id"], card["hidden"]))

    elif action in ("hide", "unhide"):
        user_id = int(arg)
        ok = await asyncio.to_thread(db_set_hidden, user_id, action == "hide")
        if not ok:
            await callback.answer("Пользователь не найден", show_alert=True)
            return
        card = await asyncio.to_thread(db_user_card, user_id)
        await _show(callback, user_card_text(card), user_card_kb(user_id, card["hidden"]))
        await callback.answer("🙈 Скрыт из топа" if action == "hide" else "👁 Возвращён в топ")
        return

    elif action in ("add", "sub"):
        user_id = int(arg)
        card = await asyncio.to_thread(db_user_card, user_id)
        if not card:
            await callback.answer("Пользователь не найден", show_alert=True)
            return
        await state.set_state(AdminStates.waiting_amount)
        await state.update_data(user_id=user_id, sign=1 if action == "add" else -1)
        verb = "начислить" if action == "add" else "списать"
        await _show(
            callback,
            f"{user_card_text(card)}\n\n✏️ Сколько баллов <b>{verb}</b>? Отправьте число, "
            "можно с причиной: <code>50 за уборку парка</code>",
            InlineKeyboardMarkup(inline_keyboard=[[_btn("✖ Отмена", f"adm:u:{user_id}")]]),
        )

    elif action == "hist":
        user_id = int(arg)
        rows = await asyncio.to_thread(db_points_log, 15, user_id)
        await _show(
            callback,
            "📜 <b>История баллов (последние 15)</b>\n\n" + format_log(rows),
            InlineKeyboardMarkup(inline_keyboard=[[_btn("⬅ К карточке", f"adm:u:{user_id}")]]),
        )

    elif action == "log":
        await state.clear()
        rows = await asyncio.to_thread(db_points_log, 20, None)
        await _show(
            callback,
            "📜 <b>Журнал баллов (последние 20)</b>\n\n" + format_log(rows),
            InlineKeyboardMarkup(inline_keyboard=[[_btn("🏠 Меню", "adm:menu")]]),
        )

    elif action == "search":
        await state.set_state(AdminStates.waiting_search)
        await _show(
            callback,
            "🔎 Отправьте @username, имя или ID пользователя.",
            InlineKeyboardMarkup(inline_keyboard=[[_btn("✖ Отмена", "adm:menu")]]),
        )

    await callback.answer()


@dp.message(AdminStates.waiting_search, F.text)
async def admin_search(message: types.Message, state: FSMContext):
    if message.from_user.id not in ADMINS:
        return
    rows = await asyncio.to_thread(db_search_users, message.text)
    if not rows:
        await message.answer(
            "Никого не нашёл. Попробуйте другой запрос или нажмите «Отмена».",
            reply_markup=InlineKeyboardMarkup(inline_keyboard=[[_btn("✖ Отмена", "adm:menu")]]),
        )
        return
    await state.clear()
    kb = [[_btn(f"{_plain(u, f, i)[:22]} · {p} XP", f"adm:u:{i}")] for i, u, f, p in rows]
    kb.append([_btn("🏠 Меню", "adm:menu")])
    await message.answer(
        f"Найдено: {len(rows)}", reply_markup=InlineKeyboardMarkup(inline_keyboard=kb)
    )


@dp.message(AdminStates.waiting_amount, F.text)
async def admin_amount(message: types.Message, state: FSMContext):
    admin_label = ADMINS.get(message.from_user.id)
    if admin_label is None:
        return
    m = re.match(r"^\s*(\d{1,6})\s*(.*)$", message.text, re.S)
    if not m or int(m.group(1)) == 0:
        await message.answer("Нужно целое число больше нуля, например: <code>50</code> или "
                             "<code>50 за уборку</code>", parse_mode="HTML")
        return

    data = await state.get_data()
    user_id, sign = data["user_id"], data["sign"]
    delta = sign * int(m.group(1))
    reason = m.group(2).strip()[:200]

    result = await asyncio.to_thread(db_adjust_points, user_id, delta, reason, admin_label)
    await state.clear()
    if result is None:
        await message.answer("Пользователь не найден.")
        return
    new_points, applied = result

    if applied == 0:
        note = "Баллы уже на нуле, изменений нет."
    elif applied != delta:
        note = f"Списано {abs(applied)} (баланс не может быть ниже 0)."
    else:
        note = "Готово ✅"

    card = await asyncio.to_thread(db_user_card, user_id)
    await message.answer(
        f"{note}\n\n{user_card_text(card)}", parse_mode="HTML", reply_markup=user_card_kb(user_id, card["hidden"])
    )

    if applied == 0:
        return
    who = _name(card["username"], card["first_name"], user_id)
    reason_txt = f"\nПричина: {html.escape(reason)}" if reason else ""

    # уведомление пользователю
    try:
        if applied > 0:
            text = f"🏆 Администратор начислил вам <b>+{applied}</b> баллов.{reason_txt}\nВсего: <b>{new_points}</b>"
        else:
            text = f"⚠️ Администратор списал у вас <b>{abs(applied)}</b> баллов.{reason_txt}\nВсего: <b>{new_points}</b>"
        await bot.send_message(chat_id=user_id, text=text, parse_mode="HTML")
    except Exception as e:
        log.warning("Не удалось написать пользователю %s: %s", user_id, e)

    # уведомление второму админу
    for other_id in ADMINS:
        if other_id == message.from_user.id:
            continue
        try:
            await bot.send_message(
                chat_id=other_id,
                text=f"ℹ️ Админ <b>{admin_label}</b>: {who} <b>{applied:+d}</b> баллов "
                     f"(итого {new_points}).{reason_txt}",
                parse_mode="HTML",
            )
        except Exception as e:
            log.warning("Не удалось уведомить админа %s: %s", other_id, e)


if __name__ == "__main__":
    uvicorn.run(app, host="0.0.0.0", port=int(os.getenv("PORT", 8080)))
