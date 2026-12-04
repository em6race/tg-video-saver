import os
import re
import sys
import time
import logging
import asyncio
import subprocess
from telegram import Update, InlineKeyboardButton, InlineKeyboardMarkup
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
)
from neptun_alerts import (
    fetch_neptun_data,
    fetch_ukraine_alarm_data,
    evaluate_user_alert_state,
    format_alert_message,
    format_alerts_history_message,
    make_threat_signature,
    generate_alerts_map_image,
    UKRAINE_OBLASTS,
)
from keyboards import (
    get_alert_inline_keyboard,
    build_alert_settings_view,
    get_main_reply_keyboard,
    ALERT_REFRESH_COOLDOWN,
)
from handlers.common import (
    check_access,
    help_command,
    is_media_plugin_enabled,
    ADMIN_ID,
)
from handlers.admin import (
    get_invite_builder_keyboard,
    send_created_invite_message,
    build_invites_list_view,
)
from handlers.alerts.state import (
    _user_last_alert_state,
    _user_last_threat_signature,
    _user_last_manual_refresh,
)
from handlers.alerts.location import (
    save_and_confirm_location,
)
from handlers.alerts.commands import (
    alerts_command,
    handle_manual_alert_refresh,
)
from handlers.alerts.monitoring import (
    repost_alert_message_to_bottom,
    replace_active_alert_message,
    is_message_missing_error,
)

logger = logging.getLogger(__name__)


async def handle_callback_query(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    query = update.callback_query

    if not await check_access(update, context):
        await query.answer()
        return

    choice = query.data or ""

    # --- ОБРОБКА AUTO-HEAL (ДЛЯ АДМІНА) ---
    if choice.startswith("heal_bug:") or choice == "heal_all_bugs":
        user_id = query.from_user.id
        if not await is_admin(user_id, ADMIN_ID):
            await query.answer("У вас немає прав для цієї дії 🚫", show_alert=True)
            return

        from error_tracker import BASE_DIR
        auto_heal_script = os.path.join(BASE_DIR, "auto_heal.py")
        if not os.path.exists(auto_heal_script):
            await query.answer("❌ Скрипт auto_heal.py не знайдено!", show_alert=True)
            return

        if choice == "heal_all_bugs":
            await query.answer("🩺 Запускаю Auto-Heal для всіх багів...")
            subprocess.Popen(
                [sys.executable, auto_heal_script],
                cwd=BASE_DIR,
                stdout=subprocess.DEVNULL,
                stderr=subprocess.DEVNULL,
                start_new_session=True if os.name != "nt" else False,
            )
            try:
                await query.edit_message_text(
                    "🩺 <b>Auto-Heal запущено для всіх невирішених багів!</b>\n"
                    "<i>Результат діагностики та фіксу надійде окремим сповіщенням.</i>",
                    parse_mode="HTML",
                )
            except Exception:
                pass
        else:
            err_id = choice.split(":", 1)[1]
            await query.answer("🩺 Запускаю Auto-Heal...")
            subprocess.Popen(
                [sys.executable, auto_heal_script, "--id", err_id],
                cwd=BASE_DIR,
                stdout=subprocess.DEVNULL,
                stderr=subprocess.DEVNULL,
                start_new_session=True if os.name != "nt" else False,
            )
            try:
                await query.edit_message_text(
                    f"🩺 <b>Auto-Heal запущено для <code>#{err_id}</code>!</b>\n"
                    "<i>Результат діагностики та фіксу надійде окремим сповіщенням.</i>",
                    parse_mode="HTML",
                )
            except Exception:
                pass
        return

    # --- ОБРОБКА КОНСТРУКТОРА ТА СПИСКУ ІНВАЙТІВ (ДЛЯ АДМІНА) ---
    if choice.startswith("inv_"):
        user_id = query.from_user.id
        chat_id = query.message.chat_id
        if not await is_admin(user_id, ADMIN_ID):
            await query.answer("У вас немає прав для цієї дії 🚫", show_alert=True)
            return

        if choice.startswith("inv_cfg_u:"):
            parts = choice.split(":")
            sel_uses = int(parts[1])
            sel_dur = int(parts[2])
            await query.answer()
            text, kb = get_invite_builder_keyboard(selected_uses=sel_uses, selected_dur=sel_dur)
            await query.edit_message_text(text=text, reply_markup=kb, parse_mode="Markdown")
            return

        elif choice.startswith("inv_cfg_d:"):
            parts = choice.split(":")
            sel_uses = int(parts[1])
            sel_dur = int(parts[2])
            await query.answer()
            text, kb = get_invite_builder_keyboard(selected_uses=sel_uses, selected_dur=sel_dur)
            await query.edit_message_text(text=text, reply_markup=kb, parse_mode="Markdown")
            return

        elif choice.startswith("inv_create:"):
            parts = choice.split(":")
            sel_uses = int(parts[1])
            sel_dur = int(parts[2])
            await query.answer("🎟️ Створюю запрошення...")
            try:
                await query.message.delete()
            except Exception:
                pass
            await send_created_invite_message(context.bot, chat_id, user_id, max_uses=sel_uses, duration_minutes=sel_dur)
            return

        elif choice == "inv_open_builder":
            await query.answer()
            text, kb = get_invite_builder_keyboard(selected_uses=1, selected_dur=30)
            await query.edit_message_text(text=text, reply_markup=kb, parse_mode="Markdown")
            return

        elif choice == "inv_list":
            await query.answer()
            text, kb = await build_invites_list_view(context.bot)
            await query.edit_message_text(text=text, reply_markup=kb, parse_mode="Markdown", disable_web_page_preview=True)
            return

        elif choice.startswith("inv_revoke:"):
            code = choice.split(":", 1)[1]
            ok, _ = await revoke_invite(code)
            await query.answer("🗑️ Посилання-запрошення анульовано!", show_alert=False)
            try:
                await query.message.delete()
            except Exception:
                pass
            return

        elif choice.startswith("inv_revoke_list:"):
            code = choice.split(":", 1)[1]
            ok, msg_pair = await revoke_invite(code)
            if msg_pair:
                c_id, m_id = msg_pair
                try:
                    await context.bot.delete_message(chat_id=c_id, message_id=m_id)
                except Exception:
                    pass
            await query.answer("🗑️ Запрошення анульовано!", show_alert=False)
            text, kb = await build_invites_list_view(context.bot)
            await query.edit_message_text(text=text, reply_markup=kb, parse_mode="Markdown", disable_web_page_preview=True)
            return

        elif choice == "inv_clear_all":
            deleted, msgs_to_delete = await clear_unused_invites()
            for c_id, m_id in msgs_to_delete:
                try:
                    await context.bot.delete_message(chat_id=c_id, message_id=m_id)
                except Exception:
                    pass
            await query.answer(f"🗑️ Анульовано запрошень: {deleted}", show_alert=True)
            text, kb = await build_invites_list_view(context.bot)
            try:
                await query.edit_message_text(text=text, reply_markup=kb, parse_mode="Markdown", disable_web_page_preview=True)
            except Exception:
                pass
            return

    if choice.startswith("usr_remove:"):
        user_id = query.from_user.id
        if not await is_admin(user_id, ADMIN_ID):
            await query.answer("У вас немає прав для цієї дії 🚫", show_alert=True)
            return
        target_uid = int(choice.split(":", 1)[1])
        from database import remove_allowed_user
        from handlers.admin import build_users_list_view
        await remove_allowed_user(target_uid)
        _user_last_alert_state.pop(target_uid, None)
        await query.answer("🗑️ Користувача видалено зі списку доступу!", show_alert=False)
        text, kb = await build_users_list_view()
        await query.edit_message_text(text=text, reply_markup=kb, parse_mode="HTML")
        return

    # --- ОБРОБКА ТРИВОГ ТА ЛОКАЦІЇ ---
    if choice == "open_alerts":
        await query.answer()
        user_id = query.from_user.id
        chat_id = query.message.chat_id
        await set_awaiting_location(user_id, chat_id, True)
        try:
            if query.message:
                await query.message.delete()
        except Exception:
            pass
        await alerts_command(update, context)
        return

    elif choice == "close_menu":
        await query.answer()
        user_id = query.from_user.id
        chat_id = query.message.chat_id
        await set_awaiting_location(user_id, chat_id, False)
        context.user_data.pop("pending_geo", None)
        try:
            await query.message.delete()
        except Exception:
            pass

        sub = await get_user_subscription(user_id)
        if sub and sub.get("oblast"):
            try:
                alerts_data, threats_data = await fetch_neptun_data()
                ua_data = await fetch_ukraine_alarm_data()
                current_state = evaluate_user_alert_state(sub, alerts_data, threats_data, ua_data)
                _user_last_alert_state[user_id] = current_state["level"]
                _user_last_threat_signature[user_id] = make_threat_signature(current_state)

                await repost_alert_message_to_bottom(
                    bot=context.bot,
                    chat_id=chat_id,
                    user_id=user_id,
                    sub=sub,
                    current_state=current_state,
                    is_manual_check=True
                )
            except Exception as e:
                logger.warning(f"Failed to repost status card on close_menu: {e}")
        else:
            close_msg = await context.bot.send_message(
                chat_id=chat_id,
                text="Меню закрито 👍",
                reply_markup=get_main_reply_keyboard()
            )

            async def _auto_delete_notice(msg):
                await asyncio.sleep(2)
                try:
                    await msg.delete()
                except Exception:
                    pass

            asyncio.create_task(_auto_delete_notice(close_msg))
        return

    elif choice == "close_map":
        await query.answer()
        user_id = query.from_user.id
        chat_id = query.message.chat_id
        try:
            await query.message.delete()
        except Exception:
            pass

        sub = await get_user_subscription(user_id)
        if sub and sub.get("oblast"):
            try:
                alerts_data, threats_data = await fetch_neptun_data()
                ua_data = await fetch_ukraine_alarm_data()
                current_state = evaluate_user_alert_state(sub, alerts_data, threats_data, ua_data)
                _user_last_alert_state[user_id] = current_state["level"]
                _user_last_threat_signature[user_id] = make_threat_signature(current_state)

                await repost_alert_message_to_bottom(
                    bot=context.bot,
                    chat_id=chat_id,
                    user_id=user_id,
                    sub=sub,
                    current_state=current_state,
                    is_manual_check=True
                )
            except Exception as e:
                logger.warning(f"Failed to repost status card on close_map: {e}")
        return

    elif choice == "prompt_city":
        await query.answer()
        user_id = query.from_user.id
        chat_id = query.message.chat_id
        await set_awaiting_location(user_id, chat_id, True)
        await context.bot.send_message(
            chat_id=chat_id,
            text=(
                "🏙️ **Напишіть у цей чат назву вашого міста, селища або села в Україні**\n"
                "*(наприклад: `Київ`, `Ірпінь`, `Бровари`, `с. Софіївська Борщагівка`)*\n\n"
                "📍 Або натисніть кнопку **«📍 Надіслати мою геопозицію»** внизу екрана:"
            ),
            reply_markup=get_main_reply_keyboard(),
            parse_mode="Markdown"
        )
        return

    elif choice == "prompt_gps":
        await query.answer()
        user_id = query.from_user.id
        chat_id = query.message.chat_id
        await set_awaiting_location(user_id, chat_id, True)
        await context.bot.send_message(
            chat_id=chat_id,
            text="📍 **Натисніть кнопку «📍 Надіслати мою геопозицію» внизу екрана** (або просто напишіть назву вашого міста у чат):",
            reply_markup=get_main_reply_keyboard(),
            parse_mode="Markdown"
        )
        return

    elif choice == "open_help":
        await query.answer()
        await help_command(update, context)
        return

    elif choice == "alerts_settings_menu":
        await query.answer()
        user_id = query.from_user.id
        sub = await get_user_subscription(user_id)
        text, kb = build_alert_settings_view(sub)
        try:
            await query.edit_message_text(text=text, reply_markup=kb, parse_mode="HTML")
        except Exception as e:
            logger.debug(f"Could not open alert settings menu: {e}")
        return

    elif choice == "back_to_status":
        await query.answer()
        user_id = query.from_user.id
        sub = await get_user_subscription(user_id)
        if sub and sub.get("oblast"):
            current_state = None
            try:
                alerts_data, threats_data = await fetch_neptun_data()
                ua_data = await fetch_ukraine_alarm_data()
                current_state = evaluate_user_alert_state(sub, alerts_data, threats_data, ua_data)
                _user_last_alert_state[user_id] = current_state["level"]
                _user_last_threat_signature[user_id] = make_threat_signature(current_state)

                sound_enabled = sub.get("sound_enabled", True)
                putin_enabled = sub.get("putin_check_enabled", True)
                msg_text = format_alert_message(sub, current_state, is_manual_check=True)
                alert_kb = get_alert_inline_keyboard(sound_enabled, putin_enabled)
                await query.edit_message_text(
                    text=msg_text,
                    reply_markup=alert_kb,
                    parse_mode="HTML",
                    disable_web_page_preview=True
                )
            except Exception as e:
                if "message is not modified" in str(e).lower():
                    pass
                elif current_state and is_message_missing_error(e):
                    logger.debug(f"In-place edit target missing on back_to_status ({e}), reposting...")
                    await repost_alert_message_to_bottom(
                        bot=context.bot,
                        chat_id=query.message.chat_id,
                        user_id=user_id,
                        sub=sub,
                        current_state=current_state,
                        is_manual_check=True,
                        extra_msg_id_to_delete=query.message.message_id
                    )
                else:
                    logger.warning(f"Transient error on back_to_status for {user_id}: {e}")
        return

    elif choice == "toggle_sound":
        user_id = query.from_user.id
        new_sound = await toggle_user_sound(user_id)
        status_text = "🔔 Сповіщення зі звуком УВІМКНЕНО!" if new_sound else "🔕 Сповіщення без звуку (тихий режим) УВІМКНЕНО!"
        await query.answer(status_text, show_alert=False)

        sub = await get_user_subscription(user_id)
        if sub:
            text, kb = build_alert_settings_view(sub)
            try:
                await query.edit_message_text(text=text, reply_markup=kb, parse_mode="HTML")
            except Exception as e:
                logger.debug(f"Could not update reply_markup on toggle_sound: {e}")
        return

    elif choice == "toggle_putin":
        user_id = query.from_user.id
        new_putin = await toggle_user_putin(user_id)
        status_text = "☠️ Статус путіна УВІМКНЕНО в картці!" if new_putin else "☠️ Статус путіна ВИМКНЕНО з картки!"
        await query.answer(status_text, show_alert=False)

        sub = await get_user_subscription(user_id)
        if sub:
            # Якщо клік було зроблено з окремої команди /putin
            if query.message and "Чи здох путін?" in (query.message.text or ""):
                toggle_btn = (
                    InlineKeyboardButton("☠️ Путін у картці: ВИМК", callback_data="toggle_putin")
                    if new_putin
                    else InlineKeyboardButton("☠️ Путін у картці: УВІМК", callback_data="toggle_putin")
                )
                try:
                    await query.edit_message_reply_markup(reply_markup=InlineKeyboardMarkup([[toggle_btn]]))
                except Exception:
                    pass
                return

            text, kb = build_alert_settings_view(sub)
            try:
                await query.edit_message_text(
                    text=text,
                    reply_markup=kb,
                    parse_mode="HTML"
                )
            except Exception as e:
                logger.debug(f"Could not update message on toggle_putin: {e}")
        return

    elif choice in ("alerts_check", "refresh_alert_status"):
        user_id = query.from_user.id
        await handle_manual_alert_refresh(query, user_id)
        return

    elif choice == "alerts_history":
        user_id = query.from_user.id
        await query.answer("Завантажую історію...")
        sub = await get_user_subscription(user_id)
        if not sub or not sub.get("oblast"):
            await query.answer("📍 Спочатку оберіть місто або область!", show_alert=True)
            return
        records = await get_user_alert_history(user_id, limit=5)
        stats = await get_user_alert_stats(user_id, days=7)
        msg_text = format_alerts_history_message(sub, records, stats)
        kb = InlineKeyboardMarkup([
            [
                InlineKeyboardButton("🔄 Оновити історію", callback_data="alerts_history"),
                InlineKeyboardButton("📊 Статус", callback_data="refresh_alert_status")
            ],
            [
                InlineKeyboardButton("⚙️ Меню", callback_data="alerts_settings_menu")
            ]
        ])
        try:
            await query.edit_message_text(
                text=msg_text,
                reply_markup=kb,
                parse_mode="HTML"
            )
        except Exception as edit_err:
            if "message is not modified" in str(edit_err).lower():
                pass
            elif is_message_missing_error(edit_err):
                logger.debug(f"In-place edit target missing for alerts_history ({edit_err}), falling back to repost...")
                try:
                    sent = await query.message.reply_text(
                        text=msg_text,
                        reply_markup=kb,
                        parse_mode="HTML"
                    )
                    await replace_active_alert_message(
                        bot=context.bot,
                        chat_id=query.message.chat_id,
                        user_id=user_id,
                        sub=sub,
                        new_msg_id=sent.message_id,
                        extra_msg_id_to_delete=query.message.message_id,
                    )
                except Exception as reply_err:
                    logger.error(f"Failed fallback reply for alerts_history: {reply_err}")
            else:
                logger.warning(f"Transient error editing alerts_history for {user_id}: {edit_err}")
        return

    elif choice == "alerts_map_refresh":
        user_id = query.from_user.id
        now = time.time()
        last_refresh = _user_last_manual_refresh.get(user_id, 0)
        time_since = now - last_refresh
        if time_since < ALERT_REFRESH_COOLDOWN:
            remaining = int(ALERT_REFRESH_COOLDOWN - time_since) + 1
            try:
                await query.answer(f"⏳ Зачекайте {remaining} сек перед оновленням карти!", show_alert=False)
            except Exception:
                pass
            return

        _user_last_manual_refresh[user_id] = now
        try:
            await query.answer("Оновлюю карту...")
        except Exception:
            pass

        sub = await get_user_subscription(user_id)
        map_path = None
        try:
            alerts_data, threats_data = await fetch_neptun_data(force=True)
            map_path, caption = await generate_alerts_map_image(alerts_data, threats_data, sub)

            inline_kb = InlineKeyboardMarkup([
                [InlineKeyboardButton("🔄 Оновити карту", callback_data="alerts_map_refresh")],
                [InlineKeyboardButton("🌐 Жива онлайн-карта (NEPTUN)", url="https://neptun.in.ua/")],
                [
                    InlineKeyboardButton("🏠 В меню", callback_data="open_alerts"),
                    InlineKeyboardButton("❌ Закрити карту", callback_data="close_map")
                ]
            ])

            old_msg = query.message
            sent_photo = None
            for attempt in range(2):
                try:
                    with open(map_path, "rb") as photo_file:
                        sent_photo = await old_msg.reply_photo(
                            photo=photo_file,
                            caption=caption,
                            reply_markup=inline_kb,
                            parse_mode="Markdown",
                            write_timeout=60.0,
                            read_timeout=60.0,
                        )
                    break
                except (TimedOut, NetworkError) as net_err:
                    if attempt == 0:
                        logger.warning(f"Map upload attempt 1 timed out/failed ({net_err}), retrying...")
                        await asyncio.sleep(1.5)
                    else:
                        raise

            if sent_photo:
                await replace_active_alert_message(
                    bot=context.bot,
                    chat_id=old_msg.chat_id,
                    user_id=user_id,
                    sub=sub,
                    new_msg_id=sent_photo.message_id,
                    extra_msg_id_to_delete=old_msg.message_id if old_msg else None,
                )
        except Exception as e:
            logger.error(f"Error refreshing map: {e}")
            try:
                err_msg = await query.message.reply_text(
                    f"❌ Не вдалося оновити карту: `{e}`",
                    parse_mode="Markdown"
                )
                async def _auto_del(msg):
                    await asyncio.sleep(6)
                    try:
                        await msg.delete()
                    except Exception:
                        pass
                asyncio.create_task(_auto_del(err_msg))
            except Exception:
                pass
        finally:
            if map_path and os.path.exists(map_path):
                try:
                    os.remove(map_path)
                except Exception:
                    pass
        return

    elif choice == "alerts_on":
        await query.answer()
        user_id = query.from_user.id
        chat_id = query.message.chat_id
        if await enable_user_alerts(user_id, chat_id):
            sub = await get_user_subscription(user_id)
            loc_parts = [p for p in [sub.get("locality"), sub.get("raion"), sub.get("oblast")] if p]
            loc_str = ", ".join(loc_parts) if loc_parts else sub.get("oblast", "")
            kb = InlineKeyboardMarkup([[InlineKeyboardButton("🏠 В меню", callback_data="open_alerts")]])
            await query.edit_message_text(f"🔔 **Сповіщення про повітряну тривогу успішно УВІМКНЕНО!**\n\n📍 Регіон: {loc_str}", reply_markup=kb, parse_mode="Markdown")
        else:
            kb = InlineKeyboardMarkup([[InlineKeyboardButton("🏠 В меню", callback_data="open_alerts")]])
            await query.edit_message_text("📍 Спочатку вкажіть вашу область (надішліть локацію або оберіть зі списку через команду /alerts).", reply_markup=kb)
        return

    elif choice == "alerts_off":
        await query.answer()
        user_id = query.from_user.id
        await disable_user_alerts(user_id)
        _user_last_alert_state.pop(user_id, None)
        kb = InlineKeyboardMarkup([[InlineKeyboardButton("🏠 В меню", callback_data="open_alerts")]])
        await query.edit_message_text("🔕 **Сповіщення про повітряну тривогу ВИМКНЕНО.**\n\nУвімкнути знову можна командою /alerts_on.", reply_markup=kb, parse_mode="Markdown")
        return

    elif choice.startswith("alerts_manual_page_"):
        await query.answer()
        page = int(choice.split("_")[-1])
        per_page = 8
        total = len(UKRAINE_OBLASTS)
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
            InlineKeyboardButton("📍 Надіслати GPS", callback_data="prompt_gps")
        ])
        buttons.append([
            InlineKeyboardButton("🏠 В меню", callback_data="open_alerts"),
            InlineKeyboardButton("❌ Закрити", callback_data="close_menu")
        ])

        await query.edit_message_text(
            "🗺️ **Оберіть вашу область зі списку** (або одразу напишіть назву міста у чат):",
            reply_markup=InlineKeyboardMarkup(buttons),
            parse_mode="Markdown"
        )
        return

    elif choice == "confirm_pending_loc":
        await query.answer()
        user_id = query.from_user.id
        chat_id = query.message.chat_id
        pending_geo = context.user_data.get("pending_geo")
        await set_awaiting_location(user_id, chat_id, False)
        if pending_geo:
            try:
                await query.message.delete()
            except Exception:
                pass
            await save_and_confirm_location(update, context, user_id, chat_id, pending_geo)
            context.user_data.pop("pending_geo", None)
        else:
            await context.bot.send_message(
                chat_id=chat_id,
                text="⚠️ Термін дії запиту минув. Будь ласка, введіть назву міста ще раз через /alerts.",
                reply_markup=get_main_reply_keyboard()
            )
        return

    elif choice == "cancel_pending_loc":
        await query.answer()
        user_id = query.from_user.id
        chat_id = query.message.chat_id
        context.user_data.pop("pending_geo", None)
        await set_awaiting_location(user_id, chat_id, True)
        try:
            await query.message.delete()
        except Exception:
            pass

        await context.bot.send_message(
            chat_id=chat_id,
            text="🏙️ Напишіть іншу назву міста/села у чат або натисніть кнопку **«📍 Надіслати мою геопозицію»** внизу екрана:",
            reply_markup=get_main_reply_keyboard(),
            parse_mode="Markdown"
        )
        return

    elif choice.startswith("set_oblast:"):
        await query.answer()
        oblast_name = choice.split("set_oblast:")[1]
        user_id = query.from_user.id
        chat_id = query.message.chat_id

        await save_user_location(user_id, chat_id, oblast_name, "", "", None, None)
        # Залишаємо режим очікування локації увімкненим, щоб користувач міг одразу вписати місто або дати GPS!
        await set_awaiting_location(user_id, chat_id, True)

        kb = InlineKeyboardMarkup([
            [
                InlineKeyboardButton("🏙️ Вписати місто / село", callback_data="prompt_city"),
                InlineKeyboardButton("📍 Надіслати GPS", callback_data="prompt_gps")
            ],
            [InlineKeyboardButton("✅ Залишити тільки область (до статусу)", callback_data="close_menu")]
        ])

        await query.edit_message_text(
            text=(
                f"✅ **Область збережено:** {oblast_name}!\n\n"
                "📍 **Бажаєте також вказати ваше місто/село або геопозицію?**\n"
                "*(Це дозволить боту показувати точну відстань у км та курс шахедів/ракет відносно вас)*\n\n"
                "• ✍️ **Просто напишіть у чат назву міста чи села** (наприклад: `Ірпінь`, `Бровари`)\n"
                "• 📍 **Або натисніть «📍 Надіслати мою геопозицію»** внизу екрана\n"
                "• ⏭️ Або натисніть **«✅ Залишити тільки область»**, якщо уточнення не потрібне:"
            ),
            reply_markup=kb,
            parse_mode="Markdown"
        )
        return

    # Якщо увімкнено медіа-плагін — обробляємо кнопки вибору формату YouTube
    if is_media_plugin_enabled() and choice in ("yt_video", "yt_audio", "yt_both"):
        from handlers.media import process_video, process_audio, send_typing_action
        await query.answer()
        if not query.message.reply_to_message or not query.message.reply_to_message.text:
            await query.edit_message_text(text="❌ Помилка: не вдалося знайти оригінальне посилання. Відправте його ще раз.")
            return

        raw_msg_text = query.message.reply_to_message.text.strip()
        url_match = re.search(r"https?://[^\s]+", raw_msg_text)
        url = url_match.group(0) if url_match else raw_msg_text
        await query.edit_message_text(text="⏳ Завантажую, зачекайте...")
        typing_task = asyncio.create_task(send_typing_action(query.message.chat_id, context))
        try:
            if choice == "yt_video":
                await process_video(query.message.reply_to_message, context, url)
            elif choice == "yt_audio":
                await process_audio(query.message.reply_to_message, context, url)
            elif choice == "yt_both":
                await process_video(query.message.reply_to_message, context, url)
                await process_audio(query.message.reply_to_message, context, url)
        finally:
            typing_task.cancel()
            try:
                await query.message.delete()
            except Exception:
                pass
        return


from handlers.alerts.text_input import handle_unknown

__all__ = [
    "handle_callback_query",
    "handle_unknown",
]
