import os
import re
import glob
import time
import uuid
import shutil
import asyncio
import threading
from yt_dlp import YoutubeDL

DOWNLOADS_DIR = os.path.abspath(os.path.join(os.path.dirname(__file__), "..", "downloads"))
COOKIES_FILE = os.path.abspath(os.path.join(os.path.dirname(__file__), "..", "cookies.txt"))

# Telegram Cloud Bot API enforces a 50 MB upload cap for bots
TELEGRAM_TARGET_BYTES = 47 * 1024 * 1024
TELEGRAM_MAX_UPLOAD_BYTES = 50 * 1024 * 1024

_PROBE_CACHE: dict[str, tuple[float, dict]] = {}
_PROBE_CACHE_LOCK = threading.Lock()
_PROBE_CACHE_TTL = 120.0
_PROBE_CACHE_MAX = 50

# Ensure downloads directory exists
os.makedirs(DOWNLOADS_DIR, exist_ok=True)


class FileTooLargeError(Exception):
    """Raised when media exceeds Telegram's 50 MB bot upload limit."""


class YouTubeCookiesExpiredError(Exception):
    """Raised when YouTube rejects requests because session cookies expired."""

JUNK_KEYWORDS = (
    'slowed', 'reverb', 'sped up', 'speed up', 'nightcore',
    'pitch', 'pitched', 'bass boosted', 'instrumental',
    'cover', 'karaoke', 'edit', 'mashup', 'tiktok', '8d audio', 'flip',
    'extended', 'intro', 'outro', 'remake', 'leak', 'unreleased', 'snippet', 'loop', 'remaster'
)

def _is_junk_title(candidate_title: str, expected_title: str = "") -> bool:
    """Returns True if candidate title has unwanted modifiers absent from expected title."""
    c_lower = (candidate_title or "").lower()
    e_lower = (expected_title or "").lower()
    for kw in JUNK_KEYWORDS:
        if kw in c_lower and kw not in e_lower:
            return True
    return False

def _is_youtube_target(target: str) -> bool:
    """Returns True if URL or search query targets YouTube."""
    t = (target or "").lower()
    return "youtube.com" in t or "youtu.be" in t or t.startswith("ytsearch")


def _is_cookie_auth_error(err: Exception | str) -> bool:
    """Detects YouTube anti-bot / expired session cookie errors."""
    msg = str(err).lower()
    return (
        "sign in to confirm you" in msg
        or "confirm you’re not a bot" in msg
        or "confirm you're not a bot" in msg
        or "cookies are no longer valid" in msg
    )


def _format_duration(seconds: float | int | None) -> str:
    """Formats duration in seconds to a human-readable Ukrainian string."""
    total = int(seconds or 0)
    if total <= 0:
        return "невідомо"
    hours, rem = divmod(total, 3600)
    mins, secs = divmod(rem, 60)
    if hours > 0:
        return f"{hours} год {mins} хв"
    if mins > 0:
        return f"{mins} хв {secs} с"
    return f"{secs} с"


def _format_size(num_bytes: int | float) -> str:
    """Formats byte size into MB or GB."""
    mb = num_bytes / (1024 * 1024)
    if mb >= 1024:
        return f"{mb / 1024:.1f} ГБ"
    return f"{mb:.0f} МБ"


def _cleanup_file_id(file_id: str) -> None:
    """Removes any temporary/partial files created for a download job."""
    for path in glob.glob(os.path.join(DOWNLOADS_DIR, f"{file_id}*")):
        try:
            if os.path.isfile(path):
                os.remove(path)
        except Exception:
            pass


def _resolve_downloaded_path(ydl: YoutubeDL, info: dict, file_id: str, preferred_ext: str) -> str | None:
    """Finds the actual output file on disk after yt-dlp postprocessing."""
    if info:
        cand_name = ydl.prepare_filename(info)
        base, _ = os.path.splitext(cand_name)
        preferred = base + preferred_ext
        if os.path.exists(preferred):
            return preferred
        if os.path.exists(cand_name):
            return cand_name

    for path in glob.glob(os.path.join(DOWNLOADS_DIR, f"{file_id}.*")):
        if not path.endswith((".part", ".ytdl")):
            return path
    return None


def _base_ydl_opts(output_template: str = None, target: str = "", extra_extractor_args: dict = None) -> dict:
    """Builds shared yt-dlp options with cookies, EJS solver, and safe downloader settings."""
    opts = {
        'quiet': True,
        'no_warnings': True,
        'noplaylist': True,
        'playlist_items': '1',
        'remote_components': ['ejs:github'],
        'postprocessor_args': ['-threads', '1'],
        'concurrent_fragment_downloads': 10,
    }
    if output_template:
        opts['outtmpl'] = output_template
    if os.path.exists(COOKIES_FILE):
        opts['cookiefile'] = COOKIES_FILE
    if extra_extractor_args:
        opts['extractor_args'] = extra_extractor_args
    if shutil.which("aria2c") and not _is_youtube_target(target):
        opts['external_downloader'] = 'aria2c'
        opts['external_downloader_args'] = ['-x', '10', '-s', '10', '-k', '1M']
    return opts


def _estimate_format_size(fmt: dict, duration: float) -> int | None:
    """Estimates format size in bytes from exact filesize or bitrate * duration."""
    size = fmt.get('filesize') or fmt.get('filesize_approx')
    if size:
        return int(size)
    tbr = fmt.get('tbr')
    if tbr and duration > 0:
        return int(tbr * 1000 / 8 * duration)
    return None


def _select_video_format_under_limit(info: dict, max_bytes: int) -> tuple[str | None, int | None, bool]:
    """Selects the highest quality video+audio format spec that fits inside max_bytes.

    Returns (format_spec, min_estimated_bytes, is_too_large).
    """
    formats = info.get('formats') or []
    duration = float(info.get('duration') or 0)

    playable = [
        f for f in formats
        if f.get('ext') != 'mhtml'
        and not (f.get('vcodec') == 'none' and f.get('acodec') == 'none')
    ]
    if not playable:
        return None, None, False

    muxed = [f for f in playable if f.get('vcodec') != 'none' and f.get('acodec') != 'none']
    videos = [f for f in playable if f.get('vcodec') != 'none' and f.get('acodec') == 'none']
    audios = [f for f in playable if f.get('vcodec') == 'none' and f.get('acodec') != 'none']

    all_sizes = []
    fitting_avc1 = []
    fitting_any = []

    def _add_candidate(score, fmt_spec, est_size, is_avc1_mp4):
        all_sizes.append(est_size)
        if est_size <= max_bytes:
            fitting_any.append((score, fmt_spec, est_size))
            if is_avc1_mp4:
                fitting_avc1.append((score, fmt_spec, est_size))

    for f in muxed:
        sz = _estimate_format_size(f, duration)
        if not sz:
            continue
        height = f.get('height') or 0
        vcodec = (f.get('vcodec') or '').lower()
        is_https = 0 if 'm3u8' in (f.get('protocol') or '') else 1
        is_avc1 = 1 if 'avc1' in vcodec else 0
        is_mp4 = 1 if f.get('ext') == 'mp4' else 0
        score = (height, is_https, is_avc1, is_mp4, f.get('tbr') or 0)
        _add_candidate(score, f['format_id'], sz, bool(is_avc1 and is_mp4))

    for vf in videos:
        v_sz = _estimate_format_size(vf, duration)
        if not v_sz:
            continue
        height = vf.get('height') or 0
        vcodec = (vf.get('vcodec') or '').lower()
        is_https = 0 if 'm3u8' in (vf.get('protocol') or '') else 1
        is_avc1 = 1 if 'avc1' in vcodec else 0
        is_mp4_v = 1 if vf.get('ext') == 'mp4' else 0

        for af in audios:
            a_sz = _estimate_format_size(af, duration)
            if not a_sz:
                continue
            total_sz = v_sz + a_sz
            is_m4a = 1 if af.get('ext') == 'm4a' else 0
            a_tbr = af.get('tbr') or 0
            score = (height, is_https, is_avc1, is_mp4_v, is_m4a, a_tbr)
            _add_candidate(score, f"{vf['format_id']}+{af['format_id']}", total_sz, bool(is_avc1 and is_mp4_v and is_m4a))

    if not all_sizes:
        return None, None, False

    min_size = min(all_sizes)
    if not fitting_any:
        return None, min_size, True

    # Prefer universal H.264/MP4 when at least 480p fits cleanly on Telegram clients
    avc1_480_plus = [c for c in fitting_avc1 if c[0][0] >= 480]
    best_pool = avc1_480_plus if avc1_480_plus else fitting_any
    best = max(best_pool, key=lambda x: x[0])
    return best[1], min_size, False


def _get_cached_probe(url: str) -> dict | None:
    now = time.time()
    with _PROBE_CACHE_LOCK:
        entry = _PROBE_CACHE.get(url)
        if not entry:
            return None
        ts, info = entry
        if now - ts > _PROBE_CACHE_TTL:
            _PROBE_CACHE.pop(url, None)
            return None
        return info


def _set_cached_probe(url: str, info: dict) -> None:
    now = time.time()
    with _PROBE_CACHE_LOCK:
        expired = [k for k, (ts, _) in _PROBE_CACHE.items() if now - ts > _PROBE_CACHE_TTL]
        for k in expired:
            _PROBE_CACHE.pop(k, None)
        while len(_PROBE_CACHE) >= _PROBE_CACHE_MAX:
            oldest_key = next(iter(_PROBE_CACHE))
            _PROBE_CACHE.pop(oldest_key, None)
        _PROBE_CACHE[url] = (now, info)


def _clear_cached_probe(url: str) -> None:
    with _PROBE_CACHE_LOCK:
        _PROBE_CACHE.pop(url, None)


def _probe_video_info_sync(url: str, use_cache: bool = True) -> dict:
    """Extracts metadata/formats cleanly with cookie error detection and mweb/web fallback."""
    if use_cache:
        cached = _get_cached_probe(url)
        if cached is not None:
            return cached

    is_yt = _is_youtube_target(url)
    try:
        with YoutubeDL(_base_ydl_opts(target=url)) as ydl_probe:
            info = ydl_probe.extract_info(url, download=False)
    except Exception as primary_err:
        if _is_cookie_auth_error(primary_err):
            raise YouTubeCookiesExpiredError("Сесія YouTube (cookies.txt) застаріла.") from primary_err
        if not is_yt:
            raise
        print(f"[DEBUG] Primary probe failed ({primary_err}), retrying with mweb/web fallback...")
        try:
            fb_opts = _base_ydl_opts(target=url, extra_extractor_args={'youtube': {'player_client': ['mweb', 'web']}})
            with YoutubeDL(fb_opts) as ydl_fb:
                info = ydl_fb.extract_info(url, download=False)
        except Exception as fb_err:
            if _is_cookie_auth_error(fb_err):
                raise YouTubeCookiesExpiredError("Сесія YouTube (cookies.txt) застаріла.") from fb_err
            raise

    if isinstance(info, dict) and 'entries' in info and info['entries']:
        info = info['entries'][0]

    if use_cache and isinstance(info, dict):
        _set_cached_probe(url, info)
    return info


async def probe_video_info(url: str) -> dict:
    """Extracts video metadata (including duration and formats) without downloading."""
    return await asyncio.to_thread(_probe_video_info_sync, url, True)


def _probe_and_download_video(
    url: str,
    output_template: str,
    file_id: str,
    extra_extractor_args: dict = None,
    prefetched_info: dict = None,
) -> str:
    """Probes video formats, selects <= 50 MB stream, downloads and verifies size."""
    info = prefetched_info
    if info is None:
        if extra_extractor_args is None:
            info = _probe_video_info_sync(url, use_cache=True)
        else:
            probe_opts = _base_ydl_opts(target=url, extra_extractor_args=extra_extractor_args)
            with YoutubeDL(probe_opts) as ydl_probe:
                info = ydl_probe.extract_info(url, download=False)
            if isinstance(info, dict) and 'entries' in info and info['entries']:
                info = info['entries'][0]

    fmt_spec, min_size, too_large = _select_video_format_under_limit(info, TELEGRAM_TARGET_BYTES)
    if too_large:
        dur_str = _format_duration(info.get('duration'))
        min_str = _format_size(min_size or 0)
        raise FileTooLargeError(
            f"📦 Це відео занадто велике для Telegram (ліміт бота — 50 МБ).\n\n"
            f"⏱ Тривалість: {dur_str}\n"
            f"📉 Мінімальний розмір навіть у найнижчій якості: ~{min_str}.\n\n"
            f"Telegram фізично не дозволяє ботам надсилати файли понад 50 МБ."
        )

    dl_opts = _base_ydl_opts(output_template=output_template, target=url, extra_extractor_args=extra_extractor_args)
    dl_opts['format'] = fmt_spec or 'bestvideo[ext=mp4]+bestaudio[ext=m4a]/best[ext=mp4]/best'
    dl_opts['merge_output_format'] = 'mp4'

    with YoutubeDL(dl_opts) as ydl:
        info_dict = ydl.extract_info(url, download=True)
        filename = _resolve_downloaded_path(ydl, info_dict, file_id, ".mp4")

    if not filename or not os.path.exists(filename):
        raise Exception("Не вдалося зберегти відеофайл після завантаження.")

    actual_size = os.path.getsize(filename)
    if actual_size > TELEGRAM_MAX_UPLOAD_BYTES:
        _cleanup_file_id(file_id)
        raise FileTooLargeError(
            f"📦 Розмір відео ({_format_size(actual_size)}) перевищує ліміт Telegram для ботів (50 МБ)."
        )

    return filename


def _download_video_sync(url: str, prefetched_info: dict = None) -> str:
    file_id = str(uuid.uuid4())
    output_template = os.path.join(DOWNLOADS_DIR, f"{file_id}.%(ext)s")
    is_yt = _is_youtube_target(url)
    initial_info = prefetched_info if prefetched_info is not None else _get_cached_probe(url)

    try:
        try:
            return _probe_and_download_video(url, output_template, file_id, prefetched_info=initial_info)
        except (FileTooLargeError, YouTubeCookiesExpiredError):
            raise
        except Exception as primary_err:
            if _is_cookie_auth_error(primary_err):
                raise YouTubeCookiesExpiredError("Сесія YouTube (cookies.txt) застаріла.") from primary_err
            if not is_yt:
                raise
            print(f"[DEBUG] Primary YouTube video fetch failed ({primary_err}), retrying with mweb/web fallback...")
            _clear_cached_probe(url)
            _cleanup_file_id(file_id)
            try:
                return _probe_and_download_video(
                    url, output_template, file_id,
                    extra_extractor_args={'youtube': {'player_client': ['mweb', 'web']}}
                )
            except Exception as fb_err:
                if _is_cookie_auth_error(fb_err):
                    raise YouTubeCookiesExpiredError("Сесія YouTube (cookies.txt) застаріла.") from fb_err
                raise
    except Exception:
        _cleanup_file_id(file_id)
        raise


async def download_video(url: str, prefetched_info: dict = None) -> str:
    """
    Downloads a video from the given URL and returns the path to the downloaded file.
    Runs synchronously but wrapped to not block the event loop.
    """
    return await asyncio.to_thread(_download_video_sync, url, prefetched_info)


def _select_mp3_bitrate_for_duration(duration: float | int | None) -> int:
    """Picks the highest standard MP3 bitrate whose output fits under TELEGRAM_TARGET_BYTES."""
    dur = float(duration or 0)
    if dur <= 0:
        return 192
    for kbps in (192, 128, 96, 64):
        if dur * kbps * 1000 / 8 <= TELEGRAM_TARGET_BYTES:
            return kbps
    raise FileTooLargeError(
        f"📦 Аудіодоріжка занадто довга ({_format_duration(dur)}) для Telegram (ліміт бота — 50 МБ)."
    )


def _download_audio_candidate(url: str, ydl_opts: dict, file_id: str) -> tuple[str | None, dict | None]:
    """Downloads a single audio URL/query and resolves output MP3 path."""
    with YoutubeDL(ydl_opts) as ydl:
        res = ydl.extract_info(url, download=True)
        info = res['entries'][0] if ('entries' in res and res['entries']) else res
        path = _resolve_downloaded_path(ydl, info, file_id, ".mp3")
        if path and os.path.exists(path):
            return path, info
    return None, None


def _try_yt_search_download(
    search_query: str,
    ydl_opts: dict,
    search_opts: dict,
    file_id: str,
    original_title: str,
    expected_duration: int | None,
) -> tuple[str | None, dict | None, bool]:
    """Searches YouTube, filters junk/mismatched candidates, and downloads first valid audio."""
    saw_auth_err = False
    with YoutubeDL(search_opts) as ydl_s:
        yt_res = ydl_s.extract_info(search_query, download=False)
        yt_entries = yt_res.get('entries', []) if yt_res else []

    valid_yt = []
    for yt_cand in yt_entries:
        cand_title = yt_cand.get('title', '')
        if original_title and _is_junk_title(cand_title, original_title):
            print(f"[DEBUG] Skipping junk YouTube candidate: {cand_title}")
            continue
        cand_dur = yt_cand.get('duration')
        if expected_duration and cand_dur and abs(cand_dur - expected_duration) > 20:
            print(f"[DEBUG] Skipping duration mismatch YouTube candidate: {cand_title} ({cand_dur}s vs {expected_duration}s)")
            continue
        valid_yt.append(yt_cand)

    if expected_duration and valid_yt:
        valid_yt.sort(key=lambda x: abs((x.get('duration') or 0) - expected_duration))

    for yt_cand in valid_yt:
        cand_url = yt_cand.get('url') or yt_cand.get('webpage_url')
        if not cand_url:
            continue
        try:
            filename, info = _download_audio_candidate(cand_url, ydl_opts, file_id)
            if filename:
                print(f"[DEBUG] Downloaded clean YouTube candidate: {info.get('title')}")
                return filename, info, False
        except Exception as yt_cand_err:
            print(f"[DEBUG] YouTube candidate failed: {yt_cand_err}")
            if _is_cookie_auth_error(yt_cand_err):
                saw_auth_err = True
            _cleanup_file_id(file_id)
            continue

    return None, None, saw_auth_err


def _build_audio_opts(output_template: str, target: str, bitrate_kbps: int = 192, extra_extractor_args: dict = None) -> dict:
    """Builds yt-dlp options configured for MP3 extraction."""
    opts = _base_ydl_opts(output_template=output_template, target=target, extra_extractor_args=extra_extractor_args)
    opts['format'] = 'bestaudio[ext=mp3]/bestaudio/best'
    opts['postprocessors'] = [{
        'key': 'FFmpegExtractAudio',
        'preferredcodec': 'mp3',
        'preferredquality': str(bitrate_kbps),
    }]
    return opts


def _download_audio_sync(query: str, original_title: str = "", expected_duration: int = None) -> dict:
    file_id = str(uuid.uuid4())
    output_template = os.path.join(DOWNLOADS_DIR, f"{file_id}.%(ext)s")
    is_search = query.startswith("ytsearch") or query.startswith("scsearch")

    bitrate = 192
    if not is_search:
        try:
            probe_info = _probe_video_info_sync(query, use_cache=True)
            bitrate = _select_mp3_bitrate_for_duration(probe_info.get('duration') if isinstance(probe_info, dict) else None)
        except (FileTooLargeError, YouTubeCookiesExpiredError):
            raise
        except Exception as probe_err:
            if _is_cookie_auth_error(probe_err) and _is_youtube_target(query):
                raise YouTubeCookiesExpiredError("Сесія YouTube (cookies.txt) застаріла.") from probe_err
            print(f"[DEBUG] Audio probe skipped/failed: {probe_err}")

    ydl_opts = _build_audio_opts(output_template, query, bitrate_kbps=bitrate)
    search_opts = _base_ydl_opts(target=query)
    search_opts['extract_flat'] = True

    filename = None
    info = None
    saw_auth_err = False

    # 1. Primary search or direct URL download
    try:
        print(f"[DEBUG] Primary audio search/download: {query}")
        if is_search:
            filename, info, saw_auth_err = _try_yt_search_download(
                query, ydl_opts, search_opts, file_id, original_title, expected_duration
            )
        else:
            filename, info = _download_audio_candidate(query, ydl_opts, file_id)
    except Exception as e:
        print(f"[DEBUG] Primary audio search/download failed: {e}")
        if _is_cookie_auth_error(e):
            saw_auth_err = True
        _cleanup_file_id(file_id)

    # 2. YouTube fallback without " Topic" suffix (or mweb client retry on direct YouTube URL)
    if not filename and "ytsearch" in query and " Topic" in query:
        fallback_query = query.replace(" Topic", "")
        try:
            print(f"[DEBUG] YouTube fallback search: {fallback_query}")
            filename, info, fb_auth = _try_yt_search_download(
                fallback_query, ydl_opts, search_opts, file_id, original_title, expected_duration
            )
            saw_auth_err = saw_auth_err or fb_auth
        except Exception as fb_e:
            print(f"[DEBUG] YouTube fallback failed: {fb_e}")
            if _is_cookie_auth_error(fb_e):
                saw_auth_err = True
    elif not filename and not is_search and _is_youtube_target(query) and not saw_auth_err:
        try:
            print(f"[DEBUG] Retrying direct YouTube audio with mweb/web fallback: {query}")
            fb_opts = _build_audio_opts(
                output_template, query, bitrate_kbps=bitrate,
                extra_extractor_args={'youtube': {'player_client': ['mweb', 'web']}}
            )
            filename, info = _download_audio_candidate(query, fb_opts, file_id)
        except Exception as fb_e:
            print(f"[DEBUG] Direct YouTube audio mweb fallback failed: {fb_e}")
            if _is_cookie_auth_error(fb_e):
                saw_auth_err = True

    # 3. SoundCloud fallback for search queries
    if not filename and is_search:
        clean_query = re.sub(r'^(ytsearch\d*:|scsearch\d*:)', '', query).replace(" Topic", "").strip()
        sc_search_query = f"scsearch10:{clean_query}"
        print(f"[DEBUG] Searching SoundCloud candidates: {sc_search_query}")

        sc_entries = []
        try:
            with YoutubeDL({'quiet': True, 'no_warnings': True, 'extract_flat': True}) as ydl_s:
                sc_results = ydl_s.extract_info(sc_search_query, download=False)
                sc_entries = sc_results.get('entries', []) if sc_results else []
        except Exception as sc_s_err:
            print(f"[DEBUG] SoundCloud search failed: {sc_s_err}")

        valid_candidates = []
        fallback_candidates = []
        for sc_entry in sc_entries:
            cand_t = sc_entry.get('title') or ''
            cand_dur = sc_entry.get('duration')
            is_junk = _is_junk_title(cand_t, original_title)
            dur_mismatch = bool(expected_duration and cand_dur and abs(cand_dur - expected_duration) > 15)

            if is_junk or dur_mismatch:
                print(f"[DEBUG] Postponing junk/mismatch candidate: {cand_t} (dur: {cand_dur}s vs exp: {expected_duration}s, junk: {is_junk})")
                fallback_candidates.append(sc_entry)
            else:
                valid_candidates.append(sc_entry)

        if expected_duration and valid_candidates:
            valid_candidates.sort(key=lambda x: abs((x.get('duration') or 0) - expected_duration))

        sc_ydl_opts = _build_audio_opts(output_template, sc_search_query, bitrate_kbps=bitrate)
        candidates_to_try = valid_candidates if valid_candidates else (fallback_candidates if not expected_duration else [])
        for sc_idx, sc_entry in enumerate(candidates_to_try):
            sc_url = sc_entry.get('url')
            if not sc_url:
                continue
            print(f"[DEBUG] Trying SoundCloud candidate {sc_idx + 1}: {sc_entry.get('title')}")
            try:
                filename, info = _download_audio_candidate(sc_url, sc_ydl_opts, file_id)
                if filename:
                    print(f"[DEBUG] Successfully downloaded SoundCloud candidate: {info.get('title')}")
                    break
            except Exception as cand_err:
                print(f"[DEBUG] SoundCloud candidate {sc_idx + 1} failed: {cand_err}")
                _cleanup_file_id(file_id)
                continue

    if not filename or not os.path.exists(filename):
        files = [p for p in glob.glob(os.path.join(DOWNLOADS_DIR, f"{file_id}.*")) if not p.endswith((".part", ".ytdl"))]
        if files:
            filename = files[0]

    if not filename or not os.path.exists(filename):
        _cleanup_file_id(file_id)
        if saw_auth_err:
            raise YouTubeCookiesExpiredError("Сесія YouTube (cookies.txt) застаріла.")
        raise Exception("Не вдалося завантажити аудіо (спроби через YouTube та SoundCloud завершилися невдачею).")

    actual_size = os.path.getsize(filename)
    if actual_size > TELEGRAM_MAX_UPLOAD_BYTES:
        _cleanup_file_id(file_id)
        raise FileTooLargeError(
            f"📦 Розмір аудіофайлу ({_format_size(actual_size)}) перевищує ліміт Telegram для ботів (50 МБ)."
        )

    thumbnail = None
    if info and info.get('thumbnails'):
        thumbnail = info['thumbnails'][-1]['url']
    elif info and info.get('thumbnail'):
        thumbnail = info['thumbnail']

    performer = (info.get('artist') or info.get('uploader') or info.get('creator') or 'Unknown Artist') if info else 'Unknown Artist'
    title = (info.get('title') or 'Unknown Title') if info else 'Unknown Title'

    return {
        'file_path': filename,
        'title': title,
        'performer': performer,
        'thumbnail_url': thumbnail
    }


async def download_audio(query: str, original_title: str = "", expected_duration: int = None) -> dict:
    """
    Downloads audio from the given query (URL or ytsearch).
    """
    return await asyncio.to_thread(_download_audio_sync, query, original_title, expected_duration)
