import html
from datetime import datetime, timezone, timedelta
from typing import Optional

try:
    from zoneinfo import ZoneInfo
    KYIV_TZ = ZoneInfo("Europe/Kyiv")
except Exception:
    KYIV_TZ = timezone(timedelta(hours=2))

from .evaluator import _clean_reason

CUSTOM_EMOJIS = {
    "alert_red": ("5343853332509243087", "🚨"),
    "alert_yellow": ("5344060457307094045", "⚠️"),
    "shield_green": ("5343624711400077475", "🟢"),
    "siren": ("5237802734475820637", "📢"),
    "pin": ("5240472408837601851", "📍"),
    "radar": ("5442668495491837532", "📡"),
    "trident": ("5344036285231151054", "🔱"),
    "flag_ua": ("5202137240150486571", "🇺🇦"),
    "lightning": ("5217852946393346015", "⚡"),
    "burst": ("5217800771130632659", "💥"),
    "shahed": ("5201712313266119903", "🛵"),
    "drone_recon": ("5237922680027496419", "🛸"),
    "missile_cruise": ("5393250541654530016", "🚀"),
    "missile_ballistic": ("5409320320706303601", "☄️"),
    "missile_kinzhal": ("5264948654363393239", "🚀"),
    "plane_mig31": ("5406623811388851062", "✈️"),
    "plane_su34": ("5377781031527006892", "✈️"),
    "plane_bomber": ("5373091455520750612", "✈️"),
    "bomb_kab": ("5471895550372634802", "💣"),
    "target_unknown": ("5264711486269317317", "⚠️"),
    "air_defense_patriot": ("5289486657223934256", "🛡️"),
    "air_defense_gepard": ("5287674730780835511", "⚡"),
}

PUTIN_STATUS_PHRASE = "На жаль, ще ні."
PUTIN_STATUS_PHRASES = [PUTIN_STATUS_PHRASE]


def get_daily_putin_phrase(target_date=None) -> str:
    return PUTIN_STATUS_PHRASE


def e(key: str) -> str:
    item = CUSTOM_EMOJIS.get(key)
    if not item:
        return ""
    cid, fb = item
    return f'<tg-emoji emoji-id="{cid}">{fb}</tg-emoji>'


def _parse_iso_to_kyiv(iso_str: Optional[str]) -> Optional[datetime]:
    if not iso_str or not isinstance(iso_str, str):
        return None
    try:
        dt = datetime.fromisoformat(iso_str.strip().replace("Z", "+00:00"))
        if dt.tzinfo is None:
            dt = dt.replace(tzinfo=timezone.utc)
        return dt.astimezone(KYIV_TZ)
    except Exception:
        return None


def _format_kyiv_time(iso_str: Optional[str] = None) -> str:
    dt = _parse_iso_to_kyiv(iso_str)
    if dt is not None:
        return dt.strftime("%H:%M (%d.%m)")
    return datetime.now(KYIV_TZ).strftime("%H:%M")


def _format_alert_time_and_duration(iso_str: Optional[str] = None) -> str:
    now_dt = datetime.now(KYIV_TZ)
    start_dt = _parse_iso_to_kyiv(iso_str)
    if start_dt is None:
        return now_dt.strftime("%H:%M")

    diff_sec = max(0, int((now_dt - start_dt).total_seconds()))
    hours = diff_sec // 3600
    minutes = (diff_sec % 3600) // 60

    if hours > 0:
        dur_str = f"{hours} год {minutes} хв"
    elif minutes > 0:
        dur_str = f"{minutes} хв"
    else:
        dur_str = "&lt; 1 хв"

    return f"{dur_str} (з {start_dt.strftime('%H:%M')})"


def _get_threat_status_badge(threat: dict) -> tuple[str, str]:
    """
    Визначає статус цілі (збито, падає, локаційно втрачено, вибух, спостереження, ППО).
    ВАЖЛИВО: advisory=True означає 'спостереження', а НЕ 'робота ППО'!
    """
    expl = (threat.get("explanation") or "").lower()
    t_status = (threat.get("status") or "").lower()

    if any(w in expl for w in ("збит", "знищен", "перехоплен", "ліквідован")) or t_status in ("down", "destroyed", "intercepted"):
        return ("🎯 <b>[ЗБИТО]</b> ", e("burst"))

    if any(w in expl for w in ("падає", "падают", "падінн", "знижуєт", "втрачає висоту", "низька висота")):
        return ("⚠️ ⬇️ <b>[ПАДАЄ / ЗНИЖУЄТЬСЯ]</b> ", e("lightning"))

    if any(w in expl for w in ("локаційно втрачен", "втрачено з радар", "припинив існуван", "зник з радар")):
        return ("💨 <b>[ЛОКАЦІЙНО ВТРАЧЕНО]</b> ", e("target_unknown"))

    if any(w in expl for w in ("детонац", "вибух")):
        return ("💥 <b>[ВИБУХ]</b> ", e("burst"))

    if any(w in expl for w in ("працює ппо", "робота ппо", "вогонь ппо")):
        return ("⚡ <b>[РОБОТА ППО]</b> ", e("air_defense_gepard"))

    if threat.get("advisory"):
        return ("👁️ <b>[СПОСТЕРЕЖЕННЯ]</b> ", e("radar"))

    return ("", "")


def make_threat_signature(state: dict) -> tuple:
    """Сигнатура суттєвих змін стану (включно з alert_type, alert_levels і бейджами статусів)."""
    level = state.get("level", "green")
    alert_type = (state.get("alert_type") or "AIR").upper()
    reasons = tuple(sorted(str(r) for r in (state.get("reasons") or [])))
    lvl_reasons = tuple(sorted(
        ((al.get("alertLevel") or "").lower(), (al.get("reason") or "").strip())
        for al in (state.get("alert_levels") or [])
        if isinstance(al, dict)
    ))
    threats = tuple(sorted(
        (
            str(t.get("id") or ""),
            str(t.get("type") or ""),
            bool(t.get("is_towards_user", False)),
            _get_threat_status_badge(t)[0],
            int(t.get("count") or 1),
        )
        for t in (state.get("nearby_threats") or [])
    ))
    return (level, alert_type, reasons, lvl_reasons, threats)


def _get_threat_emoji(threat: dict) -> str:
    t_type = (threat.get("type") or "").lower()
    expl = (threat.get("explanation") or "").lower()

    if t_type == "mig31k" or any(w in expl for w in ("міг-31", "міг31", "миг-31")):
        return e("plane_mig31")
    if any(w in expl for w in ("ту-95", "ту-22", "ту-160", "стратег")):
        return e("plane_bomber")
    if t_type in ("kab", "guided_bomb") or any(w in expl for w in ("каб", "фаб", "бомб")):
        return e("bomb_kab")
    if t_type == "kinzhal" or any(w in expl for w in ("кинжал", "кинджал")):
        return e("missile_kinzhal")
    if t_type in ("ballistic", "ballistic_missile", "hypersonic") or any(w in expl for w in ("баліст", "іскандер-м", "іскандер")):
        return e("missile_ballistic")
    if t_type in ("artillery", "mlrs", "grad") or any(w in expl for w in ("артобстріл", "рсзв")):
        return e("burst")
    if t_type in ("recon", "recon_uav") or any(w in expl for w in ("розвід", "supercam", "zala", "орлан")):
        return e("drone_recon")
    if t_type in ("shahed", "drone", "uav", "fpv", "jet_uav", "jet_drone") or any(w in expl for w in ("шахед", "shahed", "мопед", "дрон", "бпла")):
        return e("shahed")
    if t_type in ("missile", "cruise", "cruise_missile") or any(w in expl for w in ("ракет", "калібр", "х-101", "х-59", "х-69")):
        return e("missile_cruise")
    if t_type in ("aviation", "plane", "tactical_aviation") or any(w in expl for w in ("су-34", "су-35", "авіац", "борт")):
        return e("plane_su34")
    if "ппо" in expl:
        return e("air_defense_gepard")
    return e("target_unknown")


def _get_reason_emoji(reasons_str: str, level: str) -> str:
    r_lower = (reasons_str or "").lower()
    if any(w in r_lower for w in ("міг-31", "міг31")):
        return e("plane_mig31")
    if any(w in r_lower for w in ("баліст", "іскандер")):
        return e("missile_ballistic")
    if any(w in r_lower for w in ("кинжал", "кинджал")):
        return e("missile_kinzhal")
    if any(w in r_lower for w in ("каб", "фаб", "бомб")):
        return e("bomb_kab")
    if any(w in r_lower for w in ("шахед", "shahed", "бпла", "дрон")):
        return e("shahed")
    if "ракет" in r_lower:
        return e("missile_cruise")
    if "авіац" in r_lower:
        return e("plane_su34")
    return e("alert_red") if level == "red" else e("alert_yellow")


def _format_source_badge(state: dict) -> str:
    agreement = state.get("source_agreement") or "clear"
    if agreement == "consensus":
        return "✅ <i>Офіційно (Stfalcon) + NEPTUN</i>"
    if agreement == "official_only":
        return "🛡️ <i>Офіційно (UkraineAlarm)</i>"
    if agreement == "neptun_only":
        return "📡 <i>Радар NEPTUN</i>"
    if agreement == "anomaly":
        return "⚠️ <i>Розбіжність джерел — перевірте офіційні канали</i>"
    return ""


def format_alert_message(
    sub: Optional[dict],
    state: dict,
    is_manual_check: bool = False,
    prev_level: Optional[str] = None,
    prev_alert_type: Optional[str] = None,
    location_badge: Optional[str] = None,
) -> str:
    """Формує повідомлення тривоги в HTML з підтримкою всіх типів, ×count, ETA та Dual-API."""
    sub = sub or {}
    oblast = sub.get("oblast") or "Невідома область"
    raion = sub.get("raion") or ""
    locality = sub.get("locality") or ""

    loc_parts = [p for p in (locality, raion, oblast) if p]
    unique_loc = []
    for p in loc_parts:
        p_clean = p.replace(" область", " обл.").replace(" район", " р-н")
        if p_clean not in unique_loc:
            unique_loc.append(p_clean)
    loc_display = html.escape(", ".join(unique_loc) or oblast)
    if location_badge:
        loc_display = f"{html.escape(location_badge)} — {loc_display}"

    level = state.get("level", "green")
    reasons = state.get("reasons") or []
    threats = state.get("nearby_threats") or []
    duration_str = _format_alert_time_and_duration(state.get("since"))
    uav_radius_km = int(state.get("uav_radius_km") or sub.get("uav_radius_km") or 110)

    cleaned_reasons = []
    for r in reasons:
        cr = _clean_reason(r)
        if cr and cr not in cleaned_reasons:
            cleaned_reasons.append(cr)

    raw_reasons_str = ", ".join(cleaned_reasons) if cleaned_reasons else (
        "Ракетна або дронова загроза" if level == "red" else "Підвищена небезпека"
    )
    reasons_display = html.escape(raw_reasons_str)
    reason_icon = _get_reason_emoji(raw_reasons_str, level)

    lines = []
    alert_type = (state.get("alert_type") or "AIR").upper()
    alert_levels = state.get("alert_levels") or []

    # 1. Header
    if level == "red":
        if alert_type == "NUCLEAR":
            lines.append("☢️ <b>РАДІАЦІЙНА НЕБЕЗПЕКА! (Червоний рівень)</b>")
            lines.append(f"{e('pin')} <b>Локація:</b> {loc_display}")
            lines.append(f"🕒 <b>Триває:</b> {duration_str}")
        elif alert_type == "CHEMICAL":
            lines.append("☣️ <b>ХІМІЧНА НЕБЕЗПЕКА! (Червоний рівень)</b>")
            lines.append(f"{e('pin')} <b>Локація:</b> {loc_display}")
            lines.append(f"🕒 <b>Триває:</b> {duration_str}")
        elif alert_type == "URBAN_FIGHTS":
            lines.append("⚔️ <b>ВУЛИЧНІ БОЇ! (Червоний рівень)</b>")
            lines.append(f"{e('pin')} <b>Локація:</b> {loc_display}")
            lines.append(f"🕒 <b>Триває:</b> {duration_str}")
        elif alert_type == "ARTILLERY":
            if prev_level == "yellow" and not is_manual_check:
                lines.append(f"{e('lightning')} {e('burst')} <b>УВАГА! ЕСКАЛАЦІЯ: ЗАГРОЗА АРТИЛЕРІЙСЬКОГО ОБСТРІЛУ!</b>")
            else:
                lines.append(f"{e('burst')} <b>ЗАГРОЗА АРТИЛЕРІЙСЬКОГО ОБСТРІЛУ! (Червоний рівень)</b>")
            lines.append(f"{e('pin')} <b>Локація:</b> {loc_display}")
            lines.append("💥 <b>Небезпека:</b> Артилерійський обстріл громади")
            lines.append(f"🕒 <b>Обстріл триває:</b> {duration_str}")
        else:
            if prev_level == "yellow" and not is_manual_check:
                lines.append(f"{e('lightning')} {e('alert_red')} <b>УВАГА! РІВЕНЬ ЗАГРОЗИ ПІДВИЩЕНО ДО ЧЕРВОНОГО!</b>")
            else:
                lines.append(f"{e('alert_red')} <b>ПОВІТРЯНА ТРИВОГА! (Червоний рівень)</b>")
            lines.append(f"{e('pin')} <b>Локація:</b> {loc_display}")
            lines.append(f"{reason_icon} <b>Причина:</b> {reasons_display}")
            lines.append(f"🕒 <b>Тривога триває:</b> {duration_str}")
    elif level == "yellow":
        if alert_type == "NUCLEAR":
            lines.append("☢️ <b>ПІДВИЩЕНА РАДІАЦІЙНА НЕБЕЗПЕКА! (Жовтий рівень)</b>")
        elif alert_type == "CHEMICAL":
            lines.append("☣️ <b>ПІДВИЩЕНА ХІМІЧНА НЕБЕЗПЕКА! (Жовтий рівень)</b>")
        elif alert_type == "URBAN_FIGHTS":
            lines.append("⚔️ <b>ЗАГРОЗА ВУЛИЧНИХ БОЇВ! (Жовтий рівень)</b>")
        elif alert_type == "ARTILLERY":
            lines.append(f"{e('alert_yellow')} <b>ПІДВИЩЕНА НЕБЕЗПЕКА АРТОБСТРІЛУ! (Жовтий рівень)</b>")
        elif prev_level == "red" and not is_manual_check:
            lines.append(f"{e('alert_yellow')} <b>Рівень загрози знижено до ЖОВТОГО (Дронова небезпека)</b>")
        else:
            lines.append(f"{e('alert_yellow')} <b>ПІДВИЩЕНА НЕБЕЗПЕКА! (Жовтий рівень)</b>")
        lines.append(f"{e('pin')} <b>Локація:</b> {loc_display}")
        lines.append(f"{reason_icon} <b>Причина:</b> {reasons_display}")
        lines.append(f"🕒 <b>Загроза триває:</b> {duration_str}")
    else:
        cleared_type = (prev_alert_type or alert_type or "AIR").upper()
        if is_manual_check:
            lines.append(f"{e('shield_green')} <b>Наразі у вашому районі СПОКІЙНО (Тривоги немає)</b>")
            lines.append(f"{e('pin')} <b>Локація:</b> {loc_display}")
            if not threats:
                lines.append(f"{e('radar')} <b>Радар:</b> Прямих загроз чи цілей у радіусі спостереження не виявлено.")
        else:
            clear_titles = {
                "NUCLEAR": "ВІДБІЙ РАДІАЦІЙНОЇ НЕБЕЗПЕКИ!",
                "CHEMICAL": "ВІДБІЙ ХІМІЧНОЇ НЕБЕЗПЕКИ!",
                "URBAN_FIGHTS": "ВІДБІЙ ЗАГРОЗИ ВУЛИЧНИХ БОЇВ!",
                "ARTILLERY": "ВІДБІЙ ЗАГРОЗИ АРТИЛЕРІЙСЬКОГО ОБСТРІЛУ!",
            }
            lines.append(f"{e('shield_green')} <b>{clear_titles.get(cleared_type, 'ВІДБІЙ ПОВІТРЯНОЇ ТРИВОГИ!')}</b>")
            lines.append(f"{e('pin')} <b>Локація:</b> {loc_display}")
            lines.append(f"🕒 <b>Час відбою:</b> {_format_kyiv_time()}")
            lines.append(f"\n{e('trident')} {e('flag_ua')} <i>Небезпека минула. Дякуємо силам оборони!</i>")

    # 1.1 Official UkraineAlarm levels (with proper dedup set!)
    if alert_levels and level in ("red", "yellow"):
        seen_reasons: set[str] = set()
        lvl_items = []
        for al in alert_levels:
            if not isinstance(al, dict):
                continue
            lvl_name = (al.get("alertLevel") or "").lower()
            lvl_reas = (al.get("reason") or "").strip()
            if lvl_reas and lvl_reas not in seen_reasons:
                seen_reasons.add(lvl_reas)
                l_icon = "🔴" if lvl_name == "red" else "🟡"
                lvl_items.append(f"{l_icon} <i>{html.escape(lvl_reas)}</i>")
        if lvl_items:
            lines.append("⚡ <b>Офіційний статус:</b> " + " | ".join(lvl_items))

    # 1.2 Dual-API agreement badge
    src_badge = _format_source_badge(state)
    if src_badge and level in ("red", "yellow"):
        lines.append(f"🔗 {src_badge}")

    # 2. Nearby threats
    has_coords = sub.get("lat") is not None and sub.get("lon") is not None
    if threats:
        if has_coords:
            lines.append(f"\n{e('radar')} <b>Зафіксовані цілі поруч (радіус ~{uav_radius_km} км):</b>")
        else:
            lines.append(f"\n{e('radar')} <b>Зафіксовані цілі в області:</b>")
        for t in threats:
            dist_str = f" <i>(~{t['distance_km']} км)</i>" if t.get("distance_km") is not None else ""
            cnt = int(t.get("count") or 1)
            cnt_str = f" <code>×{cnt}</code>" if cnt > 1 else ""
            eta_str = f" · ⏱ <b>{html.escape(t['eta_range'])}</b>" if t.get("eta_range") else ""
            towards_tag = " ⚠️ <b>у ваш бік!</b>" if t.get("is_towards_user") else ""

            rel_arrow = t.get("relative_dir_arrow") or ""
            rel_name = t.get("relative_dir_name") or ""
            dir_arrow = t.get("direction_arrow") or ""
            dir_name = t.get("direction_name") or ""

            dir_str = ""
            if rel_name and dir_name:
                dir_str = f"  ↳ {rel_arrow} {rel_name} (курс {dir_arrow} {dir_name})"
            elif rel_name:
                dir_str = f"  ↳ {rel_arrow} {rel_name}"
            elif dir_name:
                dir_str = f"  ↳ курс {dir_arrow} {dir_name}"

            clean_expl = html.escape(t.get("explanation") or "Повітряна ціль")
            badge, override_icon = _get_threat_status_badge(t)
            t_icon = override_icon or _get_threat_emoji(t)

            lines.append(f"\n• {t_icon} {badge}<b>{clean_expl}</b>{cnt_str}{dist_str}{towards_tag}{eta_str}")
            if dir_str:
                lines.append(f"  {html.escape(dir_str)}")
    elif level in ("red", "yellow"):
        if has_coords:
            lines.append(f"\n{e('radar')} <b>Радар:</b> <i>Прямих цілей у вашому радіусі (~{uav_radius_km} км) наразі не виявлено (триває дорозвідка або загроза на підльоті).</i>")
        else:
            lines.append(f"\n{e('radar')} <b>Радар:</b> <i>Прямих цілей у вашій області наразі не виявлено (триває дорозвідка або загроза на підльоті).</i>")

    # 3. Safety advisory
    has_ballistics = any(
        ((t.get("type") or "").lower() in ("ballistic", "ballistic_missile", "hypersonic", "mig31k", "kinzhal"))
        or any(w in (t.get("explanation") or "").lower() for w in ("баліст", "кинжал", "кинджал", "саваслейка"))
        for t in threats
    ) or any(w in raw_reasons_str.lower() for w in ("баліст", "кинжал", "кинджал"))

    if level == "red":
        if has_ballistics:
            lines.append(
                f"\n{e('air_defense_patriot')} {e('burst')} <b>УВАГА: Загроза балістики/гіперзвуку! Можлива активна робота ППО!</b> "
                "Перебувайте в укриттях через критично високу швидкість цілей! 🙏"
            )
        else:
            lines.append(
                f"\n{e('air_defense_gepard')} <b>УВАГА: Можлива робота ППО!</b> "
                "Будь ласка, перебувайте в укриттях або дотримуйтесь правила двох стін! 🙏"
            )
    elif level == "yellow":
        lines.append("\n⚠️ <i>Будь ласка, будьте уважні та стежте за оновленнями ситуації!</i>")

    putin_enabled = sub.get("putin_check_enabled", True) if sub else True
    if putin_enabled:
        kyiv_now = datetime.now(KYIV_TZ)
        kyiv_today = kyiv_now.strftime("%d.%m.%Y")
        daily_phrase = get_daily_putin_phrase(kyiv_now)
        lines.append(f"\n☠️ <i>{kyiv_today}. Чи здох путін? {html.escape(daily_phrase)}</i>")

    now_time = datetime.now(KYIV_TZ).strftime("%H:%M:%S")
    lines.append(f'\n⏱ <b>Оновлено:</b> {now_time} | <a href="https://neptun.in.ua/">NEPTUN</a> · UkraineAlarm')
    return "\n".join(lines)


def _format_duration_human(seconds: int) -> str:
    sec = max(0, int(seconds or 0))
    hours = sec // 3600
    minutes = (sec % 3600) // 60
    if hours > 0 and minutes > 0:
        return f"{hours} год {minutes} хв"
    if hours > 0:
        return f"{hours} год"
    if minutes > 0:
        return f"{minutes} хв"
    return "&lt; 1 хв"


def format_alerts_history_message(sub: Optional[dict], records: list, stats: dict) -> str:
    sub = sub or {}
    stats = stats or {}
    oblast = sub.get("oblast") or "Невідома область"
    raion = sub.get("raion") or ""
    locality = sub.get("locality") or ""

    loc_parts = [p for p in (locality, raion, oblast) if p]
    unique_loc = []
    for p in loc_parts:
        p_clean = p.replace(" область", " обл.").replace(" район", " р-н")
        if p_clean not in unique_loc:
            unique_loc.append(p_clean)
    loc_display = html.escape(", ".join(unique_loc) or oblast)

    lines = [
        "📜 <b>Історія останніх тривог та статистика</b>",
        f"{e('pin')} <b>Локація:</b> {loc_display}\n",
    ]

    if not records:
        lines.append("ℹ️ <i>Зафіксованих тривог у журналі поки немає.</i>")
        lines.append("<i>Бот автоматично зберігатиме тривоги, коли вони почнуться та завершаться!</i>")
    else:
        type_labels = {
            "NUCLEAR": "☢️ Радіаційна загроза",
            "CHEMICAL": "☣️ Хімічна загроза",
            "URBAN_FIGHTS": "⚔️ Вуличні бої",
            "ARTILLERY": "💥 Артобстріл",
            "AIR": "🚨 Повітряна тривога",
        }
        for i, rec in enumerate(records, 1):
            dur_sec = int(rec.get("duration_seconds") or 0)
            dur_text = _format_duration_human(dur_sec)
            a_type = (rec.get("alert_type") or "AIR").upper()
            lvl = (rec.get("max_level") or "red").lower()
            lvl_icon = "🔴" if lvl == "red" else "🟡"
            type_label = type_labels.get(a_type, "🚨 Повітряна тривога")

            start_str = rec.get("started_at") or ""
            end_str = rec.get("ended_at") or ""
            time_range = html.escape(f"{start_str} — {end_str}" if start_str and end_str else (start_str or "—"))

            lines.append(f"<b>{i}.</b> {lvl_icon} <b>{type_label}</b>")
            lines.append(f"   • 🕒 {time_range}")
            lines.append(f"   • ⏳ Тривалість: <b>{dur_text}</b>")
            if rec.get("reasons"):
                lines.append(f"   • Причина: <i>{html.escape(str(rec['reasons'])[:60])}</i>")
            lines.append("")

    total_count = int(stats.get("total_count") or 0)
    total_sec = int(stats.get("total_seconds") or 0)
    total_dur_text = _format_duration_human(total_sec) if total_sec > 0 else "0 хв"

    lines.append("━━━━━━━━━━━━━━━━━━━━")
    lines.append("📊 <b>Статистика за 7 днів:</b>")
    lines.append(f"• Загальна кількість: <b>{total_count}</b>")
    lines.append(f"• Загальний час у тривозі: <b>{total_dur_text}</b>")
    lines.append(f"\n⏱ <b>Оновлено:</b> {datetime.now(KYIV_TZ).strftime('%H:%M:%S')}")
    return "\n".join(lines)
