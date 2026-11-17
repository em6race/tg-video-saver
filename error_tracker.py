import os
import sys
import json
import time
import hashlib
import traceback
import logging
import subprocess
from datetime import datetime, timezone, timedelta
from typing import Optional, Dict, Any, List

try:
    import pytz
    KYIV_TZ = pytz.timezone("Europe/Kiev")
except ImportError:
    KYIV_TZ = timezone(timedelta(hours=3))

logger = logging.getLogger(__name__)

BASE_DIR = os.path.dirname(os.path.abspath(__file__))
ERROR_DIR = os.path.join(BASE_DIR, "logs", "errors")
os.makedirs(ERROR_DIR, exist_ok=True)


def _get_now_kyiv() -> datetime:
    if hasattr(KYIV_TZ, "localize"):
        return datetime.now(KYIV_TZ)
    return datetime.now(timezone.utc).astimezone(KYIV_TZ)


def _extract_location(exc: Optional[Exception]) -> Dict[str, Any]:
    if not exc or not hasattr(exc, "__traceback__") or not exc.__traceback__:
        return {"file": "unknown", "line": 0, "function": "unknown", "code": ""}

    tb_frames = traceback.extract_tb(exc.__traceback__)
    target_frame = None
    for f in reversed(tb_frames):
        if not any(skip in f.filename for skip in ("site-packages", "lib/python", "lib\\python", "importlib")):
            target_frame = f
            break
    if not target_frame and tb_frames:
        target_frame = tb_frames[-1]

    if not target_frame:
        return {"file": "unknown", "line": 0, "function": "unknown", "code": ""}

    try:
        rel_file = os.path.relpath(target_frame.filename, BASE_DIR).replace("\\", "/")
    except Exception:
        rel_file = os.path.basename(target_frame.filename)

    return {
        "file": rel_file,
        "line": target_frame.lineno,
        "function": target_frame.name,
        "code": target_frame.line.strip() if target_frame.line else "",
    }


def sys_has_exc() -> bool:
    return sys.exc_info()[0] is not None


def record_error(
    exc: Optional[Exception],
    update: Any = None,
    context: Any = None,
    action: Optional[str] = None,
    reason: Optional[str] = None,
) -> Dict[str, Any]:
    """
    Records an exception or error into logs/errors/<id>.json.
    Automatically de-duplicates errors of the same type/file/line if seen within 5 minutes.
    Triggers background auto-healing if AUTO_HEAL is enabled.
    """
    now = _get_now_kyiv()
    now_iso = now.isoformat()
    now_ts = time.time()

    err_type = type(exc).__name__ if exc else "GenericError"
    err_msg = str(exc) if exc else (reason or "Error without description")
    loc = _extract_location(exc)

    if exc and hasattr(exc, "__traceback__") and exc.__traceback__:
        tb_string = "".join(traceback.format_exception(None, exc, exc.__traceback__))
    else:
        tb_string = traceback.format_exc() if sys_has_exc() else ""

    # User info extraction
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
                action = update.callback_query.data
        elif getattr(update, "message", None):
            update_type = "message"
            if not action and update.message.text:
                action = update.message.text[:100]

    # De-duplication fingerprint: err_type + file + line
    sig_raw = f"{err_type}:{loc['file']}:{loc['line']}"
    sig_hash = hashlib.sha256(sig_raw.encode("utf-8")).hexdigest()[:8]

    # Check recent files for deduplication
    try:
        for fname in os.listdir(ERROR_DIR):
            if fname.endswith(".json") and sig_hash in fname:
                fpath = os.path.join(ERROR_DIR, fname)
                try:
                    with open(fpath, "r", encoding="utf-8") as f:
                        data = json.load(f)
                    if data.get("status") == "unresolved":
                        last_ts = data.get("last_seen_ts", 0)
                        if (now_ts - last_ts) < 300:
                            data["occurrences"] = data.get("occurrences", 1) + 1
                            data["last_seen"] = now_iso
                            data["last_seen_ts"] = now_ts
                            if user_id:
                                data.setdefault("recent_users", [])
                                if user_id not in [u.get("id") for u in data["recent_users"]]:
                                    data["recent_users"].append({"id": user_id, "username": username, "name": full_name})
                            with open(fpath, "w", encoding="utf-8") as f:
                                json.dump(data, f, ensure_ascii=False, indent=2)
                            return data
                except Exception as read_err:
                    logger.debug(f"Could not read existing error file {fpath}: {read_err}")
    except Exception as scan_err:
        logger.debug(f"Error scanning error directory: {scan_err}")

    # Generate new error ID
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
    try:
        with open(target_file, "w", encoding="utf-8") as f:
            json.dump(error_payload, f, ensure_ascii=False, indent=2)
        logger.info(f"Recorded bug incident to {target_file}")

        # Trigger Autonomous Self-Healing if enabled
        if os.environ.get("AUTO_HEAL", "true").lower() in ("true", "1", "yes"):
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
                    logger.info(f"🚀 Triggered Auto-Heal background task for {error_id}")
            except Exception as heal_err:
                logger.warning(f"Failed to spawn auto-heal: {heal_err}")

    except Exception as write_err:
        logger.error(f"Failed to record error to {target_file}: {write_err}")

    return error_payload


def get_unresolved_errors(limit: int = 20) -> List[Dict[str, Any]]:
    """Returns a list of all unresolved errors sorted by last_seen descending."""
    results = []
    if not os.path.exists(ERROR_DIR):
        return results

    try:
        files = [f for f in os.listdir(ERROR_DIR) if f.endswith(".json")]
        for fname in sorted(files, reverse=True):
            fpath = os.path.join(ERROR_DIR, fname)
            try:
                with open(fpath, "r", encoding="utf-8") as f:
                    data = json.load(f)
                if data.get("status") == "unresolved":
                    results.append(data)
                    if len(results) >= limit:
                        break
            except Exception:
                continue
    except Exception as e:
        logger.warning(f"Error reading error files: {e}")

    return results


def mark_error_resolved(error_id: str, note: str = "") -> bool:
    """Marks an error JSON as resolved with timestamp and explanation."""
    if not os.path.exists(ERROR_DIR):
        return False

    for fname in os.listdir(ERROR_DIR):
        if fname.endswith(".json") and (fname == f"{error_id}.json" or error_id in fname):
            fpath = os.path.join(ERROR_DIR, fname)
            try:
                with open(fpath, "r", encoding="utf-8") as f:
                    data = json.load(f)
                now_iso = _get_now_kyiv().isoformat()
                data["status"] = "resolved"
                data["resolution"] = {
                    "resolved": True,
                    "resolved_at": now_iso,
                    "note": note or "Fixed by AI agent",
                }
                with open(fpath, "w", encoding="utf-8") as f:
                    json.dump(data, f, ensure_ascii=False, indent=2)
                return True
            except Exception as e:
                logger.error(f"Failed to mark error {error_id} resolved: {e}")
                return False
    return False


def format_error_summary() -> str:
    """Returns human-readable summary of unresolved bugs."""
    errors = get_unresolved_errors()
    if not errors:
        return "✅ **Невирішених багів немає!** Бот працює стабільно."

    lines = [f"🐛 **Знайдено невирішених багів: {len(errors)}**\n"]
    for i, err in enumerate(errors, 1):
        err_id = err.get("id")
        err_type = err.get("error_type", "Error")
        loc = err.get("location", {})
        loc_str = f"{loc.get('file', 'unknown')}:{loc.get('line', '?')}"
        occ = err.get("occurrences", 1)
        occ_str = f" (повторів: {occ})" if occ > 1 else ""
        msg = err.get("error_message", "")[:80]
        action = err.get("context", {}).get("action")
        action_str = f" | дія: `{action}`" if action else ""

        lines.append(f"**{i}.** `#{err_id}`\n• **{err_type}** у `{loc_str}`{occ_str}\n• Опис: {msg}{action_str}")

    return "\n\n".join(lines)
