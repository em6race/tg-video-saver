import io
import html
import math
import asyncio
import logging
from datetime import datetime, timezone, timedelta
from typing import Optional, Tuple, Union
from PIL import Image, ImageDraw

try:
    from zoneinfo import ZoneInfo
    KYIV_TZ = ZoneInfo("Europe/Kyiv")
except Exception:
    KYIV_TZ = timezone(timedelta(hours=2))

from .districts_map import canonical_district_key, canonical_oblast_key
from .realtime import data_hub
from .trajectory import compute_threat_trajectory

logger = logging.getLogger(__name__)


def _draw_dashed_line(draw: ImageDraw.ImageDraw, p1: tuple, p2: tuple, fill: tuple, width: int = 2, dash: int = 8, gap: int = 6) -> None:
    x1, y1 = p1
    x2, y2 = p2
    dx, dy = x2 - x1, y2 - y1
    dist = math.hypot(dx, dy)
    if dist < 1:
        return
    ux, uy = dx / dist, dy / dist
    pos = 0.0
    while pos < dist:
        end = min(dist, pos + dash)
        draw.line([(x1 + ux * pos, y1 + uy * pos), (x1 + ux * end, y1 + uy * end)], fill=fill, width=width)
        pos += dash + gap


def _render_map_png_bytes(
    oblasts_geo: dict,
    raions_geo: dict,
    alerts_data: dict,
    threats_data: dict,
    ua_data: Optional[list],
    user_sub: Optional[dict],
) -> Tuple[bytes, int, int, int]:
    """Pure CPU PIL render executed inside asyncio.to_thread() -> returns (png_bytes, red_cnt, yellow_cnt, active_threats)."""
    width, height = 1440, 960
    pad_x, pad_y = 55, 65
    min_lon, max_lon = 22.05, 40.30
    min_lat, max_lat = 44.25, 52.45

    def project(lon: float, lat: float) -> Tuple[float, float]:
        x = pad_x + (lon - min_lon) / (max_lon - min_lon) * (width - 2 * pad_x)
        y = height - pad_y - (lat - min_lat) / (max_lat - min_lat) * (height - 2 * pad_y)
        return (x, y)

    img = Image.new("RGB", (width, height), color=(11, 15, 23))
    draw = ImageDraw.Draw(img, "RGBA")

    raions_list = (alerts_data or {}).get("raions") or []
    oblasts_list = (alerts_data or {}).get("oblasts") or []

    red_raions = {canonical_district_key(r.get("key") or r.get("name") or "") for r in raions_list if isinstance(r, dict) and (r.get("level") or "red") == "red" and (r.get("key") or r.get("name"))}
    yellow_raions = {canonical_district_key(r.get("key") or r.get("name") or "") for r in raions_list if isinstance(r, dict) and (r.get("level") or "") == "yellow" and (r.get("key") or r.get("name"))}
    red_oblasts = {canonical_oblast_key(o.get("key") or o.get("name") or "") for o in oblasts_list if isinstance(o, dict) and (o.get("level") or "red") == "red" and (o.get("key") or o.get("name"))}
    yellow_oblasts = {canonical_oblast_key(o.get("key") or o.get("name") or "") for o in oblasts_list if isinstance(o, dict) and (o.get("level") or "") == "yellow" and (o.get("key") or o.get("name"))}

    # Merge official UkraineAlarm states/districts so /map matches /status
    if isinstance(ua_data, list):
        for item in ua_data:
            if not isinstance(item, dict) or not (item.get("activeAlerts") or []):
                continue
            rt = item.get("regionType")
            rn = item.get("regionName") or ""
            if rt == "State":
                ck = canonical_oblast_key(rn)
                if ck:
                    red_oblasts.add(ck)
            elif rt == "District":
                ck = canonical_district_key(rn)
                if ck:
                    red_raions.add(ck)

    red_raions.discard("")
    yellow_raions.discard("")
    red_oblasts.discard("")
    yellow_oblasts.discard("")

    # 1. Oblast fills
    for feat in (oblasts_geo.get("features") or []):
        props = feat.get("properties") or {}
        ob_key = canonical_oblast_key(props.get("key") or props.get("name") or "")
        fill_col = (24, 33, 46, 255)
        out_col = (42, 55, 76, 255)
        if ob_key in red_oblasts:
            fill_col = (165, 34, 42, 255)
            out_col = (245, 75, 75, 255)
        elif ob_key in yellow_oblasts:
            fill_col = (195, 138, 22, 255)
            out_col = (245, 185, 45, 255)

        geom = feat.get("geometry") or {}
        gtype = geom.get("type")
        coords = geom.get("coordinates") or []
        polys = coords if gtype == "MultiPolygon" else [coords] if gtype == "Polygon" else []
        for poly in polys:
            if poly and poly[0]:
                pts = [project(pt[0], pt[1]) for pt in poly[0]]
                if len(pts) >= 3:
                    draw.polygon(pts, fill=fill_col, outline=out_col)

    # 2. Raion fills
    for feat in (raions_geo.get("features") or []):
        props = feat.get("properties") or {}
        r_key = canonical_district_key(props.get("key") or props.get("name") or "")
        fill_col = None
        out_col = (38, 50, 68, 255)
        if r_key in red_raions:
            fill_col = (188, 38, 45, 255)
            out_col = (255, 85, 85, 255)
        elif r_key in yellow_raions:
            fill_col = (214, 152, 22, 255)
            out_col = (248, 190, 50, 255)

        geom = feat.get("geometry") or {}
        gtype = geom.get("type")
        coords = geom.get("coordinates") or []
        polys = coords if gtype == "MultiPolygon" else [coords] if gtype == "Polygon" else []
        for poly in polys:
            if poly and poly[0]:
                pts = [project(pt[0], pt[1]) for pt in poly[0]]
                if len(pts) >= 3:
                    if fill_col:
                        draw.polygon(pts, fill=fill_col, outline=out_col)
                    else:
                        draw.line(pts, fill=out_col, width=1)

    # 3. Oblast borders
    for feat in (oblasts_geo.get("features") or []):
        geom = feat.get("geometry") or {}
        gtype = geom.get("type")
        coords = geom.get("coordinates") or []
        polys = coords if gtype == "MultiPolygon" else [coords] if gtype == "Polygon" else []
        for poly in polys:
            if poly and poly[0]:
                pts = [project(pt[0], pt[1]) for pt in poly[0]]
                if len(pts) >= 3:
                    draw.line(pts, fill=(88, 112, 148, 255), width=2)

    # 4. Active threats + historical trails + dashed forecast trajectory vectors
    active_threats_count = 0
    for t in ((threats_data or {}).get("threats") or []):
        if not isinstance(t, dict) or t.get("status", "active") != "active":
            continue
        active_threats_count += 1
        if t.get("areaOnly"):
            continue
        try:
            t_lat = float(t["lat"])
            t_lon = float(t["lon"])
        except (KeyError, TypeError, ValueError):
            continue

        traj = compute_threat_trajectory(t, trail_store=data_hub.trail_store)
        t_type = str(t.get("type") or "uav").lower()
        raw_t_title = str(t.get("explanationShort") or t.get("title") or "").lower()

        if t_type in ("mig31k", "kinzhal", "ballistic", "ballistic_missile", "hypersonic") or any(w in raw_t_title for w in ("баліст", "кинжал", "кинджал")):
            marker_col = (255, 30, 70, 255)
        elif t_type in ("missile", "cruise_missile") or "ракет" in raw_t_title:
            marker_col = (226, 56, 79, 255)
        elif t_type in ("kab", "guided_bomb", "aviation", "tactical_aviation") or any(w in raw_t_title for w in ("каб", "фаб", "авіаційн")):
            marker_col = (217, 83, 30, 255)
        elif t_type in ("jet_uav", "jet_drone") or "реактивн" in raw_t_title:
            marker_col = (190, 80, 255, 255)
        elif t_type in ("recon", "recon_uav") or any(w in raw_t_title for w in ("орлан", "zala", "supercam", "розвід")):
            marker_col = (31, 155, 216, 255)
        else:
            marker_col = (240, 130, 14, 255)

        # Draw historical trail
        trail_pts = traj.get("trail") or []
        if len(trail_pts) >= 2:
            t_xy = [project(p[0], p[1]) for p in trail_pts]
            draw.line(t_xy, fill=(marker_col[0], marker_col[1], marker_col[2], 145), width=2)

        # Draw forecast dashed line
        f_pts = traj.get("forecast_line") or []
        if len(f_pts) >= 2:
            for idx in range(len(f_pts) - 1):
                p1 = project(f_pts[idx][0], f_pts[idx][1])
                p2 = project(f_pts[idx + 1][0], f_pts[idx + 1][1])
                _draw_dashed_line(draw, p1, p2, fill=(marker_col[0], marker_col[1], marker_col[2], 200), width=2)

        tx, ty = project(t_lon, t_lat)
        draw.ellipse((tx - 9, ty - 9, tx + 9, ty + 9), outline=marker_col, width=2)
        draw.ellipse((tx - 5, ty - 5, tx + 5, ty + 5), fill=marker_col)

        heading = t.get("heading")
        if heading is not None and not f_pts:
            try:
                rad = math.radians(float(heading))
                draw.line([(tx, ty), (tx + 24 * math.sin(rad), ty - 24 * math.cos(rad))], fill=marker_col, width=3)
            except (TypeError, ValueError):
                pass

    # 5. User pin
    if user_sub and user_sub.get("lat") is not None and user_sub.get("lon") is not None:
        try:
            ux, uy = project(float(user_sub["lon"]), float(user_sub["lat"]))
            draw.ellipse((ux - 11, uy - 11, ux + 11, uy + 11), fill=(0, 220, 130, 255), outline=(255, 255, 255, 255), width=3)
            draw.ellipse((ux - 4, uy - 4, ux + 4, uy + 4), fill=(255, 255, 255, 255))
        except (TypeError, ValueError):
            pass

    # 6. Legend swatches
    legend_items = [
        ((188, 38, 45, 255), (255, 85, 85, 255)),
        ((214, 152, 22, 255), (248, 190, 50, 255)),
        ((24, 33, 46, 255), (88, 112, 148, 255)),
        ((240, 130, 14, 255), (240, 130, 14, 255)),
    ]
    lx, ly = 40, height - 45
    for idx, (f_c, o_c) in enumerate(legend_items):
        bx = lx + idx * 42
        draw.rectangle((bx, ly, bx + 26, ly + 18), fill=f_c, outline=o_c, width=2)

    buf = io.BytesIO()
    img.convert("RGB").save(buf, format="PNG", optimize=True)
    return buf.getvalue(), len(red_raions) + len(red_oblasts), len(yellow_raions) + len(yellow_oblasts), active_threats_count


async def generate_alerts_map_image(
    alerts_data: dict,
    threats_data: dict,
    user_sub: Optional[dict] = None,
    ua_data: Optional[list] = None,
) -> Tuple[io.BytesIO, str]:
    """
    Генерує HD-карту тривог України у пам'яті (io.BytesIO, БЕЗ колізій файлів і GPS-витоків!)
    у фоновому потоці asyncio.to_thread().
    Повертає (png_buffer, html_caption).
    """
    _, _, oblasts_geo = await data_hub.get_geojson("oblasts")
    _, _, raions_geo = await data_hub.get_geojson("raions")

    if not oblasts_geo or not raions_geo:
        raise RuntimeError("Не вдалося завантажити контури GeoJSON для побудови карти.")

    if ua_data is None:
        ua_data = data_hub.get_ukraine_alarm_snapshot()

    png_bytes, red_count, yellow_count, active_threats_count = await asyncio.to_thread(
        _render_map_png_bytes,
        oblasts_geo,
        raions_geo,
        alerts_data or {},
        threats_data or {},
        ua_data,
        user_sub,
    )

    now_str = datetime.now(KYIV_TZ).strftime("%H:%M:%S (%d.%m.%Y)")
    caption_lines = [
        "🗺 <b>Карта повітряних тривог України</b>",
        f"🕒 Станом на: <b>{now_str}</b>\n",
        f"🔴 Червоний рівень (тривога): <b>{red_count}</b> р-н/обл.",
        f"🟡 Жовтий рівень (підвищена небезпека): <b>{yellow_count}</b> р-н/обл.",
        f"🛸 Повітряних цілей у небі: <b>{active_threats_count}</b>",
    ]
    if user_sub and user_sub.get("lat") is not None and user_sub.get("lon") is not None:
        loc_name = user_sub.get("locality") or ""
        ob_name = user_sub.get("oblast") or ""
        short_ob = ob_name.replace(" область", " обл.") if ob_name else ""
        if loc_name and short_ob and loc_name not in short_ob:
            loc_label = f" ({html.escape(loc_name)}, {html.escape(short_ob)})"
        elif loc_name or short_ob:
            loc_label = f" ({html.escape(loc_name or short_ob)})"
        else:
            loc_label = ""
        caption_lines.append(f"🟢 <i>Ваша геопозиція{loc_label} позначена зелено-білою точкою</i>")

    caption_lines.append('\n🔗 <a href="https://neptun.in.ua/">Дані: Карта повітряних тривог — NEPTUN</a> · UkraineAlarm')

    bio = io.BytesIO(png_bytes)
    bio.name = "alerts_map.png"
    return bio, "\n".join(caption_lines)
