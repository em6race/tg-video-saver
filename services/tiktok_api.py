import os
import time
import uuid
import ipaddress
import socket
import asyncio
import urllib.parse
import aiohttp

BASE_DIR = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
DOWNLOADS_DIR = os.path.join(BASE_DIR, "downloads")
_MAX_FILE_BYTES = 50 * 1024 * 1024  # 50 MB Telegram bot limit
_MAX_IMAGE_BYTES = 12 * 1024 * 1024

_ALLOWED_TIKTOK_SUFFIXES = ("tiktok.com", "tiktokcdn.com", "tiktokv.com", "tikwm.com", "muscdn.com")


def _is_safe_public_url(url: str, allowed_suffixes: tuple = ()) -> bool:
    """Blocks SSRF against localhost, RFC1918, link-local (169.254.169.254), and non-http(s) schemes."""
    try:
        parsed = urllib.parse.urlparse(url)
    except Exception:
        return False
    if parsed.scheme not in ("http", "https") or not parsed.hostname:
        return False
    host = parsed.hostname.lower().rstrip(".")
    if host in ("localhost", "ip6-localhost"):
        return False
    if allowed_suffixes and not any(host == s or host.endswith("." + s) for s in allowed_suffixes):
        return False
    try:
        infos = socket.getaddrinfo(host, None)
        for info in infos:
            ip = ipaddress.ip_address(info[4][0])
            if ip.is_private or ip.is_loopback or ip.is_link_local or ip.is_reserved or ip.is_multicast:
                return False
    except Exception:
        return False
    return True


async def _stream_download(session: aiohttp.ClientSession, url: str, dest_path: str, max_bytes: int) -> None:
    if not await asyncio.to_thread(_is_safe_public_url, url):
        raise ValueError("Blocked unsafe media download URL")
    async with session.get(url, timeout=aiohttp.ClientTimeout(total=45)) as resp:
        if resp.status != 200:
            raise RuntimeError(f"Download HTTP {resp.status}")
        cl = resp.headers.get("Content-Length")
        if cl and cl.isdigit() and int(cl) > max_bytes:
            raise RuntimeError("Media file exceeds 50 MB limit")
        written = 0
        with open(dest_path, "wb") as f:
            async for chunk in resp.content.iter_chunked(65536):
                written += len(chunk)
                if written > max_bytes:
                    raise RuntimeError("Media file exceeds 50 MB limit")
                f.write(chunk)


async def fetch_tiktok_data(url: str):
    """Fetches TikTok video or slideshow via tikwm API with SSRF guards, UUID paths, timeouts, and cleanup."""
    if not await asyncio.to_thread(_is_safe_public_url, url, _ALLOWED_TIKTOK_SUFFIXES):
        raise ValueError("Invalid or unsafe TikTok URL")

    api_url = "https://www.tikwm.com/api/"
    headers = {"User-Agent": "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36"}
    req_id = f"{int(time.time())}_{uuid.uuid4().hex[:8]}"
    created_files: list[str] = []

    try:
        async with aiohttp.ClientSession(headers=headers, timeout=aiohttp.ClientTimeout(total=30)) as session:
            parsed_host = (urllib.parse.urlparse(url).hostname or "").lower()
            if parsed_host in ("vt.tiktok.com", "vm.tiktok.com", "t.tiktok.com"):
                try:
                    async with session.head(url, allow_redirects=True, timeout=aiohttp.ClientTimeout(total=10)) as head_resp:
                        resolved = str(head_resp.url).split("?")[0]
                        if await asyncio.to_thread(_is_safe_public_url, resolved, _ALLOWED_TIKTOK_SUFFIXES):
                            url = resolved
                except Exception:
                    pass

            async with session.get(api_url, params={"url": url}, timeout=aiohttp.ClientTimeout(total=20)) as resp:
                if resp.status != 200:
                    raise RuntimeError(f"TikTok API HTTP {resp.status}")
                data = await resp.json()

            if data.get("code") != 0:
                raise RuntimeError(f"TikTok API Error: {str(data.get('msg', 'Unknown error'))[:160]}")

            post_data = data.get("data") or {}
            title = post_data.get("title", "TikTok Video")
            audio_url = post_data.get("music")
            os.makedirs(DOWNLOADS_DIR, exist_ok=True)

            audio_path = None
            if audio_url:
                audio_path = os.path.join(DOWNLOADS_DIR, f"tiktok_audio_{req_id}.mp3")
                await _stream_download(session, audio_url, audio_path, _MAX_FILE_BYTES)
                created_files.append(audio_path)

            if post_data.get("images"):
                sem = asyncio.Semaphore(4)

                async def _download_img(idx: int, img_u: str) -> str:
                    async with sem:
                        img_p = os.path.join(DOWNLOADS_DIR, f"tiktok_img_{req_id}_{idx}.jpg")
                        await _stream_download(session, img_u, img_p, _MAX_IMAGE_BYTES)
                        created_files.append(img_p)
                        return img_p

                media_paths = await asyncio.gather(*[_download_img(i, u) for i, u in enumerate(post_data["images"])])
                return {
                    "type": "slideshow",
                    "media": list(media_paths),
                    "audio": audio_path,
                    "title": title,
                }

            video_url = post_data.get("play")
            if not video_url:
                raise RuntimeError("No video URL found")

            video_path = os.path.join(DOWNLOADS_DIR, f"tiktok_video_{req_id}.mp4")
            await _stream_download(session, video_url, video_path, _MAX_FILE_BYTES)
            created_files.append(video_path)
            return {
                "type": "video",
                "media": [video_path],
                "audio": audio_path,
                "title": title,
            }
    except Exception:
        for fp in created_files:
            try:
                if os.path.exists(fp):
                    os.remove(fp)
            except Exception:
                pass
        raise
