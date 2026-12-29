import html
import logging
from telegram import Update, InlineKeyboardMarkup, InlineKeyboardButton, WebAppInfo
from telegram.ext import ContextTypes

from database import is_user_allowed, redeem_invite
from keyboards import get_main_reply_keyboard
from handlers.common import (
    ADMIN_ID,
    is_media_plugin_enabled,
    is_alerts_plugin_enabled,
)
from handlers.admin import build_invite_card_html

logger = logging.getLogger(__name__)


async def start(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    """Обробляє команду /start: активація посилань-запрошень та онбординг (HTML-safe)."""
    msg = update.effective_message
    user = update.effective_user
    if not msg or not user:
        return
    user_id = user.id
    username = user.username or user.first_name or ""
    safe_first = html.escape(user.first_name or "Друже")

    welcome_buttons = []
    if is_alerts_plugin_enabled():
        try:
            from webapp.url_manager import get_webapp_url
            w_url = get_webapp_url()
            if w_url:
                welcome_buttons.append([InlineKeyboardButton("🚨 Відкрити Радар (App)", web_app=WebAppInfo(url=w_url))])
        except Exception:
            pass
        welcome_buttons.append([InlineKeyboardButton("⚙️ Налаштувати тривоги", callback_data="open_alerts")])
        welcome_buttons.append([InlineKeyboardButton("🗺️ Карта тривог України", callback_data="alerts_map_refresh")])
    welcome_buttons.append([InlineKeyboardButton("❓ Докладна інструкція", callback_data="open_help")])
    welcome_keyboard = InlineKeyboardMarkup(welcome_buttons)

    args = context.args or []
    if args and args[0].startswith("invite_"):
        invite_code = args[0].replace("invite_", "").strip()

        if await is_user_allowed(user_id, ADMIN_ID):
            await msg.reply_text(
                "✅ <b>Ви вже маєте повний доступ до цього бота!</b>\n\n"
                "💡 <i>Це посилання-запрошення залишилося активним для інших користувачів.</i>",
                reply_markup=welcome_keyboard,
                parse_mode="HTML",
            )
            return

        ok, status, invite_meta = await redeem_invite(invite_code, user_id, username)
        if ok:
            if invite_meta and invite_meta.get("chat_id") and invite_meta.get("msg_id"):
                c_id = int(invite_meta["chat_id"])
                m_id = int(invite_meta["msg_id"])
                if invite_meta.get("fully_used"):
                    try:
                        await context.bot.delete_message(chat_id=c_id, message_id=m_id)
                    except Exception as del_err:
                        logger.debug(f"Could not delete invite message after full redemption: {del_err}")
                else:
                    try:
                        bot_info = await context.bot.get_me()
                        inv_url = f"https://t.me/{bot_info.username}?start=invite_{invite_code}"
                        new_html, new_kb = build_invite_card_html(
                            invite_url=inv_url,
                            max_uses=invite_meta.get("max_uses", 1),
                            used_count=invite_meta.get("used_count", 1),
                            expires_iso=invite_meta.get("expires_at"),
                            code=invite_code,
                        )
                        await context.bot.edit_message_text(
                            chat_id=c_id,
                            message_id=m_id,
                            text=new_html,
                            reply_markup=new_kb,
                            parse_mode="HTML",
                            disable_web_page_preview=True,
                        )
                    except Exception as edit_err:
                        logger.debug(f"Could not update multi-use invite message: {edit_err}")

            media_line = (
                "🎥 <b>Завантаження медіа:</b> надсилайте посилання на TikTok, YouTube, Instagram, Spotify.\n"
                if is_media_plugin_enabled() else ""
            )
            alerts_line = (
                "🚨 <b>Повітряні тривоги:</b> сповіщення (🔴/🟡) з подвійним API (NEPTUN + UkraineAlarm).\n"
                "📡 <b>Інтерактивний Радар App:</b> траєкторія шахедів, конус курсу, ETA та мульти-локації.\n"
                if is_alerts_plugin_enabled() else ""
            )
            await msg.reply_text(
                "🎉 <b>Ласкаво просимо! Доступ активовано!</b>\n\n"
                "Ваше запрошення успішно активовано:\n\n"
                f"{media_line}{alerts_line}\n"
                "👇 <b>З чого почати? Оберіть дію нижче:</b>",
                reply_markup=welcome_keyboard,
                parse_mode="HTML",
            )
            return
        elif status == "expired":
            if invite_meta and invite_meta.get("chat_id") and invite_meta.get("msg_id"):
                try:
                    await context.bot.delete_message(
                        chat_id=int(invite_meta["chat_id"]),
                        message_id=int(invite_meta["msg_id"]),
                    )
                except Exception:
                    pass
            await msg.reply_text(
                "⏳ <b>Термін дії цього запрошення минув.</b>\n\n"
                "Попросіть власника бота надіслати вам нове посилання.",
                parse_mode="HTML",
            )
            return
        elif status == "already_used":
            await msg.reply_text(
                "❌ <b>Помилка запрошення:</b> усі місця за цим посиланням вже використані.",
                parse_mode="HTML",
            )
            return
        else:
            await msg.reply_text(
                "❌ <b>Помилка запрошення:</b> це посилання недійсне або було анульоване власником.",
                parse_mode="HTML",
            )
            return

    if await is_user_allowed(user_id, ADMIN_ID):
        features_desc = []
        if is_media_plugin_enabled():
            features_desc.append("завантаження музики та відео (TikTok, YouTube, Spotify)")
        if is_alerts_plugin_enabled():
            features_desc.append("оперативного моніторингу повітряних тривог 🚨")

        desc_str = " та ".join(features_desc) if features_desc else "ваших щоденних завдань"
        quick_start_lines = []
        if is_media_plugin_enabled():
            quick_start_lines.append("• Надішліть посилання на відео чи трек для завантаження 🎬🎵")
        if is_alerts_plugin_enabled():
            quick_start_lines.append("• Відкрийте <b>«🚨 Радар»</b> кнопкою меню або командою /app")
            quick_start_lines.append("• Натисніть <b>«🚨 Налаштувати тривоги»</b> або надішліть геопозицію 📍")
        if not quick_start_lines:
            quick_start_lines.append("• Скористайтесь командою /help для перегляду можливостей бота.")

        await msg.reply_text(
            f"Привіт, {safe_first}! 👋\n\n"
            f"Я ваш персональний бот для {desc_str}.\n\n"
            "📌 <b>Швидкий старт:</b>\n" + "\n".join(quick_start_lines),
            reply_markup=get_main_reply_keyboard(),
            parse_mode="HTML",
        )
    else:
        await msg.reply_text(
            "⛔ <b>Цей бот є приватним.</b>\n\n"
            "Щоб отримати доступ, відкрийте персональне посилання-запрошення від адміністратора.",
            parse_mode="HTML",
        )
