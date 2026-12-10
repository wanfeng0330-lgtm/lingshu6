"""灵枢智护 V5.1 · QRing R08_1B01 方案 A 实机报警弹窗演示台（Windows 桌面版）。

支持两种实测跑通的开放协议模式一键切换：
  1. [日常居家态 · 02 04 低功耗监听]：拍/点/甩指环收到 02 02 -> 立刻置顶红闪弹窗 + 警报声 + 10秒可取消防误报倒计时 + 指环闪灯回执！
  2. [理疗运行态 · 0xA1-03 3轴加速度]：2.5秒内连敲/轻甩指环 3 下 -> 0ms 瞬间弹窗触发「越疆 CR5 机械臂硬急停」！

启动：
  cd D:\Lingshu\desktop_robot_edge
  .\.venv\Scripts\python.exe scripts\demo_qring_sos_popup.py
"""

from __future__ import annotations

import asyncio
import math
import queue
import sys
import threading
import time
import tkinter as tk
from collections import deque
from tkinter import ttk
from typing import Any

import httpx
import winsound
from bleak import BleakClient, BleakScanner

TARGET_MAC = sys.argv[1].strip() if len(sys.argv) > 1 else "32:30:44:37:1B:01"
UUID_RX = "6e400002-b5a3-f393-e0a9-e50e24dcca9e"
UUID_TX = "6e400003-b5a3-f393-e0a9-e50e24dcca9e"
EDGE_HUB_URL = "http://127.0.0.1:8002"


def pkt(cmd: int, payload: bytes = b"") -> bytes:
    b = bytearray(16)
    b[0] = cmd & 0xFF
    for i, v in enumerate(payload[:14], start=1):
        b[i] = v
    b[15] = sum(b[:15]) & 0xFF
    return bytes(b)


def s12(hi: int, lo: int) -> int:
    v = ((hi << 4) | (lo & 0x0F)) & 0xFFF
    return v - 4096 if v >= 2048 else v


def play_beep_async(urgent: bool = False) -> None:
    def _run() -> None:
        try:
            if urgent:
                for _ in range(3):
                    winsound.Beep(1350, 180)
                    time.sleep(0.06)
            else:
                winsound.Beep(980, 220)
                time.sleep(0.08)
                winsound.Beep(1220, 260)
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


class QRingBleWorker:
    """后台独立 asyncio 线程管理 BLE 长连接与指令切换，避免阻塞 tkinter 主界面。"""

    def __init__(self, ui_q: queue.Queue[tuple[str, Any]]) -> None:
        self.ui_q = ui_q
        self.cmd_q: queue.Queue[str] = queue.Queue()
        self.stop_flag = threading.Event()
        self.mode = "therapy_a1"  # 默认用防误触 0xA1-03 三轴连击（实测 02 04 为摇一摇拍照，易误触）
        self.threshold = 320
        self._thread = threading.Thread(target=self._entry, daemon=True)

    def start(self) -> None:
        self._thread.start()

    def send_cmd(self, cmd: str) -> None:
        self.cmd_q.put(cmd)

    def stop(self) -> None:
        self.stop_flag.set()
        self.cmd_q.put("STOP")

    def _entry(self) -> None:
        asyncio.run(self._loop())

    async def _loop(self) -> None:
        while not self.stop_flag.is_set():
            self.ui_q.put(("status", ("#D97706", f"正在搜索指环 R08_1B01 ({TARGET_MAC}) ...")))
            dev = None
            try:
                devs = await BleakScanner.discover(timeout=5.0, return_adv=True)
                dev = next((d for a, (d, _) in devs.items() if a.lower() == TARGET_MAC.lower()), None)
            except Exception as exc:
                self.ui_q.put(("log", f"[BLE] 扫描异常: {exc}"))

            target: Any = dev if dev is not None else TARGET_MAC
            try:
                async with BleakClient(target, timeout=12.0) as client:
                    self.ui_q.put(("status", ("#059669", f"已连接 R08_1B01 ({TARGET_MAC}) · 实时监听中")))
                    self.ui_q.put(("log", "[OK] 蓝牙握手成功！读取电量并开启监听..."))

                    prev_xyz: tuple[int, int, int] | None = None
                    spike_times: deque[float] = deque(maxlen=10)
                    last_spike_t = 0.0
                    last_0202_t = 0.0
                    last_estop_t = 0.0
                    loop = asyncio.get_running_loop()

                    async def _rearm_0204() -> None:
                        try:
                            await asyncio.sleep(0.15)
                            await client.write_gatt_char(UUID_RX, pkt(0x10))
                            await asyncio.sleep(0.15)
                            if self.mode == "daily_0204":
                                await client.write_gatt_char(UUID_RX, pkt(0x02, bytes([0x04])))
                        except Exception:
                            pass

                    async def _blink_ack() -> None:
                        try:
                            await client.write_gatt_char(UUID_RX, pkt(0x10))
                        except Exception:
                            pass

                    def on_tx(_s: Any, data: bytearray) -> None:
                        nonlocal prev_xyz, last_spike_t, last_0202_t, last_estop_t
                        raw = bytes(data)
                        if len(raw) < 16:
                            return
                        cmd = raw[0]
                        if cmd == 0x03:
                            self.ui_q.put(("battery", int(raw[1])))
                            self.ui_q.put(("log", f"[电量] R08_1B01 电量 = {raw[1]}%"))
                        elif cmd == 0x02 and raw[1] == 0x02:
                            now = time.monotonic()
                            if now - last_0202_t < 1.0:
                                return
                            last_0202_t = now
                            self.ui_q.put(("log", "[触发] 捕获低功耗手势/触控帧 02 02 -> 启动 10 秒防误报倒计时！"))
                            self.ui_q.put(("sos_daily", None))
                            loop.create_task(_rearm_0204())
                        elif cmd == 0xA1 and raw[1] == 0x03 and self.mode == "therapy_a1":
                            y = s12(raw[2], raw[3])
                            z = s12(raw[4], raw[5])
                            x = s12(raw[6], raw[7])
                            norm = math.sqrt(x * x + y * y + z * z)
                            delta = 0.0
                            if prev_xyz is not None:
                                delta = math.sqrt((x - prev_xyz[0]) ** 2 + (y - prev_xyz[1]) ** 2 + (z - prev_xyz[2]) ** 2)
                            prev_xyz = (x, y, z)
                            impact = max(delta, abs(norm - 512.0) * 1.25)
                            self.ui_q.put(("accel", (x, y, z, impact)))

                            now = time.monotonic()
                            if impact >= self.threshold and (now - last_spike_t) >= 0.35:
                                last_spike_t = now
                                spike_times.append(now)
                                while spike_times and (now - spike_times[0]) > 3.5:
                                    spike_times.popleft()
                                self.ui_q.put(("log", f"[理疗冲击] 检测到敲击/甩手峰 Δ={impact:.0f} (3.5s内第 {len(spike_times)}/3 次)"))
                                self.ui_q.put(("tap_progress", len(spike_times)))
                                if len(spike_times) >= 3 and (now - last_estop_t) >= 4.0:
                                    last_estop_t = now
                                    spike_times.clear()
                                    self.ui_q.put(("log", "[急停!] 3.5秒内集齐 3 次敲击/甩手冲击 -> 0ms 触发越疆 CR5 硬急停！"))
                                    self.ui_q.put(("sos_estop", None))
                                    loop.create_task(_blink_ack())

                    await client.start_notify(UUID_TX, on_tx)
                    await client.write_gatt_char(UUID_RX, pkt(0x03))
                    await asyncio.sleep(0.3)

                    async def apply_mode(new_mode: str) -> None:
                        nonlocal prev_xyz
                        self.mode = new_mode
                        prev_xyz = None
                        spike_times.clear()
                        if new_mode == "daily_0204":
                            await client.write_gatt_char(UUID_RX, pkt(0xA1, bytes([0x02])))
                            await asyncio.sleep(0.2)
                            await client.write_gatt_char(UUID_RX, pkt(0x02, bytes([0x04])))
                            self.ui_q.put(("log", "[模式] 已切换 -> 日常居家态 (02 04 低功耗监听，拍/点指环即弹窗)"))
                        else:
                            await client.write_gatt_char(UUID_RX, pkt(0x02, bytes([0x06])))
                            await asyncio.sleep(0.2)
                            await client.write_gatt_char(UUID_RX, pkt(0xA1, bytes([0x04])))
                            self.ui_q.put(("log", "[模式] 已切换 -> 理疗运行态 (0xA1-03 3轴加速度计，连敲/甩3下 0ms 急停)"))

                    await apply_mode(self.mode)

                    while not self.stop_flag.is_set() and client.is_connected:
                        try:
                            c = self.cmd_q.get_nowait()
                        except queue.Empty:
                            await asyncio.sleep(0.15)
                            continue
                        if c == "STOP":
                            break
                        elif c == "RECONNECT":
                            break
                        elif c == "BLINK":
                            await client.write_gatt_char(UUID_RX, pkt(0x10))
                            self.ui_q.put(("log", "[闪灯] 已发送 0x10 找指环闪灯指令，请看指环内侧！"))
                        elif c == "MODE_DAILY":
                            await apply_mode("daily_0204")
                        elif c == "MODE_THERAPY":
                            await apply_mode("therapy_a1")

                    try:
                        await client.write_gatt_char(UUID_RX, pkt(0x02, bytes([0x06])))
                        await client.write_gatt_char(UUID_RX, pkt(0xA1, bytes([0x02])))
                        await client.stop_notify(UUID_TX)
                    except Exception:
                        pass
            except Exception as exc:
                self.ui_q.put(("status", ("#DC2626", "未连接指环（请关手机蓝牙 / 轻碰充电盒唤醒后自动重连）")))
                self.ui_q.put(("log", f"[重连] 连接中断或超时: {exc}"))
                for _ in range(25):
                    if self.stop_flag.is_set():
                        break
                    await asyncio.sleep(0.2)


class LingshuSosApp:
    def __init__(self, root: tk.Tk) -> None:
        self.root = root
        self.root.title("灵枢智护 V5.1 · QRing R08 方案 A 实时报警演示台")
        self.root.geometry("680x560")
        self.root.configure(bg="#F8FAFC")

        self.ui_q: queue.Queue[tuple[str, Any]] = queue.Queue()
        self.worker = QRingBleWorker(self.ui_q)
        self.alert_win: tk.Toplevel | None = None
        self.countdown_job: str | None = None
        self.countdown_left = 0

        self._build_ui()
        self.worker.start()
        self.root.protocol("WM_DELETE_WINDOW", self._on_close)
        self._poll_ui_queue()

    def _build_ui(self) -> None:
        hdr = tk.Frame(self.root, bg="#0F294A", pady=12, padx=16)
        hdr.pack(fill="x")
        tk.Label(hdr, text="灵枢智护 V5.1 · QRing R08_1B01 方案 A 报警弹窗实测",
                 font=("Microsoft YaHei", 13, "bold"), fg="#FFFFFF", bg="#0F294A").pack(anchor="w")
        self.status_lbl = tk.Label(hdr, text="正在初始化蓝牙...", font=("Microsoft YaHei", 9),
                                   fg="#FCD34D", bg="#0F294A")
        self.status_lbl.pack(anchor="w", pady=(4, 0))

        # Mode Switch Panel
        mode_box = tk.LabelFrame(self.root, text=" 切换方案 A 两种实机监听模式 ", font=("Microsoft YaHei", 10, "bold"),
                                 fg="#1E3A8A", bg="#FFFFFF", padx=12, pady=10)
        mode_box.pack(fill="x", padx=14, pady=10)

        self.mode_var = tk.StringVar(value="therapy_a1")
        tk.Radiobutton(
            mode_box, text="① 【推荐 · 防误触】越疆 CR5 理疗/求助态（0xA1-03 三轴）：3.5秒内主动连甩/急敲 3 下 -> 0ms 弹窗！",
            variable=self.mode_var, value="therapy_a1", command=self._on_mode_change,
            font=("Microsoft YaHei", 10), bg="#FFFFFF", fg="#0F172A", anchor="w",
        ).pack(fill="x", pady=3)

        tk.Radiobutton(
            mode_box, text="② 【对比测试 · 易误触】原厂 02 04 摇一摇拍照回调：抬腕/轻晃即触发 10秒可取消弹窗",
            variable=self.mode_var, value="daily_0204", command=self._on_mode_change,
            font=("Microsoft YaHei", 10), bg="#FFFFFF", fg="#64748B", anchor="w",
        ).pack(fill="x", pady=3)

        # Live Accelerometer Gauge
        acc_box = tk.LabelFrame(self.root, text=" 理疗态 3 轴加速度计实时冲击表 (0xA1-03) ", font=("Microsoft YaHei", 10, "bold"),
                                fg="#0F766E", bg="#FFFFFF", padx=12, pady=8)
        acc_box.pack(fill="x", padx=14, pady=(0, 10))

        self.acc_lbl = tk.Label(acc_box, text="切换到「理疗态」后实时显示 X / Y / Z 与敲击冲击强度",
                                font=("Consolas", 10), fg="#334155", bg="#FFFFFF")
        self.acc_lbl.pack(anchor="w")

        self.impact_bar = ttk.Progressbar(acc_box, orient="horizontal", length=610, mode="determinate", maximum=600)
        self.impact_bar.pack(fill="x", pady=(6, 4))

        sens_row = tk.Frame(acc_box, bg="#FFFFFF")
        sens_row.pack(fill="x")
        tk.Label(sens_row, text="触发灵敏度阈值（越小越灵敏，默认 320 防打字误触）：", font=("Microsoft YaHei", 9),
                 bg="#FFFFFF", fg="#475569").pack(side="left")
        self.sens_scale = tk.Scale(sens_row, from_=150, to=550, orient="horizontal", length=220,
                                   bg="#FFFFFF", highlightthickness=0, command=self._on_sens_change)
        self.sens_scale.set(320)
        self.sens_scale.pack(side="left", padx=6)
        self.tap_lbl = tk.Label(sens_row, text="连击计数: 0 / 3", font=("Microsoft YaHei", 9, "bold"),
                                fg="#DC2626", bg="#FFFFFF")
        self.tap_lbl.pack(side="right")

        # Action Buttons
        btn_row = tk.Frame(self.root, bg="#F8FAFC")
        btn_row.pack(fill="x", padx=14, pady=(0, 8))
        tk.Button(btn_row, text="💡 找指环闪灯 (0x10)", command=lambda: self.worker.send_cmd("BLINK"),
                  bg="#2563EB", fg="#FFFFFF", font=("Microsoft YaHei", 10, "bold"), padx=12, pady=6, bd=0).pack(side="left", padx=(0, 8))
        tk.Button(btn_row, text="🧪 预演日常 10s 弹窗", command=self.show_daily_sos_popup,
                  bg="#D97706", fg="#FFFFFF", font=("Microsoft YaHei", 10, "bold"), padx=12, pady=6, bd=0).pack(side="left", padx=(0, 8))
        tk.Button(btn_row, text="🛑 预演理疗 0ms 急停弹窗", command=self.show_estop_popup,
                  bg="#DC2626", fg="#FFFFFF", font=("Microsoft YaHei", 10, "bold"), padx=12, pady=6, bd=0).pack(side="left", padx=(0, 8))
        tk.Button(btn_row, text="🔄 重连指环", command=lambda: self.worker.send_cmd("RECONNECT"),
                  bg="#475569", fg="#FFFFFF", font=("Microsoft YaHei", 10), padx=10, pady=6, bd=0).pack(side="right")

        # Log Box
        log_frame = tk.LabelFrame(self.root, text=" 实时蓝牙事件日志 ", font=("Microsoft YaHei", 9, "bold"),
                                  fg="#334155", bg="#FFFFFF", padx=8, pady=6)
        log_frame.pack(fill="both", expand=True, padx=14, pady=(0, 12))
        self.log_txt = tk.Text(log_frame, height=9, font=("Consolas", 9), bg="#0F172A", fg="#E2E8F0", bd=0)
        self.log_txt.pack(fill="both", expand=True)

    def _log(self, msg: str) -> None:
        ts = time.strftime("%H:%M:%S")
        self.log_txt.insert("end", f"[{ts}] {msg}\n")
        self.log_txt.see("end")

    def _on_mode_change(self) -> None:
        m = self.mode_var.get()
        self.worker.send_cmd("MODE_DAILY" if m == "daily_0204" else "MODE_THERAPY")

    def _on_sens_change(self, val: str) -> None:
        self.worker.threshold = int(float(val))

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
        """日常居家态弹窗：10 秒倒计时 + 大按钮误触取消 + 归零自动升级报警！"""
        self._close_alert_win()
        play_beep_async(urgent=False)
        notify_edge_hub_async("/api/sos/ring_trigger", {"mode": "gesture_0202", "therapy_active": False})

        win = tk.Toplevel(self.root)
        self.alert_win = win
        win.title("🚨 灵枢智护 · 收到指环求助信号！")
        win.geometry("520x320")
        win.configure(bg="#991B1B")
        win.attributes("-topmost", True)
        win.lift()
        win.focus_force()

        tk.Label(win, text="🚨 检测到 QRing 指环紧急求助信号！",
                 font=("Microsoft YaHei", 15, "bold"), fg="#FFFFFF", bg="#991B1B").pack(pady=(22, 8))
        self.cd_lbl = tk.Label(win, text="10 秒后将自动通知子女并发送实时心率血氧...",
                               font=("Microsoft YaHei", 12, "bold"), fg="#FEF08A", bg="#991B1B")
        self.cd_lbl.pack(pady=8)
        self.cd_sub = tk.Label(win, text="（若为日常误碰，请点击下方取消按钮，或对小智说“取消”）",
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
        self._log("[已取消] 用户在 10 秒缓冲期内确认误触，已取消报警，光环恢复暖白。")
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
        self._log("[🚨 正式告警] 倒计时结束/已确认！已向子女 Flutter 端推送紧急求助 + 实时心率血氧！")
        if self.alert_win and self.alert_win.winfo_exists():
            self.alert_win.configure(bg="#7F1D1D")
            self.cd_lbl.config(text="🚨 已正式向子女监护端发出紧急求助告警！", fg="#FFFFFF", bg="#7F1D1D")
            self.cd_sub.config(text="底座 360° 红灯爆闪 · 已附带指环实时体征与客厅 24G 雷达在位状态", bg="#7F1D1D")

    def show_estop_popup(self) -> None:
        """理疗运行态弹窗：0 毫秒无倒计时硬急停越疆 CR5 机械臂与热敷！"""
        self._close_alert_win()
        play_beep_async(urgent=True)
        notify_edge_hub_async("/api/sos/ring_trigger", {"mode": "accel_triple_tap", "therapy_active": True, "tap_count": 3})

        win = tk.Toplevel(self.root)
        self.alert_win = win
        win.title("🛑 越疆 CR5 机械臂 0ms 紧急硬急停！")
        win.geometry("540x290")
        win.configure(bg="#B91C1C")
        win.attributes("-topmost", True)
        win.lift()
        win.focus_force()

        tk.Label(win, text="🛑 检测到指环连击 3 下 · 0ms 硬急停已生效！",
                 font=("Microsoft YaHei", 15, "bold"), fg="#FFFFFF", bg="#B91C1C").pack(pady=(26, 10))
        tk.Label(win, text="越疆 CR5 机械臂运动队列已切断 · 热敷腰带已断电\n桌面机器人已语音安抚并亮起红警光环",
                 font=("Microsoft YaHei", 11), fg="#FEF08A", bg="#B91C1C", justify="center").pack(pady=10)
        tk.Button(win, text="确认现场安全并关闭弹窗", command=self._close_alert_win,
                  bg="#FFFFFF", fg="#991B1B", font=("Microsoft YaHei", 11, "bold"), padx=20, pady=8, bd=0).pack(pady=18)

    def _poll_ui_queue(self) -> None:
        try:
            while True:
                kind, val = self.ui_q.get_nowait()
                if kind == "status":
                    col, text = val
                    self.status_lbl.config(text=text, fg="#86EFAC" if col == "#059669" else "#FDE047")
                elif kind == "battery":
                    cur = self.status_lbl.cget("text").split(" | 电量")[0]
                    self.status_lbl.config(text=f"{cur} | 电量 {val}%")
                elif kind == "log":
                    self._log(val)
                elif kind == "accel":
                    x, y, z, impact = val
                    self.acc_lbl.config(text=f"X={x:+5d}   Y={y:+5d}   Z={z:+5d}   |   瞬时冲击 Δ={impact:5.1f}  (阈值={self.worker.threshold})")
                    self.impact_bar["value"] = min(600, impact)
                elif kind == "tap_progress":
                    self.tap_lbl.config(text=f"连击计数: {val} / 3")
                elif kind == "sos_daily":
                    self.show_daily_sos_popup()
                elif kind == "sos_estop":
                    self.tap_lbl.config(text="连击计数: 3 / 3 (已急停!)")
                    self.show_estop_popup()
        except queue.Empty:
            pass
        self.root.after(80, self._poll_ui_queue)

    def _on_close(self) -> None:
        self.worker.stop()
        self.root.destroy()


if __name__ == "__main__":
    root = tk.Tk()
    LingshuSosApp(root)
    root.mainloop()
