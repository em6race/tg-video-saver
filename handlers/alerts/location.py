import html
import logging
import asyncio
from telegram import Update, InlineKeyboardButton, InlineKeyboardMarkup
from telegram.ext import ContextTypes

from database import (
    set_awaiting_location,
    save_user_location,
    get_user_subscription,
)
from neptun_alerts import (
    reverse_geocode,
    fetch_neptun_data,
    fetch_ukraine_alarm_data,
    get_regions_lookup,
    evaluate_user_alert_state,
    data_hub,
)
from keyboards import get_main_reply_keyboard
from handlers.common import check_access
from handlers.alerts.state import get_user_lock
from handlers.alerts.monitoring import (
    repost_alert_message_to_bottom,
    sync_alert_state_and_history,
)

logger = logging.getLogger(__name__)


async def prompt_location_confirmation(update: Update, context: ContextTypes.DEFAULT_TYPE, geo: dict) -> None:
    """Виводить результат пошуку населеного пункту і запитує підтвердження (HTML-safe)."""
    msg = update.effective_message
    if not msg:
        return

    oblast = geo.get("oblast") or ""
    raion = geo.get("raion") or ""
    locality = geo.get("locality") or ""
    is_ukraine = geo.get("is_ukraine", True)
    country_name = geo.get("country_name") or "Закордон"

    if not is_ukraine:
        # NEVER save non-Ukrainian coordinates into pending_geo!
        context.user_data.pop("pending_geo", None)
        msg_text = (
            f"🌍 <b>Виявлено локацію за межами України ({html.escape(country_name)}):</b>\n\n"
            f"📍 <b>Населений пункт:</b> {html.escape(locality)} ({html.escape(oblast)})\n\n"
            "⚠️ <i>Система моніторингу відстежує повітряний простір тільки в межах України 🇺🇦.</i>\n\n"
            "Якщо ви перебуваєте за кордоном, але хочете стежити за рідним містом в Україні, "
            "надішліть назву українського міста (наприклад: <code>Київ</code>, <code>Харків</code>, <code>Одеса</code>) "
            "або оберіть область зі списку."
        )
        kb = InlineKeyboardMarkup([
            [InlineKeyboardButton("🗺️ Обрати область в Україні", callback_data="alerts_manual_page_0")]
        ])
        await msg.reply_text(msg_text, reply_markup=kb, parse_mode="HTML")
        return

    context.user_data["pending_geo"] = geo
    loc_parts = [p for p in (locality, raion, oblast) if p]
    unique_loc = []
    for p in loc_parts:
        if p not in unique_loc:
            unique_loc.append(p)
    loc_display = html.escape(", ".join(unique_loc))

    msg_text = (
        "📍 <b>Знайдено населений пункт:</b>\n\n"
        f"🏘 <b>Населений пункт:</b> {html.escape(locality or '—')}\n"
        f"🏛 <b>Район:</b> {html.escape(raion or '—')}\n"
        f"🗺 <b>Область:</b> {html.escape(oblast or '—')}\n\n"
        f"👉 <b>Регіон для сповіщень:</b> <code>{loc_display}</code>\n\n"
        "Бажаєте підтвердити та встановити цю локацію для моніторингу тривог?"
    )
    kb = InlineKeyboardMarkup([
        [InlineKeyboardButton("✅ Підтвердити та встановити", callback_data="confirm_pending_loc")],
        [InlineKeyboardButton("❌ Ні, шукати інше місто", callback_data="cancel_pending_loc")],
        [InlineKeyboardButton("🏠 В меню", callback_data="open_alerts")],
    ])
    await msg.reply_text(msg_text, reply_markup=kb, parse_mode="HTML")


async def save_and_confirm_location(update: Update, context: ContextTypes.DEFAULT_TYPE, user_id: int, chat_id: int, geo: dict) -> None:
    """Зберігає локацію користувача, відправляє тимчасове підтвердження та поточну картку статусу."""
    oblast = geo.get("oblast") or ""
    raion = geo.get("raion") or ""
    locality = geo.get("locality") or ""
    lat = geo.get("lat")
    lon = geo.get("lon")

    await save_user_location(user_id, chat_id, oblast, raion, locality, lat, lon, enabled=True)
    await set_awaiting_location(user_id, chat_id, False)

    loc_parts = [p for p in (locality, raion, oblast) if p]
    unique_loc = []
    for p in loc_parts:
        if p not in unique_loc:
            unique_loc.append(p)
    loc_display = html.escape(", ".join(unique_loc))

    confirm_msg = await context.bot.send_message(
        chat_id=chat_id,
        text=f"✅ <b>Локацію успішно збережено!</b>\n\n📍 <b>Ваш регіон:</b> {loc_display}",
        reply_markup=get_main_reply_keyboard(),
        parse_mode="HTML",
    )

    async def _auto_delete_confirm(m):
        await asyncio.sleep(4)
        try:
            await m.delete()
        except Exception:
            pass

    task = asyncio.create_task(_auto_delete_confirm(confirm_msg))
    bg = context.application.bot_data.setdefault("bg_tasks", set())
    bg.add(task)
    task.add_done_callback(bg.discard)

    try:
        async with get_user_lock(user_id):
            alerts_data, threats_data = await fetch_neptun_data()
            ua_data = await fetch_ukraine_alarm_data()
            sub = await get_user_subscription(user_id)
            current_state = evaluate_user_alert_state(
                sub, alerts_data, threats_data, ua_data,
                regions_lookup=get_regions_lookup(), trail_store=data_hub.trail_store,
            )
            await sync_alert_state_and_history(user_id, chat_id, sub, current_state)
            await repost_alert_message_to_bottom(
                bot=context.bot,
                chat_id=chat_id,
                user_id=user_id,
                sub=sub,
                current_state=current_state,
                is_manual_check=True,
            )
    except Exception as e:
        logger.warning(f"Failed to fetch initial alert state: {e}")


async def location_handler(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    if not await check_access(update, context):
        return

    msg = update.effective_message
    if not msg or not msg.location:
        return

    lat = msg.location.latitude
    lon = msg.location.longitude
    status_msg = await msg.reply_text("⏳ Визначаю ваше місто, район та область за координатами...")

    deleted = False
    try:
        geo = await reverse_geocode(lat, lon)
        try:
            await status_msg.delete()
            deleted = True
        except Exception:
            pass
        await prompt_location_confirmation(update, context, geo)
    except Exception as e:
        logger.error(f"Error handling location: {e}")
        err_text = (
            f"❌ Не вдалося точно визначити область за GPS: <code>{html.escape(str(e)[:200])}</code>\n\n"
            "Будь ласка, оберіть вашу область вручну або напишіть назву міста через /alerts."
        )
        if not deleted:
            try:
                await status_msg.edit_text(err_text, parse_mode="HTML")
                return
            except Exception:
                pass
        await context.bot.send_message(chat_id=msg.chat_id, text=err_text, parse_mode="HTML")


async def cancel_handler(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    # Auth check enforced! (Previously bypassed private mode)
    if not await check_access(update, context):
        return

    msg = update.effective_message
    if not msg:
        return
    user_id = update.effective_user.id
    chat_id = update.effective_chat.id
    context.user_data.pop("pending_geo", None)
    await set_awaiting_location(user_id, chat_id, False)

    sub = await get_user_subscription(user_id)
    if sub and sub.get("oblast"):
        try:
            async with get_user_lock(user_id):
                alerts_data, threats_data = await fetch_neptun_data()
                ua_data = await fetch_ukraine_alarm_data()
                current_state = evaluate_user_alert_state(
                    sub, alerts_data, threats_data, ua_data,
                    regions_lookup=get_regions_lookup(), trail_store=data_hub.trail_store,
                )
                await sync_alert_state_and_history(user_id, chat_id, sub, current_state)
                await repost_alert_message_to_bottom(
                    bot=context.bot,
                    chat_id=chat_id,
                    user_id=user_id,
                    sub=sub,
                    current_state=current_state,
                    is_manual_check=True,
                )
            return
        except Exception as e:
            logger.warning(f"Failed to repost status card on cancel_handler: {e}")

    await msg.reply_text("Дію скасовано 👍", reply_markup=get_main_reply_keyboard())
