"""QRing 开源智能指环蓝牙采集与 5–10m 归家围栏服务。

通信协议（Colmi R02 / R08 / QRing 开源协议）：
- Nordic UART Service UUID: 6E40FFF0-B5A3-F393-E0A9-E50E24DCCA9E
- Write Characteristic UUID: 6E400002-B5A3-F393-E0A9-E50E24DCCA9E
- Notify Characteristic UUID: 6E400003-B5A3-F393-E0A9-E50E24DCCA9E
- 16 字节定长包，第 16 字节为前 15 字节求和 mod 256 校验和。

Windows 实机关键特性：
- 当指环已配对到 Windows 蓝牙以启用纯电容触控 HID (0x1812) 时，指环会停止对外发 BLE 广播包，
  导致标准 BleakScanner 扫不到；本服务优先走 Windows WinRT `BluetoothLEDevice.from_bluetooth_address_async`
  直连已配对设备的 6E40FFF0 私有 GATT 服务，实现「真实电量/心率/血氧采集」与「Windows 纯电容触控三击报警」
  100% 并发共存、互不抢占！
- 当指环未在 Windows 配对或处于非 Windows 系统时，自动回退到标准 bleak 广播扫描模式。
"""

from __future__ import annotations

import asyncio
import logging
import os
import time
from typing import Any, Awaitable, Callable

from .config import settings
from .state_store import state_store, utc_now_iso

logger = logging.getLogger("lingshu.edge.qring")

QRING_SERVICE_UUID = "6e40fff0-b5a3-f393-e0a9-e50e24dcca9e"
QRING_RX_CHAR_UUID = "6e400002-b5a3-f393-e0a9-e50e24dcca9e"
QRING_TX_CHAR_UUID = "6e400003-b5a3-f393-e0a9-e50e24dcca9e"


def build_colmi_packet(command: int, payload: bytes = b"") -> bytes:
    """构造 Colmi R02 / R08 / QRing 16 字节标准校验包。"""
    buf = bytearray(16)
    buf[0] = command & 0xFF
    for idx, b in enumerate(payload[:14], start=1):
        buf[idx] = b
    buf[15] = sum(buf[:15]) & 0xFF
    return bytes(buf)


def parse_colmi_realtime_packet(data: bytes) -> dict[str, int] | None:
    """解析 QRing 实时心率(0x69 sub=0x01) / 血氧(0x69 sub=0x03) / 电量(0x03) 通知帧。"""
    if len(data) < 16 or (sum(data[:15]) & 0xFF) != data[15]:
        return None
    cmd = data[0]
    if cmd == 0x03:
        bat = int(data[1])
        if 0 <= bat <= 100:
            return {"battery_pct": bat}
        return None
    if cmd == 0x69:
        sub = data[1]
        err = data[2]
        val = int(data[3])
        rri_ms = int.from_bytes(data[6:8], "little")
        if err != 0:
            return None
        if sub == 0x01:
            if 30 <= val <= 220:
                return {"heart_rate_bpm": val}
            if 300 <= rri_ms <= 1600:
                return {"heart_rate_bpm": round(60000 / rri_ms)}
        if sub == 0x03 and 70 <= val <= 100:
            return {"spo2_pct": val}
    return None


class QRingMonitorService:
    """后台异步守护任务：维护蓝牙归家围栏 (AWAY -> HOME) 并定时/按需读取真机指环电量、心率与血氧。"""

    def __init__(
        self,
        on_arrive_home: Callable[[], Awaitable[None]],
        on_vitals_updated: Callable[[dict[str, Any]], Awaitable[None]] | None = None,
    ) -> None:
        self._on_arrive_home = on_arrive_home
        self._on_vitals_updated = on_vitals_updated
        self._task: asyncio.Task[None] | None = None
        self._stop_event = asyncio.Event()
        self._poll_lock = asyncio.Lock()
        self._last_seen_ts: float = 0.0
        self._last_measured_ts: float = 0.0
        self._measuring: bool = False

    @property
    def measuring(self) -> bool:
        return self._measuring

    def start(self) -> None:
        if not settings.qring_enabled or not settings.qring_mac:
            logger.info(
                "QRing 蓝牙采集处于模拟/手动注入模式（如需直连真机，请在 .env 配置 QRING_ENABLED=true 与 QRING_MAC_ADDRESS）"
            )
            return
        self._stop_event.clear()
        self._task = asyncio.create_task(self._run_loop(), name="qring-ble-monitor")

    async def stop(self) -> None:
        self._stop_event.set()
        if self._task:
            self._task.cancel()
            try:
                await self._task
            except asyncio.CancelledError:
                pass

    async def poll_now(self, measure_hr: bool = True, measure_spo2: bool = True, force_live: bool = True) -> dict[str, Any]:
        """立即执行一次真机指环采样（支持控制台按钮按需触发）。"""
        mac = settings.qring_mac
        if not mac:
            return {"ok": False, "error": "未配置 QRING_MAC_ADDRESS"}
        async with self._poll_lock:
            return await self._poll_device(
                mac=mac,
                measure_hr=measure_hr,
                measure_spo2=measure_spo2,
                force_live=force_live,
            )

    async def _run_loop(self) -> None:
        mac = settings.qring_mac
        poll_sec = max(60, settings.qring_poll_sec)
        poll_min = round(poll_sec / 60.0, 1)
        logger.info(
            "启动 QRing 蓝牙归家围栏与真机生命体征守护 | MAC=%s | 省电检测周期=%s 分钟 (%ds)",
            mac,
            poll_min,
            poll_sec,
        )

        # 启动后先快速做一次首次同步（电量 + 心率），随后进入低功耗长周期（默认 30 分钟/次）
        first_cycle = True
        while not self._stop_event.is_set():
            try:
                async with self._poll_lock:
                    if first_cycle:
                        await self._poll_device(mac=mac, measure_hr=True, measure_spo2=False, force_live=False)
                        first_cycle = False
                    else:
                        await self._poll_device(mac=mac, measure_hr=True, measure_spo2=True, force_live=False)
            except asyncio.CancelledError:
                raise
            except Exception as exc:
                logger.warning("QRing BLE 轮询异常（将在下周期重试）: %s", exc)

            try:
                await asyncio.wait_for(self._stop_event.wait(), timeout=poll_sec)
            except asyncio.TimeoutError:
                pass

    async def _poll_device(
        self,
        mac: str,
        measure_hr: bool = True,
        measure_spo2: bool = False,
        force_live: bool = False,
    ) -> dict[str, Any]:
        self._measuring = True
        try:
            # Windows 下优先直连已配对 WinRT GATT（不抢占 HID 触控，且无需指环发广播！）
            if os.name == "nt":
                res = await self._poll_via_winrt(mac, measure_hr=measure_hr, measure_spo2=measure_spo2)
                if res.get("ok"):
                    await self._apply_live_result(res, force_live=force_live)
                    return res

            # 回退：标准 bleak 扫描连接（用于未在 Windows 配对的广播态指环 / Linux / macOS）
            res = await self._poll_via_bleak(mac, measure_hr=measure_hr, measure_spo2=measure_spo2)
            if res.get("ok"):
                await self._apply_live_result(res, force_live=force_live)
                return res

            # 若两种途径均未连上，检查是否超过离家超时阈值
            now = time.monotonic()
            if self._last_seen_ts > 0 and (now - self._last_seen_ts) >= settings.qring_away_timeout_sec:
                if state_store.qring.presence_state != "AWAY":
                    logger.info("QRing 超时未见，状态切换为离家 (AWAY)")
                    state_store.qring.presence_state = "AWAY"
                    state_store.qring.connected = False
                    state_store.qring.update_vitals(None, None, clear_missing=True)
                    state_store.qring.updated_at = utc_now_iso()
                    if self._on_vitals_updated:
                        await self._on_vitals_updated({"event": "away"})
            return res
        finally:
            self._measuring = False

    async def _apply_live_result(self, res: dict[str, Any], force_live: bool = False) -> None:
        now = time.monotonic()
        prev_state = state_store.qring.presence_state
        self._last_seen_ts = now
        self._last_measured_ts = now

        # 如果用户正在做控制台模拟红灯演示（source=="simulated"）且本次后台轮询没测到真机新心率，不破坏演练状态
        keep_simulated_vitals = (
            (not force_live)
            and state_store.qring.source == "simulated"
            and res.get("heart_rate_bpm") is None
            and res.get("spo2_pct") is None
        )

        state_store.qring.connected = True
        state_store.qring.presence_state = "HOME"
        if res.get("rssi") is not None:
            state_store.qring.rssi = res["rssi"]
        if res.get("battery_pct") is not None:
            state_store.qring.battery_pct = int(res["battery_pct"])

        if not keep_simulated_vitals:
            source = res.get("source", "winrt_ble_live")
            source_changed = state_store.qring.source != source
            state_store.qring.source = source
            state_store.qring.update_vitals(
                res.get("heart_rate_bpm"), res.get("spo2_pct"),
                clear_missing=(prev_state != "HOME" or source_changed),
            )

        state_store.qring.updated_at = utc_now_iso()

        if prev_state == "AWAY":
            logger.info("检测到 QRing 从离家进入归家围栏（AWAY -> HOME），触发迎宾回调！")
            await self._on_arrive_home()

        if self._on_vitals_updated:
            await self._on_vitals_updated(res)

    async def _poll_via_winrt(self, mac: str, measure_hr: bool, measure_spo2: bool) -> dict[str, Any]:
        try:
            from winrt.windows.devices.bluetooth import BluetoothCacheMode, BluetoothLEDevice
            from winrt.windows.devices.bluetooth.genericattributeprofile import (
                GattClientCharacteristicConfigurationDescriptorValue as CCCD,
            )
            from winrt.windows.storage.streams import DataReader, DataWriter
        except ImportError:
            return {"ok": False, "error": "winrt bluetooth 模块不可用"}

        mac_int = int(mac.replace(":", "").replace("-", ""), 16)
        dev = None
        tx = None
        token = None
        try:
            dev = await asyncio.wait_for(
                BluetoothLEDevice.from_bluetooth_address_async(mac_int),
                timeout=6.0,
            )
            if dev is None:
                return {"ok": False, "error": f"WinRT 未找到已配对指环 {mac}"}

            svcs_res = await asyncio.wait_for(
                dev.get_gatt_services_async(BluetoothCacheMode.UNCACHED),
                timeout=8.0,
            )
            if svcs_res.status != 0 or svcs_res.services.size == 0:
                svcs_res = await asyncio.wait_for(
                    dev.get_gatt_services_async(BluetoothCacheMode.CACHED),
                    timeout=5.0,
                )

            rx = None
            for svc in svcs_res.services:
                if str(svc.uuid).lower() == QRING_SERVICE_UUID:
                    ch_res = await asyncio.wait_for(
                        svc.get_characteristics_async(BluetoothCacheMode.UNCACHED),
                        timeout=6.0,
                    )
                    for ch in ch_res.characteristics:
                        u = str(ch.uuid).lower()
                        if u == QRING_RX_CHAR_UUID:
                            rx = ch
                        elif u == QRING_TX_CHAR_UUID:
                            tx = ch
                    break

            if rx is None or tx is None:
                return {"ok": False, "error": "未找到 QRing 6E40FFF0 GATT 特征（指环可能未通电或超出蓝牙范围）"}

            def _to_ibuf(data: bytes):
                w = DataWriter()
                w.write_bytes(data)
                return w.detach_buffer()

            result: dict[str, Any] = {
                "ok": False,
                "source": "winrt_ble_live",
                "device_name": getattr(dev, "name", "") or "R08_1B01",
                "battery_pct": None,
                "heart_rate_bpm": None,
                "spo2_pct": None,
                "frames": 0,
            }
            hr_official: list[int] = []
            hr_rri: list[int] = []
            spo2_vals: list[int] = []

            def _on_val(_sender, args) -> None:
                try:
                    buf = args.characteristic_value
                    reader = DataReader.from_buffer(buf)
                    raw = bytes(reader.read_byte() for _ in range(buf.length))
                    result["frames"] += 1
                    parsed = parse_colmi_realtime_packet(raw)
                    if not parsed:
                        return
                    if "battery_pct" in parsed:
                        result["battery_pct"] = parsed["battery_pct"]
                    if "heart_rate_bpm" in parsed:
                        # 区分 Byte3 官方值与 RRI 推算值
                        if raw[0] == 0x69 and raw[1] == 0x01 and 30 <= raw[3] <= 220:
                            hr_official.append(parsed["heart_rate_bpm"])
                        else:
                            hr_rri.append(parsed["heart_rate_bpm"])
                    if "spo2_pct" in parsed:
                        spo2_vals.append(parsed["spo2_pct"])
                except Exception:
                    pass

            token = tx.add_value_changed(_on_val)
            cccd_status = await asyncio.wait_for(
                tx.write_client_characteristic_configuration_descriptor_async(CCCD.NOTIFY),
                timeout=6.0,
            )
            if cccd_status != 0:
                return {"ok": False, "error": f"订阅 QRing 通知失败 (status={cccd_status})"}

            # 1) 查询电量 (0x03) — 几乎瞬时返回，确认指环在线且蓝牙可达
            await asyncio.wait_for(rx.write_value_async(_to_ibuf(build_colmi_packet(0x03))), timeout=4.0)
            await asyncio.sleep(0.8)

            if result["battery_pct"] is not None or result["frames"] > 0 or int(dev.connection_status) == 1:
                result["ok"] = True

            # 2) 实时心率采样 (0x69 sub=0x01 + 每 4 秒 CONTINUE=0x03 保活，出官方值或 4 个有效 RRI 立刻停)
            if measure_hr and result["ok"]:
                await asyncio.wait_for(
                    rx.write_value_async(_to_ibuf(build_colmi_packet(0x69, bytes([0x01, 0x01])))),
                    timeout=4.0,
                )
                for step in range(36):  # 最长 18 秒
                    await asyncio.sleep(0.5)
                    if step > 0 and step % 8 == 0:
                        await asyncio.wait_for(
                            rx.write_value_async(_to_ibuf(build_colmi_packet(0x69, bytes([0x01, 0x03])))),
                            timeout=4.0,
                        )
                    if len(hr_official) >= 1 or len(hr_rri) >= 4:
                        break
                await asyncio.wait_for(
                    rx.write_value_async(_to_ibuf(build_colmi_packet(0x6A, bytes([0x01, 0x00, 0x00])))),
                    timeout=4.0,
                )
                await asyncio.sleep(0.3)

            # 3) 实时血氧采样 (0x69 sub=0x03 + CONTINUE 保活；仅在检测到佩戴或显式请求时跑，省电！)
            wearing_hint = bool(hr_official or hr_rri)
            if measure_spo2 and result["ok"] and (wearing_hint or not measure_hr):
                await asyncio.wait_for(
                    rx.write_value_async(_to_ibuf(build_colmi_packet(0x69, bytes([0x03, 0x01])))),
                    timeout=4.0,
                )
                for step in range(48):  # 最长 24 秒
                    await asyncio.sleep(0.5)
                    if step > 0 and step % 8 == 0:
                        await asyncio.wait_for(
                            rx.write_value_async(_to_ibuf(build_colmi_packet(0x69, bytes([0x03, 0x03])))),
                            timeout=4.0,
                        )
                    if len(spo2_vals) >= 1:
                        break
                await asyncio.wait_for(
                    rx.write_value_async(_to_ibuf(build_colmi_packet(0x6A, bytes([0x03, 0x00, 0x00])))),
                    timeout=4.0,
                )
                await asyncio.sleep(0.3)

            if hr_official:
                result["heart_rate_bpm"] = hr_official[-1]
            elif hr_rri:
                result["heart_rate_bpm"] = round(sum(hr_rri[-4:]) / len(hr_rri[-4:]))
            if spo2_vals:
                result["spo2_pct"] = spo2_vals[-1]

            result["wearing"] = bool(result["heart_rate_bpm"] is not None or result["spo2_pct"] is not None)
            logger.info(
                "QRing WinRT 真机同步完成 | 设备=%s | 电量=%s%% | 心率=%s | 血氧=%s | 佩戴=%s | 帧数=%d",
                result["device_name"],
                result["battery_pct"],
                result["heart_rate_bpm"],
                result["spo2_pct"],
                result["wearing"],
                result["frames"],
            )
            return result
        except Exception as exc:
            return {"ok": False, "error": f"WinRT GATT 访问异常: {exc}"}
        finally:
            if tx is not None:
                try:
                    await asyncio.wait_for(
                        tx.write_client_characteristic_configuration_descriptor_async(CCCD.NONE),
                        timeout=3.0,
                    )
                except Exception:
                    pass
                if token is not None:
                    try:
                        tx.remove_value_changed(token)
                    except Exception:
                        pass
            if dev is not None:
                try:
                    dev.close()
                except Exception:
                    pass

    async def _poll_via_bleak(self, mac: str, measure_hr: bool, measure_spo2: bool) -> dict[str, Any]:
        try:
            from bleak import BleakClient, BleakScanner
        except ImportError:
            return {"ok": False, "error": "未安装 bleak"}

        device = await BleakScanner.find_device_by_address(mac, timeout=5.0)
        if device is None:
            return {"ok": False, "error": f"未扫描到广播中的指环 {mac}"}

        result: dict[str, Any] = {
            "ok": True,
            "source": "ble_live",
            "rssi": getattr(device, "rssi", None),
            "battery_pct": None,
            "heart_rate_bpm": None,
            "spo2_pct": None,
        }

        def _handle_notify(_sender: int, data: bytearray) -> None:
            parsed = parse_colmi_realtime_packet(bytes(data))
            if parsed:
                result.update(parsed)

        async with BleakClient(device, timeout=10.0) as client:
            await client.start_notify(QRING_TX_CHAR_UUID, _handle_notify)
            await client.write_gatt_char(QRING_RX_CHAR_UUID, build_colmi_packet(0x03))
            await asyncio.sleep(0.5)
            if measure_hr:
                await client.write_gatt_char(QRING_RX_CHAR_UUID, build_colmi_packet(0x69, bytes([0x01, 0x01])))
                for step in range(28):
                    await asyncio.sleep(0.5)
                    if step > 0 and step % 8 == 0:
                        await client.write_gatt_char(QRING_RX_CHAR_UUID, build_colmi_packet(0x69, bytes([0x01, 0x03])))
                    if result["heart_rate_bpm"] is not None:
                        break
                await client.write_gatt_char(QRING_RX_CHAR_UUID, build_colmi_packet(0x6A, bytes([0x01, 0x00, 0x00])))
                await asyncio.sleep(0.3)
            if measure_spo2 and result["heart_rate_bpm"] is not None:
                await client.write_gatt_char(QRING_RX_CHAR_UUID, build_colmi_packet(0x69, bytes([0x03, 0x01])))
                for step in range(40):
                    await asyncio.sleep(0.5)
                    if step > 0 and step % 8 == 0:
                        await client.write_gatt_char(QRING_RX_CHAR_UUID, build_colmi_packet(0x69, bytes([0x03, 0x03])))
                    if result["spo2_pct"] is not None:
                        break
                await client.write_gatt_char(QRING_RX_CHAR_UUID, build_colmi_packet(0x6A, bytes([0x03, 0x00, 0x00])))
            await client.stop_notify(QRING_TX_CHAR_UUID)
        return result
