"""灵枢智护 V5.1 · QRing R08_1B01 全隐藏能力真机探测脚本（安全无损，测完自动关传感器）。"""

from __future__ import annotations

import asyncio
import sys
from typing import Any

from bleak import BleakClient, BleakScanner

TARGET_MAC = sys.argv[1].strip() if len(sys.argv) > 1 else "32:30:44:37:1B:01"

UUID_RX = "6e400002-b5a3-f393-e0a9-e50e24dcca9e"
UUID_TX = "6e400003-b5a3-f393-e0a9-e50e24dcca9e"
UUID_BIG_RX = "de5bf72a-d711-4e47-af26-65e3012a5dc7"
UUID_BIG_TX = "de5bf729-d711-4e47-af26-65e3012a5dc7"


def pkt(cmd: int, payload: bytes = b"") -> bytes:
    b = bytearray(16)
    b[0] = cmd & 0xFF
    for i, v in enumerate(payload[:14], start=1):
        b[i] = v
    b[15] = sum(b[:15]) & 0xFF
    return bytes(b)


def hx(d: bytes | bytearray) -> str:
    return " ".join(f"{x:02X}" for x in d)


def s12(hi: int, lo: int) -> int:
    v = ((hi << 4) | (lo & 0x0F)) & 0xFFF
    return v - 4096 if v >= 2048 else v


async def main() -> None:
    print(f"正在连接 {TARGET_MAC} 进行全能力探测...")
    dev = await BleakScanner.find_device_by_address(TARGET_MAC, timeout=7.0)
    if dev is None:
        print("[!] 未扫到指环，请确认手机蓝牙已关且指环在电脑旁。")
        return

    hits: dict[str, list[bytes]] = {"uart": [], "big": [], "a1_acc": [], "a1_ppg": [], "a1_spo2": []}

    def on_uart(_s: Any, data: bytearray) -> None:
        raw = bytes(data)
        hits["uart"].append(raw)
        if raw[0] == 0xA1 and len(raw) == 16:
            sub = raw[1]
            if sub == 0x03:  # 3-axis accelerometer
                hits["a1_acc"].append(raw)
                if len(hits["a1_acc"]) <= 3:
                    y = s12(raw[2], raw[3])
                    z = s12(raw[4], raw[5])
                    x = s12(raw[6], raw[7])
                    print(f"    [3轴加速度计 0xA1-03] 样本#{len(hits['a1_acc'])}: X={x:+5d}, Y={y:+5d}, Z={z:+5d}  (raw={hx(raw[:9])})")
            elif sub == 0x02:  # raw PPG
                hits["a1_ppg"].append(raw)
                if len(hits["a1_ppg"]) <= 2:
                    ppg = (raw[2] << 8) | raw[3]
                    print(f"    [原始PPG光学 0xA1-02] 样本#{len(hits['a1_ppg'])}: PPG={ppg}  (raw={hx(raw[:9])})")
            elif sub == 0x01:  # raw SpO2
                hits["a1_spo2"].append(raw)
                if len(hits["a1_spo2"]) <= 2:
                    print(f"    [原始SpO2红光 0xA1-01] 样本#{len(hits['a1_spo2'])}: raw={hx(raw[:9])}")
            return
        print(f"    <- UART [{raw[0]:02X}]: {hx(raw)}")

    def on_big(_s: Any, data: bytearray) -> None:
        raw = bytes(data)
        hits["big"].append(raw)
        if len(hits["big"]) <= 4:
            print(f"    <- BIG_DATA ({len(raw)}B): {hx(raw[:20])}")

    async with BleakClient(dev, timeout=15.0) as client:
        # 1. 标准蓝牙设备信息（固件/硬件版本）
        print("\n[1] 读取标准设备信息 (0x180A):")
        for svc in client.services:
            if "180a" in svc.uuid.lower():
                for ch in svc.characteristics:
                    if "read" in ch.properties:
                        try:
                            val = await client.read_gatt_char(ch.uuid)
                            print(f"    {ch.description or ch.uuid}: {val.decode('utf-8', errors='ignore')}")
                        except Exception:
                            pass

        await client.start_notify(UUID_TX, on_uart)
        try:
            await client.start_notify(UUID_BIG_TX, on_big)
        except Exception:
            pass

        # 2. 查电量 + 定时心率设置 + 定时血氧设置 + 定时HRV设置 + 步数
        tests = [
            ("电量 (0x03)", 0x03, b""),
            ("定时自动心率设置 (0x16)", 0x16, bytes([0x01])),
            ("定时自动血氧设置 (0x2C)", 0x2C, bytes([0x01])),
            ("定时自动HRV设置 (0x38)", 0x38, bytes([0x01])),
            ("今日活动步数/热量 (0x43)", 0x43, bytes([0x00, 0x0F, 0x00, 0x5F, 0x01])),
            ("找指环闪灯 (0x10)", 0x10, b""),
        ]
        for label, cmd, pl in tests:
            print(f"\n[测试] {label}:")
            await client.write_gatt_char(UUID_RX, pkt(cmd, pl))
            await asyncio.sleep(0.9)

        # 3. 探测大数据通道睡眠记录 (0xBC 0x27)
        print("\n[测试] 大数据通道睡眠分期查询 (0xBC 0x27):")
        try:
            await client.write_gatt_char(UUID_BIG_RX, bytes([0xBC, 0x27, 0x01, 0x00, 0xFF, 0x00, 0xFF]))
            await asyncio.sleep(1.0)
        except Exception as exc:
            print(f"    大数据查询异常: {exc}")

        # 4. 探测原始 3 轴加速度计 + 原始 PPG 实时流 (0xA1 0x04 -> 等 3 秒 -> 0xA1 0x02 关)
        print("\n[测试] 原始三轴加速度计 + 原始 PPG 实时流 (0xA1 0x04，采样 3 秒后自动关闭):")
        await client.write_gatt_char(UUID_RX, pkt(0xA1, bytes([0x04])))
        await asyncio.sleep(3.0)
        await client.write_gatt_char(UUID_RX, pkt(0xA1, bytes([0x02])))
        await asyncio.sleep(0.5)

        await client.stop_notify(UUID_TX)
        try:
            await client.stop_notify(UUID_BIG_TX)
        except Exception:
            pass

    print("\n================ R08_1B01 全能力真机探测汇总 ================")
    print(f"  UART 控制响应总帧数 : {len(hits['uart'])}")
    print(f"  3轴加速度计 (0xA1-03): {len(hits['a1_acc'])} 帧  ({'支持! 可做跌倒冲击/甩手急停/敲击手势!' if hits['a1_acc'] else '未触发'})")
    print(f"  原始PPG波形 (0xA1-02): {len(hits['a1_ppg'])} 帧  ({'支持! 可做自研脉搏波/情绪HRV算法!' if hits['a1_ppg'] else '未触发'})")
    print(f"  原始SpO2红光(0xA1-01): {len(hits['a1_spo2'])} 帧  ({'支持!' if hits['a1_spo2'] else '未触发'})")
    print(f"  大数据睡眠通道(0xBC) : {len(hits['big'])} 帧")
    print("=============================================================")


if __name__ == "__main__":
    asyncio.run(main())
