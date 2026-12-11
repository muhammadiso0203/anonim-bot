"""SQLite bazasi: foydalanuvchilar, xabarlar, bloklar."""
from __future__ import annotations

import secrets
import string
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Optional

import aiosqlite

import config

_CODE_ALPHABET = string.ascii_lowercase + string.digits
_db: Optional[aiosqlite.Connection] = None

SCHEMA = """
CREATE TABLE IF NOT EXISTS users (
    user_id        INTEGER PRIMARY KEY,
    code           TEXT    NOT NULL UNIQUE,
    username       TEXT,
    first_name     TEXT,
    lang           TEXT    NOT NULL DEFAULT 'uz',
    lang_chosen    INTEGER NOT NULL DEFAULT 0,
    accepting      INTEGER NOT NULL DEFAULT 1,
    stopped_bot    INTEGER NOT NULL DEFAULT 0,
    banned         INTEGER NOT NULL DEFAULT 0,
    premium_until  TEXT,
    open_mode      INTEGER NOT NULL DEFAULT 1,
    ban_reason     TEXT,
    created_at     TEXT    NOT NULL,
    last_active    TEXT    NOT NULL
);

CREATE TABLE IF NOT EXISTS messages (
    id          INTEGER PRIMARY KEY AUTOINCREMENT,
    sender_id   INTEGER NOT NULL,
    receiver_id INTEGER NOT NULL,
    parent_id   INTEGER,
    kind        TEXT    NOT NULL DEFAULT 'anon',
    content     TEXT    NOT NULL DEFAULT 'text',
    body         TEXT,
    reported     INTEGER NOT NULL DEFAULT 0,
    signed       INTEGER NOT NULL DEFAULT 0,
    dest_msg_id  INTEGER,
    dest_msg_id2 INTEGER,
    created_at  TEXT    NOT NULL
);
CREATE INDEX IF NOT EXISTS idx_msg_receiver ON messages(receiver_id);
CREATE INDEX IF NOT EXISTS idx_msg_sender   ON messages(sender_id);
CREATE INDEX IF NOT EXISTS idx_msg_dest     ON messages(receiver_id, dest_msg_id);

CREATE TABLE IF NOT EXISTS aliases (
    receiver_id INTEGER NOT NULL,
    sender_id   INTEGER NOT NULL,
    num         INTEGER NOT NULL,
    created_at  TEXT    NOT NULL,
    PRIMARY KEY (receiver_id, sender_id)
);
CREATE INDEX IF NOT EXISTS idx_alias_num ON aliases(receiver_id, num);

CREATE TABLE IF NOT EXISTS channels (
    chat_id     INTEGER PRIMARY KEY,
    title       TEXT,
    username    TEXT,
    invite_link TEXT,
    added_by    INTEGER,
    created_at  TEXT NOT NULL
);

CREATE TABLE IF NOT EXISTS payments (
    id          INTEGER PRIMARY KEY AUTOINCREMENT,
    user_id     INTEGER NOT NULL,
    stars       INTEGER NOT NULL,
    days        INTEGER NOT NULL,
    charge_id   TEXT,
    created_at  TEXT NOT NULL
);
CREATE INDEX IF NOT EXISTS idx_pay_user ON payments(user_id);

CREATE TABLE IF NOT EXISTS settings (
    key   TEXT PRIMARY KEY,
    value TEXT NOT NULL
);

CREATE TABLE IF NOT EXISTS admins (
    user_id    INTEGER PRIMARY KEY,
    added_by   INTEGER,
    created_at TEXT NOT NULL
);

CREATE TABLE IF NOT EXISTS link_views (
    id         INTEGER PRIMARY KEY AUTOINCREMENT,
    owner_id   INTEGER NOT NULL,
    visitor_id INTEGER NOT NULL,
    created_at TEXT    NOT NULL
);
CREATE INDEX IF NOT EXISTS idx_views_owner ON link_views(owner_id);

CREATE TABLE IF NOT EXISTS blocks (
    owner_id   INTEGER NOT NULL,
    blocked_id INTEGER NOT NULL,
    created_at TEXT    NOT NULL,
    PRIMARY KEY (owner_id, blocked_id)
);
"""


def _now() -> str:
    return datetime.now(timezone.utc).isoformat(timespec="seconds")


def db() -> aiosqlite.Connection:
    if _db is None:
        raise RuntimeError("Baza ishga tushirilmagan. init_db() ni chaqiring.")
    return _db


async def init_db(path: Path) -> None:
    global _db
    _db = await aiosqlite.connect(path)
    _db.row_factory = aiosqlite.Row
    await _db.execute("PRAGMA journal_mode=WAL")
    await _db.execute("PRAGMA foreign_keys=ON")
    await _db.executescript(SCHEMA)
    await _db.commit()
    await _migrate()


async def _migrate() -> None:
    """Eski bazaga yangi ustunlarni qo'shadi (ma'lumot yo'qolmaydi)."""
    cur = await db().execute("PRAGMA table_info(messages)")
    cols = {row["name"] for row in await cur.fetchall()}
    if "dest_msg_id2" not in cols:
        await db().execute("ALTER TABLE messages ADD COLUMN dest_msg_id2 INTEGER")
    if "body" not in cols:
        await db().execute("ALTER TABLE messages ADD COLUMN body TEXT")
    if "reported" not in cols:
        await db().execute(
            "ALTER TABLE messages ADD COLUMN reported INTEGER NOT NULL DEFAULT 0"
        )
    if "signed" not in cols:
        # 1 — yozuvchi ismi ko'rinishini bilib yozgan (ogohlantirish satri
        # ko'rsatilgan). Faqat shunday xabarlarning muallifi oshkor bo'ladi.
        await db().execute(
            "ALTER TABLE messages ADD COLUMN signed INTEGER NOT NULL DEFAULT 0"
        )

    cur = await db().execute("PRAGMA table_info(users)")
    cols = {row["name"] for row in await cur.fetchall()}
    if "lang_chosen" not in cols:
        await db().execute(
            "ALTER TABLE users ADD COLUMN lang_chosen INTEGER NOT NULL DEFAULT 0"
        )
    if "banned" not in cols:
        await db().execute(
            "ALTER TABLE users ADD COLUMN banned INTEGER NOT NULL DEFAULT 0"
        )
    if "ban_reason" not in cols:
        await db().execute("ALTER TABLE users ADD COLUMN ban_reason TEXT")
    if "premium_until" not in cols:
        await db().execute("ALTER TABLE users ADD COLUMN premium_until TEXT")
    if "open_mode" not in cols:
        await db().execute(
            "ALTER TABLE users ADD COLUMN open_mode INTEGER NOT NULL DEFAULT 1"
        )
    await db().commit()


async def close_db() -> None:
    global _db
    if _db is not None:
        await _db.close()
        _db = None


# ---------------------------------------------------------------- users

async def _unique_code() -> str:
    while True:
        code = "".join(secrets.choice(_CODE_ALPHABET) for _ in range(8))
        cur = await db().execute("SELECT 1 FROM users WHERE code = ?", (code,))
        if await cur.fetchone() is None:
            return code


async def get_user(user_id: int) -> Optional[aiosqlite.Row]:
    cur = await db().execute("SELECT * FROM users WHERE user_id = ?", (user_id,))
    return await cur.fetchone()


async def get_user_by_code(code: str) -> Optional[aiosqlite.Row]:
    cur = await db().execute("SELECT * FROM users WHERE code = ?", (code.lower(),))
    return await cur.fetchone()


async def resolve_target(payload: str) -> Optional[aiosqlite.Row]:
    """Deep-link payload: kod yoki user_id bo'lishi mumkin."""
    payload = (payload or "").strip()
    if not payload:
        return None
    user = await get_user_by_code(payload)
    if user is not None:
        return user
    if payload.isdigit():
        return await get_user(int(payload))
    return None


async def ensure_user(
    user_id: int,
    username: Optional[str] = None,
    first_name: Optional[str] = None,
    lang_hint: Optional[str] = None,
) -> aiosqlite.Row:
    """Foydalanuvchini yaratadi yoki ma'lumotlarini yangilaydi."""
    from app.locales import normalize_lang

    row = await get_user(user_id)
    now = _now()

    if config.AUTO_DETECT_LANG:
        start_lang = normalize_lang(lang_hint)
    else:
        start_lang = normalize_lang(config.DEFAULT_LANG_CODE)

    if row is None:
        await db().execute(
            "INSERT INTO users (user_id, code, username, first_name, lang,"
            " created_at, last_active) VALUES (?, ?, ?, ?, ?, ?, ?)",
            (user_id, await _unique_code(), username, first_name, start_lang, now, now),
        )
    else:
        await db().execute(
            "UPDATE users SET username = ?, first_name = ?, last_active = ?,"
            " stopped_bot = 0 WHERE user_id = ?",
            (username, first_name, now, user_id),
        )
        # Foydalanuvchi tilni o'zi tanlamagan bo'lsa — sozlamadagi tilga keltiramiz
        if not row["lang_chosen"] and row["lang"] != start_lang:
            await db().execute(
                "UPDATE users SET lang = ? WHERE user_id = ?", (start_lang, user_id)
            )
    await db().commit()
    row = await get_user(user_id)
    assert row is not None
    return row


async def regenerate_code(user_id: int) -> str:
    """/url — shaxsiy havolani yangilaydi, eskisi ishlamay qoladi."""
    code = await _unique_code()
    await db().execute("UPDATE users SET code = ? WHERE user_id = ?", (code, user_id))
    await db().commit()
    return code


async def add_link_view(owner_id: int, visitor_id: int) -> None:
    """Havola orqali o'tish (o'zi bosgani hisoblanmaydi)."""
    if owner_id == visitor_id:
        return
    await db().execute(
        "INSERT INTO link_views (owner_id, visitor_id, created_at) VALUES (?, ?, ?)",
        (owner_id, visitor_id, _now()),
    )
    await db().commit()


async def set_lang(user_id: int, lang: str) -> None:
    """Foydalanuvchi tilni o'zi tanladi — endi avtomatik o'zgarmaydi."""
    await db().execute(
        "UPDATE users SET lang = ?, lang_chosen = 1 WHERE user_id = ?", (lang, user_id)
    )
    await db().commit()


async def set_accepting(user_id: int, value: bool) -> None:
    await db().execute(
        "UPDATE users SET accepting = ? WHERE user_id = ?", (int(value), user_id)
    )
    await db().commit()


async def mark_stopped(user_id: int, value: bool = True) -> None:
    await db().execute(
        "UPDATE users SET stopped_bot = ? WHERE user_id = ?", (int(value), user_id)
    )
    await db().commit()


async def all_user_ids() -> list[int]:
    cur = await db().execute("SELECT user_id FROM users WHERE stopped_bot = 0")
    return [r["user_id"] for r in await cur.fetchall()]


# ------------------------------------------------------------- messages

async def add_message(
    sender_id: int,
    receiver_id: int,
    parent_id: Optional[int] = None,
    kind: str = "anon",
    content: str = "text",
    body: Optional[str] = None,
    dest_msg_id: Optional[int] = None,
    signed: bool = False,
) -> int:
    cur = await db().execute(
        "INSERT INTO messages (sender_id, receiver_id, parent_id, kind, content,"
        " body, dest_msg_id, signed, created_at)"
        " VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?)",
        (sender_id, receiver_id, parent_id, kind, content,
         (body or "")[:1000] or None, dest_msg_id, int(signed), _now()),
    )
    await db().commit()
    return int(cur.lastrowid)


async def set_dest_msg_id(
    message_row_id: int, dest_msg_id: int, dest_msg_id2: Optional[int] = None
) -> None:
    await db().execute(
        "UPDATE messages SET dest_msg_id = ?, dest_msg_id2 = ? WHERE id = ?",
        (dest_msg_id, dest_msg_id2, message_row_id),
    )
    await db().commit()


async def get_message_by_dest(receiver_id: int, dest_msg_id: int):
    """Foydalanuvchi «surib» javob berganda — qaysi xabarga javob berilyapti."""
    cur = await db().execute(
        "SELECT * FROM messages WHERE receiver_id = ?"
        " AND (dest_msg_id = ? OR dest_msg_id2 = ?) ORDER BY id DESC LIMIT 1",
        (receiver_id, dest_msg_id, dest_msg_id),
    )
    return await cur.fetchone()


async def get_message(message_row_id: int) -> Optional[aiosqlite.Row]:
    cur = await db().execute("SELECT * FROM messages WHERE id = ?", (message_row_id,))
    return await cur.fetchone()


# --------------------------------------------------------------- blocks

async def block_user(owner_id: int, blocked_id: int) -> None:
    await db().execute(
        "INSERT OR IGNORE INTO blocks (owner_id, blocked_id, created_at)"
        " VALUES (?, ?, ?)",
        (owner_id, blocked_id, _now()),
    )
    await db().commit()


async def unblock_user(owner_id: int, blocked_id: int) -> None:
    await db().execute(
        "DELETE FROM blocks WHERE owner_id = ? AND blocked_id = ?",
        (owner_id, blocked_id),
    )
    await db().commit()


async def is_blocked(owner_id: int, blocked_id: int) -> bool:
    cur = await db().execute(
        "SELECT 1 FROM blocks WHERE owner_id = ? AND blocked_id = ?",
        (owner_id, blocked_id),
    )
    return await cur.fetchone() is not None


async def blocked_list(owner_id: int) -> list[aiosqlite.Row]:
    cur = await db().execute(
        "SELECT b.blocked_id, b.created_at,"
        " (SELECT COUNT(*) FROM messages m WHERE m.sender_id = b.blocked_id"
        "   AND m.receiver_id = b.owner_id) AS msg_count"
        " FROM blocks b WHERE b.owner_id = ? ORDER BY b.created_at DESC",
        (owner_id,),
    )
    return list(await cur.fetchall())


async def mark_reported(message_row_id: int) -> bool:
    """Shikoyat qilingan deb belgilaydi. Avval qilingan bo'lsa — False."""
    cur = await db().execute(
        "SELECT reported FROM messages WHERE id = ?", (message_row_id,)
    )
    row = await cur.fetchone()
    if row is None or row["reported"]:
        return False
    await db().execute(
        "UPDATE messages SET reported = 1 WHERE id = ?", (message_row_id,)
    )
    await db().commit()
    return True


# ------------------------------------------------- broadcast qabul qiluvchilar

async def broadcast_targets(kind: int) -> list[int]:
    """0 — hammaga, 1 — faollarga (botni to'xtatmaganlarga), 2 — xabar olganlarga."""
    if kind == 2:
        sql = (
            "SELECT DISTINCT u.user_id FROM users u"
            " JOIN messages m ON m.receiver_id = u.user_id"
            " WHERE u.stopped_bot = 0 AND u.banned = 0"
        )
    elif kind == 1:
        sql = "SELECT user_id FROM users WHERE stopped_bot = 0 AND banned = 0"
    else:
        sql = "SELECT user_id FROM users WHERE banned = 0"
    cur = await db().execute(sql)
    return [int(r["user_id"]) for r in await cur.fetchall()]


async def broadcast_counts() -> dict[str, int]:
    return {
        "all": len(await broadcast_targets(0)),
        "active": len(await broadcast_targets(1)),
        "got": len(await broadcast_targets(2)),
    }


# -------------------------------------------------------------- premium

def _is_future(value: Optional[str]) -> bool:
    if not value:
        return False
    try:
        return datetime.fromisoformat(value) > datetime.now(timezone.utc)
    except ValueError:
        return False


async def is_premium(user_id: int) -> bool:
    cur = await db().execute(
        "SELECT premium_until FROM users WHERE user_id = ?", (user_id,)
    )
    row = await cur.fetchone()
    return bool(row) and _is_future(row["premium_until"])


def premium_active(row) -> bool:
    """Tayyor qatordan tekshirish (qo'shimcha so'rovsiz)."""
    try:
        return bool(row) and _is_future(row["premium_until"])
    except (KeyError, IndexError):
        return False


async def premium_until(user_id: int) -> Optional[str]:
    cur = await db().execute(
        "SELECT premium_until FROM users WHERE user_id = ?", (user_id,)
    )
    row = await cur.fetchone()
    return row["premium_until"] if row else None


async def grant_premium(user_id: int, days: int) -> str:
    """Obunani uzaytiradi. Faol bo'lsa — ustiga qo'shiladi."""
    from datetime import timedelta

    current = await premium_until(user_id)
    base = datetime.now(timezone.utc)
    if current and _is_future(current):
        try:
            base = datetime.fromisoformat(current)
        except ValueError:
            pass
    new_until = (base + timedelta(days=days)).isoformat(timespec="seconds")
    await db().execute(
        "UPDATE users SET premium_until = ? WHERE user_id = ?", (new_until, user_id)
    )
    await db().commit()
    return new_until


async def revoke_premium(user_id: int) -> None:
    await db().execute(
        "UPDATE users SET premium_until = NULL WHERE user_id = ?", (user_id,)
    )
    await db().commit()


async def set_open_mode(user_id: int, value: bool) -> None:
    """Premium egasi muallif ismini ko'rishni yoqadi/o'chiradi."""
    await db().execute(
        "UPDATE users SET open_mode = ? WHERE user_id = ?", (int(value), user_id)
    )
    await db().commit()


async def premium_rows() -> list:
    cur = await db().execute(
        "SELECT user_id, username, first_name, premium_until FROM users"
        " WHERE premium_until IS NOT NULL ORDER BY premium_until DESC"
    )
    return [r for r in await cur.fetchall() if _is_future(r["premium_until"])]


async def add_payment(
    user_id: int, stars: int, days: int, charge_id: Optional[str]
) -> None:
    await db().execute(
        "INSERT INTO payments (user_id, stars, days, charge_id, created_at)"
        " VALUES (?, ?, ?, ?, ?)",
        (user_id, stars, days, charge_id, _now()),
    )
    await db().commit()


async def payment_stats() -> dict[str, int]:
    today = datetime.now(timezone.utc).strftime("%Y-%m-%d")
    return {
        "count": await _scalar("SELECT COUNT(*) FROM payments"),
        "stars": await _scalar("SELECT COALESCE(SUM(stars), 0) FROM payments"),
        "today": await _scalar(
            "SELECT COUNT(*) FROM payments WHERE substr(created_at, 1, 10) = ?", (today,)
        ),
        "active": len(await premium_rows()),
    }


# ----------------------------------------------- butun botdan banlash

async def ban_user(user_id: int, reason: Optional[str] = None) -> None:
    await db().execute(
        "UPDATE users SET banned = 1, ban_reason = ? WHERE user_id = ?",
        (reason, user_id),
    )
    await db().commit()


async def unban_user(user_id: int) -> None:
    await db().execute(
        "UPDATE users SET banned = 0, ban_reason = NULL WHERE user_id = ?", (user_id,)
    )
    await db().commit()


async def is_banned(user_id: int) -> bool:
    cur = await db().execute(
        "SELECT 1 FROM users WHERE user_id = ? AND banned = 1", (user_id,)
    )
    return await cur.fetchone() is not None


async def banned_rows() -> list:
    cur = await db().execute(
        "SELECT user_id, username, first_name, ban_reason FROM users"
        " WHERE banned = 1 ORDER BY user_id"
    )
    return list(await cur.fetchall())


# ------------------------------------------------- majburiy obuna kanallari

async def add_channel(
    chat_id: int,
    title: Optional[str],
    username: Optional[str],
    invite_link: Optional[str],
    added_by: Optional[int],
) -> None:
    await db().execute(
        "INSERT INTO channels (chat_id, title, username, invite_link, added_by,"
        " created_at) VALUES (?, ?, ?, ?, ?, ?)"
        " ON CONFLICT(chat_id) DO UPDATE SET title = excluded.title,"
        " username = excluded.username, invite_link = excluded.invite_link",
        (chat_id, title, username, invite_link, added_by, _now()),
    )
    await db().commit()


async def remove_channel(chat_id: int) -> None:
    await db().execute("DELETE FROM channels WHERE chat_id = ?", (chat_id,))
    await db().commit()


async def channels() -> list:
    cur = await db().execute("SELECT * FROM channels ORDER BY created_at")
    return list(await cur.fetchall())


async def channels_count() -> int:
    return await _scalar("SELECT COUNT(*) FROM channels")


# ------------------------------------------------- kunlik statistika

async def daily_stats(days: int = 7) -> list[dict]:
    """Oxirgi N kun: sana, yangi foydalanuvchilar, xabarlar, havola o'tishlari."""
    from datetime import timedelta

    today = datetime.now(timezone.utc).date()
    out = []
    for back in range(days - 1, -1, -1):
        day = (today - timedelta(days=back)).strftime("%Y-%m-%d")
        out.append({
            "date": day,
            "users": await _scalar(
                "SELECT COUNT(*) FROM users WHERE substr(created_at, 1, 10) = ?", (day,)
            ),
            "messages": await _scalar(
                "SELECT COUNT(*) FROM messages WHERE substr(created_at, 1, 10) = ?", (day,)
            ),
            "views": await _scalar(
                "SELECT COUNT(*) FROM link_views WHERE substr(created_at, 1, 10) = ?", (day,)
            ),
        })
    return out


# ------------------------------------------------------ xabarlar ro'yxati

_MESSAGE_LIST_SQL = (
    "SELECT m.id, m.sender_id, m.receiver_id, m.kind, m.content, m.body,"
    " m.created_at, m.reported,"
    " su.first_name AS s_name, su.username AS s_username,"
    " ru.first_name AS r_name, ru.username AS r_username"
    " FROM messages m"
    " LEFT JOIN users su ON su.user_id = m.sender_id"
    " LEFT JOIN users ru ON ru.user_id = m.receiver_id"
    " ORDER BY m.id DESC"
)


async def messages_count() -> int:
    return await _scalar("SELECT COUNT(*) FROM messages")


async def messages_page(limit: int, offset: int) -> list:
    """Eng yangi xabarlar birinchi bo'lib, yuboruvchi va qabul qiluvchi bilan."""
    cur = await db().execute(_MESSAGE_LIST_SQL + " LIMIT ? OFFSET ?", (limit, offset))
    return list(await cur.fetchall())


# ------------------------------------------------- foydalanuvchilar ro'yxati

_USER_LIST_SQL = (
    "SELECT u.user_id, u.username, u.first_name, u.lang, u.accepting,"
    " u.stopped_bot, u.created_at, u.code,"
    " (SELECT COUNT(*) FROM messages m WHERE m.receiver_id = u.user_id) AS got,"
    " (SELECT COUNT(*) FROM messages m WHERE m.sender_id = u.user_id) AS sent"
    " FROM users u ORDER BY u.created_at DESC, u.user_id DESC"
)


async def users_count() -> int:
    return await _scalar("SELECT COUNT(*) FROM users")


async def users_page(limit: int, offset: int) -> list:
    """Yangi qo'shilganlar birinchi bo'lib."""
    cur = await db().execute(_USER_LIST_SQL + " LIMIT ? OFFSET ?", (limit, offset))
    return list(await cur.fetchall())


async def users_all() -> list:
    """CSV ga chiqarish uchun hammasi."""
    cur = await db().execute(_USER_LIST_SQL)
    return list(await cur.fetchall())


# ------------------------------------------------------------- settings

async def get_setting(key: str) -> Optional[str]:
    cur = await db().execute("SELECT value FROM settings WHERE key = ?", (key,))
    row = await cur.fetchone()
    return row["value"] if row else None


async def set_setting(key: str, value: Optional[str]) -> None:
    if value is None:
        await db().execute("DELETE FROM settings WHERE key = ?", (key,))
    else:
        await db().execute(
            "INSERT INTO settings (key, value) VALUES (?, ?)"
            " ON CONFLICT(key) DO UPDATE SET value = excluded.value",
            (key, value),
        )
    await db().commit()


async def settings_with_prefix(prefix: str) -> dict[str, str]:
    cur = await db().execute(
        "SELECT key, value FROM settings WHERE key LIKE ?", (prefix + "%",)
    )
    return {row["key"]: row["value"] for row in await cur.fetchall()}


# --------------------------------------------------------------- admins

async def add_admin(user_id: int, added_by: Optional[int] = None) -> None:
    await db().execute(
        "INSERT OR IGNORE INTO admins (user_id, added_by, created_at)"
        " VALUES (?, ?, ?)",
        (user_id, added_by, _now()),
    )
    await db().commit()


async def remove_admin(user_id: int) -> None:
    await db().execute("DELETE FROM admins WHERE user_id = ?", (user_id,))
    await db().commit()


async def is_db_admin(user_id: int) -> bool:
    cur = await db().execute("SELECT 1 FROM admins WHERE user_id = ?", (user_id,))
    return await cur.fetchone() is not None


async def admin_rows() -> list:
    cur = await db().execute(
        "SELECT a.user_id, a.created_at, u.username, u.first_name"
        " FROM admins a LEFT JOIN users u ON u.user_id = a.user_id"
        " ORDER BY a.created_at",
    )
    return list(await cur.fetchall())


async def is_admin(user_id: int) -> bool:
    """Doimiy (.env) yoki qo'shilgan admin."""
    return user_id in config.ADMINS or await is_db_admin(user_id)


async def all_admin_ids() -> list[int]:
    ids = list(config.ADMINS)
    for row in await admin_rows():
        if row["user_id"] not in ids:
            ids.append(int(row["user_id"]))
    return ids


# ----------------------------------------------------------- statistics

async def _scalar(query: str, args: tuple[Any, ...] = ()) -> int:
    cur = await db().execute(query, args)
    row = await cur.fetchone()
    return int(row[0]) if row and row[0] is not None else 0


def _popularity(messages: int, views: int) -> int:
    """0..10 oraligʻidagi «mashhurlik» darajasi."""
    return max(0, min(10, (messages * 2 + views) // 10))


async def profile_stats(user_id: int) -> dict[str, int]:
    """/mystats uchun: bugungi va umumiy koʻrsatkichlar."""
    today = datetime.now(timezone.utc).strftime("%Y-%m-%d")
    msg_today = await _scalar(
        "SELECT COUNT(*) FROM messages WHERE receiver_id = ?"
        " AND substr(created_at, 1, 10) = ?",
        (user_id, today),
    )
    msg_total = await _scalar(
        "SELECT COUNT(*) FROM messages WHERE receiver_id = ?", (user_id,)
    )
    views_today = await _scalar(
        "SELECT COUNT(*) FROM link_views WHERE owner_id = ?"
        " AND substr(created_at, 1, 10) = ?",
        (user_id, today),
    )
    views_total = await _scalar(
        "SELECT COUNT(*) FROM link_views WHERE owner_id = ?", (user_id,)
    )
    return {
        "msg_today": msg_today,
        "views_today": views_today,
        "pop_today": _popularity(msg_today, views_today),
        "msg_total": msg_total,
        "views_total": views_total,
        "pop_total": _popularity(msg_total, views_total),
    }


async def _since(days: int) -> str:
    from datetime import timedelta

    return (datetime.now(timezone.utc) - timedelta(days=days)).strftime("%Y-%m-%d")


async def user_period_stats(user_id: int) -> dict[str, int]:
    """Premium statistika: bugun / hafta / oy / jami."""
    today = datetime.now(timezone.utc).strftime("%Y-%m-%d")
    week, month = await _since(6), await _since(29)
    out: dict[str, int] = {}
    for prefix, start in (("d", today), ("w", week), ("m", month)):
        out[f"{prefix}_msg"] = await _scalar(
            "SELECT COUNT(*) FROM messages WHERE receiver_id = ?"
            " AND substr(created_at, 1, 10) >= ?",
            (user_id, start),
        )
        out[f"{prefix}_view"] = await _scalar(
            "SELECT COUNT(*) FROM link_views WHERE owner_id = ?"
            " AND substr(created_at, 1, 10) >= ?",
            (user_id, start),
        )
    out["t_msg"] = await _scalar(
        "SELECT COUNT(*) FROM messages WHERE receiver_id = ?", (user_id,)
    )
    out["t_view"] = await _scalar(
        "SELECT COUNT(*) FROM link_views WHERE owner_id = ?", (user_id,)
    )
    return out


async def user_daily(user_id: int, days: int = 7) -> list[dict]:
    from datetime import timedelta

    today = datetime.now(timezone.utc).date()
    out = []
    for back in range(days - 1, -1, -1):
        day = (today - timedelta(days=back)).strftime("%Y-%m-%d")
        out.append({
            "date": day,
            "messages": await _scalar(
                "SELECT COUNT(*) FROM messages WHERE receiver_id = ?"
                " AND substr(created_at, 1, 10) = ?",
                (user_id, day),
            ),
            "views": await _scalar(
                "SELECT COUNT(*) FROM link_views WHERE owner_id = ?"
                " AND substr(created_at, 1, 10) = ?",
                (user_id, day),
            ),
        })
    return out


async def global_stats() -> dict[str, int]:
    today = datetime.now(timezone.utc).strftime("%Y-%m-%d")
    return {
        "users": await _scalar("SELECT COUNT(*) FROM users"),
        "active_users": await _scalar("SELECT COUNT(*) FROM users WHERE stopped_bot = 0"),
        "new_today": await _scalar(
            "SELECT COUNT(*) FROM users WHERE substr(created_at, 1, 10) = ?", (today,)
        ),
        "messages": await _scalar("SELECT COUNT(*) FROM messages"),
        "messages_today": await _scalar(
            "SELECT COUNT(*) FROM messages WHERE substr(created_at, 1, 10) = ?", (today,)
        ),
        "blocks": await _scalar("SELECT COUNT(*) FROM blocks"),
        "views": await _scalar("SELECT COUNT(*) FROM link_views"),
        "banned": await _scalar("SELECT COUNT(*) FROM users WHERE banned = 1"),
        "channels": await _scalar("SELECT COUNT(*) FROM channels"),
        "premium": len(await premium_rows()),
    }


async def delete_message(message_row_id: int) -> None:
    await db().execute("DELETE FROM messages WHERE id = ?", (message_row_id,))
    await db().commit()


# --------------------------------------------------------------- aliaslar
# «Yozuvchi #N» — ism emas, faqat doimiy tartib raqami. Bitta odam bitta
# egaga har doim bir xil raqam bo'lib ko'rinadi, boshqa egaga esa boshqa
# raqam: shunday qilib raqamlar bir-biri bilan taqqoslanmaydi.

async def alias_num(receiver_id: int, sender_id: int) -> int:
    """Shu egaga yozgan odamning doimiy raqami (kerak bo'lsa yaratiladi)."""
    cur = await db().execute(
        "SELECT num FROM aliases WHERE receiver_id = ? AND sender_id = ?",
        (receiver_id, sender_id),
    )
    row = await cur.fetchone()
    if row is not None:
        return int(row["num"])
    await db().execute(
        "INSERT OR IGNORE INTO aliases (receiver_id, sender_id, num, created_at) "
        "SELECT ?, ?, COALESCE(MAX(num), 0) + 1, ? FROM aliases WHERE receiver_id = ?",
        (receiver_id, sender_id, _now(), receiver_id),
    )
    await db().commit()
    cur = await db().execute(
        "SELECT num FROM aliases WHERE receiver_id = ? AND sender_id = ?",
        (receiver_id, sender_id),
    )
    row = await cur.fetchone()
    return int(row["num"]) if row is not None else 1


async def alias_count(receiver_id: int) -> int:
    """Shu egaga necha xil odam yozgan (ismlarsiz)."""
    return await _scalar(
        "SELECT COUNT(*) FROM aliases WHERE receiver_id = ?", (receiver_id,)
    )


async def alias_top(receiver_id: int, limit: int = 3) -> list[dict]:
    """Eng ko'p yozgan raqamlar: [{"num": 7, "count": 12}, ...]."""
    cur = await db().execute(
        "SELECT a.num AS num, COUNT(m.id) AS cnt "
        "FROM aliases a "
        "JOIN messages m ON m.receiver_id = a.receiver_id "
        "                AND m.sender_id = a.sender_id "
        "                AND m.kind = 'anon' "
        "WHERE a.receiver_id = ? "
        "GROUP BY a.num ORDER BY cnt DESC, a.num ASC LIMIT ?",
        (receiver_id, limit),
    )
    return [{"num": int(r["num"]), "count": int(r["cnt"])} for r in await cur.fetchall()]
