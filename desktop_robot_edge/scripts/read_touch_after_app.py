"""可靠连接 R08_1B01 并纯粹监听全部通知通道 22 秒（不发任何干扰指令，专抓官方 App 开启触控后的真实电容点击包！）。"""

from __future__ import annotations

import asyncio
import sys
import time
from typing import Any

from bleak import BleakClient, BleakScanner

TARGET_MAC = sys.argv[1].strip() if len(sys.argv) > 1 else "32:30:44:37:1B:01"


def hx(d: bytes | bytearray) -> str:
    return " ".join(f"{x:02X}" for x in d)


async def main() -> None:
    print(f"[1/2] 正在搜索并连接 R08_1B01 ({TARGET_MAC}) ...", flush=True)
    dev = None
    for _ in range(3):
        devs = await BleakScanner.discover(timeout=3.5, return_adv=True)
        for a, (d, _) in devs.items():
            if a.lower() == TARGET_MAC.lower():
                dev = d
                break
        if dev is not None:
            break

    if dev is None:
        print("[!] 连续 3 轮未扫到 R08_1B01，请确认手机蓝牙已关。", flush=True)
        return

    t0 = time.monotonic()
    frames: list[tuple[float, str, bytes]] = []

    async with BleakClient(dev, timeout=12.0) as client:
        notify_chars = [
            ch.uuid
            for svc in client.services
            for ch in svc.characteristics
            if ("notify" in ch.properties or "indicate" in ch.properties)
            and "2a05" not in ch.uuid.lower()
        ]

        def make_cb(cu: str):
            def _cb(_s: Any, data: bytearray) -> None:
                dt = time.monotonic() - t0
                raw = bytes(data)
                frames.append((dt, cu, raw))
                print(f"  [{dt:5.2f}s] <- TOUCH_NOTIFY ({cu[:8]}): {hx(raw)}", flush=True)
            return _cb

        sub = []
        for cu in notify_chars:
            try:
                await client.start_notify(cu, make_cb(cu))
                sub.append(cu)
            except Exception as exc:
                print(f"  [跳过] {cu[:8]}: {exc}", flush=True)

        print(f"[2/2] CONNECTED! 已监听 {len(sub)} 个通道 ({[u[:8] for u in sub]})，现在开始 22 秒纯电容触控抓包！", flush=True)
        await asyncio.sleep(22.0)

        for cu in sub:
            try:
                await client.stop_notify(cu)
            except Exception:
                pass

    print(f"================ 抓包结束（共捕获 {len(frames)} 帧）================", flush=True)


if __name__ == "__main__":
    asyncio.run(main())
