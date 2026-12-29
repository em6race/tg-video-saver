import html
import logging
from telegram import Update
from telegram.ext import ContextTypes

from database import get_user_subscription
from neptun_alerts import forward_geocode
from keyboards import get_main_reply_keyboard
from handlers.common import (
    check_access,
    help_command,
    is_media_plugin_enabled,
    is_alerts_plugin_enabled,
)
from handlers.alerts.location import prompt_location_confirmation
from handlers.alerts.commands import (
    alerts_command,
    status_command,
    map_command,
    alerts_history_command,
    app_command,
)

logger = logging.getLogger(__name__)


async def handle_unknown(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    """Обробляє звичайні текстові повідомлення: кнопки меню та геокодинг міст (HTML-safe)."""
    if not await check_access(update, context):
        return

    msg = update.effective_message
    text = msg.text.strip() if msg and msg.text else ""
    if not text:
        return

    user_id = update.effective_user.id

    if text in ("❓ Довідка", "❓ Довідка та допомога", "Довідка", "/help"):
        await help_command(update, context)
        return

    if is_alerts_plugin_enabled():
        if text in ("📊 Статус тривоги", "Статус тривоги", "/status", "/check"):
            await status_command(update, context)
            return
        if text in ("🗺️ Карта тривог", "Карта тривог", "/map"):
            await map_command(update, context)
            return
        if text in ("📜 Історія тривог", "Історія тривог", "Історія", "/history"):
            await alerts_history_command(update, context)
            return
        if text in ("🚨 Налаштувати тривоги", "Налаштувати тривоги", "/alerts"):
            await alerts_command(update, context)
            return
        if text in ("📡 Радар (App)", "🚨 Радар", "/app"):
            await app_command(update, context)
            return

        sub = await get_user_subscription(user_id)
        should_try_geocode = (sub and sub.get("awaiting_location")) or (
            not is_media_plugin_enabled() and len(text) <= 60 and not text.startswith("http")
        )

        if should_try_geocode:
            safe_q = html.escape(text)
            status_msg = await msg.reply_text(f"🔍 Шукаю населений пункт «{safe_q}»...", parse_mode="HTML")
            geo = await forward_geocode(text)
            if geo:
                try:
                    await status_msg.delete()
                except Exception:
                    pass
                await prompt_location_confirmation(update, context, geo)
                return
            else:
                await status_msg.edit_text(
                    f"❌ Не вдалося знайти населений пункт «<b>{safe_q}</b>» в Україні 🇺🇦\n\n"
                    "Спробуйте:\n"
                    "• Написати назву точніше (наприклад: <i>Бровари</i>, <i>м. Одеса</i>, <i>с. Софіївська Борщагівка</i>)\n"
                    "• Або натиснути кнопку <b>«📍 Надіслати мою геопозицію»</b> внизу екрана\n"
                    "• Або оберіть область вручну у /alerts",
                    parse_mode="HTML",
                )
                return

    if is_media_plugin_enabled() and not is_alerts_plugin_enabled():
        hint = "Надішліть посилання на відео чи музику (TikTok, YouTube, Instagram, Spotify, SoundCloud)."
    elif is_media_plugin_enabled():
        hint = "Надішліть посилання на медіа або скористайтеся меню кнопок нижче 🚨"
    else:
        hint = "Напишіть назву вашого міста для налаштування тривог або скористайтеся кнопками меню внизу екрана 🚨"

    await msg.reply_text(hint, reply_markup=get_main_reply_keyboard())
