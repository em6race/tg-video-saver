import os
import sys
import html
import time
import logging
import asyncio
from datetime import datetime, timezone, timedelta
from typing import Optional

try:
    from zoneinfo import ZoneInfo
    KYIV_TZ = ZoneInfo("Europe/Kyiv")
except Exception:
    KYIV_TZ = timezone(timedelta(hours=2))

from telegram.error import Forbidden, RetryAfter

from database import (
    set_user_last_alert_msg_id,
    get_all_enabled_subscriptions,
    get_all_notifiable_locations,
    get_user_subscription,
    disable_user_alerts,
    record_alert_history,
    add_alert_message_record,
    get_user_alert_message_ids,
    delete_alert_message_records,
)
from neptun_alerts import (
    data_hub,
    fetch_neptun_data,
    fetch_ukraine_alarm_data,
    get_regions_lookup,
    evaluate_user_alert_state,
    format_alert_message,
    make_threat_signature,
)
from keyboards import get_alert_inline_keyboard
from handlers.common import upgrade_media_dependencies
from handlers.alerts.state import (
    _user_last_alert_state,
    _user_last_alert_type,
    _user_last_threat_signature,
    _user_last_auto_edit_time,
    _user_last_putin_date,
    _user_active_alert_meta,
    _user_active_msg_ids,
    _user_last_msg_kind,
    _user_failed_send_anchor,
    _user_last_send_attempt,
    _user_loc_states,
    get_user_lock,
    clear_user_state,
)

logger = logging.getLogger(__name__)
BASE_DIR = os.path.dirname(os.path.dirname(os.path.dirname(os.path.abspath(__file__))))
ADMIN_ID = os.getenv("ADMIN_ID")


def _primary_admin_id() -> Optional[int]:
    raw = ADMIN_ID or ""
    for part in raw.split(","):
        cleaned = part.strip()
        if cleaned.lstrip("-").isdigit():
            try:
                return int(cleaned)
            except ValueError:
                pass
    return None


def is_message_missing_error(err: Exception) -> bool:
    msg = str(err).lower()
    markers = (
        "message to edit not found",
        "message can't be edited",
        "message to delete not found",
        "message can't be deleted",
        "message_id_invalid",
        "there is no text in the message to edit",
        "message not found",
    )
    return any(m in msg for m in markers)


def is_permanent_delete_error(err: Exception) -> bool:
    msg = str(err).lower()
    markers = (
        "message to delete not found",
        "message can't be deleted",
        "message_id_invalid",
        "chat not found",
        "message not found",
        "forbidden",
        "blocked",
        "deactivated",
    )
    return any(m in msg for m in markers)


def is_user_unreachable_error(err: Exception) -> bool:
    if isinstance(err, Forbidden):
        return True
    msg = str(err).lower()
    return any(
        m in msg
        for m in (
            "bot was blocked by the user",
            "user is deactivated",
            "chat not found",
            "bot can't initiate conversation",
        )
    )


def _is_quiet_time_now(quiet_start: str, quiet_end: str) -> bool:
    if not quiet_start or not quiet_end:
        return False
    try:
        now_dt = datetime.now(KYIV_TZ)
        cur_m = now_dt.hour * 60 + now_dt.minute
        sh, sm = map(int, quiet_start.split(":"))
        eh, em = map(int, quiet_end.split(":"))
        s_m = sh * 60 + sm
        e_m = eh * 60 + em
        if s_m == e_m:
            return False
        if s_m < e_m:
            return s_m <= cur_m < e_m
        return cur_m >= s_m or cur_m < e_m
    except Exception:
        return False


def _parse_alert_start_time(since_val: Optional[str] = None, fallback_ts: Optional[float] = None) -> tuple[str, float, str]:
    """Returns (formatted_kyiv_str, unix_ts, iso_utc_str)."""
    if fallback_ts is None:
        fallback_ts = time.time()

    if since_val:
        try:
            dt = datetime.fromisoformat(str(since_val).strip().replace("Z", "+00:00"))
            if dt.tzinfo is None:
                dt = dt.replace(tzinfo=timezone.utc)
            kyiv_dt = dt.astimezone(KYIV_TZ)
            return kyiv_dt.strftime("%H:%M (%d.%m)"), dt.timestamp(), dt.astimezone(timezone.utc).isoformat()
        except Exception:
            pass
        if "(" in str(since_val) and ")" in str(since_val):
            return str(since_val), fallback_ts, datetime.fromtimestamp(fallback_ts, timezone.utc).isoformat()

    utc_dt = datetime.fromtimestamp(fallback_ts, timezone.utc)
    return utc_dt.astimezone(KYIV_TZ).strftime("%H:%M (%d.%m)"), fallback_ts, utc_dt.isoformat()


async def sync_alert_state_and_history(
    user_id: int,
    chat_id: int,
    sub: dict,
    current_state: dict,
    now: Optional[float] = None,
) -> tuple[Optional[str], Optional[str]]:
    """
    Unified state & alert_history synchronizer used by BOTH monitoring loop AND manual /status/refresh.
    Returns (prev_level, prev_alert_type).
    """
    if now is None:
        now = time.time()
    curr_level = current_state.get("level", "green")
    curr_type = (current_state.get("alert_type") or "AIR").upper()
    prev_level = _user_last_alert_state.get(user_id)
    prev_type = _user_last_alert_type.get(user_id)

    if curr_level in ("red", "yellow"):
        meta = _user_active_alert_meta.get(user_id)
        if not meta:
            s_fmt, s_ts, s_iso = _parse_alert_start_time(current_state.get("since"), fallback_ts=now)
            _user_active_alert_meta[user_id] = {
                "started_at": s_fmt,
                "started_at_iso": s_iso,
                "alert_type": curr_type,
                "max_level": curr_level,
                "reasons": list(current_state.get("reasons") or []),
                "start_timestamp": s_ts,
            }
        else:
            if curr_level == "red":
                meta["max_level"] = "red"
            if curr_type in ("ARTILLERY", "URBAN_FIGHTS", "CHEMICAL", "NUCLEAR"):
                meta["alert_type"] = curr_type
            for r in (current_state.get("reasons") or []):
                if r not in meta["reasons"]:
                    meta["reasons"].append(r)
    elif curr_level == "green":
        meta = _user_active_alert_meta.pop(user_id, None)
        if prev_level in ("red", "yellow") and meta and meta.get("started_at"):
            dur_sec = max(1, int(now - meta["start_timestamp"]))
            now_kyiv_str = datetime.fromtimestamp(now, KYIV_TZ).strftime("%H:%M (%d.%m)")
            now_iso = datetime.fromtimestamp(now, timezone.utc).isoformat()
            reas_str = ", ".join(meta.get("reasons") or []) or ", ".join(current_state.get("reasons") or [])
            try:
                await record_alert_history(
                    user_id=user_id,
                    chat_id=chat_id,
                    oblast=(sub or {}).get("oblast", ""),
                    raion=(sub or {}).get("raion", ""),
                    locality=(sub or {}).get("locality", ""),
                    alert_type=meta.get("alert_type", "AIR"),
                    max_level=meta.get("max_level", prev_level),
                    reasons=reas_str,
                    started_at=meta["started_at"],
                    ended_at=now_kyiv_str,
                    duration_seconds=dur_sec,
                    started_at_iso=meta.get("started_at_iso", ""),
                    ended_at_iso=now_iso,
                )
            except Exception as hist_err:
                logger.error(f"Failed to record alert history for {user_id}: {hist_err}")

    _user_last_alert_state[user_id] = curr_level
    _user_last_alert_type[user_id] = curr_type
    _user_last_threat_signature[user_id] = make_threat_signature(current_state)
    return prev_level, prev_type


async def _collect_known_alert_msg_ids(user_id: int, sub: Optional[dict] = None, extra_msg_id: Optional[int] = None) -> set[int]:
    known_ids: set[int] = set()
    if sub and sub.get("last_alert_msg_id"):
        known_ids.add(int(sub["last_alert_msg_id"]))
    if extra_msg_id:
        known_ids.add(int(extra_msg_id))

    try:
        fresh_sub = await get_user_subscription(user_id)
        if fresh_sub and fresh_sub.get("last_alert_msg_id"):
            known_ids.add(int(fresh_sub["last_alert_msg_id"]))
    except Exception:
        pass

    try:
        for d_id in await get_user_alert_message_ids(user_id):
            if d_id:
                known_ids.add(int(d_id))
    except Exception as db_err:
        logger.debug(f"Could not load alert messages from DB for {user_id}: {db_err}")

    if user_id in _user_active_msg_ids:
        known_ids.update(int(x) for x in _user_active_msg_ids[user_id] if x)

    return known_ids


async def cleanup_stale_alert_messages(bot, chat_id: int, user_id: int, keep_msg_id: int) -> None:
    """Deletes tracked stale alert messages (NEVER blind-sweeping message_id ranges!)."""
    if user_id not in _user_active_msg_ids:
        try:
            db_ids = await get_user_alert_message_ids(user_id)
            _user_active_msg_ids[user_id] = {int(x) for x in db_ids if x}
        except Exception:
            _user_active_msg_ids[user_id] = set()

    if keep_msg_id:
        _user_active_msg_ids[user_id].add(int(keep_msg_id))

    stale_ids = [m_id for m_id in list(_user_active_msg_ids[user_id]) if m_id != keep_msg_id]
    if not stale_ids:
        return

    confirmed_deleted = []
    for m_id in sorted(stale_ids):
        try:
            await bot.delete_message(chat_id=chat_id, message_id=m_id)
            confirmed_deleted.append(m_id)
            _user_active_msg_ids[user_id].discard(m_id)
        except RetryAfter as ra:
            logger.debug(f"RetryAfter deleting stale msg {m_id} ({ra.retry_after}s)")
            break
        except Exception as del_err:
            if is_permanent_delete_error(del_err):
                confirmed_deleted.append(m_id)
                _user_active_msg_ids[user_id].discard(m_id)
            else:
                logger.debug(f"Transient error deleting stale msg {m_id} for {user_id}: {del_err}")

    if confirmed_deleted:
        try:
            await delete_alert_message_records(user_id, confirmed_deleted)
        except Exception:
            pass


async def replace_active_alert_message(
    bot,
    chat_id: int,
    user_id: int,
    sub: Optional[dict],
    new_msg_id: int,
    extra_msg_id_to_delete: Optional[int] = None,
    msg_kind: str = "status",
) -> None:
    """
    Registers the new active bot message (status, map, menu, history) and removes previously tracked ones.
    NOTE: Blind 60-ID phantom sweep was REMOVED because Telegram private chat message_ids are global per bot!
    """
    msg_ids_to_delete = await _collect_known_alert_msg_ids(user_id, sub=sub, extra_msg_id=extra_msg_id_to_delete)
    msg_ids_to_delete.discard(int(new_msg_id))
    _user_failed_send_anchor.pop(user_id, None)

    if sub is not None:
        sub["last_alert_msg_id"] = int(new_msg_id)
    _user_last_msg_kind[user_id] = msg_kind
    try:
        await set_user_last_alert_msg_id(user_id, int(new_msg_id))
        await add_alert_message_record(user_id, chat_id, int(new_msg_id))
    except Exception as db_err:
        logger.debug(f"Could not save new alert message ID {new_msg_id} for {user_id}: {db_err}")

    active_set = _user_active_msg_ids.setdefault(user_id, set())
    active_set.add(int(new_msg_id))

    confirmed_deleted = []
    for m_id in sorted(msg_ids_to_delete):
        try:
            await bot.delete_message(chat_id=chat_id, message_id=m_id)
            confirmed_deleted.append(m_id)
            active_set.discard(m_id)
        except RetryAfter:
            # Do NOT spam deletes or record unconfirmed IDs during rate limiting
            break
        except Exception as del_err:
            if is_permanent_delete_error(del_err):
                confirmed_deleted.append(m_id)
                active_set.discard(m_id)
            else:
                logger.warning(f"Transient error deleting old alert msg {m_id} for {user_id}: {del_err}")

    if confirmed_deleted:
        try:
            await delete_alert_message_records(user_id, confirmed_deleted)
        except Exception:
            pass


async def _handle_unreachable_user(user_id: int, err: Exception) -> None:
    logger.warning(f"User {user_id} unreachable ({err}); auto-disabling alert subscription.")
    try:
        await disable_user_alerts(user_id)
    except Exception as db_err:
        logger.error(f"Failed to disable blocked user {user_id}: {db_err}")
    clear_user_state(user_id)


async def repost_alert_message_to_bottom(
    bot,
    chat_id: int,
    user_id: int,
    sub: Optional[dict],
    current_state: dict,
    is_manual_check: bool = False,
    prev_level: Optional[str] = None,
    prev_alert_type: Optional[str] = None,
    extra_msg_id_to_delete: Optional[int] = None,
    force_silent: bool = False,
) -> bool:
    """Sends a fresh live status card to bottom of chat and removes prior tracked cards."""
    known_ids = await _collect_known_alert_msg_ids(user_id, sub=sub, extra_msg_id=extra_msg_id_to_delete)

    if user_id in _user_failed_send_anchor:
        try:
            await bot.get_me()
        except Exception:
            _user_last_send_attempt[user_id] = time.time()
            return False

    sound_enabled = sub.get("sound_enabled", True) if sub else True
    putin_enabled = sub.get("putin_check_enabled", True) if sub else True
    msg_text = format_alert_message(
        sub,
        current_state,
        is_manual_check=is_manual_check,
        prev_level=prev_level,
        prev_alert_type=prev_alert_type,
    )
    alert_kb = get_alert_inline_keyboard(sound_enabled, putin_enabled)
    is_silent = force_silent or (current_state.get("level") == "green") or (not sound_enabled)
    _user_last_putin_date[user_id] = datetime.now(KYIV_TZ).strftime("%d.%m.%Y")

    try:
        sent_msg = await bot.send_message(
            chat_id=chat_id,
            text=msg_text,
            reply_markup=alert_kb,
            parse_mode="HTML",
            disable_notification=is_silent,
            disable_web_page_preview=True,
        )
        _user_last_send_attempt.pop(user_id, None)
        await replace_active_alert_message(
            bot=bot,
            chat_id=chat_id,
            user_id=user_id,
            sub=sub,
            new_msg_id=sent_msg.message_id,
            extra_msg_id_to_delete=extra_msg_id_to_delete,
            msg_kind="status",
        )
        return True
    except Exception as send_err:
        if is_user_unreachable_error(send_err):
            await _handle_unreachable_user(user_id, send_err)
            return False
        _user_last_send_attempt[user_id] = time.time()
        if known_ids and user_id not in _user_failed_send_anchor:
            _user_failed_send_anchor[user_id] = max(known_ids)
        logger.warning(f"Could not repost alert message for {chat_id}: {send_err}")
        return False


async def _send_secondary_location_notice(bot, loc: dict, current_state: dict, prev_level: Optional[str], prev_type: Optional[str]) -> bool:
    """Sends a compact non-destructive notification for a non-primary saved location (e.g. Parents / Work)."""
    user_id = loc["user_id"]
    chat_id = loc["chat_id"]
    sound_enabled = loc.get("sound_enabled", True)
    quiet_hit = _is_quiet_time_now(loc.get("quiet_start", ""), loc.get("quiet_end", ""))
    bypass_red = bool(loc.get("quiet_bypass_red", True))
    has_incoming = any(t.get("is_towards_user") for t in (current_state.get("nearby_threats") or []))
    is_urgent = current_state.get("level") == "red" or has_incoming
    is_silent = (current_state.get("level") == "green") or (not sound_enabled) or (quiet_hit and not (bypass_red and is_urgent))

    badge = f"{loc.get('icon', '📍')} {loc.get('label', 'Локація')}"
    text = format_alert_message(
        loc,
        current_state,
        is_manual_check=False,
        prev_level=prev_level,
        prev_alert_type=prev_type,
        location_badge=badge,
    )
    kb = get_alert_inline_keyboard(sound_enabled, loc.get("putin_check_enabled", True))
    try:
        await bot.send_message(
            chat_id=chat_id,
            text=text,
            reply_markup=kb,
            parse_mode="HTML",
            disable_notification=is_silent,
            disable_web_page_preview=True,
        )
        return True
    except Exception as err:
        if is_user_unreachable_error(err):
            await _handle_unreachable_user(user_id, err)
        else:
            logger.warning(f"Failed sending secondary location alert ({badge}) to {user_id}: {err}")
        return False


async def _process_primary_subscriber(bot, sub: dict, alerts_data: dict, threats_data: dict, ua_data, regions_lookup: dict, now: float) -> None:
    user_id = sub["user_id"]
    chat_id = sub["chat_id"]

    async with get_user_lock(user_id):
        # Always re-read fresh subscription metadata inside lock so we NEVER wipe a freshly opened /map or /menu!
        fresh_sub = await get_user_subscription(user_id)
        if not fresh_sub or not fresh_sub.get("enabled") or not fresh_sub.get("oblast"):
            return
        if fresh_sub.get("awaiting_location"):
            # Do not destroy an active location-input prompt while user is typing a city!
            return

        last_msg_id = fresh_sub.get("last_alert_msg_id")
        last_kind = _user_last_msg_kind.get(user_id, "status")
        if last_msg_id and last_kind == "status":
            await cleanup_stale_alert_messages(bot, chat_id, user_id, last_msg_id)

        current_state = evaluate_user_alert_state(
            fresh_sub,
            alerts_data,
            threats_data,
            ua_data,
            regions_lookup=regions_lookup,
            trail_store=data_hub.trail_store,
        )
        curr_level = current_state["level"]
        curr_type = (current_state.get("alert_type") or "AIR").upper()
        prev_level = _user_last_alert_state.get(user_id)
        prev_type = _user_last_alert_type.get(user_id)
        current_sig = make_threat_signature(current_state)
        prev_sig = _user_last_threat_signature.get(user_id)
        last_auto_edit = _user_last_auto_edit_time.get(user_id, 0.0)
        sound_enabled = fresh_sub.get("sound_enabled", True)
        putin_enabled = fresh_sub.get("putin_check_enabled", True)
        alert_kb = get_alert_inline_keyboard(sound_enabled, putin_enabled)

        quiet_hit = _is_quiet_time_now(sub.get("quiet_start", ""), sub.get("quiet_end", ""))
        bypass_red = bool(sub.get("quiet_bypass_red", True))
        has_incoming = any(t.get("is_towards_user") for t in (current_state.get("nearby_threats") or []))
        force_silent = quiet_hit and not (bypass_red and (curr_level == "red" or has_incoming))

        # Backoff after a previous send timeout
        if user_id in _user_failed_send_anchor and (now - _user_last_send_attempt.get(user_id, 0.0) < 30.0):
            return

        if user_id in _user_failed_send_anchor and prev_level is not None and curr_level == prev_level:
            recovered = await repost_alert_message_to_bottom(
                bot=bot,
                chat_id=chat_id,
                user_id=user_id,
                sub=fresh_sub,
                current_state=current_state,
                is_manual_check=(curr_level == "green"),
                prev_level=prev_level,
                prev_alert_type=prev_type,
                force_silent=force_silent,
            )
            if recovered:
                await sync_alert_state_and_history(user_id, chat_id, fresh_sub, current_state, now)
                _user_last_auto_edit_time[user_id] = now
            return

        # Daily midnight Putin phrase refresh — ONLY on text status cards (NEVER on photo /map!)
        today_kyiv = datetime.now(KYIV_TZ).strftime("%d.%m.%Y")
        last_putin_date = _user_last_putin_date.get(user_id)
        if last_putin_date is None:
            _user_last_putin_date[user_id] = today_kyiv
        elif last_putin_date != today_kyiv:
            _user_last_putin_date[user_id] = today_kyiv
            if putin_enabled and last_msg_id and last_kind == "status" and curr_level == prev_level:
                msg_text = format_alert_message(fresh_sub, current_state, is_manual_check=(curr_level == "green"), prev_level=prev_level)
                try:
                    await bot.edit_message_text(
                        chat_id=chat_id,
                        message_id=last_msg_id,
                        text=msg_text,
                        reply_markup=alert_kb,
                        parse_mode="HTML",
                        disable_web_page_preview=True,
                    )
                except Exception as date_edit_err:
                    if is_user_unreachable_error(date_edit_err):
                        await _handle_unreachable_user(user_id, date_edit_err)
                        return
                    # Do NOT revert date on missing/photo message -> prevents 24h infinite retry loop!
                    logger.debug(f"Daily putin date edit skipped for {user_id}: {date_edit_err}")

        # Initial card after restart/new subscription
        if prev_level is None:
            if curr_level in ("red", "yellow"):
                await sync_alert_state_and_history(user_id, chat_id, fresh_sub, current_state, now)
            # If user is currently viewing a map/menu/history card and calm, don't abruptly wipe it
            if last_kind in ("map", "menu", "history") and curr_level == "green":
                _user_last_alert_state[user_id] = curr_level
                _user_last_alert_type[user_id] = curr_type
                _user_last_threat_signature[user_id] = current_sig
                return

            sent_ok = await repost_alert_message_to_bottom(
                bot=bot,
                chat_id=chat_id,
                user_id=user_id,
                sub=fresh_sub,
                current_state=current_state,
                is_manual_check=True,
                force_silent=(curr_level == "green" or force_silent),
            )
            if sent_ok:
                await sync_alert_state_and_history(user_id, chat_id, fresh_sub, current_state, now)
                _user_last_auto_edit_time[user_id] = now
            return

        # Level changed (green <-> yellow <-> red)
        if curr_level != prev_level:
            sent_ok = await repost_alert_message_to_bottom(
                bot=bot,
                chat_id=chat_id,
                user_id=user_id,
                sub=fresh_sub,
                current_state=current_state,
                is_manual_check=False,
                prev_level=prev_level,
                prev_alert_type=prev_type,
                force_silent=force_silent,
            )
            if sent_ok:
                await sync_alert_state_and_history(user_id, chat_id, fresh_sub, current_state, now)
                _user_last_auto_edit_time[user_id] = now
            return

        # In-place threat update while alert is active (only if current message is a text status card!)
        if curr_level != "green":
            # Keep active metadata updated
            await sync_alert_state_and_history(user_id, chat_id, fresh_sub, current_state, now)
            if (current_sig != prev_sig) and (now - last_auto_edit >= 60.0) and last_msg_id and last_kind == "status":
                msg_text = format_alert_message(fresh_sub, current_state, is_manual_check=False, prev_level=prev_level)
                try:
                    await bot.edit_message_text(
                        chat_id=chat_id,
                        message_id=last_msg_id,
                        text=msg_text,
                        reply_markup=alert_kb,
                        parse_mode="HTML",
                        disable_web_page_preview=True,
                    )
                    _user_last_auto_edit_time[user_id] = now
                except Exception as edit_err:
                    err_low = str(edit_err).lower()
                    if "message is not modified" in err_low:
                        _user_last_auto_edit_time[user_id] = now
                    elif is_user_unreachable_error(edit_err):
                        await _handle_unreachable_user(user_id, edit_err)
                    elif is_message_missing_error(edit_err):
                        sent_ok = await repost_alert_message_to_bottom(
                            bot=bot,
                            chat_id=chat_id,
                            user_id=user_id,
                            sub=fresh_sub,
                            current_state=current_state,
                            is_manual_check=False,
                            prev_level=prev_level,
                            force_silent=force_silent,
                        )
                        if sent_ok:
                            _user_last_auto_edit_time[user_id] = now
                    else:
                        # Transient network error -> roll back signature to retry next tick
                        _user_last_threat_signature[user_id] = prev_sig
                        logger.warning(f"Transient error editing status msg for {user_id}: {edit_err}")


async def alerts_monitoring_loop(application) -> None:
    """Event-driven Dual-API monitoring loop with per-user locks, isolation & multi-location support."""
    logger.info("Starting Dual-API alert monitoring loop (NEPTUN WS + UkraineAlarm v3)...")

    while True:
        try:
            # Wait for real-time update event OR max 10s safety tick
            try:
                await asyncio.wait_for(data_hub.update_event.wait(), timeout=10.0)
                data_hub.update_event.clear()
                await asyncio.sleep(0.5)  # coalesce bursts
            except asyncio.TimeoutError:
                pass

            all_locs = await get_all_notifiable_locations()
            legacy_subs = await get_all_enabled_subscriptions()
            if not all_locs and not legacy_subs:
                continue

            alerts_data, threats_data = await fetch_neptun_data()
            ua_data = await fetch_ukraine_alarm_data()
            regions_lookup = get_regions_lookup()

            if not (alerts_data or threats_data.get("threats") or ua_data):
                continue

            now = time.time()
            # Build map of primary quiet-hour prefs by user_id
            primary_locs_by_user = {}
            secondary_locs = []
            for loc in all_locs:
                if loc.get("is_primary"):
                    primary_locs_by_user[loc["user_id"]] = loc
                else:
                    secondary_locs.append(loc)

            # 1. Process primary locations (isolated try/except per user!)
            seen_users = set()
            for sub in legacy_subs:
                uid = sub["user_id"]
                seen_users.add(uid)
                if uid in primary_locs_by_user:
                    pl = primary_locs_by_user[uid]
                    sub["quiet_start"] = pl.get("quiet_start", "")
                    sub["quiet_end"] = pl.get("quiet_end", "")
                    sub["quiet_bypass_red"] = pl.get("quiet_bypass_red", True)
                    sub["uav_radius_km"] = pl.get("uav_radius_km", 110)
                    sub["missile_radius_km"] = pl.get("missile_radius_km", 180)
                try:
                    await _process_primary_subscriber(
                        application.bot, sub, alerts_data, threats_data, ua_data, regions_lookup, now
                    )
                except Exception as user_err:
                    logger.error(f"Error processing alerts for user {uid}: {user_err}")

            # 2. Process secondary saved locations (notify on level transitions only!)
            for loc in secondary_locs:
                uid = loc["user_id"]
                key = (uid, loc["location_id"])
                try:
                    state = evaluate_user_alert_state(
                        loc, alerts_data, threats_data, ua_data,
                        regions_lookup=regions_lookup, trail_store=data_hub.trail_store,
                    )
                    curr_lvl = state["level"]
                    curr_type = (state.get("alert_type") or "AIR").upper()
                    prev_entry = _user_loc_states.get(key)
                    if prev_entry is None:
                        _user_loc_states[key] = {"level": curr_lvl, "alert_type": curr_type}
                        continue
                    prev_lvl = prev_entry["level"]
                    prev_type = prev_entry["alert_type"]
                    if curr_lvl != prev_lvl:
                        ok = await _send_secondary_location_notice(application.bot, loc, state, prev_lvl, prev_type)
                        if ok:
                            _user_loc_states[key] = {"level": curr_lvl, "alert_type": curr_type}
                except Exception as loc_err:
                    logger.error(f"Error processing secondary location {key}: {loc_err}")

        except asyncio.CancelledError:
            break
        except Exception as e:
            logger.error(f"Error in alerts monitoring loop: {e}")
            await asyncio.sleep(3.0)


async def _run_git_cmd(*args: str, timeout: float = 30.0) -> tuple[int, str, str]:
    proc = await asyncio.create_subprocess_exec(
        "git",
        *args,
        cwd=BASE_DIR,
        stdout=asyncio.subprocess.PIPE,
        stderr=asyncio.subprocess.PIPE,
    )
    try:
        out, err = await asyncio.wait_for(proc.communicate(), timeout=timeout)
    except asyncio.TimeoutError:
        try:
            proc.kill()
        except Exception:
            pass
        return -1, "", "timeout"
    return proc.returncode or 0, out.decode("utf-8", "ignore").strip(), err.decode("utf-8", "ignore").strip()


async def auto_update(application) -> None:
    """Checks GitHub main once daily at 03:00 Kyiv; restarts cleanly ONLY if HEAD actually changed."""
    last_checked_date = ""
    while True:
        try:
            await asyncio.sleep(30)
            now = datetime.now(KYIV_TZ)
            today_str = now.strftime("%Y-%m-%d")
            if now.hour == 3 and now.minute <= 2 and last_checked_date != today_str:
                last_checked_date = today_str
                rc0, before_head, _ = await _run_git_cmd("rev-parse", "HEAD")
                rc1, out1, err1 = await _run_git_cmd("pull", "--ff-only", "origin", "main", timeout=45.0)
                if rc1 != 0:
                    logger.warning(f"Nightly git pull skipped/failed: {err1 or out1}")
                    continue
                rc2, after_head, _ = await _run_git_cmd("rev-parse", "HEAD")
                await upgrade_media_dependencies()

                if rc0 == 0 and rc2 == 0 and before_head == after_head:
                    logger.info("Nightly auto-update: already up to date, skipping restart.")
                    continue

                # Syntax verify before restart
                comp = await asyncio.create_subprocess_exec(
                    sys.executable, "-m", "compileall", "-q",
                    os.path.join(BASE_DIR, "handlers"),
                    os.path.join(BASE_DIR, "neptun_alerts"),
                    os.path.join(BASE_DIR, "webapp"),
                    stdout=asyncio.subprocess.PIPE,
                    stderr=asyncio.subprocess.PIPE,
                )
                _, comp_err = await comp.communicate()
                if comp.returncode != 0:
                    logger.error(f"Nightly auto-update aborted (compileall failed): {comp_err.decode('utf-8', 'ignore')}")
                    continue

                admin_uid = _primary_admin_id()
                if admin_uid is not None:
                    try:
                        await application.bot.send_message(
                            chat_id=admin_uid,
                            text=f"🔄 <b>Нічне оновлення (03:00):</b> завантажено <code>{html.escape(after_head[:7])}</code>, перезапускаюсь...",
                            parse_mode="HTML",
                            disable_notification=True,
                        )
                    except Exception:
                        pass

                logger.info(f"Nightly update {before_head[:7]} -> {after_head[:7]}; requesting clean shutdown for systemd restart.")
                application.stop_running()
                return
        except asyncio.CancelledError:
            break
        except Exception as e:
            logger.error(f"auto_update loop error: {e}")
