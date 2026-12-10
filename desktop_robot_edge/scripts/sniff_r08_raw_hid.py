"""灵枢智护 V5.1 · R08_1B01 专属 Raw HID (0x1812 COL01鼠标 + COL02媒体键) 精准抓包器！

核心亮点：
  通过 Windows 原生 Raw Input API 按硬件路径严格过滤 `323044371B01`（R08_1B01 专属设备），
  你用自己电脑鼠标键盘完全不会混进来！同时把 COL01(上滑/下滑/点击) 与 COL02(媒体键) 原始字节全部落盘！
"""

from __future__ import annotations

import ctypes
import ctypes.wintypes as wt
from pathlib import Path
import time

LOG_PATH = Path(r"D:\Lingshu\desktop_robot_edge\touch_capture_log.txt")
TARGET_TAG = "323044371B01"

user32 = ctypes.windll.user32
kernel32 = ctypes.windll.kernel32

WM_INPUT = 0x00FF
RID_INPUT = 0x10000003
RIDI_DEVICENAME = 0x20000007
RIDEV_INPUTSINK = 0x00000100
RIM_TYPEMOUSE = 0
RIM_TYPEKEYBOARD = 1
RIM_TYPEHID = 2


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


WNDPROC = ctypes.WINFUNCTYPE(ctypes.c_ssize_t, wt.HWND, wt.UINT, wt.WPARAM, wt.LPARAM)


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

dev_name_cache: dict[int, str] = {}
captured: list[str] = []
t0 = time.monotonic()


def get_device_name(hdev: int) -> str:
    if hdev in dev_name_cache:
        return dev_name_cache[hdev]
    sz = wt.UINT(0)
    user32.GetRawInputDeviceInfoW(hdev, RIDI_DEVICENAME, None, ctypes.byref(sz))
    if sz.value == 0:
        dev_name_cache[hdev] = ""
        return ""
    buf = ctypes.create_unicode_buffer(sz.value + 1)
    user32.GetRawInputDeviceInfoW(hdev, RIDI_DEVICENAME, buf, ctypes.byref(sz))
    name = buf.value
    dev_name_cache[hdev] = name
    return name


def record(line: str) -> None:
    captured.append(line)
    print(" ", line, flush=True)


def wnd_proc(hwnd: int, msg: int, wparam: int, lparam: int) -> int:
    if msg == WM_INPUT:
        sz = wt.UINT(0)
        user32.GetRawInputData(lparam, RID_INPUT, None, ctypes.byref(sz), ctypes.sizeof(RAWINPUTHEADER))
        if sz.value > 0:
            buf = (ctypes.c_ubyte * sz.value)()
            if user32.GetRawInputData(lparam, RID_INPUT, buf, ctypes.byref(sz), ctypes.sizeof(RAWINPUTHEADER)) == sz.value:
                hdr = ctypes.cast(buf, ctypes.POINTER(RAWINPUTHEADER)).contents
                dname = get_device_name(int(hdr.hDevice or 0))
                if TARGET_TAG in dname.upper():
                    dt = time.monotonic() - t0
                    col = "COL01_MOUSE" if "COL01" in dname.upper() else ("COL02_MEDIA" if "COL02" in dname.upper() else "R08_HID")
                    off = ctypes.sizeof(RAWINPUTHEADER)
                    if hdr.dwType == RIM_TYPEMOUSE:
                        m = ctypes.cast(ctypes.byref(buf, off), ctypes.POINTER(RAWMOUSE)).contents
                        bdata = ctypes.c_short(m.usButtonData).value
                        record(f"[{dt:5.2f}s] {col} | flags=0x{m.usFlags:02X} btn=0x{m.usButtonFlags:04X} wheel={bdata:+d} dx={m.lLastX:+d} dy={m.lLastY:+d}")
                    elif hdr.dwType == RIM_TYPEHID:
                        rh = ctypes.cast(ctypes.byref(buf, off), ctypes.POINTER(RAWHID)).contents
                        raw_start = off + ctypes.sizeof(RAWHID)
                        raw_bytes = bytes(buf[raw_start : raw_start + rh.dwSizeHid * rh.dwCount])
                        hx = " ".join(f"{b:02X}" for b in raw_bytes)
                        record(f"[{dt:5.2f}s] {col} | HID({rh.dwSizeHid}Bx{rh.dwCount}): {hx}")
                    else:
                        raw_bytes = bytes(buf[off:])
                        hx = " ".join(f"{b:02X}" for b in raw_bytes[:16])
                        record(f"[{dt:5.2f}s] {col} | type={hdr.dwType} raw={hx}")
    return user32.DefWindowProcW(hwnd, msg, wparam, lparam)


def main() -> None:
    print("=========================================================================", flush=True)
    print("  灵枢智护 · R08_1B01 (323044371B01) 专属 Raw HID 纯电容触控抓包器 (25秒)", flush=True)
    print("  已开启硬件 ID 隔离：你动电脑鼠标键盘完全不干扰，只抓 R08_1B01 指环！", flush=True)
    print("  现在请依次对指环做：【双击激活】->【单击3下】->【双击1次】->【上滑】->【下滑】", flush=True)
    print("=========================================================================", flush=True)

    hinst = kernel32.GetModuleHandleW(None)
    cls_name = "LingshuR08RawHidClass"
    proc = WNDPROC(wnd_proc)
    wc = WNDCLASSW()
    wc.lpfnWndProc = proc
    wc.hInstance = hinst
    wc.lpszClassName = cls_name
    user32.RegisterClassW(ctypes.byref(wc))
    hwnd = user32.CreateWindowExW(0, cls_name, "LingshuRawHid", 0, 0, 0, 0, 0, 0, 0, hinst, 0)

    # 注册接收：鼠标(0x01/0x02)、媒体用户控制(0x0C/0x01)、键盘(0x01/0x06)、触控笔/触摸屏(0x0D/0x04)
    rids = (RAWINPUTDEVICE * 4)(
        RAWINPUTDEVICE(0x01, 0x02, RIDEV_INPUTSINK, hwnd),
        RAWINPUTDEVICE(0x0C, 0x01, RIDEV_INPUTSINK, hwnd),
        RAWINPUTDEVICE(0x01, 0x06, RIDEV_INPUTSINK, hwnd),
        RAWINPUTDEVICE(0x0D, 0x04, RIDEV_INPUTSINK, hwnd),
    )
    ok = user32.RegisterRawInputDevices(rids, 4, ctypes.sizeof(RAWINPUTDEVICE))
    print(f"  RawInput 注册状态: {'成功' if ok else '部分跳过，继续监听'} | 监听 25 秒...", flush=True)

    msg = wt.MSG()
    end_t = time.monotonic() + 25.0
    while time.monotonic() < end_t:
        while user32.PeekMessageW(ctypes.byref(msg), hwnd, 0, 0, 1):
            user32.TranslateMessage(ctypes.byref(msg))
            user32.DispatchMessageW(ctypes.byref(msg))
        time.sleep(0.01)

    user32.DestroyWindow(hwnd)
    summary = f"=== R08_1B01 专属抓取结束，共捕获 {len(captured)} 条纯电容触控帧 ==="
    print("\n" + summary, flush=True)
    LOG_PATH.write_text("\n".join(captured + [summary]), encoding="utf-8")
    print(f"已保存到: {LOG_PATH}", flush=True)


if __name__ == "__main__":
    main()
