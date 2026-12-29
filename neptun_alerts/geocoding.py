import math
import time
import asyncio
import logging
from collections import OrderedDict
from typing import Dict, Tuple, Optional
import aiohttp

logger = logging.getLogger(__name__)

NOMINATIM_URL = "https://nominatim.openstreetmap.org/reverse"
NOMINATIM_SEARCH_URL = "https://nominatim.openstreetmap.org/search"
NEPTUN_SETTLEMENTS_URL = "https://neptun.in.ua/api/v1/settlements"

_MAX_CACHE_SIZE = 500
_NOMINATIM_REVERSE_CACHE: "OrderedDict[Tuple[float, float], dict]" = OrderedDict()
_NOMINATIM_FORWARD_CACHE: "OrderedDict[str, dict]" = OrderedDict()
_NOMINATIM_LOCK = asyncio.Lock()
_LAST_NOMINATIM_CALL = 0.0
_SHARED_SESSION: Optional[aiohttp.ClientSession] = None


def _get_session() -> aiohttp.ClientSession:
    global _SHARED_SESSION
    if _SHARED_SESSION is None or _SHARED_SESSION.closed:
        _SHARED_SESSION = aiohttp.ClientSession(
            timeout=aiohttp.ClientTimeout(total=10),
            headers={
                "User-Agent": "TG-Alerts-Bot/2.0 (https://neptun.in.ua)",
                "Accept-Language": "uk",
            },
        )
    return _SHARED_SESSION


async def close_geocoding_session() -> None:
    global _SHARED_SESSION
    if _SHARED_SESSION is not None and not _SHARED_SESSION.closed:
        await _SHARED_SESSION.close()
    _SHARED_SESSION = None


def _lru_get(cache: OrderedDict, key) -> Optional[dict]:
    if key in cache:
        cache.move_to_end(key)
        return dict(cache[key])
    return None


def _lru_set(cache: OrderedDict, key, value: dict) -> None:
    cache[key] = dict(value)
    cache.move_to_end(key)
    while len(cache) > _MAX_CACHE_SIZE:
        cache.popitem(last=False)


def _normalize_apostrophe(text: str) -> str:
    if not text:
        return ""
    return (
        str(text)
        .replace("’", "'")
        .replace("`", "'")
        .replace("ʼ", "'")
        .replace("‘", "'")
        .replace("´", "'")
        .replace("′", "'")
        .replace("\u00a0", " ")
        .strip()
    )


def haversine_km(lat1: float, lon1: float, lat2: float, lon2: float) -> float:
    """Обчислює відстань у кілометрах між двома точками за формулою гаверсинуса."""
    R = 6371.0
    phi1 = math.radians(lat1)
    phi2 = math.radians(lat2)
    dphi = math.radians(lat2 - lat1)
    dlambda = math.radians(lon2 - lon1)
    a = math.sin(dphi / 2.0) ** 2 + math.cos(phi1) * math.cos(phi2) * math.sin(dlambda / 2.0) ** 2
    a = min(1.0, max(0.0, a))
    c = 2.0 * math.atan2(math.sqrt(a), math.sqrt(1.0 - a))
    return R * c


def destination_point(lat: float, lon: float, bearing_deg: float, dist_km: float) -> tuple[float, float]:
    """Сферична пряма геодезична задача (як NEPTUN.dest): (lat, lon)."""
    if dist_km <= 0.0:
        return float(lat), float(lon)
    R = 6371.0
    ang = dist_km / R
    brng = math.radians(bearing_deg)
    lat1 = math.radians(lat)
    lon1 = math.radians(lon)

    sin_lat2 = math.sin(lat1) * math.cos(ang) + math.cos(lat1) * math.sin(ang) * math.cos(brng)
    sin_lat2 = min(1.0, max(-1.0, sin_lat2))
    lat2 = math.asin(sin_lat2)
    lon2 = lon1 + math.atan2(
        math.sin(brng) * math.sin(ang) * math.cos(lat1),
        math.cos(ang) - math.sin(lat1) * math.sin(lat2),
    )
    return math.degrees(lat2), (math.degrees(lon2) + 540.0) % 360.0 - 180.0


def cross_track_distance_km(dist_km: float, angle_diff_deg: float) -> float:
    """Поперечна відстань промаху (CPA) при прямолінійному русі цілі."""
    return abs(float(dist_km) * math.sin(math.radians(float(angle_diff_deg))))


def calculate_bearing(lat1: float, lon1: float, lat2: float, lon2: float) -> float:
    """Обчислює початковий азимут (в градусах 0-360) від точки 1 до точки 2."""
    r_lat1 = math.radians(lat1)
    r_lat2 = math.radians(lat2)
    d_lon = math.radians(lon2 - lon1)

    y = math.sin(d_lon) * math.cos(r_lat2)
    x = math.cos(r_lat1) * math.sin(r_lat2) - math.sin(r_lat1) * math.cos(r_lat2) * math.cos(d_lon)
    initial_bearing = math.degrees(math.atan2(y, x))
    return (initial_bearing + 360.0) % 360.0


def _heading_to_direction(heading: float) -> tuple[str, str]:
    """Повертає короткий текстовий напрямок (Пн, Пд-Зх тощо) та стрілку за градусом (0-360°)."""
    h = float(heading) % 360.0
    dirs = [
        (337.5, 360.0, "Пн", "⬆️"),
        (0.0, 22.5, "Пн", "⬆️"),
        (22.5, 67.5, "Пн-Сх", "↗️"),
        (67.5, 112.5, "Сх", "➡️"),
        (112.5, 157.5, "Пд-Сх", "↘️"),
        (157.5, 202.5, "Пд", "⬇️"),
        (202.5, 247.5, "Пд-Зх", "↙️"),
        (247.5, 292.5, "Зх", "⬅️"),
        (292.5, 337.5, "Пн-Зх", "↖️"),
    ]
    for low, high, name, arrow in dirs:
        if low <= h < high or (low == 337.5 and h >= 337.5):
            return name, arrow
    return "Пн", "⬆️"


async def _rate_limit_nominatim() -> None:
    global _LAST_NOMINATIM_CALL
    async with _NOMINATIM_LOCK:
        elapsed = time.monotonic() - _LAST_NOMINATIM_CALL
        if elapsed < 1.05:
            await asyncio.sleep(1.05 - elapsed)
        _LAST_NOMINATIM_CALL = time.monotonic()


async def reverse_geocode(lat: float, lon: float) -> dict:
    """Визначає область, район та населений пункт України за координатами GPS."""
    cache_key = (round(float(lat), 4), round(float(lon), 4))
    cached = _lru_get(_NOMINATIM_REVERSE_CACHE, cache_key)
    if cached:
        return cached

    await _rate_limit_nominatim()
    session = _get_session()
    params = {
        "lat": str(lat),
        "lon": str(lon),
        "format": "json",
        "addressdetails": "1",
        "accept-language": "uk",
    }
    async with session.get(NOMINATIM_URL, params=params, timeout=aiohttp.ClientTimeout(total=10)) as resp:
        if resp.status != 200:
            raise RuntimeError(f"Nominatim status {resp.status}")
        data = await resp.json()

    addr = data.get("address", {}) or {}
    country_code = (addr.get("country_code") or "").lower().strip()
    country_name = addr.get("country") or ""
    is_ukraine = (country_code == "ua") or ("укра" in country_name.lower())

    state = _normalize_apostrophe(addr.get("state", ""))
    county = _normalize_apostrophe(
        addr.get("county", "") or addr.get("state_district", "") or addr.get("district", "")
    )
    locality = _normalize_apostrophe(
        addr.get("city", "")
        or addr.get("town", "")
        or addr.get("village", "")
        or addr.get("hamlet", "")
        or addr.get("municipality", "")
    )

    if locality == "Київ" or state in ("Київ", "місто Київ", "м. Київ"):
        oblast = "м. Київ"
        if not county:
            county = "Київ"
    elif locality == "Севастополь" or state in ("Севастополь", "місто Севастополь", "м. Севастополь"):
        oblast = "Автономна Республіка Крим"
        county = "Севастополь"
    else:
        oblast = state

    result = {
        "oblast": oblast or "Невідома область",
        "raion": county or "",
        "locality": locality or "",
        "is_ukraine": is_ukraine,
        "country_name": country_name,
        "lat": float(lat),
        "lon": float(lon),
    }
    _lru_set(_NOMINATIM_REVERSE_CACHE, cache_key, result)
    return dict(result)


async def search_neptun_settlements(query: str, limit: int = 8) -> list[dict]:
    """Швидкий автопошук населених пунктів України через NEPTUN /api/v1/settlements."""
    clean = _normalize_apostrophe(query)
    if len(clean) < 2:
        return []
    try:
        session = _get_session()
        async with session.get(
            NEPTUN_SETTLEMENTS_URL,
            params={"q": clean},
            timeout=aiohttp.ClientTimeout(total=6),
        ) as resp:
            if resp.status != 200:
                return []
            data = await resp.json()
            if not isinstance(data, list):
                return []
            out = []
            for item in data[:limit]:
                if not isinstance(item, dict):
                    continue
                lat = item.get("a")
                lon = item.get("g")
                name = _normalize_apostrophe(item.get("n", ""))
                oblast = _normalize_apostrophe(item.get("o", ""))
                if name and isinstance(lat, (int, float)) and isinstance(lon, (int, float)):
                    out.append({
                        "locality": name,
                        "oblast": oblast,
                        "raion": _normalize_apostrophe(item.get("r", "")),
                        "lat": float(lat),
                        "lon": float(lon),
                        "is_ukraine": True,
                        "source": "neptun",
                    })
            return out
    except Exception as e:
        logger.debug(f"NEPTUN settlements search failed for '{clean}': {e}")
        return []


async def forward_geocode(query: str) -> Optional[dict]:
    """
    Знаходить координати, область, район та населений пункт.
    Спочатку шукає у швидкому NEPTUN /api/v1/settlements, потім фолбек на Nominatim.
    """
    clean_query = _normalize_apostrophe(query)
    if not clean_query:
        return None

    cache_key = clean_query.lower()
    cached = _lru_get(_NOMINATIM_FORWARD_CACHE, cache_key)
    if cached:
        return cached

    # Fast Nominatim fallback skipped when NEPTUN exact match gives lat/lon/oblast;
    # enrich raion via reverse_geocode only if exact single hit and missing raion.
    neptun_hits = await search_neptun_settlements(clean_query, limit=3)
    if neptun_hits:
        best = neptun_hits[0]
        if best["locality"].lower() == cache_key or len(neptun_hits) == 1:
            result = {
                "oblast": best["oblast"] or "Невідома область",
                "raion": best.get("raion", ""),
                "locality": best["locality"],
                "is_ukraine": True,
                "country_name": "Україна",
                "lat": best["lat"],
                "lon": best["lon"],
            }
            if not result["raion"]:
                try:
                    rev = await reverse_geocode(best["lat"], best["lon"])
                    if rev.get("raion"):
                        result["raion"] = rev["raion"]
                    if rev.get("oblast") and rev["oblast"] != "Невідома область":
                        result["oblast"] = rev["oblast"]
                except Exception:
                    pass
            _lru_set(_NOMINATIM_FORWARD_CACHE, cache_key, result)
            return dict(result)

    await _rate_limit_nominatim()
    session = _get_session()
    params = {
        "q": clean_query,
        "countrycodes": "ua",
        "format": "json",
        "addressdetails": "1",
        "accept-language": "uk",
        "limit": "1",
    }
    try:
        async with session.get(NOMINATIM_SEARCH_URL, params=params, timeout=aiohttp.ClientTimeout(total=10)) as resp:
            if resp.status != 200:
                return None
            data = await resp.json()
            if not data:
                return None
            item = data[0]

        addr = item.get("address", {}) or {}
        country_code = (addr.get("country_code") or "").lower().strip()
        country_name = addr.get("country") or ""
        is_ukraine = (country_code == "ua") or ("укра" in country_name.lower())

        state = _normalize_apostrophe(addr.get("state", ""))
        county = _normalize_apostrophe(
            addr.get("county", "") or addr.get("district", "") or addr.get("state_district", "")
        )
        locality = _normalize_apostrophe(
            addr.get("city", "")
            or addr.get("town", "")
            or addr.get("village", "")
            or addr.get("hamlet", "")
            or addr.get("municipality", "")
            or clean_query
        )

        if locality == "Київ" or state in ("Київ", "місто Київ", "м. Київ"):
            oblast = "м. Київ"
            if not county:
                county = "Київ"
        else:
            oblast = state

        lat = float(item["lat"]) if "lat" in item else None
        lon = float(item["lon"]) if "lon" in item else None

        result = {
            "oblast": oblast or "Невідома область",
            "raion": county or "",
            "locality": locality or clean_query,
            "is_ukraine": is_ukraine,
            "country_name": country_name,
            "lat": lat,
            "lon": lon,
        }
        _lru_set(_NOMINATIM_FORWARD_CACHE, cache_key, result)
        return dict(result)
    except Exception as e:
        logger.warning(f"Failed to forward geocode '{clean_query}': {e}")
        return None
