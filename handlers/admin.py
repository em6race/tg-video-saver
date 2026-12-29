import os
import sys
import re
import html
import logging
import asyncio
import subprocess
from datetime import datetime, timezone, timedelta

try:
    from zoneinfo import ZoneInfo
    KYIV_TZ = ZoneInfo("Europe/Kyiv")
except Exception:
    KYIV_TZ = timezone(timedelta(hours=2))

from telegram import Update, InlineKeyboardMarkup, InlineKeyboardButton
from telegram.ext import ContextTypes
from dotenv import load_dotenv

from database import (
    is_admin,
    is_user_allowed,
    create_single_use_invite,
    set_invite_message_info,
    redeem_invite,
    get_active_invites,
    revoke_invite,
    clear_unused_invites,
    get_allowed_users_list,
)
from handlers.common import (
    delete_user_command_message,
    is_media_plugin_enabled,
    is_alerts_plugin_enabled,
    upgrade_media_dependencies,
)
from keyboards import get_main_reply_keyboard

load_dotenv()
ADMIN_ID = os.getenv("ADMIN_ID")
logger = logging.getLogger(__name__)

# Варіанти для інтерактивного конструктора інвайтів
INVITE_USES_OPTIONS = [
    (1, "1 👤"),
    (2, "2 👥"),
    (3, "3 👥"),
    (5, "5 👥"),
    (10, "10 👥"),
    (0, "♾️ Безліміт"),
]

INVITE_DURATION_OPTIONS = [
    (30, "30 хв"),
    (60, "1 год"),
    (360, "6 год"),
    (1440, "24 год"),
    (10080, "7 днів"),
    (0, "♾️ Безстроково"),
]

def _format_expiry_kyiv(expires_iso: str | None) -> str:
    if not expires_iso:
        return "♾️ Безстроково"
    try:
        exp_dt = datetime.fromisoformat(expires_iso.strip().replace("Z", "+00:00"))
        if exp_dt.tzinfo is None:
            exp_dt = exp_dt.replace(tzinfo=timezone.utc)
        exp_dt = exp_dt.astimezone(KYIV_TZ)
        now_dt = datetime.now(KYIV_TZ)
        if exp_dt.date() == now_dt.date():
            return f"до {exp_dt.strftime('%H:%M')}"
        return f"до {exp_dt.strftime('%d.%m %H:%M')}"
    except Exception:
        return "обмежений час"

def _format_uses_label(used_count: int, max_uses: int) -> str:
    if max_uses <= 0:
        return f"{used_count} / ♾️"
    return f"{used_count} з {max_uses}"

def build_invite_card_html(invite_url: str, max_uses: int, used_count: int, expires_iso: str | None, code: str) -> tuple[str, InlineKeyboardMarkup]:
    exp_str = _format_expiry_kyiv(expires_iso)
    uses_desc = "безлімітна кількість людей (♾️)" if max_uses <= 0 else f"<b>{max_uses}</b> люд. (активовано: <b>{used_count}/{max_uses}</b>)"
    time_desc = "<b>безстроково (♾️)</b>" if not expires_iso else f"<b>{exp_str}</b>"

    text = (
        "🎟️ <b>Персональне посилання-запрошення:</b>\n\n"
        f"👉 <a href=\"{invite_url}\">{invite_url}</a>\n\n"
        f"👥 Ліміт місць: {uses_desc}\n"
        f"⏳ Термін дії: {time_desc}\n\n"
        "💡 <i>Перешліть це повідомлення другу або натисніть «Поділитися». Повідомлення автоматично видалиться з вашого чату, коли всі місця будуть використані!</i>"
    )
    kb = InlineKeyboardMarkup([
        [InlineKeyboardButton("🚀 Відкрити та активувати бота", url=invite_url)],
        [InlineKeyboardButton("📤 Поділитися запрошенням", url=f"https://t.me/share/url?url={invite_url}")],
        [InlineKeyboardButton("❌ Анулювати це посилання", callback_data=f"inv_revoke:{code}")]
    ])
    return text, kb

def get_invite_builder_keyboard(selected_uses: int = 1, selected_dur: int = 30) -> tuple[str, InlineKeyboardMarkup]:
    uses_label = "♾️ Безліміт" if selected_uses <= 0 else f"{selected_uses} люд."
    dur_map = dict(INVITE_DURATION_OPTIONS)
    dur_label = dur_map.get(selected_dur, f"{selected_dur} хв")

    text = (
        "🎟️ <b>Конструктор посилань-запрошень</b>\n\n"
        f"• 👥 <b>Кількість людей (активацій):</b> <code>{html.escape(uses_label)}</code>\n"
        f"• ⏳ <b>Термін дії посилання:</b> <code>{html.escape(dur_label)}</code>\n\n"
        "Оберіть параметри кнопками нижче та натисніть <b>«✨ Створити запрошення»</b>\n"
        "<i>(або пишіть швидко: <code>/invite 3 2h</code>, <code>/invite 1 30m</code>, <code>/invite 5 7d</code>, <code>/invite 2 inf</code>)</i>:"
    )

    uses_row_1 = []
    uses_row_2 = []
    for i, (u_val, u_text) in enumerate(INVITE_USES_OPTIONS):
        prefix = "✅ " if u_val == selected_uses else ""
        btn = InlineKeyboardButton(f"{prefix}{u_text}", callback_data=f"inv_cfg_u:{u_val}:{selected_dur}")
        if i < 3:
            uses_row_1.append(btn)
        else:
            uses_row_2.append(btn)

    dur_row_1 = []
    dur_row_2 = []
    for i, (d_val, d_text) in enumerate(INVITE_DURATION_OPTIONS):
        prefix = "✅ " if d_val == selected_dur else ""
        btn = InlineKeyboardButton(f"{prefix}{d_text}", callback_data=f"inv_cfg_d:{selected_uses}:{d_val}")
        if i < 3:
            dur_row_1.append(btn)
        else:
            dur_row_2.append(btn)

    kb = InlineKeyboardMarkup([
        uses_row_1,
        uses_row_2,
        dur_row_1,
        dur_row_2,
        [InlineKeyboardButton("✨ Створити запрошення", callback_data=f"inv_create:{selected_uses}:{selected_dur}")],
        [InlineKeyboardButton("📋 Список активних", callback_data="inv_list"),
         InlineKeyboardButton("🗑️ Очистити всі", callback_data="inv_clear_all")],
        [InlineKeyboardButton("❌ Закрити", callback_data="close_admin_msg")]
    ])
    return text, kb

def _parse_duration_arg(arg: str) -> int | None:
    """Парсить рядок часу типу '30m', '2h', '2год', '7днів', '0' у хвилини (0 = безстроково)."""
    s = arg.strip().lower()
    if s in ("0", "inf", "infinite", "forever", "безліміт", "безстроково", "unlim"):
        return 0
    m = re.match(r"^(\d+)\s*([a-zа-яіїєґ]*)$", s)
    if not m:
        return None
    val = int(m.group(1))
    unit = m.group(2)
    if unit in ("", "m", "min", "хв"):
        return min(val, 525600)
    if unit in ("h", "hr", "год", "г"):
        return min(val * 60, 525600)
    if unit in ("d", "day", "д", "дн", "дні", "днів"):
        return min(val * 1440, 525600)
    return min(val, 525600)


async def send_created_invite_message(bot, chat_id: int, user_id: int, max_uses: int = 1, duration_minutes: int = 30) -> None:
    dur_arg = None if duration_minutes <= 0 else duration_minutes
    code, expires_iso = await create_single_use_invite(int(user_id), duration_minutes=dur_arg, max_uses=max_uses)
    bot_info = await bot.get_me()
    invite_url = f"https://t.me/{bot_info.username}?start=invite_{code}"

    text_html, share_kb = build_invite_card_html(invite_url, max_uses, 0, expires_iso, code)
    sent_msg = await bot.send_message(
        chat_id=chat_id,
        text=text_html,
        reply_markup=share_kb,
        parse_mode="HTML",
        disable_web_page_preview=True
    )
    await set_invite_message_info(code, sent_msg.chat_id, sent_msg.message_id)

async def invite_command(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    user_id = update.effective_user.id
    chat_id = update.effective_chat.id
    if not await is_admin(user_id, ADMIN_ID):
        if update.effective_message:
            await update.effective_message.reply_text("У вас немає прав для цієї команди 🚫")
        return

    await delete_user_command_message(update)

    args = context.args
    if args and len(args) > 0:
        first_arg = args[0].lower().strip()
        if first_arg in ("clear", "clean", "reset", "очистити", "видалити"):
            deleted, msgs_to_delete = await clear_unused_invites()
            for c_id, m_id in msgs_to_delete:
                try:
                    await context.bot.delete_message(chat_id=c_id, message_id=m_id)
                except Exception:
                    pass
            await context.bot.send_message(
                chat_id=chat_id,
                text=f"🗑️ Анульовано та видалено <b>{deleted}</b> активних посилань-запрошень.",
                parse_mode="HTML"
            )
            return
        elif first_arg in ("list", "active", "список", "активні"):
            await invites_list_command(update, context)
            return

        # Швидке створення через аргументи: /invite [кількість_людей] [час]
        try:
            max_uses = 0 if first_arg in ("0", "inf", "unlim", "безліміт") else int(first_arg)
            if max_uses < 0:
                await context.bot.send_message(chat_id=chat_id, text="❌ Кількість використань не може бути від'ємною.")
                return
            duration_minutes = 30
            if len(args) >= 2:
                parsed_dur = _parse_duration_arg(args[1])
                if parsed_dur is not None:
                    duration_minutes = parsed_dur
            await send_created_invite_message(context.bot, chat_id, user_id, max_uses=max_uses, duration_minutes=duration_minutes)
            return
        except ValueError:
            pass

    # Якщо аргументів немає — відкриваємо зручний інтерактивний конструктор
    text, kb = get_invite_builder_keyboard(selected_uses=1, selected_dur=30)
    await context.bot.send_message(chat_id=chat_id, text=text, reply_markup=kb, parse_mode="HTML")

async def build_invites_list_view(bot) -> tuple[str, InlineKeyboardMarkup]:
    invites = await get_active_invites()
    bot_info = await bot.get_me()
    if not invites:
        text = (
            "📋 <b>Активні посилання-запрошення</b>\n\n"
            "Зараз немає жодного активного запрошення (усі використані або очищені)."
        )
        kb = InlineKeyboardMarkup([
            [InlineKeyboardButton("➕ Створити нове запрошення", callback_data="inv_open_builder")],
            [InlineKeyboardButton("❌ Закрити", callback_data="close_admin_msg")]
        ])
        return text, kb

    lines = [f"📋 <b>Активні посилання-запрошення ({len(invites)}):</b>\n"]
    buttons = []
    for idx, inv in enumerate(invites[:30], start=1):
        code = inv["code"]
        max_u = inv["max_uses"]
        used_c = inv["used_count"]
        exp_str = html.escape(_format_expiry_kyiv(inv["expires_at"]))
        uses_str = html.escape(_format_uses_label(used_c, max_u))
        inv_url = f"https://t.me/{bot_info.username}?start=invite_{code}"
        lines.append(f'{idx}. <a href="{inv_url}"><code>{html.escape(code)}</code></a> — 👥 <b>{uses_str}</b> | ⏳ {exp_str}')
        buttons.append([
            InlineKeyboardButton(f"❌ Анулювати #{code[:6]} ({uses_str})", callback_data=f"inv_revoke_list:{code}")
        ])
    if len(invites) > 30:
        lines.append(f"\n<i>…показано перші 30 із {len(invites)} запрошень</i>")

    buttons.append([InlineKeyboardButton("🗑️ Анулювати ВСІ невикористані", callback_data="inv_clear_all")])
    buttons.append([
        InlineKeyboardButton("➕ Створити нове", callback_data="inv_open_builder"),
        InlineKeyboardButton("❌ Закрити", callback_data="close_admin_msg")
    ])
    return "\n".join(lines), InlineKeyboardMarkup(buttons)

async def invites_list_command(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    user_id = update.effective_user.id
    chat_id = update.effective_chat.id
    if not await is_admin(user_id, ADMIN_ID):
        if update.effective_message:
            await update.effective_message.reply_text("У вас немає прав для цієї команди 🚫")
        return
    await delete_user_command_message(update)
    text, kb = await build_invites_list_view(context.bot)
    await context.bot.send_message(chat_id=chat_id, text=text, reply_markup=kb, parse_mode="HTML", disable_web_page_preview=True)

async def clear_invites_command(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    user_id = update.effective_user.id
    chat_id = update.effective_chat.id
    if not await is_admin(user_id, ADMIN_ID):
        if update.effective_message:
            await update.effective_message.reply_text("У вас немає прав для цієї команди 🚫")
        return
    await delete_user_command_message(update)
    deleted, msgs_to_delete = await clear_unused_invites()
    for c_id, m_id in msgs_to_delete:
        try:
            await context.bot.delete_message(chat_id=c_id, message_id=m_id)
        except Exception:
            pass
    await context.bot.send_message(
        chat_id=chat_id,
        text=f"🗑️ Анульовано та видалено <b>{deleted}</b> активних запрошень (усі старі посилання тепер недійсні).",
        parse_mode="HTML"
    )

async def build_users_list_view() -> tuple[str, InlineKeyboardMarkup]:
    users = await get_allowed_users_list()
    if not users:
        text = "👥 <b>Авторизовані користувачі бота:</b>\n\nСписок користувачів порожній (окрім власника)."
        kb = InlineKeyboardMarkup([
            [InlineKeyboardButton("➕ Створити запрошення", callback_data="inv_open_builder")],
            [InlineKeyboardButton("❌ Закрити", callback_data="close_admin_msg")]
        ])
        return text, kb

    alerts_on = is_alerts_plugin_enabled()
    lines = [f"👥 <b>Авторизовані користувачі бота ({len(users)}):</b>\n"]
    buttons = []
    for idx, row in enumerate(users[:40], start=1):
        u_id = row[0]
        uname = row[1] or ""
        joined = (row[2] or "")[:10]
        oblast = row[3] or ""
        locality = row[4] or ""
        enabled = bool(row[5]) if row[5] is not None else False

        safe_uname = html.escape(uname)
        if safe_uname:
            u_display = f"@{safe_uname}" if not safe_uname.startswith("@") else safe_uname
        else:
            u_display = f"ID: <code>{u_id}</code>"

        if alerts_on:
            loc_parts = [p for p in [locality, oblast] if p]
            loc_str = html.escape(", ".join(loc_parts)) if loc_parts else "локацію не обрано"
            bell = "🟢" if enabled and oblast else "⚪"
            lines.append(f"{idx}. <b>{u_display}</b> (<code>{u_id}</code>)\n   └ {bell} 📍 {loc_str} | 📅 {joined}")
        else:
            lines.append(f"{idx}. <b>{u_display}</b> (<code>{u_id}</code>) | 📅 {joined}")
        btn_label = f"@{uname}" if uname else f"ID {u_id}"
        buttons.append([
            InlineKeyboardButton(f"❌ Забрати доступ у {btn_label[:20]}", callback_data=f"usr_remove:{u_id}")
        ])
    if len(users) > 40:
        lines.append(f"\n<i>…показано перші 40 із {len(users)} користувачів</i>")

    buttons.append([
        InlineKeyboardButton("➕ Створити запрошення", callback_data="inv_open_builder"),
        InlineKeyboardButton("❌ Закрити", callback_data="close_admin_msg")
    ])
    return "\n".join(lines), InlineKeyboardMarkup(buttons)

async def users_command(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    user_id = update.effective_user.id
    chat_id = update.effective_chat.id
    if not await is_admin(user_id, ADMIN_ID):
        if update.effective_message:
            await update.effective_message.reply_text("У вас немає прав для цієї команди 🚫")
        return

    await delete_user_command_message(update)
    text, kb = await build_users_list_view()
    await context.bot.send_message(chat_id=chat_id, text=text, reply_markup=kb, parse_mode="HTML")

async def _run_git_async(base_dir: str, *args: str, timeout: float = 30.0) -> tuple[int, str, str]:
    proc = await asyncio.create_subprocess_exec(
        "git", *args,
        cwd=base_dir,
        stdout=asyncio.subprocess.PIPE,
        stderr=asyncio.subprocess.PIPE,
    )
    try:
        out, err = await asyncio.wait_for(proc.communicate(), timeout=timeout)
    except asyncio.TimeoutError:
        try:
            proc.kill()
        except Exception:
            pass
        return -1, "", "git command timed out"
    return proc.returncode or 0, out.decode("utf-8", "ignore").strip(), err.decode("utf-8", "ignore").strip()

async def restart_command(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    user_id = update.effective_user.id
    chat_id = update.effective_chat.id
    if not await is_admin(user_id, ADMIN_ID):
        if update.effective_message:
            await update.effective_message.reply_text("У вас немає прав для цієї команди 🚫")
        return

    await delete_user_command_message(update)
    status_msg = await context.bot.send_message(
        chat_id=chat_id,
        text="⏳ Завантажую оновлення з GitHub (гілка <code>main</code>) і перезавантажуюсь... 🔄",
        parse_mode="HTML",
        disable_notification=True
    )
    await asyncio.sleep(0.3)

    base_dir = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
    rc, out, err = await _run_git_async(base_dir, "pull", "--ff-only", "origin", "main", timeout=45.0)
    if rc == 0:
        git_output = out or "Оновлено успішно."
        pull_success = True
    else:
        logger.warning(f"Git pull failed during restart: {err or out}. Attempting fetch & reset...")
        rc_f, _, err_f = await _run_git_async(base_dir, "fetch", "origin", "main", timeout=45.0)
        rc_r, out_r, err_r = await _run_git_async(base_dir, "reset", "--hard", "origin/main", timeout=30.0) if rc_f == 0 else (-1, "", err_f)
        if rc_r == 0:
            git_output = f"Скинуто до origin/main: {out_r}"
            pull_success = True
        else:
            git_output = f"Помилка pull: {err or out}\nПомилка reset: {err_r}"
            pull_success = False

    await upgrade_media_dependencies()

    safe_out = html.escape(git_output[:300])
    if pull_success:
        try:
            await status_msg.edit_text(f"✅ <b>Оновлено з GitHub:</b>\n<code>{safe_out}</code>\n\nПерезапуск бота... 🔄", parse_mode="HTML")
        except Exception:
            pass
    else:
        try:
            await status_msg.edit_text(f"⚠️ <b>Не вдалося оновити код:</b>\n<code>{safe_out}</code>\n\nПерезапуск на поточній версії... 🔄", parse_mode="HTML")
        except Exception:
            pass

    # Bot-local restart state file -> eliminates /tmp collision between tg-alerts-bot and tg-media-bot!
    import json
    try:
        restart_file = os.path.join(base_dir, ".restart_state.json")
        with open(restart_file, "w", encoding="utf-8") as f:
            json.dump({
                "chat_id": chat_id,
                "message_id": status_msg.message_id,
                "git_output": git_output[:400],
                "pull_success": pull_success,
            }, f)
    except Exception as save_err:
        logger.warning(f"Failed to save restart status file: {save_err}")

    # Graceful shutdown (runs post_shutdown -> closes aiohttp/WS/SSE cleanly; systemd Restart=always restarts!)
    context.application.stop_running()


async def bugs_command(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    """Виводить HTML-безпечний список невирішених багів та дозволяє запустити Auto-Heal."""
    user_id = update.effective_user.id
    if not await is_admin(user_id, ADMIN_ID):
        if update.effective_message:
            await update.effective_message.reply_text("У вас немає прав для цієї команди 🚫")
        return

    await delete_user_command_message(update)
    from error_tracker import format_error_summary, get_unresolved_errors
    summary = format_error_summary()
    errors = get_unresolved_errors()

    buttons = []
    if errors:
        buttons.append([InlineKeyboardButton("🩺 Підготувати фікс (Auto-Heal)", callback_data="heal_all_bugs")])
    buttons.append([InlineKeyboardButton("❌ Закрити", callback_data="close_admin_msg")])

    kb = InlineKeyboardMarkup(buttons)
    await context.bot.send_message(chat_id=update.effective_chat.id, text=summary, reply_markup=kb, parse_mode="HTML")
