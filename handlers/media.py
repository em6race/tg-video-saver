import os
import html
import time
import logging
import asyncio
import io
import aiohttp
from PIL import Image
from telegram import Update, InlineKeyboardButton, InlineKeyboardMarkup, InputMediaPhoto
from telegram.ext import ContextTypes

from services.downloader import (
    download_video,
    download_audio,
    FileTooLargeError,
    YouTubeCookiesExpiredError,
)
from services.tiktok_api import fetch_tiktok_data
from services.spotify_api import get_spotify_track_info
from database import get_cached_file_id, set_cached_file_id
from handlers.common import check_access

logger = logging.getLogger(__name__)

_last_cookie_alert_ts = 0.0
_COOKIE_ALERT_COOLDOWN_SEC = 6 * 3600


async def _notify_admin_cookies_expired(context: ContextTypes.DEFAULT_TYPE) -> None:
    """Notifies ADMIN_ID in Telegram (at most once per 6h) when YouTube cookies expire."""
    global _last_cookie_alert_ts
    now = time.time()
    if now - _last_cookie_alert_ts < _COOKIE_ALERT_COOLDOWN_SEC:
        return
    admin_id = os.getenv("ADMIN_ID")
    if not admin_id:
        return
    _last_cookie_alert_ts = now
    try:
        await context.bot.send_message(
            chat_id=int(admin_id),
            text=(
                "⚠️ <b>Сесія YouTube (<code>cookies.txt</code>) закінчилася або Google її скинув.</b>\n\n"
                "Завантаження з YouTube тимчасово заблоковано перевіркою на бота. "
                "Будь ласка, експортуйте свіжий <code>cookies.txt</code> з браузера та передайте розробнику."
            ),
            parse_mode="HTML",
        )
    except Exception as notify_err:
        logger.warning(f"Failed to notify admin about expired YouTube cookies: {notify_err}")


async def _handle_media_error(target_message, context: ContextTypes.DEFAULT_TYPE, exc: Exception, media_label: str) -> None:
    """Sends a clean, user-friendly error message and notifies admin if YouTube cookies expired."""
    if isinstance(exc, FileTooLargeError):
        logger.info(f"{media_label} skipped due to Telegram 50 MB limit: {exc}")
        await target_message.reply_text(str(exc))
        return

    if isinstance(exc, YouTubeCookiesExpiredError):
        logger.warning(f"YouTube cookies expired during {media_label} download: {exc}")
        await _notify_admin_cookies_expired(context)
        await target_message.reply_text(
            "⚠️ Сесія YouTube тимчасово скинулась — адміністратор вже отримав сповіщення для оновлення доступу."
        )
        return

    logger.error(f"Error in {media_label}: {exc}")
    safe_err = html.escape(str(exc))
    await target_message.reply_text(
        f"❌ Сталася помилка при завантаженні {media_label}.\n\n"
        f"Деталі помилки (перешліть розробнику):\n<code>{safe_err}</code>",
        parse_mode="HTML",
    )

async def send_typing_action(chat_id: int, context: ContextTypes.DEFAULT_TYPE) -> None:
    from telegram.constants import ChatAction
    while True:
        try:
            await context.bot.send_chat_action(chat_id=chat_id, action=ChatAction.TYPING)
            await asyncio.sleep(4)
        except asyncio.CancelledError:
            break
        except Exception:
            await asyncio.sleep(4)

async def clean_old_downloads():
    downloads_dir = "downloads"
    if not os.path.exists(downloads_dir):
        os.makedirs(downloads_dir, exist_ok=True)
        return

    current_time = time.time()
    for filename in os.listdir(downloads_dir):
        file_path = os.path.join(downloads_dir, filename)
        try:
            if os.path.isfile(file_path) and current_time - os.path.getmtime(file_path) > 3600:
                os.remove(file_path)
            elif os.path.isdir(file_path) and current_time - os.path.getmtime(file_path) > 3600:
                import shutil
                shutil.rmtree(file_path)
        except Exception as e:
            logger.warning(f"Could not delete old file {file_path}: {e}")

def chunk_media_list(items: list, max_chunk: int = 10) -> list[list]:
    """
    Splits items into Telegram-compliant media groups (between 2 and 10 items).
    Avoids leaving a single item hanging when total items > 1 by rebalancing the last chunk.
    """
    n = len(items)
    if n <= max_chunk:
        return [items] if items else []
    chunks = []
    i = 0
    while i < n:
        remaining = n - i
        if remaining == max_chunk + 1:
            take = max_chunk - 1
        elif remaining > max_chunk:
            take = max_chunk
        else:
            take = remaining
        chunks.append(items[i:i+take])
        i += take
    return chunks

async def process_audio(target_message, context, url):
    cached_id = await get_cached_file_id(url, "audio")
    if cached_id:
        try:
            await target_message.reply_audio(audio=cached_id)
            logger.info(f"Served audio from cache for {url}")
            return
        except Exception as e:
            logger.warning(f"Failed to use cached audio for {url}, redownloading: {e}")

    file_path = None
    thumb_path = None
    try:
        if "spotify" in url:
            track_info = await get_spotify_track_info(url)
            search_query = f"ytsearch3:{track_info['search_query']} Topic"
            audio_result = await download_audio(
                search_query,
                original_title=track_info.get("title", ""),
                expected_duration=track_info.get("duration")
            )
        else:
            audio_result = await download_audio(url)
            track_info = {
                "title": audio_result["title"],
                "performer": audio_result["performer"],
                "thumbnail_url": audio_result["thumbnail_url"]
            }

        file_path = audio_result["file_path"]

        if track_info.get("thumbnail_url"):
            thumb_path = f"downloads/thumb_{int(time.time())}.jpg"
            try:
                async with aiohttp.ClientSession() as session:
                    async with session.get(track_info["thumbnail_url"]) as resp:
                        if resp.status == 200:
                            img_bytes = await resp.read()
                            img = Image.open(io.BytesIO(img_bytes)).convert("RGB")
                            img.thumbnail((320, 320), Image.Resampling.LANCZOS)
                            img.save(thumb_path, "JPEG", quality=90)
            except Exception as e:
                logger.warning(f"Failed to download thumbnail: {e}")
                thumb_path = None

        with open(file_path, 'rb') as audio_file:
            thumb_file = open(thumb_path, 'rb') if thumb_path and os.path.exists(thumb_path) else None
            try:
                msg = await target_message.reply_audio(
                    audio=audio_file,
                    title=track_info["title"],
                    performer=track_info["performer"],
                    thumbnail=thumb_file,
                    write_timeout=60,
                    read_timeout=60,
                    pool_timeout=60
                )
                if msg and msg.audio:
                    await set_cached_file_id(url, "audio", msg.audio.file_id)
            finally:
                if thumb_file:
                    thumb_file.close()

    except Exception as e:
        await _handle_media_error(target_message, context, e, "аудіо")
    finally:
        if file_path and os.path.exists(file_path):
            try:
                os.remove(file_path)
            except Exception:
                pass
        if thumb_path and os.path.exists(thumb_path):
            try:
                os.remove(thumb_path)
            except Exception:
                pass

async def process_video(target_message, context, url):
    cached_id = await get_cached_file_id(url, "video")
    if cached_id:
        try:
            await target_message.reply_video(video=cached_id)
            logger.info(f"Served video from cache for {url}")
            return
        except Exception as e:
            logger.warning(f"Failed to use cached video for {url}, redownloading: {e}")

    file_path = None
    try:
        file_path = await download_video(url)
        with open(file_path, 'rb') as video_file:
            try:
                msg = await target_message.reply_video(
                    video=video_file,
                    write_timeout=60,
                    read_timeout=60,
                    pool_timeout=60
                )
                if msg and msg.video:
                    await set_cached_file_id(url, "video", msg.video.file_id)
            except Exception as vid_e:
                logger.warning(f"Failed to send as video: {vid_e}. Trying as document...")
                video_file.seek(0)
                msg = await target_message.reply_document(
                    document=video_file,
                    write_timeout=60,
                    read_timeout=60,
                    pool_timeout=60
                )
                if msg and msg.document:
                    await set_cached_file_id(url, "video", msg.document.file_id)
    except Exception as e:
        await _handle_media_error(target_message, context, e, "відео")
    finally:
        if file_path and os.path.exists(file_path):
            try:
                os.remove(file_path)
            except Exception:
                pass

async def handle_url(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    if not await check_access(update, context):
        return

    import re
    raw_text = update.message.text.strip() if update.message and update.message.text else ""
    url_match = re.search(r"https?://[^\s]+", raw_text)
    url = url_match.group(0) if url_match else raw_text
    await clean_old_downloads()


    try:
        supported_domains = [
            "tiktok.com",
            "youtube.com", "youtu.be",
            "instagram.com",
            "twitter.com", "x.com",
            "spotify.com", "spotify.link", "spotify:",
            "music.youtube.com",
            "soundcloud.com"
        ]

        if not any(domain in url.lower() for domain in supported_domains):
            await update.message.reply_text("Вибачте, але я поки що не підтримую завантаження з цього сайту 😔\n\nЯ вмію працювати з: **TikTok, YouTube, Instagram, Twitter(X), Spotify та SoundCloud**.", parse_mode="Markdown")
            return

        if any(x in url.lower() for x in ["/album/", "/playlist/", "/artist/", "/podcast/", "/show/", "/episode/", "/user/"]) and any(domain in url.lower() for domain in ["spotify", "music.youtube", "soundcloud"]):
            await update.message.reply_text("Будь ласка, надішліть посилання на **окремий трек** (пісню), і я з радістю його завантажу! 🎵", parse_mode="Markdown")
            return

        if any(domain in url.lower() for domain in ["youtube.com", "youtu.be"]):
            keyboard = [
                [
                    InlineKeyboardButton("🎬 Відео", callback_data="yt_video"),
                    InlineKeyboardButton("🎵 Аудіо", callback_data="yt_audio"),
                ],
                [
                    InlineKeyboardButton("🎬+🎵 Відео та Аудіо", callback_data="yt_both")
                ]
            ]
            reply_markup = InlineKeyboardMarkup(keyboard)
            await update.message.reply_text("Оберіть, що саме ви хочете завантажити з YouTube:", reply_markup=reply_markup, reply_to_message_id=update.message.message_id)
            return

        status_msg = await update.message.reply_text("⏳ Завантажую, зачекайте...")
        typing_task = asyncio.create_task(send_typing_action(update.message.chat_id, context))

        try:
            if "tiktok.com" in url:
                try:
                    data = await fetch_tiktok_data(url)

                    if data["type"] == "slideshow":
                        photo_paths = data.get("media", [])
                        chunks = chunk_media_list(photo_paths, max_chunk=10)
                        try:
                            for idx, chunk in enumerate(chunks):
                                if idx > 0:
                                    await asyncio.sleep(0.5)
                                if len(chunk) == 1:
                                    with open(chunk[0], 'rb') as photo_file:
                                        await update.message.reply_photo(
                                            photo=photo_file,
                                            write_timeout=60,
                                            read_timeout=60,
                                            pool_timeout=60
                                        )
                                elif len(chunk) >= 2:
                                    opened_files = []
                                    media_group = []
                                    try:
                                        for photo_path in chunk:
                                            f = open(photo_path, 'rb')
                                            opened_files.append(f)
                                            media_group.append(InputMediaPhoto(f))
                                        await update.message.reply_media_group(
                                            media=media_group,
                                            write_timeout=60,
                                            read_timeout=60,
                                            pool_timeout=60
                                        )
                                    finally:
                                        for f in opened_files:
                                            try:
                                                f.close()
                                            except Exception:
                                                pass
                        finally:
                            for photo_path in photo_paths:
                                try:
                                    if os.path.exists(photo_path):
                                        os.remove(photo_path)
                                except Exception:
                                    pass

                        if data.get("audio"):
                            try:
                                with open(data["audio"], 'rb') as audio_file:
                                    await update.message.reply_audio(
                                        audio=audio_file,
                                        title=data.get("title", "TikTok Audio"),
                                        performer="TikTok",
                                        write_timeout=60,
                                        read_timeout=60,
                                        pool_timeout=60
                                    )
                            finally:
                                try:
                                    if os.path.exists(data["audio"]):
                                        os.remove(data["audio"])
                                except Exception:
                                    pass
                    else:
                        video_path = data["media"][0]
                        with open(video_path, 'rb') as video_file:
                            try:
                                await update.message.reply_video(video=video_file, write_timeout=60, read_timeout=60, pool_timeout=60)
                            except Exception as vid_e:
                                logger.warning(f"Failed to send as video: {vid_e}. Trying as document...")
                                video_file.seek(0)
                                await update.message.reply_document(document=video_file, write_timeout=60, read_timeout=60, pool_timeout=60)
                        if os.path.exists(video_path):
                            os.remove(video_path)

                        if data.get("audio"):
                            with open(data["audio"], 'rb') as audio_file:
                                await update.message.reply_audio(
                                    audio=audio_file,
                                    title=data.get("title", "TikTok Audio"),
                                    performer="TikTok",
                                    write_timeout=60, read_timeout=60, pool_timeout=60
                                )
                            if os.path.exists(data["audio"]):
                                os.remove(data["audio"])
                except Exception as tk_err:
                    logger.warning(f"TikTok API failed ({tk_err}). Falling back to yt-dlp...")
                    await process_video(update.message, context, url)

            elif any(domain in url for domain in ["spotify.com", "spotify.link", "spotify:", "music.youtube.com", "soundcloud.com"]):
                await process_audio(update.message, context, url)
            else:
                await process_video(update.message, context, url)
        finally:
            typing_task.cancel()
            try:
                await status_msg.delete()
            except Exception:
                pass

    except Exception as e:
        await _handle_media_error(update.message, context, e, "медіа")
