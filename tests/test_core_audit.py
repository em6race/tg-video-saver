import os
import sys
import json
import time
import hmac
import hashlib
import tempfile
import unittest
from pathlib import Path
from urllib.parse import urlencode
from concurrent.futures import ThreadPoolExecutor

# Add repo root to sys.path
REPO_ROOT = Path(__file__).resolve().parent.parent
if str(REPO_ROOT) not in sys.path:
    sys.path.insert(0, str(REPO_ROOT))

import database
from neptun_alerts import districts_map, evaluator, trajectory, formatter, geocoding
from webapp import auth as webapp_auth
import auto_heal
from services import tiktok_api


def _sign_init_data(bot_token: str, user_dict: dict, auth_date: int) -> str:
    params = {
        "auth_date": str(auth_date),
        "user": json.dumps(user_dict, separators=(",", ":")),
    }
    data_check_string = "\n".join(f"{k}={v}" for k, v in sorted(params.items()))
    secret_key = hmac.new(b"WebAppData", bot_token.encode("utf-8"), hashlib.sha256).digest()
    params["hash"] = hmac.new(secret_key, data_check_string.encode("utf-8"), hashlib.sha256).hexdigest()
    return urlencode(params)


class TestDatabaseHardening(unittest.TestCase):
    def setUp(self):
        self._tmpdir = tempfile.TemporaryDirectory()
        self._orig_db = database.DB_PATH
        database.DB_PATH = os.path.join(self._tmpdir.name, "test.db")
        database.init_db()

    def tearDown(self):
        database.DB_PATH = self._orig_db
        self._tmpdir.cleanup()

    def test_wal_and_fail_closed_admin(self):
        with database._connect_sync() as conn:
            mode = conn.execute("PRAGMA journal_mode").fetchone()[0]
            self.assertEqual(mode.lower(), "wal")
        # Empty ADMIN_ID must FAIL CLOSED (no auto-admin promotion)
        self.assertFalse(database.is_admin_sync(123456, admin_id_env=""))
        self.assertTrue(database.is_admin_sync(999, admin_id_env="111, 999"))
        self.assertFalse(database.is_admin_sync(222, admin_id_env="111, 999"))

    def test_atomic_invite_redemption_race(self):
        code, _ = database._create_single_use_invite_sync(created_by=1, duration_minutes=30, max_uses=1)

        def _try(uid):
            return database._redeem_invite_sync(code, uid, f"user{uid}")[0]

        with ThreadPoolExecutor(max_workers=6) as ex:
            results = list(ex.map(_try, range(100, 106)))
        self.assertEqual(sum(1 for r in results if r), 1)

    def test_expired_and_corrupt_invite_fail_closed(self):
        code, _ = database._create_single_use_invite_sync(created_by=1, duration_minutes=30, max_uses=1)
        with database._connect_sync() as conn:
            conn.execute("UPDATE invites SET expires_at='not-a-date' WHERE code=?", (code,))
            conn.commit()
        ok, reason, _ = database._redeem_invite_sync(code, 555, "test")
        self.assertFalse(ok)
        self.assertEqual(reason, "expired")

    def test_multi_location_crud_and_limit(self):
        for i in range(database.MAX_USER_LOCATIONS):
            database._upsert_user_location_sync(
                user_id=77,
                oblast="Київська область",
                raion="Бучанський район",
                locality=f"Місто{i}",
                label=f"Лок{i}",
                lat=50.5,
                lon=30.2,
            )
        locs = database._get_user_locations_sync(77)
        self.assertEqual(len(locs), database.MAX_USER_LOCATIONS)
        self.assertTrue(locs[0]["is_primary"])
        with self.assertRaises(ValueError):
            database._upsert_user_location_sync(user_id=77, oblast="Львівська область", locality="Львів")


class TestDualApiEvaluator(unittest.TestCase):
    def test_kyiv_city_vs_oblast_isolation(self):
        self.assertNotEqual(
            districts_map.canonical_oblast_key("м. Київ"),
            districts_map.canonical_oblast_key("Київська область"),
        )
        self.assertFalse(evaluator._match_oblast("м. Київ", "Київська область"))
        self.assertTrue(evaluator._match_oblast("м. Київ", "місто Київ"))

    def test_renamed_districts(self):
        self.assertTrue(evaluator._match_raion("Новомосковський район", "Самарівський район"))
        self.assertTrue(evaluator._match_raion("Червоноградський район", "Шептицький район"))
        self.assertTrue(evaluator._match_raion("Новоград-Волинський район", "Звягельський район"))
        self.assertTrue(evaluator._match_raion("Сєвєродонецький район", "Сіверськодонецький район"))

    def test_no_cross_oblast_false_alerts(self):
        ua_alerts = [
            {
                "regionId": "101",
                "regionType": "District",
                "regionName": "Білгород-Дністровський район",
                "activeAlerts": [{"type": "AIR", "activeAlertLevels": [{"alertLevel": "red"}]}],
            },
            {
                "regionId": "202",
                "regionType": "Community",
                "regionName": "Золочівська територіальна громада",
                "activeAlerts": [{"type": "AIR", "activeAlertLevels": [{"alertLevel": "red"}]}],
            },
        ]
        lookup = {
            "101": {"parent_state": "Одеська область", "parent_district": "Білгород-Дністровський район"},
            "202": {"parent_state": "Харківська область", "parent_district": "Богодухівський район"},
        }
        # Chernivtsi Dnistrovskyi MUST NOT match Odesa Bilhorod-Dnistrovskyi!
        sub_cv = {"oblast": "Чернівецька область", "raion": "Дністровський район", "locality": "Кельменці"}
        st_cv = evaluator.evaluate_user_alert_state(sub_cv, {"raions": [], "oblasts": []}, {"threats": []}, ua_alerts, lookup)
        self.assertFalse(st_cv["active"])

        # Lviv Zolochiv MUST NOT match Kharkiv Zolochivska TG!
        sub_lv = {"oblast": "Львівська область", "raion": "Золочівський район", "locality": "Золочів"}
        st_lv = evaluator.evaluate_user_alert_state(sub_lv, {"raions": [], "oblasts": []}, {"threats": []}, ua_alerts, lookup)
        self.assertFalse(st_lv["active"])

    def test_nuclear_type_stays_red_and_ballistic_priority_before_slice(self):
        ua_alerts = [
            {
                "regionId": "1",
                "regionType": "State",
                "regionName": "Київська область",
                "activeAlerts": [{"type": "NUCLEAR", "activeAlertLevels": [{"alertLevel": "yellow", "reason": "Радіаційна"}]}],
            }
        ]
        sub = {"oblast": "Київська область", "raion": "Бучанський район", "locality": "Ірпінь", "lat": 50.52, "lon": 30.25}
        threats = [
            {"id": f"uav-{i}", "type": "uav", "lat": 50.55 + i * 0.01, "lon": 30.30, "status": "active", "explanationShort": "БпЛА"}
            for i in range(6)
        ] + [
            {"id": "bal-1", "type": "ballistic", "lat": 51.0, "lon": 30.6, "heading": 200, "status": "active", "explanationShort": "Балістика"}
        ]
        st = evaluator.evaluate_user_alert_state(sub, {"raions": [], "oblasts": []}, {"threats": threats}, ua_alerts, {})
        self.assertTrue(st["active"])
        self.assertEqual(st["level"], "red")
        self.assertEqual(st["alert_type"], "NUCLEAR")
        # Ballistic MUST appear in top 5 despite being further than 6 UAVs!
        top_ids = [t["id"] for t in st["nearby_threats"]]
        self.assertIn("bal-1", top_ids)
        self.assertGreater(len(st["all_nearby_threats"]), 5)

    def test_advisory_and_downed_excluded_from_red_escalation(self):
        sub = {"oblast": "Полтавська область", "raion": "Полтавський район", "locality": "Полтава", "lat": 49.59, "lon": 34.55}
        threats = [
            {"id": "adv-1", "type": "ballistic", "lat": 49.6, "lon": 34.6, "advisory": True, "status": "active", "explanationShort": "Можлива загроза"},
            {"id": "dwn-1", "type": "missile", "lat": 49.6, "lon": 34.6, "status": "active", "explanationShort": "Ракету збито ППО"},
        ]
        st = evaluator.evaluate_user_alert_state(sub, {"raions": [], "oblasts": []}, {"threats": threats}, [], {})
        self.assertNotEqual(st["level"], "red")


class TestTrajectoryAndFormatter(unittest.TestCase):
    def test_area_only_disables_trajectory(self):
        t = {"id": "a1", "type": "uav", "areaOnly": True, "lat": 50.0, "lon": 30.0, "heading": 90}
        res = trajectory.compute_threat_trajectory(t)
        self.assertFalse(res["enabled"])
        self.assertEqual(res["forecast_line"], [])

    def test_destination_point_and_forecast_cone(self):
        lat2, lon2 = geocoding.destination_point(50.0, 30.0, 90.0, 100.0)
        self.assertAlmostEqual(geocoding.haversine_km(50.0, 30.0, lat2, lon2), 100.0, delta=0.5)
        now_ms = time.time() * 1000.0
        t = {
            "id": "u1",
            "type": "uav",
            "lat": 50.0,
            "lon": 30.0,
            "heading": 90,
            "status": "active",
            "velocity": {"bearingDeg": 90, "speedKmh": 180},
        }
        res = trajectory.compute_threat_trajectory(t, now_ms=now_ms, user_lat=50.0, user_lon=30.6)
        self.assertTrue(res["enabled"])
        self.assertTrue(res["is_towards_user"])
        self.assertIsNotNone(res["eta_range"])
        self.assertGreaterEqual(len(res["forecast_cone"]), 4)
        self.assertEqual(len(res["forecast_line"]), 4)

    def test_trail_store_jump_filter(self):
        from datetime import datetime, timezone
        store = trajectory.ThreatTrailStore()
        now_ms = time.time() * 1000.0
        t1 = datetime.fromtimestamp((now_ms - 10_000) / 1000.0, timezone.utc).isoformat().replace("+00:00", "Z")
        t2 = datetime.fromtimestamp((now_ms - 5_000) / 1000.0, timezone.utc).isoformat().replace("+00:00", "Z")
        store.ingest_threat({"id": "j1", "type": "uav", "lat": 50.0, "lon": 30.0, "updatedAt": t1}, now_ms=now_ms)
        # Teleport 500km in 5 seconds -> resets trail instead of connecting bogus line
        cleaned = store.ingest_threat({"id": "j1", "type": "uav", "lat": 50.0, "lon": 37.0, "updatedAt": t2}, now_ms=now_ms)
        self.assertEqual(len(cleaned), 1)
        self.assertAlmostEqual(cleaned[0]["lon"], 37.0, delta=0.01)

    def test_formatter_advisory_is_not_ppo_and_never_none(self):
        badge, icon = formatter._get_threat_status_badge({"explanation": "Можлива ціль", "advisory": True})
        self.assertIn("СПОСТЕРЕЖЕННЯ", badge)
        self.assertNotIn("ППО", badge)
        self.assertTrue(icon)
        # Null-safe formatter call (sub FIRST, state SECOND!)
        msg = formatter.format_alert_message(
            {"oblast": "Київська область", "raion": "", "locality": ""},
            {"active": True, "level": "red", "reasons": [], "since": None, "nearby_threats": [], "alert_type": "NUCLEAR"},
        )
        self.assertIsInstance(msg, str)
        self.assertIn("РАДІАЦІЙНА НЕБЕЗПЕКА", msg)
        self.assertTrue(len(msg) > 10)

    def test_invite_builder_uses_html_not_markdown(self):
        from handlers import admin as admin_handlers
        text, _ = admin_handlers.get_invite_builder_keyboard(selected_uses=2, selected_dur=60)
        self.assertIn("<b>", text)
        self.assertNotIn("**", text)
        self.assertNotIn("`", text)

    def test_map_engine_js_syntax(self):
        import shutil
        import subprocess
        node = shutil.which("node")
        if not node:
            self.skipTest("node not installed")
        js_path = REPO_ROOT / "webapp" / "static" / "map_engine.js"
        res = subprocess.run([node, "--check", str(js_path)], capture_output=True, text=True)
        self.assertEqual(res.returncode, 0, msg=res.stderr)


class TestSecurityGuards(unittest.TestCase):
    def test_webapp_init_data_hmac_and_tickets(self):
        token = "123456:TEST_BOT_TOKEN_FOR_UNIT_TEST"
        now = int(time.time())
        good = _sign_init_data(token, {"id": 42, "first_name": "Alice"}, now)
        parsed = webapp_auth.verify_telegram_init_data(good, token)
        self.assertIsNotNone(parsed)
        self.assertEqual(parsed["id"], 42)

        # Tampered hash rejected
        self.assertIsNone(webapp_auth.verify_telegram_init_data(good + "x", token))
        # Expired auth_date rejected
        expired = _sign_init_data(token, {"id": 42}, now - 90000)
        self.assertIsNone(webapp_auth.verify_telegram_init_data(expired, token))
        # Negative auth_date rejected
        neg = _sign_init_data(token, {"id": 42}, -10)
        self.assertIsNone(webapp_auth.verify_telegram_init_data(neg, token))

        # Single-use SSE ticket
        tkt = webapp_auth.issue_stream_ticket(42)
        self.assertEqual(webapp_auth.consume_stream_ticket(tkt), 42)
        self.assertIsNone(webapp_auth.consume_stream_ticket(tkt))

    def test_auto_heal_path_allowlist(self):
        self.assertIsNone(auto_heal._is_safe_target_file("../outside.py"))
        self.assertIsNone(auto_heal._is_safe_target_file("venv/lib/site-packages/foo.py"))
        self.assertIsNone(auto_heal._is_safe_target_file("database.py"))
        self.assertIsNone(auto_heal._is_safe_target_file("webapp/auth.py"))
        self.assertIsNone(auto_heal._is_safe_target_file("auto_heal.py"))

    def test_ssrf_and_domain_spoof_blocked(self):
        self.assertFalse(tiktok_api._is_safe_public_url("http://127.0.0.1/?ref=vt.tiktok.com", tiktok_api._ALLOWED_TIKTOK_SUFFIXES))
        self.assertFalse(tiktok_api._is_safe_public_url("https://netflix.com/watch", tiktok_api._ALLOWED_TIKTOK_SUFFIXES))
        self.assertFalse(tiktok_api._is_safe_public_url("http://169.254.169.254/latest/meta-data/"))


if __name__ == "__main__":
    unittest.main()
