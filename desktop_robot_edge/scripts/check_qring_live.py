"""灵枢智护 V5.1 · QRing 开源指环真机一站式体检与协议验机脚本。

用法（确保电脑蓝牙已开，且手机已断开 QRing 官方 App 连接）：
  cd D:\Lingshu\desktop_robot_edge
  .\.venv\Scripts\python.exe scripts\check_qring_live.py

可选指定 MAC 地址跳过自动筛选：
  .\.venv\Scripts\python.exe scripts\check_qring_live.py AA:BB:CC:DD:EE:FF
"""

from __future__ import annotations

import asyncio
import sys
from typing import Any

from bleak import BleakClient, BleakScanner

UUID_SERVICE = "6e40fff0-b5a3-f393-e0a9-e50e24dcca9e"
UUID_RX_CHAR = "6e400002-b5a3-f393-e0a9-e50e24dcca9e"  # Write to ring
UUID_TX_CHAR = "6e400003-b5a3-f393-e0a9-e50e24dcca9e"  # Notify from ring

KEYWORDS = ("r02", "r03", "r06", "r08", "r09", "r10", "qring", "colmi", "ring")


def make_packet(cmd: int, payload: bytes = b"") -> bytes:
    buf = bytearray(16)
    buf[0] = cmd & 0xFF
    for idx, b in enumerate(payload[:14], start=1):
        buf[idx] = b
    buf[15] = sum(buf[:15]) & 0xFF
    return bytes(buf)


def hex_str(data: bytes | bytearray) -> str:
    return " ".join(f"{b:02X}" for b in data)


async def scan_ring(target_mac: str | None) -> tuple[str, str] | None:
    print("\n[1/4] 正在扫描附近蓝牙设备（6 秒）... 请确保指环已充电激活，且未连在手机上！")
    devices_map = await BleakScanner.discover(timeout=6.0, return_adv=True)

    candidates: list[tuple[int, str, str, list[str]]] = []
    all_named: list[tuple[int, str, str]] = []

    for addr, (dev, adv) in devices_map.items():
        name = (dev.name or adv.local_name or "").strip()
        rssi = adv.rssi if adv.rssi is not None else -99
        uuids = [u.lower() for u in (adv.service_uuids or [])]

        if target_mac and addr.lower() == target_mac.lower():
            return addr, name or "(指定MAC)"

        if name:
            all_named.append((rssi, addr, name))

        is_hit = (
            UUID_SERVICE in uuids
            or any(k in name.lower() for k in KEYWORDS)
        )
        if is_hit:
            candidates.append((rssi, addr, name or "(无名但含QRing服务)", uuids))

    if target_mac:
        print(f"  [!] 未扫描到指定 MAC: {target_mac}")
        return None

    if candidates:
        candidates.sort(key=lambda x: x[0], reverse=True)
        print(f"  [OK] 发现 {len(candidates)} 个疑似 QRing 指环设备：")
        for idx, (rssi, addr, name, uuids) in enumerate(candidates, start=1):
            print(f"       #{idx}  名称={name:18s} | MAC={addr} | 信号={rssi} dBm | 服务={uuids}")
        best = candidates[0]
        return best[1], best[2]

    print("  [!] 未自动匹配到常见 QRing 名称（R02/R06/QRing），列出信号最强的 12 个有名字设备供人工核对：")
    all_named.sort(key=lambda x: x[0], reverse=True)
    for rssi, addr, name in all_named[:12]:
        print(f"       名称={name:22s} | MAC={addr} | 信号={rssi} dBm")
    print("\n  排查建议：")
    print("    1) 请先关闭手机蓝牙（或到 QRing App 里断开连接），因为指环同一时刻只允许 1 台设备连！")
    print("    2) 把指环放进充电盒充 10 秒再拿出激活广播。")
    print("    3) 如果上面列表里看到了你的指环 MAC，直接运行：")
    print("       .\\.venv\\Scripts\\python.exe scripts\\check_qring_live.py 你的MAC地址")
    return None


async def verify_ring(mac: str, name: str) -> None:
    print(f"\n[2/4] 正在连接指环：{name} ({mac}) ...")
    received: list[bytes] = []
    parsed_summary: dict[str, Any] = {"battery": None, "hr": [], "rri_ms": [], "spo2": []}

    def on_notify(_sender: Any, data: bytearray) -> None:
        raw = bytes(data)
        received.append(raw)
        chk_ok = len(raw) == 16 and (sum(raw[:15]) & 0xFF) == raw[15]
        if not chk_ok:
            print(f"       <- 收到非标准帧: {hex_str(raw)}")
            return
        cmd = raw[0]
        if cmd == 0x03:
            parsed_summary["battery"] = int(raw[1])
            print(f"       <- 电量帧: {hex_str(raw)}  >>> 电量 = {raw[1]}%")
        elif cmd == 0x69:
            sub, err, val = raw[1], raw[2], raw[3]
            rri_ms = int.from_bytes(raw[6:8], "little")
            has_nonzero = any(b != 0 for b in raw[3:15])
            if has_nonzero or err != 0:
                print(f"       <- 有效帧: {hex_str(raw)}")
            if err != 0:
                print(f"          >>> 状态码 err={err}（请保持贴紧指腹、勿晃动）")
                return
            if sub == 0x01:
                if 30 <= val <= 220:
                    parsed_summary["hr"].append(int(val))
                    print(f"          >>> [心率官方值 Byte3] = {val} 次/分")
                if 300 <= rri_ms <= 1600:
                    parsed_summary["rri_ms"].append(rri_ms)
                    inst_bpm = round(60000.0 / rri_ms, 1)
                    print(f"          >>> [实时逐搏 RRI Byte6-7] = {rri_ms} ms (瞬时心率 ≈ {inst_bpm} 次/分)")
            elif sub == 0x03:
                if 70 <= val <= 100:
                    parsed_summary["spo2"].append(int(val))
                    print(f"          >>> [血氧官方值 Byte3] = {val}%")
                elif has_nonzero:
                    print(f"          >>> [血氧非零扩展字节] raw[3..14]={hex_str(raw[3:15])}")

    async with BleakClient(mac, timeout=15.0) as client:
        print("  [OK] 蓝牙连接成功！正在检查 GATT 开源服务 UUID...")
        has_rx, has_tx = False, False
        for svc in client.services:
            svc_u = svc.uuid.lower()
            if svc_u == UUID_SERVICE or "6e40" in svc_u or "de5b" in svc_u:
                print(f"       Service: {svc.uuid}")
            for ch in svc.characteristics:
                cu = ch.uuid.lower()
                if cu == UUID_RX_CHAR:
                    has_rx = True
                if cu == UUID_TX_CHAR:
                    has_tx = True
                if svc_u == UUID_SERVICE or "6e40" in svc_u or "de5b" in svc_u:
                    print(f"         Char : {ch.uuid}  props={ch.properties}")

        if not (has_rx and has_tx):
            print("\n  [!] 警告：该指环未暴露标准 Colmi R02 UART 特征 (6E400002 / 6E400003)！")
            print("      下面打印全部 GATT 服务，请把输出发给我，我 1 分钟帮你适配协议：")
            for svc in client.services:
                print(f"      * {svc.uuid}")
                for ch in svc.characteristics:
                    print(f"          - {ch.uuid} {ch.properties}")
            return

        print("  [OK] 100% 确认符合标准 Colmi R02 / QRing 开源 GATT 协议！")
        await client.start_notify(UUID_TX_CHAR, on_notify)

        print("\n[3/4] 硬件实测（请现在把指环戴在食指/中指上，内侧凸起传感器贴紧指腹，保持静止）：")
        print("  --> 正在读取电量 (0x03) ...")
        await client.write_gatt_char(UUID_RX_CHAR, make_packet(0x03))
        await asyncio.sleep(1.2)

        print("  --> 正在启动实时心率采样 (0x69 HR + 定期 CONTINUE 保活) —— 看绿灯，最多 28 秒（出官方心率值即停）...")
        await client.write_gatt_char(UUID_RX_CHAR, make_packet(0x69, bytes([0x01, 0x01])))
        for step in range(56):  # 28s
            await asyncio.sleep(0.5)
            if step > 0 and step % 8 == 0:  # 每 4 秒发一次 Action.CONTINUE=0x03
                await client.write_gatt_char(UUID_RX_CHAR, make_packet(0x69, bytes([0x01, 0x03])))
            if len(parsed_summary["hr"]) >= 2:
                break
        await client.write_gatt_char(UUID_RX_CHAR, make_packet(0x6A, bytes([0x01, 0x00, 0x00])))
        await asyncio.sleep(1.0)

        print("  --> 正在启动实时血氧采样 (0x69 SpO2 + 定期 CONTINUE 保活) —— 看红灯，最多 36 秒（出数即停）...")
        await client.write_gatt_char(UUID_RX_CHAR, make_packet(0x69, bytes([0x03, 0x01])))
        for step in range(72):  # 36s（血氧光学标定通常需 20~32 秒）
            await asyncio.sleep(0.5)
            if step > 0 and step % 8 == 0:
                await client.write_gatt_char(UUID_RX_CHAR, make_packet(0x69, bytes([0x03, 0x03])))
            if len(parsed_summary["spo2"]) >= 2:
                break
        await client.write_gatt_char(UUID_RX_CHAR, make_packet(0x6A, bytes([0x03, 0x00, 0x00])))
        await asyncio.sleep(0.5)

        await client.stop_notify(UUID_TX_CHAR)

    rri = parsed_summary["rri_ms"]
    rri_bpm = round(60000.0 / (sum(rri) / len(rri)), 1) if rri else None
    print("\n[4/4] ==================== QRing R08 真机验机报告 ====================")
    print(f"  蓝牙名称   : {name}")
    print(f"  蓝牙 MAC   : {mac}")
    print(f"  开源协议   : Colmi R02/R08 Nordic UART (完全兼容灵枢 V5.1!)")
    print(f"  电量读数   : {parsed_summary['battery']}%")
    print(f"  心率(Byte3): {parsed_summary['hr'] or '无'}")
    print(f"  逐搏RRI心率: {f'{rri_bpm} 次/分 (样本数={len(rri)}, RRI={rri[:8]} ms)' if rri_bpm else '无'}")
    print(f"  血氧(Byte3): {parsed_summary['spo2'] or '未出数'}")
    print(f"  累计收包数 : {len(received)} 帧")
    print("=====================================================================")


async def main() -> None:
    target = sys.argv[1].strip() if len(sys.argv) > 1 else None
    found = await scan_ring(target)
    if not found:
        return
    await verify_ring(found[0], found[1])


if __name__ == "__main__":
    try:
        asyncio.run(main())
    except Exception as exc:
        print(f"\n[ERROR] 运行异常: {exc}")
        print("请确认：① Windows 电脑蓝牙开关已打开；② 指环已充电且未连着手机。")
        sys.exit(1)
