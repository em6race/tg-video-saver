import os
import sys
import html
import time
import asyncio
import logging
import subprocess
import traceback
from telegram import Update, InlineKeyboardButton, InlineKeyboardMarkup
from telegram.ext import ContextTypes
from telegram.error import Conflict, NetworkError, TimedOut
from dotenv import load_dotenv

from database import is_user_allowed
from keyboards import get_main_reply_keyboard

load_dotenv()
ADMIN_ID = os.getenv("ADMIN_ID")
logger = logging.getLogger(__name__)


def _primary_admin_id() -> int | None:
    raw = ADMIN_ID or ""
    for part in raw.split(","):
        cleaned = part.strip()
        if cleaned.lstrip("-").isdigit():
            try:
                return int(cleaned)
            except ValueError:
                pass
    return None


def is_media_plugin_enabled() -> bool:
    return os.getenv("ENABLE_MEDIA_PLUGIN", "true").strip().lower() in ("1", "true", "yes", "on")


def is_alerts_plugin_enabled() -> bool:
    return os.getenv("ENABLE_ALERTS_PLUGIN", "true").strip().lower() in ("1", "true", "yes", "on")


async def upgrade_media_dependencies() -> None:
    """Upgrades yt-dlp and yt-dlp-ejs when the media plugin is enabled."""
    if not is_media_plugin_enabled():
        return
    try:
        await asyncio.to_thread(
            subprocess.run,
            [sys.executable, "-m", "pip", "install", "-q", "-U", "yt-dlp[default]", "yt-dlp-ejs"],
            capture_output=True,
            text=True,
            timeout=120,
        )
    except Exception as pip_err:
        logger.warning(f"Failed to upgrade yt-dlp packages: {pip_err}")


async def check_access(update: Update, context: ContextTypes.DEFAULT_TYPE) -> bool:
    if not update.effective_user:
        return False
    user_id = update.effective_user.id
    if await is_user_allowed(user_id, ADMIN_ID):
        return True

    if update.effective_message:
        try:
            await update.effective_message.reply_text(
                "⛔ <b>Цей бот є приватним.</b>\n\n"
                "Використовувати його можуть лише адміністратор та користувачі за персональним запрошенням. 🎟️",
                parse_mode="HTML",
            )
        except Exception:
            pass
    return False


async def delete_user_command_message(update: Update) -> None:
    msg = getattr(update, "effective_message", None)
    if msg:
        try:
            await msg.delete()
        except Exception as e:
            logger.debug(f"Could not delete user command message: {e}")


async def myid_command(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    msg = update.effective_message
    user = update.effective_user
    if msg and user:
        await msg.reply_text(f"Ваш Telegram ID: <code>{user.id}</code>", parse_mode="HTML")


async def help_command(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    if not await check_access(update, context):
        return

    await delete_user_command_message(update)
    msg = update.effective_message
    if not msg:
        return

    media_section = ""
    if is_media_plugin_enabled():
        media_section = (
            "━━━━━━━━━━━━━━━━━━━━\n"
            "📥 <b>Як завантажувати відео та музику</b>\n"
            "Просто надішліть боту посилання на потрібне медіа:\n"
            "• <b>TikTok</b>: відео без водяного знаку + MP3 або фото-альбом.\n"
            "• <b>YouTube</b>: кнопки вибору (🎬 Відео / 🎵 Аудіо / 🎬+🎵 Обидва).\n"
            "• <b>Instagram / Twitter (X)</b>: Reels та відеопости.\n"
            "• <b>Spotify, SoundCloud, YT Music</b>: MP3 з обкладинкою.\n\n"
        )

    alerts_section = ""
    if is_alerts_plugin_enabled():
        alerts_section = (
            "━━━━━━━━━━━━━━━━━━━━\n"
            "🚨 <b>Моніторинг тривог та Радар (App)</b>\n"
            "• /app — відкрити інтерактивний додаток у стилі NEPTUN (карта, траєкторії шахедів, ETA, стрічка каналів, до 5 локацій).\n"
            "• /alerts <code>[місто]</code> — налаштувати локацію через місто, GPS або область.\n"
            "• /status — перевірити актуальну ситуацію (NEPTUN + UkraineAlarm).\n"
            "• /map — графічна HD-карта з траєкторіями прямо в чаті.\n"
            "• /history — історія останніх тривог та статистика за 7 днів.\n"
            "• /alerts_on / /alerts_off — увімкнути або вимкнути сповіщення.\n\n"
        )

    help_text = (
        "📖 <b>Довідка користувача</b>\n\n"
        f"{media_section}"
        f"{alerts_section}"
        "• /myid — показати ваш Telegram ID.\n"
        "• /help — переглянути цю довідку."
    )
    await msg.reply_text(help_text, reply_markup=get_main_reply_keyboard(), parse_mode="HTML")


_last_conflict_notify_time = 0.0


async def error_handler(update: object, context: ContextTypes.DEFAULT_TYPE) -> None:
    global _last_conflict_notify_time

    err = context.error
    if isinstance(err, Conflict):
        logger.warning(f"Telegram API Conflict detected: {err}")
        now = time.time()
        admin_uid = _primary_admin_id()
        if admin_uid is not None and (now - _last_conflict_notify_time > 600):
            _last_conflict_notify_time = now
            try:
                await context.bot.send_message(
                    chat_id=admin_uid,
                    text=(
                        "⚠️ <b>Виявлено конфлікт запуску (Telegram Conflict)!</b>\n\n"
                        "З тим самим <code>BOT_TOKEN</code> одночасно запущено <b>два екземпляри бота</b>."
                    ),
                    parse_mode="HTML",
                    disable_notification=True,
                )
            except Exception:
                pass
        return

    if isinstance(err, (NetworkError, TimedOut)):
        logger.warning(f"Transient network error: {err}")
        return

    logger.error("Exception while handling an update:", exc_info=err)
    tb_string = "".join(traceback.format_exception(err))

    err_record = None
    try:
        from error_tracker import record_error
        err_record = record_error(err, update=update, context=context)
    except Exception as record_exc:
        logger.warning(f"Could not record error to error_tracker: {record_exc}")

    admin_uid = _primary_admin_id()
    if admin_uid is not None:
        err_meta = ""
        kb = InlineKeyboardMarkup([[InlineKeyboardButton("❌ Закрити", callback_data="close_admin_msg")]])
        if err_record:
            err_id = err_record["id"]
            err_meta = (
                f"• <b>ID багу:</b> <code>#{html.escape(err_id)}</code>\n"
                f"• <b>Файл багу:</b> <code>logs/errors/{html.escape(err_id)}.json</code>\n"
            )
            if err_record.get("occurrences", 1) > 1:
                err_meta += f"• <b>Повторів:</b> <code>{err_record['occurrences']}</code>\n"
            err_meta += "\n"

            if err_record.get("_auto_heal_spawned"):
                err_meta += "🩺 <i>Auto-Heal запущено у фоні...</i>\n\n"
            elif err_record.get("_deduplicated"):
                err_meta += "ℹ️ <i>Повтор інциденту (дедупліковано).</i>\n\n"
            else:
                kb = InlineKeyboardMarkup([
                    [InlineKeyboardButton("🩺 Запропонувати фікс (Auto-Heal)", callback_data=f"heal_bug:{err_id}")],
                    [InlineKeyboardButton("❌ Закрити", callback_data="close_admin_msg")],
                ])

        try:
            message = (
                "🚨 <b>Увага! У боті виникла необроблена помилка:</b>\n\n"
                f"{err_meta}"
                f'<pre><code class="language-python">{html.escape(tb_string[-1500:])}</code></pre>'
            )
            await context.bot.send_message(
                chat_id=admin_uid,
                text=message,
                reply_markup=kb,
                parse_mode="HTML",
            )
        except Exception:
            try:
                await context.bot.send_message(
                    chat_id=admin_uid,
                    text=f"🚨 Увага! У боті виникла необроблена помилка:\n\n{tb_string[-3000:]}",
                )
            except Exception as e:
                logger.warning(f"Could not send error notification to admin: {e}")
