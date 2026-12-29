import os
import re
import json
import logging
import asyncio
from pathlib import Path
from dotenv import load_dotenv

# IMPORTANT: Load environment variables BEFORE importing handlers/neptun_alerts/database!
BASE_DIR = Path(__file__).resolve().parent
load_dotenv(BASE_DIR / ".env")

from telegram import Update, BotCommand, BotCommandScopeDefault, BotCommandScopeChat
from telegram.ext import (
    Application,
    CommandHandler,
    MessageHandler,
    CallbackQueryHandler,
    filters,
)
from telegram.request import HTTPXRequest

from handlers.common import (
    myid_command,
    help_command,
    error_handler,
    is_media_plugin_enabled,
    is_alerts_plugin_enabled,
)
from handlers.start import start
from handlers.admin import (
    invite_command,
    invites_list_command,
    clear_invites_command,
    users_command,
    restart_command,
    bugs_command,
)
from handlers.alerts import (
    app_command,
    alerts_command,
    status_command,
    alerts_on_command,
    alerts_off_command,
    map_command,
    putin_command,
    alerts_history_command,
    location_handler,
    cancel_handler,
    handle_callback_query,
    handle_unknown,
    alerts_monitoring_loop,
    auto_update,
)
from neptun_alerts import data_hub, close_geocoding_session

TOKEN = os.getenv("BOT_TOKEN") or os.getenv("TELEGRAM_BOT_TOKEN")
ADMIN_ID = os.getenv("ADMIN_ID") or ""

if not TOKEN:
    raise ValueError("No BOT_TOKEN or TELEGRAM_BOT_TOKEN provided. Please set it in .env file or environment variables.")

logging.basicConfig(
    format="%(asctime)s - %(name)s - %(levelname)s - %(message)s",
    level=logging.INFO,
)
logger = logging.getLogger(__name__)


def _parse_admin_ids(raw: str) -> list[int]:
    out = []
    for part in (raw or "").split(","):
        cleaned = part.strip()
        if cleaned.lstrip("-").isdigit():
            try:
                out.append(int(cleaned))
            except ValueError:
                pass
    return out


async def _finalize_restart_state(application: Application) -> None:
    state_file = BASE_DIR / ".restart_state.json"
    if not state_file.is_file():
        return
    try:
        data = json.loads(state_file.read_text(encoding="utf-8"))
        chat_id = data.get("chat_id")
        msg_id = data.get("message_id")
        if chat_id and msg_id:
            try:
                await application.bot.edit_message_text(
                    chat_id=int(chat_id),
                    message_id=int(msg_id),
                    text="✅ <b>Бот успішно оновлено та перезапущено!</b>",
                    parse_mode="HTML",
                )
            except Exception as e:
                logger.debug(f"Could not edit restart state message: {e}")
    except Exception as e:
        logger.debug(f"Failed reading .restart_state.json: {e}")
    finally:
        try:
            state_file.unlink(missing_ok=True)
        except Exception:
            pass


async def post_init(application: Application) -> None:
    alerts_enabled = is_alerts_plugin_enabled()
    webapp_enabled = os.getenv("ENABLE_WEBAPP", "true").strip().lower() in ("1", "true", "yes", "on")

    # Public commands ONLY in default scope (NO admin commands leaked!)
    user_commands = [BotCommand("start", "Запустити бота")]
    if alerts_enabled:
        user_commands.extend([
            BotCommand("app", "Відкрити інтерактивний радар (App)"),
            BotCommand("alerts", "Налаштування тривог та локація"),
            BotCommand("status", "Поточний стан тривог у вашому районі"),
            BotCommand("history", "Історія останніх тривог та статистика"),
            BotCommand("alerts_on", "Увімкнути сповіщення"),
            BotCommand("alerts_off", "Вимкнути сповіщення"),
            BotCommand("map", "Карта тривог України зараз"),
        ])
    user_commands.append(BotCommand("help", "Як користуватися та можливості"))
    await application.bot.set_my_commands(user_commands, scope=BotCommandScopeDefault())

    admin_commands = user_commands + [
        BotCommand("invite", "Конструктор запрошень (адмін)"),
        BotCommand("invites", "Список активних запрошень (адмін)"),
        BotCommand("clear_invites", "Анулювати невикористані інвайти (адмін)"),
        BotCommand("users", "Список користувачів (адмін)"),
        BotCommand("bugs", "Список та автопочинка багів (адмін)"),
        BotCommand("restart", "Оновити з GitHub та перезапустити (адмін)"),
    ]
    for aid in _parse_admin_ids(ADMIN_ID):
        try:
            await application.bot.set_my_commands(admin_commands, scope=BotCommandScopeChat(chat_id=aid))
        except Exception as e:
            logger.debug(f"Could not set admin commands scope for {aid}: {e}")

    await _finalize_restart_state(application)

    bg_tasks: list[asyncio.Task] = []
    application.bot_data["bg_tasks"] = bg_tasks

    # Strict Plugin Isolation: AlertsDataHub, Mini App server & monitoring loop ONLY when ENABLE_ALERTS_PLUGIN=true!
    if alerts_enabled:
        await data_hub.start()
        if webapp_enabled:
            try:
                from webapp import start_webapp_server
                await start_webapp_server(application.bot, data_hub)
            except Exception as e:
                logger.exception(f"Failed starting Telegram Mini App server: {e}")
        bg_tasks.append(asyncio.create_task(alerts_monitoring_loop(application), name="alerts-monitoring"))

    bg_tasks.append(asyncio.create_task(auto_update(application), name="auto-update"))
    logger.info(
        f"Bot ready (Alerts={alerts_enabled}, WebApp={alerts_enabled and webapp_enabled}, Media={is_media_plugin_enabled()})."
    )


async def post_shutdown(application: Application) -> None:
    logger.info("Shutting down bot background services...")
    bg_tasks: list[asyncio.Task] = application.bot_data.get("bg_tasks") or []
    for t in bg_tasks:
        t.cancel()
    if bg_tasks:
        await asyncio.gather(*bg_tasks, return_exceptions=True)

    try:
        from webapp import stop_webapp_server
        await stop_webapp_server()
    except Exception as e:
        logger.debug(f"stop_webapp_server warning: {e}")

    try:
        await data_hub.stop()
    except Exception as e:
        logger.debug(f"data_hub.stop warning: {e}")

    try:
        await close_geocoding_session()
    except Exception as e:
        logger.debug(f"close_geocoding_session warning: {e}")


def main() -> None:
    media_enabled = is_media_plugin_enabled()
    alerts_enabled = is_alerts_plugin_enabled()
    print(f"Starting Telegram bot (Media: {media_enabled}, Alerts: {alerts_enabled})...")

    if media_enabled:
        downloads_dir = str(BASE_DIR / "downloads")
        if os.path.exists(downloads_dir):
            import shutil
            try:
                shutil.rmtree(downloads_dir)
            except Exception as e:
                logger.warning(f"Failed to clean up downloads directory on startup: {e}")
        os.makedirs(downloads_dir, exist_ok=True)

    request = HTTPXRequest(
        connection_pool_size=16,
        connect_timeout=30.0,
        read_timeout=30.0,
        write_timeout=30.0,
        pool_timeout=30.0,
    )

    application = (
        Application.builder()
        .token(TOKEN)
        .request(request)
        .concurrent_updates(True)
        .post_init(post_init)
        .post_shutdown(post_shutdown)
        .build()
    )

    application.add_error_handler(error_handler)

    non_edit_filter = ~filters.UpdateType.EDITED_MESSAGE & ~filters.UpdateType.CHANNEL_POST

    # Core commands
    application.add_handler(CommandHandler("start", start))
    application.add_handler(CommandHandler("invite", invite_command))
    application.add_handler(CommandHandler("invites", invites_list_command))
    application.add_handler(CommandHandler("clear_invites", clear_invites_command))
    application.add_handler(CommandHandler("users", users_command))
    application.add_handler(CommandHandler("myid", myid_command))
    application.add_handler(CommandHandler("help", help_command))
    application.add_handler(CommandHandler("bugs", bugs_command))
    application.add_handler(CommandHandler("restart", restart_command))

    # Alerts commands (ONLY if ENABLE_ALERTS_PLUGIN=true)
    if alerts_enabled:
        application.add_handler(CommandHandler("app", app_command))
        application.add_handler(CommandHandler("alerts", alerts_command))
        application.add_handler(CommandHandler("status", status_command))
        application.add_handler(CommandHandler("check", status_command))
        application.add_handler(CommandHandler("alerts_on", alerts_on_command))
        application.add_handler(CommandHandler("alerts_off", alerts_off_command))
        application.add_handler(CommandHandler("map", map_command))
        application.add_handler(CommandHandler(["history", "istoriya"], alerts_history_command))
        application.add_handler(CommandHandler(["putin", "dox", "dead"], putin_command))
        application.add_handler(MessageHandler(filters.LOCATION & non_edit_filter, location_handler))
        application.add_handler(MessageHandler(filters.Regex(r"^❌ Скасувати$") & non_edit_filter, cancel_handler))

    # Media plugin (ONLY if ENABLE_MEDIA_PLUGIN=true)
    if media_enabled:
        from handlers.media import handle_url
        url_pattern = re.compile(r"https?://[^\s]+")
        application.add_handler(MessageHandler(filters.Regex(url_pattern) & non_edit_filter, handle_url))

    application.add_handler(CallbackQueryHandler(handle_callback_query))
    application.add_handler(MessageHandler(filters.TEXT & ~filters.COMMAND & non_edit_filter, handle_unknown))

    application.run_polling(
        allowed_updates=Update.ALL_TYPES,
        bootstrap_retries=10,
        timeout=20,
    )


if __name__ == "__main__":
    main()
