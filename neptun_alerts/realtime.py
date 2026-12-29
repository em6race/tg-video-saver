"""
AlertsDataHub: Unified Real-Time Dual-API Engine.
- NEPTUN WebSocket stream (wss://neptun.in.ua/api/v1/stream) + REST fallback/reconciliation
- NEPTUN /api/v1/messages, /api/v1/sources & GeoJSON local cache (assets/geojson/)
- Smart UkraineAlarm API v3 client (/api/v3/regions 24h, /api/v3/alerts/status -> /api/v3/alerts)
  with separate last_success_ts/last_attempt_ts so stale data NEVER freezes forever!
- SSE pub/sub broadcast fan-out with bounded per-client queues & instant shutdown.
"""

import os
import re
import json
import gzip
import time
import random
import asyncio
import logging
from typing import Any, Dict, List, Optional, Tuple
import aiohttp

from .trajectory import ThreatTrailStore, compute_threat_trajectory

logger = logging.getLogger(__name__)

NEPTUN_BASE = "https://neptun.in.ua"
NEPTUN_WS_URL = "wss://neptun.in.ua/api/v1/stream"
NEPTUN_ALERTS_URL = f"{NEPTUN_BASE}/api/v1/alerts"
NEPTUN_THREATS_URL = f"{NEPTUN_BASE}/api/v1/threats"
NEPTUN_MESSAGES_URL = f"{NEPTUN_BASE}/api/v1/messages"
NEPTUN_SOURCES_URL = f"{NEPTUN_BASE}/api/v1/sources"

UA_BASE = "https://api.ukrainealarm.com/api/v3"
UA_ALERTS_URL = f"{UA_BASE}/alerts"
UA_STATUS_URL = f"{UA_BASE}/alerts/status"
UA_REGIONS_URL = f"{UA_BASE}/regions"
UA_HISTORY_URL = f"{UA_BASE}/alerts/regionHistory"

GEOJSON_URLS = {
    "oblasts": f"{NEPTUN_BASE}/oblasts.geojson",
    "raions": f"{NEPTUN_BASE}/raions.geojson",
    "tot": f"{NEPTUN_BASE}/tot.geojson",
    "oblast-labels": f"{NEPTUN_BASE}/oblast-labels.geojson",
    "cities": f"{NEPTUN_BASE}/cities-0-4.geojson",
}

BASE_DIR = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
GEOJSON_CACHE_DIR = os.path.join(BASE_DIR, "assets", "geojson")

_UA_MAX_STALE_SEC = 180.0
_UA_STATUS_INTERVAL_SEC = 45.0
_UA_REGIONS_TTL_SEC = 86400.0
_NEPTUN_MAX_STALE_SEC = 180.0
_THREAT_STALE_TTL_SEC = 480.0


def _get_ua_api_key() -> str:
    return (os.getenv("UKRAINE_ALARM_API_KEY") or "").strip()


class AlertsDataHub:
    """Single source of truth for NEPTUN realtime + UkraineAlarm v3 official data."""

    def __init__(self) -> None:
        self._session: Optional[aiohttp.ClientSession] = None
        self._running = False
        self._tasks: List[asyncio.Task] = []
        self._update_event = asyncio.Event()

        # NEPTUN state
        self._neptun_alerts: Dict[str, Any] = {}
        self._neptun_alerts_ts: float = 0.0
        self._neptun_threats_map: Dict[str, dict] = {}
        self._neptun_threats_ts: float = 0.0
        self._neptun_seq: int = 0
        self._neptun_ws_status: str = "stopped"
        self._neptun_messages: List[dict] = []
        self._neptun_messages_ts: float = 0.0
        self._neptun_sources: Dict[str, Any] = {}
        self._neptun_sources_ts: float = 0.0
        self._neptun_lock = asyncio.Lock()

        # UkraineAlarm v3 state
        self._ua_alerts: Optional[List[dict]] = None
        self._ua_last_success_ts: float = 0.0
        self._ua_last_attempt_ts: float = 0.0
        self._ua_backoff_until: float = 0.0
        self._ua_action_index: Optional[int] = None
        self._ua_status: str = "idle"
        self._ua_regions_lookup: Dict[str, dict] = {}
        self._ua_regions_ts: float = 0.0
        self._ua_history_cache: Dict[str, Tuple[float, list]] = {}
        self._ua_lock = asyncio.Lock()

        # GeoJSON cache (raw bytes + gzipped bytes)
        self._geojson_bytes: Dict[str, bytes] = {}
        self._geojson_gzip: Dict[str, bytes] = {}
        self._geojson_json: Dict[str, dict] = {}
        self._geojson_lock = asyncio.Lock()

        # Trajectory trail store
        self.trail_store = ThreatTrailStore()

        # SSE Pub/Sub
        self._sse_clients: Dict[int, List[asyncio.Queue]] = {}
        self._last_broadcast_ts: float = 0.0
        self._broadcast_scheduled = False

    def _get_session(self) -> aiohttp.ClientSession:
        if self._session is None or self._session.closed:
            self._session = aiohttp.ClientSession(
                timeout=aiohttp.ClientTimeout(total=15),
                headers={
                    "User-Agent": "Mozilla/5.0 (compatible; TGAlertsBot/2.0; +https://neptun.in.ua)",
                },
            )
        return self._session

    @property
    def update_event(self) -> asyncio.Event:
        return self._update_event

    def get_regions_lookup(self) -> Dict[str, dict]:
        return self._ua_regions_lookup

    def get_api_health(self) -> Dict[str, Any]:
        now = time.time()
        total_sse = sum(len(qs) for qs in self._sse_clients.values())
        neptun_age = round(now - self._neptun_threats_ts, 1) if self._neptun_threats_ts else None
        ua_age = round(now - self._ua_last_success_ts, 1) if self._ua_last_success_ts else None
        return {
            "neptun_ws_status": self._neptun_ws_status,
            "neptun_seq": self._neptun_seq,
            "neptun_threats_count": len(self._neptun_threats_map),
            "neptun_last_ts": self._neptun_threats_ts or None,
            "neptun_age_sec": neptun_age,
            "ua_configured": bool(_get_ua_api_key()),
            "ua_status": self._ua_status,
            "ua_action_index": self._ua_action_index,
            "ua_last_ts": self._ua_last_success_ts or None,
            "ua_age_sec": ua_age,
            "ua_stale": bool(self._ua_last_success_ts == 0 or (now - self._ua_last_success_ts) > _UA_MAX_STALE_SEC),
            "active_sse_clients": total_sse,
            "messages_count": len(self._neptun_messages),
            "server_time": time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime(now)),
        }

    # --- Lifecycle ---

    async def start(self) -> None:
        if self._running:
            return
        self._running = True
        logger.info("Starting AlertsDataHub (NEPTUN WS + UkraineAlarm v3)...")
        # Warm initial data in parallel without blocking startup too long
        try:
            await asyncio.wait_for(
                asyncio.gather(
                    self.fetch_neptun_rest(force=True),
                    self.fetch_ukraine_alarm(force=True),
                    self.fetch_messages(force=True),
                    return_exceptions=True,
                ),
                timeout=12.0,
            )
        except asyncio.TimeoutError:
            logger.warning("AlertsDataHub initial warmup timed out; continuing in background.")

        self._tasks = [
            asyncio.create_task(self._neptun_ws_loop(), name="neptun-ws"),
            asyncio.create_task(self._ua_poll_loop(), name="ukrainealarm-poll"),
            asyncio.create_task(self._aux_poll_loop(), name="neptun-aux-poll"),
        ]

    async def stop(self) -> None:
        self._running = False
        for t in self._tasks:
            t.cancel()
        if self._tasks:
            await asyncio.gather(*self._tasks, return_exceptions=True)
        self._tasks.clear()
        self.close_all_sse_clients()
        if self._session is not None and not self._session.closed:
            await self._session.close()
        self._session = None
        logger.info("AlertsDataHub stopped cleanly.")

    # --- Data Readers ---

    def get_neptun_snapshot(self) -> Tuple[dict, dict]:
        now = time.time()
        alerts = self._neptun_alerts if (self._neptun_alerts_ts and (now - self._neptun_alerts_ts) <= _NEPTUN_MAX_STALE_SEC) else (self._neptun_alerts or {})
        active_threats = [
            t for t in self._neptun_threats_map.values()
            if isinstance(t, dict) and t.get("status", "active") == "active"
        ]
        threats_doc = {
            "seq": self._neptun_seq,
            "serverTime": time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime(self._neptun_threats_ts or now)),
            "threats": active_threats,
        }
        return alerts, threats_doc

    def get_ukraine_alarm_snapshot(self) -> Optional[List[dict]]:
        """
        Returns official UkraineAlarm alerts list ONLY if fresh (<= _UA_MAX_STALE_SEC).
        Returns None when unavailable/stale so evaluator cleanly falls back to NEPTUN!
        """
        if self._ua_alerts is None:
            return None
        if (time.time() - self._ua_last_success_ts) > _UA_MAX_STALE_SEC:
            return None
        return self._ua_alerts

    def get_messages(self) -> List[dict]:
        return list(self._neptun_messages)

    def get_sources(self) -> Dict[str, Any]:
        return dict(self._neptun_sources)

    def build_live_payload(self, user_lat: Optional[float] = None, user_lon: Optional[float] = None) -> Dict[str, Any]:
        alerts, threats_doc = self.get_neptun_snapshot()
        ua = self.get_ukraine_alarm_snapshot()
        now_ms = time.time() * 1000.0
        enriched_threats = []
        for t in (threats_doc.get("threats") or []):
            if not isinstance(t, dict) or t.get("status", "active") != "active":
                continue
            traj = compute_threat_trajectory(
                t,
                now_ms=now_ms,
                trail_store=self.trail_store,
                user_lat=user_lat,
                user_lon=user_lon,
            )
            item = dict(t)
            item["trajectory"] = traj
            item.pop("trail", None)  # already deduplicated inside trajectory.trail
            enriched_threats.append(item)

        return {
            "neptun_alerts": alerts,
            "ua_alerts": ua if ua is not None else [],
            "ua_available": ua is not None,
            "threats": enriched_threats,
            "api_health": self.get_api_health(),
        }

    # --- NEPTUN REST ---

    async def fetch_neptun_rest(self, force: bool = False) -> Tuple[dict, dict]:
        async with self._neptun_lock:
            now = time.time()
            if not force and self._neptun_alerts_ts and (now - self._neptun_alerts_ts) < 5.0:
                return self.get_neptun_snapshot()

            session = self._get_session()
            t_timeout = aiohttp.ClientTimeout(total=10)

            async def _get_json(url: str) -> Optional[dict]:
                try:
                    async with session.get(url, timeout=t_timeout) as r:
                        if r.status == 200:
                            d = await r.json()
                            return d if isinstance(d, dict) else None
                except Exception as exc:
                    logger.debug(f"NEPTUN REST {url} failed: {exc}")
                return None

            alerts_res, threats_res = await asyncio.gather(
                _get_json(NEPTUN_ALERTS_URL),
                _get_json(NEPTUN_THREATS_URL),
            )
            now = time.time()
            changed = False
            # Update alerts and threats INDEPENDENTLY so partial 502 never wipes valid cache!
            if alerts_res is not None:
                self._neptun_alerts = alerts_res
                self._neptun_alerts_ts = now
                changed = True
            if threats_res is not None:
                th_list = threats_res.get("threats") or []
                new_map: Dict[str, dict] = {}
                for t in th_list:
                    if isinstance(t, dict) and t.get("id"):
                        new_map[str(t["id"])] = t
                        self.trail_store.ingest_threat(t, now_ms=now * 1000.0)
                self._neptun_threats_map = new_map
                self._neptun_threats_ts = now
                self._neptun_seq = int(threats_res.get("seq") or self._neptun_seq)
                self.trail_store.prune(set(new_map.keys()), now_ms=now * 1000.0)
                changed = True

            if changed:
                self._notify_update()
            return self.get_neptun_snapshot()

    async def fetch_messages(self, force: bool = False) -> List[dict]:
        now = time.time()
        if not force and (now - self._neptun_messages_ts) < 18.0 and self._neptun_messages:
            return list(self._neptun_messages)
        try:
            session = self._get_session()
            async with session.get(NEPTUN_MESSAGES_URL, timeout=aiohttp.ClientTimeout(total=8)) as r:
                if r.status == 200:
                    data = await r.json()
                    msgs = data.get("messages") if isinstance(data, dict) else None
                    if isinstance(msgs, list):
                        self._neptun_messages = msgs[:120]
                        self._neptun_messages_ts = now
        except Exception as e:
            logger.debug(f"NEPTUN messages fetch failed: {e}")
        return list(self._neptun_messages)

    async def fetch_sources(self, force: bool = False) -> Dict[str, Any]:
        now = time.time()
        if not force and (now - self._neptun_sources_ts) < 21600.0 and self._neptun_sources:
            return dict(self._neptun_sources)
        try:
            session = self._get_session()
            async with session.get(NEPTUN_SOURCES_URL, timeout=aiohttp.ClientTimeout(total=8)) as r:
                if r.status == 200:
                    data = await r.json()
                    if isinstance(data, dict):
                        self._neptun_sources = data
                        self._neptun_sources_ts = now
        except Exception as e:
            logger.debug(f"NEPTUN sources fetch failed: {e}")
        return dict(self._neptun_sources)

    # --- NEPTUN WebSocket ---

    async def _neptun_ws_loop(self) -> None:
        retries = 0
        while self._running:
            self._neptun_ws_status = "connecting" if retries == 0 else "reconnecting"
            try:
                session = self._get_session()
                headers = {
                    "Origin": NEPTUN_BASE,
                    "User-Agent": "Mozilla/5.0 (compatible; TGAlertsBot/2.0; +https://neptun.in.ua)",
                }
                async with session.ws_connect(
                    NEPTUN_WS_URL,
                    headers=headers,
                    heartbeat=25.0,
                    receive_timeout=60.0,
                ) as ws:
                    retries = 0
                    self._neptun_ws_status = "live"
                    logger.info("Connected to NEPTUN WebSocket stream.")
                    # Full REST reconciliation on (re)connect to clear any missed removes
                    await self.fetch_neptun_rest(force=True)

                    async for msg in ws:
                        if not self._running:
                            break
                        if msg.type != aiohttp.WSMsgType.TEXT:
                            if msg.type in (aiohttp.WSMsgType.ERROR, aiohttp.WSMsgType.CLOSED):
                                break
                            continue
                        self._handle_ws_frame(msg.data)
            except asyncio.CancelledError:
                break
            except Exception as e:
                retries += 1
                self._neptun_ws_status = "rest_fallback"
                logger.warning(f"NEPTUN WS disconnected ({e}); retry #{retries} with REST fallback.")
                await self.fetch_neptun_rest(force=True)
                backoff = min(60.0, (2.0 ** min(retries, 5))) + random.uniform(0.2, 1.5)
                try:
                    await asyncio.sleep(backoff)
                except asyncio.CancelledError:
                    break
        self._neptun_ws_status = "stopped"

    def _handle_ws_frame(self, raw: str) -> None:
        try:
            env = json.loads(raw)
        except Exception:
            return
        if not isinstance(env, dict):
            return
        ftype = env.get("type")
        data = env.get("data")
        now = time.time()

        if ftype == "snapshot" and isinstance(data, dict):
            th_list = data.get("threats") or []
            new_map: Dict[str, dict] = {}
            for t in th_list:
                if isinstance(t, dict) and t.get("id"):
                    new_map[str(t["id"])] = t
                    self.trail_store.ingest_threat(t, now_ms=now * 1000.0)
            self._neptun_threats_map = new_map
            self._neptun_threats_ts = now
            self.trail_store.prune(set(new_map.keys()), now_ms=now * 1000.0)
            self._notify_update()
        elif ftype == "upsert" and isinstance(data, dict) and data.get("id"):
            tid = str(data["id"])
            self._neptun_threats_map[tid] = data
            self._neptun_threats_ts = now
            self._neptun_seq += 1
            self.trail_store.ingest_threat(data, now_ms=now * 1000.0)
            self._notify_update()
        elif ftype == "remove" and isinstance(data, dict) and data.get("id"):
            tid = str(data["id"])
            if self._neptun_threats_map.pop(tid, None) is not None:
                self.trail_store.remove(tid)
                self._neptun_threats_ts = now
                self._neptun_seq += 1
                self._notify_update()
        elif ftype == "alerts" and isinstance(data, dict):
            self._neptun_alerts = data
            self._neptun_alerts_ts = now
            self._notify_update()
        elif ftype == "heartbeat":
            self._neptun_threats_ts = now

    async def _aux_poll_loop(self) -> None:
        while self._running:
            try:
                await asyncio.sleep(25.0)
                await self.fetch_messages()
                # If WS is not live, keep REST alerts & threats fresh
                if self._neptun_ws_status != "live":
                    await self.fetch_neptun_rest(force=True)
                # Periodic stale threat sweep
                now = time.time()
                if (now - self._neptun_threats_ts) > _THREAT_STALE_TTL_SEC and self._neptun_threats_map:
                    await self.fetch_neptun_rest(force=True)
                self.trail_store.prune(set(self._neptun_threats_map.keys()), now_ms=now * 1000.0)
                if (now - self._neptun_sources_ts) > 21600.0:
                    await self.fetch_sources()
            except asyncio.CancelledError:
                break
            except Exception as e:
                logger.debug(f"Aux poll loop error: {e}")

    # --- UkraineAlarm API v3 (2-phase status check + stale expiry + 429 backoff) ---

    def _index_ua_regions(self, payload: dict) -> None:
        lookup: Dict[str, dict] = {}
        states = payload.get("states") or []
        for st in states:
            if not isinstance(st, dict):
                continue
            st_id = str(st.get("regionId") or "")
            st_name = str(st.get("regionName") or "")
            if st_id:
                lookup[st_id] = {"name": st_name, "type": "State", "parent_state": st_name, "parent_district": ""}
            for dist in (st.get("regionChildIds") or []):
                if not isinstance(dist, dict):
                    continue
                d_id = str(dist.get("regionId") or "")
                d_name = str(dist.get("regionName") or "")
                if d_id:
                    lookup[d_id] = {"name": d_name, "type": "District", "parent_state": st_name, "parent_district": d_name}
                for comm in (dist.get("regionChildIds") or []):
                    if not isinstance(comm, dict):
                        continue
                    c_id = str(comm.get("regionId") or "")
                    c_name = str(comm.get("regionName") or "")
                    if c_id:
                        lookup[c_id] = {"name": c_name, "type": "Community", "parent_state": st_name, "parent_district": d_name}
        if lookup:
            self._ua_regions_lookup = lookup
            self._ua_regions_ts = time.time()

    async def _ensure_ua_regions(self, api_key: str) -> None:
        if not api_key or (self._ua_regions_ts and (time.time() - self._ua_regions_ts) < _UA_REGIONS_TTL_SEC):
            return
        if time.time() < self._ua_backoff_until:
            return
        try:
            session = self._get_session()
            async with session.get(
                UA_REGIONS_URL,
                headers={"Authorization": api_key, "Accept": "application/json"},
                timeout=aiohttp.ClientTimeout(total=12),
            ) as resp:
                if resp.status == 200:
                    data = await resp.json()
                    if isinstance(data, dict):
                        self._index_ua_regions(data)
                        logger.info(f"Loaded UkraineAlarm regions tree ({len(self._ua_regions_lookup)} entries).")
                elif resp.status == 429:
                    body = await resp.text()
                    self._apply_ua_429_backoff(body, resp.headers.get("Retry-After"))
        except Exception as e:
            logger.debug(f"UkraineAlarm regions fetch error: {e}")

    def _apply_ua_429_backoff(self, body: str, retry_after_hdr: Optional[str]) -> None:
        wait_s = 65.0
        if retry_after_hdr and retry_after_hdr.strip().isdigit():
            wait_s = max(15.0, float(retry_after_hdr.strip()) + 2.0)
        else:
            m = re.search(r"wait\s+(\d+)\s+second", body or "", flags=re.IGNORECASE)
            if m:
                wait_s = max(15.0, float(m.group(1)) + 3.0)
        self._ua_backoff_until = time.time() + wait_s
        self._ua_status = "rate_limited"
        logger.debug(f"UkraineAlarm 429 rate-limit; backing off for {wait_s:.0f}s.")

    async def fetch_ukraine_alarm(self, force: bool = False) -> Optional[List[dict]]:
        api_key = _get_ua_api_key()
        if not api_key:
            self._ua_status = "no_key"
            return None

        async with self._ua_lock:
            now = time.time()
            if now < self._ua_backoff_until:
                return self.get_ukraine_alarm_snapshot()
            if not force and (now - self._ua_last_attempt_ts) < _UA_STATUS_INTERVAL_SEC:
                return self.get_ukraine_alarm_snapshot()

            self._ua_last_attempt_ts = now
            session = self._get_session()
            hdrs = {"Authorization": api_key, "Accept": "application/json"}

            # Ensure region tree cached (24h)
            if not self._ua_regions_lookup or (now - self._ua_regions_ts) >= _UA_REGIONS_TTL_SEC:
                await self._ensure_ua_regions(api_key)
                if time.time() < self._ua_backoff_until:
                    return self.get_ukraine_alarm_snapshot()

            need_full_fetch = force or self._ua_alerts is None or (now - self._ua_last_success_ts) >= 150.0
            if not need_full_fetch:
                try:
                    async with session.get(UA_STATUS_URL, headers=hdrs, timeout=aiohttp.ClientTimeout(total=8)) as sresp:
                        if sresp.status == 200:
                            st = await sresp.json()
                            new_idx = st.get("lastActionIndex") if isinstance(st, dict) else None
                            if new_idx is not None and new_idx == self._ua_action_index:
                                # Nothing changed nationwide -> extend freshness without fetching full list!
                                self._ua_last_success_ts = time.time()
                                self._ua_status = "live"
                                return self._ua_alerts
                            self._ua_action_index = new_idx
                            need_full_fetch = True
                        elif sresp.status == 429:
                            self._apply_ua_429_backoff(await sresp.text(), sresp.headers.get("Retry-After"))
                            return self.get_ukraine_alarm_snapshot()
                        elif sresp.status in (401, 403):
                            self._ua_status = f"auth_error_{sresp.status}"
                            self._ua_backoff_until = time.time() + 300.0
                            return self.get_ukraine_alarm_snapshot()
                except Exception as exc:
                    logger.debug(f"UkraineAlarm status check failed: {exc}")
                    self._ua_status = "error"
                    return self.get_ukraine_alarm_snapshot()

            try:
                async with session.get(UA_ALERTS_URL, headers=hdrs, timeout=aiohttp.ClientTimeout(total=10)) as resp:
                    if resp.status == 200:
                        data = await resp.json()
                        if isinstance(data, list):
                            self._ua_alerts = data
                            self._ua_last_success_ts = time.time()
                            self._ua_status = "live"
                            self._notify_update()
                            return self._ua_alerts
                    elif resp.status == 429:
                        self._apply_ua_429_backoff(await resp.text(), resp.headers.get("Retry-After"))
                    elif resp.status in (401, 403):
                        self._ua_status = f"auth_error_{resp.status}"
                        self._ua_backoff_until = time.time() + 300.0
                    else:
                        self._ua_status = f"http_{resp.status}"
            except Exception as exc:
                self._ua_status = "error"
                logger.warning(f"UkraineAlarm alerts fetch failed: {exc}")

            return self.get_ukraine_alarm_snapshot()

    async def _ua_poll_loop(self) -> None:
        while self._running:
            try:
                await asyncio.sleep(_UA_STATUS_INTERVAL_SEC)
                await self.fetch_ukraine_alarm(force=False)
            except asyncio.CancelledError:
                break
            except Exception as e:
                logger.debug(f"UA poll loop error: {e}")

    async def fetch_region_history(self, region_id: str) -> List[dict]:
        """Fetches official last 25 alerts for a regionId (cached 5 min)."""
        api_key = _get_ua_api_key()
        clean_id = str(region_id or "").strip()
        if not api_key or not clean_id or not clean_id.isdigit():
            return []
        now = time.time()
        cached = self._ua_history_cache.get(clean_id)
        if cached and (now - cached[0]) < 300.0:
            return list(cached[1])
        if now < self._ua_backoff_until:
            return list(cached[1]) if cached else []
        try:
            session = self._get_session()
            async with session.get(
                UA_HISTORY_URL,
                params={"regionId": clean_id},
                headers={"Authorization": api_key, "Accept": "application/json"},
                timeout=aiohttp.ClientTimeout(total=10),
            ) as resp:
                if resp.status == 200:
                    data = await resp.json()
                    if isinstance(data, list) and data:
                        alarms = data[0].get("alarms", []) if isinstance(data[0], dict) else data
                        if isinstance(alarms, list):
                            self._ua_history_cache[clean_id] = (now, alarms[:25])
                            return alarms[:25]
                elif resp.status == 429:
                    self._apply_ua_429_backoff(await resp.text(), resp.headers.get("Retry-After"))
        except Exception as e:
            logger.debug(f"UkraineAlarm regionHistory({clean_id}) failed: {e}")
        return list(cached[1]) if cached else []

    # --- GeoJSON Local Cache ---

    async def get_geojson(self, layer: str) -> Tuple[Optional[bytes], Optional[bytes], Optional[dict]]:
        """Returns (raw_bytes, gzip_bytes, parsed_dict) for a GeoJSON layer."""
        if layer not in GEOJSON_URLS:
            return None, None, None
        if layer in self._geojson_bytes:
            return self._geojson_bytes[layer], self._geojson_gzip[layer], self._geojson_json.get(layer)

        async with self._geojson_lock:
            if layer in self._geojson_bytes:
                return self._geojson_bytes[layer], self._geojson_gzip[layer], self._geojson_json.get(layer)

            os.makedirs(GEOJSON_CACHE_DIR, exist_ok=True)
            cache_path = os.path.join(GEOJSON_CACHE_DIR, f"{layer}.geojson")

            raw: Optional[bytes] = None
            if os.path.isfile(cache_path) and (time.time() - os.path.getmtime(cache_path)) < 86400 * 7:
                try:
                    with open(cache_path, "rb") as f:
                        raw = f.read()
                except OSError:
                    raw = None

            if not raw:
                try:
                    session = self._get_session()
                    async with session.get(GEOJSON_URLS[layer], timeout=aiohttp.ClientTimeout(total=20)) as resp:
                        if resp.status == 200:
                            raw = await resp.read()
                            tmp = f"{cache_path}.tmp"
                            with open(tmp, "wb") as f:
                                f.write(raw)
                            os.replace(tmp, cache_path)
                except Exception as e:
                    logger.warning(f"Failed downloading GeoJSON '{layer}': {e}")
                    # Try stale disk cache if download fails
                    if os.path.isfile(cache_path):
                        with open(cache_path, "rb") as f:
                            raw = f.read()

            if raw:
                try:
                    parsed = json.loads(raw.decode("utf-8"))
                except Exception:
                    return None, None, None
                gz = gzip.compress(raw, compresslevel=6)
                self._geojson_bytes[layer] = raw
                self._geojson_gzip[layer] = gz
                self._geojson_json[layer] = parsed
                return raw, gz, parsed
            return None, None, None

    # --- SSE Fan-out ---

    def register_sse_client(self, user_id: int) -> Optional[asyncio.Queue]:
        qs = self._sse_clients.setdefault(user_id, [])
        if len(qs) >= 3:
            # Drop oldest stream for this user so tabs don't leak indefinitely
            old = qs.pop(0)
            try:
                old.put_nowait(None)
            except Exception:
                pass
        q: asyncio.Queue = asyncio.Queue(maxsize=20)
        qs.append(q)
        return q

    def unregister_sse_client(self, user_id: int, q: asyncio.Queue) -> None:
        qs = self._sse_clients.get(user_id)
        if not qs:
            return
        try:
            qs.remove(q)
        except ValueError:
            pass
        if not qs:
            self._sse_clients.pop(user_id, None)

    def close_all_sse_clients(self) -> None:
        for uid, qs in list(self._sse_clients.items()):
            for q in qs:
                try:
                    q.put_nowait(None)
                except Exception:
                    pass
        self._sse_clients.clear()

    def _notify_update(self) -> None:
        self._update_event.set()
        if not self._sse_clients or self._broadcast_scheduled:
            return
        now = time.time()
        delay = max(0.0, 1.5 - (now - self._last_broadcast_ts))
        self._broadcast_scheduled = True

        async def _debounced():
            try:
                if delay > 0:
                    await asyncio.sleep(delay)
                self._broadcast_sse()
            finally:
                self._broadcast_scheduled = False

        try:
            loop = asyncio.get_running_loop()
            loop.create_task(_debounced())
        except RuntimeError:
            self._broadcast_scheduled = False

    def _broadcast_sse(self) -> None:
        if not self._sse_clients:
            return
        self._last_broadcast_ts = time.time()
        payload = self.build_live_payload()
        raw_bytes = (f"event: live\ndata: {json.dumps(payload, ensure_ascii=False)}\n\n").encode("utf-8")
        for qs in list(self._sse_clients.values()):
            for q in list(qs):
                if q.full():
                    try:
                        q.get_nowait()  # drop oldest
                    except Exception:
                        pass
                try:
                    q.put_nowait(raw_bytes)
                except Exception:
                    pass


# Global singleton hub
data_hub = AlertsDataHub()
