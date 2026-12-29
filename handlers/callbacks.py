import os
import re
import sys
import html
import logging
import asyncio
import subprocess
from telegram import Update
from telegram.ext import ContextTypes

from database import (
    is_admin,
    revoke_invite,
    clear_unused_invites,
    remove_allowed_user,
)
from handlers.common import ADMIN_ID, help_command
from handlers.admin import (
    get_invite_builder_keyboard,
    send_created_invite_message,
    build_invites_list_view,
    build_users_list_view,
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
        low = str(err).lower()
        if "message is not modified" in low:
            return True
        if any(m in low for m in ("message to edit not found", "message can't be edited", "message_id_invalid")):
            return False
        logger.warning(f"edit_message_text failed: {err}")
        return False


async def handle_callback_query(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    query = update.callback_query
    if not query or not query.data:
        return
    choice = query.data
    msg = query.message
    chat_id = getattr(msg, "chat_id", None) or update.effective_user.id
    user_id = query.from_user.id

    if choice in ("close_admin_msg", "close_menu"):
        await _safe_answer(query)
        if msg:
            try:
                await msg.delete()
            except Exception:
                pass
        return

    # --- AUTO-HEAL (ADMIN ONLY) ---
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
        await _safe_answer(query, "🗑️ Користувача видалено зі списку доступу!")
        text, kb = await build_users_list_view()
        await _safe_edit_text(query, text, reply_markup=kb, parse_mode="HTML")
        return

    if choice == "open_help":
        await _safe_answer(query)
        await help_command(update, context)
        return

    # --- YOUTUBE FORMAT BUTTONS ---
    if choice in ("yt_video", "yt_audio", "yt_both"):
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

    await _safe_answer(query)
