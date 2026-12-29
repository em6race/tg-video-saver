import os
import re
import sys
import html
import json
import time
import hashlib
import traceback
import logging
import subprocess
from pathlib import Path
from datetime import datetime, timezone, timedelta
from typing import Optional, Dict, Any, List

try:
    from zoneinfo import ZoneInfo
    KYIV_TZ = ZoneInfo("Europe/Kyiv")
except Exception:
    KYIV_TZ = timezone(timedelta(hours=2))

logger = logging.getLogger(__name__)

BASE_DIR = os.path.dirname(os.path.abspath(__file__))
BASE_PATH = Path(BASE_DIR).resolve()
ERROR_DIR = os.path.join(BASE_DIR, "logs", "errors")
os.makedirs(ERROR_DIR, exist_ok=True)

_ERROR_ID_RE = re.compile(r"^[A-Za-z0-9_-]{3,120}$")
_DEDUP_UNRESOLVED_SEC = 300.0
_DEDUP_RESOLVED_COOLDOWN_SEC = 900.0  # 15 min cooldown after resolution to prevent heal loops
_SKIP_PARTS = ("venv", ".venv", "site-packages", "dist-packages", "lib/python", "lib\\python", "importlib")


def _get_now_kyiv() -> datetime:
    return datetime.now(timezone.utc).astimezone(KYIV_TZ)


def _atomic_write_json(fpath: str, payload: Dict[str, Any]) -> None:
    os.makedirs(os.path.dirname(fpath), exist_ok=True)
    tmp_path = f"{fpath}.{os.getpid()}.{int(time.time() * 1000)}.tmp"
    try:
        with open(tmp_path, "w", encoding="utf-8") as f:
            json.dump(payload, f, ensure_ascii=False, indent=2)
            f.flush()
            try:
                os.fsync(f.fileno())
            except OSError:
                pass
        os.replace(tmp_path, fpath)
    finally:
        if os.path.exists(tmp_path):
            try:
                os.remove(tmp_path)
            except OSError:
                pass


def _is_valid_error_id(error_id: str) -> bool:
    return bool(error_id and _ERROR_ID_RE.match(error_id))


def _is_project_source_frame(filename: str) -> bool:
    if not filename:
        return False
    low = filename.replace("\\", "/").lower()
    if any(part in low for part in _SKIP_PARTS):
        return False
    try:
        resolved = Path(filename).resolve()
        return resolved.is_relative_to(BASE_PATH) and resolved.suffix == ".py"
    except Exception:
        return False


def _extract_location(exc: Optional[Exception]) -> Dict[str, Any]:
    if not exc or not hasattr(exc, "__traceback__") or not exc.__traceback__:
        return {"file": "unknown", "line": 0, "function": "unknown", "code": ""}

    tb_frames = traceback.extract_tb(exc.__traceback__)
    target_frame = None
    for f in reversed(tb_frames):
        if _is_project_source_frame(f.filename):
            target_frame = f
            break

    # NEVER fall back to stdlib / venv / site-packages frames!
    if not target_frame:
        return {"file": "unknown", "line": 0, "function": "unknown", "code": ""}

    try:
        rel_file = str(Path(target_frame.filename).resolve().relative_to(BASE_PATH)).replace("\\", "/")
    except Exception:
        return {"file": "unknown", "line": 0, "function": "unknown", "code": ""}

    return {
        "file": rel_file,
        "line": target_frame.lineno or 0,
        "function": target_frame.name or "unknown",
        "code": (target_frame.line or "").strip()[:240],
    }


def sys_has_exc() -> bool:
    return sys.exc_info()[0] is not None


def _auto_heal_enabled() -> bool:
    # Safe default is FALSE (opt-in via AUTO_HEAL=true in .env)
    return os.getenv("AUTO_HEAL", "false").strip().lower() in ("true", "1", "yes", "on")


def record_error(
    exc: Optional[Exception],
    update: Any = None,
    context: Any = None,
    action: Optional[str] = None,
    reason: Optional[str] = None,
) -> Dict[str, Any]:
    """
    Records an exception into logs/errors/<id>.json atomically.
    De-duplicates by fingerprint across unresolved (5 min) and recently resolved (15 min) incidents.
    Only spawns auto_heal.py if AUTO_HEAL=true explicitly AND error is brand-new.
    """
    now = _get_now_kyiv()
    now_iso = now.isoformat()
    now_ts = time.time()

    err_type = type(exc).__name__ if exc else "GenericError"
    err_msg = (str(exc) if exc else (reason or "Error without description"))[:1000]
    loc = _extract_location(exc)

    if exc and hasattr(exc, "__traceback__") and exc.__traceback__:
        tb_string = "".join(traceback.format_exception(exc))
    else:
        tb_string = traceback.format_exc() if sys_has_exc() else ""
    if len(tb_string) > 8000:
        tb_string = tb_string[-8000:]

    user_id = None
    username = None
    full_name = None
    chat_id = None
    update_type = "unknown"

    if update:
        user = getattr(update, "effective_user", None)
        if user:
            user_id = user.id
            username = user.username
            full_name = user.full_name
        chat = getattr(update, "effective_chat", None)
        if chat:
            chat_id = chat.id

        if getattr(update, "callback_query", None):
            update_type = "callback_query"
            if not action:
                action = (update.callback_query.data or "")[:100]
        elif getattr(update, "message", None):
            update_type = "message"
            if not action and update.message.text:
                action = update.message.text[:100]

    sig_raw = f"{err_type}:{loc['file']}:{loc['line']}"
    sig_hash = hashlib.sha256(sig_raw.encode("utf-8")).hexdigest()[:8]

    # De-duplicate across unresolved and recently resolved incidents
    try:
        for fname in os.listdir(ERROR_DIR):
            if not fname.endswith(".json") or sig_hash not in fname:
                continue
            fpath = os.path.join(ERROR_DIR, fname)
            try:
                with open(fpath, "r", encoding="utf-8") as f:
                    data = json.load(f)
            except Exception as read_err:
                logger.debug(f"Could not read existing error file {fpath}: {read_err}")
                continue

            status = data.get("status")
            last_ts = float(data.get("last_seen_ts") or 0)
            elapsed = now_ts - last_ts

            if status == "unresolved" and elapsed < _DEDUP_UNRESOLVED_SEC:
                data["occurrences"] = int(data.get("occurrences", 1)) + 1
                data["last_seen"] = now_iso
                data["last_seen_ts"] = now_ts
                if user_id:
                    recent = data.setdefault("recent_users", [])
                    if user_id not in [u.get("id") for u in recent]:
                        recent.append({"id": user_id, "username": username, "name": full_name})
                        data["recent_users"] = recent[-10:]
                _atomic_write_json(fpath, data)
                data["_deduplicated"] = True
                data["_auto_heal_spawned"] = False
                return data

            if status == "resolved" and elapsed < _DEDUP_RESOLVED_COOLDOWN_SEC:
                data["occurrences_after_fix"] = int(data.get("occurrences_after_fix", 0)) + 1
                data["last_seen"] = now_iso
                data["last_seen_ts"] = now_ts
                _atomic_write_json(fpath, data)
                data["_deduplicated"] = True
                data["_auto_heal_spawned"] = False
                return data
    except Exception as scan_err:
        logger.debug(f"Error scanning error directory: {scan_err}")

    time_prefix = now.strftime("%Y%m%d_%H%M%S")
    rand_suffix = hashlib.sha256(f"{now_ts}:{sig_raw}".encode("utf-8")).hexdigest()[:4]
    error_id = f"err_{time_prefix}_{sig_hash}_{rand_suffix}"

    error_payload = {
        "id": error_id,
        "status": "unresolved",
        "created_at": now_iso,
        "last_seen": now_iso,
        "last_seen_ts": now_ts,
        "occurrences": 1,
        "error_type": err_type,
        "error_message": err_msg,
        "fingerprint": sig_hash,
        "location": loc,
        "traceback": tb_string,
        "user": {
            "id": user_id,
            "username": username,
            "full_name": full_name,
        },
        "context": {
            "update_type": update_type,
            "action": action,
            "chat_id": chat_id,
            "reason": reason,
        },
        "resolution": {
            "resolved": False,
            "resolved_at": None,
            "note": None,
        },
    }

    target_file = os.path.join(ERROR_DIR, f"{error_id}.json")
    spawned = False
    try:
        _atomic_write_json(target_file, error_payload)
        logger.info(f"Recorded bug incident to {target_file}")

        if _auto_heal_enabled() and loc["file"] != "unknown":
            try:
                auto_heal_script = os.path.join(BASE_DIR, "auto_heal.py")
                if os.path.exists(auto_heal_script):
                    subprocess.Popen(
                        [sys.executable, auto_heal_script, "--id", error_id],
                        cwd=BASE_DIR,
                        stdout=subprocess.DEVNULL,
                        stderr=subprocess.DEVNULL,
                        start_new_session=True if os.name != "nt" else False,
                    )
                    spawned = True
                    logger.info(f"Triggered Auto-Heal background task for {error_id}")
            except Exception as heal_err:
                logger.warning(f"Failed to spawn auto-heal: {heal_err}")
    except Exception as write_err:
        logger.error(f"Failed to record error to {target_file}: {write_err}")

    error_payload["_deduplicated"] = False
    error_payload["_auto_heal_spawned"] = spawned
    return error_payload


def find_error_file(error_id: str) -> Optional[str]:
    """Resolves an exact error_id (or unambiguous prefix) safely inside ERROR_DIR."""
    if not _is_valid_error_id(error_id) or not os.path.isdir(ERROR_DIR):
        return None
    exact = os.path.join(ERROR_DIR, f"{error_id}.json")
    if os.path.isfile(exact):
        return exact
    matches = [
        os.path.join(ERROR_DIR, fname)
        for fname in os.listdir(ERROR_DIR)
        if fname.endswith(".json") and fname[:-5].startswith(error_id)
    ]
    if len(matches) == 1:
        return matches[0]
    return None


def get_unresolved_errors(limit: int = 20) -> List[Dict[str, Any]]:
    """Returns unresolved errors sorted by last_seen_ts descending."""
    results: List[Dict[str, Any]] = []
    if not os.path.exists(ERROR_DIR):
        return results

    try:
        for fname in os.listdir(ERROR_DIR):
            if not fname.endswith(".json"):
                continue
            fpath = os.path.join(ERROR_DIR, fname)
            try:
                with open(fpath, "r", encoding="utf-8") as f:
                    data = json.load(f)
                if data.get("status") == "unresolved":
                    results.append(data)
            except Exception:
                continue
        results.sort(key=lambda d: float(d.get("last_seen_ts") or 0), reverse=True)
        return results[:limit]
    except Exception as e:
        logger.warning(f"Error reading error files: {e}")
        return results


def mark_error_resolved(error_id: str, note: str = "") -> bool:
    """Marks an exact (or unambiguous prefix) error JSON as resolved atomically."""
    fpath = find_error_file(error_id)
    if not fpath:
        return False
    try:
        with open(fpath, "r", encoding="utf-8") as f:
            data = json.load(f)
        now_iso = _get_now_kyiv().isoformat()
        data["status"] = "resolved"
        data["last_seen_ts"] = time.time()
        data["resolution"] = {
            "resolved": True,
            "resolved_at": now_iso,
            "note": (note or "Fixed by developer/AI agent")[:500],
        }
        _atomic_write_json(fpath, data)
        return True
    except Exception as e:
        logger.error(f"Failed to mark error {error_id} resolved: {e}")
        return False


def format_error_summary() -> str:
    """Returns HTML-safe human-readable summary of unresolved bugs (<= 3800 chars)."""
    errors = get_unresolved_errors()
    if not errors:
        return "✅ <b>Невирішених багів немає!</b> Бот працює стабільно."

    lines = [f"🐛 <b>Знайдено невирішених багів: {len(errors)}</b>"]
    total_len = len(lines[0])
    for i, err in enumerate(errors, 1):
        err_id = html.escape(str(err.get("id", "unknown")))
        err_type = html.escape(str(err.get("error_type", "Error")))
        loc = err.get("location") or {}
        loc_str = html.escape(f"{loc.get('file', 'unknown')}:{loc.get('line', '?')}")
        occ = int(err.get("occurrences", 1))
        occ_str = f" (повторів: {occ})" if occ > 1 else ""
        msg = html.escape(str(err.get("error_message", ""))[:100])
        entry = (
            f"\n<b>{i}.</b> <code>#{err_id}</code>\n"
            f"• <b>{err_type}</b> у <code>{loc_str}</code>{occ_str}\n"
            f"• Опис: {msg}"
        )
        if total_len + len(entry) > 3700:
            lines.append("\n<i>…інші записи приховано (ліміт довжини Telegram)</i>")
            break
        lines.append(entry)
        total_len += len(entry)

    return "\n".join(lines)
