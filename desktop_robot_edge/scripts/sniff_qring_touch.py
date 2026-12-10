"""灵枢智护 V5.1 · QRing R08_1B01 触控与手势事件实时抓包诊断脚本。

用途：
  1. 列出指环全部 GATT 服务（核查是否带 BLE HID 0x1812 或私有触控特征）；
  2. 订阅指环上所有支持 notify 的特征通道；
  3. 分别在「原生默认态」和「0x02 0x04 手势/拍照监听态」下，实时打印你点击指环发出的全部原始字节帧！
"""

from __future__ import annotations

import asyncio
import sys
import time
from typing import Any

from bleak import BleakClient, BleakScanner

TARGET_MAC = sys.argv[1].strip() if len(sys.argv) > 1 else "32:30:44:37:1B:01"
UUID_RX = "6e400002-b5a3-f393-e0a9-e50e24dcca9e"


def pkt(cmd: int, payload: bytes = b"") -> bytes:
    b = bytearray(16)
    b[0] = cmd & 0xFF
    for i, v in enumerate(payload[:14], start=1):
        b[i] = v
    b[15] = sum(b[:15]) & 0xFF
    return bytes(b)


def hx(d: bytes | bytearray) -> str:
    return " ".join(f"{x:02X}" for x in d)


async def main() -> None:
    print(f"[1/4] 正在扫描并连接 {TARGET_MAC}（请确认手机蓝牙已关闭）...")
    devs = await BleakScanner.discover(timeout=7.0, return_adv=True)
    dev = None
    for addr, (d, _adv) in devs.items():
        if addr.lower() == TARGET_MAC.lower():
            dev = d
            break
    if dev is None:
        print("[!] 未扫到 R08_1B01 (32:30:44:37:1B:01)！")
        print("    附近信号最强的有名字蓝牙设备（核查是否改名或手机还连着它）：")
        named = sorted(
            [(adv.rssi or -99, addr, (d.name or adv.local_name or "").strip()) for addr, (d, adv) in devs.items() if (d.name or adv.local_name)],
            reverse=True,
        )
        for rssi, addr, nm in named[:8]:
            print(f"      - {nm:22s} | {addr} | {rssi} dBm")
        return

    t_start = time.monotonic()
    events: list[tuple[float, str, bytes]] = []

    def make_cb(char_uuid: str):
        def _cb(_sender: Any, data: bytearray) -> None:
            dt = time.monotonic() - t_start
            raw = bytes(data)
            events.append((dt, char_uuid, raw))
            print(f"  [{dt:5.2f}s] <- NOTIFY ({char_uuid[:8]}): {hx(raw)}")
        return _cb

    async with BleakClient(dev, timeout=15.0) as client:
        print("\n[2/4] 列出 R08_1B01 全部 GATT 服务与特征（核查是否有 HID 0x1812 或隐藏触控通道）：")
        notify_chars: list[str] = []
        has_hid = False
        for svc in client.services:
            if "1812" in svc.uuid.lower():
                has_hid = True
            print(f"  * Service: {svc.uuid} ({svc.description})")
            for ch in svc.characteristics:
                print(f"      - Char: {ch.uuid}  props={ch.properties}")
                if "notify" in ch.properties or "indicate" in ch.properties:
                    notify_chars.append(ch.uuid)

        print(f"\n  >>> 是否包含标准 BLE HID (0x1812) 媒体遥控服务: {'是!' if has_hid else '否（纯 GATT 私有通道）'}")

        subscribed: list[str] = []
        for cu in notify_chars:
            try:
                await client.start_notify(cu, make_cb(cu))
                subscribed.append(cu)
            except Exception as exc:
                print(f"  [提示] 订阅 {cu[:8]} 跳过（可能需要系统配对）: {exc}")

        print(f"  [OK] 已同时监听 {len(subscribed)} 个通知通道！")

        # 阶段 A：原生默认态（用户先双击唤醒，再连击三下）
        print("\n[3/4] 阶段 A（12 秒 · 默认模式）：请现在【双击唤醒触控，然后连击三下指环触控区】...")
        await asyncio.sleep(12.0)

        # 阶段 B：发送 Colmi/QRing 开源手势/触控上报指令 (0x02 0x04) + 查询 0x3B
        print("\n[4/4] 阶段 B（12 秒 · 开启 0x02 0x04 手势/拍照回调模式）：请再次【连击指环三下 + 轻甩手腕】...")
        try:
            await client.write_gatt_char(UUID_RX, pkt(0x3B, bytes([0x01])))
            await asyncio.sleep(0.5)
            await client.write_gatt_char(UUID_RX, pkt(0x02, bytes([0x04])))
        except Exception as exc:
            print(f"  发送指令异常: {exc}")
        await asyncio.sleep(12.0)

        # 恢复关闭手势拍照模式
        try:
            await client.write_gatt_char(UUID_RX, pkt(0x02, bytes([0x06])))
        except Exception:
            pass
        for cu in subscribed:
            try:
                await client.stop_notify(cu)
            except Exception:
                pass

    print(f"\n================ 触控抓包结束（共捕获 {len(events)} 帧）================")
    if not events:
        print("  未捕获到 GATT 通知帧：说明触控大概率走的是系统配对 HID，或需在 QRing App 内先打开触控开关。")


if __name__ == "__main__":
    asyncio.run(main())
