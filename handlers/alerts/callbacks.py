import os
import re
import sys
import html
import time
import logging
import asyncio
import subprocess
from telegram import Update, InlineKeyboardButton, InlineKeyboardMarkup, WebAppInfo
from telegram.error import TimedOut, NetworkError
from telegram.ext import ContextTypes

from database import (
    is_admin,
    set_awaiting_location,
    save_user_location,
    disable_user_alerts,
    enable_user_alerts,
    get_user_subscription,
    get_user_alert_history,
    get_user_alert_stats,
    toggle_user_sound,
    toggle_user_putin,
    revoke_invite,
    clear_unused_invites,
    remove_allowed_user,
)
from neptun_alerts import (
    fetch_neptun_data,
    fetch_ukraine_alarm_data,
    get_regions_lookup,
    evaluate_user_alert_state,
    format_alerts_history_message,
    generate_alerts_map_image,
    UKRAINE_OBLASTS,
    data_hub,
)
from keyboards import (
    build_alert_settings_view,
    get_main_reply_keyboard,
    ALERT_REFRESH_COOLDOWN,
)
from handlers.common import (
    ADMIN_ID,
    check_access,
    help_command,
    is_media_plugin_enabled,
    is_alerts_plugin_enabled,
)
from handlers.admin import (
    get_invite_builder_keyboard,
    send_created_invite_message,
    build_invites_list_view,
    build_users_list_view,
)
from handlers.alerts.state import (
    _user_last_manual_refresh,
    get_user_lock,
    clear_user_state,
)
from handlers.alerts.location import save_and_confirm_location
from handlers.alerts.monitoring import (
    repost_alert_message_to_bottom,
    replace_active_alert_message,
    sync_alert_state_and_history,
    is_message_missing_error,
)
from handlers.alerts.commands import (
    alerts_command,
    handle_manual_alert_refresh,
)

logger = logging.getLogger(__name__)
_ERR_ID_RE = re.compile(r"^[A-Za-z0-9_-]{3,120}$")


async def _safe_answer(query, text: str = "", show_alert: bool = False) -> None:
    try:
        await query.answer(text[:180] if text else None, show_alert=show_alert)
    except Exception:
        pass


async def _safe_edit_text(query, text: str, reply_markup=None, parse_mode: str = "HTML", disable_web_page_preview: bool = False) -> bool:
    try:
        await query.edit_message_text(
            text=text,
            reply_markup=reply_markup,
            parse_mode=parse_mode,
            disable_web_page_preview=disable_web_page_preview,
        )
        return True
    except Exception as err:
        if "message is not modified" in str(err).lower():
            return True
        if is_message_missing_error(err):
            return False
        logger.warning(f"edit_message_text failed: {err}")
        return False


def _track_bg(context: ContextTypes.DEFAULT_TYPE, coro) -> None:
    task = asyncio.create_task(coro)
    bg = context.application.bot_data.setdefault("bg_tasks", set())
    bg.add(task)
    task.add_done_callback(bg.discard)


async def handle_callback_query(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    query = update.callback_query
    if not query:
        return

    if not await check_access(update, context):
        await _safe_answer(query)
        return

    choice = query.data or ""
    msg = query.message
    chat_id = getattr(msg, "chat_id", None) or update.effective_user.id
    user_id = query.from_user.id

    # --- CLOSE ADMIN MESSAGE (never touches alerts/subscriptions!) ---
    if choice == "close_admin_msg":
        await _safe_answer(query)
        if msg:
            try:
                await msg.delete()
            except Exception:
                pass
        return

    # --- AUTO-HEAL (ADMIN ONLY, explicit button trigger) ---
    if choice.startswith("heal_bug:") or choice == "heal_all_bugs":
        if not await is_admin(user_id, ADMIN_ID):
            await _safe_answer(query, "У вас немає прав для цієї дії 🚫", show_alert=True)
            return

        from error_tracker import BASE_DIR
        auto_heal_script = os.path.join(BASE_DIR, "auto_heal.py")
        if not os.path.exists(auto_heal_script):
            await _safe_answer(query, "❌ Скрипт auto_heal.py не знайдено!", show_alert=True)
            return

        if choice == "heal_all_bugs":
            await _safe_answer(query, "🩺 Запускаю Auto-Heal (безпечний режим)...")
            subprocess.Popen(
                [sys.executable, auto_heal_script, "--commit"],
                cwd=BASE_DIR,
                stdout=subprocess.DEVNULL,
                stderr=subprocess.DEVNULL,
                start_new_session=True if os.name != "nt" else False,
            )
            await _safe_edit_text(
                query,
                "🩺 <b>Auto-Heal запущено для невирішених багів!</b>\n"
                "<i>Фікси готуються локально з валідацією синтаксису; звіт надійде окремо.</i>",
            )
        else:
            err_id = choice.split(":", 1)[1].strip()
            if not _ERR_ID_RE.match(err_id):
                await _safe_answer(query, "❌ Невалідний ID багу!", show_alert=True)
                return
            await _safe_answer(query, "🩺 Запускаю Auto-Heal...")
            subprocess.Popen(
                [sys.executable, auto_heal_script, "--id", err_id, "--commit"],
                cwd=BASE_DIR,
                stdout=subprocess.DEVNULL,
                stderr=subprocess.DEVNULL,
                start_new_session=True if os.name != "nt" else False,
            )
            await _safe_edit_text(
                query,
                f"🩺 <b>Auto-Heal запущено для <code>#{html.escape(err_id)}</code>!</b>\n"
                "<i>Звіт про діагностику та перевірку надійде окремим повідомленням.</i>",
            )
        return

    # --- INVITE BUILDER & MANAGEMENT (ADMIN ONLY) ---
    if choice.startswith("inv_"):
        if not await is_admin(user_id, ADMIN_ID):
            await _safe_answer(query, "У вас немає прав для цієї дії 🚫", show_alert=True)
            return

        try:
            if choice.startswith("inv_cfg_u:") or choice.startswith("inv_cfg_d:"):
                parts = choice.split(":")
                if len(parts) != 3:
                    await _safe_answer(query, "Невалідні параметри кнопки.", show_alert=True)
                    return
                sel_uses = max(0, min(1000, int(parts[1])))
                sel_dur = max(0, min(525600, int(parts[2])))
                await _safe_answer(query)
                text, kb = get_invite_builder_keyboard(selected_uses=sel_uses, selected_dur=sel_dur)
                await _safe_edit_text(query, text, reply_markup=kb, parse_mode="HTML")
                return

            if choice.startswith("inv_create:"):
                parts = choice.split(":")
                if len(parts) != 3:
                    await _safe_answer(query, "Невалідні параметри кнопки.", show_alert=True)
                    return
                sel_uses = max(0, min(1000, int(parts[1])))
                sel_dur = max(0, min(525600, int(parts[2])))
                await _safe_answer(query, "🎟️ Створюю запрошення...")
                if msg:
                    try:
                        await msg.delete()
                    except Exception:
                        pass
                await send_created_invite_message(context.bot, chat_id, user_id, max_uses=sel_uses, duration_minutes=sel_dur)
                return

            if choice == "inv_open_builder":
                await _safe_answer(query)
                text, kb = get_invite_builder_keyboard(selected_uses=1, selected_dur=30)
                await _safe_edit_text(query, text, reply_markup=kb, parse_mode="HTML")
                return

            if choice == "inv_list":
                await _safe_answer(query)
                text, kb = await build_invites_list_view(context.bot)
                await _safe_edit_text(query, text, reply_markup=kb, parse_mode="HTML", disable_web_page_preview=True)
                return

            if choice.startswith("inv_revoke:"):
                code = choice.split(":", 1)[1].strip()
                await revoke_invite(code)
                await _safe_answer(query, "🗑️ Посилання-запрошення анульовано!")
                if msg:
                    try:
                        await msg.delete()
                    except Exception:
                        pass
                return

            if choice.startswith("inv_revoke_list:"):
                code = choice.split(":", 1)[1].strip()
                _, msg_pair = await revoke_invite(code)
                if msg_pair:
                    try:
                        await context.bot.delete_message(chat_id=msg_pair[0], message_id=msg_pair[1])
                    except Exception:
                        pass
                await _safe_answer(query, "🗑️ Запрошення анульовано!")
                text, kb = await build_invites_list_view(context.bot)
                await _safe_edit_text(query, text, reply_markup=kb, parse_mode="HTML", disable_web_page_preview=True)
                return

            if choice == "inv_clear_all":
                deleted, msgs_to_delete = await clear_unused_invites()
                for c_id, m_id in msgs_to_delete:
                    try:
                        await context.bot.delete_message(chat_id=c_id, message_id=m_id)
                    except Exception:
                        pass
                await _safe_answer(query, f"🗑️ Анульовано запрошень: {deleted}", show_alert=True)
                text, kb = await build_invites_list_view(context.bot)
                await _safe_edit_text(query, text, reply_markup=kb, parse_mode="HTML", disable_web_page_preview=True)
                return
        except ValueError:
            await _safe_answer(query, "Помилка параметрів запрошення.", show_alert=True)
            return

    if choice.startswith("usr_remove:"):
        if not await is_admin(user_id, ADMIN_ID):
            await _safe_answer(query, "У вас немає прав для цієї дії 🚫", show_alert=True)
            return
        try:
            target_uid = int(choice.split(":", 1)[1])
        except ValueError:
            await _safe_answer(query, "Невалідний ID користувача.", show_alert=True)
            return
        if target_uid == user_id or await is_admin(target_uid, ADMIN_ID):
            await _safe_answer(query, "Не можна видалити адміністратора!", show_alert=True)
            return
        await remove_allowed_user(target_uid)
        clear_user_state(target_uid)
        await _safe_answer(query, "🗑️ Користувача видалено зі списку доступу!")
        text, kb = await build_users_list_view()
        await _safe_edit_text(query, text, reply_markup=kb, parse_mode="HTML")
        return

    if choice == "open_help":
        await _safe_answer(query)
        await help_command(update, context)
        return

    # --- MEDIA PLUGIN: YOUTUBE FORMAT BUTTONS ---
    if is_media_plugin_enabled() and choice in ("yt_video", "yt_audio", "yt_both"):
        from handlers.media import process_video, process_audio, send_typing_action
        await _safe_answer(query)
        reply_to = getattr(msg, "reply_to_message", None)
        raw_msg_text = ((getattr(reply_to, "text", None) or getattr(reply_to, "caption", None) or "")).strip()
        if not raw_msg_text:
            await _safe_edit_text(query, "❌ Помилка: не вдалося знайти оригінальне посилання. Відправте його ще раз.")
            return

        url_match = re.search(r"https?://[^\s]+", raw_msg_text)
        url = url_match.group(0) if url_match else raw_msg_text
        await _safe_edit_text(query, "⏳ Завантажую, зачекайте...")
        typing_task = asyncio.create_task(send_typing_action(chat_id, context))
        try:
            if choice == "yt_video":
                await process_video(reply_to, context, url)
            elif choice == "yt_audio":
                await process_audio(reply_to, context, url)
            elif choice == "yt_both":
                await process_video(reply_to, context, url)
                await process_audio(reply_to, context, url)
        finally:
            typing_task.cancel()
            if msg:
                try:
                    await msg.delete()
                except Exception:
                    pass
        return

    # --- STRICT PLUGIN ISOLATION: everything below is ONLY for alerts plugin! ---
    if not is_alerts_plugin_enabled():
        if choice == "close_menu" and msg:
            await _safe_answer(query)
            try:
                await msg.delete()
            except Exception:
                pass
            return
        await _safe_answer(query, "Ця функція вимкнена у цьому боті.")
        return

    # --- ALERTS CALLBACKS ---
    if choice == "open_alerts":
        await _safe_answer(query)
        await set_awaiting_location(user_id, chat_id, True)
        if msg:
            try:
                await msg.delete()
            except Exception:
                pass
        await alerts_command(update, context)
        return

    elif choice == "close_menu":
        await _safe_answer(query)
        await set_awaiting_location(user_id, chat_id, False)
        context.user_data.pop("pending_geo", None)
        if msg:
            try:
                await msg.delete()
            except Exception:
                pass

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
                    prev_lvl, prev_type = await sync_alert_state_and_history(user_id, chat_id, sub, current_state)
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
                logger.warning(f"Failed to repost status card on close_menu: {e}")
        else:
            close_msg = await context.bot.send_message(
                chat_id=chat_id,
                text="Меню закрито 👍",
                reply_markup=get_main_reply_keyboard(),
            )

            async def _auto_del(m):
                await asyncio.sleep(2)
                try:
                    await m.delete()
                except Exception:
                    pass
            _track_bg(context, _auto_del(close_msg))
        return

    elif choice == "close_map":
        await _safe_answer(query)
        if msg:
            try:
                await msg.delete()
            except Exception:
                pass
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
                    prev_lvl, prev_type = await sync_alert_state_and_history(user_id, chat_id, sub, current_state)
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
                logger.warning(f"Failed to repost status card on close_map: {e}")
        return

    elif choice == "prompt_city":
        await _safe_answer(query)
        await set_awaiting_location(user_id, chat_id, True)
        await context.bot.send_message(
            chat_id=chat_id,
            text=(
                "🏙️ <b>Напишіть у цей чат назву вашого міста, селища або села в Україні</b>\n"
                "<i>(наприклад: <code>Київ</code>, <code>Ірпінь</code>, <code>Бровари</code>, <code>с. Софіївська Борщагівка</code>)</i>\n\n"
                "📍 Або натисніть кнопку <b>«📍 Надіслати мою геопозицію»</b> внизу екрана:"
            ),
            reply_markup=get_main_reply_keyboard(),
            parse_mode="HTML",
        )
        return

    elif choice == "prompt_gps":
        await _safe_answer(query)
        await set_awaiting_location(user_id, chat_id, True)
        await context.bot.send_message(
            chat_id=chat_id,
            text="📍 <b>Натисніть кнопку «📍 Надіслати мою геопозицію» внизу екрана</b> (або напишіть назву міста у чат):",
            reply_markup=get_main_reply_keyboard(),
            parse_mode="HTML",
        )
        return

    elif choice == "alerts_settings_menu":
        await _safe_answer(query)
        sub = await get_user_subscription(user_id)
        text, kb = build_alert_settings_view(sub)
        if not await _safe_edit_text(query, text, reply_markup=kb, parse_mode="HTML"):
            await context.bot.send_message(chat_id=chat_id, text=text, reply_markup=kb, parse_mode="HTML")
        return

    elif choice == "back_to_status":
        await _safe_answer(query)
        sub = await get_user_subscription(user_id)
        if not sub or not sub.get("oblast"):
            await _safe_edit_text(
                query,
                "📍 Спочатку оберіть місто або область для моніторингу:",
                reply_markup=InlineKeyboardMarkup([
                    [InlineKeyboardButton("🚨 Налаштувати тривоги", callback_data="open_alerts")],
                    [InlineKeyboardButton("❌ Закрити", callback_data="close_menu")],
                ]),
            )
            return
        async with get_user_lock(user_id):
            alerts_data, threats_data = await fetch_neptun_data()
            ua_data = await fetch_ukraine_alarm_data()
            current_state = evaluate_user_alert_state(
                sub, alerts_data, threats_data, ua_data,
                regions_lookup=get_regions_lookup(), trail_store=data_hub.trail_store,
            )
            prev_lvl, prev_type = await sync_alert_state_and_history(user_id, chat_id, sub, current_state)
            await repost_alert_message_to_bottom(
                bot=context.bot,
                chat_id=chat_id,
                user_id=user_id,
                sub=sub,
                current_state=current_state,
                is_manual_check=True,
                prev_level=prev_lvl,
                prev_alert_type=prev_type,
                extra_msg_id_to_delete=getattr(msg, "message_id", None),
            )
        return

    elif choice == "toggle_sound":
        new_sound = await toggle_user_sound(user_id)
        status_text = "🔔 Сповіщення зі звуком УВІМКНЕНО!" if new_sound else "🔕 Сповіщення без звуку (тихий режим) УВІМКНЕНО!"
        await _safe_answer(query, status_text)
        sub = await get_user_subscription(user_id)
        text, kb = build_alert_settings_view(sub)
        await _safe_edit_text(query, text, reply_markup=kb, parse_mode="HTML")
        return

    elif choice == "toggle_putin":
        new_putin = await toggle_user_putin(user_id)
        status_text = "☠️ Статус путіна УВІМКНЕНО в картці!" if new_putin else "☠️ Статус путіна ВИМКНЕНО з картки!"
        await _safe_answer(query, status_text)
        sub = await get_user_subscription(user_id)
        msg_text_cur = getattr(msg, "text", None) or ""
        if "Чи здох путін?" in msg_text_cur:
            toggle_btn = (
                InlineKeyboardButton("☠️ Путін у картці: УВІМК", callback_data="toggle_putin")
                if new_putin
                else InlineKeyboardButton("☠️ Путін у картці: ВИМК", callback_data="toggle_putin")
            )
            try:
                await query.edit_message_reply_markup(reply_markup=InlineKeyboardMarkup([[toggle_btn]]))
            except Exception:
                pass
            return
        text, kb = build_alert_settings_view(sub)
        await _safe_edit_text(query, text, reply_markup=kb, parse_mode="HTML")
        return

    elif choice in ("alerts_check", "refresh_alert_status"):
        await handle_manual_alert_refresh(query, user_id)
        return

    elif choice == "alerts_history":
        sub = await get_user_subscription(user_id)
        if not sub or not sub.get("oblast"):
            # Answer ONCE with alert (fixes double query.answer bug!)
            await _safe_answer(query, "📍 Спочатку оберіть місто або область!", show_alert=True)
            return
        await _safe_answer(query, "Завантажую історію...")
        records = await get_user_alert_history(user_id, limit=5)
        stats = await get_user_alert_stats(user_id, days=7)
        msg_text = format_alerts_history_message(sub, records, stats)
        kb = InlineKeyboardMarkup([
            [
                InlineKeyboardButton("🔄 Оновити", callback_data="alerts_history"),
                InlineKeyboardButton("📊 Статус", callback_data="refresh_alert_status"),
            ],
            [InlineKeyboardButton("⚙️ Меню", callback_data="alerts_settings_menu")],
        ])
        if not await _safe_edit_text(query, msg_text, reply_markup=kb, parse_mode="HTML"):
            async with get_user_lock(user_id):
                sent = await context.bot.send_message(chat_id=chat_id, text=msg_text, reply_markup=kb, parse_mode="HTML")
                await replace_active_alert_message(
                    bot=context.bot,
                    chat_id=chat_id,
                    user_id=user_id,
                    sub=sub,
                    new_msg_id=sent.message_id,
                    extra_msg_id_to_delete=getattr(msg, "message_id", None),
                    msg_kind="history",
                )
        return

    elif choice == "alerts_map_refresh":
        now = time.time()
        last_refresh = _user_last_manual_refresh.get(user_id, 0.0)
        if now - last_refresh < ALERT_REFRESH_COOLDOWN:
            remaining = int(ALERT_REFRESH_COOLDOWN - (now - last_refresh)) + 1
            await _safe_answer(query, f"⏳ Зачекайте {remaining} сек перед оновленням карти!")
            return

        _user_last_manual_refresh[user_id] = now
        await _safe_answer(query, "Оновлюю карту...")

        sub = await get_user_subscription(user_id)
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
                        logger.warning(f"Map upload attempt 1 failed ({net_err}), retrying...")
                        await asyncio.sleep(1.5)
                    else:
                        raise

            if sent_photo:
                async with get_user_lock(user_id):
                    await replace_active_alert_message(
                        bot=context.bot,
                        chat_id=chat_id,
                        user_id=user_id,
                        sub=sub,
                        new_msg_id=sent_photo.message_id,
                        extra_msg_id_to_delete=getattr(msg, "message_id", None),
                        msg_kind="map",
                    )
        except Exception as e:
            logger.error(f"Error refreshing map: {e}")
            try:
                err_msg = await context.bot.send_message(
                    chat_id=chat_id,
                    text=f"❌ Не вдалося оновити карту: <code>{html.escape(str(e)[:200])}</code>",
                    parse_mode="HTML",
                )

                async def _auto_del(m):
                    await asyncio.sleep(6)
                    try:
                        await m.delete()
                    except Exception:
                        pass
                _track_bg(context, _auto_del(err_msg))
            except Exception:
                pass
        return

    elif choice == "alerts_on":
        await _safe_answer(query)
        if await enable_user_alerts(user_id, chat_id):
            sub = await get_user_subscription(user_id)
            loc_parts = [p for p in (sub.get("locality"), sub.get("raion"), sub.get("oblast")) if p]
            loc_str = html.escape(", ".join(loc_parts) if loc_parts else sub.get("oblast", ""))
            kb = InlineKeyboardMarkup([[InlineKeyboardButton("🏠 В меню", callback_data="open_alerts")]])
            await _safe_edit_text(query, f"🔔 <b>Сповіщення про повітряну тривогу УВІМКНЕНО!</b>\n\n📍 Регіон: {loc_str}", reply_markup=kb, parse_mode="HTML")
        else:
            kb = InlineKeyboardMarkup([[InlineKeyboardButton("🏠 В меню", callback_data="open_alerts")]])
            await _safe_edit_text(query, "📍 Спочатку вкажіть вашу область (надішліть локацію або оберіть зі списку через /alerts).", reply_markup=kb)
        return

    elif choice == "alerts_off":
        await _safe_answer(query)
        await disable_user_alerts(user_id)
        clear_user_state(user_id)
        kb = InlineKeyboardMarkup([[InlineKeyboardButton("🏠 В меню", callback_data="open_alerts")]])
        await _safe_edit_text(query, "🔕 <b>Сповіщення про повітряну тривогу ВИМКНЕНО.</b>\n\nУвімкнути знову можна командою /alerts_on.", reply_markup=kb, parse_mode="HTML")
        return

    elif choice.startswith("alerts_manual_page_"):
        await _safe_answer(query)
        try:
            page = max(0, int(choice.split("_")[-1]))
        except ValueError:
            page = 0
        per_page = 8
        total = len(UKRAINE_OBLASTS)
        max_page = max(0, (total - 1) // per_page)
        page = min(page, max_page)
        start_idx = page * per_page
        end_idx = min(start_idx + per_page, total)

        buttons = []
        for i in range(start_idx, end_idx, 2):
            row = [InlineKeyboardButton(UKRAINE_OBLASTS[i], callback_data=f"set_oblast:{UKRAINE_OBLASTS[i]}")]
            if i + 1 < end_idx:
                row.append(InlineKeyboardButton(UKRAINE_OBLASTS[i + 1], callback_data=f"set_oblast:{UKRAINE_OBLASTS[i + 1]}"))
            buttons.append(row)

        nav_row = []
        if page > 0:
            nav_row.append(InlineKeyboardButton("⬅️ Назад", callback_data=f"alerts_manual_page_{page - 1}"))
        if end_idx < total:
            nav_row.append(InlineKeyboardButton("Вперед ➡️", callback_data=f"alerts_manual_page_{page + 1}"))
        if nav_row:
            buttons.append(nav_row)

        buttons.append([
            InlineKeyboardButton("🏙️ Вписати місто", callback_data="prompt_city"),
            InlineKeyboardButton("📍 Надіслати GPS", callback_data="prompt_gps"),
        ])
        buttons.append([
            InlineKeyboardButton("🏠 В меню", callback_data="open_alerts"),
            InlineKeyboardButton("❌ Закрити", callback_data="close_menu"),
        ])
        await _safe_edit_text(
            query,
            "🗺️ <b>Оберіть вашу область зі списку</b> (або одразу напишіть назву міста у чат):",
            reply_markup=InlineKeyboardMarkup(buttons),
            parse_mode="HTML",
        )
        return

    elif choice == "confirm_pending_loc":
        await _safe_answer(query)
        pending_geo = context.user_data.get("pending_geo")
        await set_awaiting_location(user_id, chat_id, False)
        if pending_geo and pending_geo.get("is_ukraine", True):
            if msg:
                try:
                    await msg.delete()
                except Exception:
                    pass
            await save_and_confirm_location(update, context, user_id, chat_id, pending_geo)
            context.user_data.pop("pending_geo", None)
        else:
            context.user_data.pop("pending_geo", None)
            await context.bot.send_message(
                chat_id=chat_id,
                text="⚠️ Термін дії запиту минув. Будь ласка, введіть назву міста ще раз через /alerts.",
                reply_markup=get_main_reply_keyboard(),
            )
        return

    elif choice == "cancel_pending_loc":
        await _safe_answer(query)
        context.user_data.pop("pending_geo", None)
        await set_awaiting_location(user_id, chat_id, True)
        if msg:
            try:
                await msg.delete()
            except Exception:
                pass
        await context.bot.send_message(
            chat_id=chat_id,
            text="🏙️ Напишіть іншу назву міста/села у чат або натисніть <b>«📍 Надіслати мою геопозицію»</b> внизу екрана:",
            reply_markup=get_main_reply_keyboard(),
            parse_mode="HTML",
        )
        return

    elif choice.startswith("set_oblast:"):
        oblast_name = choice.split("set_oblast:", 1)[1].strip()
        if oblast_name not in UKRAINE_OBLASTS:
            await _safe_answer(query, "❌ Невідома область.", show_alert=True)
            return
        await _safe_answer(query)
        # Keep awaiting_location=True so monitoring loop does NOT overwrite the city prompt!
        await save_user_location(user_id, chat_id, oblast_name, "", "", None, None, enabled=True)
        await set_awaiting_location(user_id, chat_id, True)

        kb = InlineKeyboardMarkup([
            [
                InlineKeyboardButton("🏙️ Вписати місто / село", callback_data="prompt_city"),
                InlineKeyboardButton("📍 Надіслати GPS", callback_data="prompt_gps"),
            ],
            [InlineKeyboardButton("✅ Залишити тільки область (до статусу)", callback_data="close_menu")],
        ])
        await _safe_edit_text(
            query,
            (
                f"✅ <b>Область збережено:</b> {html.escape(oblast_name)}!\n\n"
                "📍 <b>Бажаєте також вказати ваше місто/село або геопозицію?</b>\n"
                "<i>(Це дозволить показувати точну відстань у км, курс та ETA шахедів/ракет)</i>\n\n"
                "• ✍️ <b>Просто напишіть у чат назву міста чи села</b> (наприклад: <code>Ірпінь</code>, <code>Бровари</code>)\n"
                "• 📍 <b>Або натисніть «📍 Надіслати мою геопозицію»</b> внизу екрана\n"
                "• ⏭️ Або натисніть <b>«✅ Залишити тільки область»</b>:"
            ),
            reply_markup=kb,
            parse_mode="HTML",
        )
        return

    # Always acknowledge unknown callbacks so Telegram spinner never hangs
    await _safe_answer(query)


from handlers.alerts.text_input import handle_unknown

__all__ = [
    "handle_callback_query",
    "handle_unknown",
]
