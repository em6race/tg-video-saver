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

def is_media_plugin_enabled() -> bool:
    """Перевіряє, чи увімкнено плагін завантаження медіа (TikTok/YouTube/Spotify) у .env."""
    return os.getenv("ENABLE_MEDIA_PLUGIN", "true").strip().lower() in ("1", "true", "yes", "on")

def is_alerts_plugin_enabled() -> bool:
    """Перевіряє, чи увімкнено плагін моніторингу повітряних тривог у .env."""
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
    """Перевіряє, чи має користувач доступ до бота (приватний режим)."""
    if not update.effective_user:
        return False
    user_id = update.effective_user.id
    if await is_user_allowed(user_id, ADMIN_ID):
        return True

    if update.effective_message:
        await update.effective_message.reply_text(
            "⛔ **Цей бот є приватним.**\n\n"
            "Використовувати його можуть лише адміністратор та користувачі за персональним посиланням-запрошенням.\n\n"
            "Зверніться до власника бота, щоб отримати доступ! 🎟️",
            parse_mode="Markdown"
        )
    return False

async def delete_user_command_message(update: Update) -> None:
    """Видаляє вхідне повідомлення-команду від користувача, щоб чат залишався чистим."""
    if update and update.message:
        try:
            await update.message.delete()
        except Exception as e:
            logger.debug(f"Could not delete user command message: {e}")

async def myid_command(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    user = update.effective_user
    await update.message.reply_text(f"Ваш Telegram ID: `{user.id}`", parse_mode="Markdown")

async def help_command(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    if not await check_access(update, context):
        return

    await delete_user_command_message(update)
    media_section = ""
    if is_media_plugin_enabled():
        media_section = (
            "━━━━━━━━━━━━━━━━━━━━\n"
            "📥 **Як завантажувати відео та музику**\n"
            "Просто надішліть боту посилання на потрібне медіа:\n"
            "• **TikTok**: скачує відео без водяного знаку + окремо MP3 аудіо або фото-альбом.\n"
            "• **YouTube**: запропонує кнопки (🎬 Відео / 🎵 MP3 аудіо / 🎬+🎵 Обидва).\n"
            "• **Instagram / Twitter (X)**: завантажує Reels та відеопости.\n"
            "• **Spotify, SoundCloud, YT Music**: знаходить і відправляє MP3 з обкладинкою.\n\n"
        )

    alerts_section = ""
    if is_alerts_plugin_enabled():
        alerts_section = (
            "━━━━━━━━━━━━━━━━━━━━\n"
            "🚨 **Як налаштувати повітряні тривоги**\n"
            "1. Напишіть команду `/alerts` (або одразу `/alerts НазваМіста`, наприклад `/alerts Ірпінь`).\n"
            "2. Ви можете обрати область зі списку, вписати назву свого міста/села або натиснути кнопку **«📍 Надіслати мою геопозицію»** внизу екрана.\n"
            "3. Бот автоматично визначить координати, район та увімкне сповіщення!\n\n"
            "**Що означають сповіщення:**\n"
            "• 🔴 **Червоний рівень** — повітряна тривога! Загроза ракет, балістики, шахедів або КАБ (негайно в укриття!).\n"
            "• 🟡 **Жовтий рівень** — підвищена небезпека (проліт дронів на підльоті, загроза артобстрілу).\n"
            "• 🛸 **Цілі поруч** — якщо ви вказали місто або геопозицію, бот вказує курс та точну відстань у км до вас.\n"
            "• 🟢 **Відбій** — приходить тихо (без звуку), щоб не турбувати вночі.\n"
            "• 🧹 **Одне оновлюване повідомлення** — бот тримає чат чистим, автоматично редагуючи поточне повідомлення при зміні цілей/рівня небезпеки або відбої.\n\n"
            "━━━━━━━━━━━━━━━━━━━━\n"
            "🗺 **Карта тривог та швидкі команди**\n"
            "• `/status` (або `/check`) — перевірити актуальну ситуацію у вашому районі.\n"
            "• `/history` — історія останніх тривог та статистика за 7 днів.\n"
            "• `/map` — актуальна графічна HD-карта України з тривогами та цілями в небі.\n"
            "• `/alerts [місто]` — налаштувати локацію або переглянути меню.\n"
            "• `/alerts_on` / `/alerts_off` — увімкнути або вимкнути сповіщення.\n\n"
        )

    admin_section = (
        "━━━━━━━━━━━━━━━━━━━━\n"
        "🎟 **Адміністрування та доступ**\n"
        "• `/invite` — конструктор запрошень (на 1..N людей та різний час, для адміна).\n"
        "• `/invites` — список активних запрошень та їх анулювання (для адміна).\n"
        "• `/users` — список дозволених користувачів (для адміна).\n"
        "• `/restart` — оновити з GitHub та перезапустити (для адміна).\n"
        "• `/help` — переглянути цю інструкцію."
    )

    help_text = (
        "📖 **Повна інструкція з користування ботом**\n\n"
        f"{media_section}"
        f"{alerts_section}"
        f"{admin_section}"
    )
    await update.effective_message.reply_text(help_text, reply_markup=get_main_reply_keyboard(), parse_mode="Markdown")

_last_conflict_notify_time = 0.0

async def error_handler(update: object, context: ContextTypes.DEFAULT_TYPE) -> None:
    """Логує помилку та надсилає сповіщення адміну при виникненні винятку."""
    global _last_conflict_notify_time

    err = context.error
    if isinstance(err, Conflict):
        logger.warning(f"Telegram API Conflict detected: {err}")
        now = time.time()
        if ADMIN_ID and (now - _last_conflict_notify_time > 600):
            _last_conflict_notify_time = now
            try:
                await context.bot.send_message(
                    chat_id=int(ADMIN_ID),
                    text=(
                        "⚠️ **Виявлено конфлікт запуску (Telegram Conflict)!**\n\n"
                        "З тим самим `BOT_TOKEN` одночасно запущено **два екземпляри бота**.\n"
                        "*Зупиніть зайвий екземпляр, щоб уникнути дублювання запитів.*"
                    ),
                    parse_mode="Markdown",
                    disable_notification=True
                )
            except Exception:
                pass
        return

    if isinstance(err, (NetworkError, TimedOut)):
        logger.warning(f"Transient network error: {err}")
        return

    logger.error("Exception while handling an update:", exc_info=err)

    tb_list = traceback.format_exception(None, err, err.__traceback__)
    tb_string = "".join(tb_list)

    # Запис помилки у сховище logs/errors/ та автозапуск Auto-Heal
    err_record = None
    try:
        from error_tracker import record_error
        err_record = record_error(err, update=update, context=context)
    except Exception as record_exc:
        logger.warning(f"Could not record error to error_tracker: {record_exc}")

    if ADMIN_ID:
        err_meta = ""
        kb = None
        if err_record:
            err_id = err_record["id"]
            err_meta = (
                f"• <b>ID багу:</b> <code>#{err_id}</code>\n"
                f"• <b>Файл багу:</b> <code>logs/errors/{err_id}.json</code>\n"
            )
            if err_record.get("occurrences", 1) > 1:
                err_meta += f"• <b>Повторів:</b> <code>{err_record['occurrences']}</code>\n"
            err_meta += "\n"

            auto_heal_on = os.environ.get("AUTO_HEAL", "true").lower() in ("true", "1", "yes")
            if auto_heal_on:
                err_meta += "🩺 <i>Auto-Heal запущено у фоні... Зачекайте результату діагностики.</i>\n\n"
                kb = InlineKeyboardMarkup([[InlineKeyboardButton("❌ Закрити", callback_data="close_menu")]])
            else:
                kb = InlineKeyboardMarkup([
                    [InlineKeyboardButton("🩺 Виправити (Auto-Heal)", callback_data=f"heal_bug:{err_id}")],
                    [InlineKeyboardButton("❌ Закрити", callback_data="close_menu")],
                ])

        try:
            message = (
                "🚨 <b>Увага! У боті виникла необроблена помилка:</b>\n\n"
                f"{err_meta}"
                f"<pre><code class=\"language-python\">{html.escape(tb_string[-1500:])}</code></pre>"
            )
            await context.bot.send_message(
                chat_id=int(ADMIN_ID),
                text=message,
                reply_markup=kb,
                parse_mode="HTML",
            )
        except Exception:
            try:
                await context.bot.send_message(
                    chat_id=int(ADMIN_ID),
                    text=f"🚨 Увага! У боті виникла необроблена помилка:\n\n{tb_string[-3000:]}",
                )
            except Exception as e:
                logger.warning(f"Could not send error notification to admin: {e}")
