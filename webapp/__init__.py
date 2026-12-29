"""
Embedded aiohttp server lifecycle for the Telegram Mini App (default 127.0.0.1:8086).
Cleanly closes all open SSE streams BEFORE runner.cleanup() so systemd restarts never hang.
"""

import os
import logging
from typing import Optional
from aiohttp import web

from webapp.routes import create_app
from webapp.url_manager import sync_bot_menu_button

logger = logging.getLogger(__name__)

_runner: Optional[web.AppRunner] = None
_site: Optional[web.TCPSite] = None
_app: Optional[web.Application] = None


async def start_webapp_server(bot, data_hub) -> None:
    global _runner, _site, _app
    if _runner is not None:
        return

    host = (os.getenv("WEBAPP_HOST") or "127.0.0.1").strip()
    try:
        port = int(os.getenv("WEBAPP_PORT") or "8086")
    except ValueError:
        port = 8086

    _app = create_app(bot, data_hub)
    _runner = web.AppRunner(_app, access_log=None)
    await _runner.setup()
    _site = web.TCPSite(_runner, host=host, port=port, reuse_address=True)
    await _site.start()
    logger.info(f"Telegram Mini App server listening on http://{host}:{port}")

    # Sync MenuButtonWebApp if .webapp_url / WEBAPP_URL is already present
    try:
        await sync_bot_menu_button(bot)
    except Exception as e:
        logger.debug(f"MenuButtonWebApp sync skipped: {e}")


async def stop_webapp_server() -> None:
    global _runner, _site, _app
    if _app is not None:
        _app["shutting_down"] = True
        hub = _app.get("data_hub")
        if hub is not None:
            hub.close_all_sse_clients()
        sse_set = list(_app.get("sse_responses") or ())
        for resp in sse_set:
            try:
                await resp.write_eof()
            except Exception:
                pass
        if _app.get("sse_responses") is not None:
            _app["sse_responses"].clear()

    if _site is not None:
        try:
            await _site.stop()
        except Exception as e:
            logger.debug(f"WebApp site stop warning: {e}")
        _site = None

    if _runner is not None:
        try:
            await _runner.cleanup()
        except Exception as e:
            logger.debug(f"WebApp runner cleanup warning: {e}")
        _runner = None

    _app = None
    logger.info("Telegram Mini App server stopped cleanly.")
