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
    probe_video_info,
    FileTooLargeError,
    YouTubeCookiesExpiredError,
)
from services.tiktok_api import fetch_tiktok_data
from services.spotify_api import get_spotify_track_info
from database import get_cached_file_id, set_cached_file_id
from handlers.common import check_access, _primary_admin_id

logger = logging.getLogger(__name__)
BASE_DIR = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
DOWNLOADS_DIR = os.path.join(BASE_DIR, "downloads")
YOUTUBE_CHOICE_MAX_DURATION_SEC = 600

_last_cookie_alert_ts = 0.0
_COOKIE_ALERT_COOLDOWN_SEC = 6 * 3600


async def _notify_admin_cookies_expired(context: ContextTypes.DEFAULT_TYPE) -> None:
    """Notifies primary ADMIN_ID in Telegram (at most once per 6h) when YouTube cookies expire."""
    global _last_cookie_alert_ts
    now = time.time()
    if now - _last_cookie_alert_ts < _COOKIE_ALERT_COOLDOWN_SEC:
        return
    admin_uid = _primary_admin_id()
    if admin_uid is None:
        return
    _last_cookie_alert_ts = now
    try:
        await context.bot.send_message(
            chat_id=admin_uid,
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
    downloads_dir = DOWNLOADS_DIR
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
            import uuid as _uuid
            os.makedirs(DOWNLOADS_DIR, exist_ok=True)
            thumb_path = os.path.join(DOWNLOADS_DIR, f"thumb_{int(time.time())}_{_uuid.uuid4().hex[:6]}.jpg")
            try:
                async with aiohttp.ClientSession(timeout=aiohttp.ClientTimeout(total=10)) as session:
                    async with session.get(track_info["thumbnail_url"]) as resp:
                        if resp.status == 200:
                            img_bytes = await resp.content.read(5 * 1024 * 1024)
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

async def process_video(target_message, context, url, prefetched_info: dict | None = None):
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
        file_path = await download_video(url, prefetched_info=prefetched_info)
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
                    await set_cached_file_id(url, "video_doc", msg.document.file_id)
    except Exception as e:
        await _handle_media_error(target_message, context, e, "відео")
    finally:
        if file_path and os.path.exists(file_path):
            try:
                os.remove(file_path)
            except Exception:
                pass

async def _handle_youtube_url(msg, context: ContextTypes.DEFAULT_TYPE, url: str) -> None:
    status_msg = await msg.reply_text("⏳ Перевіряю відео...", reply_to_message_id=msg.message_id)
    typing_task = asyncio.create_task(send_typing_action(msg.chat_id, context))
    keep_status_msg = False

    try:
        info = await probe_video_info(url)
        duration = info.get("duration") if isinstance(info, dict) else None
        is_long_video = False
        if duration is not None:
            try:
                is_long_video = float(duration) >= YOUTUBE_CHOICE_MAX_DURATION_SEC
            except (TypeError, ValueError):
                is_long_video = False

        if is_long_video:
            try:
                await status_msg.edit_text("⏳ Завантажую відео, зачекайте...")
            except Exception:
                pass
            await process_video(msg, context, url, prefetched_info=info)
            return

        keyboard = [
            [
                InlineKeyboardButton("🎬 Відео", callback_data="yt_video"),
                InlineKeyboardButton("🎵 Аудіо", callback_data="yt_audio"),
            ],
            [
                InlineKeyboardButton("🎬+🎵 Відео та Аудіо", callback_data="yt_both")
            ]
        ]
        markup = InlineKeyboardMarkup(keyboard)
        prompt_text = "Оберіть, що саме ви хочете завантажити з YouTube:"
        try:
            await status_msg.edit_text(prompt_text, reply_markup=markup)
            keep_status_msg = True
        except Exception:
            await msg.reply_text(prompt_text, reply_markup=markup, reply_to_message_id=msg.message_id)
    except Exception as e:
        await _handle_media_error(msg, context, e, "відео")
    finally:
        typing_task.cancel()
        if not keep_status_msg:
            try:
                await status_msg.delete()
            except Exception:
                pass


async def handle_url(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    if not await check_access(update, context):
        return

    import re
    import urllib.parse
    msg = update.effective_message
    if not msg:
        return
    raw_text = (msg.text or msg.caption or "").strip()
    url_match = re.search(r"https?://[^\s]+", raw_text)
    url = url_match.group(0) if url_match else raw_text
    await clean_old_downloads()

    try:
        parsed_url = urllib.parse.urlparse(url)
        host = (parsed_url.hostname or "").lower().rstrip(".")
        supported_suffixes = (
            "tiktok.com",
            "youtube.com", "youtu.be",
            "instagram.com",
            "twitter.com", "x.com",
            "spotify.com", "spotify.link",
            "soundcloud.com",
        )
        def _host_matches(suffixes):
            return parsed_url.scheme in ("http", "https") and any(host == s or host.endswith("." + s) for s in suffixes)

        if not _host_matches(supported_suffixes):
            await msg.reply_text("Вибачте, але я поки що не підтримую завантаження з цього сайту 😔\n\nЯ вмію працювати з: <b>TikTok, YouTube, Instagram, Twitter(X), Spotify та SoundCloud</b>.", parse_mode="HTML")
            return

        url_low = url.lower()
        is_music_host = _host_matches(("spotify.com", "spotify.link", "soundcloud.com")) or host == "music.youtube.com"
        if is_music_host and any(x in url_low for x in ("/album/", "/playlist/", "/artist/", "/podcast/", "/show/", "/episode/", "/user/")):
            await msg.reply_text("Будь ласка, надішліть посилання на <b>окремий трек</b> (пісню), і я з радістю його завантажу! 🎵", parse_mode="HTML")
            return

        # Check music.youtube.com BEFORE youtube.com so it downloads audio directly!
        if host != "music.youtube.com" and _host_matches(("youtube.com", "youtu.be")):
            await _handle_youtube_url(msg, context, url)
            return

        status_msg = await msg.reply_text("⏳ Завантажую, зачекайте...")
        typing_task = asyncio.create_task(send_typing_action(msg.chat_id, context))

        try:
            if _host_matches(("tiktok.com",)):
                tiktok_sent = False
                data = None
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
                                        await msg.reply_photo(
                                            photo=photo_file,
                                            write_timeout=60, read_timeout=60, pool_timeout=60
                                        )
                                elif len(chunk) >= 2:
                                    opened_files = []
                                    media_group = []
                                    try:
                                        for photo_path in chunk:
                                            f = open(photo_path, 'rb')
                                            opened_files.append(f)
                                            media_group.append(InputMediaPhoto(f))
                                        await msg.reply_media_group(
                                            media=media_group,
                                            write_timeout=60, read_timeout=60, pool_timeout=60
                                        )
                                    finally:
                                        for f in opened_files:
                                            try:
                                                f.close()
                                            except Exception:
                                                pass
                            tiktok_sent = True
                        finally:
                            for photo_path in photo_paths:
                                try:
                                    if os.path.exists(photo_path):
                                        os.remove(photo_path)
                                except Exception:
                                    pass
                    else:
                        video_path = data["media"][0]
                        try:
                            with open(video_path, 'rb') as video_file:
                                try:
                                    await msg.reply_video(video=video_file, write_timeout=60, read_timeout=60, pool_timeout=60)
                                except Exception as vid_e:
                                    logger.warning(f"Failed to send as video: {vid_e}. Trying as document...")
                                    video_file.seek(0)
                                    await msg.reply_document(document=video_file, write_timeout=60, read_timeout=60, pool_timeout=60)
                            tiktok_sent = True
                        finally:
                            if os.path.exists(video_path):
                                try:
                                    os.remove(video_path)
                                except Exception:
                                    pass

                    if data.get("audio"):
                        try:
                            with open(data["audio"], 'rb') as audio_file:
                                await msg.reply_audio(
                                    audio=audio_file,
                                    title=data.get("title", "TikTok Audio"),
                                    performer="TikTok",
                                    write_timeout=60, read_timeout=60, pool_timeout=60
                                )
                        except Exception as aud_err:
                            logger.warning(f"TikTok audio send failed (video already sent={tiktok_sent}): {aud_err}")
                        finally:
                            if os.path.exists(data["audio"]):
                                try:
                                    os.remove(data["audio"])
                                except Exception:
                                    pass
                except Exception as tk_err:
                    if not tiktok_sent:
                        logger.warning(f"TikTok API failed ({tk_err}). Falling back to yt-dlp...")
                        await process_video(msg, context, url)

            elif is_music_host:
                await process_audio(msg, context, url)
            else:
                await process_video(msg, context, url)
        finally:
            typing_task.cancel()
            try:
                await status_msg.delete()
            except Exception:
                pass

    except Exception as e:
        await _handle_media_error(msg, context, e, "медіа")
