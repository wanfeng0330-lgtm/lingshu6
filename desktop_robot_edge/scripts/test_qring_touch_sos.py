"""灵枢智护 V5.1 · QRing R08_1B01 触控连击标定（收到 02 02 后 10ms 自动补发 02 04 重新上膛）。"""

from __future__ import annotations

import asyncio
import sys
import time
from collections import deque
from typing import Any

from bleak import BleakClient, BleakScanner

TARGET_MAC = sys.argv[1].strip() if len(sys.argv) > 1 else "32:30:44:37:1B:01"
UUID_RX = "6e400002-b5a3-f393-e0a9-e50e24dcca9e"
UUID_TX = "6e400003-b5a3-f393-e0a9-e50e24dcca9e"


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
    print(f"[1/2] 正在连接 R08_1B01 ({TARGET_MAC}) ...")
    devs = await BleakScanner.discover(timeout=7.0, return_adv=True)
    dev = next((d for addr, (d, _) in devs.items() if addr.lower() == TARGET_MAC.lower()), None)
    if dev is None:
        print("[!] 未扫到 R08_1B01，请确认手机蓝牙已关且指环未休眠。")
        return

    t0 = time.monotonic()
    tap_times: deque[float] = deque(maxlen=10)
    all_taps: list[float] = []
    sos_triggered = False

    async with BleakClient(dev, timeout=15.0) as client:
        loop = asyncio.get_running_loop()

        async def rearm_and_maybe_blink(blink: bool) -> None:
            try:
                if blink:
                    await client.write_gatt_char(UUID_RX, pkt(0x10))
                    await asyncio.sleep(0.15)
                # 收到 02 02 后立刻重新上膛 02 04，排查是否单发自动退出！
                await client.write_gatt_char(UUID_RX, pkt(0x02, bytes([0x04])))
            except Exception:
                pass

        def on_tx(_sender: Any, data: bytearray) -> None:
            nonlocal sos_triggered
            dt = time.monotonic() - t0
            raw = bytes(data)
            print(f"  [{dt:5.2f}s] <- {hx(raw)}")
            if raw[0] == 0x02 and raw[1] == 0x02:
                now = time.monotonic()
                gap = (now - all_taps[-1]) if all_taps else 0.0
                all_taps.append(now)
                tap_times.append(now)
                while tap_times and (now - tap_times[0]) > 8.0:
                    tap_times.popleft()
                print(f"      >>> 捕获触控事件 #{len(all_taps)}！（距上次={gap:.2f}s，8秒内累计={len(tap_times)}次）")
                just_triggered = False
                if len(tap_times) >= 3 and not sos_triggered:
                    sos_triggered = True
                    just_triggered = True
                    span = tap_times[-1] - tap_times[0]
                    print(f"\n  ============================================================")
                    print(f"  [!!!] 三击 SOS 报警触发成功！（3次总耗时 {span:.2f}s，已发 0x10 闪灯确认）")
                    print(f"  ============================================================\n")
                loop.create_task(rearm_and_maybe_blink(just_triggered))

        await client.start_notify(UUID_TX, on_tx)
        print("\n[2/2] 已开启 02 04 自动补弹模式（20 秒）：请隔 1 秒点一下、连点 5 下（或双击多试几组）！")
        await client.write_gatt_char(UUID_RX, pkt(0x02, bytes([0x04])))

        for _ in range(40):
            await asyncio.sleep(0.5)
            if sos_triggered:
                await asyncio.sleep(2.5)
                break

        await client.write_gatt_char(UUID_RX, pkt(0x02, bytes([0x06])))
        await asyncio.sleep(0.3)
        await client.stop_notify(UUID_TX)

    print("\n================ 自动补弹触控标定报告 ================")
    print(f"  累计捕获 02 02 次数 : {len(all_taps)}")
    if len(all_taps) >= 2:
        gaps = [round(all_taps[i] - all_taps[i - 1], 2) for i in range(1, len(all_taps))]
        print(f"  相邻间隔(秒)        : {gaps}")
    print(f"  三击 SOS 是否触发   : {'YES! 成功!' if sos_triggered else '未满3次'}")
    print("======================================================")


if __name__ == "__main__":
    asyncio.run(main())
