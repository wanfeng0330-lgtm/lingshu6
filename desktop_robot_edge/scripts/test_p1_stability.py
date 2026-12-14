"""不依赖外部设备、实际通知或网络的 P1 回归。"""

from __future__ import annotations

import importlib
import os
import sqlite3
import sys
import tempfile
import unittest
from pathlib import Path
from types import ModuleType, SimpleNamespace
from unittest.mock import AsyncMock, MagicMock, patch

EDGE = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(EDGE))
sys.path.insert(0, str(EDGE.parent / "xiaozhi-esp32-server"))

from lingshu_edge_hub.access import allows_edge_request
from lingshu_edge_hub.state_store import EdgeStateStore

with tempfile.TemporaryDirectory() as import_dir, patch.dict(os.environ, {
    "LINGSHU_HEALTH_DB_PATH": str(Path(import_dir) / "import.db"),
}):
    from lingshu_edge_hub.health_history_store import HealthHistoryStore, parse_oudmon_bigdata_spo2

try:
    import httpx
except ModuleNotFoundError:
    httpx = ModuleType("httpx")
    httpx.HTTPError = OSError
    sys.modules["httpx"] = httpx

bridge = importlib.import_module("lingshu_edge_hub.proactive_bridge")
voice = importlib.import_module("core.lingshu_proactive")


class HealthSyncTests(unittest.TestCase):
    def setUp(self):
        scratch = tempfile.TemporaryDirectory()
        self.addCleanup(scratch.cleanup)
        self.path = Path(scratch.name) / "test.db"
        self.store = HealthHistoryStore(self.path)
        self.date = "2025-01-01"

    def test_live_metrics_win_independently_across_repeated_cache_syncs(self):
        self.store.record_live_point(hr_bpm=80, date_str=self.date, slot_idx=0)
        cache = {"date": self.date, "hr_slots": [72], "spo2_slots": [95], "step_slots": [100]}
        self.store.ingest_cache_sync(cache)
        self.store.record_live_point(spo2_pct=98, date_str=self.date, slot_idx=0)
        self.store.ingest_cache_sync({**cache, "spo2_slots": [96], "step_slots": [90]})
        slot = self.store.get_day_dashboard(self.date)["slots"][0]
        self.assertEqual((slot["hr_bpm"], slot["spo2_pct"], slot["steps"]), (80, 98, 100))

    def test_wrong_day_binary_block_does_not_become_half_hour_readings(self):
        yesterday = bytes([1, 96, 98] + [0] * 46)
        self.assertEqual(parse_oudmon_bigdata_spo2(yesterday.hex()), {})
        labeled = bytes([2]) + yesterday + bytes([0, 97, 99] + [0] * 46)
        self.assertEqual(parse_oudmon_bigdata_spo2(labeled.hex()), {0: 98})

    def test_invalid_payload_and_late_write_failure_leave_no_partial_import(self):
        with self.assertRaises(ValueError):
            self.store.ingest_cache_sync({"date": self.date, "hr_slots": [65, "bad"]})
        with patch.object(self.store, "_write_meta", side_effect=sqlite3.OperationalError("fake write failure")):
            with self.assertRaises(sqlite3.OperationalError):
                self.store.ingest_cache_sync({
                    "date": self.date, "hr_slots": [65], "sleep": {"total_minutes": 120},
                })
        self.assertIsNone(self.store.get_day_dashboard(self.date)["slots"][0]["hr_bpm"])
        self.assertEqual(self.store.get_all_meta(), {})

    def test_previous_schema_migrates_existing_live_source(self):
        path = self.path.with_name("legacy.db")
        connection = sqlite3.connect(path)
        try:
            with connection:
                connection.executescript("""
                    CREATE TABLE half_hour_metrics (
                        date_str TEXT, slot_idx INT, hr_bpm INT, spo2_pct INT, steps INT,
                        calories_kcal INT, distance_m INT, source TEXT, updated_at TEXT, PRIMARY KEY(date_str, slot_idx)
                    );
                    INSERT INTO half_hour_metrics VALUES ('2025-01-01', 0, 81, NULL, 22, 0, 0, 'esp32_c3_gateway', '');
                """)
        finally:
            connection.close()
        store = HealthHistoryStore(path)
        store.ingest_cache_sync({"date": self.date, "hr_slots": [72], "spo2_slots": [96]})
        slot = store.get_day_dashboard(self.date)["slots"][0]
        self.assertEqual((slot["hr_bpm"], slot["spo2_pct"]), (81, 96))


class AccessTests(unittest.TestCase):
    def allowed(self, **overrides):
        values = dict(peer="192.0.2.10", host="192.0.2.1:8002", origin="", fetch_site="",
                      method="POST", path="/api/qring/ingest", authorization="",
                      admin_token="admin-fixture", device_token="device-fixture", service_token="service-fixture")
        return allows_edge_request(**{**values, **overrides})

    def test_device_and_service_roles_have_narrow_scopes(self):
        self.assertFalse(self.allowed())
        self.assertTrue(self.allowed(authorization="Bearer device-fixture"))
        self.assertFalse(self.allowed(path="/api/home/device", authorization="Bearer device-fixture"))
        self.assertFalse(self.allowed(path="/api/qring/ingest/extra", authorization="Bearer device-fixture"))
        self.assertTrue(self.allowed(path="/api/voice/settings", authorization="Bearer service-fixture"))
        self.assertFalse(self.allowed(path="/api/console/settings", authorization="Bearer service-fixture"))
        self.assertTrue(self.allowed(path="/api/console/settings", authorization="Bearer admin-fixture"))

    def test_loopback_browser_requires_local_host_and_same_origin(self):
        self.assertTrue(self.allowed(peer="127.0.0.1", host="localhost:8002", origin="http://localhost:8002"))
        self.assertFalse(self.allowed(peer="127.0.0.1", host="localhost:8002", origin="http://untrusted.invalid"))
        self.assertFalse(self.allowed(peer="127.0.0.1", host="untrusted.invalid"))


class BroadcastTests(unittest.IsolatedAsyncioTestCase):
    def test_named_target_never_falls_back(self):
        registry = voice.OnlineDeviceRegistry()
        one, two = object(), object()
        registry.register("01:23:45:67:89:AB", one)
        registry.register("living-room", two)
        self.assertIs(registry.get("01:23:45:67:89:ab"), one)
        self.assertIs(registry.get("living-room"), two)
        self.assertIsNone(registry.get("offline"))
        self.assertIsNone(registry.get())

    async def test_text_only_has_a_distinct_status(self):
        conn = SimpleNamespace(websocket=SimpleNamespace(send=AsyncMock()), tts=None)
        result = await voice.send_proactive_to_conn(conn, "测试")
        self.assertEqual(result["delivery_status"], "tts_unavailable")
        conn.websocket.send.assert_not_awaited()
        result = await voice.send_proactive_to_conn(conn, "测试", allow_text_only=True)
        self.assertEqual(result["delivery_status"], "text_only")
        self.assertIn('"type": "stt"', conn.websocket.send.call_args.args[0])
        conn.tts = SimpleNamespace(tts_text_queue=object())
        conn.client_is_speaking = True
        self.assertEqual((await voice.send_proactive_to_conn(conn, "测试"))["delivery_status"], "busy")

    async def test_default_id_targets_radar_mac_and_explicit_target_does_not_wake_other_board(self):
        state = EdgeStateStore()
        state.radar.voice_device_id = "01:23:45:67:89:ab"
        client = AsyncMock()
        client.__aenter__.return_value = client
        client.post.side_effect = [
            SimpleNamespace(status_code=202, json=lambda: {"delivery_status": "queued"}),
            *[SimpleNamespace(status_code=503, json=lambda: {"delivery_status": "offline"}) for _ in range(7)],
        ]
        with (
            patch.object(bridge, "state_store", state),
            patch.object(bridge.httpx, "AsyncClient", return_value=client, create=True),
            patch.object(bridge, "send_udp_wake_to_s3") as wake,
            patch.object(bridge.asyncio, "sleep", new_callable=AsyncMock),
        ):
            result = await bridge.push_proactive_speech("test", "测试", bypass_cooldown=True)
            self.assertEqual(result.delivery_status, "queued")
            self.assertEqual(client.post.await_args.kwargs["json"]["device_id"], state.radar.voice_device_id)
            result = await bridge.push_proactive_speech("test", "测试", device_id="offline", bypass_cooldown=True)
            self.assertEqual(result.delivery_status, "offline")
            self.assertTrue(all(call.kwargs["json"]["device_id"] == "offline" for call in client.post.await_args_list[1:]))
            wake.assert_not_called()


class VoiceprintReloadTests(unittest.TestCase):
    def test_enrollment_preserves_configured_voiceprint_url(self):
        import yaml

        from lingshu_edge_hub import voice_config_manager

        remote_url = "https://edge.example.invalid:8443/voiceprint/health?key=test%2Bkey&mode=custom"
        localhost_url = "http://127.0.0.1:8002/voiceprint/health?key=lingshu-local-vp-key"
        with tempfile.TemporaryDirectory() as scratch:
            config_path = Path(scratch) / ".config.yaml"
            prefs_path = Path(scratch) / "prefs.json"
            with patch.multiple(voice_config_manager, XIAOZHI_CONFIG=config_path, PREFS_FILE=prefs_path):
                for configured in ({"url": remote_url}, {}):
                    with self.subTest(configured=configured):
                        config_path.write_text(yaml.safe_dump({
                            "voiceprint": {**configured, "similarity_threshold": 0.45},
                        }), encoding="utf-8")
                        expected_url = configured.get("url", localhost_url)
                        for speakers in (["first,测试用户,队员"], []):
                            voice_config_manager.save_console_settings(voiceprint_speakers=speakers)
                            updated = yaml.safe_load(config_path.read_text(encoding="utf-8"))["voiceprint"]
                            self.assertEqual(updated["url"], expected_url)
                            self.assertEqual(updated["speakers"], speakers)
                            self.assertEqual(updated["similarity_threshold"], 0.45)

    def test_first_speaker_enables_and_deleting_last_speaker_disables_live_connection(self):
        logger = ModuleType("config.logger")
        logger.setup_logging = MagicMock()
        cache = ModuleType("core.utils.cache.manager")
        cache.cache_manager = MagicMock()
        config = ModuleType("core.utils.cache.config")
        config.CacheType = MagicMock()
        with patch.dict(sys.modules, {
            "config.logger": logger, "core.utils.cache.manager": cache,
            "core.utils.cache.config": config, "requests": ModuleType("requests"), "aiohttp": ModuleType("aiohttp"),
        }):
            module = importlib.import_module("core.utils.voiceprint_provider")
            conn = SimpleNamespace(config={"voiceprint": {"url": "http://test.invalid/voiceprint/health?key=test",
                                                          "speakers": []}}, voiceprint_provider=None)
            with patch.object(module.VoiceprintProvider, "_check_server_health", return_value=True) as health:
                self.assertFalse(module.refresh_connection_voiceprint(conn))
                conn.config["voiceprint"]["speakers"] = ["first,测试用户,队员"]
                self.assertTrue(module.refresh_connection_voiceprint(conn))
                self.assertEqual(conn.voiceprint_provider.speaker_ids, ["first"])
                conn.config["voiceprint"]["speakers"] = ["second,第二位用户,队员"]
                self.assertTrue(module.refresh_connection_voiceprint(conn))
                self.assertEqual(conn.voiceprint_provider.speaker_ids, ["second"])
                health.assert_called_once()
                conn.config["voiceprint"]["speakers"] = []
                self.assertFalse(module.refresh_connection_voiceprint(conn))
                self.assertIsNone(conn.voiceprint_provider)


if __name__ == "__main__":
    unittest.main()
