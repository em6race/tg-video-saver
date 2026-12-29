import os
import sys
import tempfile
import unittest
from pathlib import Path
from concurrent.futures import ThreadPoolExecutor
from unittest.mock import AsyncMock, MagicMock, patch

REPO_ROOT = Path(__file__).resolve().parent.parent
if str(REPO_ROOT) not in sys.path:
    sys.path.insert(0, str(REPO_ROOT))

import database
import auto_heal
from services import tiktok_api, downloader
from handlers import media, admin, callbacks


class TestMediaDatabaseHardening(unittest.TestCase):
    def setUp(self):
        self._tmpdir = tempfile.TemporaryDirectory()
        self._orig_db = database.DB_PATH
        database.DB_PATH = os.path.join(self._tmpdir.name, "test_media.db")
        database.init_db()

    def tearDown(self):
        database.DB_PATH = self._orig_db
        self._tmpdir.cleanup()

    def test_wal_and_fail_closed_admin(self):
        with database._connect_sync() as conn:
            mode = conn.execute("PRAGMA journal_mode").fetchone()[0]
            self.assertEqual(mode.lower(), "wal")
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

    def test_file_cache_roundtrip_and_users_tuple(self):
        database._set_cached_file_id_sync("https://youtu.be/abc", "video", "fid_v1")
        database._set_cached_file_id_sync("https://youtu.be/abc", "video_doc", "fid_d1")
        self.assertEqual(database._get_cached_file_id_sync("https://youtu.be/abc", "video"), "fid_v1")
        self.assertEqual(database._get_cached_file_id_sync("https://youtu.be/abc", "video_doc"), "fid_d1")
        database._add_allowed_user_sync(42, "tester", 1)
        users = database._get_allowed_users_list_sync()
        self.assertEqual(len(users), 1)
        self.assertEqual(len(users[0]), 3)
        self.assertEqual(users[0][0], 42)


class TestMediaSecurityAndHandlers(unittest.TestCase):
    def test_auto_heal_path_allowlist(self):
        self.assertIsNone(auto_heal._is_safe_target_file("../outside.py"))
        self.assertIsNone(auto_heal._is_safe_target_file("venv/lib/site-packages/foo.py"))
        self.assertIsNone(auto_heal._is_safe_target_file("database.py"))
        self.assertIsNone(auto_heal._is_safe_target_file("auto_heal.py"))

    def test_ssrf_and_domain_spoof_blocked(self):
        self.assertFalse(tiktok_api._is_safe_public_url("http://127.0.0.1/?ref=vt.tiktok.com", tiktok_api._ALLOWED_TIKTOK_SUFFIXES))
        self.assertFalse(tiktok_api._is_safe_public_url("https://netflix.com/watch", tiktok_api._ALLOWED_TIKTOK_SUFFIXES))
        self.assertFalse(tiktok_api._is_safe_public_url("http://169.254.169.254/latest/meta-data/"))

    def test_invite_builder_uses_html(self):
        text, _ = admin.get_invite_builder_keyboard(selected_uses=2, selected_dur=60)
        self.assertIn("<b>", text)
        self.assertNotIn("**", text)
        self.assertNotIn("`", text)

    def test_chunk_media_list_rebalances_eleven_items(self):
        chunks = media.chunk_media_list(list(range(11)), max_chunk=10)
        self.assertEqual([len(c) for c in chunks], [9, 2])
        self.assertTrue(callable(callbacks.handle_callback_query))


class TestYouTubeDurationRouting(unittest.IsolatedAsyncioTestCase):
    def _make_update(self, text: str):
        status_msg = AsyncMock()
        status_msg.edit_text = AsyncMock()
        status_msg.delete = AsyncMock()
        msg = MagicMock()
        msg.text = text
        msg.caption = None
        msg.message_id = 42
        msg.chat_id = 100
        msg.reply_text = AsyncMock(return_value=status_msg)
        update = MagicMock()
        update.effective_message = msg
        context = MagicMock()
        return update, context, msg, status_msg

    async def test_short_youtube_video_shows_three_choice_buttons(self):
        url = "https://www.youtube.com/watch?v=dQw4w9WgXcQ"
        update, context, msg, status_msg = self._make_update(url)
        info = {"duration": 213}
        with (
            patch.object(media, "check_access", AsyncMock(return_value=True)),
            patch.object(media, "clean_old_downloads", AsyncMock()),
            patch.object(media, "send_typing_action", AsyncMock()),
            patch.object(media, "probe_video_info", AsyncMock(return_value=info)),
            patch.object(media, "process_video", AsyncMock()) as mock_video,
        ):
            await media.handle_url(update, context)

        mock_video.assert_not_awaited()
        status_msg.edit_text.assert_awaited_once()
        markup = status_msg.edit_text.call_args.kwargs["reply_markup"]
        callbacks_seen = [btn.callback_data for row in markup.inline_keyboard for btn in row]
        self.assertEqual(callbacks_seen, ["yt_video", "yt_audio", "yt_both"])
        status_msg.delete.assert_not_awaited()

    async def test_long_youtube_video_downloads_directly(self):
        for dur in (600, 900):
            with self.subTest(duration=dur):
                url = "https://youtu.be/longvideo12"
                update, context, msg, status_msg = self._make_update(url)
                info = {"duration": dur}
                with (
                    patch.object(media, "check_access", AsyncMock(return_value=True)),
                    patch.object(media, "clean_old_downloads", AsyncMock()),
                    patch.object(media, "send_typing_action", AsyncMock()),
                    patch.object(media, "probe_video_info", AsyncMock(return_value=info)),
                    patch.object(media, "process_video", AsyncMock()) as mock_video,
                ):
                    await media.handle_url(update, context)

                mock_video.assert_awaited_once_with(msg, context, url, prefetched_info=info)
                status_msg.delete.assert_awaited_once()
                for call in status_msg.edit_text.await_args_list:
                    self.assertNotIn("reply_markup", call.kwargs)

    async def test_unknown_duration_falls_back_to_choice_buttons(self):
        url = "https://www.youtube.com/watch?v=unknownDur1"
        update, context, msg, status_msg = self._make_update(url)
        with (
            patch.object(media, "check_access", AsyncMock(return_value=True)),
            patch.object(media, "clean_old_downloads", AsyncMock()),
            patch.object(media, "send_typing_action", AsyncMock()),
            patch.object(media, "probe_video_info", AsyncMock(return_value={"duration": None})),
            patch.object(media, "process_video", AsyncMock()) as mock_video,
        ):
            await media.handle_url(update, context)

        mock_video.assert_not_awaited()
        status_msg.edit_text.assert_awaited_once()
        markup = status_msg.edit_text.call_args.kwargs["reply_markup"]
        callbacks_seen = [btn.callback_data for row in markup.inline_keyboard for btn in row]
        self.assertEqual(callbacks_seen, ["yt_video", "yt_audio", "yt_both"])
        status_msg.delete.assert_not_awaited()

    async def test_youtube_music_downloads_audio_directly(self):
        url = "https://music.youtube.com/watch?v=abc12345678"
        update, context, msg, status_msg = self._make_update(url)
        with (
            patch.object(media, "check_access", AsyncMock(return_value=True)),
            patch.object(media, "clean_old_downloads", AsyncMock()),
            patch.object(media, "send_typing_action", AsyncMock()),
            patch.object(media, "probe_video_info", AsyncMock()) as mock_probe,
            patch.object(media, "process_audio", AsyncMock()) as mock_audio,
        ):
            await media.handle_url(update, context)

        mock_probe.assert_not_awaited()
        mock_audio.assert_awaited_once_with(msg, context, url)
        status_msg.delete.assert_awaited_once()

    def test_mp3_bitrate_selection_and_long_guard(self):
        self.assertEqual(downloader._select_mp3_bitrate_for_duration(180), 192)
        with self.assertRaises(downloader.FileTooLargeError):
            downloader._select_mp3_bitrate_for_duration(41689)


if __name__ == "__main__":
    unittest.main()
