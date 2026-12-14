"""离线回归测试：工位雷达、热敷锁止、指环求助。"""

from __future__ import annotations

import asyncio
import sys
import time
import unittest
from pathlib import Path
from types import ModuleType
from unittest.mock import AsyncMock, MagicMock, patch

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from lingshu_edge_hub.config import settings
from lingshu_edge_hub.rasc_gate import check_action_allowed, evaluate_rasc
from lingshu_edge_hub.ring_sos import RingSos
from lingshu_edge_hub.state_store import EdgeStateStore, ProactiveRecord, QRingSnapshot, RadarSnapshot

# 桥接层测试只使用下面的模拟客户端，允许在离线精简环境运行。
try:
    from lingshu_edge_hub import proactive_bridge as bridge
except ModuleNotFoundError as exc:
    if exc.name != "httpx":
        raise
    with patch.dict(sys.modules, {"httpx": ModuleType("httpx")}):
        from lingshu_edge_hub import proactive_bridge as bridge


class RascTests(unittest.TestCase):
    def setUp(self) -> None:
        self.qring = QRingSnapshot(connected=True, presence_state="HOME")
        self.radar = RadarSnapshot(online=True, sensor_ok=True, received_at=time.monotonic())

    def test_empty_partial_and_expired_samples_block_heat(self) -> None:
        self.qring.update_vitals(72, None)
        partial = evaluate_rasc(self.qring, self.radar)
        self.assertEqual(partial.code, "VITALS_UNAVAILABLE")
        self.assertFalse(check_action_allowed("heating_belt_on", partial)[0])
        self.qring.update_vitals(None, 98)
        self.assertEqual(evaluate_rasc(self.qring, self.radar).level, "GREEN")
        expired_at = self.qring.heart_rate_sample_at + settings.qring_vitals_max_age_sec + 0.1
        expired = evaluate_rasc(self.qring, self.radar, now=expired_at)
        self.assertFalse(check_action_allowed("heating_belt_set_temp", expired)[0])

    def test_failed_measurement_removes_previous_sample(self) -> None:
        self.qring.update_vitals(72, 98)
        self.qring.update_vitals(73, None, clear_missing=True)
        self.assertEqual(self.qring.fresh_vitals(), (73, None))

    def test_heart_rate_only_does_not_modify_oxygen_age(self) -> None:
        self.qring.update_vitals(72, 98)
        spo2_sample_at = self.qring.spo2_sample_at
        self.qring.update_vitals(73, None, clear_missing=True, clear_missing_spo2=False)
        self.assertEqual(self.qring.fresh_vitals(), (73, 98))
        self.assertEqual(self.qring.spo2_sample_at, spo2_sample_at)

    def test_partial_critical_overrides_missing_metric(self) -> None:
        self.qring.update_vitals(None, 88)
        self.assertEqual(evaluate_rasc(self.qring, self.radar).code, "VITALS_CRITICAL")
        self.qring.source = "simulated"
        self.assertFalse(evaluate_rasc(self.qring, self.radar).requires_estop)

    def test_gateway_heartbeat_timeout_blocks_heat_even_with_recent_samples(self) -> None:
        self.qring.source = "esp32_c3_gateway"
        self.qring.connected = False  # Burst 模式会主动释放蓝牙
        self.qring.update_vitals(72, 98)
        now = time.monotonic()
        self.assertFalse(evaluate_rasc(self.qring, self.radar, now=now).allow_heating_belt)
        self.qring.gateway_seen_at = now - settings.qring_gateway_timeout_sec + 0.1
        self.assertTrue(evaluate_rasc(self.qring, self.radar, now=now).allow_heating_belt)
        self.qring.gateway_seen_at = now - settings.qring_gateway_timeout_sec
        offline = evaluate_rasc(self.qring, self.radar, now=now)
        self.assertEqual(offline.code, "QRING_GATEWAY_OFFLINE")
        self.assertEqual(self.qring.fresh_vitals(now=now), (None, None))
        for action in ("heating_belt_on", "heating_belt_set_temp"):
            self.assertFalse(check_action_allowed(action, offline)[0])
        self.qring.source = "winrt_ble_live"
        self.qring.connected = True
        self.assertTrue(evaluate_rasc(self.qring, self.radar).allow_heating_belt)

    def test_gateway_timeout_does_not_downgrade_a_recent_critical_sample(self) -> None:
        self.qring.source = "esp32_c3_gateway"
        self.qring.gateway_seen_at = time.monotonic() - settings.qring_gateway_timeout_sec
        self.qring.update_vitals(72, 88)
        assessment = evaluate_rasc(self.qring, self.radar)
        self.assertEqual(assessment.code, "VITALS_CRITICAL")
        self.assertTrue(assessment.requires_estop)

    def test_boot_and_invalidations_preserve_red_only_until_original_expiry(self) -> None:
        self.qring.source = "esp32_c3_gateway"
        self.qring.update_vitals(75, 88)
        sampled_at = self.qring.spo2_sample_at
        self.qring.presence_state = "UNKNOWN"
        self.qring.update_vitals(None, None, clear_missing=True)
        self.assertEqual(self.qring.fresh_vitals(), (None, None))
        self.assertTrue(evaluate_rasc(self.qring, self.radar).requires_estop)
        self.qring.presence_state = "HOME"
        self.qring.gateway_seen_at = time.monotonic()
        self.qring.update_vitals(72, None, clear_missing_spo2=True)
        self.assertEqual(self.qring.fresh_vitals(), (72, None))
        self.assertTrue(evaluate_rasc(self.qring, self.radar).requires_estop)
        expired = sampled_at + settings.qring_vitals_max_age_sec + 0.1
        self.assertFalse(evaluate_rasc(self.qring, self.radar, now=expired).requires_estop)
        self.qring.update_vitals(None, 98)
        self.assertEqual(evaluate_rasc(self.qring, self.radar).level, "GREEN")

    def test_workbench_checks_boundary_and_sensor_health(self) -> None:
        self.qring.update_vitals(72, 98)
        self.radar.presence = True
        self.radar.distance_valid = True
        self.radar.distance_cm = settings.radar_estop_cm
        self.assertEqual(evaluate_rasc(self.qring, self.radar).level, "GREEN")
        self.radar.cr5_workbench_active = True
        self.assertEqual(evaluate_rasc(self.qring, self.radar).code, "WORKBENCH_INTRUSION")
        self.radar.distance_cm += 1
        self.assertEqual(evaluate_rasc(self.qring, self.radar).level, "GREEN")
        self.radar.distance_valid = False
        self.assertEqual(evaluate_rasc(self.qring, self.radar).code, "WORKBENCH_SENSOR_UNAVAILABLE")
        self.radar.distance_valid = True
        expired_at = self.radar.received_at + settings.radar_max_age_sec + 0.1
        self.assertTrue(evaluate_rasc(self.qring, self.radar, now=expired_at).requires_estop)


class StopTests(unittest.IsolatedAsyncioTestCase):
    async def test_manual_stop_is_retried_without_rasc_red(self) -> None:
        state = EdgeStateStore()
        stop = AsyncMock(side_effect=[{"confirmed": False}, {"confirmed": True}])
        with (
            patch.object(bridge, "state_store", state),
            patch.object(bridge, "trigger_core_robot_estop", stop),
            patch.object(bridge, "push_proactive_speech", AsyncMock()),
        ):
            self.assertFalse((await bridge.request_safety_stop("手动", manual=True))["confirmed"])
            self.assertEqual(state.manual_estop_pending_reason, "手动")
            await bridge.retry_pending_manual_stop()
            stop.assert_awaited_once()
            state.last_manual_estop_at -= bridge.ESTOP_RETRY_SEC
            await bridge.retry_pending_manual_stop()
            self.assertTrue(state.manual_estop_latched)
            self.assertIsNone(state.manual_estop_pending_reason)
            self.assertTrue(state.estop_result["confirmed"])
            await bridge.retry_pending_manual_stop()
            self.assertEqual(stop.await_count, 2)

    async def test_red_stops_heating_and_unconfirmed_stop_is_retried(self) -> None:
        state = EdgeStateStore()
        state.qring.connected = True
        state.qring.presence_state = "HOME"
        state.qring.update_vitals(72, 88)
        state.home_devices["heating_belt"]["on"] = True
        assessment = evaluate_rasc(state.qring, RadarSnapshot())
        stop = AsyncMock(side_effect=[{"confirmed": False}, {"confirmed": True}])
        speech = AsyncMock(return_value=ProactiveRecord("", "", "", "red_flash", False))
        with (
            patch.object(bridge, "state_store", state),
            patch.object(bridge, "trigger_core_robot_estop", stop),
            patch.object(bridge, "push_proactive_speech", speech),
            patch.object(bridge, "send_udp_wake_to_s3"),
        ):
            first = await bridge.handle_rasc_consequences(assessment)
            self.assertFalse(state.home_devices["heating_belt"]["on"])
            self.assertFalse(first["estop"]["confirmed"])
            self.assertIn("尚未确认", speech.call_args.kwargs["text"])
            await bridge.handle_rasc_consequences(assessment)
            self.assertEqual(stop.await_count, 1)
            state.last_auto_estop_at -= 6
            await bridge.handle_rasc_consequences(assessment)
            self.assertTrue(state.auto_estop_confirmed)
            await bridge.handle_rasc_consequences(assessment)
            self.assertEqual(stop.await_count, 2)

    async def test_http_success_needs_explicit_stop_acknowledgement(self) -> None:
        client = AsyncMock()
        client.__aenter__.return_value = client
        response = MagicMock(status_code=200)
        response.json.side_effect = [{"ok": True}, {"stopped": True}]
        client.post.return_value = response
        with patch.object(bridge.httpx, "AsyncClient", return_value=client, create=True):
            self.assertFalse((await bridge.trigger_core_robot_estop("测试"))["confirmed"])
            self.assertTrue((await bridge.trigger_core_robot_estop("测试"))["confirmed"])

    def test_sos_clear_keeps_independent_red_halo(self) -> None:
        state = EdgeStateStore()
        state.ring_sos_active = False
        state.rasc_halo_mode = "red_flash"
        self.assertEqual(state.alert_halo("warm_white"), "red_flash")
        state.rasc_halo_mode = "warm_white"
        state.manual_estop_latched = True
        self.assertEqual(state.alert_halo("warm_white"), "red_flash")


class RingSosTests(unittest.IsolatedAsyncioTestCase):
    def setUp(self) -> None:
        self.events = []
        self.deliver = AsyncMock(return_value="DISPATCHED")
        self.sos = RingSos(self.events.append, self.deliver, countdown_sec=0.05)
        self.addAsyncCleanup(self.sos.close)

    async def test_timeout_dispatches_once_and_cannot_be_cancelled(self) -> None:
        self.assertTrue(self.sos.start("测试", False))
        self.assertFalse(self.sos.start("重复", False))
        await self.sos.timer
        await self.sos.delivery
        self.deliver.assert_awaited_once()
        self.assertEqual([event["status"] for event in self.events], ["PENDING", "SENDING", "DISPATCHED"])
        self.assertFalse(self.sos.cancel())
        self.assertFalse(self.sos.confirm())

    async def test_cancel_only_applies_to_matching_pending_event(self) -> None:
        self.assertFalse(self.sos.cancel())
        self.sos.start("测试取消", False)
        timer = self.sos.timer
        self.assertFalse(self.sos.cancel("old-id"))
        self.assertTrue(self.sos.cancel(self.sos.snapshot()["id"]))
        await asyncio.gather(timer, return_exceptions=True)
        self.assertEqual(self.sos.snapshot()["status"], "CANCELLED")
        self.deliver.assert_not_awaited()

    async def test_confirm_reports_failed_delivery_and_demo_stays_local(self) -> None:
        self.deliver.return_value = "FAILED"
        self.sos.start("通知失败", False)
        self.assertTrue(self.sos.confirm(self.sos.snapshot()["id"]))
        self.assertFalse(self.sos.confirm())
        await self.sos.delivery
        self.assertEqual(self.sos.snapshot()["status"], "FAILED")
        self.sos.start("仅演示", True)
        self.assertTrue(self.sos.confirm())
        await self.sos.delivery
        self.assertEqual(self.sos.snapshot()["status"], "LOCAL_ONLY")
        self.deliver.assert_awaited_once()


if __name__ == "__main__":
    unittest.main()
