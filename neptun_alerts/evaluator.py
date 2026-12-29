import re
import math
import time
import logging
from typing import Optional, List, Dict, Any

from .models import ThreatItem, AlertStateData
from .districts_map import (
    get_oblast_for_district,
    canonical_district_key,
    canonical_oblast_key,
)
from .geocoding import (
    haversine_km,
    calculate_bearing,
    cross_track_distance_km,
    _heading_to_direction,
    _normalize_apostrophe,
)
from .trajectory import compute_threat_trajectory

logger = logging.getLogger(__name__)

ALERT_TYPE_PRIORITY = {
    "AIR": 1,
    "ARTILLERY": 2,
    "URBAN_FIGHTS": 3,
    "CHEMICAL": 4,
    "NUCLEAR": 5,
}

FAST_TYPES = {
    "missile", "ballistic", "kab", "mig31k", "jet_uav", "jet_drone", "kinzhal",
    "hypersonic", "cruise_missile", "ballistic_missile", "guided_bomb",
    "aviation", "tactical_aviation", "artillery", "mlrs",
}

ESCALATE_RED_TYPES = {
    "ballistic", "ballistic_missile", "hypersonic", "kinzhal",
    "mig31k", "missile", "cruise_missile", "jet_uav", "jet_drone",
    "kab", "guided_bomb", "artillery", "mlrs",
}

_FAST_KEYWORD_RE = re.compile(
    r"(?:ракет|баліст|кинджал|кинжал|авіаційн|реактивн|іскандер|калібр|х-101|х-47|х-59|х-69|\bкаб(?:и|ів|ами|ом)?\b|\bфаб(?:и|ів|ами|ом)?\b|\bград(?:и|ів|ами|ом)?\b|\bрсзв\b)",
    flags=re.IGNORECASE,
)

_DOWN_OR_LOST_RE = re.compile(
    r"(?:збит|знищен|перехоплен|ліквідован|локаційно\s+втрачен|втрачено\s+з\s+радар|припинив\s+існуван|зник\s+з\s+радар)",
    flags=re.IGNORECASE,
)

_SEA_KEYWORDS = ("над морем", "в морі", "чорне море", "азовське море", "акваторі")
_SEA_OBLASTS = ("одеська", "миколаївська", "херсонська", "запорізька", "донецька", "крим", "севастополь")


def _safe_float(val) -> Optional[float]:
    if val is None or val == "":
        return None
    try:
        f = float(val)
        return f if math.isfinite(f) else None
    except (TypeError, ValueError):
        return None


def _clean_threat_explanation(text: str) -> str:
    if not text:
        return "БпЛА"
    cleaned = re.sub(r"\.?\s*Підтверджень:\s*\d+\.?", "", text, flags=re.IGNORECASE).strip()
    cleaned = cleaned.rstrip(".")
    return cleaned if cleaned else "БпЛА"


def _clean_reason(text: str) -> str:
    if not text:
        return ""
    cleaned = re.sub(r"\s*\((?:жовтий|червоний|зелений)\s+рівень\)", "", str(text), flags=re.IGNORECASE)
    return cleaned.strip()


def _format_confidence(conf_raw: str) -> Optional[str]:
    if not conf_raw:
        return None
    c = str(conf_raw).lower().strip()
    if c in ("high", "висока"):
        return "Висока"
    if c in ("medium", "середня"):
        return "Середня"
    if c in ("low", "низька"):
        return "Низька"
    if c in ("unconfirmed", "непідтверджена"):
        return "Непідтверджена"
    return str(conf_raw).capitalize()


def _higher_alert_type(a: str, b: str) -> str:
    au = (a or "AIR").upper()
    bu = (b or "AIR").upper()
    return bu if ALERT_TYPE_PRIORITY.get(bu, 0) > ALERT_TYPE_PRIORITY.get(au, 0) else au


def _match_oblast(user_oblast: str, api_oblast: str) -> bool:
    """Суворе порівняння областей — м. Київ НІКОЛИ не збігається з Київською областю!"""
    u_key = canonical_oblast_key(user_oblast)
    a_key = canonical_oblast_key(api_oblast)
    if not u_key or not a_key:
        return False
    return u_key == a_key


def _match_raion(user_raion: str, api_raion_name: str, api_raion_key: str = "") -> bool:
    """Точне порівняння районів з урахуванням 6 перейменованих районів (БЕЗ substring!)."""
    u_key = canonical_district_key(user_raion)
    if not u_key:
        return False
    n_key = canonical_district_key(api_raion_name)
    k_key = canonical_district_key(api_raion_key) if api_raion_key else ""
    if n_key and u_key == n_key:
        return True
    if k_key and u_key == k_key:
        return True
    return False


def _community_stem_tokens(text: str) -> List[str]:
    s = _normalize_apostrophe(text).lower()
    s = re.sub(
        r"\b(?:територіальна|громада|тг|район|р-н\.?|місто|м\.?|селище|смт\.?|село|с\.?)\b",
        " ",
        s,
    )
    s = re.sub(r"[-–—]", " ", s)
    s = re.sub(r"\s+", " ", s).strip()
    tokens = []
    for tok in s.split():
        if len(tok) <= 2:
            continue
        # Handle common Ukrainian adjective/alternation endings safely
        if tok.endswith(("ська", "цька", "зька", "ської", "цької", "зької")):
            tok = tok[: max(4, len(tok) - 4)]
        elif tok.endswith(("ої", "ій", "их", "ая", "ий", "і")):
            tok = tok[: max(4, len(tok) - 2)]
        tokens.append(tok)
    return tokens


def _match_community(user_text: str, api_comm_name: str) -> bool:
    """
    Зіставляє населений пункт / район із назвою громади (викликати ТІЛЬКИ в межах підтвердженої області!).
    """
    if not user_text or not api_comm_name:
        return False
    u_norm = _normalize_apostrophe(user_text).lower()
    c_norm = _normalize_apostrophe(api_comm_name).lower()
    u_norm = re.sub(r"\b(?:територіальна|громада|тг|район|р-н\.?|місто|м\.?|смт\.?|селище|село|с\.?)\b", "", u_norm).strip()
    c_norm = re.sub(r"\b(?:територіальна|громада|тг|район|р-н\.?|місто|м\.?|смт\.?|селище|село|с\.?)\b", "", c_norm).strip()
    if not u_norm or not c_norm:
        return False
    if u_norm == c_norm:
        return True

    # Handle multi-word compound names: e.g. "біла церква" <-> "білоцерківська", "кривий ріг" <-> "криворізька",
    # "часів яр" <-> "часовоярська", "велика писарівка" <-> "великописарівська"
    u_compact = re.sub(r"[\s\-']+", "", u_norm)
    c_compact = re.sub(r"[\s\-']+", "", c_norm)
    u_tokens = _community_stem_tokens(user_text)
    c_tokens = _community_stem_tokens(api_comm_name)

    if u_tokens and c_tokens:
        if u_tokens == c_tokens:
            return True
        if len(u_tokens) >= 2 and all(ut[:4] in c_compact for ut in u_tokens if len(ut) >= 4):
            return True
        if len(u_tokens) == 1 and len(c_tokens) == 1:
            u0, c0 = u_tokens[0], c_tokens[0]
            min_len = min(len(u0), len(c0))
            if min_len >= 4:
                # Require matching prefix of at least max(4, min_len - 1) to avoid false matches like Бар <-> Барвінків
                prefix = max(4, min_len - 1)
                if u0[:prefix] == c0[:prefix]:
                    return True
            elif u0 == c0:
                return True

    # Special well-known stem alternations (Україна)
    _SPECIAL_PAIRS = (
        ("гуляйпол", "гуляйпіль"),
        ("курахов", "курахів"),
        ("ромн", "ромен"),
        ("лубн", "лубен"),
        ("крив", "криворіз"),
        ("білацерк", "білоцерк"),
        ("часівяр", "часовояр"),
    )
    for p1, p2 in _SPECIAL_PAIRS:
        if (p1 in u_compact and p2 in c_compact) or (p2 in u_compact and p1 in c_compact):
            return True
    return False


def _pick_earliest_iso(candidates: List[str]) -> Optional[str]:
    valid = [str(c).strip() for c in candidates if c and isinstance(c, str)]
    if not valid:
        return None
    return min(valid)


def _evaluate_ukraine_alarm(
    ua_data: Optional[list],
    user_oblast: str,
    user_raion: str,
    user_locality: str,
    regions_lookup: Optional[Dict[str, dict]] = None,
) -> tuple[List[dict], List[dict], List[dict], int]:
    """Parses UkraineAlarm v3 alerts with strict oblast scoping. Returns (exact, oblast_wide, other_raions, active_states_count)."""
    if not ua_data or not isinstance(ua_data, list):
        return [], [], [], 0

    regions_lookup = regions_lookup or {}
    exact: List[dict] = []
    ob_wide: List[dict] = []
    other_r: List[dict] = []
    active_states_count = 0

    for item in ua_data:
        if not isinstance(item, dict):
            continue
        active_alerts = item.get("activeAlerts") or []
        if not active_alerts:
            continue

        r_id = str(item.get("regionId") or "")
        r_type = item.get("regionType") or ""
        r_name = item.get("regionName") or ""
        reg_meta = regions_lookup.get(r_id, {})
        parent_state = reg_meta.get("parent_state") or ""
        parent_district = reg_meta.get("parent_district") or ""

        if r_type == "State":
            active_states_count += 1

        # Active official alert defaults to RED (NEVER downgrade NUCLEAR/CHEMICAL/ARTILLERY/AIR to yellow!)
        item_level = "red"
        saw_only_yellow_levels = True
        has_any_levels = False
        item_reasons: List[str] = []
        item_alert_levels: List[dict] = []
        item_alert_type = "AIR"
        created_at_candidates: List[str] = []

        for alert in active_alerts:
            if not isinstance(alert, dict):
                continue
            a_type = (alert.get("type") or "AIR").upper()
            item_alert_type = _higher_alert_type(item_alert_type, a_type)
            if alert.get("lastUpdate"):
                pass  # fallback only

            lvls = alert.get("activeAlertLevels") or []
            if lvls:
                has_any_levels = True
            for lvl in lvls:
                if not isinstance(lvl, dict):
                    continue
                item_alert_levels.append(lvl)
                lvl_val = (lvl.get("alertLevel") or "").lower().strip()
                if lvl_val == "red" or not lvl_val:
                    saw_only_yellow_levels = False
                elif lvl_val != "yellow":
                    saw_only_yellow_levels = False
                r_text = _clean_reason(lvl.get("reason") or "")
                if r_text and r_text not in item_reasons:
                    item_reasons.append(r_text)
                if lvl.get("createdAt"):
                    created_at_candidates.append(lvl["createdAt"])

        if has_any_levels and saw_only_yellow_levels and item_alert_type == "AIR":
            item_level = "yellow"

        # Prefer earliest createdAt from activeAlertLevels over item.lastUpdate!
        item_since = _pick_earliest_iso(created_at_candidates)
        if not item_since:
            alert_updates = [a.get("lastUpdate") for a in active_alerts if isinstance(a, dict) and a.get("lastUpdate")]
            item_since = _pick_earliest_iso(alert_updates) or item.get("lastUpdate")

        entry = {
            "name": r_name,
            "type": r_type,
            "region_id": r_id,
            "parent_state": parent_state,
            "level": item_level,
            "alert_type": item_alert_type,
            "alert_levels": item_alert_levels,
            "reasons": item_reasons,
            "since": item_since,
            "source": "ukrainealarm",
        }

        if r_type == "State":
            if _match_oblast(user_oblast, r_name):
                ob_wide.append(entry)
        elif r_type == "District":
            # ALWAYS verify oblast so 'Дністровський' never matches 'Білгород-Дністровський'!
            dist_ob = parent_state or get_oblast_for_district(r_name)
            same_ob = _match_oblast(user_oblast, dist_ob) if dist_ob else False
            if same_ob:
                if user_raion and _match_raion(user_raion, r_name):
                    exact.append(entry)
                elif not user_raion:
                    other_r.append(entry)
                else:
                    other_r.append(entry)
        elif r_type == "Community":
            # Strictly require confirmed parent_state == user_oblast (prevents cross-oblast artillery false alarms!)
            if parent_state and not _match_oblast(user_oblast, parent_state):
                continue
            if not parent_state and user_oblast:
                # Without region tree we cannot prove oblast -> skip cross-oblast risky matching
                continue
            if user_raion and parent_district and not _match_raion(user_raion, parent_district):
                continue
            if (user_locality and _match_community(user_locality, r_name)) or (
                not user_locality and user_raion and _match_community(user_raion, r_name)
            ):
                exact.append(entry)

    return exact, ob_wide, other_r, active_states_count


def _evaluate_neptun_alerts(
    alerts_data: Optional[dict],
    user_oblast: str,
    user_raion: str,
) -> tuple[List[dict], List[dict], List[dict], int]:
    """Parses NEPTUN /api/v1/alerts raions & oblasts cleanly."""
    if not alerts_data or not isinstance(alerts_data, dict):
        return [], [], [], 0

    exact: List[dict] = []
    ob_wide: List[dict] = []
    other_r: List[dict] = []
    raions_list = alerts_data.get("raions") or []
    oblasts_list = alerts_data.get("oblasts") or []
    active_oblasts_count = len(oblasts_list)

    is_kyiv_city = canonical_oblast_key(user_oblast) == "м. київ"

    for ob in oblasts_list:
        if not isinstance(ob, dict):
            continue
        ob_name = ob.get("name") or ob.get("oblast") or ob.get("key") or ""
        if _match_oblast(user_oblast, ob_name):
            entry = dict(ob)
            entry.setdefault("level", "red")
            entry.setdefault("alert_type", "AIR")
            entry["source"] = "neptun"
            ob_wide.append(entry)

    for r in raions_list:
        if not isinstance(r, dict):
            continue
        r_ob = r.get("oblast") or get_oblast_for_district(r.get("name") or r.get("key") or "")
        r_name = r.get("name") or ""
        r_key = r.get("key") or ""

        entry = dict(r)
        entry.setdefault("level", "red")
        entry.setdefault("alert_type", "AIR")
        entry["source"] = "neptun"

        if is_kyiv_city:
            if canonical_oblast_key(r_ob) == "м. київ" or canonical_district_key(r_name) == "м. київ":
                exact.append(entry)
            continue

        if _match_oblast(user_oblast, r_ob):
            if user_raion and _match_raion(user_raion, r_name, r_key):
                exact.append(entry)
            else:
                other_r.append(entry)

    return exact, ob_wide, other_r, active_oblasts_count


def _threat_sort_priority(t: ThreatItem) -> tuple:
    t_type = (t.type or "").lower()
    is_crit = t_type in ("ballistic", "ballistic_missile", "hypersonic", "kinzhal", "mig31k")
    is_missile = t_type in ("missile", "cruise_missile", "kab", "guided_bomb", "artillery", "mlrs")
    is_down = bool(_DOWN_OR_LOST_RE.search(t.explanation or ""))
    # Priority bucket (lower = more urgent)
    if is_down or t.advisory:
        bucket = 4
    elif is_crit and t.is_towards_user:
        bucket = 0
    elif is_crit or (is_missile and t.is_towards_user):
        bucket = 1
    elif t.is_towards_user or is_missile:
        bucket = 2
    else:
        bucket = 3
    return (bucket, t.distance_km if t.distance_km is not None else 9999)


def evaluate_user_alert_state(
    sub: dict,
    alerts_data: Optional[dict],
    threats_data: Optional[dict],
    ukraine_alarm_data: Optional[list] = None,
    regions_lookup: Optional[Dict[str, dict]] = None,
    trail_store=None,
) -> dict:
    """
    True Dual-API Fusion Engine:
    - Evaluates UkraineAlarm v3 (official sirens, when fresh/non-None) AND NEPTUN alerts independently.
    - Merges both so yellow NEPTUN alerts are NEVER hidden behind Crimea/stale UA data.
    - Runs Anomaly Guard if one source blasts >=22 oblasts while the other is calm with 0 missiles.
    - Evaluates active NEPTUN threats with CPA corridor, spherical trajectory & ETA range.
    """
    sub = sub or {}
    user_oblast = sub.get("oblast") or ""
    user_raion = sub.get("raion") or ""
    user_locality = sub.get("locality") or ""
    user_lat = _safe_float(sub.get("lat"))
    user_lon = _safe_float(sub.get("lon"))
    uav_radius_km = max(20, min(200, int(sub.get("uav_radius_km") or 110)))
    missile_radius_km = max(50, min(300, int(sub.get("missile_radius_km") or 180)))

    ua_exact, ua_ob, ua_other, ua_states_cnt = _evaluate_ukraine_alarm(
        ukraine_alarm_data, user_oblast, user_raion, user_locality, regions_lookup=regions_lookup
    )
    nep_exact, nep_ob, nep_other, nep_ob_cnt = _evaluate_neptun_alerts(
        alerts_data, user_oblast, user_raion
    )

    ua_has_hit = bool(ua_exact or ua_ob or (not user_raion and ua_other))
    nep_has_hit = bool(nep_exact or nep_ob or (not user_raion and nep_other))

    matched_exact_raions = ua_exact + nep_exact
    matched_oblast_wide = ua_ob + nep_ob
    matched_other_raions_in_oblast = ua_other + nep_other

    sources_active: List[str] = []
    if ua_has_hit:
        sources_active.append("ukrainealarm")
    if nep_has_hit:
        sources_active.append("neptun")

    if ua_has_hit and nep_has_hit:
        source_agreement = "consensus"
    elif ua_has_hit:
        source_agreement = "official_only"
    elif nep_has_hit:
        source_agreement = "neptun_only"
    else:
        source_agreement = "clear"

    level = "green"
    reasons: List[str] = []
    since_candidates: List[str] = []
    matched_names: List[str] = []
    alert_type = "AIR"
    alert_levels: List[dict] = []
    official_reasons: List[str] = []

    primary_alerts = matched_exact_raions + matched_oblast_wide
    for alert in primary_alerts:
        a_level = (alert.get("level") or "red").lower()
        if a_level == "red":
            level = "red"
        elif a_level == "yellow" and level != "red":
            level = "yellow"

        alert_type = _higher_alert_type(alert_type, alert.get("alert_type") or "AIR")

        for lvl in (alert.get("alert_levels") or []):
            if lvl not in alert_levels:
                alert_levels.append(lvl)

        for reason in (alert.get("reasons") or []):
            cleaned_r = _clean_reason(reason)
            if cleaned_r and cleaned_r not in reasons:
                reasons.append(cleaned_r)
            if alert.get("source") == "ukrainealarm" and cleaned_r and cleaned_r not in official_reasons:
                official_reasons.append(cleaned_r)

        if alert.get("since"):
            since_candidates.append(str(alert["since"]))

        r_name = alert.get("name")
        if r_name and r_name not in matched_names:
            matched_names.append(r_name)

    # Other districts in same oblast ONLY when user subscribed to entire oblast (no specific district)
    if not user_raion and matched_other_raions_in_oblast:
        for r in matched_other_raions_in_oblast:
            alert_type = _higher_alert_type(alert_type, r.get("alert_type") or "AIR")
            for lvl in (r.get("alert_levels") or []):
                if lvl not in alert_levels:
                    alert_levels.append(lvl)
            if r.get("source") == "ukrainealarm":
                for reas in (r.get("reasons") or []):
                    cr = _clean_reason(reas)
                    if cr and cr not in official_reasons:
                        official_reasons.append(cr)

        other_red = [r for r in matched_other_raions_in_oblast if (r.get("level") or "red").lower() == "red"]
        other_yellow = [r for r in matched_other_raions_in_oblast if (r.get("level") or "red").lower() == "yellow"]

        target_group = other_red if other_red else other_yellow
        if target_group:
            if other_red:
                level = "red"
            elif level != "red":
                level = "yellow"
            unique_names = []
            unique_reasons = []
            for r in target_group:
                nm = (r.get("name") or "").replace(" район", " р-н")
                if nm and nm not in unique_names:
                    unique_names.append(nm)
                for reas in (r.get("reasons") or []):
                    cr = _clean_reason(reas)
                    if cr and cr not in unique_reasons:
                        unique_reasons.append(cr)
                if r.get("since"):
                    since_candidates.append(str(r["since"]))
                if r.get("name") and r["name"] not in matched_names:
                    matched_names.append(r["name"])

            prefix = "Тривога в області" if other_red else "Підвищена небезпека в області"
            default_reas = "Ракетна або дронова загроза" if other_red else "Дронова небезпека"
            summary_reas = ", ".join(unique_reasons) if unique_reasons else default_reas
            if len(unique_names) <= 2 and unique_names:
                formatted_reason = f"{prefix} ({', '.join(unique_names)}: {summary_reas})"
            else:
                formatted_reason = f"{prefix} ({len(unique_names)} р-н: {summary_reas})"
            if formatted_reason not in reasons:
                reasons.append(formatted_reason)

    since_time = _pick_earliest_iso(since_candidates)

    # --- Active Threats Evaluation (with CPA corridor, trajectory & ETA) ---
    threats_list = (threats_data.get("threats") or []) if isinstance(threats_data, dict) else []
    now_ms = time.time() * 1000.0
    all_nearby_threats: List[ThreatItem] = []
    airborne_fast_count = 0

    u_ob_key = canonical_oblast_key(user_oblast)
    is_sea_oblast = any(so in u_ob_key for so in _SEA_OBLASTS)

    for t in threats_list:
        if not isinstance(t, dict) or t.get("status", "active") != "active":
            continue

        t_type = str(t.get("type") or "unknown").lower().strip()
        raw_expl_orig = t.get("explanationShort") or t.get("title") or ""
        raw_expl_lower = raw_expl_orig.lower()
        is_fast_threat = t_type in FAST_TYPES or bool(_FAST_KEYWORD_RE.search(raw_expl_lower))
        if t_type in ("missile", "cruise_missile", "ballistic", "ballistic_missile", "kinzhal", "mig31k", "hypersonic"):
            airborne_fast_count += 1

        area_only = bool(t.get("areaOnly", False))
        t_region = t.get("region") or ""
        t_lat = _safe_float(t.get("lat"))
        t_lon = _safe_float(t.get("lon"))

        towards_dist_limit = max(missile_radius_km + 20, 200) if is_fast_threat else max(uav_radius_km + 30, 140)
        close_dist_limit = missile_radius_km if is_fast_threat else uav_radius_km

        traj = compute_threat_trajectory(
            t,
            now_ms=now_ms,
            trail_store=trail_store,
            user_lat=user_lat if not area_only else None,
            user_lon=user_lon if not area_only else None,
        )

        dist_km = traj["distance_km"]
        heading_deg: Optional[int] = round(traj["course_deg"]) % 360 if traj["course_deg"] is not None else None
        direction_name = direction_arrow = None
        relative_dir_name = relative_dir_arrow = None
        is_towards_user = bool(traj["is_towards_user"])

        if heading_deg is not None and not area_only:
            direction_name, direction_arrow = _heading_to_direction(heading_deg)

        if user_lat is not None and user_lon is not None and t_lat is not None and t_lon is not None and not area_only:
            try:
                bearing_from_user = calculate_bearing(user_lat, user_lon, t_lat, t_lon)
                relative_dir_name, relative_dir_arrow = _heading_to_direction(bearing_from_user)
            except Exception:
                pass

        in_same_oblast = _match_oblast(user_oblast, t_region)
        # Filter sea-loitering threats out of landlocked oblasts
        if any(w in raw_expl_lower for w in _SEA_KEYWORDS) and not is_sea_oblast:
            in_same_oblast = False

        if dist_km is not None:
            is_close = dist_km <= close_dist_limit
            is_towards = is_towards_user and dist_km <= towards_dist_limit
            is_in_oblast = in_same_oblast and dist_km <= (220 if is_fast_threat else 140)
            should_include = is_close or is_towards or is_in_oblast
        else:
            should_include = in_same_oblast

        if not should_include:
            continue

        cleaned_expl = _clean_threat_explanation(raw_expl_orig or "Зафіксовано ціль")
        locality = t.get("locality") or ""
        region = t.get("region") or ""
        district = t.get("district") or ""

        if locality and _normalize_apostrophe(locality).lower() not in _normalize_apostrophe(cleaned_expl).lower():
            loc_str = locality
            if district and _normalize_apostrophe(district).lower() not in _normalize_apostrophe(cleaned_expl).lower():
                loc_str += f" ({district})"
            if region and _normalize_apostrophe(region).lower() not in _normalize_apostrophe(cleaned_expl).lower():
                loc_str += f", {region}"
            cleaned_expl = f"{cleaned_expl} — {loc_str}"

        conf_raw = t.get("displayConfidence") or t.get("confidenceLevel") or t.get("confidence")
        conf_display = _format_confidence(conf_raw)

        item = ThreatItem(
            id=t.get("id"),
            type=t_type or "unknown",
            title=t.get("title") or "Повітряна ціль",
            explanation=cleaned_expl,
            distance_km=dist_km,
            advisory=bool(t.get("advisory", False)),
            heading=heading_deg,
            direction_name=direction_name,
            direction_arrow=direction_arrow,
            relative_dir_name=relative_dir_name,
            relative_dir_arrow=relative_dir_arrow,
            is_towards_user=is_towards_user,
            confidence=conf_display,
            lat=t_lat,
            lon=t_lon,
            count=max(1, int(t.get("count") or 1)),
            uncertainty_km=_safe_float(t.get("uncertaintyKm")),
            source_count=int(t.get("sourceCount") or 0),
            position_quality=t.get("positionQuality"),
            presumptive_course=bool(t.get("presumptiveCourse", False)),
            area_only=area_only,
            status=str(t.get("status") or "active"),
            eta_min=traj.get("eta_min"),
            eta_range=traj.get("eta_range"),
            speed_kmh=traj.get("speed_kmh"),
            course_source=traj.get("course_source"),
            updated_at=t.get("updatedAt"),
            confirmed_at=t.get("confirmedAt"),
            trail=traj.get("trail") or [],
            region=region,
            locality=locality,
        )
        all_nearby_threats.append(item)

    # Sort by DANGER PRIORITY first (ballistics/missiles + incoming), THEN distance — BEFORE [:5] slice!
    all_nearby_threats.sort(key=_threat_sort_priority)

    # --- Auto-escalation (exclude advisory & downed/lost threats; check ALL incoming threats for fast types!) ---
    active_escalatable = [
        t for t in all_nearby_threats
        if not t.advisory and not _DOWN_OR_LOST_RE.search(t.explanation or "")
    ]
    if level == "green" and active_escalatable:
        towards_threats = [t for t in active_escalatable if t.is_towards_user]
        close_threats = [t for t in active_escalatable if t.distance_km is not None and t.distance_km <= 50]

        if towards_threats:
            fast_incoming = [t for t in towards_threats if (t.type or "").lower() in ESCALATE_RED_TYPES]
            if fast_incoming:
                top_t = fast_incoming[0]
                dist_str = f" (~{top_t.distance_km} км)" if top_t.distance_km is not None else ""
                level = "red"
                reasons.append(f"Швидкісна ціль курсом у ваш бік!{dist_str}")
            else:
                top_t = towards_threats[0]
                dist_str = f" (~{top_t.distance_km} км)" if top_t.distance_km is not None else ""
                level = "yellow"
                reasons.append(f"Ціль рухається у ваш бік!{dist_str}")
        elif close_threats:
            top_t = close_threats[0]
            dist_str = f" (~{top_t.distance_km} км)" if top_t.distance_km is not None else ""
            if (top_t.type or "").lower() in ("ballistic", "ballistic_missile", "kinzhal", "hypersonic") and (top_t.distance_km or 999) <= 5:
                level = "red"
                reasons.append(f"Балістична загроза поруч!{dist_str}")
            else:
                level = "yellow"
                reasons.append(f"Повітряна ціль поруч{dist_str}")

    # --- Anomaly Guard (anti-hack protection) ---
    if ukraine_alarm_data is not None and alerts_data:
        if ua_states_cnt >= 22 and nep_ob_cnt <= 5 and airborne_fast_count == 0 and source_agreement == "official_only":
            source_agreement = "anomaly"
            reasons.append("Розбіжність джерел: перевірте офіційні канали (можливий збій одного API)")
        elif nep_ob_cnt >= 22 and ua_states_cnt <= 5 and airborne_fast_count == 0 and source_agreement == "neptun_only":
            source_agreement = "anomaly"
            reasons.append("Розбіжність джерел: перевірте офіційні канали (можливий збій одного API)")

    # --- Dorozvidka flag ---
    is_dorozvidka = any("дорозвід" in str(r).lower() for r in reasons)
    if not is_dorozvidka:
        is_dorozvidka = any("дорозвід" in (t.explanation or "").lower() for t in all_nearby_threats)

    if level != "green" and not reasons:
        reasons.append("Ракетна або дронова загроза" if level == "red" else "Підвищена небезпека")

    state_obj = AlertStateData(
        active=level in ("red", "yellow"),
        level=level,
        reasons=reasons,
        since=since_time,
        matched_names=matched_names,
        nearby_threats=all_nearby_threats[:5],
        all_nearby_threats=all_nearby_threats,
        is_dorozvidka=is_dorozvidka,
        alert_type=alert_type,
        alert_levels=alert_levels,
        official_reasons=official_reasons,
        sources_active=sources_active,
        source_agreement=source_agreement,
        uav_radius_km=uav_radius_km,
        missile_radius_km=missile_radius_km,
    )
    return state_obj.to_dict()
