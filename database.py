import os
import asyncio
import sqlite3
import uuid
import logging
from contextlib import closing, asynccontextmanager
from datetime import datetime, timedelta, timezone
from typing import Optional, List, Dict, Any

try:
    from zoneinfo import ZoneInfo
    KYIV_TZ = ZoneInfo("Europe/Kyiv")
except Exception:
    KYIV_TZ = timezone(timedelta(hours=2))

try:
    import aiosqlite
except ImportError:
    aiosqlite = None
    logger_init = logging.getLogger(__name__)
    logger_init.warning("aiosqlite package not found. Async operations will fallback to sqlite3.")

logger = logging.getLogger(__name__)

BASE_DIR = os.path.dirname(os.path.abspath(__file__))
DB_PATH = os.path.join(BASE_DIR, "cache.db")
MAX_USER_LOCATIONS = 5


def _utc_now() -> datetime:
    return datetime.now(timezone.utc)


def _utc_now_iso() -> str:
    return _utc_now().isoformat()


def _parse_iso_utc(raw: str) -> Optional[datetime]:
    """Parses ISO timestamp into aware UTC datetime; returns None if invalid."""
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
    """Synchronous DB initialization with WAL enabled BEFORE any DML transaction."""
    os.makedirs(os.path.dirname(DB_PATH) or ".", exist_ok=True)
    # Step 1: Configure WAL on a fresh connection BEFORE any transaction
    with _connect_sync() as conn:
        try:
            mode = conn.execute("PRAGMA journal_mode = WAL").fetchone()
            conn.execute("PRAGMA synchronous = NORMAL")
            if mode:
                logger.debug(f"SQLite journal_mode={mode[0]} ({DB_PATH})")
        except Exception as wal_err:
            logger.warning(f"Could not enable SQLite WAL mode: {wal_err}")

    # Step 2: Create schema and run idempotent migrations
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

        cursor.execute("""
            CREATE TABLE IF NOT EXISTS alert_subscriptions (
                user_id INTEGER PRIMARY KEY,
                chat_id INTEGER,
                oblast TEXT,
                raion TEXT,
                locality TEXT,
                lat REAL,
                lon REAL,
                awaiting_location INTEGER DEFAULT 0,
                enabled INTEGER DEFAULT 0,
                last_alert_msg_id INTEGER,
                sound_enabled INTEGER DEFAULT 1,
                putin_check_enabled INTEGER DEFAULT 1,
                updated_at TEXT
            )
        """)
        for col_sql in (
            "ALTER TABLE alert_subscriptions ADD COLUMN last_alert_msg_id INTEGER",
            "ALTER TABLE alert_subscriptions ADD COLUMN sound_enabled INTEGER DEFAULT 1",
            "ALTER TABLE alert_subscriptions ADD COLUMN putin_check_enabled INTEGER DEFAULT 1",
        ):
            _safe_add_column(cursor, col_sql)

        cursor.execute("""
            CREATE TABLE IF NOT EXISTS alert_messages (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                user_id INTEGER,
                chat_id INTEGER,
                message_id INTEGER,
                created_at TEXT
            )
        """)
        cursor.execute("CREATE INDEX IF NOT EXISTS idx_alert_messages_user ON alert_messages(user_id)")
        cursor.execute("CREATE UNIQUE INDEX IF NOT EXISTS idx_alert_messages_unique ON alert_messages(user_id, message_id)")

        # Only backfill once when alert_messages is empty (never resurrect deleted IDs on every restart!)
        existing_msg_rows = cursor.execute("SELECT COUNT(*) FROM alert_messages").fetchone()[0]
        if existing_msg_rows == 0:
            cursor.execute("""
                INSERT OR IGNORE INTO alert_messages (user_id, chat_id, message_id, created_at)
                SELECT user_id, chat_id, last_alert_msg_id, ?
                FROM alert_subscriptions
                WHERE last_alert_msg_id IS NOT NULL AND last_alert_msg_id > 0
            """, (_utc_now_iso(),))

        cursor.execute("""
            CREATE TABLE IF NOT EXISTS alert_history (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                user_id INTEGER,
                chat_id INTEGER,
                oblast TEXT,
                raion TEXT,
                locality TEXT,
                alert_type TEXT,
                max_level TEXT,
                reasons TEXT,
                started_at TEXT,
                ended_at TEXT,
                duration_seconds INTEGER,
                created_at TEXT,
                started_at_iso TEXT,
                ended_at_iso TEXT
            )
        """)
        _safe_add_column(cursor, "ALTER TABLE alert_history ADD COLUMN started_at_iso TEXT")
        _safe_add_column(cursor, "ALTER TABLE alert_history ADD COLUMN ended_at_iso TEXT")
        cursor.execute("CREATE INDEX IF NOT EXISTS idx_alert_history_user ON alert_history(user_id)")
        cursor.execute("CREATE INDEX IF NOT EXISTS idx_alert_history_loc ON alert_history(oblast, raion)")
        cursor.execute("CREATE INDEX IF NOT EXISTS idx_alert_history_created ON alert_history(user_id, created_at)")

        # --- Multi-location & preferences tables for Telegram Mini App ---
        cursor.execute("""
            CREATE TABLE IF NOT EXISTS user_alert_locations (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                user_id INTEGER NOT NULL,
                label TEXT NOT NULL DEFAULT 'Дім',
                icon TEXT NOT NULL DEFAULT '🏠',
                oblast TEXT NOT NULL,
                raion TEXT DEFAULT '',
                locality TEXT DEFAULT '',
                region_id TEXT DEFAULT '',
                lat REAL,
                lon REAL,
                uav_radius_km INTEGER DEFAULT 110,
                missile_radius_km INTEGER DEFAULT 180,
                is_primary INTEGER DEFAULT 0,
                notify_enabled INTEGER DEFAULT 1,
                created_at TEXT,
                updated_at TEXT
            )
        """)
        cursor.execute("CREATE INDEX IF NOT EXISTS idx_user_alert_locs_user ON user_alert_locations(user_id)")

        cursor.execute("""
            CREATE TABLE IF NOT EXISTS user_alert_preferences (
                user_id INTEGER PRIMARY KEY,
                sound_enabled INTEGER DEFAULT 1,
                quiet_start TEXT DEFAULT '',
                quiet_end TEXT DEFAULT '',
                quiet_bypass_red INTEGER DEFAULT 1,
                putin_check_enabled INTEGER DEFAULT 1,
                show_trajectories INTEGER DEFAULT 1,
                show_radar_rings INTEGER DEFAULT 1,
                show_tot_layer INTEGER DEFAULT 1,
                map_source_mode TEXT DEFAULT 'dual',
                voice_alerts INTEGER DEFAULT 0,
                updated_at TEXT
            )
        """)

        # Auto-migrate existing alert_subscriptions rows into user_alert_locations (once per user)
        now_iso = _utc_now_iso()
        cursor.execute("""
            SELECT s.user_id, s.oblast, s.raion, s.locality, s.lat, s.lon, s.enabled,
                   s.sound_enabled, s.putin_check_enabled
            FROM alert_subscriptions s
            WHERE s.oblast IS NOT NULL AND s.oblast != ''
              AND NOT EXISTS (
                  SELECT 1 FROM user_alert_locations l WHERE l.user_id = s.user_id
              )
        """)
        for row in cursor.fetchall():
            uid, ob, ra, loc, lat, lon, en, snd, ptn = row
            cursor.execute("""
                INSERT INTO user_alert_locations
                (user_id, label, icon, oblast, raion, locality, region_id, lat, lon,
                 uav_radius_km, missile_radius_km, is_primary, notify_enabled, created_at, updated_at)
                VALUES (?, 'Дім', '🏠', ?, ?, ?, '', ?, ?, 110, 180, 1, ?, ?, ?)
            """, (uid, ob, ra or "", loc or "", lat, lon, 1 if en else 0, now_iso, now_iso))
            cursor.execute("""
                INSERT OR IGNORE INTO user_alert_preferences
                (user_id, sound_enabled, putin_check_enabled, updated_at)
                VALUES (?, ?, ?, ?)
            """, (uid, 1 if (snd is None or snd) else 0, 1 if (ptn is None or ptn) else 0, now_iso))

        # Prune expired unused invites safely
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


# --- АСИНХРОННИЙ КЕШ ФАЙЛІВ (ДЛЯ ПЛАГІНА МЕДІА) ---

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


# --- АВТОРИЗАЦІЯ ТА ПРИВАТНИЙ ДОСТУП (FAIL-CLOSED, NO AUTO-ADMIN) ---

def is_admin_sync(user_id: int, admin_id_env: Optional[str] = None) -> bool:
    env_val = admin_id_env if admin_id_env is not None else os.getenv("ADMIN_ID")
    admin_ids = _parse_admin_ids(env_val)
    if not admin_ids:
        # Fail-closed: NEVER auto-promote the first stranger to admin!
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
    if aiosqlite is None:
        return await asyncio.to_thread(_add_allowed_user_sync, user_id, username, invited_by)
    now = _utc_now_iso()
    async with _connect_async() as db:
        await db.execute("""
            INSERT INTO allowed_users (user_id, username, invited_by, joined_at)
            VALUES (?, ?, ?, ?)
            ON CONFLICT(user_id) DO UPDATE SET username = excluded.username
        """, (int(user_id), username or "", int(invited_by), now))
        await db.commit()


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
    if aiosqlite is None:
        return await asyncio.to_thread(_create_single_use_invite_sync, created_by, duration_minutes, max_uses)
    code = uuid.uuid4().hex[:12]
    now = _utc_now()
    now_str = now.isoformat()
    if duration_minutes is not None and duration_minutes > 0:
        capped = min(int(duration_minutes), 525600)
        expires_str = (now + timedelta(minutes=capped)).isoformat()
    else:
        expires_str = None
    safe_max_uses = max(0, int(max_uses))
    async with _connect_async() as db:
        await db.execute("""
            INSERT INTO invites (code, created_by, is_used, used_by, created_at, expires_at, max_uses, used_count)
            VALUES (?, ?, 0, NULL, ?, ?, ?, 0)
        """, (code, int(created_by), now_str, expires_str, safe_max_uses))
        await db.commit()
    return code, expires_str


def _set_invite_message_info_sync(code: str, chat_id: int, msg_id: int) -> None:
    with _connect_sync() as conn:
        conn.execute("UPDATE invites SET chat_id=?, msg_id=? WHERE code=?", (int(chat_id), int(msg_id), code))
        conn.commit()


async def set_invite_message_info(code: str, chat_id: int, msg_id: int) -> None:
    if aiosqlite is None:
        return await asyncio.to_thread(_set_invite_message_info_sync, code, chat_id, msg_id)
    async with _connect_async() as db:
        await db.execute("UPDATE invites SET chat_id=?, msg_id=? WHERE code=?", (int(chat_id), int(msg_id), code))
        await db.commit()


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

            # Fail-closed on invalid or expired expires_at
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
    """Atomically redeems an invite using BEGIN IMMEDIATE to prevent TOCTOU double-redemption."""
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
            SELECT u.user_id, u.username, u.joined_at, s.oblast, s.locality, s.enabled
            FROM allowed_users u
            LEFT JOIN alert_subscriptions s ON u.user_id = s.user_id
            ORDER BY u.joined_at DESC
        """).fetchall()


async def get_allowed_users_list() -> list:
    return await asyncio.to_thread(_get_allowed_users_list_sync)


def _remove_allowed_user_sync(user_id: int) -> None:
    with _connect_sync() as conn:
        conn.execute("DELETE FROM allowed_users WHERE user_id=?", (int(user_id),))
        conn.execute("UPDATE alert_subscriptions SET enabled=0 WHERE user_id=?", (int(user_id),))
        conn.execute("UPDATE user_alert_locations SET notify_enabled=0 WHERE user_id=?", (int(user_id),))
        conn.commit()


async def remove_allowed_user(user_id: int) -> None:
    return await asyncio.to_thread(_remove_allowed_user_sync, user_id)


# --- АТОМАРНІ ПІДПИСКИ НА ПОВІТРЯНІ ТРИВОГИ ---

def set_awaiting_location_sync(user_id: int, chat_id: int, awaiting: bool = True) -> None:
    now = _utc_now_iso()
    with _connect_sync() as conn:
        conn.execute("""
            INSERT INTO alert_subscriptions (user_id, chat_id, awaiting_location, enabled, sound_enabled, putin_check_enabled, updated_at)
            VALUES (?, ?, ?, 0, 1, 1, ?)
            ON CONFLICT(user_id) DO UPDATE SET
                chat_id = excluded.chat_id,
                awaiting_location = excluded.awaiting_location,
                updated_at = excluded.updated_at
        """, (int(user_id), int(chat_id), 1 if awaiting else 0, now))
        conn.commit()


async def set_awaiting_location(user_id: int, chat_id: int, awaiting: bool = True) -> None:
    return await asyncio.to_thread(set_awaiting_location_sync, user_id, chat_id, awaiting)


def save_user_location_sync(user_id: int, chat_id: int, oblast: str, raion: str, locality: str, lat: Optional[float], lon: Optional[float], enabled: bool = True) -> None:
    """Saves primary user location into alert_subscriptions AND keeps user_alert_locations in sync."""
    now = _utc_now_iso()
    uid = int(user_id)
    with _connect_sync() as conn:
        conn.execute("""
            INSERT INTO alert_subscriptions
            (user_id, chat_id, oblast, raion, locality, lat, lon, awaiting_location, enabled, sound_enabled, putin_check_enabled, updated_at)
            VALUES (?, ?, ?, ?, ?, ?, ?, 0, ?, 1, 1, ?)
            ON CONFLICT(user_id) DO UPDATE SET
                chat_id=COALESCE(excluded.chat_id, alert_subscriptions.chat_id),
                oblast=excluded.oblast,
                raion=excluded.raion,
                locality=excluded.locality,
                lat=excluded.lat,
                lon=excluded.lon,
                awaiting_location=0,
                enabled=excluded.enabled,
                updated_at=excluded.updated_at
        """, (uid, int(chat_id) if chat_id else None, oblast, raion or "", locality or "", lat, lon, 1 if enabled else 0, now))

        # Keep primary row in user_alert_locations synchronized
        prim = conn.execute(
            "SELECT id FROM user_alert_locations WHERE user_id=? AND is_primary=1 LIMIT 1",
            (uid,),
        ).fetchone()
        if prim:
            conn.execute("""
                UPDATE user_alert_locations
                SET oblast=?, raion=?, locality=?, lat=?, lon=?, notify_enabled=?, updated_at=?
                WHERE id=?
            """, (oblast, raion or "", locality or "", lat, lon, 1 if enabled else 0, now, prim[0]))
        else:
            conn.execute("""
                INSERT INTO user_alert_locations
                (user_id, label, icon, oblast, raion, locality, region_id, lat, lon,
                 uav_radius_km, missile_radius_km, is_primary, notify_enabled, created_at, updated_at)
                VALUES (?, 'Дім', '🏠', ?, ?, ?, '', ?, ?, 110, 180, 1, ?, ?, ?)
            """, (uid, oblast, raion or "", locality or "", lat, lon, 1 if enabled else 0, now, now))
        conn.commit()


async def save_user_location(user_id: int, chat_id: int, oblast: str, raion: str, locality: str, lat: Optional[float], lon: Optional[float], enabled: bool = True) -> None:
    return await asyncio.to_thread(save_user_location_sync, user_id, chat_id, oblast, raion, locality, lat, lon, enabled)


def disable_user_alerts_sync(user_id: int) -> None:
    now = _utc_now_iso()
    uid = int(user_id)
    with _connect_sync() as conn:
        conn.execute("UPDATE alert_subscriptions SET enabled=0, awaiting_location=0, updated_at=? WHERE user_id=?", (now, uid))
        conn.execute("UPDATE user_alert_locations SET notify_enabled=0, updated_at=? WHERE user_id=?", (now, uid))
        conn.commit()


async def disable_user_alerts(user_id: int) -> None:
    return await asyncio.to_thread(disable_user_alerts_sync, user_id)


def _enable_user_alerts_sync(user_id: int, chat_id: Optional[int] = None) -> bool:
    now = _utc_now_iso()
    uid = int(user_id)
    with _connect_sync() as conn:
        row = conn.execute("SELECT oblast FROM alert_subscriptions WHERE user_id=?", (uid,)).fetchone()
        if not row or not row[0]:
            return False
        if chat_id:
            conn.execute(
                "UPDATE alert_subscriptions SET enabled=1, awaiting_location=0, chat_id=?, updated_at=? WHERE user_id=?",
                (int(chat_id), now, uid),
            )
        else:
            conn.execute(
                "UPDATE alert_subscriptions SET enabled=1, awaiting_location=0, updated_at=? WHERE user_id=?",
                (now, uid),
            )
        conn.execute("UPDATE user_alert_locations SET notify_enabled=1, updated_at=? WHERE user_id=? AND is_primary=1", (now, uid))
        conn.commit()
        return True


async def enable_user_alerts(user_id: int, chat_id: Optional[int] = None) -> bool:
    return await asyncio.to_thread(_enable_user_alerts_sync, user_id, chat_id)


def set_user_last_alert_msg_id_sync(user_id: int, msg_id: Optional[int]) -> None:
    with _connect_sync() as conn:
        conn.execute("UPDATE alert_subscriptions SET last_alert_msg_id=? WHERE user_id=?", (msg_id, int(user_id)))
        conn.commit()


async def set_user_last_alert_msg_id(user_id: int, msg_id: Optional[int]) -> None:
    return await asyncio.to_thread(set_user_last_alert_msg_id_sync, user_id, msg_id)


def add_alert_message_record_sync(user_id: int, chat_id: int, message_id: int) -> None:
    now = _utc_now_iso()
    with _connect_sync() as conn:
        conn.execute(
            "INSERT OR IGNORE INTO alert_messages (user_id, chat_id, message_id, created_at) VALUES (?, ?, ?, ?)",
            (int(user_id), int(chat_id), int(message_id), now),
        )
        conn.commit()


async def add_alert_message_record(user_id: int, chat_id: int, message_id: int) -> None:
    return await asyncio.to_thread(add_alert_message_record_sync, user_id, chat_id, message_id)


def get_user_alert_message_ids_sync(user_id: int) -> list[int]:
    with _connect_sync() as conn:
        rows = conn.execute(
            "SELECT message_id FROM alert_messages WHERE user_id=? ORDER BY id ASC",
            (int(user_id),),
        ).fetchall()
        return [r[0] for r in rows if r[0]]


async def get_user_alert_message_ids(user_id: int) -> list[int]:
    return await asyncio.to_thread(get_user_alert_message_ids_sync, user_id)


def delete_alert_message_records_sync(user_id: int, message_ids: Optional[list[int]] = None) -> None:
    uid = int(user_id)
    with _connect_sync() as conn:
        if message_ids:
            clean_ids = [int(m) for m in message_ids]
            placeholders = ",".join("?" for _ in clean_ids)
            conn.execute(f"DELETE FROM alert_messages WHERE user_id=? AND message_id IN ({placeholders})", [uid] + clean_ids)
            # Clear last_alert_msg_id if it was among confirmed deleted IDs
            conn.execute(
                f"UPDATE alert_subscriptions SET last_alert_msg_id=NULL WHERE user_id=? AND last_alert_msg_id IN ({placeholders})",
                [uid] + clean_ids,
            )
        else:
            conn.execute("DELETE FROM alert_messages WHERE user_id=?", (uid,))
            conn.execute("UPDATE alert_subscriptions SET last_alert_msg_id=NULL WHERE user_id=?", (uid,))
        conn.commit()


async def delete_alert_message_records(user_id: int, message_ids: Optional[list[int]] = None) -> None:
    return await asyncio.to_thread(delete_alert_message_records_sync, user_id, message_ids)


def _row_to_sub_dict(row) -> dict:
    return {
        "user_id": row[0],
        "chat_id": row[1],
        "oblast": row[2],
        "raion": row[3] or "",
        "locality": row[4] or "",
        "lat": row[5],
        "lon": row[6],
        "awaiting_location": bool(row[7]),
        "enabled": bool(row[8]),
        "last_alert_msg_id": row[9],
        "sound_enabled": bool(row[10] if row[10] is not None else 1),
        "putin_check_enabled": bool(row[11] if row[11] is not None else 1),
        "uav_radius_km": int(row[12]) if len(row) > 12 and row[12] is not None else 110,
        "missile_radius_km": int(row[13]) if len(row) > 13 and row[13] is not None else 180,
    }


def get_user_subscription_sync(user_id: int) -> Optional[dict]:
    with _connect_sync() as conn:
        row = conn.execute("""
            SELECT s.user_id, s.chat_id, s.oblast, s.raion, s.locality, s.lat, s.lon,
                   s.awaiting_location, s.enabled, s.last_alert_msg_id,
                   COALESCE(p.sound_enabled, s.sound_enabled, 1),
                   COALESCE(p.putin_check_enabled, s.putin_check_enabled, 1),
                   COALESCE(l.uav_radius_km, 110),
                   COALESCE(l.missile_radius_km, 180)
            FROM alert_subscriptions s
            LEFT JOIN user_alert_preferences p ON p.user_id = s.user_id
            LEFT JOIN user_alert_locations l ON l.user_id = s.user_id AND l.is_primary = 1
            WHERE s.user_id = ?
        """, (int(user_id),)).fetchone()
        return _row_to_sub_dict(row) if row else None


async def get_user_subscription(user_id: int) -> Optional[dict]:
    return await asyncio.to_thread(get_user_subscription_sync, user_id)


def get_all_enabled_subscriptions_sync() -> list[dict]:
    with _connect_sync() as conn:
        rows = conn.execute("""
            SELECT s.user_id, s.chat_id, s.oblast, s.raion, s.locality, s.lat, s.lon,
                   s.awaiting_location, s.enabled, s.last_alert_msg_id,
                   COALESCE(p.sound_enabled, s.sound_enabled, 1),
                   COALESCE(p.putin_check_enabled, s.putin_check_enabled, 1),
                   COALESCE(l.uav_radius_km, 110),
                   COALESCE(l.missile_radius_km, 180)
            FROM alert_subscriptions s
            LEFT JOIN user_alert_preferences p ON p.user_id = s.user_id
            LEFT JOIN user_alert_locations l ON l.user_id = s.user_id AND l.is_primary = 1
            WHERE s.enabled = 1 AND s.oblast IS NOT NULL AND s.oblast != ''
        """).fetchall()
        return [_row_to_sub_dict(r) for r in rows]


async def get_all_enabled_subscriptions() -> list[dict]:
    return await asyncio.to_thread(get_all_enabled_subscriptions_sync)


def toggle_user_sound_sync(user_id: int) -> bool:
    uid = int(user_id)
    now = _utc_now_iso()
    with _connect_sync() as conn:
        row = conn.execute(
            "SELECT COALESCE(p.sound_enabled, s.sound_enabled, 1) FROM (SELECT ? AS uid) x "
            "LEFT JOIN user_alert_preferences p ON p.user_id = x.uid "
            "LEFT JOIN alert_subscriptions s ON s.user_id = x.uid",
            (uid,),
        ).fetchone()
        new_val = 0 if (row and row[0]) else 1
        conn.execute("""
            INSERT INTO alert_subscriptions (user_id, chat_id, awaiting_location, enabled, sound_enabled, putin_check_enabled, updated_at)
            VALUES (?, ?, 0, 0, ?, 1, ?)
            ON CONFLICT(user_id) DO UPDATE SET sound_enabled = excluded.sound_enabled, updated_at = excluded.updated_at
        """, (uid, uid, new_val, now))
        conn.execute("""
            INSERT INTO user_alert_preferences (user_id, sound_enabled, updated_at)
            VALUES (?, ?, ?)
            ON CONFLICT(user_id) DO UPDATE SET sound_enabled = excluded.sound_enabled, updated_at = excluded.updated_at
        """, (uid, new_val, now))
        conn.commit()
        return bool(new_val)


async def toggle_user_sound(user_id: int) -> bool:
    return await asyncio.to_thread(toggle_user_sound_sync, user_id)


def toggle_user_putin_sync(user_id: int) -> bool:
    uid = int(user_id)
    now = _utc_now_iso()
    with _connect_sync() as conn:
        row = conn.execute(
            "SELECT COALESCE(p.putin_check_enabled, s.putin_check_enabled, 1) FROM (SELECT ? AS uid) x "
            "LEFT JOIN user_alert_preferences p ON p.user_id = x.uid "
            "LEFT JOIN alert_subscriptions s ON s.user_id = x.uid",
            (uid,),
        ).fetchone()
        new_val = 0 if (row and row[0]) else 1
        conn.execute("""
            INSERT INTO alert_subscriptions (user_id, chat_id, awaiting_location, enabled, sound_enabled, putin_check_enabled, updated_at)
            VALUES (?, ?, 0, 0, 1, ?, ?)
            ON CONFLICT(user_id) DO UPDATE SET putin_check_enabled = excluded.putin_check_enabled, updated_at = excluded.updated_at
        """, (uid, uid, new_val, now))
        conn.execute("""
            INSERT INTO user_alert_preferences (user_id, putin_check_enabled, updated_at)
            VALUES (?, ?, ?)
            ON CONFLICT(user_id) DO UPDATE SET putin_check_enabled = excluded.putin_check_enabled, updated_at = excluded.updated_at
        """, (uid, new_val, now))
        conn.commit()
        return bool(new_val)


async def toggle_user_putin(user_id: int) -> bool:
    return await asyncio.to_thread(toggle_user_putin_sync, user_id)


# --- МУЛЬТИ-ЛОКАЦІЇ ТА НАЛАШТУВАННЯ (MINI APP) ---

def _row_to_loc(r) -> Dict[str, Any]:
    return {
        "id": r[0],
        "user_id": r[1],
        "label": r[2] or "Дім",
        "icon": r[3] or "🏠",
        "oblast": r[4] or "",
        "raion": r[5] or "",
        "locality": r[6] or "",
        "region_id": r[7] or "",
        "lat": r[8],
        "lon": r[9],
        "uav_radius_km": int(r[10]) if r[10] is not None else 110,
        "missile_radius_km": int(r[11]) if r[11] is not None else 180,
        "is_primary": bool(r[12]),
        "notify_enabled": bool(r[13]),
        "created_at": r[14],
        "updated_at": r[15],
    }


def _sync_primary_to_legacy_sub(conn: sqlite3.Connection, user_id: int, chat_id: Optional[int] = None) -> None:
    row = conn.execute("""
        SELECT id, user_id, label, icon, oblast, raion, locality, region_id, lat, lon,
               uav_radius_km, missile_radius_km, is_primary, notify_enabled, created_at, updated_at
        FROM user_alert_locations
        WHERE user_id = ?
        ORDER BY is_primary DESC, id ASC
        LIMIT 1
    """, (int(user_id),)).fetchone()
    now = _utc_now_iso()
    if row:
        if not row[12]:
            conn.execute("UPDATE user_alert_locations SET is_primary=1 WHERE id=?", (row[0],))
        conn.execute("""
            INSERT INTO alert_subscriptions
            (user_id, chat_id, oblast, raion, locality, lat, lon, awaiting_location, enabled, sound_enabled, putin_check_enabled, updated_at)
            VALUES (?, ?, ?, ?, ?, ?, ?, 0, ?, 1, 1, ?)
            ON CONFLICT(user_id) DO UPDATE SET
                chat_id = COALESCE(excluded.chat_id, alert_subscriptions.chat_id),
                oblast = excluded.oblast,
                raion = excluded.raion,
                locality = excluded.locality,
                lat = excluded.lat,
                lon = excluded.lon,
                enabled = excluded.enabled,
                updated_at = excluded.updated_at
        """, (int(user_id), int(chat_id) if chat_id else int(user_id), row[4], row[5] or "", row[6] or "", row[8], row[9], 1 if row[13] else 0, now))
    else:
        conn.execute("UPDATE alert_subscriptions SET enabled=0, oblast=NULL, raion='', locality='', lat=NULL, lon=NULL, updated_at=? WHERE user_id=?", (now, int(user_id)))


def _get_user_locations_sync(user_id: int) -> List[Dict[str, Any]]:
    with _connect_sync() as conn:
        rows = conn.execute("""
            SELECT id, user_id, label, icon, oblast, raion, locality, region_id, lat, lon,
                   uav_radius_km, missile_radius_km, is_primary, notify_enabled, created_at, updated_at
            FROM user_alert_locations
            WHERE user_id = ?
            ORDER BY is_primary DESC, id ASC
        """, (int(user_id),)).fetchall()
        return [_row_to_loc(r) for r in rows]


async def get_user_locations(user_id: int) -> List[Dict[str, Any]]:
    return await asyncio.to_thread(_get_user_locations_sync, user_id)


def _upsert_user_location_sync(
    user_id: int,
    oblast: str,
    raion: str = "",
    locality: str = "",
    region_id: str = "",
    lat: Optional[float] = None,
    lon: Optional[float] = None,
    label: str = "Дім",
    icon: str = "🏠",
    uav_radius_km: int = 110,
    missile_radius_km: int = 180,
    notify_enabled: bool = True,
    is_primary: Optional[bool] = None,
    loc_id: Optional[int] = None,
    chat_id: Optional[int] = None,
) -> Dict[str, Any]:
    uid = int(user_id)
    now = _utc_now_iso()
    safe_label = (label or "Дім").strip()[:32]
    safe_icon = (icon or "🏠").strip()[:8]
    safe_uav_r = max(20, min(200, int(uav_radius_km)))
    safe_mis_r = max(50, min(300, int(missile_radius_km)))

    with _connect_sync() as conn:
        if loc_id is not None:
            existing = conn.execute(
                "SELECT id, is_primary FROM user_alert_locations WHERE id=? AND user_id=?",
                (int(loc_id), uid),
            ).fetchone()
            if not existing:
                raise ValueError("Location not found")
            prim_val = int(is_primary) if is_primary is not None else int(existing[1])
            if prim_val:
                conn.execute("UPDATE user_alert_locations SET is_primary=0 WHERE user_id=?", (uid,))
            conn.execute("""
                UPDATE user_alert_locations
                SET label=?, icon=?, oblast=?, raion=?, locality=?, region_id=?,
                    lat=?, lon=?, uav_radius_km=?, missile_radius_km=?,
                    is_primary=?, notify_enabled=?, updated_at=?
                WHERE id=? AND user_id=?
            """, (safe_label, safe_icon, oblast, raion or "", locality or "", region_id or "",
                  lat, lon, safe_uav_r, safe_mis_r, prim_val, 1 if notify_enabled else 0, now, int(loc_id), uid))
            target_id = int(loc_id)
        else:
            count = conn.execute("SELECT COUNT(*) FROM user_alert_locations WHERE user_id=?", (uid,)).fetchone()[0]
            if count >= MAX_USER_LOCATIONS:
                raise ValueError(f"Можна зберегти максимум {MAX_USER_LOCATIONS} локацій")
            make_primary = True if (count == 0 or is_primary) else False
            if make_primary:
                conn.execute("UPDATE user_alert_locations SET is_primary=0 WHERE user_id=?", (uid,))
            cur = conn.execute("""
                INSERT INTO user_alert_locations
                (user_id, label, icon, oblast, raion, locality, region_id, lat, lon,
                 uav_radius_km, missile_radius_km, is_primary, notify_enabled, created_at, updated_at)
                VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
            """, (uid, safe_label, safe_icon, oblast, raion or "", locality or "", region_id or "",
                  lat, lon, safe_uav_r, safe_mis_r, 1 if make_primary else 0, 1 if notify_enabled else 0, now, now))
            target_id = cur.lastrowid

        _sync_primary_to_legacy_sub(conn, uid, chat_id=chat_id)
        conn.commit()
        row = conn.execute("""
            SELECT id, user_id, label, icon, oblast, raion, locality, region_id, lat, lon,
                   uav_radius_km, missile_radius_km, is_primary, notify_enabled, created_at, updated_at
            FROM user_alert_locations WHERE id=?
        """, (target_id,)).fetchone()
        return _row_to_loc(row)


async def upsert_user_location(**kwargs) -> Dict[str, Any]:
    return await asyncio.to_thread(_upsert_user_location_sync, **kwargs)


def _set_primary_location_sync(user_id: int, loc_id: int) -> bool:
    uid = int(user_id)
    now = _utc_now_iso()
    with _connect_sync() as conn:
        exists = conn.execute("SELECT 1 FROM user_alert_locations WHERE id=? AND user_id=?", (int(loc_id), uid)).fetchone()
        if not exists:
            return False
        conn.execute("UPDATE user_alert_locations SET is_primary=0, updated_at=? WHERE user_id=?", (now, uid))
        conn.execute("UPDATE user_alert_locations SET is_primary=1, updated_at=? WHERE id=? AND user_id=?", (now, int(loc_id), uid))
        _sync_primary_to_legacy_sub(conn, uid)
        conn.commit()
        return True


async def set_primary_location(user_id: int, loc_id: int) -> bool:
    return await asyncio.to_thread(_set_primary_location_sync, user_id, loc_id)


def _delete_user_location_sync(user_id: int, loc_id: int) -> bool:
    uid = int(user_id)
    with _connect_sync() as conn:
        cur = conn.execute("DELETE FROM user_alert_locations WHERE id=? AND user_id=?", (int(loc_id), uid))
        if cur.rowcount == 0:
            return False
        _sync_primary_to_legacy_sub(conn, uid)
        conn.commit()
        return True


async def delete_user_location(user_id: int, loc_id: int) -> bool:
    return await asyncio.to_thread(_delete_user_location_sync, user_id, loc_id)


def _get_user_preferences_sync(user_id: int) -> Dict[str, Any]:
    uid = int(user_id)
    with _connect_sync() as conn:
        row = conn.execute("""
            SELECT COALESCE(p.sound_enabled, s.sound_enabled, 1),
                   COALESCE(p.quiet_start, ''),
                   COALESCE(p.quiet_end, ''),
                   COALESCE(p.quiet_bypass_red, 1),
                   COALESCE(p.putin_check_enabled, s.putin_check_enabled, 1),
                   COALESCE(p.show_trajectories, 1),
                   COALESCE(p.show_radar_rings, 1),
                   COALESCE(p.show_tot_layer, 1),
                   COALESCE(p.map_source_mode, 'dual'),
                   COALESCE(p.voice_alerts, 0)
            FROM (SELECT ? AS uid) x
            LEFT JOIN user_alert_preferences p ON p.user_id = x.uid
            LEFT JOIN alert_subscriptions s ON s.user_id = x.uid
        """, (uid,)).fetchone()
        return {
            "sound_enabled": bool(row[0]),
            "quiet_start": row[1] or "",
            "quiet_end": row[2] or "",
            "quiet_bypass_red": bool(row[3]),
            "putin_check_enabled": bool(row[4]),
            "show_trajectories": bool(row[5]),
            "show_radar_rings": bool(row[6]),
            "show_tot_layer": bool(row[7]),
            "map_source_mode": row[8] if row[8] in ("dual", "official", "neptun") else "dual",
            "voice_alerts": bool(row[9]),
        }


async def get_user_preferences(user_id: int) -> Dict[str, Any]:
    return await asyncio.to_thread(_get_user_preferences_sync, user_id)


def _update_user_preferences_sync(user_id: int, **kwargs) -> Dict[str, Any]:
    uid = int(user_id)
    cur = _get_user_preferences_sync(uid)
    now = _utc_now_iso()

    def _clean_hhmm(val: Any) -> str:
        s = str(val or "").strip()
        if not s:
            return ""
        if len(s) == 5 and s[2] == ":" and s[:2].isdigit() and s[3:].isdigit():
            hh, mm = int(s[:2]), int(s[3:])
            if 0 <= hh <= 23 and 0 <= mm <= 59:
                return f"{hh:02d}:{mm:02d}"
        return ""

    sound = int(bool(kwargs.get("sound_enabled", cur["sound_enabled"])))
    q_start = _clean_hhmm(kwargs.get("quiet_start", cur["quiet_start"]))
    q_end = _clean_hhmm(kwargs.get("quiet_end", cur["quiet_end"]))
    q_bypass = int(bool(kwargs.get("quiet_bypass_red", cur["quiet_bypass_red"])))
    putin = int(bool(kwargs.get("putin_check_enabled", cur["putin_check_enabled"])))
    traj = int(bool(kwargs.get("show_trajectories", cur["show_trajectories"])))
    rings = int(bool(kwargs.get("show_radar_rings", cur["show_radar_rings"])))
    tot = int(bool(kwargs.get("show_tot_layer", cur["show_tot_layer"])))
    mode = str(kwargs.get("map_source_mode", cur["map_source_mode"]))
    if mode not in ("dual", "official", "neptun"):
        mode = "dual"
    voice = int(bool(kwargs.get("voice_alerts", cur["voice_alerts"])))

    with _connect_sync() as conn:
        conn.execute("""
            INSERT INTO user_alert_preferences
            (user_id, sound_enabled, quiet_start, quiet_end, quiet_bypass_red,
             putin_check_enabled, show_trajectories, show_radar_rings, show_tot_layer,
             map_source_mode, voice_alerts, updated_at)
            VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
            ON CONFLICT(user_id) DO UPDATE SET
                sound_enabled=excluded.sound_enabled,
                quiet_start=excluded.quiet_start,
                quiet_end=excluded.quiet_end,
                quiet_bypass_red=excluded.quiet_bypass_red,
                putin_check_enabled=excluded.putin_check_enabled,
                show_trajectories=excluded.show_trajectories,
                show_radar_rings=excluded.show_radar_rings,
                show_tot_layer=excluded.show_tot_layer,
                map_source_mode=excluded.map_source_mode,
                voice_alerts=excluded.voice_alerts,
                updated_at=excluded.updated_at
        """, (uid, sound, q_start, q_end, q_bypass, putin, traj, rings, tot, mode, voice, now))
        # Keep legacy alert_subscriptions columns synced
        conn.execute(
            "UPDATE alert_subscriptions SET sound_enabled=?, putin_check_enabled=?, updated_at=? WHERE user_id=?",
            (sound, putin, now, uid),
        )
        conn.commit()
    return _get_user_preferences_sync(uid)


async def update_user_preferences(user_id: int, **kwargs) -> Dict[str, Any]:
    return await asyncio.to_thread(_update_user_preferences_sync, user_id, **kwargs)


def _get_all_notifiable_locations_sync() -> List[Dict[str, Any]]:
    """Returns all enabled user locations joined with chat metadata and preferences."""
    with _connect_sync() as conn:
        rows = conn.execute("""
            SELECT l.id, l.user_id, COALESCE(s.chat_id, l.user_id), l.label, l.icon,
                   l.oblast, l.raion, l.locality, l.region_id, l.lat, l.lon,
                   l.uav_radius_km, l.missile_radius_km, l.is_primary,
                   COALESCE(s.last_alert_msg_id, 0),
                   COALESCE(s.awaiting_location, 0),
                   COALESCE(p.sound_enabled, s.sound_enabled, 1),
                   COALESCE(p.putin_check_enabled, s.putin_check_enabled, 1),
                   COALESCE(p.quiet_start, ''),
                   COALESCE(p.quiet_end, ''),
                   COALESCE(p.quiet_bypass_red, 1)
            FROM user_alert_locations l
            LEFT JOIN alert_subscriptions s ON s.user_id = l.user_id
            LEFT JOIN user_alert_preferences p ON p.user_id = l.user_id
            WHERE l.notify_enabled = 1 AND l.oblast IS NOT NULL AND l.oblast != ''
            ORDER BY l.user_id, l.is_primary DESC, l.id ASC
        """).fetchall()
        result = []
        for r in rows:
            result.append({
                "location_id": r[0],
                "user_id": r[1],
                "chat_id": r[2],
                "label": r[3] or "Дім",
                "icon": r[4] or "🏠",
                "oblast": r[5],
                "raion": r[6] or "",
                "locality": r[7] or "",
                "region_id": r[8] or "",
                "lat": r[9],
                "lon": r[10],
                "uav_radius_km": int(r[11]) if r[11] is not None else 110,
                "missile_radius_km": int(r[12]) if r[12] is not None else 180,
                "is_primary": bool(r[13]),
                "last_alert_msg_id": int(r[14]) if r[14] else None,
                "awaiting_location": bool(r[15]),
                "sound_enabled": bool(r[16]),
                "putin_check_enabled": bool(r[17]),
                "quiet_start": r[18] or "",
                "quiet_end": r[19] or "",
                "quiet_bypass_red": bool(r[20]),
            })
        return result


async def get_all_notifiable_locations() -> List[Dict[str, Any]]:
    return await asyncio.to_thread(_get_all_notifiable_locations_sync)


# --- ІСТОРІЯ ТРИВОГ ---

def record_alert_history_sync(
    user_id: int,
    chat_id: int,
    oblast: str,
    raion: str,
    locality: str,
    alert_type: str,
    max_level: str,
    reasons: str,
    started_at: str,
    ended_at: str,
    duration_seconds: int,
    started_at_iso: str = "",
    ended_at_iso: str = "",
) -> None:
    if not started_at or int(duration_seconds) < 1:
        return
    now_iso = _utc_now_iso()
    with _connect_sync() as conn:
        conn.execute("""
            INSERT INTO alert_history (
                user_id, chat_id, oblast, raion, locality, alert_type, max_level,
                reasons, started_at, ended_at, duration_seconds, created_at,
                started_at_iso, ended_at_iso
            ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
        """, (
            int(user_id), int(chat_id), oblast or "", raion or "", locality or "",
            alert_type or "AIR", max_level or "red", reasons or "",
            started_at or "", ended_at or "", int(duration_seconds), now_iso,
            started_at_iso or "", ended_at_iso or now_iso,
        ))
        conn.commit()


async def record_alert_history(
    user_id: int,
    chat_id: int,
    oblast: str,
    raion: str,
    locality: str,
    alert_type: str,
    max_level: str,
    reasons: str,
    started_at: str,
    ended_at: str,
    duration_seconds: int,
    started_at_iso: str = "",
    ended_at_iso: str = "",
) -> None:
    return await asyncio.to_thread(
        record_alert_history_sync,
        user_id, chat_id, oblast, raion, locality, alert_type, max_level,
        reasons, started_at, ended_at, duration_seconds, started_at_iso, ended_at_iso,
    )


def get_user_alert_history_sync(user_id: int, limit: int = 5) -> list[dict]:
    with _connect_sync() as conn:
        rows = conn.execute("""
            SELECT id, oblast, raion, locality, alert_type, max_level, reasons,
                   started_at, ended_at, duration_seconds, created_at, started_at_iso, ended_at_iso
            FROM alert_history
            WHERE user_id=? AND started_at != '' AND started_at IS NOT NULL
            ORDER BY id DESC LIMIT ?
        """, (int(user_id), int(limit))).fetchall()
        return [
            {
                "id": r[0],
                "oblast": r[1],
                "raion": r[2],
                "locality": r[3],
                "alert_type": r[4] or "AIR",
                "max_level": r[5] or "red",
                "reasons": r[6] or "",
                "started_at": r[7],
                "ended_at": r[8],
                "duration_seconds": int(r[9] or 0),
                "created_at": r[10],
                "started_at_iso": r[11] or "",
                "ended_at_iso": r[12] or "",
            }
            for r in rows
        ]


async def get_user_alert_history(user_id: int, limit: int = 5) -> list[dict]:
    return await asyncio.to_thread(get_user_alert_history_sync, user_id, limit)


def get_user_alert_stats_sync(user_id: int, days: int = 7) -> dict:
    cutoff = (_utc_now() - timedelta(days=days)).isoformat()
    with _connect_sync() as conn:
        row = conn.execute("""
            SELECT COUNT(*), COALESCE(SUM(duration_seconds), 0),
                   COALESCE(AVG(duration_seconds), 0), COALESCE(MAX(duration_seconds), 0)
            FROM alert_history
            WHERE user_id=? AND created_at >= ? AND started_at != '' AND started_at IS NOT NULL
        """, (int(user_id), cutoff)).fetchone()
        return {
            "total_count": int(row[0] or 0) if row else 0,
            "total_seconds": int(row[1] or 0) if row else 0,
            "avg_seconds": int(row[2] or 0) if row else 0,
            "max_seconds": int(row[3] or 0) if row else 0,
        }


async def get_user_alert_stats(user_id: int, days: int = 7) -> dict:
    return await asyncio.to_thread(get_user_alert_stats_sync, user_id, days)


def _get_user_alert_history_detailed_sync(user_id: int, days: int = 7, limit: int = 50) -> Dict[str, Any]:
    safe_days = 30 if int(days) >= 30 else 7
    now_kyiv = _utc_now().astimezone(KYIV_TZ)
    cutoff_utc = (_utc_now() - timedelta(days=safe_days)).isoformat()

    with _connect_sync() as conn:
        rows = conn.execute("""
            SELECT id, oblast, raion, locality, alert_type, max_level, reasons,
                   started_at, ended_at, duration_seconds, created_at, started_at_iso, ended_at_iso
            FROM alert_history
            WHERE user_id=? AND created_at >= ? AND started_at != '' AND started_at IS NOT NULL
            ORDER BY id DESC LIMIT ?
        """, (int(user_id), cutoff_utc, int(limit))).fetchall()

    # Build daily chart buckets in Kyiv TZ
    buckets: Dict[str, Dict[str, Any]] = {}
    for offset in range(safe_days - 1, -1, -1):
        d = (now_kyiv - timedelta(days=offset)).date()
        key = d.isoformat()
        buckets[key] = {"date": key, "label": d.strftime("%d.%m"), "count": 0, "duration_seconds": 0}

    records = []
    for r in rows:
        dur = int(r[9] or 0)
        created_dt = _parse_iso_utc(r[10])
        if created_dt:
            day_key = created_dt.astimezone(KYIV_TZ).date().isoformat()
            if day_key in buckets:
                buckets[day_key]["count"] += 1
                buckets[day_key]["duration_seconds"] += dur
        records.append({
            "id": r[0],
            "oblast": r[1] or "",
            "raion": r[2] or "",
            "locality": r[3] or "",
            "alert_type": r[4] or "AIR",
            "max_level": r[5] or "red",
            "reasons": r[6] or "",
            "started_at": r[7] or "",
            "ended_at": r[8] or "",
            "duration_seconds": dur,
            "created_at": r[10] or "",
            "source": "local",
        })

    stats = get_user_alert_stats_sync(user_id, days=safe_days)
    return {
        "days": safe_days,
        "stats": stats,
        "chart": list(buckets.values()),
        "records": records,
    }


async def get_user_alert_history_detailed(user_id: int, days: int = 7, limit: int = 50) -> Dict[str, Any]:
    return await asyncio.to_thread(_get_user_alert_history_detailed_sync, user_id, days, limit)


init_db()
