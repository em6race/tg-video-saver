"""
Telegram Mini App aiohttp routes (API + GeoJSON + SSE + Static).
All privileged operations enforce await is_admin(uid) / await is_user_allowed(uid).
"""

import os
import re
import json
import math
import time
import asyncio
import hashlib
import logging
from pathlib import Path
from typing import Any, Dict, List, Optional
from aiohttp import web

from database import (
    MAX_USER_LOCATIONS,
    is_admin,
    is_user_allowed,
    redeem_invite,
    create_single_use_invite,
    get_active_invites,
    revoke_invite,
    get_allowed_users_list,
    remove_allowed_user,
    get_user_locations,
    upsert_user_location,
    set_primary_location,
    delete_user_location,
    get_user_preferences,
    update_user_preferences,
    get_user_alert_history_detailed,
    get_user_subscription,
)
from neptun_alerts.models import UKRAINE_OBLASTS
from neptun_alerts.evaluator import evaluate_user_alert_state
from neptun_alerts.geocoding import search_neptun_settlements, reverse_geocode
from neptun_alerts.map import generate_alerts_map_image
from neptun_alerts.realtime import GEOJSON_URLS
from error_tracker import get_unresolved_errors, mark_error_resolved, find_error_file
from webapp.auth import (
    extract_authenticated_user,
    issue_stream_ticket,
    consume_stream_ticket,
)
from webapp.url_manager import get_webapp_url, is_permanent_url

logger = logging.getLogger(__name__)

STATIC_DIR = Path(__file__).resolve().parent / "static"
BASE_DIR = Path(__file__).resolve().parent.parent
_INVITE_CODE_RE = re.compile(r"^[A-Za-z0-9_-]{4,64}$")
_SAFE_MIME = {
    ".html": "text/html; charset=utf-8",
    ".css": "text/css; charset=utf-8",
    ".js": "application/javascript; charset=utf-8",
    ".json": "application/json; charset=utf-8",
    ".svg": "image/svg+xml",
    ".png": "image/png",
    ".ico": "image/x-icon",
    ".woff2": "font/woff2",
}
_DISCLAIMER = (
    "Неофіційний інформаційний радар на основі агрегованих даних NEPTUN та UkraineAlarm. "
    "Орієнтуйтеся передусім на офіційні сигнали повітряної тривоги та переходьте в укриття!"
)


def _validate_lat_lon(lat_raw: Any, lon_raw: Any) -> tuple[Optional[float], Optional[float]]:
    if lat_raw is None or lat_raw == "" or lon_raw is None or lon_raw == "":
        return None, None
    try:
        lat = float(lat_raw)
        lon = float(lon_raw)
    except (TypeError, ValueError):
        raise web.HTTPBadRequest(text="Некоректні координати lat/lon")
    if not (math.isfinite(lat) and math.isfinite(lon)):
        raise web.HTTPBadRequest(text="Координати мають бути скінченними числами")
    if not (40.0 <= lat <= 56.0 and 18.0 <= lon <= 45.0):
        raise web.HTTPBadRequest(text="Координати мають бути в межах України")
    return round(lat, 5), round(lon, 5)


def _json_response(data: Any, status: int = 200, headers: Optional[dict] = None) -> web.Response:
    hdrs = {"Cache-Control": "no-store"}
    if headers:
        hdrs.update(headers)
    return web.json_response(data, status=status, headers=hdrs)


async def _read_json_body(request: web.Request) -> dict:
    try:
        body = await request.json()
        if not isinstance(body, dict):
            raise web.HTTPBadRequest(text="Expected JSON object")
        return body
    except web.HTTPException:
        raise
    except Exception:
        raise web.HTTPBadRequest(text="Invalid JSON body")


@web.middleware
async def error_middleware(request: web.Request, handler):
    try:
        resp = await handler(request)
        resp.headers.setdefault("X-Content-Type-Options", "nosniff")
        resp.headers.setdefault("Referrer-Policy", "no-referrer")
        return resp
    except web.HTTPException as ex:
        return _json_response({"ok": False, "error": ex.reason or str(ex.status)}, status=ex.status)
    except Exception as exc:
        logger.exception(f"Unhandled WebApp error on {request.method} {request.path}: {exc}")
        return _json_response({"ok": False, "error": "Internal server error"}, status=500)


async def _require_auth(request: web.Request) -> dict:
    user = extract_authenticated_user(request)
    if not user:
        raise web.HTTPUnauthorized(reason="Invalid or missing Telegram initData")
    return user


async def _require_allowed(request: web.Request) -> tuple[dict, int, bool]:
    user = await _require_auth(request)
    uid = int(user["id"])
    admin_flag = await is_admin(uid)
    allowed_flag = admin_flag or await is_user_allowed(uid)
    if not allowed_flag:
        raise web.HTTPForbidden(reason="Access denied. Invite required.")
    return user, uid, admin_flag


async def _require_admin(request: web.Request) -> tuple[dict, int]:
    user = await _require_auth(request)
    uid = int(user["id"])
    if not await is_admin(uid):
        raise web.HTTPForbidden(reason="Admin access required")
    return user, uid


def _pick_active_location(locations: List[dict], location_id_raw: Optional[str]) -> Optional[dict]:
    if not locations:
        return None
    if location_id_raw and str(location_id_raw).isdigit():
        lid = int(location_id_raw)
        for loc in locations:
            if int(loc.get("id") or -1) == lid:
                return loc
    return locations[0]


def _build_locations_status(
    locations: List[dict],
    data_hub,
    source_mode: str = "dual",
) -> List[dict]:
    alerts_data, threats_doc = data_hub.get_neptun_snapshot()
    ua_data = data_hub.get_ukraine_alarm_snapshot()
    regions_lookup = data_hub.get_regions_lookup()

    eff_neptun = alerts_data if source_mode in ("dual", "neptun") else {"raions": [], "oblasts": []}
    eff_ua = ua_data if source_mode in ("dual", "official") else None

    out = []
    for loc in locations:
        sub_like = {
            "oblast": loc.get("oblast") or "",
            "raion": loc.get("raion") or "",
            "locality": loc.get("locality") or "",
            "lat": loc.get("lat"),
            "lon": loc.get("lon"),
            "uav_radius_km": loc.get("uav_radius_km", 110),
            "missile_radius_km": loc.get("missile_radius_km", 180),
        }
        state = evaluate_user_alert_state(
            sub_like,
            eff_neptun,
            threats_doc,
            ukraine_alarm_data=eff_ua,
            regions_lookup=regions_lookup,
            trail_store=data_hub.trail_store,
        )
        enriched = dict(loc)
        enriched["state"] = state
        out.append(enriched)
    return out


# --- Static & GeoJSON ---

async def handle_index(request: web.Request) -> web.Response:
    idx = STATIC_DIR / "index.html"
    if not idx.is_file():
        return web.Response(text="Mini App static files missing.", status=503)
    return web.Response(
        body=idx.read_bytes(),
        content_type="text/html",
        charset="utf-8",
        headers={"Cache-Control": "no-store"},
    )


async def handle_static(request: web.Request) -> web.Response:
    rel = request.match_info.get("path", "")
    if not rel or ".." in rel or rel.startswith("/"):
        raise web.HTTPNotFound()
    target = (STATIC_DIR / rel).resolve()
    if not target.is_relative_to(STATIC_DIR) or not target.is_file():
        raise web.HTTPNotFound()
    ext = target.suffix.lower()
    ctype = _SAFE_MIME.get(ext, "application/octet-stream")
    data = target.read_bytes()
    headers = {"Cache-Control": "no-cache" if ext in (".js", ".css", ".html") else "public, max-age=86400"}
    return web.Response(body=data, headers={"Content-Type": ctype, **headers})


async def handle_geojson(request: web.Request) -> web.Response:
    layer = request.match_info.get("layer", "").strip().lower()
    if layer not in GEOJSON_URLS:
        raise web.HTTPNotFound(reason="Unknown GeoJSON layer")
    hub = request.app["data_hub"]
    raw, gz, _ = await hub.get_geojson(layer)
    if not raw:
        raise web.HTTPServiceUnavailable(reason="GeoJSON temporarily unavailable")

    etag = f'"{hashlib.sha1(raw).hexdigest()[:16]}"'
    if request.headers.get("If-None-Match") == etag:
        return web.Response(status=304, headers={"ETag": etag, "Cache-Control": "public, max-age=3600"})

    accept_enc = request.headers.get("Accept-Encoding", "").lower()
    headers = {
        "Content-Type": "application/json; charset=utf-8",
        "ETag": etag,
        "Cache-Control": "public, max-age=3600",
        "Vary": "Accept-Encoding",
    }
    if "gzip" in accept_enc and gz:
        headers["Content-Encoding"] = "gzip"
        return web.Response(body=gz, headers=headers)
    return web.Response(body=raw, headers=headers)


# --- Auth / Bootstrap / Invite ---

async def handle_bootstrap(request: web.Request) -> web.Response:
    user = await _require_auth(request)
    uid = int(user["id"])
    admin_flag = await is_admin(uid)
    allowed_flag = admin_flag or await is_user_allowed(uid)
    w_url = get_webapp_url()

    if not allowed_flag:
        return _json_response({
            "ok": True,
            "allowed": False,
            "is_admin": False,
            "user": {
                "id": uid,
                "first_name": user.get("first_name", ""),
                "username": user.get("username", ""),
            },
            "disclaimer": _DISCLAIMER,
        })

    hub = request.app["data_hub"]
    locations = await get_user_locations(uid)
    prefs = await get_user_preferences(uid)
    active_loc = _pick_active_location(locations, request.query.get("location_id"))
    live = hub.build_live_payload(
        user_lat=active_loc.get("lat") if active_loc else None,
        user_lon=active_loc.get("lon") if active_loc else None,
    )
    loc_statuses = _build_locations_status(locations, hub, source_mode=prefs.get("map_source_mode", "dual"))

    return _json_response({
        "ok": True,
        "allowed": True,
        "is_admin": admin_flag,
        "user": {
            "id": uid,
            "first_name": user.get("first_name", ""),
            "username": user.get("username", ""),
        },
        "locations": loc_statuses,
        "max_locations": MAX_USER_LOCATIONS,
        "preferences": prefs,
        "live": live,
        "oblasts": UKRAINE_OBLASTS,
        "webapp_url": w_url,
        "is_permanent_url": is_permanent_url(w_url),
        "disclaimer": _DISCLAIMER,
    })


async def handle_invite_redeem(request: web.Request) -> web.Response:
    user = await _require_auth(request)
    uid = int(user["id"])
    body = await _read_json_body(request)
    code = str(body.get("code") or "").strip()
    # Support full Telegram start link pasting
    if "start=" in code:
        code = code.split("start=", 1)[1].split("&", 1)[0].strip()
    if code.startswith("invite_"):
        code = code[len("invite_"):]
    if not _INVITE_CODE_RE.match(code):
        return _json_response({"ok": False, "error": "Невірний формат коду запрошення"}, status=400)

    ok, reason, meta = await redeem_invite(code, uid, user.get("username") or "")
    if not ok:
        msg_map = {
            "not_found": "Запрошення не знайдено",
            "already_used": "Запрошення вже використано",
            "expired": "Термін дії запрошення вичерпано",
        }
        return _json_response({"ok": False, "error": msg_map.get(reason, "Помилка активації")}, status=400)

    # Auto-delete fully used invite card from admin chat (best effort)
    bot = request.app.get("bot")
    if bot and meta.get("fully_used") and meta.get("chat_id") and meta.get("msg_id"):
        try:
            await bot.delete_message(chat_id=meta["chat_id"], message_id=meta["msg_id"])
        except Exception:
            pass
    return _json_response({"ok": True})


# --- Live & SSE ---

async def handle_live(request: web.Request) -> web.Response:
    _, uid, _ = await _require_allowed(request)
    hub = request.app["data_hub"]
    locations = await get_user_locations(uid)
    prefs = await get_user_preferences(uid)
    active_loc = _pick_active_location(locations, request.query.get("location_id"))
    live = hub.build_live_payload(
        user_lat=active_loc.get("lat") if active_loc else None,
        user_lon=active_loc.get("lon") if active_loc else None,
    )
    loc_statuses = _build_locations_status(locations, hub, source_mode=prefs.get("map_source_mode", "dual"))
    return _json_response({
        "ok": True,
        "live": live,
        "locations": loc_statuses,
    })


async def handle_stream_ticket(request: web.Request) -> web.Response:
    _, uid, _ = await _require_allowed(request)
    ticket = issue_stream_ticket(uid)
    return _json_response({"ok": True, "ticket": ticket, "expires_in": 60})


async def handle_stream(request: web.Request) -> web.StreamResponse:
    ticket = request.query.get("ticket", "")
    uid = consume_stream_ticket(ticket)
    if uid is None:
        raise web.HTTPUnauthorized(reason="Invalid or expired stream ticket")
    if not await is_user_allowed(uid):
        raise web.HTTPForbidden(reason="Access denied")

    hub = request.app["data_hub"]
    q = hub.register_sse_client(uid)
    resp = web.StreamResponse(
        status=200,
        headers={
            "Content-Type": "text/event-stream; charset=utf-8",
            "Cache-Control": "no-cache, no-transform",
            "X-Accel-Buffering": "no",
            "Connection": "keep-alive",
        },
    )
    await resp.prepare(request)
    sse_set = request.app["sse_responses"]
    sse_set.add(resp)

    try:
        # Send immediate initial live snapshot
        initial = hub.build_live_payload()
        init_bytes = f"event: live\ndata: {json.dumps(initial, ensure_ascii=False)}\n\n".encode("utf-8")
        await asyncio.wait_for(resp.write(init_bytes), timeout=5.0)

        while not request.app.get("shutting_down", False):
            try:
                chunk = await asyncio.wait_for(q.get(), timeout=15.0)
            except asyncio.TimeoutError:
                await asyncio.wait_for(resp.write(b": ping\n\n"), timeout=5.0)
                continue
            if chunk is None:
                break
            await asyncio.wait_for(resp.write(chunk), timeout=5.0)
    except (asyncio.CancelledError, ConnectionResetError, BrokenPipeError, asyncio.TimeoutError):
        pass
    except Exception as e:
        logger.debug(f"SSE stream ended for user {uid}: {e}")
    finally:
        hub.unregister_sse_client(uid, q)
        sse_set.discard(resp)
        try:
            await resp.write_eof()
        except Exception:
            pass
    return resp


# --- Messages / Sources / Geo Search ---

async def handle_messages(request: web.Request) -> web.Response:
    await _require_allowed(request)
    hub = request.app["data_hub"]
    msgs = await hub.fetch_messages()
    return _json_response({"ok": True, "messages": msgs})


async def handle_sources(request: web.Request) -> web.Response:
    await _require_allowed(request)
    hub = request.app["data_hub"]
    sources = await hub.fetch_sources()
    return _json_response({"ok": True, "sources": sources})


async def handle_settlements(request: web.Request) -> web.Response:
    await _require_allowed(request)
    q = (request.query.get("q") or "").strip()
    if len(q) < 2:
        return _json_response({"ok": True, "results": []})
    results = await search_neptun_settlements(q[:80], limit=10)
    return _json_response({"ok": True, "results": results})


async def handle_reverse_geocode(request: web.Request) -> web.Response:
    await _require_allowed(request)
    lat, lon = _validate_lat_lon(request.query.get("lat"), request.query.get("lon"))
    if lat is None or lon is None:
        raise web.HTTPBadRequest(reason="lat and lon required")
    try:
        geo = await reverse_geocode(lat, lon)
    except Exception as e:
        logger.debug(f"Reverse geocode failed: {e}")
        return _json_response({"ok": False, "error": "Не вдалося визначити адресу"}, status=502)
    return _json_response({"ok": True, "geo": geo})


# --- Locations CRUD ---

async def handle_locations_get(request: web.Request) -> web.Response:
    _, uid, _ = await _require_allowed(request)
    hub = request.app["data_hub"]
    prefs = await get_user_preferences(uid)
    locs = await get_user_locations(uid)
    return _json_response({
        "ok": True,
        "locations": _build_locations_status(locs, hub, source_mode=prefs.get("map_source_mode", "dual")),
        "max_locations": MAX_USER_LOCATIONS,
    })


async def _parse_location_payload(body: dict) -> dict:
    oblast = str(body.get("oblast") or "").strip()
    if oblast not in UKRAINE_OBLASTS:
        # Handle slight formatting mismatch (e.g. "Київ" -> "м. Київ")
        if oblast in ("Київ", "місто Київ"):
            oblast = "м. Київ"
        elif oblast not in UKRAINE_OBLASTS:
            raise web.HTTPBadRequest(reason="Оберіть коректну область України")
    lat, lon = _validate_lat_lon(body.get("lat"), body.get("lon"))
    try:
        uav_r = int(body.get("uav_radius_km", 110))
        mis_r = int(body.get("missile_radius_km", 180))
    except (TypeError, ValueError):
        raise web.HTTPBadRequest(reason="Радіуси мають бути цілими числами")
    return {
        "oblast": oblast,
        "raion": str(body.get("raion") or "").strip()[:80],
        "locality": str(body.get("locality") or "").strip()[:80],
        "region_id": str(body.get("region_id") or "").strip()[:24],
        "lat": lat,
        "lon": lon,
        "label": str(body.get("label") or "Дім").strip()[:32] or "Дім",
        "icon": str(body.get("icon") or "🏠").strip()[:8] or "🏠",
        "uav_radius_km": max(20, min(200, uav_r)),
        "missile_radius_km": max(50, min(300, mis_r)),
        "notify_enabled": bool(body.get("notify_enabled", True)),
        "is_primary": body.get("is_primary") if "is_primary" in body else None,
    }


async def handle_locations_post(request: web.Request) -> web.Response:
    _, uid, _ = await _require_allowed(request)
    body = await _read_json_body(request)
    params = await _parse_location_payload(body)
    try:
        loc = await upsert_user_location(user_id=uid, chat_id=uid, **params)
    except ValueError as ve:
        return _json_response({"ok": False, "error": str(ve)}, status=400)
    hub = request.app["data_hub"]
    prefs = await get_user_preferences(uid)
    locs = await get_user_locations(uid)
    return _json_response({
        "ok": True,
        "location": loc,
        "locations": _build_locations_status(locs, hub, source_mode=prefs.get("map_source_mode", "dual")),
    })


async def handle_locations_put(request: web.Request) -> web.Response:
    _, uid, _ = await _require_allowed(request)
    lid_raw = request.match_info.get("id", "")
    if not lid_raw.isdigit():
        raise web.HTTPBadRequest(reason="Invalid location id")
    body = await _read_json_body(request)
    params = await _parse_location_payload(body)
    try:
        loc = await upsert_user_location(user_id=uid, chat_id=uid, loc_id=int(lid_raw), **params)
    except ValueError as ve:
        return _json_response({"ok": False, "error": str(ve)}, status=404)
    hub = request.app["data_hub"]
    prefs = await get_user_preferences(uid)
    locs = await get_user_locations(uid)
    return _json_response({
        "ok": True,
        "location": loc,
        "locations": _build_locations_status(locs, hub, source_mode=prefs.get("map_source_mode", "dual")),
    })


async def handle_locations_delete(request: web.Request) -> web.Response:
    _, uid, _ = await _require_allowed(request)
    lid_raw = request.match_info.get("id", "")
    if not lid_raw.isdigit():
        raise web.HTTPBadRequest(reason="Invalid location id")
    deleted = await delete_user_location(uid, int(lid_raw))
    if not deleted:
        raise web.HTTPNotFound(reason="Location not found")
    hub = request.app["data_hub"]
    prefs = await get_user_preferences(uid)
    locs = await get_user_locations(uid)
    return _json_response({
        "ok": True,
        "locations": _build_locations_status(locs, hub, source_mode=prefs.get("map_source_mode", "dual")),
    })


async def handle_locations_primary(request: web.Request) -> web.Response:
    _, uid, _ = await _require_allowed(request)
    lid_raw = request.match_info.get("id", "")
    if not lid_raw.isdigit():
        raise web.HTTPBadRequest(reason="Invalid location id")
    ok = await set_primary_location(uid, int(lid_raw))
    if not ok:
        raise web.HTTPNotFound(reason="Location not found")
    hub = request.app["data_hub"]
    prefs = await get_user_preferences(uid)
    locs = await get_user_locations(uid)
    return _json_response({
        "ok": True,
        "locations": _build_locations_status(locs, hub, source_mode=prefs.get("map_source_mode", "dual")),
    })


# --- History & Settings & Export Map ---

async def handle_history(request: web.Request) -> web.Response:
    _, uid, _ = await _require_allowed(request)
    days_raw = request.query.get("days", "7")
    days = 30 if str(days_raw) == "30" else 7
    data = await get_user_alert_history_detailed(uid, days=days, limit=60)

    # Optionally merge official UkraineAlarm regionHistory if location has numeric region_id
    locations = await get_user_locations(uid)
    active_loc = _pick_active_location(locations, request.query.get("location_id"))
    official_history = []
    if active_loc and active_loc.get("region_id"):
        hub = request.app["data_hub"]
        official_history = await hub.fetch_region_history(active_loc["region_id"])

    return _json_response({
        "ok": True,
        **data,
        "official_history": official_history,
        "location": active_loc,
    })


async def handle_settings(request: web.Request) -> web.Response:
    _, uid, _ = await _require_allowed(request)
    body = await _read_json_body(request)
    allowed_keys = {
        "sound_enabled", "quiet_start", "quiet_end", "quiet_bypass_red",
        "putin_check_enabled", "show_trajectories", "show_radar_rings",
        "show_tot_layer", "map_source_mode", "voice_alerts",
    }
    filtered = {k: v for k, v in body.items() if k in allowed_keys}
    updated = await update_user_preferences(uid, **filtered)
    return _json_response({"ok": True, "preferences": updated})


async def handle_send_map_to_chat(request: web.Request) -> web.Response:
    _, uid, _ = await _require_allowed(request)
    bot = request.app.get("bot")
    if bot is None:
        raise web.HTTPServiceUnavailable(reason="Bot instance unavailable")
    hub = request.app["data_hub"]
    sub = await get_user_subscription(uid)
    chat_id = (sub.get("chat_id") if sub else None) or uid
    alerts_data, threats_doc = hub.get_neptun_snapshot()
    ua_data = hub.get_ukraine_alarm_snapshot()
    try:
        bio, caption = await generate_alerts_map_image(alerts_data, threats_doc, sub, ua_data=ua_data)
        await bot.send_photo(
            chat_id=chat_id,
            photo=bio,
            caption=caption,
            parse_mode="HTML",
            read_timeout=45.0,
            write_timeout=45.0,
        )
        return _json_response({"ok": True})
    except Exception as e:
        logger.warning(f"Failed sending map to chat {chat_id}: {e}")
        return _json_response({"ok": False, "error": "Не вдалося надіслати карту в чат"}, status=502)


# --- Admin Endpoints (strict await is_admin) ---

async def handle_admin_overview(request: web.Request) -> web.Response:
    await _require_admin(request)
    hub = request.app["data_hub"]
    users_raw = await get_allowed_users_list()
    users = [
        {
            "user_id": u[0],
            "username": u[1] or "",
            "joined_at": u[2] or "",
            "oblast": u[3] or "",
            "locality": u[4] or "",
            "enabled": bool(u[5]),
        }
        for u in users_raw
    ]
    invites = await get_active_invites()
    bugs = get_unresolved_errors(limit=25)
    slim_bugs = [
        {
            "id": b.get("id"),
            "error_type": b.get("error_type"),
            "error_message": str(b.get("error_message") or "")[:180],
            "location": b.get("location") or {},
            "occurrences": int(b.get("occurrences") or 1),
            "last_seen": b.get("last_seen"),
        }
        for b in bugs
    ]
    return _json_response({
        "ok": True,
        "health": hub.get_api_health(),
        "users": users,
        "invites": invites,
        "bugs": slim_bugs,
        "auto_heal_enabled": os.getenv("AUTO_HEAL", "false").strip().lower() in ("1", "true", "yes", "on"),
        "auto_heal_push_enabled": os.getenv("AUTO_HEAL_AUTO_PUSH", "false").strip().lower() in ("1", "true", "yes", "on"),
    })


async def handle_admin_create_invite(request: web.Request) -> web.Response:
    _, uid = await _require_admin(request)
    body = await _read_json_body(request)
    try:
        max_uses = int(body.get("max_uses", 1))
        dur_min = int(body.get("duration_minutes", 60))
    except (TypeError, ValueError):
        raise web.HTTPBadRequest(reason="Invalid numeric parameter")
    if max_uses < 0 or max_uses > 500:
        raise web.HTTPBadRequest(reason="max_uses out of bounds (0..500)")
    dur_val = dur_min if dur_min > 0 else None
    code, expires_iso = await create_single_use_invite(uid, duration_minutes=dur_val, max_uses=max_uses)
    bot = request.app.get("bot")
    bot_username = ""
    if bot:
        try:
            me = await bot.get_me()
            bot_username = me.username or ""
        except Exception:
            pass
    url = f"https://t.me/{bot_username}?start=invite_{code}" if bot_username else code
    return _json_response({
        "ok": True,
        "code": code,
        "expires_at": expires_iso,
        "max_uses": max_uses,
        "url": url,
    })


async def handle_admin_revoke_invite(request: web.Request) -> web.Response:
    await _require_admin(request)
    code = request.match_info.get("code", "").strip()
    if not _INVITE_CODE_RE.match(code):
        raise web.HTTPBadRequest(reason="Invalid invite code")
    ok, msg_pair = await revoke_invite(code)
    if not ok:
        raise web.HTTPNotFound(reason="Invite not found")
    bot = request.app.get("bot")
    if bot and msg_pair:
        try:
            await bot.delete_message(chat_id=msg_pair[0], message_id=msg_pair[1])
        except Exception:
            pass
    return _json_response({"ok": True})


async def handle_admin_remove_user(request: web.Request) -> web.Response:
    _, admin_uid = await _require_admin(request)
    target_raw = request.match_info.get("uid", "")
    if not target_raw.lstrip("-").isdigit():
        raise web.HTTPBadRequest(reason="Invalid user id")
    target_uid = int(target_raw)
    if target_uid == admin_uid or await is_admin(target_uid):
        return _json_response({"ok": False, "error": "Неможливо видалити адміністратора"}, status=400)
    await remove_allowed_user(target_uid)
    return _json_response({"ok": True})


async def handle_admin_heal(request: web.Request) -> web.Response:
    await _require_admin(request)
    body = await _read_json_body(request)
    action = str(body.get("action") or "heal").strip()
    error_id = str(body.get("error_id") or "").strip()

    if action == "resolve":
        if not error_id:
            raise web.HTTPBadRequest(reason="error_id required")
        ok = mark_error_resolved(error_id, note="Resolved via Mini App admin panel")
        if not ok:
            raise web.HTTPNotFound(reason="Bug not found")
        return _json_response({"ok": True, "resolved": True})

    if not error_id or not find_error_file(error_id):
        raise web.HTTPNotFound(reason="Bug not found")

    if os.getenv("AUTO_HEAL", "false").strip().lower() not in ("1", "true", "yes", "on"):
        return _json_response({
            "ok": False,
            "error": "AUTO_HEAL вимкнено в .env (AUTO_HEAL=false). Увімкніть явно для автопатчів або вирішіть вручну.",
        }, status=409)

    heal_script = BASE_DIR / "auto_heal.py"
    if not heal_script.is_file():
        raise web.HTTPNotFound(reason="auto_heal.py not found")

    import sys
    import subprocess
    subprocess.Popen(
        [sys.executable, str(heal_script), "--id", error_id],
        cwd=str(BASE_DIR),
        stdout=subprocess.DEVNULL,
        stderr=subprocess.DEVNULL,
        start_new_session=True if os.name != "nt" else False,
    )
    return _json_response({"ok": True, "started": True, "error_id": error_id})


def create_app(bot, data_hub) -> web.Application:
    app = web.Application(middlewares=[error_middleware], client_max_size=1024 * 1024)
    app["bot"] = bot
    app["data_hub"] = data_hub
    app["sse_responses"] = set()
    app["shutting_down"] = False

    # Static & GeoJSON
    app.router.add_get("/", handle_index)
    app.router.add_get("/static/{path:.*}", handle_static)
    app.router.add_get("/api/geojson/{layer}", handle_geojson)

    # Core API
    app.router.add_get("/api/bootstrap", handle_bootstrap)
    app.router.add_post("/api/invite/redeem", handle_invite_redeem)
    app.router.add_get("/api/live", handle_live)
    app.router.add_post("/api/stream-ticket", handle_stream_ticket)
    app.router.add_get("/api/stream", handle_stream)
    app.router.add_get("/api/messages", handle_messages)
    app.router.add_get("/api/sources", handle_sources)
    app.router.add_get("/api/settlements", handle_settlements)
    app.router.add_get("/api/geocode/reverse", handle_reverse_geocode)

    # Locations CRUD
    app.router.add_get("/api/locations", handle_locations_get)
    app.router.add_post("/api/locations", handle_locations_post)
    app.router.add_put("/api/locations/{id}", handle_locations_put)
    app.router.add_delete("/api/locations/{id}", handle_locations_delete)
    app.router.add_post("/api/locations/{id}/primary", handle_locations_primary)

    # History, Settings, Map Export
    app.router.add_get("/api/history", handle_history)
    app.router.add_post("/api/settings", handle_settings)
    app.router.add_post("/api/send-map-to-chat", handle_send_map_to_chat)

    # Admin API
    app.router.add_get("/api/admin/overview", handle_admin_overview)
    app.router.add_post("/api/admin/invites", handle_admin_create_invite)
    app.router.add_delete("/api/admin/invites/{code}", handle_admin_revoke_invite)
    app.router.add_delete("/api/admin/users/{uid}", handle_admin_remove_user)
    app.router.add_post("/api/admin/heal", handle_admin_heal)

    return app
