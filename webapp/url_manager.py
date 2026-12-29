"""
WebApp URL discovery & Telegram MenuButtonWebApp synchronization.
Reads WEBAPP_URL env first, then .webapp_url populated by run_tunnel.sh.
"""

import os
import logging
from telegram import MenuButtonWebApp, WebAppInfo

logger = logging.getLogger(__name__)

BASE_DIR = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
WEBAPP_URL_FILE = os.path.join(BASE_DIR, ".webapp_url")


def get_webapp_url() -> str:
    env_url = (os.getenv("WEBAPP_URL") or "").strip().rstrip("/")
    if env_url.startswith("https://"):
        return env_url
    try:
        if os.path.isfile(WEBAPP_URL_FILE):
            with open(WEBAPP_URL_FILE, "r", encoding="utf-8") as f:
                raw = f.read().strip().rstrip("/")
            if raw.startswith("https://"):
                return raw
    except OSError as e:
        logger.debug(f"Could not read .webapp_url: {e}")
    return ""


def is_permanent_url(url: str = "") -> bool:
    """Quick Cloudflare tunnels (*.trycloudflare.com) rotate on restart, so addToHomeScreen is hidden for them."""
    target = (url or get_webapp_url()).strip().lower()
    if not target.startswith("https://"):
        return False
    if ".trycloudflare.com" in target or "localhost" in target or "127.0.0.1" in target:
        return False
    return True


async def sync_bot_menu_button(bot) -> bool:
    url = get_webapp_url()
    if not url or bot is None:
        return False
    try:
        await bot.set_chat_menu_button(
            menu_button=MenuButtonWebApp(
                text="🚨 Радар",
                web_app=WebAppInfo(url=url),
            )
        )
        logger.info(f"Synced Telegram MenuButtonWebApp -> {url}")
        return True
    except Exception as e:
        logger.warning(f"Failed to sync MenuButtonWebApp ({url}): {e}")
        return False
