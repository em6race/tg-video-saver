"""
3-Layer Threat Trajectory & Dead-Reckoning Engine (NEPTUN SDK-calibrated).
- Layer 1: Historical trail (NEPTUN trail + local ThreatTrailStore with jump filtering)
- Layer 2: Live dead-reckoning position with strict TTL cap
- Layer 3: Forecast dashed line (+5/+10/+15 min), geodesic cone polygon & personal ETA range
Strictly disabled for areaOnly threats and avoids fake ETA on ballistic/MiG-31K/advisory.
"""

import math
import time
from datetime import datetime, timezone
from typing import Dict, List, Optional, Tuple

from .geocoding import haversine_km, calculate_bearing, destination_point, cross_track_distance_km

# Default cruise speeds (km/h) calibrated for Ukrainian air defense threats
DEFAULT_SPEED_KMH = {
    "uav": 180.0,
    "fpv": 140.0,
    "shahed": 180.0,
    "drone": 170.0,
    "jet_uav": 480.0,
    "jet_drone": 480.0,
    "recon": 120.0,
    "recon_uav": 120.0,
    "missile": 850.0,
    "cruise_missile": 850.0,
    "kab": 750.0,
    "guided_bomb": 750.0,
    "ballistic": 4200.0,
    "ballistic_missile": 4200.0,
    "hypersonic": 4200.0,
    "kinzhal": 4200.0,
    "mig31k": 1200.0,
}

# Max realistic speed (km/h) used by trail anomaly filter to reject OSINT teleport glitches
MAX_TRAIL_SPEED_KMH = {
    "uav": 320.0,
    "fpv": 220.0,
    "shahed": 320.0,
    "drone": 320.0,
    "jet_uav": 700.0,
    "recon": 240.0,
    "missile": 1250.0,
    "cruise_missile": 1250.0,
    "kab": 1100.0,
    "ballistic": 8500.0,
    "mig31k": 2800.0,
}

# Hard TTL caps (minutes) for live dead-reckoning position extrapolation
DEAD_RECKON_CAP_MIN = {
    "uav": 3.0,
    "fpv": 2.5,
    "shahed": 3.0,
    "jet_uav": 1.5,
    "recon": 3.0,
    "missile": 1.0,
    "cruise_missile": 1.0,
    "kab": 1.0,
}

# Forecast dashed trajectory horizons (minutes ahead)
FORECAST_STEPS_MIN = {
    "uav": [5, 10, 15],
    "fpv": [5, 10],
    "shahed": [5, 10, 15],
    "jet_uav": [3, 6, 10],
    "recon": [5, 10],
    "missile": [3, 6, 10],
    "cruise_missile": [3, 6, 10],
    "kab": [2, 4],
}

TYPE_META = {
    "uav": {"label": "БпЛА / Шахед", "hex": "#f0820e", "severity": 2},
    "fpv": {"label": "FPV / БпЛА", "hex": "#f0820e", "severity": 2},
    "jet_uav": {"label": "Реактивний БпЛА", "hex": "#a855f7", "severity": 3},
    "missile": {"label": "Крилата ракета", "hex": "#e2384f", "severity": 3},
    "cruise_missile": {"label": "Крилата ракета", "hex": "#e2384f", "severity": 3},
    "ballistic": {"label": "Балістика", "hex": "#b21e6b", "severity": 3},
    "kinzhal": {"label": "Кинджал", "hex": "#b21e6b", "severity": 3},
    "kab": {"label": "КАБ", "hex": "#d9531e", "severity": 2},
    "mig31k": {"label": "МіГ-31К / Авіація", "hex": "#7c4dff", "severity": 3},
    "recon": {"label": "Розвід-БпЛА", "hex": "#1f9bd8", "severity": 1},
    "artillery": {"label": "Артобстріл", "hex": "#f97316", "severity": 3},
    "unknown": {"label": "Повітряна ціль", "hex": "#6b7790", "severity": 1},
}

_DIRECTIONAL_FORECAST_TYPES = {"uav", "fpv", "shahed", "drone", "jet_uav", "jet_drone", "missile", "cruise_missile", "kab", "guided_bomb", "recon", "recon_uav"}
_NO_DEAD_RECKON_TYPES = {"mig31k", "ballistic", "ballistic_missile", "hypersonic", "kinzhal", "artillery", "mlrs", "unknown"}


def _safe_float(val) -> Optional[float]:
    if val is None or val == "":
        return None
    try:
        f = float(val)
        return f if math.isfinite(f) else None
    except (TypeError, ValueError):
        return None


def _parse_ts_ms(raw: Optional[str]) -> Optional[float]:
    if not raw or not isinstance(raw, str):
        return None
    try:
        dt = datetime.fromisoformat(raw.strip().replace("Z", "+00:00"))
        if dt.tzinfo is None:
            dt = dt.replace(tzinfo=timezone.utc)
        return dt.timestamp() * 1000.0
    except Exception:
        return None


def _normalize_type(t_raw: Optional[str], title: str = "") -> str:
    t = str(t_raw or "unknown").lower().strip()
    low = (title or "").lower()
    if t in ("uav", "shahed", "drone") and "реактивн" in low:
        return "jet_uav"
    if t in ("uav", "shahed", "drone") and any(w in low for w in ("орлан", "zala", "supercam", "розвід")):
        return "recon"
    if t == "cruise_missile":
        return "missile"
    if t in ("ballistic_missile", "hypersonic"):
        return "ballistic"
    if t == "guided_bomb":
        return "kab"
    if t == "jet_drone":
        return "jet_uav"
    if t == "recon_uav":
        return "recon"
    if t == "shahed":
        return "uav"
    return t


class ThreatTrailStore:
    """In-memory trail history store with jump filtering, TTL eviction, and de-duplication."""

    def __init__(self, max_points: int = 35, ttl_sec: float = 2100.0, min_move_km: float = 0.4):
        self.max_points = max_points
        self.ttl_ms = ttl_sec * 1000.0
        self.min_move_km = min_move_km
        self._trails: Dict[str, List[dict]] = {}

    def ingest_threat(self, threat: dict, now_ms: Optional[float] = None) -> List[dict]:
        """Merges official threat trail + latest point into bounded clean trail."""
        tid = str(threat.get("id") or "").strip()
        if not tid or threat.get("areaOnly"):
            return []
        now = now_ms if now_ms is not None else time.time() * 1000.0
        t_type = _normalize_type(threat.get("type"), threat.get("explanationShort") or threat.get("title") or "")
        max_spd = MAX_TRAIL_SPEED_KMH.get(t_type, 900.0)

        candidates: List[dict] = []
        existing = self._trails.get(tid, [])
        candidates.extend(existing)

        raw_trail = threat.get("trail")
        if isinstance(raw_trail, list):
            for pt in raw_trail:
                if not isinstance(pt, dict):
                    continue
                plat = _safe_float(pt.get("lat"))
                plon = _safe_float(pt.get("lon"))
                if plat is None or plon is None or not (-90 <= plat <= 90 and -180 <= plon <= 180):
                    continue
                pts_ms = _parse_ts_ms(pt.get("t")) or now
                candidates.append({"lat": plat, "lon": plon, "ts": pts_ms, "t": pt.get("t") or ""})

        cur_lat = _safe_float(threat.get("lat"))
        cur_lon = _safe_float(threat.get("lon"))
        if cur_lat is not None and cur_lon is not None and (-90 <= cur_lat <= 90 and -180 <= cur_lon <= 180):
            cur_ts = _parse_ts_ms(threat.get("updatedAt") or threat.get("confirmedAt")) or now
            candidates.append({
                "lat": cur_lat,
                "lon": cur_lon,
                "ts": cur_ts,
                "t": threat.get("updatedAt") or threat.get("confirmedAt") or "",
            })

        # Filter expired points & sort chronologically
        cutoff = now - self.ttl_ms
        candidates = [p for p in candidates if p["ts"] >= cutoff]
        candidates.sort(key=lambda p: p["ts"])

        # Deduplicate and reject teleport jumps
        cleaned: List[dict] = []
        for pt in candidates:
            if not cleaned:
                cleaned.append(pt)
                continue
            prev = cleaned[-1]
            dt_sec = max(0.0, (pt["ts"] - prev["ts"]) / 1000.0)
            dist = haversine_km(prev["lat"], prev["lon"], pt["lat"], pt["lon"])
            if dist < self.min_move_km and dt_sec < 60.0:
                continue
            if dt_sec > 0.5:
                speed = dist / (dt_sec / 3600.0)
                if (dist > 80.0 and dt_sec < 30.0) or (speed > max_spd and dist > 25.0):
                    # Impossible jump (ID reuse or bad OSINT fix) -> reset segment
                    cleaned = [pt]
                    continue
            cleaned.append(pt)

        if len(cleaned) > self.max_points:
            cleaned = cleaned[-self.max_points:]
        self._trails[tid] = cleaned
        return cleaned

    def remove(self, threat_id: str) -> None:
        self._trails.pop(str(threat_id), None)

    def prune(self, active_ids: set[str], now_ms: Optional[float] = None) -> None:
        now = now_ms if now_ms is not None else time.time() * 1000.0
        cutoff = now - self.ttl_ms
        for tid in list(self._trails.keys()):
            pts = [p for p in self._trails[tid] if p["ts"] >= cutoff]
            if not pts or (tid not in active_ids and (now - pts[-1]["ts"]) > 300_000):
                self._trails.pop(tid, None)
            else:
                self._trails[tid] = pts


def _estimate_vector_from_trail(trail: List[dict], t_type: str) -> Tuple[Optional[float], Optional[float]]:
    """Estimates (bearing_deg, speed_kmh) from recent clean trail points."""
    if len(trail) < 2:
        return None, None
    window = trail[-4:]
    p0, p1 = window[0], window[-1]
    dt_hr = (p1["ts"] - p0["ts"]) / 3_600_000.0
    if dt_hr <= 0.005:  # < 18 sec too noisy
        return None, None
    dist = haversine_km(p0["lat"], p0["lon"], p1["lat"], p1["lon"])
    if dist < 2.0:
        return None, None
    bearing = calculate_bearing(p0["lat"], p0["lon"], p1["lat"], p1["lon"])
    spd = dist / dt_hr
    max_spd = MAX_TRAIL_SPEED_KMH.get(t_type, 850.0)
    min_spd = 40.0 if t_type in ("uav", "recon", "fpv") else 120.0
    if spd < min_spd or spd > max_spd:
        return bearing, DEFAULT_SPEED_KMH.get(t_type, 180.0)
    return bearing, round(spd, 1)


def _build_cone_polygon(lat: float, lon: float, bearing: float, max_dist_km: float, half_angle_deg: float) -> List[List[float]]:
    """Builds a closed geodesic cone polygon [[lon, lat], ...] suitable for GeoJSON Polygon."""
    ring = [[round(lon, 5), round(lat, 5)]]
    steps = 10
    start_a = bearing - half_angle_deg
    end_a = bearing + half_angle_deg
    for i in range(steps + 1):
        a = start_a + (end_a - start_a) * (i / steps)
        dlat, dlon = destination_point(lat, lon, a % 360.0, max_dist_km)
        ring.append([round(dlon, 5), round(dlat, 5)])
    ring.append(ring[0])
    return ring


def compute_threat_trajectory(
    threat: dict,
    now_ms: Optional[float] = None,
    trail_store: Optional[ThreatTrailStore] = None,
    user_lat: Optional[float] = None,
    user_lon: Optional[float] = None,
) -> dict:
    """
    Computes 3-layer trajectory data for a single threat:
    - trail: [[lon, lat, ts_ms], ...]
    - predicted_pos: {lat, lon, heading, flying, stale, age_min, dist_km}
    - forecast_line: [[lon, lat, min_ahead], ...]
    - forecast_cone: [[lon, lat], ...] (GeoJSON polygon ring)
    - eta_min / eta_range (only if heading intersects user CPA corridor)
    """
    now = now_ms if now_ms is not None else time.time() * 1000.0
    area_only = bool(threat.get("areaOnly", False))
    lat = _safe_float(threat.get("lat"))
    lon = _safe_float(threat.get("lon"))

    if area_only or lat is None or lon is None or not (-90 <= lat <= 90 and -180 <= lon <= 180):
        return {
            "enabled": False,
            "area_only": True,
            "trail": [],
            "predicted_pos": None,
            "forecast_line": [],
            "forecast_cone": [],
            "speed_kmh": None,
            "course_deg": None,
            "course_source": "none",
            "eta_min": None,
            "eta_range": None,
            "is_towards_user": False,
            "distance_km": None,
        }

    t_type = _normalize_type(threat.get("type"), threat.get("explanationShort") or threat.get("title") or "")
    advisory = bool(threat.get("advisory", False))
    presumptive = bool(threat.get("presumptiveCourse", False))

    if trail_store is not None:
        trail_pts = trail_store.ingest_threat(threat, now_ms=now)
    else:
        raw_trail = threat.get("trail") or []
        trail_pts = []
        for pt in raw_trail:
            if isinstance(pt, dict):
                plat, plon = _safe_float(pt.get("lat")), _safe_float(pt.get("lon"))
                if plat is not None and plon is not None:
                    trail_pts.append({"lat": plat, "lon": plon, "ts": _parse_ts_ms(pt.get("t")) or now})

    # Determine bearing & speed priority: velocity -> trail -> heading
    course_deg: Optional[float] = None
    speed_kmh: Optional[float] = None
    course_source = "none"

    vel = threat.get("velocity")
    if isinstance(vel, dict):
        vb = _safe_float(vel.get("bearingDeg"))
        vs = _safe_float(vel.get("speedKmh"))
        if vb is not None and vs is not None and vs > 0:
            course_deg = vb % 360.0
            speed_kmh = vs
            course_source = "velocity"

    if course_deg is None:
        tb, ts = _estimate_vector_from_trail(trail_pts, t_type)
        if tb is not None:
            course_deg = tb % 360.0
            speed_kmh = ts or DEFAULT_SPEED_KMH.get(t_type, 180.0)
            course_source = "trail"

    if course_deg is None:
        hb = _safe_float(threat.get("heading"))
        if hb is not None:
            course_deg = hb % 360.0
            speed_kmh = DEFAULT_SPEED_KMH.get(t_type, 180.0)
            course_source = "presumptive" if presumptive else "heading"

    # Layer 2: Dead-reckoning with strict TTL cap
    anchor_ms = _parse_ts_ms(threat.get("confirmedAt") or threat.get("updatedAt")) or now
    age_min = max(0.0, (now - anchor_ms) / 60_000.0)
    cap_min = DEAD_RECKON_CAP_MIN.get(t_type, 0.0)
    stale = age_min > 7.0

    pred_lat, pred_lon = lat, lon
    moved_km = 0.0
    flying = False
    if (
        not advisory
        and t_type not in _NO_DEAD_RECKON_TYPES
        and cap_min > 0
        and course_deg is not None
        and speed_kmh is not None
        and threat.get("status", "active") == "active"
        and age_min > 0
    ):
        eff_min = min(age_min, cap_min)
        moved_km = min(30.0, speed_kmh * (eff_min / 60.0))
        pred_lat, pred_lon = destination_point(lat, lon, course_deg, moved_km)
        flying = age_min <= cap_min and moved_km > 0.05

    # Layer 3: Forecast dashed line + geodesic cone
    forecast_line: List[List[float]] = []
    forecast_cone: List[List[float]] = []
    steps = FORECAST_STEPS_MIN.get(t_type, [])

    if (
        not advisory
        and t_type in _DIRECTIONAL_FORECAST_TYPES
        and course_deg is not None
        and speed_kmh is not None
        and steps
        and not stale
    ):
        forecast_line.append([round(pred_lon, 5), round(pred_lat, 5), 0])
        for m in steps:
            d_km = speed_kmh * (m / 60.0)
            flat, flon = destination_point(pred_lat, pred_lon, course_deg, d_km)
            forecast_line.append([round(flon, 5), round(flat, 5), m])
        max_km = speed_kmh * (steps[-1] / 60.0)
        base_half = 12.0 if course_source in ("velocity", "trail") else (22.0 if course_source == "presumptive" else 16.0)
        half_angle = min(30.0, base_half + min(6.0, age_min * 1.2))
        forecast_cone = _build_cone_polygon(pred_lat, pred_lon, course_deg, max_km, half_angle)
    elif t_type in ("mig31k", "ballistic") and course_deg is not None and not stale:
        # Vector arrow only (no fake ETA / misleading cone)
        dlat, dlon = destination_point(pred_lat, pred_lon, course_deg, 60.0)
        forecast_line = [[round(pred_lon, 5), round(pred_lat, 5), 0], [round(dlon, 5), round(dlat, 5), 0]]

    # Personal distance, CPA corridor & ETA range
    dist_km: Optional[int] = None
    is_towards_user = False
    eta_min: Optional[int] = None
    eta_range: Optional[str] = None

    ulat = _safe_float(user_lat)
    ulon = _safe_float(user_lon)
    if ulat is not None and ulon is not None:
        raw_dist = haversine_km(ulat, ulon, pred_lat, pred_lon)
        dist_km = round(raw_dist)
        if raw_dist <= 5.0 and not advisory:
            is_towards_user = True
            if speed_kmh and t_type not in ("mig31k", "ballistic"):
                eta_min = 1
                eta_range = "~1–2 хв"
        elif course_deg is not None and not advisory:
            bearing_to_user = calculate_bearing(pred_lat, pred_lon, ulat, ulon)
            angle_diff = abs((course_deg - bearing_to_user + 180.0) % 360.0 - 180.0)
            is_fast = t_type in ("missile", "ballistic", "kab", "jet_uav", "mig31k")
            dist_limit = 220.0 if is_fast else 160.0
            corridor_km = 45.0 if is_fast else 35.0
            cpa = cross_track_distance_km(raw_dist, angle_diff)
            if angle_diff <= 45.0 and cpa <= corridor_km and raw_dist <= dist_limit:
                is_towards_user = True
                if speed_kmh and speed_kmh > 0 and t_type in _DIRECTIONAL_FORECAST_TYPES:
                    raw_eta = (raw_dist / speed_kmh) * 60.0
                    eta_min = max(1, round(raw_eta))
                    lo = max(1, round(raw_eta * 0.85))
                    hi = max(lo + 1, round(raw_eta * 1.15))
                    eta_range = f"~{lo}–{hi} хв"

    return {
        "enabled": True,
        "area_only": False,
        "trail": [[round(p["lon"], 5), round(p["lat"], 5), int(p["ts"])] for p in trail_pts],
        "predicted_pos": {
            "lat": round(pred_lat, 5),
            "lon": round(pred_lon, 5),
            "heading": round(course_deg, 1) if course_deg is not None else None,
            "flying": flying,
            "stale": stale,
            "age_min": round(age_min, 1),
            "dist_km": round(moved_km, 2),
        },
        "forecast_line": forecast_line,
        "forecast_cone": forecast_cone,
        "speed_kmh": round(speed_kmh, 1) if speed_kmh is not None else None,
        "course_deg": round(course_deg, 1) if course_deg is not None else None,
        "course_source": course_source,
        "eta_min": eta_min,
        "eta_range": eta_range,
        "is_towards_user": is_towards_user,
        "distance_km": dist_km,
    }
