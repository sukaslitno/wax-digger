"""Tests for Yandex Music provider, cross-matching, accounts endpoints, and update settings."""
import os
import sys
import tempfile
import unittest
from types import SimpleNamespace
from unittest.mock import patch

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
import app as wax
import providers


class ProviderParsingTests(unittest.TestCase):
    def test_yandex_url_parsing(self):
        self.assertEqual(
            providers.parse_yandex_url("https://music.yandex.ru/album/2541802/track/22147834"),
            ("track", "22147834:2541802"),
        )
        self.assertEqual(providers.parse_yandex_url("https://music.yandex.com/track/12345"), ("track", "12345"))
        self.assertEqual(providers.parse_yandex_url("https://music.yandex.ru/album/9876"), ("album", "9876"))
        self.assertEqual(
            providers.parse_yandex_url("https://music.yandex.ru/users/alice/playlists/1003"),
            ("playlist", ("alice", "1003")),
        )
        self.assertEqual(
            providers.parse_yandex_url("https://music.yandex.ru/playlists/lk.8f4c-1234"),
            ("playlist_uuid", "lk.8f4c-1234"),
        )
        self.assertEqual(providers.parse_yandex_url("https://evil.music.yandex.ru.test/track/1"), (None, None))

    def test_youtube_title_parsing(self):
        self.assertEqual(
            providers.parse_youtube_title({"artist": "Daft Punk, Pharrell", "track": "Get Lucky", "duration": 248.4}),
            ("Daft Punk", "Get Lucky", 248),
        )
        self.assertEqual(
            providers.parse_youtube_title({"title": "Daft Punk - Get Lucky (Official Audio)", "duration": 248}),
            ("Daft Punk", "Get Lucky", 248),
        )

    def test_match_scoring_rejects_unwanted_remix(self):
        orig = providers._match_score("Daft Punk", "Get Lucky", 248, "Daft Punk", "Get Lucky", 248)
        remix = providers._match_score("Daft Punk", "Get Lucky", 248, "Daft Punk", "Get Lucky (Remix)", 248)
        wrong = providers._match_score("Daft Punk", "Get Lucky", 248, "Other Artist", "Completely Different", 180)
        self.assertGreater(orig, remix)
        self.assertLess(wrong, 0)


class EngineAndAccountsTests(unittest.TestCase):
    def setUp(self):
        self.client = wax.app.test_client()
        self.old_ya = wax.yandex_token
        self.old_ya_acc = dict(wax.yandex_account)
        self.old_dz = wax.deezer_arl
        self.old_cfg = wax.CONFIG_PATH
        self.tmp = tempfile.TemporaryDirectory()
        wax.CONFIG_PATH = os.path.join(self.tmp.name, "cfg.json")

    def tearDown(self):
        wax.yandex_token = self.old_ya
        wax.yandex_account = self.old_ya_acc
        wax.deezer_arl = self.old_dz
        wax.CONFIG_PATH = self.old_cfg
        self.tmp.cleanup()

    def test_choose_engine_respects_priority_and_youtube_upgrade(self):
        wax.yandex_token = "y0_valid_token_123456"
        wax.deezer_arl = "a" * 192
        self.assertEqual(wax.choose_engine("https://music.yandex.ru/album/1/track/2"), "yandex")
        self.assertEqual(wax.choose_engine("https://open.spotify.com/track/1"), "yandex_cross")
        self.assertEqual(wax.choose_engine("https://music.apple.com/us/album/x/1?i=2"), "yandex_cross")
        self.assertEqual(wax.choose_engine("https://www.youtube.com/watch?v=abc", prefer_lossless=False), "yt-dlp")
        self.assertEqual(wax.choose_engine("https://www.youtube.com/watch?v=abc", prefer_lossless=True), "yandex_cross")

        r = self.client.post("/accounts/priority", json={"priority": "deezer"})
        self.assertEqual(r.status_code, 200)
        self.assertEqual(wax.choose_engine("https://open.spotify.com/track/1"), "deezer")

    def test_yandex_session_and_scrub(self):
        with patch.object(providers, "verify_yandex_token", return_value={"ok": True, "has_plus": True, "login": "ivan"}), \
             patch.object(providers, "keychain_set", return_value=True), \
             patch.object(providers, "keychain_delete", return_value=True):
            r = self.client.post("/yandex-session", json={"token": "y0_secret_token_abcdef123456"})
            self.assertEqual(r.status_code, 200)
            self.assertEqual(r.json, {"available": True, "has_plus": True, "login": "ivan"})
            acct = self.client.get("/accounts").json
            self.assertTrue(acct["yandex"]["connected"])
            self.assertTrue(acct["yandex"]["has_plus"])
            self.assertNotIn("y0_secret_token_abcdef123456", str(acct))
            self.assertNotIn("y0_secret_token_abcdef123456", wax.scrub("Authorization: OAuth y0_secret_token_abcdef123456"))

            r2 = self.client.delete("/yandex-session")
            self.assertEqual(r2.status_code, 200)
            self.assertFalse(r2.json["available"])

    def test_yandex_download_refuses_lossy_as_flac(self):
        events = []
        dinfo = SimpleNamespace(codec="aac", bitrate=192, quality="nq", get_size=lambda: 1000, stream=lambda: iter([b"x"]))
        fake_track = SimpleNamespace(
            title="Get Lucky", version=None, artists=[SimpleNamespace(name="Daft Punk")],
            albums=[], cover_uri=None,
            get_file_info=lambda **kw: SimpleNamespace(download_info=dinfo),
        )
        fake_client = SimpleNamespace(
            init=lambda: fake_client,
            account_status=lambda: SimpleNamespace(account=SimpleNamespace(uid=42), plus=SimpleNamespace(has_plus=False)),
            tracks=lambda ids: [fake_track],
        )
        fake_ym = SimpleNamespace(Client=lambda tok: fake_client)
        with patch.object(providers, "_ym_module", return_value=fake_ym):
            ok = providers.download_via_yandex(
                token="y0_tok", url="https://music.yandex.ru/track/1", fmt="flac",
                output_dir=self.tmp.name, ffmpeg_bin="ffmpeg",
                emit=events.append, is_cancelled=lambda: False, log_line=lambda s: None,
            )
        self.assertFalse(ok)
        self.assertTrue(any(e.get("type") == "error" for e in events))

    def test_update_settings_and_check_updates(self):
        r = self.client.post("/update-settings", json={"auto_update": False})
        self.assertEqual(r.status_code, 200)
        self.assertEqual(r.json, {"auto_update": False})
        self.assertFalse(self.client.get("/status").json["auto_update"])

        with patch.object(wax.ytdlp_manager, "check", return_value="current"), \
             patch.object(providers, "check_github_release", return_value={"ok": True, "latest": "1.3.0", "update_available": True, "url": "https://example.com/rel"}):
            res = self.client.post("/check-updates").json
        self.assertTrue(res["update_available"])
        self.assertEqual(res["latest_version"], "1.3.0")


if __name__ == "__main__":
    unittest.main()
