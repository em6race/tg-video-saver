import os
import time
import asyncio
import logging
from typing import Optional

from .realtime import data_hub
from .geocoding import search_neptun_settlements

logger = logging.getLogger(__name__)


def get_ukraine_alarm_api_key() -> str:
    """Dynamically reads UKRAINE_ALARM_API_KEY from env (never hardcoded!)."""
    return (os.getenv("UKRAINE_ALARM_API_KEY") or "").strip()


async def fetch_neptun_data(force: bool = False) -> tuple[dict, dict]:
    """
    Повертає актуальні тривоги та загрози NEPTUN зі спільного AlertsDataHub.
    Якщо WebSocket активний і force=False — віддає миттєвий знімок із пам'яті.
    """
    alerts, threats = data_hub.get_neptun_snapshot()
    if not force and (alerts or threats.get("threats")):
        return alerts, threats
    return await data_hub.fetch_neptun_rest(force=force)


async def fetch_ukraine_alarm_data(force: bool = False) -> Optional[list[dict]]:
    """
    Повертає офіційні дані UkraineAlarm API v3 зі спільного AlertsDataHub.
    Повертає None (НЕ застарілий кеш), якщо джерело недоступне/протухло >180с.
    """
    return await data_hub.fetch_ukraine_alarm(force=force)


async def fetch_all_alerts_data(force: bool = False) -> tuple[dict, dict, Optional[list]]:
    """Паралельно отримує дані NEPTUN (тривоги + загрози) та UkraineAlarm API v3."""
    (alerts_data, threats_data), ua_data = await asyncio.gather(
        fetch_neptun_data(force=force),
        fetch_ukraine_alarm_data(force=force),
    )
    return alerts_data, threats_data, ua_data


async def fetch_neptun_settlements(query: str, limit: int = 8) -> list[dict]:
    return await search_neptun_settlements(query, limit=limit)


async def fetch_neptun_messages(force: bool = False) -> list[dict]:
    return await data_hub.fetch_messages(force=force)


def get_regions_lookup() -> dict:
    return data_hub.get_regions_lookup()


__all__ = [
    "get_ukraine_alarm_api_key",
    "fetch_neptun_data",
    "fetch_ukraine_alarm_data",
    "fetch_all_alerts_data",
    "fetch_neptun_settlements",
    "fetch_neptun_messages",
    "get_regions_lookup",
]
