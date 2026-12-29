"""
Telegram Mini App Authentication & SSE Stream Ticket Manager.
- HMAC-SHA256 verification of Telegram WebApp initData (strict auth_date bounds).
- Safe dev bypass ONLY when ALLOW_DEV_WEBAPP=1, DEV_AUTH_SECRET matches via compare_digest,
  AND no reverse-proxy headers (CF-Connecting-IP, X-Forwarded-For, X-Real-IP) are present.
- Single-use 60s opaque stream tickets for EventSource (never puts initData in query string!).
"""

import os
import json
import hmac
import time
import hashlib
import secrets
from typing import Dict, Optional, Tuple
from urllib.parse import parse_qsl
from aiohttp import web

_PROXY_HEADERS = ("CF-Connecting-IP", "X-Forwarded-For", "X-Real-IP")
_INIT_DATA_MAX_AGE_SEC = 86400
_INIT_DATA_MAX_FUTURE_SKEW_SEC = 60
_TICKET_TTL_SEC = 60.0
_MAX_ACTIVE_TICKETS = 500

# ticket -> (user_id, expires_at_monotonic)
_stream_tickets: Dict[str, Tuple[int, float]] = {}


def verify_telegram_init_data(
    init_data: str,
    bot_token: str,
    max_age_sec: int = _INIT_DATA_MAX_AGE_SEC,
) -> Optional[dict]:
    """
    Verifies Telegram WebApp initData HMAC-SHA256 signature and freshness.
    Returns parsed user dict (must contain integer 'id') or None if invalid.
    """
    if not init_data or not bot_token or not isinstance(init_data, str):
        return None
    try:
        parsed = dict(parse_qsl(init_data, keep_blank_values=True, strict_parsing=False))
    except Exception:
        return None

    received_hash = parsed.pop("hash", "")
    if not received_hash:
        return None

    data_check_string = "\n".join(f"{k}={v}" for k, v in sorted(parsed.items()))
    secret_key = hmac.new(b"WebAppData", bot_token.encode("utf-8"), hashlib.sha256).digest()
    expected_hash = hmac.new(secret_key, data_check_string.encode("utf-8"), hashlib.sha256).hexdigest()

    if not hmac.compare_digest(expected_hash, received_hash):
        return None

    # Validate auth_date strictly: must be > 0, not too far in future, not expired
    auth_date_raw = parsed.get("auth_date", "")
    try:
        auth_date = int(auth_date_raw)
    except (TypeError, ValueError):
        return None

    now = int(time.time())
    if auth_date <= 0 or auth_date > now + _INIT_DATA_MAX_FUTURE_SKEW_SEC:
        return None
    if max_age_sec > 0 and (now - auth_date) > max_age_sec:
        return None

    user_raw = parsed.get("user")
    if not user_raw:
        return None
    try:
        user_obj = json.loads(user_raw)
    except Exception:
        return None

    if not isinstance(user_obj, dict) or not isinstance(user_obj.get("id"), int):
        return None
    return user_obj


def _resolve_dev_user(request: web.Request) -> Optional[dict]:
    """
    Strictly gated local development bypass.
    NEVER triggers behind Cloudflare Tunnel / Nginx (checks proxy headers)
    and NEVER trusts bare 127.0.0.1 IP alone!
    """
    if os.getenv("ALLOW_DEV_WEBAPP", "0").strip().lower() not in ("1", "true", "yes"):
        return None
    expected_secret = (os.getenv("DEV_AUTH_SECRET") or "").strip()
    if len(expected_secret) < 16:
        return None
    for hdr in _PROXY_HEADERS:
        if request.headers.get(hdr):
            return None
    provided = (request.headers.get("X-Dev-Secret") or "").strip()
    if not provided or not hmac.compare_digest(expected_secret, provided):
        return None
    admin_raw = (os.getenv("ADMIN_ID") or "").split(",")[0].strip()
    uid = int(admin_raw) if admin_raw.lstrip("-").isdigit() else 0
    if uid == 0:
        return None
    return {"id": uid, "first_name": "Dev", "username": "dev_local"}


def extract_authenticated_user(request: web.Request) -> Optional[dict]:
    """Extracts and validates Telegram user strictly from X-Telegram-Init-Data header."""
    bot_token = (os.getenv("BOT_TOKEN") or os.getenv("TELEGRAM_BOT_TOKEN") or "").strip()
    init_data = (request.headers.get("X-Telegram-Init-Data") or "").strip()
    if init_data and bot_token:
        user = verify_telegram_init_data(init_data, bot_token)
        if user is not None:
            return user
    return _resolve_dev_user(request)


def _prune_expired_tickets(now_mono: float) -> None:
    expired = [k for k, (_, exp) in _stream_tickets.items() if now_mono > exp]
    for k in expired:
        _stream_tickets.pop(k, None)
    if len(_stream_tickets) > _MAX_ACTIVE_TICKETS:
        # Evict earliest expiring tickets
        ordered = sorted(_stream_tickets.items(), key=lambda kv: kv[1][1])
        for k, _ in ordered[: len(_stream_tickets) - _MAX_ACTIVE_TICKETS]:
            _stream_tickets.pop(k, None)


def issue_stream_ticket(user_id: int) -> str:
    """Issues a single-use opaque ticket valid for 60s for SSE EventSource authentication."""
    now_mono = time.monotonic()
    _prune_expired_tickets(now_mono)
    ticket = secrets.token_urlsafe(24)
    _stream_tickets[ticket] = (int(user_id), now_mono + _TICKET_TTL_SEC)
    return ticket


def consume_stream_ticket(ticket: str) -> Optional[int]:
    """Atomically consumes a stream ticket. Returns user_id if valid and unexpired, else None."""
    clean = (ticket or "").strip()
    if not clean:
        return None
    now_mono = time.monotonic()
    entry = _stream_tickets.pop(clean, None)
    _prune_expired_tickets(now_mono)
    if entry is None:
        return None
    uid, exp = entry
    if now_mono > exp:
        return None
    return uid
