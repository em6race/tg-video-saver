import os
import asyncio
import sqlite3
import uuid
import logging
from contextlib import closing, asynccontextmanager
from datetime import datetime, timedelta, timezone
from typing import Optional

try:
    import aiosqlite
except ImportError:
    aiosqlite = None
    logging.getLogger(__name__).warning("aiosqlite package not found. Async operations will fallback to sqlite3.")

logger = logging.getLogger(__name__)

BASE_DIR = os.path.dirname(os.path.abspath(__file__))
DB_PATH = os.path.join(BASE_DIR, "cache.db")


def _utc_now() -> datetime:
    return datetime.now(timezone.utc)


def _utc_now_iso() -> str:
    return _utc_now().isoformat()


def _parse_iso_utc(raw: str) -> Optional[datetime]:
    if not raw or not isinstance(raw, str):
        return None
    try:
        dt = datetime.fromisoformat(raw.strip().replace("Z", "+00:00"))
        if dt.tzinfo is None:
            dt = dt.replace(tzinfo=timezone.utc)
        return dt.astimezone(timezone.utc)
    except Exception:
        return None


def _parse_admin_ids(admin_id_env: Optional[str]) -> set[int]:
    if not admin_id_env:
        return set()
    ids: set[int] = set()
    for part in str(admin_id_env).split(","):
        cleaned = part.strip()
        if cleaned.lstrip("-").isdigit():
            try:
                ids.add(int(cleaned))
            except ValueError:
                pass
    return ids


def _connect_sync():
    conn = sqlite3.connect(DB_PATH, timeout=15.0)
    conn.execute("PRAGMA busy_timeout = 5000")
    conn.execute("PRAGMA foreign_keys = ON")
    return closing(conn)


@asynccontextmanager
async def _connect_async():
    if aiosqlite is None:
        raise RuntimeError("aiosqlite is not installed")
    async with aiosqlite.connect(DB_PATH, timeout=15.0) as db:
        await db.execute("PRAGMA busy_timeout = 5000")
        await db.execute("PRAGMA foreign_keys = ON")
        yield db


def _safe_add_column(cursor: sqlite3.Cursor, sql: str) -> None:
    try:
        cursor.execute(sql)
    except sqlite3.OperationalError as e:
        if "duplicate column name" not in str(e).lower():
            logger.warning(f"Migration warning for '{sql}': {e}")


def init_db() -> None:
    """Synchronous DB initialization (WAL enabled BEFORE any DML transaction)."""
    os.makedirs(os.path.dirname(DB_PATH) or ".", exist_ok=True)
    with _connect_sync() as conn:
        try:
            conn.execute("PRAGMA journal_mode = WAL").fetchone()
            conn.execute("PRAGMA synchronous = NORMAL")
        except Exception as wal_err:
            logger.warning(f"Could not enable SQLite WAL mode: {wal_err}")

    with _connect_sync() as conn:
        cursor = conn.cursor()
        cursor.execute("""
            CREATE TABLE IF NOT EXISTS file_cache (
                url TEXT,
                type TEXT,
                file_id TEXT,
                PRIMARY KEY (url, type)
            )
        """)
        cursor.execute("""
            CREATE TABLE IF NOT EXISTS allowed_users (
                user_id INTEGER PRIMARY KEY,
                username TEXT,
                invited_by INTEGER,
                joined_at TEXT
            )
        """)
        cursor.execute("""
            CREATE TABLE IF NOT EXISTS invites (
                code TEXT PRIMARY KEY,
                created_by INTEGER,
                is_used INTEGER DEFAULT 0,
                used_by INTEGER,
                created_at TEXT,
                expires_at TEXT,
                chat_id INTEGER,
                msg_id INTEGER,
                max_uses INTEGER DEFAULT 1,
                used_count INTEGER DEFAULT 0
            )
        """)
        for col_sql in (
            "ALTER TABLE invites ADD COLUMN expires_at TEXT",
            "ALTER TABLE invites ADD COLUMN chat_id INTEGER",
            "ALTER TABLE invites ADD COLUMN msg_id INTEGER",
            "ALTER TABLE invites ADD COLUMN max_uses INTEGER DEFAULT 1",
            "ALTER TABLE invites ADD COLUMN used_count INTEGER DEFAULT 0",
        ):
            _safe_add_column(cursor, col_sql)

        cursor.execute("SELECT code, expires_at FROM invites WHERE is_used = 0 AND expires_at IS NOT NULL AND expires_at != ''")
        now_utc = _utc_now()
        expired_codes = []
        for code, exp in cursor.fetchall():
            exp_dt = _parse_iso_utc(exp)
            if exp_dt is None or now_utc > exp_dt:
                expired_codes.append((code,))
        if expired_codes:
            cursor.executemany("DELETE FROM invites WHERE code = ?", expired_codes)

        conn.commit()


# --- КЕШ ФАЙЛІВ TELEGRAM ---

def _get_cached_file_id_sync(url: str, type: str) -> Optional[str]:
    with _connect_sync() as conn:
        row = conn.execute("SELECT file_id FROM file_cache WHERE url=? AND type=?", (url, type)).fetchone()
        return row[0] if row else None


def _set_cached_file_id_sync(url: str, type: str, file_id: str) -> None:
    if not file_id:
        return
    with _connect_sync() as conn:
        conn.execute("INSERT OR REPLACE INTO file_cache (url, type, file_id) VALUES (?, ?, ?)", (url, type, file_id))
        conn.commit()


async def get_cached_file_id(url: str, type: str) -> Optional[str]:
    if aiosqlite is None:
        return await asyncio.to_thread(_get_cached_file_id_sync, url, type)
    async with _connect_async() as db:
        async with db.execute("SELECT file_id FROM file_cache WHERE url=? AND type=?", (url, type)) as cursor:
            row = await cursor.fetchone()
            return row[0] if row else None


async def set_cached_file_id(url: str, type: str, file_id: str) -> None:
    if not file_id:
        return
    if aiosqlite is None:
        return await asyncio.to_thread(_set_cached_file_id_sync, url, type, file_id)
    async with _connect_async() as db:
        await db.execute("INSERT OR REPLACE INTO file_cache (url, type, file_id) VALUES (?, ?, ?)", (url, type, file_id))
        await db.commit()


# --- АВТОРИЗАЦІЯ ТА ІНВАЙТИ (FAIL-CLOSED, ATOMIC BEGIN IMMEDIATE) ---

def is_admin_sync(user_id: int, admin_id_env: Optional[str] = None) -> bool:
    env_val = admin_id_env if admin_id_env is not None else os.getenv("ADMIN_ID")
    admin_ids = _parse_admin_ids(env_val)
    if not admin_ids:
        return False
    try:
        return int(user_id) in admin_ids
    except (TypeError, ValueError):
        return False


async def is_admin(user_id: int, admin_id_env: Optional[str] = None) -> bool:
    return is_admin_sync(user_id, admin_id_env)


def is_user_allowed_sync(user_id: int, admin_id_env: Optional[str] = None) -> bool:
    if is_admin_sync(user_id, admin_id_env):
        return True
    try:
        uid = int(user_id)
    except (TypeError, ValueError):
        return False
    with _connect_sync() as conn:
        return conn.execute("SELECT 1 FROM allowed_users WHERE user_id=?", (uid,)).fetchone() is not None


async def is_user_allowed(user_id: int, admin_id_env: Optional[str] = None) -> bool:
    if aiosqlite is None:
        return await asyncio.to_thread(is_user_allowed_sync, user_id, admin_id_env)
    if await is_admin(user_id, admin_id_env):
        return True
    try:
        uid = int(user_id)
    except (TypeError, ValueError):
        return False
    async with _connect_async() as db:
        async with db.execute("SELECT 1 FROM allowed_users WHERE user_id=?", (uid,)) as cursor:
            return (await cursor.fetchone()) is not None


def _add_allowed_user_sync(user_id: int, username: str = "", invited_by: int = 0) -> None:
    now = _utc_now_iso()
    with _connect_sync() as conn:
        conn.execute("""
            INSERT INTO allowed_users (user_id, username, invited_by, joined_at)
            VALUES (?, ?, ?, ?)
            ON CONFLICT(user_id) DO UPDATE SET username = excluded.username
        """, (int(user_id), username or "", int(invited_by), now))
        conn.commit()


async def add_allowed_user(user_id: int, username: str = "", invited_by: int = 0) -> None:
    return await asyncio.to_thread(_add_allowed_user_sync, user_id, username, invited_by)


def _create_single_use_invite_sync(created_by: int, duration_minutes: Optional[int] = 30, max_uses: int = 1) -> tuple[str, Optional[str]]:
    code = uuid.uuid4().hex[:12]
    now = _utc_now()
    now_str = now.isoformat()
    if duration_minutes is not None and duration_minutes > 0:
        capped = min(int(duration_minutes), 525600)
        expires_str = (now + timedelta(minutes=capped)).isoformat()
    else:
        expires_str = None
    safe_max_uses = max(0, int(max_uses))
    with _connect_sync() as conn:
        conn.execute("""
            INSERT INTO invites (code, created_by, is_used, used_by, created_at, expires_at, max_uses, used_count)
            VALUES (?, ?, 0, NULL, ?, ?, ?, 0)
        """, (code, int(created_by), now_str, expires_str, safe_max_uses))
        conn.commit()
    return code, expires_str


async def create_single_use_invite(created_by: int, duration_minutes: Optional[int] = 30, max_uses: int = 1) -> tuple[str, Optional[str]]:
    return await asyncio.to_thread(_create_single_use_invite_sync, created_by, duration_minutes, max_uses)


def _set_invite_message_info_sync(code: str, chat_id: int, msg_id: int) -> None:
    with _connect_sync() as conn:
        conn.execute("UPDATE invites SET chat_id=?, msg_id=? WHERE code=?", (int(chat_id), int(msg_id), code))
        conn.commit()


async def set_invite_message_info(code: str, chat_id: int, msg_id: int) -> None:
    return await asyncio.to_thread(_set_invite_message_info_sync, code, chat_id, msg_id)


def _redeem_invite_sync(code: str, user_id: int, username: str = "") -> tuple[bool, str, dict]:
    now = _utc_now()
    now_str = now.isoformat()
    clean_code = (code or "").strip()
    if not clean_code:
        return False, "not_found", {}
    with _connect_sync() as conn:
        conn.isolation_level = None
        cursor = conn.cursor()
        cursor.execute("BEGIN IMMEDIATE")
        try:
            row = cursor.execute(
                "SELECT created_by, is_used, expires_at, chat_id, msg_id, max_uses, used_count FROM invites WHERE code=?",
                (clean_code,),
            ).fetchone()
            if not row:
                cursor.execute("ROLLBACK")
                return False, "not_found", {}

            created_by, is_used, expires_at, chat_id, msg_id, max_uses, used_count = row
            max_uses = int(max_uses) if max_uses is not None else 1
            used_count = int(used_count) if used_count is not None else 0
            invite_meta = {
                "code": clean_code,
                "created_by": created_by,
                "chat_id": chat_id,
                "msg_id": msg_id,
                "max_uses": max_uses,
                "used_count": used_count,
                "expires_at": expires_at,
                "fully_used": False,
            }

            if is_used or (max_uses > 0 and used_count >= max_uses):
                cursor.execute("ROLLBACK")
                return False, "already_used", invite_meta

            if expires_at:
                exp_dt = _parse_iso_utc(expires_at)
                if exp_dt is None or now > exp_dt:
                    cursor.execute("ROLLBACK")
                    return False, "expired", invite_meta

            upd = cursor.execute("""
                UPDATE invites
                SET used_count = used_count + 1,
                    is_used = CASE WHEN max_uses > 0 AND used_count + 1 >= max_uses THEN 1 ELSE 0 END,
                    used_by = ?
                WHERE code = ?
                  AND is_used = 0
                  AND (max_uses <= 0 OR used_count < max_uses)
            """, (int(user_id), clean_code))
            if upd.rowcount != 1:
                cursor.execute("ROLLBACK")
                return False, "already_used", invite_meta

            new_used = used_count + 1
            invite_meta["used_count"] = new_used
            invite_meta["fully_used"] = bool(max_uses > 0 and new_used >= max_uses)

            cursor.execute("""
                INSERT INTO allowed_users (user_id, username, invited_by, joined_at)
                VALUES (?, ?, ?, ?)
                ON CONFLICT(user_id) DO UPDATE SET username = excluded.username
            """, (int(user_id), username or "", int(created_by or 0), now_str))
            cursor.execute("COMMIT")
            return True, "ok", invite_meta
        except Exception:
            try:
                cursor.execute("ROLLBACK")
            except Exception:
                pass
            raise


async def redeem_invite(code: str, user_id: int, username: str = "") -> tuple[bool, str, dict]:
    """Atomically redeems an invite using BEGIN IMMEDIATE to prevent double-redemption."""
    return await asyncio.to_thread(_redeem_invite_sync, code, user_id, username)


def _get_active_invites_sync() -> list[dict]:
    now = _utc_now()
    with _connect_sync() as conn:
        rows = conn.execute("""
            SELECT code, created_by, created_at, expires_at, chat_id, msg_id, max_uses, used_count
            FROM invites
            WHERE is_used = 0
            ORDER BY created_at DESC
        """).fetchall()
        result = []
        expired_codes = []
        for r in rows:
            exp = r[3]
            if exp:
                exp_dt = _parse_iso_utc(exp)
                if exp_dt is None or now > exp_dt:
                    expired_codes.append((r[0],))
                    continue
            result.append({
                "code": r[0],
                "created_by": r[1],
                "created_at": r[2],
                "expires_at": exp,
                "chat_id": r[4],
                "msg_id": r[5],
                "max_uses": int(r[6]) if r[6] is not None else 1,
                "used_count": int(r[7]) if r[7] is not None else 0,
            })
        if expired_codes:
            conn.executemany("DELETE FROM invites WHERE code=?", expired_codes)
            conn.commit()
        return result


async def get_active_invites() -> list[dict]:
    return await asyncio.to_thread(_get_active_invites_sync)


def _revoke_invite_sync(code: str) -> tuple[bool, Optional[tuple[int, int]]]:
    with _connect_sync() as conn:
        row = conn.execute("SELECT chat_id, msg_id FROM invites WHERE code=?", (code,)).fetchone()
        if not row:
            return False, None
        msg_pair = (int(row[0]), int(row[1])) if (row[0] is not None and row[1] is not None) else None
        conn.execute("DELETE FROM invites WHERE code=?", (code,))
        conn.commit()
        return True, msg_pair


async def revoke_invite(code: str) -> tuple[bool, Optional[tuple[int, int]]]:
    return await asyncio.to_thread(_revoke_invite_sync, code)


def _clear_unused_invites_sync() -> tuple[int, list[tuple[int, int]]]:
    with _connect_sync() as conn:
        rows = conn.execute(
            "SELECT chat_id, msg_id FROM invites WHERE is_used=0 AND chat_id IS NOT NULL AND msg_id IS NOT NULL"
        ).fetchall()
        msgs_to_delete = [(int(r[0]), int(r[1])) for r in rows]
        cur = conn.execute("DELETE FROM invites WHERE is_used=0")
        deleted_count = cur.rowcount
        conn.commit()
        return deleted_count, msgs_to_delete


async def clear_unused_invites() -> tuple[int, list[tuple[int, int]]]:
    return await asyncio.to_thread(_clear_unused_invites_sync)


def _get_allowed_users_list_sync() -> list:
    with _connect_sync() as conn:
        return conn.execute("""
            SELECT user_id, username, joined_at
            FROM allowed_users
            ORDER BY joined_at DESC
        """).fetchall()


async def get_allowed_users_list() -> list:
    return await asyncio.to_thread(_get_allowed_users_list_sync)


def _remove_allowed_user_sync(user_id: int) -> None:
    with _connect_sync() as conn:
        conn.execute("DELETE FROM allowed_users WHERE user_id=?", (int(user_id),))
        conn.commit()


async def remove_allowed_user(user_id: int) -> None:
    return await asyncio.to_thread(_remove_allowed_user_sync, user_id)


init_db()
