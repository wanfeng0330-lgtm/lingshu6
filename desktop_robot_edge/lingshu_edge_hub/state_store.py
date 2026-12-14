"""实时感知状态总线（QRing 生理体征 + 归家围栏 + 24G 雷达 + 光环 + 主动播报历史）。"""

from __future__ import annotations

from collections import deque
from dataclasses import dataclass, field
from datetime import datetime, timezone
from time import monotonic
from typing import Any

from .config import settings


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
    heart_rate_sample_at: float | None = None
    spo2_sample_at: float | None = None
    gateway_seen_at: float | None = None
    gateway_reconnected_at: float | None = None
    gateway_ble_connected: bool | None = None
    gateway_boot_id: int | None = None
    wifi_epoch: int | None = None
    _last_gateway_hr: tuple[int, float] | None = None
    _last_gateway_spo2: tuple[int, float] | None = None

    def update_vitals(self, heart_rate: int | None, spo2: int | None, *,
                      clear_missing: bool = False, clear_missing_spo2: bool | None = None) -> None:
        now = monotonic()
        if heart_rate is not None or clear_missing:
            self.heart_rate_bpm = heart_rate
            self.heart_rate_sample_at = now if heart_rate is not None else None
        if clear_missing_spo2 is None:
            clear_missing_spo2 = clear_missing
        if spo2 is not None or clear_missing_spo2:
            self.spo2_pct = spo2
            self.spo2_sample_at = now if spo2 is not None else None
        # 网关重启和失效通知会清空实时值。仅实际复测才能替换同一指标的红警依据。
        if self.source == "esp32_c3_gateway":
            if heart_rate is not None:
                self._last_gateway_hr = (heart_rate, now)
            if spo2 is not None:
                self._last_gateway_spo2 = (spo2, now)
        else:
            self._last_gateway_hr = self._last_gateway_spo2 = None

    def alert_samples(self, *, now: float) -> tuple[int | None, int | None]:
        hr, spo2 = self.recent_samples(now=now)
        if self.source != "esp32_c3_gateway":
            return hr, spo2
        cutoff = now - settings.qring_vitals_max_age_sec
        if hr is None and self._last_gateway_hr and self._last_gateway_hr[1] >= cutoff:
            hr = self._last_gateway_hr[0]
        if spo2 is None and self._last_gateway_spo2 and self._last_gateway_spo2[1] >= cutoff:
            spo2 = self._last_gateway_spo2[0]
        return hr, spo2

    def gateway_online(self, *, now: float | None = None) -> bool:
        now = monotonic() if now is None else now
        return self.gateway_seen_at is not None and now - self.gateway_seen_at < settings.qring_gateway_timeout_sec

    def fresh_vitals(self, *, now: float | None = None) -> tuple[int | None, int | None]:
        now = monotonic() if now is None else now
        if self.source == "esp32_c3_gateway":
            if not self.gateway_online(now=now):
                return None, None
            return self.recent_samples(now=now, since=self.gateway_reconnected_at)
        return self.recent_samples(now=now)

    def recent_samples(self, *, now: float, since: float | None = None) -> tuple[int | None, int | None]:
        # C3 的 Burst 模式会在测量后释放蓝牙，读数仍按独立的采样时效使用。
        if self.presence_state != "HOME" or (not self.connected and self.source != "esp32_c3_gateway"):
            return None, None
        cutoff = now - settings.qring_vitals_max_age_sec
        if since is not None:
            cutoff = max(cutoff, since)
        hr = self.heart_rate_bpm if self.heart_rate_sample_at is not None and self.heart_rate_sample_at >= cutoff else None
        spo2 = self.spo2_pct if self.spo2_sample_at is not None and self.spo2_sample_at >= cutoff else None
        return hr, spo2


@dataclass
class RadarSnapshot:
    device_id: str = "lingshu-v5-livingroom-01"
    online: bool = False
    presence: bool = False
    target_state: str = "NONE"          # NONE / MOVING / STATIONARY / BOTH
    distance_cm: int = 999
    sedentary_minutes: int = 0
    cr5_workbench_active: bool = False  # 由中枢和理疗控制端管理
    updated_at: str = field(default_factory=utc_now_iso)
    distance_valid: bool = False
    sensor_ok: bool = False
    received_at: float | None = None
    voice_device_id: str = ""


@dataclass
class ProactiveRecord:
    timestamp: str
    event_type: str                     # welcome_home / rasc_red / rasc_yellow / sedentary / intrusion_estop
    text: str
    halo_mode: str                      # warm_white / cyan / amber / red_flash
    delivered_to_xiaozhi: bool
    detail: str = ""
    delivery_status: str = "unavailable"


class EdgeStateStore:
    """进程内统一状态库，供 Context Provider、插件函数和 Flutter 监护端读取。"""

    def __init__(self) -> None:
        self.qring = QRingSnapshot()
        self.retired_gateway_boot_ids: deque[int] = deque(maxlen=16)
        self.radar = RadarSnapshot(cr5_workbench_active=settings.workbench_armed)
        self.halo_mode: str = "warm_white"
        self.rasc_halo_mode: str = "amber"
        self.rasc_code: str = "VITALS_UNAVAILABLE"
        self.manual_estop_latched = False
        self.manual_estop_pending_reason: str | None = None
        self.last_manual_estop_at: float | None = None
        self.estop_result: dict[str, Any] | None = None
        self.estop_in_progress = False
        self.last_auto_estop_at: float | None = None
        self.auto_estop_confirmed = False
        self.ring_sos_active = False
        self.last_welcome_ts: float = 0.0
        self.qring_arrival_pending = False
        self.last_alert_ts: float = 0.0
        self.proactive_history: deque[ProactiveRecord] = deque(maxlen=50)
        self.home_devices: dict[str, dict[str, Any]] = {
            "heating_belt": {"name": "居家智能热敷腰带", "online": False, "on": False, "temp_c": 42, "mode": "simulated"},
            "diffuser": {"name": "艾草/助眠香薰机", "online": False, "on": False, "mode": "gentle"},
            "pillbox": {"name": "ESP32 智能药盒", "online": False, "taken_morning": True, "taken_evening": False},
        }

    def alert_halo(self, preferred: str) -> str:
        if self.manual_estop_latched or self.ring_sos_active or self.rasc_halo_mode == "red_flash":
            return "red_flash"
        if preferred == "warm_white" and self.rasc_halo_mode == "amber":
            return "amber"
        return preferred

    def snapshot(self) -> dict[str, Any]:
        now = monotonic()
        hr, spo2 = self.qring.fresh_vitals(now=now)
        gateway_online = self.qring.gateway_online(now=now)
        return {
            "qring": {
                **{key: value for key, value in vars(self.qring).items() if not key.startswith("_")},
                "gateway_online": gateway_online,
                "connected": self.qring.connected if self.qring.source != "esp32_c3_gateway" else (
                    gateway_online and self.qring.connected
                ),
                "vitals_current": {"heart_rate_bpm": hr, "spo2_pct": spo2},
            },
            "radar": self.radar.__dict__,
            "halo_mode": self.halo_mode,
            "estop": self.estop_result,
            "auto_estop_confirmed": self.auto_estop_confirmed,
            "manual_estop_latched": self.manual_estop_latched,
            "manual_estop_pending": self.manual_estop_pending_reason is not None,
            "home_devices": self.home_devices,
            "recent_proactive": [r.__dict__ for r in list(self.proactive_history)[-10:]],
        }


state_store = EdgeStateStore()
