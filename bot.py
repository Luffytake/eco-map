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
from datetime import datetime, timedelta, timezone
from typing import Optional
from urllib.parse import parse_qsl

import aiohttp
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
from fastapi import FastAPI, File, Form, Header, HTTPException, UploadFile
from fastapi.middleware.cors import CORSMiddleware
from pydantic import BaseModel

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
        # отметки пользователей: новый бак или эко-проблема
        conn.execute(
            """
            CREATE TABLE IF NOT EXISTS marks (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                user_id INTEGER, kind TEXT, latitude REAL, longitude REAL,
                comment TEXT, photo_path TEXT,
                created_at TEXT DEFAULT (datetime('now'))
            )
            """
        )
        # поля для списка пользователей (старые базы дополняем)
        for col in ("first_name TEXT", "started_at TEXT", "hidden INTEGER DEFAULT 0",
                    "lang TEXT", "hidden_self INTEGER DEFAULT 0",
                    "notify_reports INTEGER DEFAULT 1", "notify_events INTEGER DEFAULT 1",
                    "notify_reminders INTEGER DEFAULT 1"):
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
        # события
        conn.execute(
            """
            CREATE TABLE IF NOT EXISTS events (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                creator_id INTEGER,
                creator_name TEXT,
                category TEXT,
                title TEXT,
                starts_at TEXT,              -- местное время Худжанда, 'YYYY-MM-DD HH:MM'
                location TEXT,
                description TEXT,
                max_participants INTEGER,
                points INTEGER DEFAULT 0,
                official INTEGER DEFAULT 0,
                status TEXT DEFAULT 'pending',   -- pending | approved | rejected | finished
                moderator TEXT,
                created_at TEXT DEFAULT (datetime('now'))
            )
            """
        )
        conn.execute(
            """
            CREATE TABLE IF NOT EXISTS event_participants (
                event_id INTEGER,
                user_id INTEGER,
                joined_at TEXT DEFAULT (datetime('now')),
                PRIMARY KEY (event_id, user_id)
            )
            """
        )
        conn.execute(
            """
            CREATE TABLE IF NOT EXISTS event_messages (
                event_id INTEGER,
                chat_id INTEGER,
                message_id INTEGER,
                PRIMARY KEY (event_id, chat_id)
            )
            """
        )
        conn.execute("CREATE INDEX IF NOT EXISTS idx_events_status ON events(status, starts_at)")
        # обращения к администратору и ответы на них
        conn.execute(
            """
            CREATE TABLE IF NOT EXISTS support_messages (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                user_id INTEGER,
                text TEXT,
                created_at TEXT DEFAULT (datetime('now'))
            )
            """
        )
        conn.execute(
            """
            CREATE TABLE IF NOT EXISTS support_admin_msgs (
                chat_id INTEGER,
                message_id INTEGER,
                user_id INTEGER,
                PRIMARY KEY (chat_id, message_id)
            )
            """
        )
        # какие напоминания о событиях уже отправлены
        conn.execute(
            """
            CREATE TABLE IF NOT EXISTS event_reminders (
                event_id INTEGER,
                user_id INTEGER,
                kind TEXT,
                PRIMARY KEY (event_id, user_id, kind)
            )
            """
        )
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
                   COALESCE(hidden, 0), COALESCE(hidden_self, 0)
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
        "hidden": bool(u[5]), "hidden_self": bool(u[6]),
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


def db_get_lang(user_id: int):
    with closing(db()) as conn:
        row = conn.execute("SELECT lang FROM users WHERE user_id = ?", (user_id,)).fetchone()
    return row[0] if row and row[0] in LANGS else None


def db_set_lang(user_id: int, lang: str, only_if_null: bool = False) -> None:
    with closing(db()) as conn, conn:
        conn.execute("INSERT OR IGNORE INTO users (user_id, points) VALUES (?, 0)", (user_id,))
        if only_if_null:
            conn.execute("UPDATE users SET lang = ? WHERE user_id = ? AND lang IS NULL", (lang, user_id))
        else:
            conn.execute("UPDATE users SET lang = ? WHERE user_id = ?", (lang, user_id))


def db_prefs(user_id: int) -> dict:
    """Язык и включённые уведомления (по умолчанию всё включено)."""
    with closing(db()) as conn:
        r = conn.execute(
            """
            SELECT lang, COALESCE(notify_reports, 1), COALESCE(notify_events, 1),
                   COALESCE(notify_reminders, 1), COALESCE(hidden_self, 0)
            FROM users WHERE user_id = ?
            """,
            (user_id,),
        ).fetchone()
    if not r:
        return {"lang": None, "notify_reports": True, "notify_events": True,
                "notify_reminders": True, "hide_in_top": False}
    return {
        "lang": r[0] if r[0] in LANGS else None,
        "notify_reports": bool(r[1]), "notify_events": bool(r[2]),
        "notify_reminders": bool(r[3]), "hide_in_top": bool(r[4]),
    }


def db_update_prefs(user_id: int, username: str, first_name: str, changes: dict) -> dict:
    cols = {"lang": "lang", "notify_reports": "notify_reports", "notify_events": "notify_events",
            "notify_reminders": "notify_reminders", "hide_in_top": "hidden_self"}
    with closing(db()) as conn, conn:
        conn.execute(
            "INSERT OR IGNORE INTO users (user_id, username, points, first_name) VALUES (?, ?, 0, ?)",
            (user_id, username, first_name),
        )
        for key, value in changes.items():
            col = cols[key]
            if key != "lang":
                value = 1 if value else 0
            conn.execute(f"UPDATE users SET {col} = ? WHERE user_id = ?", (value, user_id))
    return db_prefs(user_id)


def db_support_count_last_hour(user_id: int) -> int:
    with closing(db()) as conn:
        return conn.execute(
            "SELECT COUNT(*) FROM support_messages WHERE user_id = ? AND created_at >= datetime('now', '-1 hour')",
            (user_id,),
        ).fetchone()[0]


def db_support_add(user_id: int, text: str) -> None:
    with closing(db()) as conn, conn:
        conn.execute("INSERT INTO support_messages (user_id, text) VALUES (?, ?)", (user_id, text))


def db_support_link(chat_id: int, message_id: int, user_id: int) -> None:
    with closing(db()) as conn, conn:
        conn.execute(
            "INSERT OR REPLACE INTO support_admin_msgs (chat_id, message_id, user_id) VALUES (?, ?, ?)",
            (chat_id, message_id, user_id),
        )


def db_support_target(chat_id: int, message_id: int):
    with closing(db()) as conn:
        row = conn.execute(
            "SELECT user_id FROM support_admin_msgs WHERE chat_id = ? AND message_id = ?",
            (chat_id, message_id),
        ).fetchone()
    return row[0] if row else None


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
            "SELECT user_id, first_name, points, "
            "MAX(COALESCE(hidden, 0), COALESCE(hidden_self, 0)) FROM users "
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


# ---------------------------------------------------------------- языки (интерфейс пользователя)
LANGS = ("ru", "tg", "en")

TXT = {
    "welcome": {
        "ru": ("👋 <b>Привет, {name}! Добро пожаловать в Eco Khujand!</b> 🌿\n\n"
               "Мы создаём чистое будущее Худжанда вместе! Вот что ты можешь делать с помощью этого бота:\n\n"
               "🗺️ <b>Карта эко-точек:</b> находи близлежащие контейнеры и урны.\n"
               "📸 <b>Эко-отчёты:</b> убирай территорию или сдавай пластик/стекло, отправляй фото и получай баллы!\n"
               "📅 <b>События:</b> записывайся на уборки и акции или создавай свои.\n"
               "🏆 <b>Ранги и достижения:</b> зарабатывай очки и расти от <i>Новичка</i> до <i>Эко-Лидера</i>!\n\n"
               "Открывай мини-приложение через меню, чтобы начать! 👇\n"
               "🌐 Сменить язык: /language"),
        "tg": ("👋 <b>Салом, {name}! Хуш омадед ба Eco Khujand!</b> 🌿\n\n"
               "Мо ояндаи тозаи Хуҷандро якҷоя месозем! Бо ёрии ин бот шумо метавонед:\n\n"
               "🗺️ <b>Харитаи нуқтаҳои эко:</b> контейнерҳо ва урнаҳои наздикро пайдо кунед.\n"
               "📸 <b>Ҳисоботҳои эко:</b> ҳудудро тоза кунед ё пластик/шишаро супоред, акс фиристед ва хол гиред!\n"
               "📅 <b>Чорабиниҳо:</b> ба тозакунӣ ва акцияҳо сабт шавед ё чорабинии худро созед.\n"
               "🏆 <b>Рангҳо ва дастовардҳо:</b> хол ҷамъ кунед ва аз <i>Навомӯз</i> то <i>Эко-Пешво</i> боло равед!\n\n"
               "Барои оғоз, мини-барномаро тавассути меню кушоед! 👇\n"
               "🌐 Иваз кардани забон: /language"),
        "en": ("👋 <b>Hi, {name}! Welcome to Eco Khujand!</b> 🌿\n\n"
               "Together we are building a cleaner future for Khujand! Here is what you can do with this bot:\n\n"
               "🗺️ <b>Eco map:</b> find nearby bins and containers.\n"
               "📸 <b>Eco reports:</b> clean up an area or hand in plastic/glass, send a photo and earn points!\n"
               "📅 <b>Events:</b> join cleanups and campaigns or create your own.\n"
               "🏆 <b>Ranks and achievements:</b> earn points and grow from <i>Newcomer</i> to <i>Eco Leader</i>!\n\n"
               "Open the mini app from the menu to get started! 👇\n"
               "🌐 Change language: /language"),
    },
    "btn_open": {"ru": "🌿 Открыть Eco Khujand", "tg": "🌿 Eco Khujand-ро кушодан", "en": "🌿 Open Eco Khujand"},
    "lang_prompt": {
        "ru": "🌐 Выберите язык:", "tg": "🌐 Забонро интихоб кунед:", "en": "🌐 Choose your language:",
    },
    "lang_set": {
        "ru": "✅ Язык: русский", "tg": "✅ Забон: тоҷикӣ", "en": "✅ Language: English",
    },
    "report_ok": {
        "ru": "🎉 <b>Ваш эко-отчёт #{id} одобрен!</b>\nВам зачислено <b>+{points} баллов</b>. Посмотреть свой статус можно в Профиле! 🏆",
        "tg": "🎉 <b>Ҳисоботи эко-и шумо #{id} қабул шуд!</b>\nБа шумо <b>+{points} хол</b> ҳисоб карда шуд. Вазъиятро дар Профил дидан мумкин аст! 🏆",
        "en": "🎉 <b>Your eco report #{id} was approved!</b>\nYou received <b>+{points} points</b>. Check your status in Profile! 🏆",
    },
    "report_no": {
        "ru": "❌ <b>Ваш эко-отчёт #{id} был отклонён модератором.</b>\nПопробуйте отправить более чёткое фото.",
        "tg": "❌ <b>Ҳисоботи эко-и шумо #{id} аз ҷониби модератор рад карда шуд.</b>\nКӯшиш кунед, акси возеҳтар фиристед.",
        "en": "❌ <b>Your eco report #{id} was rejected by a moderator.</b>\nPlease try sending a clearer photo.",
    },
    "pts_add": {
        "ru": "🏆 Администратор начислил вам <b>+{n}</b> баллов.{reason}\nВсего: <b>{total}</b>",
        "tg": "🏆 Администратор ба шумо <b>+{n}</b> хол илова кард.{reason}\nҶамъ: <b>{total}</b>",
        "en": "🏆 An administrator added <b>+{n}</b> points to your account.{reason}\nTotal: <b>{total}</b>",
    },
    "pts_sub": {
        "ru": "⚠️ Администратор списал у вас <b>{n}</b> баллов.{reason}\nВсего: <b>{total}</b>",
        "tg": "⚠️ Администратор аз шумо <b>{n}</b> хол кам кард.{reason}\nҶамъ: <b>{total}</b>",
        "en": "⚠️ An administrator deducted <b>{n}</b> points from your account.{reason}\nTotal: <b>{total}</b>",
    },
    "reason": {"ru": "Причина", "tg": "Сабаб", "en": "Reason"},
    "ev_ok": {
        "ru": "🎉 Ваше событие «{title}» одобрено и опубликовано!\n🗓 {when} · 📍 {where}",
        "tg": "🎉 Чорабинии шумо «{title}» қабул ва нашр шуд!\n🗓 {when} · 📍 {where}",
        "en": "🎉 Your event “{title}” was approved and published!\n🗓 {when} · 📍 {where}",
    },
    "ev_no": {
        "ru": "❌ Ваше событие «{title}» отклонено администратором.",
        "tg": "❌ Чорабинии шумо «{title}» аз ҷониби администратор рад карда шуд.",
        "en": "❌ Your event “{title}” was rejected by an administrator.",
    },
    "ev_cancel": {
        "ru": "❌ Событие «{title}» отменено администратором.",
        "tg": "❌ Чорабинии «{title}» аз ҷониби администратор бекор карда шуд.",
        "en": "❌ The event “{title}” was cancelled by an administrator.",
    },
    "ev_done": {
        "ru": "🏁 Событие «{title}» завершено. Вам начислено <b>+{points}</b> баллов! 🏆",
        "tg": "🏁 Чорабинии «{title}» анҷом ёфт. Ба шумо <b>+{points}</b> хол ҳисоб карда шуд! 🏆",
        "en": "🏁 The event “{title}” is finished. You received <b>+{points}</b> points! 🏆",
    },
    "rem_day": {
        "ru": "⏰ Завтра: «{title}»\n🗓 {when} · 📍 {where}",
        "tg": "⏰ Фардо: «{title}»\n🗓 {when} · 📍 {where}",
        "en": "⏰ Tomorrow: “{title}”\n🗓 {when} · 📍 {where}",
    },
    "rem_hour": {
        "ru": "⏰ Через час: «{title}»\n🗓 {when} · 📍 {where}",
        "tg": "⏰ Баъд аз як соат: «{title}»\n🗓 {when} · 📍 {where}",
        "en": "⏰ In one hour: “{title}”\n🗓 {when} · 📍 {where}",
    },
    "support_reply": {
        "ru": "💬 <b>Ответ администратора:</b>\n{text}\n\n<i>Чтобы написать снова: приложение → Профиль → ⚙️ → «Связаться с администратором».</i>",
        "tg": "💬 <b>Ҷавоби администратор:</b>\n{text}\n\n<i>Барои навиштани дубора: барнома → Профил → ⚙️ → «Бо администратор тамос гирифтан».</i>",
        "en": "💬 <b>Administrator's reply:</b>\n{text}\n\n<i>To write again: app → Profile → ⚙️ → “Contact administrator”.</i>",
    },
    "anon": {"ru": "Эко Активист", "tg": "Фаъоли эко", "en": "Eco Activist"},
    # ошибки API
    "e_photo_need": {"ru": "Прикрепите фото", "tg": "Акс замима кунед", "en": "Attach a photo"},
    "e_point": {"ru": "Отметьте место в Худжанде", "tg": "Ҷойро дар Хуҷанд нишон диҳед", "en": "Mark a place in Khujand"},
    "e_auth": {"ru": "Нужна авторизация через Telegram", "tg": "Тавассути Telegram ворид шавед", "en": "Telegram sign-in required"},
    "e_photo_type": {"ru": "Разрешены только JPG, PNG, WEBP", "tg": "Танҳо JPG, PNG, WEBP иҷозат аст", "en": "Only JPG, PNG, WEBP are allowed"},
    "e_photo_size": {"ru": "Фото больше 10 МБ", "tg": "Акс аз 10 МБ зиёд аст", "en": "Photo is larger than 10 MB"},
    "e_date": {"ru": "Неверная дата и время", "tg": "Сана ва вақт нодуруст аст", "en": "Invalid date and time"},
    "e_future": {"ru": "Дата и время должны быть в будущем", "tg": "Сана ва вақт бояд дар оянда бошад", "en": "Date and time must be in the future"},
    "e_year": {"ru": "Событие можно создать не дальше чем на год вперёд", "tg": "Чорабиниро на дертар аз як сол пеш сохтан мумкин аст", "en": "An event can be created at most one year ahead"},
    "e_category": {"ru": "Выберите категорию из списка", "tg": "Категорияро аз рӯйхат интихоб кунед", "en": "Choose a category from the list"},
    "e_location": {"ru": "Укажите место или ориентир", "tg": "Ҷой ё нишонаро нишон диҳед", "en": "Enter a place or landmark"},
    "e_limit": {"ru": "Лимит участников: от 1 до 1000", "tg": "Ҳадди иштирокчиён: аз 1 то 1000", "en": "Participant limit: 1 to 1000"},
    "e_pending": {
        "ru": "У вас уже {n} события на рассмотрении. Дождитесь решения админа.",
        "tg": "Шумо аллакай {n} чорабинӣ дар баррасӣ доред. Қарори админро интизор шавед.",
        "en": "You already have {n} events awaiting review. Please wait for an admin decision.",
    },
    "e_notfound": {"ru": "Событие не найдено", "tg": "Чорабинӣ ёфт нашуд", "en": "Event not found"},
    "e_closed": {"ru": "Запись на это событие закрыта", "tg": "Сабт ба ин чорабинӣ баста шудааст", "en": "Sign-up for this event is closed"},
    "e_started": {"ru": "Событие уже началось", "tg": "Чорабинӣ аллакай оғоз шудааст", "en": "The event has already started"},
    "e_full": {"ru": "Все места заняты", "tg": "Ҳамаи ҷойҳо банд аст", "en": "No spots left"},
    "e_support_empty": {"ru": "Введите сообщение", "tg": "Паёмро нависед", "en": "Enter a message"},
    "e_support_rate": {"ru": "Слишком много сообщений. Попробуйте позже.", "tg": "Паёмҳо аз ҳад зиёд аст. Баъдтар кӯшиш кунед.", "en": "Too many messages. Please try later."},
}


def norm_lang(code):
    c = (code or "").strip().lower()[:2]
    return c if c in LANGS else None


def tr(lang, key, **kw):
    d = TXT[key]
    text = d.get(lang) or d["ru"]
    return text.format(**kw) if kw else text


def req_lang(x_lang) -> str:
    return norm_lang(x_lang) or "ru"


# ---------------------------------------------------------------- FastAPI
@asynccontextmanager
async def lifespan(_: FastAPI):
    init_db()
    polling_task = asyncio.create_task(start_telegram_bot())
    names_task = asyncio.create_task(backfill_names())
    reminders_task = asyncio.create_task(reminders_loop())
    yield
    polling_task.cancel()
    names_task.cancel()
    reminders_task.cancel()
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
    # язык: сохранённый, иначе по настройкам Telegram (tg / en / иначе русский)
    lang = await asyncio.to_thread(db_get_lang, fu.id)
    if lang is None:
        guess = norm_lang(fu.language_code)
        if guess:
            await asyncio.to_thread(db_set_lang, fu.id, guess, True)
        lang = guess or "ru"
    name = html.escape(message.from_user.first_name or "друг")
    text = tr(lang, "welcome", name=name)
    rows = []
    if WEBAPP_URL.startswith("https://"):
        rows.append([InlineKeyboardButton(text=tr(lang, "btn_open"), web_app=WebAppInfo(url=WEBAPP_URL))])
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


@dp.message(Command("language"))
async def cmd_language(message: types.Message):
    kb = InlineKeyboardMarkup(inline_keyboard=[[
        InlineKeyboardButton(text="Русский", callback_data="lang:ru"),
        InlineKeyboardButton(text="Тоҷикӣ", callback_data="lang:tg"),
        InlineKeyboardButton(text="English", callback_data="lang:en"),
    ]])
    await message.answer("🌐 Выберите язык / Забонро интихоб кунед / Choose your language:", reply_markup=kb)


@dp.callback_query(F.data.regexp(r"^lang:(ru|tg|en)$"))
async def handle_lang(callback: types.CallbackQuery):
    lang = callback.data.split(":")[1]
    await asyncio.to_thread(db_set_lang, callback.from_user.id, lang)
    try:
        await callback.message.edit_text(tr(lang, "lang_set"))
    except Exception:
        pass
    await callback.answer(tr(lang, "lang_set"))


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
    photo: Optional[UploadFile] = File(None),
    x_lang: str = Header("", alias="X-Lang"),
):
    lang = req_lang(x_lang)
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
        raise HTTPException(401, tr(lang, "e_auth"))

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

    # --- фото (для «Добрых дел» необязательно)
    if photo is None and action_type != "Добрые дела":
        raise HTTPException(400, tr(lang, "e_photo_need"))
    file_path = await save_photo(photo, lang) if photo else None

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
                if file_path:
                    msg = await bot.send_photo(
                        chat_id=admin_id, photo=FSInputFile(file_path), caption=caption,
                        parse_mode="HTML", reply_markup=keyboard,
                    )
                else:
                    msg = await bot.send_message(
                        chat_id=admin_id, text=caption, parse_mode="HTML", reply_markup=keyboard,
                    )
                await asyncio.to_thread(db_save_admin_message, report_id, admin_id, msg.message_id)
            except Exception:
                log.exception("Не удалось отправить отчёт админу %s (%s)", label, admin_id)
    except Exception:
        log.exception("Не удалось подготовить отчёт для администраторов")

    return {"status": "success", "report_id": report_id}


async def save_photo(photo: UploadFile, lang: str) -> str:
    ext = ALLOWED_IMAGE_TYPES.get(photo.content_type)
    if not ext:
        raise HTTPException(400, tr(lang, "e_photo_type"))
    content = await photo.read()
    if len(content) > MAX_PHOTO_SIZE:
        raise HTTPException(413, tr(lang, "e_photo_size"))
    os.makedirs(UPLOAD_DIR, exist_ok=True)
    path = os.path.join(UPLOAD_DIR, f"{uuid.uuid4().hex}{ext}")
    with open(path, "wb") as f:
        f.write(content)
    return path


# ---------------------------------------------------------------- отметки на карте
MARK_TITLES = {"bin": "🗑 Место для нового бака", "problem": "⚠️ Эко-проблема"}


def db_add_mark(user_id, kind, lat, lon, comment, photo_path):
    """Возвращает номер отметки или None, если превышен лимит (5 в час)."""
    with closing(db()) as conn, conn:
        conn.execute("BEGIN IMMEDIATE")
        cnt = conn.execute(
            "SELECT COUNT(*) FROM marks WHERE user_id = ? AND created_at >= datetime('now', '-1 hour')",
            (user_id,),
        ).fetchone()[0]
        if cnt >= 5:
            return None
        return conn.execute(
            "INSERT INTO marks (user_id, kind, latitude, longitude, comment, photo_path) VALUES (?, ?, ?, ?, ?, ?)",
            (user_id, kind, lat, lon, comment, photo_path),
        ).lastrowid


@app.post("/api/mark")
async def api_mark(
    kind: str = Form(...),
    latitude: float = Form(...),
    longitude: float = Form(...),
    comment: str = Form(""),
    init_data: str = Form(""),
    photo: Optional[UploadFile] = File(None),
    x_lang: str = Header("", alias="X-Lang"),
):
    lang = req_lang(x_lang)
    user_id, tg_user = identify(init_data, lang)
    if kind not in MARK_TITLES or not (40.20 <= latitude <= 40.38 and 69.50 <= longitude <= 69.75):
        raise HTTPException(400, tr(lang, "e_point"))
    comment = comment.strip()[:500]
    path = await save_photo(photo, lang) if photo else None
    mark_id = await asyncio.to_thread(db_add_mark, user_id, kind, latitude, longitude, comment, path)
    if mark_id is None:
        raise HTTPException(429, tr(lang, "e_support_rate"))

    who = html.escape(tg_user.get("username") or tg_user.get("first_name") or "—")
    text = (f"<b>{MARK_TITLES[kind]} · отметка #{mark_id}</b>\n"
            f"👤 {who} (ID: <code>{user_id}</code>)\n"
            f"📍 <code>{latitude:.6f}, {longitude:.6f}</code>\n"
            f"💬 {html.escape(comment) or 'без комментария'}")
    delivered = 0
    for admin_id, label in ADMINS.items():
        try:
            await bot.send_location(chat_id=admin_id, latitude=latitude, longitude=longitude)
            if path:
                await bot.send_photo(chat_id=admin_id, photo=FSInputFile(path), caption=text, parse_mode="HTML")
            else:
                await bot.send_message(chat_id=admin_id, text=text, parse_mode="HTML")
            delivered += 1
        except Exception:
            log.exception("Не удалось отправить отметку админу %s", label)
    return {"status": "ok", "delivered": delivered}


# ---------------------------------------------------------------- воздух и погода (aqicn.org)
AQICN_TOKEN = os.getenv("AQICN_TOKEN", "").strip()   # только из переменных Railway
AIR_BOUNDS = "40.23,69.55,40.34,69.72"               # Худжанд
AIR_TTL = 30 * 60
AIR_MAX_AGE_HOURS = 6                                 # старее — не показываем
_air = {"data": None, "until": 0.0}
_air_lock = asyncio.Lock()


def air_score(aqi: float) -> int:
    """AQI 0 -> 100, AQI 300 и выше -> 0."""
    return max(0, min(100, round(100 - aqi / 3)))


async def fetch_air() -> dict:
    stations, weather = [], {"t": [], "h": [], "w": []}
    async with aiohttp.ClientSession(timeout=aiohttp.ClientTimeout(total=15)) as s:
        async with s.get("https://api.waqi.info/v2/map/bounds",
                         params={"latlng": AIR_BOUNDS, "networks": "all", "token": AQICN_TOKEN}) as r:
            res = await r.json(content_type=None)
        if res.get("status") != "ok":
            raise RuntimeError("aqicn отклонил запрос")
        for item in res["data"]:
            try:
                aqi = float(item["aqi"])
                when = datetime.fromisoformat(item["station"]["time"].replace("Z", "+00:00"))
                if datetime.now(timezone.utc) - when > timedelta(hours=AIR_MAX_AGE_HOURS):
                    continue
                uid = int(item["uid"])
                stations.append({"name": item["station"]["name"], "lat": item["lat"], "lon": item["lon"],
                                 "score": air_score(aqi), "uid": uid, "when": when})
            except (KeyError, TypeError, ValueError):
                continue
        for st in stations:
            uid = st.pop("uid")
            key = f"A{-uid}" if uid < 0 else f"@{uid}"
            try:
                async with s.get(f"https://api.waqi.info/feed/{key}/", params={"token": AQICN_TOKEN}) as r:
                    iaqi = (await r.json(content_type=None))["data"]["iaqi"]
                for k in weather:
                    if k in iaqi:
                        weather[k].append(float(iaqi[k]["v"]))
            except Exception as e:  # текст ошибки не пишем: в нём может быть токен
                log.warning("Погода станции %s не получена (%s)", key, type(e).__name__)
    updated = None
    if stations:
        newest = max(st["when"] for st in stations)
        updated = (newest.astimezone(timezone.utc) + timedelta(hours=EVENT_TZ_HOURS)).strftime("%d.%m %H:%M")
    for st in stations:
        st.pop("when")
    avg = lambda v: round(sum(v) / len(v), 1) if v else None
    return {
        "score": round(avg([st["score"] for st in stations])) if stations else None,
        "temp": avg(weather["t"]), "humidity": avg(weather["h"]), "wind": avg(weather["w"]),
        "updated": updated, "stations": stations,
    }


@app.get("/api/air")
async def api_air():
    empty = {"score": None, "temp": None, "humidity": None, "wind": None, "updated": None, "stations": []}
    if not AQICN_TOKEN:
        return empty
    async with _air_lock:
        if time.time() >= _air["until"]:
            try:
                _air["data"] = await fetch_air()
                _air["until"] = time.time() + AIR_TTL
            except Exception as e:
                log.warning("Данные aqicn не получены (%s)", type(e).__name__)
                _air["data"] = None
                _air["until"] = time.time() + 300
    return _air["data"] or empty


@app.get("/api/user/{user_id}")
async def api_get_user(user_id: int):
    return await asyncio.to_thread(db_get_user, user_id)


@app.get("/api/leaderboard")
async def api_get_leaderboard(lang: str = "ru"):
    lang = req_lang(lang)
    rows = await asyncio.to_thread(db_leaderboard)
    result = []
    for rank, (user_id, first_name, points, hidden) in enumerate(rows, start=1):
        # в топе — имя из Telegram; скрытым и тем, у кого имени нет, — безликий ник
        name = (first_name or "").strip()[:24]
        if hidden or not name:
            name = f"{tr(lang, 'anon')} #{str(user_id)[-4:]}"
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
        user_key, user_fmt = "report_ok", {"id": report_id, "points": points}
        await callback.answer("✅ Отчёт одобрен, баллы зачислены!")
    else:
        note = f"\n\n<b>❌ ОТКЛОНЕНО админом {moderator}.</b>"
        user_key, user_fmt = "report_no", {"id": report_id}
        await callback.answer("❌ Отчёт отклонён.")

    # html_text сохраняет форматирование исходной подписи; подпись у обоих админов одинакова
    has_photo = bool(callback.message.photo)
    base = callback.message.html_text
    targets = await asyncio.to_thread(db_get_admin_messages, report_id)
    targets = set(targets) | {(callback.message.chat.id, callback.message.message_id)}
    for chat_id, message_id in targets:
        try:
            edit = bot.edit_message_caption if has_photo else bot.edit_message_text
            body = {"caption" if has_photo else "text": base + note}
            await edit(chat_id=chat_id, message_id=message_id, parse_mode="HTML",
                       reply_markup=None, **body)
        except Exception:
            log.exception("Не удалось обновить сообщение у админа %s", chat_id)

    await notify_users([user_id], "reports", user_key, **user_fmt)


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
        [_btn("📅 События", "adm:evs:0")],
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
    if c.get("hidden_self") and not c.get("hidden"):
        hidden = "\n🙈 Скрылся из топа сам (в настройках)"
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

    label = ADMINS[callback.from_user.id]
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

    elif action == "evs":
        await state.clear()
        page = max(0, int(arg or 0))
        total, rows = await asyncio.to_thread(db_admin_events, page)
        text = (f"📅 <b>События</b> (всего: {total})\n"
                "⏳ на проверке · ✅ идёт набор · 🏁 завершено · ❌ отклонено")
        await _show(callback, text, events_list_kb(total, rows, page))

    elif action == "ev":
        await show_event_card(callback, int(arg))

    elif action in ("evok", "evno"):
        result, ev = await moderate_event(int(arg), action == "evok", label)
        if result == "not_found":
            await callback.answer("Событие не найдено", show_alert=True)
            return
        toast = ("⚠️ Уже обработано" if result == "processed"
                 else ("✅ Опубликовано" if action == "evok" else "❌ Отклонено"))
        await show_event_card(callback, int(arg))
        await callback.answer(toast)
        return

    elif action == "evfin":
        ev = await asyncio.to_thread(db_get_event, int(arg))
        if not ev:
            await callback.answer("Событие не найдено", show_alert=True)
            return
        text = (f"🏁 Завершить «{html.escape(ev['title'])}» и начислить по <b>+{ev['points']}</b> баллов "
                f"каждому из <b>{ev['participants']}</b> записавшихся?\n\nСделать это можно только один раз.")
        await _show(callback, text, InlineKeyboardMarkup(inline_keyboard=[
            [_btn("✅ Да, начислить", f"adm:evfinok:{ev['id']}")],
            [_btn("✖ Отмена", f"adm:ev:{ev['id']}")],
        ]))

    elif action == "evfinok":
        res = await asyncio.to_thread(db_finish_event, int(arg), label)
        if res is None:
            await callback.answer("Событие не найдено", show_alert=True)
            return
        if res[0] == "processed":
            await callback.answer("⚠️ Событие уже завершено или не опубликовано", show_alert=True)
            await show_event_card(callback, int(arg))
            return
        _, uids, points, title = res
        if uids and points:
            spawn(notify_users(uids, "events", "ev_done", title=html.escape(title), points=points))
        await show_event_card(callback, int(arg))
        await callback.answer(f"🏁 Готово: +{points} × {len(uids)}")
        return

    elif action == "evdel":
        ev = await asyncio.to_thread(db_get_event, int(arg))
        if not ev:
            await callback.answer("Событие не найдено", show_alert=True)
            return
        warn = ""
        if ev["status"] == "approved" and ev["participants"]:
            warn = f"\n{ev['participants']} записавшихся получат уведомление об отмене."
        await _show(callback, f"🗑 Удалить «{html.escape(ev['title'])}»?{warn}", InlineKeyboardMarkup(inline_keyboard=[
            [_btn("🗑 Да, удалить", f"adm:evdelok:{ev['id']}")],
            [_btn("✖ Отмена", f"adm:ev:{ev['id']}")],
        ]))

    elif action == "evdelok":
        res = await asyncio.to_thread(db_delete_event, int(arg))
        if res is None:
            await callback.answer("Событие уже удалено", show_alert=True)
        else:
            ev, uids = res
            if ev["status"] == "approved" and uids:
                spawn(notify_users(uids, "events", "ev_cancel", title=html.escape(ev["title"])))
            await callback.answer("🗑 Удалено")
        total, rows = await asyncio.to_thread(db_admin_events, 0)
        await _show(callback, f"📅 <b>События</b> (всего: {total})", events_list_kb(total, rows, 0))
        return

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

    # уведомление пользователю (на его языке, если включены уведомления об отчётах и баллах)
    await notify_users(
        [user_id], "reports", "pts_add" if applied > 0 else "pts_sub",
        n=abs(applied), total=new_points, reason_raw=html.escape(reason) if reason else "",
    )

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



# ================================================================ СОБЫТИЯ
EVENT_TZ_HOURS = int(os.getenv("EVENT_TZ_OFFSET_HOURS", "5"))  # Худжанд = UTC+5
EVENT_GRACE_HOURS = 3        # сколько часов после начала событие ещё считается «предстоящим»
MAX_PENDING_EVENTS = 3       # сколько своих событий человек может держать «на рассмотрении»

# категория -> награда (баллы начисляются участникам, когда админ завершает событие)
EVENT_CATEGORIES = {
    "Плогинг": 25,
    "Субботник": 15,
    "Посадка деревьев": 25,
    "Уборка берега": 25,
    "Полив и уход за растениями": 10,
    "Сбор вторсырья": 15,
    "Сбор пластика": 15,
    "Сбор макулатуры": 15,
    "Сбор батареек и электроники": 15,
    "Своп-вечеринка": 10,
    "Эко-лекция": 10,
    "Мастер-класс": 10,
    "Эко-квест": 10,
    "Эко-кинопоказ": 10,
    "Социальная акция": 15,
    "Встреча волонтёров": 10,
    "Другое": 10,
}

STATUS_LABEL = {
    "pending": "⏳ на рассмотрении",
    "approved": "✅ опубликовано",
    "finished": "🏁 завершено",
    "rejected": "❌ отклонено",
}
STATUS_ICON = {"pending": "⏳", "approved": "✅", "finished": "🏁", "rejected": "❌"}
EVENTS_PER_PAGE = 8


def now_local() -> datetime:
    return datetime.now(timezone.utc).replace(tzinfo=None) + timedelta(hours=EVENT_TZ_HOURS)


def ts(dt: datetime) -> str:
    return dt.strftime("%Y-%m-%d %H:%M")


def fmt_dt_ru(starts_at: str) -> str:
    try:
        return datetime.strptime(starts_at, "%Y-%m-%d %H:%M").strftime("%d.%m.%Y %H:%M")
    except ValueError:
        return starts_at


EVENT_SELECT = """
    SELECT e.id, e.category, e.title, e.starts_at, e.location, e.description,
           e.max_participants, e.points, e.official, e.status, e.creator_id, e.creator_name,
           (SELECT COUNT(*) FROM event_participants p WHERE p.event_id = e.id),
           EXISTS(SELECT 1 FROM event_participants p WHERE p.event_id = e.id AND p.user_id = :uid),
           e.moderator
    FROM events e
"""


def _event_dict(r) -> dict:
    return {
        "id": r[0], "category": r[1], "title": r[2], "starts_at": r[3], "location": r[4],
        "description": r[5] or "", "max_participants": r[6], "points": r[7] or 0,
        "official": bool(r[8]), "status": r[9], "creator_id": r[10], "creator_name": r[11],
        "participants": r[12], "joined": bool(r[13]), "moderator": r[14],
    }


def db_create_event(creator_id, creator_name, category, title, starts_at, location,
                    description, max_participants, points, official, status) -> int:
    with closing(db()) as conn, conn:
        cur = conn.execute(
            """
            INSERT INTO events (creator_id, creator_name, category, title, starts_at, location,
                                description, max_participants, points, official, status)
            VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
            """,
            (creator_id, creator_name, category, title, starts_at, location, description,
             max_participants, points, 1 if official else 0, status),
        )
        return cur.lastrowid


def db_count_pending_events(creator_id: int) -> int:
    with closing(db()) as conn:
        return conn.execute(
            "SELECT COUNT(*) FROM events WHERE creator_id = ? AND status = 'pending'", (creator_id,)
        ).fetchone()[0]


def db_get_event(event_id: int, user_id: int = 0):
    with closing(db()) as conn:
        r = conn.execute(EVENT_SELECT + " WHERE e.id = :id", {"uid": user_id, "id": event_id}).fetchone()
    return _event_dict(r) if r else None


def db_list_events(user_id: int, mode: str):
    cutoff = ts(now_local() - timedelta(hours=EVENT_GRACE_HOURS))
    with closing(db()) as conn:
        if mode == "mine":
            rows = conn.execute(
                EVENT_SELECT + """
                WHERE e.creator_id = :uid
                   OR (e.status IN ('approved', 'finished') AND EXISTS(
                        SELECT 1 FROM event_participants p WHERE p.event_id = e.id AND p.user_id = :uid))
                ORDER BY e.starts_at DESC LIMIT 50
                """,
                {"uid": user_id},
            ).fetchall()
        else:
            rows = conn.execute(
                EVENT_SELECT + """
                WHERE e.status = 'approved' AND e.starts_at >= :cutoff
                ORDER BY e.starts_at ASC LIMIT 100
                """,
                {"uid": user_id, "cutoff": cutoff},
            ).fetchall()
    out = []
    for r in rows:
        d = _event_dict(r)
        d["mine"] = d["creator_id"] == user_id
        for k in ("creator_id", "creator_name", "moderator"):   # лишнее наружу не отдаём
            d.pop(k)
        out.append(d)
    return out


def db_toggle_join(event_id: int, user_id: int, username: str, first_name: str):
    """Возвращает (результат, записан_ли, число_участников).
    результат: ok | not_found | closed | ended | full"""
    cutoff = ts(now_local() - timedelta(hours=EVENT_GRACE_HOURS))
    with closing(db()) as conn, conn:
        conn.execute("BEGIN IMMEDIATE")
        ev = conn.execute(
            "SELECT status, starts_at, max_participants FROM events WHERE id = ?", (event_id,)
        ).fetchone()
        if not ev:
            return "not_found", False, 0
        status, starts_at, max_p = ev
        if status != "approved":
            return "closed", False, 0
        already = conn.execute(
            "SELECT 1 FROM event_participants WHERE event_id = ? AND user_id = ?", (event_id, user_id)
        ).fetchone()
        if already:
            conn.execute(
                "DELETE FROM event_participants WHERE event_id = ? AND user_id = ?", (event_id, user_id)
            )
            joined = False
        else:
            if starts_at < cutoff:
                return "ended", False, 0
            count = conn.execute(
                "SELECT COUNT(*) FROM event_participants WHERE event_id = ?", (event_id,)
            ).fetchone()[0]
            if max_p and count >= max_p:
                return "full", False, count
            conn.execute(
                "INSERT OR IGNORE INTO users (user_id, username, points, first_name) VALUES (?, ?, 0, ?)",
                (user_id, username, first_name),
            )
            conn.execute(
                "INSERT INTO event_participants (event_id, user_id) VALUES (?, ?)", (event_id, user_id)
            )
            joined = True
        count = conn.execute(
            "SELECT COUNT(*) FROM event_participants WHERE event_id = ?", (event_id,)
        ).fetchone()[0]
        return "ok", joined, count


def db_set_event_status(event_id: int, new_status: str, moderator: str) -> bool:
    with closing(db()) as conn, conn:
        cur = conn.execute(
            "UPDATE events SET status = ?, moderator = ? WHERE id = ? AND status = 'pending'",
            (new_status, moderator, event_id),
        )
        return cur.rowcount > 0


def db_finish_event(event_id: int, admin_label: str):
    """Завершает событие и начисляет награду всем записавшимся (один раз).
    None — не найдено; ("processed",) — уже завершено/не опубликовано;
    ("ok", [user_id...], баллы, название) — готово."""
    with closing(db()) as conn, conn:
        conn.execute("BEGIN IMMEDIATE")
        ev = conn.execute(
            "SELECT status, points, title FROM events WHERE id = ?", (event_id,)
        ).fetchone()
        if not ev:
            return None
        if ev[0] != "approved":
            return ("processed",)
        points = ev[1] or 0
        uids = [r[0] for r in conn.execute(
            "SELECT user_id FROM event_participants WHERE event_id = ?", (event_id,)
        ).fetchall()]
        if points:
            for uid in uids:
                conn.execute(
                    """
                    INSERT INTO users (user_id, points) VALUES (?, ?)
                    ON CONFLICT(user_id) DO UPDATE SET points = COALESCE(points, 0) + ?
                    """,
                    (uid, points, points),
                )
                conn.execute(
                    "INSERT INTO points_log (user_id, delta, reason, admin_label) VALUES (?, ?, ?, ?)",
                    (uid, points, f"Событие #{event_id}", admin_label),
                )
        conn.execute("UPDATE events SET status = 'finished' WHERE id = ?", (event_id,))
        return ("ok", uids, points, ev[2])


def db_delete_event(event_id: int):
    """Удаляет событие. Возвращает (событие, [id участников]) или None."""
    ev = db_get_event(event_id)
    if not ev:
        return None
    with closing(db()) as conn, conn:
        uids = [r[0] for r in conn.execute(
            "SELECT user_id FROM event_participants WHERE event_id = ?", (event_id,)
        ).fetchall()]
        conn.execute("DELETE FROM event_participants WHERE event_id = ?", (event_id,))
        conn.execute("DELETE FROM event_messages WHERE event_id = ?", (event_id,))
        conn.execute("DELETE FROM events WHERE id = ?", (event_id,))
    return ev, uids


def db_event_participants(event_id: int, limit: int = 15):
    with closing(db()) as conn:
        return conn.execute(
            """
            SELECT p.user_id, u.username, u.first_name FROM event_participants p
            LEFT JOIN users u ON u.user_id = p.user_id
            WHERE p.event_id = ? ORDER BY p.joined_at LIMIT ?
            """,
            (event_id, limit),
        ).fetchall()


def db_admin_events(page: int):
    with closing(db()) as conn:
        total = conn.execute("SELECT COUNT(*) FROM events").fetchone()[0]
        rows = conn.execute(
            """
            SELECT e.id, e.category, e.title, e.starts_at, e.status,
                   (SELECT COUNT(*) FROM event_participants p WHERE p.event_id = e.id)
            FROM events e
            ORDER BY CASE e.status WHEN 'pending' THEN 0 WHEN 'approved' THEN 1 ELSE 2 END,
                     e.starts_at DESC
            LIMIT ? OFFSET ?
            """,
            (EVENTS_PER_PAGE, page * EVENTS_PER_PAGE),
        ).fetchall()
    return total, rows


def db_save_event_message(event_id: int, chat_id: int, message_id: int) -> None:
    with closing(db()) as conn, conn:
        conn.execute(
            "INSERT OR REPLACE INTO event_messages (event_id, chat_id, message_id) VALUES (?, ?, ?)",
            (event_id, chat_id, message_id),
        )


def db_get_event_messages(event_id: int):
    with closing(db()) as conn:
        return conn.execute(
            "SELECT chat_id, message_id FROM event_messages WHERE event_id = ?", (event_id,)
        ).fetchall()


# ---------------------------------------------------------------- события: API
class EventIn(BaseModel):
    title: str = ""
    category: str
    starts_at: str
    location: str
    description: str = ""
    max_participants: Optional[int] = None


def identify(init_data: str, lang: str = "ru"):
    """Кто делает запрос (по подписи Telegram). Возвращает (user_id, данные_пользователя)."""
    if not init_data:
        raise HTTPException(401, tr(lang, "e_auth"))
    tg_user, reason = verify_init_data(init_data)
    if not tg_user:
        raise HTTPException(401, f"Неверные данные Telegram: {reason}")
    return int(tg_user["id"]), tg_user


def parse_starts_at(value: str, lang: str = "ru") -> str:
    try:
        dt = datetime.strptime(value.strip().replace("T", " ")[:16], "%Y-%m-%d %H:%M")
    except ValueError:
        raise HTTPException(400, tr(lang, "e_date"))
    now = now_local()
    if dt <= now:
        raise HTTPException(400, tr(lang, "e_future"))
    if dt > now + timedelta(days=365):
        raise HTTPException(400, tr(lang, "e_year"))
    return ts(dt)


_bg_tasks: set = set()


def spawn(coro) -> None:
    """Фоновая задача (рассылки уведомлений), чтобы не задерживать ответ."""
    task = asyncio.create_task(coro)
    _bg_tasks.add(task)
    task.add_done_callback(_bg_tasks.discard)


async def notify_users(user_ids, kind: str, key: str, **fmt) -> None:
    """Сообщение пользователям на их языке. kind — тип уведомления (reports / events / reminders);
    у кого он выключен в настройках, тому не пишем."""
    for uid in user_ids:
        try:
            prefs = await asyncio.to_thread(db_prefs, uid)
            if kind and not prefs.get(f"notify_{kind}", True):
                continue
            lang = prefs["lang"] or "ru"
            kw = dict(fmt)
            if "reason_raw" in kw:                      # причина — отдельным подписанным куском
                raw = kw.pop("reason_raw")
                kw["reason"] = f"\n{tr(lang, 'reason')}: {raw}" if raw else ""
            await bot.send_message(chat_id=uid, text=tr(lang, key, **kw), parse_mode="HTML")
        except Exception as e:
            log.warning("Не удалось написать пользователю %s: %s", uid, e)
        await asyncio.sleep(0.05)


def event_admin_text(ev: dict, header: Optional[str] = None) -> str:
    limit = f"до {ev['max_participants']}" if ev["max_participants"] else "без лимита"
    head = header or f"📅 <b>Событие #{ev['id']}</b>"
    official = " · 🏛 официальное" if ev["official"] else ""
    return (
        f"{head}{official}\n\n"
        f"🏷 <b>{html.escape(ev['title'])}</b>\n"
        f"📌 Категория: {html.escape(ev['category'])}\n"
        f"🗓 Когда: {fmt_dt_ru(ev['starts_at'])}\n"
        f"📍 Место: {html.escape(ev['location'])}\n"
        f"👥 Участников: {limit}\n"
        f"🏅 Награда: +{ev['points']} баллов\n"
        f"👤 Автор: {html.escape(ev['creator_name'] or '—')} (ID: <code>{ev['creator_id']}</code>)\n"
        f"📝 Описание: {html.escape(ev['description']) if ev['description'] else 'нет'}"
    )


async def notify_admins_new_event(ev: dict) -> None:
    kb = InlineKeyboardMarkup(inline_keyboard=[[
        InlineKeyboardButton(text="✅ Одобрить", callback_data=f"evt:approve:{ev['id']}"),
        InlineKeyboardButton(text="❌ Отклонить", callback_data=f"evt:reject:{ev['id']}"),
    ]])
    text = event_admin_text(ev, header=f"📥 <b>Новое событие #{ev['id']}</b> — ждёт проверки")
    for admin_id, label in ADMINS.items():
        try:
            msg = await bot.send_message(chat_id=admin_id, text=text, parse_mode="HTML", reply_markup=kb)
            await asyncio.to_thread(db_save_event_message, ev["id"], admin_id, msg.message_id)
        except Exception:
            log.exception("Не удалось отправить событие админу %s (%s)", label, admin_id)


@app.get("/api/events")
async def api_events(filter: str = "upcoming", x_init_data: str = Header("", alias="X-Init-Data"),
                     x_lang: str = Header("", alias="X-Lang")):
    user_id, _ = identify(x_init_data, req_lang(x_lang))
    mode = "mine" if filter == "mine" else "upcoming"
    return await asyncio.to_thread(db_list_events, user_id, mode)


@app.post("/api/events")
async def api_create_event(body: EventIn, x_init_data: str = Header("", alias="X-Init-Data"),
                           x_lang: str = Header("", alias="X-Lang")):
    lang = req_lang(x_lang)
    user_id, tg_user = identify(x_init_data, lang)
    is_admin = user_id in ADMINS

    category = body.category.strip()
    if category not in EVENT_CATEGORIES:
        raise HTTPException(400, tr(lang, "e_category"))
    title = (body.title.strip() or category)[:60]
    location = body.location.strip()[:100]
    if not location:
        raise HTTPException(400, tr(lang, "e_location"))
    description = body.description.strip()[:500]
    max_p = body.max_participants
    if max_p is not None:
        if max_p == 0:
            max_p = None
        elif not 1 <= max_p <= 1000:
            raise HTTPException(400, tr(lang, "e_limit"))
    starts_at = parse_starts_at(body.starts_at, lang)

    if not is_admin and await asyncio.to_thread(db_count_pending_events, user_id) >= MAX_PENDING_EVENTS:
        raise HTTPException(429, tr(lang, "e_pending", n=MAX_PENDING_EVENTS))

    name = (tg_user.get("first_name") or tg_user.get("username") or "Эко Активист").strip()[:64]
    status = "approved" if is_admin else "pending"   # события админов публикуются сразу, как «Официальное»
    event_id = await asyncio.to_thread(
        db_create_event, user_id, name, category, title, starts_at, location, description,
        max_p, EVENT_CATEGORIES[category], is_admin, status,
    )
    if not is_admin:
        ev = await asyncio.to_thread(db_get_event, event_id)
        await notify_admins_new_event(ev)
    return {"status": status, "event_id": event_id}


@app.post("/api/events/{event_id}/toggle-join")
async def api_toggle_join(event_id: int, x_init_data: str = Header("", alias="X-Init-Data"),
                          x_lang: str = Header("", alias="X-Lang")):
    lang = req_lang(x_lang)
    user_id, tg_user = identify(x_init_data, lang)
    username = f"@{tg_user['username']}" if tg_user.get("username") else (tg_user.get("first_name") or "Активист")
    result, joined, count = await asyncio.to_thread(
        db_toggle_join, event_id, user_id, username, (tg_user.get("first_name") or "")[:64]
    )
    if result == "not_found":
        raise HTTPException(404, tr(lang, "e_notfound"))
    if result == "closed":
        raise HTTPException(409, tr(lang, "e_closed"))
    if result == "ended":
        raise HTTPException(409, tr(lang, "e_started"))
    if result == "full":
        raise HTTPException(409, tr(lang, "e_full"))
    return {"joined": joined, "participants": count}


# ---------------------------------------------------------------- события: модерация
async def moderate_event(event_id: int, approve: bool, moderator: str):
    """Одобрить/отклонить. Возвращает ('ok'|'processed'|'not_found', событие)."""
    ev = await asyncio.to_thread(db_get_event, event_id)
    if not ev:
        return "not_found", None
    ok = await asyncio.to_thread(
        db_set_event_status, event_id, "approved" if approve else "rejected", moderator
    )
    if not ok:
        return "processed", ev
    ev = await asyncio.to_thread(db_get_event, event_id)

    verdict = "✅ ОДОБРЕНО" if approve else "❌ ОТКЛОНЕНО"
    text = event_admin_text(ev) + f"\n\n<b>{verdict} админом {html.escape(moderator)}.</b>"
    for chat_id, message_id in await asyncio.to_thread(db_get_event_messages, event_id):
        try:
            await bot.edit_message_text(
                chat_id=chat_id, message_id=message_id, text=text, parse_mode="HTML", reply_markup=None
            )
        except Exception as e:
            log.warning("Не удалось обновить сообщение о событии у %s: %s", chat_id, e)

    title = html.escape(ev["title"])
    if approve:
        spawn(notify_users([ev["creator_id"]], "events", "ev_ok", title=title,
                           when=fmt_dt_ru(ev["starts_at"]), where=html.escape(ev["location"])))
    else:
        spawn(notify_users([ev["creator_id"]], "events", "ev_no", title=title))
    return "ok", ev


@dp.callback_query(F.data.regexp(r"^evt:(approve|reject):\d+$"))
async def handle_event_moderation(callback: types.CallbackQuery):
    moderator = ADMINS.get(callback.from_user.id)
    if moderator is None:
        await callback.answer("⛔ Нет доступа", show_alert=True)
        return
    _, action, event_id = callback.data.split(":")
    result, ev = await moderate_event(int(event_id), action == "approve", moderator)
    if result == "not_found":
        await callback.answer("Событие не найдено (возможно, удалено)", show_alert=True)
        try:
            await callback.message.edit_reply_markup(reply_markup=None)
        except Exception:
            pass
    elif result == "processed":
        await callback.answer(f"⚠️ Уже обработано ({STATUS_LABEL.get(ev['status'], ev['status'])})", show_alert=True)
        try:
            await callback.message.edit_reply_markup(reply_markup=None)
        except Exception:
            pass
    else:
        await callback.answer("✅ Опубликовано" if action == "approve" else "❌ Отклонено")


# ---------------------------------------------------------------- события: админ-панель
def events_list_kb(total: int, rows, page: int) -> InlineKeyboardMarkup:
    kb = []
    for eid, category, title, starts_at, status, cnt in rows:
        day = f"{starts_at[8:10]}.{starts_at[5:7]}"
        kb.append([_btn(f"{STATUS_ICON.get(status, '•')} {title[:18]} · {day} · 👥{cnt}", f"adm:ev:{eid}")])
    pages = max(1, -(-total // EVENTS_PER_PAGE))
    nav = []
    if page > 0:
        nav.append(_btn("◀", f"adm:evs:{page - 1}"))
    nav.append(_btn(f"{page + 1}/{pages}", "adm:noop"))
    if page + 1 < pages:
        nav.append(_btn("▶", f"adm:evs:{page + 1}"))
    kb.append(nav)
    kb.append([_btn("⬅ В меню", "adm:menu")])
    return InlineKeyboardMarkup(inline_keyboard=kb)


def event_card_text(ev: dict, participants) -> str:
    head = f"📅 <b>Событие #{ev['id']}</b> · {STATUS_LABEL.get(ev['status'], ev['status'])}"
    text = event_admin_text(ev, header=head)
    if not participants:
        return text + "\n\n👥 Записавшихся пока нет."
    names = ", ".join(_name(u, f, i) for i, u, f in participants)
    more = ev["participants"] - len(participants)
    return text + f"\n\n👥 Записались ({ev['participants']}): {names}" + (f" и ещё {more}" if more > 0 else "")


def event_card_kb(ev: dict) -> InlineKeyboardMarkup:
    eid = ev["id"]
    rows = []
    if ev["status"] == "pending":
        rows.append([_btn("✅ Одобрить", f"adm:evok:{eid}"), _btn("❌ Отклонить", f"adm:evno:{eid}")])
    if ev["status"] == "approved":
        rows.append([_btn(f"🏁 Завершить и начислить +{ev['points']}", f"adm:evfin:{eid}")])
    rows.append([_btn("🗑 Удалить", f"adm:evdel:{eid}")])
    rows.append([_btn("⬅ К списку", "adm:evs:0"), _btn("🏠 Меню", "adm:menu")])
    return InlineKeyboardMarkup(inline_keyboard=rows)


async def show_event_card(callback: types.CallbackQuery, event_id: int) -> None:
    ev = await asyncio.to_thread(db_get_event, event_id)
    if not ev:
        await callback.answer("Событие не найдено", show_alert=True)
        return
    participants = await asyncio.to_thread(db_event_participants, event_id, 15)
    await _show(callback, event_card_text(ev, participants), event_card_kb(ev))



# ================================================================ НАСТРОЙКИ, ОБРАЩЕНИЯ, НАПОМИНАНИЯ
class SettingsIn(BaseModel):
    lang: Optional[str] = None
    notify_reports: Optional[bool] = None
    notify_events: Optional[bool] = None
    notify_reminders: Optional[bool] = None
    hide_in_top: Optional[bool] = None


class SupportIn(BaseModel):
    text: str


@app.get("/api/settings")
async def api_get_settings(x_init_data: str = Header("", alias="X-Init-Data"),
                           x_lang: str = Header("", alias="X-Lang")):
    user_id, _ = identify(x_init_data, req_lang(x_lang))
    return await asyncio.to_thread(db_prefs, user_id)


@app.post("/api/settings")
async def api_update_settings(body: SettingsIn, x_init_data: str = Header("", alias="X-Init-Data"),
                              x_lang: str = Header("", alias="X-Lang")):
    user_id, tg_user = identify(x_init_data, req_lang(x_lang))
    changes = {k: v for k, v in body.dict().items() if v is not None}
    if "lang" in changes and changes["lang"] not in LANGS:
        changes.pop("lang")
    username = f"@{tg_user['username']}" if tg_user.get("username") else (tg_user.get("first_name") or "Активист")
    return await asyncio.to_thread(
        db_update_prefs, user_id, username, (tg_user.get("first_name") or "")[:64], changes
    )


@app.post("/api/support")
async def api_support(body: SupportIn, x_init_data: str = Header("", alias="X-Init-Data"),
                      x_lang: str = Header("", alias="X-Lang")):
    lang = req_lang(x_lang)
    user_id, tg_user = identify(x_init_data, lang)
    text = body.text.strip()[:1000]
    if not text:
        raise HTTPException(400, tr(lang, "e_support_empty"))
    if await asyncio.to_thread(db_support_count_last_hour, user_id) >= 5:
        raise HTTPException(429, tr(lang, "e_support_rate"))
    await asyncio.to_thread(db_support_add, user_id, text)

    who = html.escape(tg_user.get("first_name") or "—")
    uname = f" (@{html.escape(tg_user['username'])})" if tg_user.get("username") else ""
    msg = (
        f"📩 <b>Сообщение от пользователя</b>\n"
        f"👤 {who}{uname} · ID <code>{user_id}</code> · язык: {lang}\n\n"
        f"{html.escape(text)}\n\n"
        "↩️ <i>Чтобы ответить, нажмите «Ответить» (reply) на это сообщение.</i>"
    )
    delivered = 0
    for admin_id, label in ADMINS.items():
        try:
            sent_msg = await bot.send_message(chat_id=admin_id, text=msg, parse_mode="HTML")
            await asyncio.to_thread(db_support_link, admin_id, sent_msg.message_id, user_id)
            delivered += 1
        except Exception:
            log.exception("Не удалось отправить обращение админу %s (%s)", label, admin_id)
    return {"status": "ok", "delivered": delivered}


@dp.message(F.reply_to_message, F.text)
async def admin_support_reply(message: types.Message):
    """Админ отвечает (reply) на обращение — бот пересылает ответ пользователю."""
    label = ADMINS.get(message.from_user.id)
    if label is None:
        return
    user_id = await asyncio.to_thread(db_support_target, message.chat.id, message.reply_to_message.message_id)
    if user_id is None:
        return                                   # обычный reply, не к обращению
    lang = (await asyncio.to_thread(db_prefs, user_id))["lang"] or "ru"
    try:
        await bot.send_message(
            chat_id=user_id, text=tr(lang, "support_reply", text=html.escape(message.text[:3000])), parse_mode="HTML"
        )
    except Exception as e:
        log.warning("Не удалось отправить ответ пользователю %s: %s", user_id, e)
        await message.reply("⚠️ Не удалось доставить ответ (пользователь мог заблокировать бота).")
        return
    await message.reply("✅ Ответ отправлен пользователю.")
    for other_id in ADMINS:
        if other_id != message.from_user.id:
            try:
                await bot.send_message(
                    chat_id=other_id,
                    text=f"ℹ️ Админ <b>{label}</b> ответил пользователю <code>{user_id}</code>:\n{html.escape(message.text[:500])}",
                    parse_mode="HTML",
                )
            except Exception as e:
                log.warning("Не удалось уведомить админа %s: %s", other_id, e)


# --- напоминания о событиях (за сутки и за час), раз в 5 минут
def db_due_reminders():
    """События, до которых осталось ~24 ч или ~1 ч, и записавшиеся, которым ещё не напоминали."""
    now = now_local()
    windows = {
        "day": (now + timedelta(hours=23, minutes=30), now + timedelta(hours=24)),
        "hour": (now + timedelta(minutes=30), now + timedelta(hours=1)),
    }
    out = []
    with closing(db()) as conn:
        for kind, (lo, hi) in windows.items():
            rows = conn.execute(
                """
                SELECT e.id, e.title, e.starts_at, e.location, p.user_id
                FROM events e JOIN event_participants p ON p.event_id = e.id
                WHERE e.status = 'approved' AND e.starts_at > ? AND e.starts_at <= ?
                  AND NOT EXISTS (SELECT 1 FROM event_reminders r
                                  WHERE r.event_id = e.id AND r.user_id = p.user_id AND r.kind = ?)
                """,
                (ts(lo), ts(hi), kind),
            ).fetchall()
            out += [(kind, *r) for r in rows]
    return out


def db_mark_reminded(event_id: int, user_id: int, kind: str) -> None:
    with closing(db()) as conn, conn:
        conn.execute(
            "INSERT OR IGNORE INTO event_reminders (event_id, user_id, kind) VALUES (?, ?, ?)",
            (event_id, user_id, kind),
        )


async def reminders_loop() -> None:
    await asyncio.sleep(20)
    while True:
        try:
            for kind, event_id, title, starts_at, location, user_id in await asyncio.to_thread(db_due_reminders):
                await asyncio.to_thread(db_mark_reminded, event_id, user_id, kind)   # сначала отмечаем — без дублей
                await notify_users(
                    [user_id], "reminders", "rem_day" if kind == "day" else "rem_hour",
                    title=html.escape(title), when=fmt_dt_ru(starts_at), where=html.escape(location),
                )
        except asyncio.CancelledError:
            raise
        except Exception:
            log.exception("Ошибка в цикле напоминаний")
        await asyncio.sleep(300)



if __name__ == "__main__":
    uvicorn.run(app, host="0.0.0.0", port=int(os.getenv("PORT", 8080)))
