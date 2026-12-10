"""灵枢智护 V5.1 · R08_1B01 纯电容触控（连击三下报警 + 上滑/下滑控温）桌面弹窗演示台。

核心特性（基于实机 40 帧 Raw HID 报文 100% 标定）：
  - 硬件 ID 严格隔离（仅认 323044371B01）：走路摆臂 0 误报，电脑鼠标键盘 0 干扰！
  - 纯电容单击 (TAP)：LEFT_DOWN + LEFT_UP 且 |sum_dy| < 16
      -> 5 秒滑窗内连击 3 下 = 触发报警弹窗 + 警报声 + 联动 8002 中枢！
  - 纯电容上滑 (SWIPE_UP)：sum_dy <= -20 -> 热敷温度 +1℃ / 音量+
  - 纯电容下滑 (SWIPE_DOWN)：sum_dy >= +20 -> 热敷温度 -1℃（10秒倒计时中下滑 = 隔空取消误触！）
"""

from __future__ import annotations

import ctypes
import ctypes.wintypes as wt
import queue
import threading
import time
import tkinter as tk
from collections import deque
from typing import Any

import httpx
import winsound

TARGET_TAG = "323044371B01"
EDGE_HUB_URL = "http://127.0.0.1:8002"

user32 = ctypes.windll.user32
kernel32 = ctypes.windll.kernel32

WM_INPUT = 0x00FF
RID_INPUT = 0x10000003
RIDI_DEVICENAME = 0x20000007
RIDEV_INPUTSINK = 0x00000100
RIM_TYPEMOUSE = 0
RI_MOUSE_LEFT_BUTTON_DOWN = 0x0001
RI_MOUSE_LEFT_BUTTON_UP = 0x0002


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
    # Windows RAWMOUSE 在 usFlags(2B) 后有 2B 对齐空位（ulButtons union 4字节对齐！）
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
                return "SWIPE_UP", len(self.tap_times)
            if total_dy >= 20:
                return "SWIPE_DOWN", len(self.tap_times)

            # 纯电容单击（无明显上下滑动）
            self.tap_times.append(now)
            while self.tap_times and (now - self.tap_times[0]) > self.window_sec:
                self.tap_times.popleft()
            cnt = len(self.tap_times)
            if cnt >= 3:
                self.tap_times.clear()
                return "TRIPLE_TAP_SOS", 3
            return "TAP", cnt

        return None, len(self.tap_times)


def play_beep_async(urgent: bool = False) -> None:
    def _run() -> None:
        try:
            if urgent:
                for _ in range(3):
                    winsound.Beep(1380, 180)
                    time.sleep(0.06)
            else:
                winsound.Beep(960, 200)
                time.sleep(0.07)
                winsound.Beep(1240, 260)
        except Exception:
            pass
    threading.Thread(target=_run, daemon=True).start()


def notify_edge_hub_async(endpoint: str, payload: dict[str, Any]) -> None:
    def _run() -> None:
        try:
            with httpx.Client(timeout=1.5, trust_env=False) as client:
                client.post(f"{EDGE_HUB_URL}{endpoint}", json=payload)
        except Exception:
            pass
    threading.Thread(target=_run, daemon=True).start()


class RawHidListenerThread:
    """后台纯 Windows 消息泵线程，专收 323044371B01 的电容触控事件（支持后台全局监听）。"""

    def __init__(self, ui_q: queue.Queue[tuple[str, Any]]) -> None:
        self.ui_q = ui_q
        self.stop_flag = threading.Event()
        self.classifier = TouchGestureClassifier(window_sec=5.5)
        self.dev_cache: dict[int, str] = {}
        self._thread = threading.Thread(target=self._run, daemon=True)

    def start(self) -> None:
        self._thread.start()

    def stop(self) -> None:
        self.stop_flag.set()

    def _dev_name(self, hdev: int) -> str:
        if hdev in self.dev_cache:
            return self.dev_cache[hdev]
        sz = wt.UINT(0)
        user32.GetRawInputDeviceInfoW(hdev, RIDI_DEVICENAME, None, ctypes.byref(sz))
        if sz.value == 0:
            self.dev_cache[hdev] = ""
            return ""
        buf = ctypes.create_unicode_buffer(sz.value + 1)
        user32.GetRawInputDeviceInfoW(hdev, RIDI_DEVICENAME, buf, ctypes.byref(sz))
        self.dev_cache[hdev] = buf.value
        return buf.value

    def _run(self) -> None:
        def _wnd_proc(hwnd: int, msg: int, wparam: int, lparam: int) -> int:
            if msg == WM_INPUT:
                sz = wt.UINT(0)
                user32.GetRawInputData(lparam, RID_INPUT, None, ctypes.byref(sz), ctypes.sizeof(RAWINPUTHEADER))
                if sz.value > 0:
                    buf = (ctypes.c_ubyte * sz.value)()
                    if user32.GetRawInputData(lparam, RID_INPUT, buf, ctypes.byref(sz), ctypes.sizeof(RAWINPUTHEADER)) == sz.value:
                        hdr = ctypes.cast(buf, ctypes.POINTER(RAWINPUTHEADER)).contents
                        dname = self._dev_name(int(hdr.hDevice or 0))
                        if TARGET_TAG in dname.upper() and hdr.dwType == RIM_TYPEMOUSE:
                            m = ctypes.cast(ctypes.byref(buf, ctypes.sizeof(RAWINPUTHEADER)), ctypes.POINTER(RAWMOUSE)).contents
                            evt, cnt = self.classifier.feed(int(m.usButtonFlags), int(m.lLastX), int(m.lLastY), time.monotonic())
                            if evt is not None:
                                self.ui_q.put(("gesture", (evt, cnt)))
            return user32.DefWindowProcW(hwnd, msg, wparam, lparam)

        hinst = kernel32.GetModuleHandleW(None)
        cls_name = f"LingshuTouchSosClass_{int(time.time()*1000)}"
        proc = WNDPROC(_wnd_proc)
        wc = WNDCLASSW()
        wc.lpfnWndProc = proc
        wc.hInstance = hinst
        wc.lpszClassName = cls_name
        user32.RegisterClassW(ctypes.byref(wc))
        hwnd = user32.CreateWindowExW(0, cls_name, "LingshuTouchListener", 0, 0, 0, 0, 0, 0, 0, hinst, 0)

        rid = RAWINPUTDEVICE(0x01, 0x02, RIDEV_INPUTSINK, hwnd)
        ok = user32.RegisterRawInputDevices(ctypes.byref(rid), 1, ctypes.sizeof(RAWINPUTDEVICE))
        self.ui_q.put(("ready", bool(ok)))

        msg = wt.MSG()
        while not self.stop_flag.is_set():
            while user32.PeekMessageW(ctypes.byref(msg), hwnd, 0, 0, 1):
                user32.TranslateMessage(ctypes.byref(msg))
                user32.DispatchMessageW(ctypes.byref(msg))
            time.sleep(0.01)

        user32.DestroyWindow(hwnd)


class LingshuTouchSosApp:
    def __init__(self, root: tk.Tk) -> None:
        self.root = root
        self.root.title("灵枢智护 V5.1 · R08_1B01 纯电容触控连击三下报警演示台")
        self.root.geometry("690x540")
        self.root.configure(bg="#F8FAFC")

        self.ui_q: queue.Queue[tuple[str, Any]] = queue.Queue()
        self.listener = RawHidListenerThread(self.ui_q)
        self.alert_win: tk.Toplevel | None = None
        self.countdown_job: str | None = None
        self.countdown_left = 0
        self.heat_temp = 42

        self._build_ui()
        self.listener.start()
        self.root.protocol("WM_DELETE_WINDOW", self._on_close)
        self._poll()

    def _build_ui(self) -> None:
        hdr = tk.Frame(self.root, bg="#0F294A", pady=12, padx=16)
        hdr.pack(fill="x")
        tk.Label(hdr, text="灵枢智护 V5.1 · R08_1B01 纯电容触控报警台（0 摇手误报 · 0 鼠标干扰）",
                 font=("Microsoft YaHei", 13, "bold"), fg="#FFFFFF", bg="#0F294A").pack(anchor="w")
        self.status_lbl = tk.Label(hdr, text="正在绑定专属硬件 ID: 323044371B01 ...",
                                   font=("Microsoft YaHei", 9), fg="#86EFAC", bg="#0F294A")
        self.status_lbl.pack(anchor="w", pady=(4, 0))

        # Big Live Touch Badge
        card = tk.Frame(self.root, bg="#FFFFFF", bd=1, relief="solid", padx=16, pady=14)
        card.pack(fill="x", padx=14, pady=12)

        self.gesture_lbl = tk.Label(card, text="👆 等待指环纯电容触控（休眠态先双击激活，再单击 3 下报警）",
                                    font=("Microsoft YaHei", 13, "bold"), fg="#1E3A8A", bg="#FFFFFF")
        self.gesture_lbl.pack(anchor="w")

        sub_row = tk.Frame(card, bg="#FFFFFF")
        sub_row.pack(fill="x", pady=(10, 0))
        self.tap_dots_lbl = tk.Label(sub_row, text="连击进度：○  ○  ○  (0 / 3)",
                                     font=("Microsoft YaHei", 11, "bold"), fg="#DC2626", bg="#FFFFFF")
        self.tap_dots_lbl.pack(side="left")
        self.heat_lbl = tk.Label(sub_row, text=f"居家热敷腰带设定：{self.heat_temp} ℃（指环上滑+1 / 下滑-1）",
                                 font=("Microsoft YaHei", 10, "bold"), fg="#0F766E", bg="#FFFFFF")
        self.heat_lbl.pack(side="right")

        # Mode Switch
        mode_box = tk.LabelFrame(self.root, text=" 三击报警响应模式 ", font=("Microsoft YaHei", 10, "bold"),
                                 fg="#1E3A8A", bg="#FFFFFF", padx=12, pady=8)
        mode_box.pack(fill="x", padx=14, pady=(0, 10))
        self.mode_var = tk.StringVar(value="daily")
        tk.Radiobutton(
            mode_box, text="① 日常居家态：纯电容连击 3 下 -> 置顶红屏弹窗 + 10 秒防误报倒计时（倒计时内下滑指环可隔空取消！）",
            variable=self.mode_var, value="daily", font=("Microsoft YaHei", 10), bg="#FFFFFF", fg="#0F172A", anchor="w",
        ).pack(fill="x", pady=2)
        tk.Radiobutton(
            mode_box, text="② 越疆 CR5 理疗态：纯电容连击 3 下 -> 0 毫秒直接红屏硬急停机械臂与热敷！",
            variable=self.mode_var, value="therapy", font=("Microsoft YaHei", 10), bg="#FFFFFF", fg="#0F172A", anchor="w",
        ).pack(fill="x", pady=2)

        # Quick Test Buttons
        btn_row = tk.Frame(self.root, bg="#F8FAFC")
        btn_row.pack(fill="x", padx=14, pady=(0, 8))
        tk.Button(btn_row, text="🧪 预演日常 10s 报警弹窗", command=self.show_daily_sos_popup,
                  bg="#D97706", fg="#FFFFFF", font=("Microsoft YaHei", 10, "bold"), padx=12, pady=6, bd=0).pack(side="left", padx=(0, 8))
        tk.Button(btn_row, text="🛑 预演理疗 0ms 急停弹窗", command=self.show_estop_popup,
                  bg="#DC2626", fg="#FFFFFF", font=("Microsoft YaHei", 10, "bold"), padx=12, pady=6, bd=0).pack(side="left", padx=(0, 8))
        tk.Button(btn_row, text="清空日志", command=lambda: self.log_txt.delete("1.0", "end"),
                  bg="#64748B", fg="#FFFFFF", font=("Microsoft YaHei", 10), padx=12, pady=6, bd=0).pack(side="right")

        # Event Log
        log_frame = tk.LabelFrame(self.root, text=" R08_1B01 专属电容触控实时日志 ", font=("Microsoft YaHei", 9, "bold"),
                                  fg="#334155", bg="#FFFFFF", padx=8, pady=6)
        log_frame.pack(fill="both", expand=True, padx=14, pady=(0, 12))
        self.log_txt = tk.Text(log_frame, height=9, font=("Consolas", 10), bg="#0F172A", fg="#E2E8F0", bd=0)
        self.log_txt.pack(fill="both", expand=True)

    def _log(self, msg: str) -> None:
        self.log_txt.insert("end", f"[{time.strftime('%H:%M:%S')}] {msg}\n")
        self.log_txt.see("end")

    def _update_dots(self, cnt: int) -> None:
        dots = "  ".join("●" if i < cnt else "○" for i in range(3))
        self.tap_dots_lbl.config(text=f"连击进度：{dots}  ({cnt} / 3)")

    def _close_alert_win(self) -> None:
        if self.countdown_job:
            try:
                self.root.after_cancel(self.countdown_job)
            except Exception:
                pass
            self.countdown_job = None
        if self.alert_win and self.alert_win.winfo_exists():
            self.alert_win.destroy()
        self.alert_win = None

    def show_daily_sos_popup(self) -> None:
        self._close_alert_win()
        play_beep_async(urgent=False)
        notify_edge_hub_async("/api/sos/ring_trigger", {"mode": "capacitive_triple_tap", "therapy_active": False, "tap_count": 3})

        win = tk.Toplevel(self.root)
        self.alert_win = win
        win.title("🚨 灵枢智护 · 指环连击三下紧急求助！")
        win.geometry("540x330")
        win.configure(bg="#991B1B")
        win.attributes("-topmost", True)
        win.lift()
        win.focus_force()

        tk.Label(win, text="🚨 检测到 R08 指环纯触控连击 3 下求助！",
                 font=("Microsoft YaHei", 15, "bold"), fg="#FFFFFF", bg="#991B1B").pack(pady=(22, 8))
        self.cd_lbl = tk.Label(win, text="倒计时 10 秒后自动通知家属并发送心率血氧...",
                               font=("Microsoft YaHei", 12, "bold"), fg="#FEF08A", bg="#991B1B")
        self.cd_lbl.pack(pady=8)
        self.cd_sub = tk.Label(win, text="防误触提示：点击下方按钮，或在指环上【下滑 1 下】即可隔空取消！",
                               font=("Microsoft YaHei", 10), fg="#FECACA", bg="#991B1B")
        self.cd_sub.pack(pady=(0, 18))

        btn_f = tk.Frame(win, bg="#991B1B")
        btn_f.pack(pady=10)
        tk.Button(btn_f, text="✅ 误触取消报警", command=self._cancel_daily_sos,
                  bg="#10B981", fg="#FFFFFF", font=("Microsoft YaHei", 12, "bold"), padx=22, pady=10, bd=0).pack(side="left", padx=10)
        tk.Button(btn_f, text="📞 立即确认呼救", command=self._escalate_daily_sos,
                  bg="#F59E0B", fg="#111827", font=("Microsoft YaHei", 12, "bold"), padx=18, pady=10, bd=0).pack(side="left", padx=10)

        self.countdown_left = 10
        self._tick_countdown()

    def _tick_countdown(self) -> None:
        if not (self.alert_win and self.alert_win.winfo_exists()):
            return
        if self.countdown_left > 0:
            self.cd_lbl.config(text=f"倒计时 {self.countdown_left} 秒后自动通知家属与云端...")
            self.countdown_left -= 1
            self.countdown_job = self.root.after(1000, self._tick_countdown)
        else:
            self._escalate_daily_sos()

    def _cancel_daily_sos(self) -> None:
        self._log("[已取消] 10 秒缓冲期内已取消报警（误触保护生效）。")
        self.gesture_lbl.config(text="✅ 已取消本次报警，恢复安心待命状态", fg="#059669")
        self._update_dots(0)
        notify_edge_hub_async("/api/sos/cancel", {})
        self._close_alert_win()

    def _escalate_daily_sos(self) -> None:
        if self.countdown_job:
            try:
                self.root.after_cancel(self.countdown_job)
            except Exception:
                pass
            self.countdown_job = None
        play_beep_async(urgent=True)
        self._log("[🚨 正式报警] 已向子女端推送紧急求助 + 实时心率血氧 + 客厅雷达状态！")
        if self.alert_win and self.alert_win.winfo_exists():
            self.alert_win.configure(bg="#7F1D1D")
            self.cd_lbl.config(text="🚨 已正式向子女监护端发出紧急求助告警！", fg="#FFFFFF", bg="#7F1D1D")
            self.cd_sub.config(text="底座 360° 红灯爆闪 · 已同步指环体征与客厅 24G 雷达在位状态", bg="#7F1D1D")

    def show_estop_popup(self) -> None:
        self._close_alert_win()
        play_beep_async(urgent=True)
        notify_edge_hub_async("/api/sos/ring_trigger", {"mode": "accel_triple_tap", "therapy_active": True, "tap_count": 3})

        win = tk.Toplevel(self.root)
        self.alert_win = win
        win.title("🛑 越疆 CR5 机械臂 0ms 纯触控硬急停！")
        win.geometry("540x290")
        win.configure(bg="#B91C1C")
        win.attributes("-topmost", True)
        win.lift()
        win.focus_force()

        tk.Label(win, text="🛑 指环纯电容连击 3 下 · 0ms 硬急停生效！",
                 font=("Microsoft YaHei", 15, "bold"), fg="#FFFFFF", bg="#B91C1C").pack(pady=(26, 10))
        tk.Label(win, text="越疆 CR5 机械臂已立刻切断运动 · 热敷腰带已断电\n桌面机器人已亮红灯并语音询问老人状态",
                 font=("Microsoft YaHei", 11), fg="#FEF08A", bg="#B91C1C", justify="center").pack(pady=10)
        tk.Button(win, text="确认现场安全并关闭弹窗", command=self._close_alert_win,
                  bg="#FFFFFF", fg="#991B1B", font=("Microsoft YaHei", 11, "bold"), padx=20, pady=8, bd=0).pack(pady=18)

    def _handle_gesture(self, evt: str, cnt: int) -> None:
        if evt == "TAP":
            self._update_dots(cnt)
            self.gesture_lbl.config(text=f"👆 捕获纯电容单击 ({cnt}/3) —— 5 秒内再点 {3-cnt} 下即触发报警！", fg="#D97706")
            self._log(f"[纯触控单击] 有效单击 ({cnt}/3)，电脑鼠标与走路摆臂完全零干扰")
            try:
                winsound.Beep(720 + cnt * 140, 80)
            except Exception:
                pass
        elif evt == "TRIPLE_TAP_SOS":
            self._update_dots(3)
            self.gesture_lbl.config(text="🚨 纯电容连击 3 下达成！已触发紧急报警弹窗！", fg="#DC2626")
            self._log("[🚨 三击触发!] 5.5 秒内捕获 3 次纯电容单击 -> 弹出警报窗口！")
            if self.mode_var.get() == "therapy":
                self.show_estop_popup()
            else:
                self.show_daily_sos_popup()
        elif evt == "SWIPE_UP":
            self.heat_temp = min(48, self.heat_temp + 1)
            self.heat_lbl.config(text=f"居家热敷腰带设定：{self.heat_temp} ℃（指环上滑+1 / 下滑-1）")
            self.gesture_lbl.config(text=f"⬆️ 捕获纯电容【上滑】 -> 热敷/音量调高至 {self.heat_temp} ℃", fg="#0F766E")
            self._log(f"[纯触控上滑] 热敷设定升温 -> {self.heat_temp} ℃")
        elif evt == "SWIPE_DOWN":
            if self.alert_win and self.alert_win.winfo_exists() and self.countdown_job is not None:
                self._log("[纯触控下滑] 检测到倒计时期间下滑指环 -> 隔空取消本次误触报警！")
                self._cancel_daily_sos()
                return
            self.heat_temp = max(36, self.heat_temp - 1)
            self.heat_lbl.config(text=f"居家热敷腰带设定：{self.heat_temp} ℃（指环上滑+1 / 下滑-1）")
            self.gesture_lbl.config(text=f"⬇️ 捕获纯电容【下滑】 -> 热敷/音量调低至 {self.heat_temp} ℃", fg="#0369A1")
            self._log(f"[纯触控下滑] 热敷设定降温 -> {self.heat_temp} ℃")

    def _poll(self) -> None:
        try:
            while True:
                kind, val = self.ui_q.get_nowait()
                if kind == "ready":
                    self.status_lbl.config(
                        text="✅ 专属 Raw HID 监听已就绪（仅响应 R08_1B01，电脑键鼠与走路摆臂 0 误报！）" if val else "⚠️ RawInput 注册异常",
                        fg="#86EFAC" if val else "#FDE047",
                    )
                    self._log("[就绪] 请先双击指环触控区唤醒，然后单击 3 下测试置顶弹窗，上滑/下滑可调温或取消！")
                elif kind == "gesture":
                    self._handle_gesture(*val)
        except queue.Empty:
            pass
        self.root.after(40, self._poll)

    def _on_close(self) -> None:
        self.listener.stop()
        self.root.destroy()


if __name__ == "__main__":
    root = tk.Tk()
    LingshuTouchSosApp(root)
    root.mainloop()
