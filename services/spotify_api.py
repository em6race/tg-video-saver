import re
import html
import logging
import urllib.parse
import aiohttp

logger = logging.getLogger(__name__)
_ALLOWED_SPOTIFY_HOSTS = ("open.spotify.com", "spotify.com", "spotify.link")


def clean_track_title(title: str) -> str:
    """Removes featured artists and track release qualifiers from title for clean searching."""
    t = re.sub(r"[\(\[\{]\s*(?:feat|ft|with)\b.*?[\)\]\}]", "", title, flags=re.IGNORECASE)
    t = re.sub(r"\s*-\s*(?:single|remaster(?:ed)?|bonus track|deluxe|anniversary|radio edit).*", "", t, flags=re.IGNORECASE)
    return re.sub(r"\s+", " ", t).strip()


def _is_spotify_url(url: str) -> bool:
    try:
        parsed = urllib.parse.urlparse(url)
        host = (parsed.hostname or "").lower().rstrip(".")
        return parsed.scheme in ("http", "https") and any(host == h or host.endswith("." + h) for h in _ALLOWED_SPOTIFY_HOSTS)
    except Exception:
        return False


async def get_spotify_track_info(url: str) -> dict:
    headers = {"User-Agent": "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36"}
    result = {
        "title": "Spotify Track",
        "performer": "Unknown Artist",
        "clean_title": "Spotify Track",
        "clean_performer": "",
        "thumbnail_url": None,
        "search_query": "Spotify Track",
        "duration": None,
    }

    if not _is_spotify_url(url):
        return result

    try:
        async with aiohttp.ClientSession(headers=headers, timeout=aiohttp.ClientTimeout(total=10)) as session:
            try:
                async with session.get(url) as resp:
                    if resp.status == 200:
                        raw = await resp.content.read(512 * 1024)  # Cap HTML read at 512 KB
                        html_content = raw.decode("utf-8", "ignore")

                        title_m = re.search(r'<meta property="og:title" content="(.*?)"', html_content)
                        desc_m = re.search(r'<meta property="og:description" content="(.*?)"', html_content)
                        img_m = re.search(r'<meta property="og:image" content="(.*?)"', html_content)
                        dur_m = re.search(r'<meta\s+property="(?:music:duration|og:duration)"\s+content="(\d+)"', html_content)

                        if dur_m:
                            try:
                                result["duration"] = int(dur_m.group(1))
                            except Exception:
                                pass
                        if title_m:
                            result["title"] = html.unescape(title_m.group(1))
                        if desc_m:
                            parts = html.unescape(desc_m.group(1)).split("·")
                            if parts and parts[0].strip():
                                result["performer"] = parts[0].strip()
                        if img_m:
                            result["thumbnail_url"] = html.unescape(img_m.group(1))
            except Exception as get_err:
                logger.debug(f"Error fetching spotify html: {get_err}")

            if result["title"] == "Spotify Track" or not result["thumbnail_url"]:
                try:
                    oembed_url = f"https://open.spotify.com/oembed?url={urllib.parse.quote(url, safe='')}"
                    async with session.get(oembed_url) as oembed_resp:
                        if oembed_resp.status == 200:
                            data = await oembed_resp.json()
                            oembed_title = data.get("title", "")
                            if oembed_title:
                                if " - " in oembed_title:
                                    parts = oembed_title.split(" - ", 1)
                                    if result["performer"] == "Unknown Artist":
                                        result["performer"] = parts[0].strip()
                                    if result["title"] == "Spotify Track":
                                        result["title"] = parts[1].strip()
                                elif result["title"] == "Spotify Track":
                                    result["title"] = oembed_title.strip()
                            if not result["thumbnail_url"] and data.get("thumbnail_url"):
                                result["thumbnail_url"] = data.get("thumbnail_url")
                except Exception as oe_err:
                    logger.debug(f"Error fetching spotify oembed: {oe_err}")

            title_clean = clean_track_title(result["title"]) or result["title"]
            performer_clean = (
                re.split(r"[,&/]", result["performer"])[0].strip()
                if result["performer"] != "Unknown Artist"
                else ""
            )
            result["clean_title"] = title_clean
            result["clean_performer"] = performer_clean
            q = f"{performer_clean} {title_clean}".strip()
            result["search_query"] = q or result["title"]
    except Exception as e:
        logger.warning(f"Error extracting spotify info: {e}")

    return result
