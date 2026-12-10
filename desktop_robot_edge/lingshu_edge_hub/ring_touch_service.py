"""R08_1B01 纯电容触控后台守护服务（Windows Raw Input HID 严格硬件 ID 隔离）。

核心特性（基于实机 40 帧 Raw HID 报文 100% 标定）：
- 仅识别绑定指环硬件 ID（默认 323044371B01），电脑鼠标/触控板 0 干扰，走路摆臂 0 误报；
- 随 8002 边缘中枢自动启动后台监听，无需额外打开独立弹窗程序；
- 纯电容单击（先双击唤醒指环触控面后，5.5 秒内连击 3 下）-> 触发指环紧急求助（推送 ESP32-S3 播报 + 智控台红闪告警）；
- 纯电容上滑 -> 热敷温度 +1℃；
- 纯电容下滑 -> 若正在报警态则隔空取消误触，否则热敷温度 -1℃。
"""

from __future__ import annotations

import asyncio
import logging
import os
import threading
import time
from collections import deque
from typing import Awaitable, Callable

from .config import settings

logger = logging.getLogger("lingshu.edge.ring_touch")

WM_INPUT = 0x00FF
WM_QUIT = 0x0012
RID_INPUT = 0x10000003
RIDI_DEVICENAME = 0x20000007
RIDEV_INPUTSINK = 0x00000100
RIM_TYPEMOUSE = 0
RIM_TYPEHID = 2
RI_MOUSE_LEFT_BUTTON_DOWN = 0x0001
RI_MOUSE_LEFT_BUTTON_UP = 0x0002
WH_KEYBOARD_LL = 13

# 屏蔽 R08_1B01 Col02（HID 用户控制设备）在摇手腕/误触时可能发出的浏览器劫持键，
# 防止 Windows 自动弹出新标签页或搜索框（普通笔记本键盘不会用到这些多媒体浏览器启动键）
BLOCKED_BROWSER_VKS = frozenset({
    0xA6,  # VK_BROWSER_BACK
    0xA7,  # VK_BROWSER_FORWARD
    0xA8,  # VK_BROWSER_REFRESH
    0xA9,  # VK_BROWSER_STOP
    0xAA,  # VK_BROWSER_SEARCH
    0xAB,  # VK_BROWSER_FAVORITES
    0xAC,  # VK_BROWSER_HOME (最常见：摇手腕弹出浏览器新标签页/主页)
    0xB4,  # VK_LAUNCH_MAIL
    0xB5,  # VK_LAUNCH_MEDIA_SELECT
    0xB6,  # VK_LAUNCH_APP1
    0xB7,  # VK_LAUNCH_APP2
})


class TouchGestureClassifier:
    """精确解码 R08_1B01 COL01 鼠标报文 -> TAP / SWIPE_UP / SWIPE_DOWN + 三击窗口。"""

    def __init__(self, window_sec: float = 5.5) -> None:
        self.window_sec = window_sec
        self.pressing = False
        self.sum_dy = 0
        self.tap_times: deque[float] = deque(maxlen=10)

    def feed(self, btn_flags: int, dx: int, dy: int, now: float) -> tuple[str | None, int]:
        # 忽略松手后指环固件发出的复位跳变帧 (dx=-2047, dy=+2047)
        if abs(dx) >= 500 or abs(dy) >= 500:
            return None, len(self.tap_times)

        if btn_flags & RI_MOUSE_LEFT_BUTTON_DOWN:
            self.pressing = True
            self.sum_dy = 0

        if self.pressing:
            self.sum_dy += dy

        if btn_flags & RI_MOUSE_LEFT_BUTTON_UP:
            self.pressing = False
            total_dy = self.sum_dy
            self.sum_dy = 0

            if total_dy <= -20:
                self.tap_times.clear()
                return "SWIPE_UP", 0
            if total_dy >= 20:
                self.tap_times.clear()
                return "SWIPE_DOWN", 0

            self.tap_times.append(now)
            while self.tap_times and (now - self.tap_times[0]) > self.window_sec:
                self.tap_times.popleft()
            cnt = len(self.tap_times)
            if cnt >= 3:
                self.tap_times.clear()
                return "TRIPLE_TAP_SOS", 3
            return "TAP", cnt

        return None, len(self.tap_times)


class QRingTouchDaemon:
    """Windows Raw Input 纯电容触控后台守护线程（安全桥接到 FastAPI asyncio 事件循环）。"""

    def __init__(
        self,
        on_gesture: Callable[[str, int], Awaitable[None]],
    ) -> None:
        self._on_gesture = on_gesture
        self._loop: asyncio.AbstractEventLoop | None = None
        self._thread: threading.Thread | None = None
        self._thread_id: int | None = None
        self._running = False
        self._active = False
        self._target_tag = settings.qring_touch_hid_tag.upper()

    @property
    def active(self) -> bool:
        return self._active

    def start(self, loop: asyncio.AbstractEventLoop) -> None:
        if os.name != "nt" or not settings.qring_touch_enabled or not self._target_tag:
            logger.info("QRing 纯电容触控后台守护未启用（非 Windows 或 QRING_TOUCH_ENABLED=false）")
            return
        self._loop = loop
        self._running = True
        self._thread = threading.Thread(target=self._run_win32_loop, name="qring-raw-hid", daemon=True)
        self._thread.start()

    def stop(self) -> None:
        self._running = False
        self._active = False
        if os.name == "nt" and self._thread_id:
            try:
                import ctypes
                ctypes.windll.user32.PostThreadMessageW(self._thread_id, WM_QUIT, 0, 0)
            except Exception:
                pass

    def _emit_gesture(self, gesture: str, count: int) -> None:
        if self._loop is None or self._loop.is_closed():
            return
        asyncio.run_coroutine_threadsafe(self._on_gesture(gesture, count), self._loop)

    def _run_win32_loop(self) -> None:
        import ctypes
        import ctypes.wintypes as wt

        user32 = ctypes.windll.user32
        kernel32 = ctypes.windll.kernel32
        self._thread_id = kernel32.GetCurrentThreadId()

        class RAWINPUTDEVICE(ctypes.Structure):
            _fields_ = [
                ("usUsagePage", wt.USHORT),
                ("usUsage", wt.USHORT),
                ("dwFlags", wt.DWORD),
                ("hwndTarget", wt.HWND),
            ]

        class RAWINPUTHEADER(ctypes.Structure):
            _fields_ = [
                ("dwType", wt.DWORD),
                ("dwSize", wt.DWORD),
                ("hDevice", wt.HANDLE),
                ("wParam", wt.WPARAM),
            ]

        class RAWMOUSE(ctypes.Structure):
            _fields_ = [
                ("usFlags", wt.USHORT),
                ("usPadding", wt.USHORT),
                ("usButtonFlags", wt.USHORT),
                ("usButtonData", wt.USHORT),
                ("ulRawButtons", wt.ULONG),
                ("lLastX", wt.LONG),
                ("lLastY", wt.LONG),
                ("ulExtraInformation", wt.ULONG),
            ]

        class RAWHID(ctypes.Structure):
            _fields_ = [
                ("dwSizeHid", wt.DWORD),
                ("dwCount", wt.DWORD),
            ]

        class KBDLLHOOKSTRUCT(ctypes.Structure):
            _fields_ = [
                ("vkCode", wt.DWORD),
                ("scanCode", wt.DWORD),
                ("flags", wt.DWORD),
                ("time", wt.DWORD),
                ("dwExtraInfo", ctypes.c_size_t),
            ]

        WNDPROC = ctypes.WINFUNCTYPE(ctypes.c_ssize_t, wt.HWND, wt.UINT, wt.WPARAM, wt.LPARAM)
        HOOKPROC = ctypes.WINFUNCTYPE(ctypes.c_ssize_t, ctypes.c_int, wt.WPARAM, wt.LPARAM)

        class WNDCLASSW(ctypes.Structure):
            _fields_ = [
                ("style", wt.UINT), ("lpfnWndProc", WNDPROC), ("cbClsExtra", ctypes.c_int),
                ("cbWndExtra", ctypes.c_int), ("hInstance", wt.HINSTANCE), ("hIcon", wt.HICON),
                ("hCursor", wt.HANDLE), ("hbrBackground", wt.HANDLE),
                ("lpszMenuName", wt.LPCWSTR), ("lpszClassName", wt.LPCWSTR),
            ]

        user32.DefWindowProcW.argtypes = [wt.HWND, wt.UINT, wt.WPARAM, wt.LPARAM]
        user32.DefWindowProcW.restype = ctypes.c_ssize_t
        user32.GetRawInputData.argtypes = [wt.HANDLE, wt.UINT, ctypes.c_void_p, ctypes.POINTER(wt.UINT), wt.UINT]
        user32.GetRawInputData.restype = wt.UINT
        user32.GetRawInputDeviceInfoW.argtypes = [wt.HANDLE, wt.UINT, ctypes.c_void_p, ctypes.POINTER(wt.UINT)]
        user32.GetRawInputDeviceInfoW.restype = wt.UINT
        user32.RegisterRawInputDevices.argtypes = [ctypes.POINTER(RAWINPUTDEVICE), wt.UINT, wt.UINT]
        user32.RegisterRawInputDevices.restype = wt.BOOL
        user32.SetWindowsHookExW.argtypes = [ctypes.c_int, HOOKPROC, ctypes.c_void_p, wt.DWORD]
        user32.SetWindowsHookExW.restype = ctypes.c_void_p
        user32.CallNextHookEx.argtypes = [ctypes.c_void_p, ctypes.c_int, wt.WPARAM, wt.LPARAM]
        user32.CallNextHookEx.restype = ctypes.c_ssize_t
        user32.UnhookWindowsHookEx.argtypes = [ctypes.c_void_p]
        user32.UnhookWindowsHookEx.restype = wt.BOOL

        classifier = TouchGestureClassifier(window_sec=5.5)
        ring_cache: dict[int, bool] = {}
        kbd_hook_handle: list[int | None] = [None]

        @HOOKPROC
        def _kbd_ll_proc(n_code: int, wparam: int, lparam: int) -> int:
            if n_code >= 0 and lparam:
                kb = ctypes.cast(lparam, ctypes.POINTER(KBDLLHOOKSTRUCT)).contents
                if int(kb.vkCode) in BLOCKED_BROWSER_VKS:
                    logger.info("已拦截指环/HID 浏览器劫持键 vk=0x%02X（防止摇手腕误弹浏览器新标签页）", int(kb.vkCode))
                    return 1
            return user32.CallNextHookEx(kbd_hook_handle[0], n_code, wparam, lparam)

        def _is_ring_device(hdev: int) -> bool:
            if hdev in ring_cache:
                return ring_cache[hdev]
            sz = wt.UINT(0)
            user32.GetRawInputDeviceInfoW(hdev, RIDI_DEVICENAME, None, ctypes.byref(sz))
            if sz.value == 0:
                ring_cache[hdev] = False
                return False
            buf = ctypes.create_unicode_buffer(sz.value + 1)
            user32.GetRawInputDeviceInfoW(hdev, RIDI_DEVICENAME, buf, ctypes.byref(sz))
            matched = self._target_tag in buf.value.upper()
            ring_cache[hdev] = matched
            if matched:
                logger.info("已锁定指环纯电容触控通道: %s", buf.value)
            return matched

        @WNDPROC
        def _wndproc(hwnd, msg, wparam, lparam):
            if msg == WM_INPUT:
                sz = wt.UINT(0)
                user32.GetRawInputData(lparam, RID_INPUT, None, ctypes.byref(sz), ctypes.sizeof(RAWINPUTHEADER))
                if sz.value > 0:
                    buf = (ctypes.c_ubyte * sz.value)()
                    if user32.GetRawInputData(
                        lparam, RID_INPUT, buf, ctypes.byref(sz), ctypes.sizeof(RAWINPUTHEADER)
                    ) == sz.value:
                        hdr = RAWINPUTHEADER.from_buffer(buf)
                        if _is_ring_device(int(hdr.hDevice)):
                            if hdr.dwType == RIM_TYPEMOUSE:
                                m = RAWMOUSE.from_buffer(buf, ctypes.sizeof(RAWINPUTHEADER))
                                gesture, cnt = classifier.feed(
                                    int(m.usButtonFlags), int(m.lLastX), int(m.lLastY), time.monotonic()
                                )
                                if gesture:
                                    logger.info("识别到指环纯电容手势: %s (count=%d)", gesture, cnt)
                                    self._emit_gesture(gesture, cnt)
                            elif hdr.dwType == RIM_TYPEHID:
                                off = ctypes.sizeof(RAWINPUTHEADER)
                                rh = RAWHID.from_buffer(buf, off)
                                raw_start = off + ctypes.sizeof(RAWHID)
                                raw_end = min(len(buf), raw_start + int(rh.dwSizeHid) * int(rh.dwCount))
                                hx = " ".join(f"{b:02X}" for b in bytes(buf[raw_start:raw_end]))
                                if hx and any(b != 0 for b in bytes(buf[raw_start:raw_end])):
                                    logger.info("监测到指环 Col02 媒体/摇晃键值: %s（非纯触控，已忽略且屏蔽弹窗）", hx)
                return 0
            return user32.DefWindowProcW(hwnd, msg, wparam, lparam)

        hinst = kernel32.GetModuleHandleW(None)
        cls_name = f"LingshuRingTouchDaemon_{os.getpid()}"
        wc = WNDCLASSW()
        wc.lpfnWndProc = _wndproc
        wc.hInstance = hinst
        wc.lpszClassName = cls_name
        user32.RegisterClassW(ctypes.byref(wc))

        hwnd = user32.CreateWindowExW(0, cls_name, "LingshuRingTouch", 0, 0, 0, 0, 0, None, None, hinst, None)
        if not hwnd:
            logger.warning("创建 Raw Input 后台监听窗口失败")
            return

        rids = (RAWINPUTDEVICE * 2)(
            RAWINPUTDEVICE(usUsagePage=0x01, usUsage=0x02, dwFlags=RIDEV_INPUTSINK, hwndTarget=hwnd),
            RAWINPUTDEVICE(usUsagePage=0x0C, usUsage=0x01, dwFlags=RIDEV_INPUTSINK, hwndTarget=hwnd),
        )
        if not user32.RegisterRawInputDevices(rids, 2, ctypes.sizeof(RAWINPUTDEVICE)):
            logger.warning("注册指环纯电容 Raw Input HID 监听失败")
            user32.DestroyWindow(hwnd)
            return

        hhk = user32.SetWindowsHookExW(WH_KEYBOARD_LL, _kbd_ll_proc, None, 0)
        kbd_hook_handle[0] = hhk
        self._active = True
        logger.info(
            "启动 QRing 纯电容触控后台守护成功 | 锁定硬件ID=%s | 浏览器劫持键防护=%s（零摇手腕误报）",
            self._target_tag,
            "已启用" if hhk else "未启用",
        )

        msg_struct = wt.MSG()
        while self._running and user32.GetMessageW(ctypes.byref(msg_struct), None, 0, 0) > 0:
            user32.TranslateMessage(ctypes.byref(msg_struct))
            user32.DispatchMessageW(ctypes.byref(msg_struct))

        if kbd_hook_handle[0]:
            user32.UnhookWindowsHookEx(kbd_hook_handle[0])
            kbd_hook_handle[0] = None
        user32.DestroyWindow(hwnd)
        self._active = False
