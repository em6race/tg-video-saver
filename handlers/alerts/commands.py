import html
import time
import asyncio
import logging
from datetime import datetime, timezone, timedelta
from telegram import Update, InlineKeyboardButton, InlineKeyboardMarkup, WebAppInfo
from telegram.error import TimedOut, NetworkError
from telegram.ext import ContextTypes

try:
    from zoneinfo import ZoneInfo
    KYIV_TZ = ZoneInfo("Europe/Kyiv")
except Exception:
    KYIV_TZ = timezone(timedelta(hours=2))

from database import (
    set_awaiting_location,
    disable_user_alerts,
    enable_user_alerts,
    get_user_subscription,
    get_user_alert_history,
    get_user_alert_stats,
)
from neptun_alerts import (
    forward_geocode,
    fetch_neptun_data,
    fetch_ukraine_alarm_data,
    get_regions_lookup,
    evaluate_user_alert_state,
    format_alert_message,
    format_alerts_history_message,
    make_threat_signature,
    generate_alerts_map_image,
    get_daily_putin_phrase,
    data_hub,
)
from keyboards import (
    ALERT_REFRESH_COOLDOWN,
    get_alert_inline_keyboard,
    get_main_reply_keyboard,
)
from handlers.common import check_access, delete_user_command_message
from handlers.alerts.state import (
    _user_last_threat_signature,
    _user_last_manual_refresh,
    get_user_lock,
    clear_user_state,
)
from handlers.alerts.location import prompt_location_confirmation
from handlers.alerts.monitoring import (
    repost_alert_message_to_bottom,
    replace_active_alert_message,
    sync_alert_state_and_history,
    is_message_missing_error,
)

logger = logging.getLogger(__name__)


async def _safe_query_answer(query, text: str = "", show_alert: bool = False) -> None:
    try:
        await query.answer(text[:180] if text else None, show_alert=show_alert)
    except Exception:
        pass


async def _show_alerts_menu(user_id: int, chat_id: int, context: ContextTypes.DEFAULT_TYPE) -> None:
    """Renders the /alerts configuration menu cleanly (never recurses into alerts_on_command!)."""
    sub = await get_user_subscription(user_id)
    await set_awaiting_location(user_id, chat_id, True)

    is_enabled = bool(sub and sub.get("enabled"))
    status_str = "🟢 <b>Увімкнено</b>" if is_enabled else "⚪ <b>Вимкнено</b>"
    loc_str = "не встановлено"
    if sub and sub.get("oblast"):
        loc_parts = [p for p in (sub.get("locality"), sub.get("raion"), sub.get("oblast")) if p]
        loc_str = html.escape(", ".join(loc_parts) if loc_parts else sub.get("oblast", ""))

    msg_text = (
        "🚨 <b>Налаштування сповіщень про повітряну тривогу</b>\n\n"
        f"• Статус сповіщень: {status_str}\n"
        f"• Ваша поточна локація: <b>{loc_str}</b>\n\n"
        "📍 <b>Як встановити або змінити місто / локацію:</b>\n"
        "1️⃣ <b>Просто напишіть у чат назву вашого міста чи села</b> (наприклад: <code>Київ</code>, <code>Ірпінь</code>, <code>Полтава</code>)\n"
        "2️⃣ <b>Натисніть «📍 Надіслати мою геопозицію»</b> внизу екрана\n"
        "3️⃣ <b>Або оберіть область зі списку</b> нижче"
    )

    toggle_btn = (
        InlineKeyboardButton("🔕 Вимкнути сповіщення (/alerts_off)", callback_data="alerts_off")
        if is_enabled
        else InlineKeyboardButton("🔔 Увімкнути сповіщення (/alerts_on)", callback_data="alerts_on")
    )

    rows = [
        [
            InlineKeyboardButton("🏙️ Вписати місто / село", callback_data="prompt_city"),
            InlineKeyboardButton("📍 Надіслати GPS", callback_data="prompt_gps"),
        ],
        [InlineKeyboardButton("🗺️ Обрати область зі списку", callback_data="alerts_manual_page_0")],
        [InlineKeyboardButton("🗺️ Карта тривог України", callback_data="alerts_map_refresh")],
        [InlineKeyboardButton("🔍 Перевірити стан тривоги зараз", callback_data="alerts_check")],
        [toggle_btn],
        [InlineKeyboardButton("❌ Закрити меню", callback_data="close_menu")],
    ]
    try:
        from webapp.url_manager import get_webapp_url
        w_url = get_webapp_url()
        if w_url:
            rows.insert(0, [InlineKeyboardButton("📡 Відкрити Радар (App)", web_app=WebAppInfo(url=w_url))])
    except Exception:
        pass

    async with get_user_lock(user_id):
        sent_menu = await context.bot.send_message(
            chat_id=chat_id,
            text=msg_text,
            reply_markup=InlineKeyboardMarkup(rows),
            parse_mode="HTML",
        )
        await replace_active_alert_message(
            bot=context.bot,
            chat_id=chat_id,
            user_id=user_id,
            sub=sub,
            new_msg_id=sent_menu.message_id,
            msg_kind="menu",
        )


async def app_command(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    """Команда /app — відкриває інтерактивний Telegram Mini App у стилі NEPTUN."""
    if not await check_access(update, context):
        return
    await delete_user_command_message(update)
    msg = update.effective_message
    if not msg:
        return

    w_url = None
    try:
        from webapp.url_manager import get_webapp_url
        w_url = get_webapp_url()
    except Exception:
        pass

    if not w_url:
        await msg.reply_text(
            "⚠️ <b>Веб-додаток (Радар) ще запускається або HTTPS-тунель недоступний.</b>\n"
            "Спробуйте за кілька секунд або скористайтесь /map.",
            parse_mode="HTML",
        )
        return

    kb = InlineKeyboardMarkup([
        [InlineKeyboardButton("🚨 Відкрити Радар тривог (App)", web_app=WebAppInfo(url=w_url))],
        [InlineKeyboardButton("🗺️ Статична карта в чаті", callback_data="alerts_map_refresh")],
    ])
    await msg.reply_text(
        "📡 <b>Інтерактивний Радар тривог (NEPTUN + UkraineAlarm)</b>\n\n"
        "• Жива WebGL-карта областей, районів і ТОТ\n"
        "• Приблизна траєкторія шахедів і ракет + конус курсу + ETA\n"
        "• Мульти-локації (до 5 точок) та індивідуальні радіуси\n"
        "• Жива стрічка моніторингових каналів та історія тривог",
        reply_markup=kb,
        parse_mode="HTML",
    )


async def alerts_command(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    if not await check_access(update, context):
        return

    await delete_user_command_message(update)
    msg = update.effective_message
    user_id = update.effective_user.id
    chat_id = update.effective_chat.id

    args = context.args or []
    if args:
        arg_lower = args[0].lower().strip()
        if arg_lower in ("on", "1", "start", "enable", "увімк", "увімкнути"):
            await alerts_on_command(update, context)
            return
        if arg_lower in ("off", "0", "stop", "disable", "вимк", "вимкнути"):
            await alerts_off_command(update, context)
            return

        query = " ".join(args).strip()
        safe_q = html.escape(query)
        status_msg = await context.bot.send_message(chat_id=chat_id, text=f"🔍 Шукаю населений пункт «{safe_q}»...", parse_mode="HTML")
        geo = await forward_geocode(query)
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
                "Спробуйте надіслати геопозицію кнопкою або оберіть область зі списку:",
                parse_mode="HTML",
            )
            async def _del_later(m):
                await asyncio.sleep(6)
                try:
                    await m.delete()
                except Exception:
                    pass
            t = asyncio.create_task(_del_later(status_msg))
            bg = context.application.bot_data.setdefault("bg_tasks", set())
            bg.add(t)
            t.add_done_callback(bg.discard)

    await _show_alerts_menu(user_id, chat_id, context)


async def alerts_on_command(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    if not await check_access(update, context):
        return

    await delete_user_command_message(update)
    user_id = update.effective_user.id
    chat_id = update.effective_chat.id

    if await enable_user_alerts(user_id, chat_id):
        sub = await get_user_subscription(user_id)
        loc_parts = [p for p in (sub.get("locality"), sub.get("raion"), sub.get("oblast")) if p]
        loc_str = html.escape(", ".join(loc_parts) if loc_parts else sub.get("oblast", ""))
        await context.bot.send_message(
            chat_id=chat_id,
            text=(
                "🔔 <b>Сповіщення про повітряну тривогу успішно УВІМКНЕНО!</b>\n\n"
                f"📍 <b>Регіон моніторингу:</b> {loc_str}\n\n"
                "Вимкнути можна будь-коли командою /alerts_off."
            ),
            reply_markup=get_main_reply_keyboard(),
            parse_mode="HTML",
        )
    else:
        await context.bot.send_message(
            chat_id=chat_id,
            text=(
                "📍 <b>У вас ще не встановлено регіон для сповіщень!</b>\n\n"
                "Будь ласка, надішліть вашу геопозицію або оберіть область зі списку:"
            ),
            reply_markup=get_main_reply_keyboard(),
            parse_mode="HTML",
        )
        # Call _show_alerts_menu directly -> fixes infinite recursion bug on /alerts on!
        await _show_alerts_menu(user_id, chat_id, context)


async def alerts_off_command(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    if not await check_access(update, context):
        return

    await delete_user_command_message(update)
    user_id = update.effective_user.id
    chat_id = update.effective_chat.id
    await disable_user_alerts(user_id)
    clear_user_state(user_id)

    await context.bot.send_message(
        chat_id=chat_id,
        text=(
            "🔕 <b>Сповіщення про повітряну тривогу ВИМКНЕНО.</b>\n\n"
            "Щоб увімкнути знову, натисніть /alerts_on."
        ),
        reply_markup=get_main_reply_keyboard(),
        parse_mode="HTML",
    )


async def map_command(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    if not await check_access(update, context):
        return

    await delete_user_command_message(update)
    user_id = update.effective_user.id
    chat_id = update.effective_chat.id
    now = time.time()
    last_refresh = _user_last_manual_refresh.get(user_id, 0.0)
    if now - last_refresh < ALERT_REFRESH_COOLDOWN:
        remaining = int(ALERT_REFRESH_COOLDOWN - (now - last_refresh)) + 1
        await context.bot.send_message(chat_id=chat_id, text=f"⏳ Зачекайте ще {remaining} сек перед наступним оновленням карти.")
        return

    _user_last_manual_refresh[user_id] = now
    sub = await get_user_subscription(user_id)
    status_msg = await context.bot.send_message(chat_id=chat_id, text="⏳ Малюю актуальну карту повітряних тривог України...")

    try:
        alerts_data, threats_data = await fetch_neptun_data(force=True)
        ua_data = await fetch_ukraine_alarm_data()
        photo_buf, caption_html = await generate_alerts_map_image(alerts_data, threats_data, sub, ua_data=ua_data)

        kb_rows = [
            [InlineKeyboardButton("🔄 Оновити карту", callback_data="alerts_map_refresh")],
            [InlineKeyboardButton("🌐 Жива онлайн-карта (NEPTUN)", url="https://neptun.in.ua/")],
            [
                InlineKeyboardButton("🏠 В меню", callback_data="open_alerts"),
                InlineKeyboardButton("❌ Закрити карту", callback_data="close_map"),
            ],
        ]
        try:
            from webapp.url_manager import get_webapp_url
            w_url = get_webapp_url()
            if w_url:
                kb_rows.insert(0, [InlineKeyboardButton("📡 Відкрити інтерактивний Радар (App)", web_app=WebAppInfo(url=w_url))])
        except Exception:
            pass
        inline_kb = InlineKeyboardMarkup(kb_rows)

        sent_photo = None
        for attempt in range(2):
            try:
                photo_buf.seek(0)
                sent_photo = await context.bot.send_photo(
                    chat_id=chat_id,
                    photo=photo_buf,
                    caption=caption_html,
                    reply_markup=inline_kb,
                    parse_mode="HTML",
                    write_timeout=60.0,
                    read_timeout=60.0,
                )
                break
            except (TimedOut, NetworkError) as net_err:
                if attempt == 0:
                    logger.warning(f"map_command send_photo attempt 1 failed ({net_err}), retrying...")
                    await asyncio.sleep(1.5)
                else:
                    raise

        try:
            await status_msg.delete()
        except Exception:
            pass

        if sent_photo:
            async with get_user_lock(user_id):
                await replace_active_alert_message(
                    bot=context.bot,
                    chat_id=chat_id,
                    user_id=user_id,
                    sub=sub,
                    new_msg_id=sent_photo.message_id,
                    msg_kind="map",
                )
    except Exception as e:
        logger.error(f"Error generating map: {e}")
        try:
            await status_msg.edit_text(f"❌ Не вдалося створити карту: <code>{html.escape(str(e)[:250])}</code>", parse_mode="HTML")
        except Exception:
            pass


async def handle_manual_alert_refresh(query, user_id: int) -> None:
    """Обробляє ручне оновлення статусу тривог з кулдауном і синхронізацією історії."""
    now = time.time()
    last_refresh = _user_last_manual_refresh.get(user_id, 0.0)
    if now - last_refresh < ALERT_REFRESH_COOLDOWN:
        remaining = int(ALERT_REFRESH_COOLDOWN - (now - last_refresh)) + 1
        await _safe_query_answer(query, f"⏳ Зачекайте {remaining} сек перед наступним оновленням!", show_alert=False)
        return

    sub = await get_user_subscription(user_id)
    if not sub or not sub.get("oblast"):
        await _safe_query_answer(query, "📍 Спочатку вкажіть вашу локацію через /alerts", show_alert=True)
        return

    _user_last_manual_refresh[user_id] = now
    chat_id = query.message.chat_id if query.message else user_id
    # Clear awaiting_location when user explicitly checks status
    if sub.get("awaiting_location"):
        await set_awaiting_location(user_id, chat_id, False)

    current_msg_id = query.message.message_id if query.message else None
    await _safe_query_answer(query, "Оновлюю статус...")

    try:
        async with get_user_lock(user_id):
            fresh_sub = await get_user_subscription(user_id) or sub
            last_stored_msg_id = fresh_sub.get("last_alert_msg_id")

            alerts_data, threats_data = await fetch_neptun_data(force=True)
            ua_data = await fetch_ukraine_alarm_data()
            current_state = evaluate_user_alert_state(
                fresh_sub, alerts_data, threats_data, ua_data,
                regions_lookup=get_regions_lookup(), trail_store=data_hub.trail_store,
            )

            prev_sig = _user_last_threat_signature.get(user_id)
            current_sig = make_threat_signature(current_state)
            prev_lvl, prev_type = await sync_alert_state_and_history(user_id, chat_id, fresh_sub, current_state, now)

            sound_enabled = fresh_sub.get("sound_enabled", True)
            putin_enabled = fresh_sub.get("putin_check_enabled", True)
            msg_text = format_alert_message(fresh_sub, current_state, is_manual_check=True, prev_level=prev_lvl, prev_alert_type=prev_type)
            alert_kb = get_alert_inline_keyboard(sound_enabled, putin_enabled)

            edited_inplace = False
            if current_msg_id and current_msg_id == last_stored_msg_id and getattr(query.message, "text", None):
                try:
                    await query.edit_message_text(
                        text=msg_text,
                        reply_markup=alert_kb,
                        parse_mode="HTML",
                        disable_web_page_preview=True,
                    )
                    edited_inplace = True
                except Exception as edit_err:
                    if "message is not modified" in str(edit_err).lower():
                        edited_inplace = True
                    elif is_message_missing_error(edit_err):
                        edited_inplace = False
                    else:
                        raise

            if not edited_inplace:
                await repost_alert_message_to_bottom(
                    bot=query.get_bot(),
                    chat_id=chat_id,
                    user_id=user_id,
                    sub=fresh_sub,
                    current_state=current_state,
                    is_manual_check=True,
                    prev_level=prev_lvl,
                    prev_alert_type=prev_type,
                    extra_msg_id_to_delete=current_msg_id,
                )

            _ = current_sig != prev_sig  # already answered promptly above
    except Exception as e:
        logger.error(f"Error in manual alert refresh: {e}", exc_info=True)
        await _safe_query_answer(query, f"❌ Помилка оновлення: {str(e)[:120]}", show_alert=True)


async def status_command(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    """Команда /status або /check для ручної перевірки ситуації."""
    if not await check_access(update, context):
        return

    await delete_user_command_message(update)
    user_id = update.effective_user.id
    chat_id = update.effective_chat.id
    now = time.time()
    last_refresh = _user_last_manual_refresh.get(user_id, 0.0)
    if now - last_refresh < ALERT_REFRESH_COOLDOWN:
        remaining = int(ALERT_REFRESH_COOLDOWN - (now - last_refresh)) + 1
        await context.bot.send_message(chat_id=chat_id, text=f"⏳ Зачекайте ще {remaining} сек перед наступним оновленням статусу.")
        return

    sub = await get_user_subscription(user_id)
    if not sub or not sub.get("oblast"):
        await context.bot.send_message(
            chat_id=chat_id,
            text=(
                "📍 У вас ще не встановлено локацію для моніторингу!\n"
                "Скористайтеся командою /alerts, щоб вказати ваше місто."
            ),
        )
        return

    _user_last_manual_refresh[user_id] = now
    status_msg = await context.bot.send_message(chat_id=chat_id, text="🔍 Отримуємо актуальні дані про тривоги...")

    deleted = False
    try:
        async with get_user_lock(user_id):
            alerts_data, threats_data = await fetch_neptun_data(force=True)
            ua_data = await fetch_ukraine_alarm_data()
            current_state = evaluate_user_alert_state(
                sub, alerts_data, threats_data, ua_data,
                regions_lookup=get_regions_lookup(), trail_store=data_hub.trail_store,
            )
            prev_lvl, prev_type = await sync_alert_state_and_history(user_id, chat_id, sub, current_state, now)
            try:
                await status_msg.delete()
                deleted = True
            except Exception:
                pass
            await repost_alert_message_to_bottom(
                bot=context.bot,
                chat_id=chat_id,
                user_id=user_id,
                sub=sub,
                current_state=current_state,
                is_manual_check=True,
                prev_level=prev_lvl,
                prev_alert_type=prev_type,
            )
    except Exception as e:
        logger.error(f"Error in status_command: {e}")
        err_text = f"❌ Не вдалося отримати статус: <code>{html.escape(str(e)[:200])}</code>"
        if not deleted:
            try:
                await status_msg.edit_text(err_text, parse_mode="HTML")
                return
            except Exception:
                pass
        await context.bot.send_message(chat_id=chat_id, text=err_text, parse_mode="HTML")


async def putin_command(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    if not await check_access(update, context):
        return
    await delete_user_command_message(update)
    msg = update.effective_message
    if not msg:
        return
    user_id = update.effective_user.id
    sub = await get_user_subscription(user_id)
    putin_enabled = sub.get("putin_check_enabled", True) if sub else True

    kyiv_now = datetime.now(KYIV_TZ)
    kyiv_today = kyiv_now.strftime("%d.%m.%Y")
    daily_phrase = get_daily_putin_phrase(kyiv_now)

    status_text = (
        f"☠️ <b>{kyiv_today}. Чи здох путін?</b>\n"
        f"<b>{html.escape(daily_phrase)}</b>\n\n"
        "• ЗСУ та сили оборони працюють над цим 24/7 🇺🇦\n"
        "• Бавовна неминуча 🔥\n\n"
        "💡 <i>Цей статус також відображається прямо у вашій картці тривог (/status).</i>"
    )
    # Consistent label semantics matching keyboards.py ("УВІМК" when enabled)
    toggle_btn = (
        InlineKeyboardButton("☠️ Путін у картці: УВІМК", callback_data="toggle_putin")
        if putin_enabled
        else InlineKeyboardButton("☠️ Путін у картці: ВИМК", callback_data="toggle_putin")
    )
    await msg.reply_text(status_text, reply_markup=InlineKeyboardMarkup([[toggle_btn]]), parse_mode="HTML")


async def alerts_history_command(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    if not await check_access(update, context):
        return
    await delete_user_command_message(update)
    user_id = update.effective_user.id
    chat_id = update.effective_chat.id
    sub = await get_user_subscription(user_id)
    if not sub or not sub.get("oblast"):
        await context.bot.send_message(
            chat_id=chat_id,
            text="📍 Спочатку вкажіть ваше місто або область для перегляду історії:\n/alerts",
            parse_mode="HTML",
        )
        return

    records = await get_user_alert_history(user_id, limit=5)
    stats = await get_user_alert_stats(user_id, days=7)
    msg_text = format_alerts_history_message(sub, records, stats)

    kb = InlineKeyboardMarkup([
        [
            InlineKeyboardButton("🔄 Оновити", callback_data="alerts_history"),
            InlineKeyboardButton("📊 Статус", callback_data="refresh_alert_status"),
        ],
        [
            InlineKeyboardButton("⚙️ Меню", callback_data="alerts_settings_menu"),
        ],
    ])
    async with get_user_lock(user_id):
        sent_history = await context.bot.send_message(
            chat_id=chat_id,
            text=msg_text,
            reply_markup=kb,
            parse_mode="HTML",
        )
        await replace_active_alert_message(
            bot=context.bot,
            chat_id=chat_id,
            user_id=user_id,
            sub=sub,
            new_msg_id=sent_history.message_id,
            msg_kind="history",
        )
