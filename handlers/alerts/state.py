"""
Shared runtime state for air raid alerts monitoring, per-user locks, and cooldowns.
"""

import asyncio
from typing import Dict, Set

_user_last_alert_state: Dict[int, str] = {}          # user_id -> level ("green", "yellow", "red")
_user_last_alert_type: Dict[int, str] = {}           # user_id -> alert_type ("AIR", "ARTILLERY", ...)
_user_last_threat_signature: Dict[int, tuple] = {}   # user_id -> signature tuple
_user_last_auto_edit_time: Dict[int, float] = {}     # user_id -> last auto-edit timestamp
_user_last_manual_refresh: Dict[int, float] = {}     # user_id -> last manual refresh timestamp
_user_last_putin_date: Dict[int, str] = {}           # user_id -> "DD.MM.YYYY"
_user_active_alert_meta: Dict[int, dict] = {}        # user_id -> active alert metadata
_user_active_msg_ids: Dict[int, Set[int]] = {}       # user_id -> set of active bot message IDs
_user_last_msg_kind: Dict[int, str] = {}             # user_id -> "status" | "map" | "menu" | "history"
_user_failed_send_anchor: Dict[int, int] = {}        # user_id -> last known msg_id before timeout
_user_last_send_attempt: Dict[int, float] = {}       # user_id -> last failed send timestamp
_user_loc_states: Dict[tuple, dict] = {}             # (user_id, loc_id) -> {"level": ..., "alert_type": ..., "meta": ...}
_user_locks: Dict[int, asyncio.Lock] = {}            # user_id -> asyncio.Lock


def get_user_lock(user_id: int) -> asyncio.Lock:
    uid = int(user_id)
    lock = _user_locks.get(uid)
    if lock is None:
        lock = asyncio.Lock()
        _user_locks[uid] = lock
    return lock


def clear_user_state(user_id: int) -> None:
    """Clears ALL runtime state entries for a user (on disable, block, or removal)."""
    uid = int(user_id)
    _user_last_alert_state.pop(uid, None)
    _user_last_alert_type.pop(uid, None)
    _user_last_threat_signature.pop(uid, None)
    _user_last_auto_edit_time.pop(uid, None)
    _user_last_manual_refresh.pop(uid, None)
    _user_last_putin_date.pop(uid, None)
    _user_active_alert_meta.pop(uid, None)
    _user_active_msg_ids.pop(uid, None)
    _user_last_msg_kind.pop(uid, None)
    _user_failed_send_anchor.pop(uid, None)
    _user_last_send_attempt.pop(uid, None)
    for k in [k for k in _user_loc_states.keys() if k[0] == uid]:
        _user_loc_states.pop(k, None)
