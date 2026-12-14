"""边缘中枢全局配置（零端口冲突：Core=8000, Xiaozhi=8001/8003, EdgeHub=8002）。"""

from __future__ import annotations

import os
from dataclasses import dataclass
from pathlib import Path


def _load_dotenv_file() -> None:
    """自动加载 desktop_robot_edge/.env（不覆盖外部已显式传入的环境变量）。"""
    env_path = Path(__file__).resolve().parent.parent / ".env"
    if not env_path.exists():
        return
    try:
        for raw_line in env_path.read_text(encoding="utf-8").splitlines():
            line = raw_line.strip()
            if not line or line.startswith("#") or "=" not in line:
                continue
            key, val = line.split("=", 1)
            key = key.strip()
            val = val.strip().strip('"').strip("'")
            if key:
                os.environ.setdefault(key, val)
    except Exception:
        pass


_load_dotenv_file()


def _env_bool(key: str, default: bool) -> bool:
    raw = os.getenv(key)
    if raw is None:
        return default
    return raw.strip().lower() in ("1", "true", "yes", "on")


@dataclass(frozen=True)
class EdgeConfig:
    edge_port: int = int(os.getenv("LINGSHU_EDGE_PORT", "8002"))
    core_api_url: str = os.getenv("LINGSHU_CORE_API_URL", "http://127.0.0.1:8000").rstrip("/")
    core_api_token: str = os.getenv("LINGSHU_CORE_API_TOKEN", "")
    admin_token: str = os.getenv("LINGSHU_ADMIN_TOKEN", "")
    device_token: str = os.getenv("LINGSHU_DEVICE_TOKEN", "")
    service_token: str = os.getenv("LINGSHU_SERVICE_TOKEN", "")
    cloud_memory_enabled: bool = _env_bool("LINGSHU_CLOUD_MEMORY_ENABLED", True)
    workbench_armed: bool = _env_bool("LINGSHU_WORKBENCH_ARMED", False)
    sos_notify_url: str = os.getenv("LINGSHU_SOS_NOTIFY_URL", "").strip()
    sos_notify_token: str = os.getenv("LINGSHU_SOS_NOTIFY_TOKEN", "")

    xiaozhi_proactive_url: str = os.getenv(
        "XIAOZHI_PROACTIVE_URL", "http://127.0.0.1:8003/api/lingshu/speak"
    )
    default_device_id: str = os.getenv("XIAOZHI_DEFAULT_DEVICE_ID", "lingshu-v5-livingroom-01")

    # QRing (Colmi R02 / R08 Nordic UART 6E40FFF0-B5A3-F393-E0A9-E50E24DCCA9E)
    qring_enabled: bool = _env_bool("QRING_ENABLED", False)
    qring_mac: str = os.getenv("QRING_MAC_ADDRESS", "").strip()
    qring_poll_sec: int = int(os.getenv("QRING_POLL_INTERVAL_SEC", "1800"))
    qring_away_timeout_sec: int = int(os.getenv("QRING_AWAY_TIMEOUT_SEC", "3600"))
    qring_vitals_max_age_sec: int = max(1, int(os.getenv("QRING_VITALS_MAX_AGE_SEC", "2100")))
    qring_gateway_timeout_sec: int = max(1, int(os.getenv("QRING_GATEWAY_TIMEOUT_SEC", "2400")))

    # Windows Raw Input 纯电容触控守护（V5.3 已交由底座 ESP32-C3 独立微网关解码，本机默认关闭防电脑蓝牙冲突）
    qring_touch_enabled: bool = _env_bool("QRING_TOUCH_ENABLED", False)
    qring_touch_hid_tag: str = os.getenv("QRING_TOUCH_HID_TAG", "").strip().upper()

    # 24GHz 雷达距离门与行为规则
    radar_wake_cm: int = int(os.getenv("RADAR_WAKE_DISTANCE_CM", "250"))
    radar_estop_cm: int = int(os.getenv("RADAR_ESTOP_DISTANCE_CM", "80"))
    radar_max_age_sec: int = max(1, int(os.getenv("RADAR_MAX_AGE_SEC", "20")))
    sedentary_remind_min: int = int(os.getenv("SEDENTARY_REMIND_MIN", "60"))

    # 主动播报防骚扰冷却时间（秒）
    welcome_cooldown_sec: int = int(os.getenv("WELCOME_COOLDOWN_SEC", "600"))
    alert_cooldown_sec: int = int(os.getenv("ALERT_COOLDOWN_SEC", "60"))

    # RASC 2.0 确定性生理红/黄安全阈值
    spo2_red_threshold: int = 90        # <90% 立即红警
    spo2_yellow_threshold: int = 94     # 90~93% 黄警观察
    hr_high_red: int = 125              # 静息心率 >125 bpm 红警
    hr_high_yellow: int = 105           # 静息心率 106~125 bpm 黄警
    hr_low_red: int = 45                # 静息心率 <45 bpm 红警
    hr_low_yellow: int = 52             # 静息心率 45~51 bpm 黄警


settings = EdgeConfig()
