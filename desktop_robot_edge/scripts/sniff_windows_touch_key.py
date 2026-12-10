"""灵枢智护 V5.1 · R08_1B01 系统配对后纯电容触控（上滑/下滑/单击/双击）全事件抓取器。

同时捕获：键盘/媒体键、鼠标左右键、鼠标滚轮、以及刷视频类指环常用的「触摸屏/鼠标快速上下拖拽(Swipe)」！
结果实时打印在窗口并自动保存到 D:\Lingshu\desktop_robot_edge\touch_capture_log.txt。
"""

from __future__ import annotations

import ctypes
import ctypes.wintypes as wt
from pathlib import Path
import time

LOG_PATH = Path(r"D:\Lingshu\desktop_robot_edge\touch_capture_log.txt")
user32 = ctypes.windll.user32

WH_KEYBOARD_LL = 13
WH_MOUSE_LL = 14
WM_KEYDOWN = 0x0100
WM_SYSKEYDOWN = 0x0104
WM_MOUSEMOVE = 0x0200
WM_LBUTTONDOWN = 0x0201
WM_LBUTTONUP = 0x0202
WM_RBUTTONDOWN = 0x0204
WM_MOUSEWHEEL = 0x020A

VK_NAMES = {
    0xAF: "VOLUME_UP", 0xAE: "VOLUME_DOWN", 0xAD: "VOLUME_MUTE",
    0xB0: "MEDIA_NEXT_TRACK", 0xB1: "MEDIA_PREV_TRACK",
    0xB2: "MEDIA_STOP", 0xB3: "MEDIA_PLAY_PAUSE",
    0x26: "UP_ARROW", 0x28: "DOWN_ARROW", 0x25: "LEFT_ARROW", 0x27: "RIGHT_ARROW",
    0x21: "PAGE_UP", 0x22: "PAGE_DOWN", 0x0D: "ENTER", 0x20: "SPACE", 0x1B: "ESC",
}


class KBDLLHOOKSTRUCT(ctypes.Structure):
    _fields_ = [
        ("vkCode", wt.DWORD), ("scanCode", wt.DWORD), ("flags", wt.DWORD),
        ("time", wt.DWORD), ("dwExtraInfo", ctypes.POINTER(ctypes.c_ulong)),
    ]


class MSLLHOOKSTRUCT(ctypes.Structure):
    _fields_ = [
        ("pt", wt.POINT), ("mouseData", wt.DWORD), ("flags", wt.DWORD),
        ("time", wt.DWORD), ("dwExtraInfo", ctypes.POINTER(ctypes.c_ulong)),
    ]


HOOKPROC = ctypes.WINFUNCTYPE(ctypes.c_long, ctypes.c_int, wt.WPARAM, wt.LPARAM)
user32.CallNextHookEx.argtypes = [wt.HHOOK, ctypes.c_int, wt.WPARAM, wt.LPARAM]
user32.CallNextHookEx.restype = ctypes.c_long

t0 = time.monotonic()
captured: list[str] = []
drag_start: tuple[int, int, float] | None = None
last_move_pt: tuple[int, int] | None = None
last_move_log_t = 0.0


def record(msg: str) -> None:
    captured.append(msg)
    print(" ", msg, flush=True)


def kb_cb(nCode: int, wParam: int, lParam: int) -> int:
    if nCode >= 0 and wParam in (WM_KEYDOWN, WM_SYSKEYDOWN):
        kb = ctypes.cast(lParam, ctypes.POINTER(KBDLLHOOKSTRUCT)).contents
        vk = int(kb.vkCode)
        name = VK_NAMES.get(vk, f"VK_0x{vk:02X}")
        record(f"[{time.monotonic()-t0:5.2f}s] KEY: {name} (vk=0x{vk:02X}, scan=0x{kb.scanCode:02X}, flags=0x{kb.flags:02X})")
    return user32.CallNextHookEx(None, nCode, wParam, lParam)


def ms_cb(nCode: int, wParam: int, lParam: int) -> int:
    global drag_start, last_move_pt, last_move_log_t
    if nCode >= 0:
        ms = ctypes.cast(lParam, ctypes.POINTER(MSLLHOOKSTRUCT)).contents
        x, y = int(ms.pt.x), int(ms.pt.y)
        now = time.monotonic()
        if wParam == WM_MOUSEWHEEL:
            delta = ctypes.c_short(ms.mouseData >> 16).value
            record(f"[{now-t0:5.2f}s] WHEEL: delta={delta:+d} at ({x},{y}) flags=0x{ms.flags:02X}")
        elif wParam == WM_LBUTTONDOWN:
            drag_start = (x, y, now)
            record(f"[{now-t0:5.2f}s] LBTN_DOWN at ({x},{y}) flags=0x{ms.flags:02X}")
        elif wParam == WM_LBUTTONUP:
            extra = ""
            if drag_start is not None:
                dx, dy, dt = x - drag_start[0], y - drag_start[1], now - drag_start[2]
                extra = f" (dx={dx:+d}, dy={dy:+d}, dt={dt:.2f}s)"
                drag_start = None
            record(f"[{now-t0:5.2f}s] LBTN_UP   at ({x},{y}){extra}")
        elif wParam == WM_RBUTTONDOWN:
            record(f"[{now-t0:5.2f}s] RBTN_DOWN at ({x},{y})")
        elif wParam == WM_MOUSEMOVE:
            if last_move_pt is not None:
                dist = abs(x - last_move_pt[0]) + abs(y - last_move_pt[1])
                if dist >= 30 and (now - last_move_log_t) >= 0.15:
                    last_move_log_t = now
                    record(f"[{now-t0:5.2f}s] MOVE_JUMP: ({last_move_pt[0]},{last_move_pt[1]}) -> ({x},{y}) dy={y-last_move_pt[1]:+d}")
            last_move_pt = (x, y)
    return user32.CallNextHookEx(None, nCode, wParam, lParam)


def main() -> None:
    print("====================================================================", flush=True)
    print("  灵枢智护 · R08_1B01 纯电容触控（上滑/下滑/单击/双击）抓包器 (20秒)", flush=True)
    print("  操作前请确保：Windows 蓝牙已连上 R08_1B01，且手不要碰电脑键鼠！", flush=True)
    print("  现在请依次做：【双击激活】->【单击 3 下】->【上滑 1 下】->【下滑 1 下】", flush=True)
    print("====================================================================", flush=True)

    kb_proc = HOOKPROC(kb_cb)
    ms_proc = HOOKPROC(ms_cb)
    hk_kb = user32.SetWindowsHookExW(WH_KEYBOARD_LL, kb_proc, None, 0)
    hk_ms = user32.SetWindowsHookExW(WH_MOUSE_LL, ms_proc, None, 0)

    msg = wt.MSG()
    end_t = time.monotonic() + 20.0
    while time.monotonic() < end_t:
        while user32.PeekMessageW(ctypes.byref(msg), None, 0, 0, 1):
            user32.TranslateMessage(ctypes.byref(msg))
            user32.DispatchMessageW(ctypes.byref(msg))
        time.sleep(0.015)

    if hk_kb:
        user32.UnhookWindowsHookEx(hk_kb)
    if hk_ms:
        user32.UnhookWindowsHookEx(hk_ms)

    summary = f"=== 抓取结束，共捕获 {len(captured)} 条系统输入事件 ==="
    print("\n" + summary, flush=True)
    LOG_PATH.write_text("\n".join(captured + [summary]), encoding="utf-8")
    print(f"日志已保存至: {LOG_PATH}", flush=True)


if __name__ == "__main__":
    main()
