"""实时感知状态总线（QRing 生理体征 + 归家围栏 + 24G 雷达 + 光环 + 主动播报历史）。"""

from __future__ import annotations

from collections import deque
from dataclasses import dataclass, field
from datetime import datetime, timezone
from typing import Any


def utc_now_iso() -> str:
    return datetime.now(timezone.utc).isoformat()


@dataclass
class QRingSnapshot:
    connected: bool = False
    presence_state: str = "UNKNOWN"     # AWAY / HOME / UNKNOWN
    rssi: int | None = None
    heart_rate_bpm: int | None = None
    spo2_pct: int | None = None
    battery_pct: int | None = None
    steps_today: int = 0
    source: str = "uninitialized"       # ble_live / simulated
    updated_at: str = field(default_factory=utc_now_iso)


@dataclass
class RadarSnapshot:
    device_id: str = "lingshu-v5-livingroom-01"
    online: bool = False
    presence: bool = False
    target_state: str = "NONE"          # NONE / MOVING / STATIONARY / BOTH
    distance_cm: int = 999
    sedentary_minutes: int = 0
    cr5_workbench_active: bool = False  # 为 True 时，<80cm 触发防侵入机械臂急停
    updated_at: str = field(default_factory=utc_now_iso)


@dataclass
class ProactiveRecord:
    timestamp: str
    event_type: str                     # welcome_home / rasc_red / rasc_yellow / sedentary / intrusion_estop
    text: str
    halo_mode: str                      # warm_white / cyan / amber / red_flash
    delivered_to_xiaozhi: bool
    detail: str = ""


class EdgeStateStore:
    """进程内统一状态库，供 Context Provider、插件函数和 Flutter 监护端读取。"""

    def __init__(self) -> None:
        self.qring = QRingSnapshot()
        self.radar = RadarSnapshot()
        self.halo_mode: str = "warm_white"
        self.last_welcome_ts: float = 0.0
        self.last_alert_ts: float = 0.0
        self.proactive_history: deque[ProactiveRecord] = deque(maxlen=50)
        self.home_devices: dict[str, dict[str, Any]] = {
            "heating_belt": {"name": "居家智能热敷腰带", "online": False, "on": False, "temp_c": 42},
            "diffuser": {"name": "艾草/助眠香薰机", "online": False, "on": False, "mode": "gentle"},
            "pillbox": {"name": "ESP32 智能药盒", "online": False, "taken_morning": True, "taken_evening": False},
        }

    def snapshot(self) -> dict[str, Any]:
        return {
            "qring": self.qring.__dict__,
            "radar": self.radar.__dict__,
            "halo_mode": self.halo_mode,
            "home_devices": self.home_devices,
            "recent_proactive": [r.__dict__ for r in list(self.proactive_history)[-10:]],
        }


state_store = EdgeStateStore()
