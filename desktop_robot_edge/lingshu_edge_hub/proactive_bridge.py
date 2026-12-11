"""主动播报与机械臂急停调度器。

职责：
1. 将「归家迎宾 / RASC 红黄预警 / 久坐提醒」转换为自然口语文本，并推送到
   `xinnan-tech/xiaozhi-esp32-server` 开放的 `/api/lingshu/speak` 接口，驱动 ESP32 主动开口与切换底座 360° 光环；
2. 遇到 RASC 红警或 <80cm 防侵入时，立即联动既有 `D:\Lingshu\server` (:8000/api/robot/estop) 触发急停。
"""

from __future__ import annotations

import asyncio
import logging
import os
import socket
import time
from typing import Any

import httpx

from .config import settings
from .event_bus import event_bus
from .rasc_gate import RascAssessment
from .state_store import ProactiveRecord, state_store, utc_now_iso

logger = logging.getLogger("lingshu.edge.proactive")

_esp32_s3_ip: str = os.getenv("ESP32_S3_IP", "10.42.177.98").strip()
ESP32_S3_WAKE_UDP_PORT = 9002
ESP32_LAN_DISCOVERY_PORT = 9003


class _LanDiscoveryProtocol(asyncio.DatagramProtocol):
    """响应 ESP32-S3 / ESP32-C3 的局域网 UDP 9003 广播发现，彻底解决热点重开换 IP 失联问题。"""

    def __init__(self, on_c3_ip=None) -> None:
        self._transport: asyncio.DatagramTransport | None = None
        self._on_c3_ip = on_c3_ip

    def connection_made(self, transport: asyncio.BaseTransport) -> None:
        self._transport = transport  # type: ignore[assignment]

    def datagram_received(self, data: bytes, addr: tuple[str, int]) -> None:
        msg = data.decode("utf-8", errors="ignore").strip()
        if not msg.startswith("WHO_IS_LINGSHU_HUB"):
            return
        parts = msg.split("|")
        role = parts[1].strip().lower() if len(parts) >= 2 else ""
        src_ip = addr[0]
        if role == "s3":
            set_esp32_s3_ip(src_ip)
        elif role == "c3" and self._on_c3_ip:
            self._on_c3_ip(src_ip)
        reply = f"LINGSHU_HUB|{settings.edge_port}|8003|8001".encode("utf-8")
        if self._transport is not None:
            self._transport.sendto(reply, addr)
        logger.info("UDP 9003 局域网自动发现响应 [%s] %s:%d -> %s", role or "esp32", src_ip, addr[1], reply.decode())


async def start_lan_discovery_server(on_c3_ip=None) -> asyncio.DatagramTransport | None:
    try:
        loop = asyncio.get_running_loop()
        sock = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
        sock.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)
        sock.setsockopt(socket.SOL_SOCKET, socket.SO_BROADCAST, 1)
        sock.bind(("0.0.0.0", ESP32_LAN_DISCOVERY_PORT))
        transport, _ = await loop.create_datagram_endpoint(
            lambda: _LanDiscoveryProtocol(on_c3_ip=on_c3_ip),
            sock=sock,
        )
        logger.info("UDP %d 局域网自动发现服务已就绪（热点切换免重烧）", ESP32_LAN_DISCOVERY_PORT)
        return transport
    except Exception as exc:
        logger.warning("启动 UDP %d 自动发现服务失败（不影响主服务）: %s", ESP32_LAN_DISCOVERY_PORT, exc)
        return None


def set_esp32_s3_ip(ip: str) -> None:
    global _esp32_s3_ip
    if ip and ip != "127.0.0.1":
        _esp32_s3_ip = ip


def send_udp_wake_to_s3(halo_mode: str, emotion: str, short_msg: str) -> bool:
    """向处于待命态的 ESP32-S3 发送 UDP 9002 瞬时唤醒包，拉起 WebSocket 以接管语音播报。"""
    if not _esp32_s3_ip:
        return False
    try:
        clean_msg = (short_msg or "").replace("|", " ").replace("\n", " ")[:120]
        pkt = f"WAKE|{halo_mode}|{emotion}|{clean_msg}".encode("utf-8")[:210]
        sock = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
        sock.sendto(pkt, (_esp32_s3_ip, ESP32_S3_WAKE_UDP_PORT))
        sock.close()
        logger.info("已向 ESP32-S3 (%s:%d) 发送待命唤醒包 [%s/%s]", _esp32_s3_ip, ESP32_S3_WAKE_UDP_PORT, halo_mode, emotion)
        return True
    except Exception as exc:
        logger.warning("发送 ESP32-S3 UDP 唤醒包失败: %s", exc)
        return False


async def push_proactive_speech(
    event_type: str,
    text: str,
    halo_mode: str = "warm_white",
    bypass_cooldown: bool = False,
    device_id: str | None = None,
) -> ProactiveRecord:
    """向开源小智 Python 后端推送主动播报任务（离线时优雅降级并记入历史，不崩服务）。"""
    now = time.monotonic()
    if not bypass_cooldown:
        if event_type == "welcome_home" and (now - state_store.last_welcome_ts) < settings.welcome_cooldown_sec:
            rec = ProactiveRecord(
                timestamp=utc_now_iso(),
                event_type=event_type,
                text=text,
                halo_mode=halo_mode,
                delivered_to_xiaozhi=False,
                detail="迎宾处于防骚扰冷却期内，本次略过播报",
            )
            state_store.proactive_history.append(rec)
            return rec
        if event_type in ("rasc_yellow", "sedentary") and (now - state_store.last_alert_ts) < settings.alert_cooldown_sec:
            rec = ProactiveRecord(
                timestamp=utc_now_iso(),
                event_type=event_type,
                text=text,
                halo_mode=halo_mode,
                delivered_to_xiaozhi=False,
                detail="提醒处于防骚扰冷却期内，本次略过播报",
            )
            state_store.proactive_history.append(rec)
            return rec

    state_store.halo_mode = halo_mode
    payload: dict[str, Any] = {
        "device_id": device_id or state_store.radar.device_id or settings.default_device_id,
        "event_type": event_type,
        "text": text,
        "halo_mode": halo_mode,
    }

    delivered = False
    detail = ""
    emotion = "shocked" if halo_mode == "red_flash" else ("happy" if event_type in ("welcome_home", "ring_sos_cancelled") else "neutral")
    try:
        async with httpx.AsyncClient(timeout=8.0, trust_env=False) as client:
            resp = await client.post(settings.xiaozhi_proactive_url, json=payload)
            if resp.status_code == 200:
                delivered = True
                detail = f"HTTP 200: {resp.text[:160]}"
            elif resp.status_code == 503:
                # ESP32-S3 当前在待命态（WebSocket 未连）：先发 UDP 9002 唤醒 S3 主动连回，再短轮询下发语音！
                send_udp_wake_to_s3(halo_mode, emotion, text)
                detail = f"HTTP 503 -> UDP唤醒({_esp32_s3_ip}:9002)重试中"
                for attempt in range(7):
                    await asyncio.sleep(0.55)
                    r2 = await client.post(settings.xiaozhi_proactive_url, json=payload)
                    if r2.status_code == 200:
                        delivered = True
                        detail = f"HTTP 200 (UDP唤醒后第{attempt + 1}次送达): {r2.text[:140]}"
                        logger.info("ESP32-S3 待命唤醒播报成功 [%s]: %s", event_type, text[:40])
                        break
                    detail = f"HTTP {r2.status_code} (UDP唤醒重试{attempt + 1}次): {r2.text[:120]}"
            else:
                detail = f"HTTP {resp.status_code}: {resp.text[:160]}"
    except Exception as exc:
        detail = f"小智后端暂未启动或不可达（已本地留痕，接入后自动生效）: {exc}"
        logger.info("主动播报降级留痕 [%s]: %s", event_type, text)

    event_bus.publish(
        "proactive_alert",
        {
            "event_type": event_type,
            "text": text,
            "halo_mode": halo_mode,
            "delivered": delivered,
            "detail": detail,
        },
    )

    if event_type == "welcome_home":
        state_store.last_welcome_ts = now
    else:
        state_store.last_alert_ts = now

    rec = ProactiveRecord(
        timestamp=utc_now_iso(),
        event_type=event_type,
        text=text,
        halo_mode=halo_mode,
        delivered_to_xiaozhi=delivered,
        detail=detail,
    )
    state_store.proactive_history.append(rec)
    return rec


async def trigger_core_robot_estop(reason: str) -> dict[str, Any]:
    """联动既有 D:\\Lingshu\\server (:8000) 的 /api/robot/estop 机械臂急停接口。"""
    headers: dict[str, str] = {}
    if settings.core_api_token:
        headers["Authorization"] = f"Bearer {settings.core_api_token}"
    url = f"{settings.core_api_url}/api/robot/estop"
    try:
        async with httpx.AsyncClient(timeout=2.0, trust_env=False) as client:
            resp = await client.post(url, headers=headers)
            return {
                "triggered": resp.status_code == 200,
                "status_code": resp.status_code,
                "reason": reason,
                "body": resp.text[:200],
            }
    except Exception as exc:
        logger.warning("联动既有 8000 机械臂急停接口失败（如理疗端未启动可忽略）: %s", exc)
        return {"triggered": False, "status_code": 0, "reason": reason, "body": str(exc)}


async def handle_rasc_consequences(assessment: RascAssessment) -> dict[str, Any]:
    """根据 RASC 2.0 评级自动执行光环变色、主动播报与机械臂急停。"""
    state_store.halo_mode = assessment.recommended_halo
    result: dict[str, Any] = {"rasc": assessment.__dict__, "proactive": None, "estop": None}

    if assessment.level == "RED":
        if assessment.requires_estop:
            result["estop"] = await trigger_core_robot_estop(assessment.summary)
        speak_text = (
            "安全提醒！检测到有人靠近机械臂安全区，理疗已立刻暂停，请退后一步确保安全。"
            if assessment.code == "WORKBENCH_INTRUSION"
            else f"健康紧急提醒！{assessment.summary}。请马上坐下休息，需要我帮您联系家人吗？"
        )
        rec = await push_proactive_speech(
            event_type="intrusion_estop" if assessment.code == "WORKBENCH_INTRUSION" else "rasc_red",
            text=speak_text,
            halo_mode="red_flash",
            bypass_cooldown=True,
        )
        result["proactive"] = rec.__dict__
    elif assessment.level == "YELLOW":
        rec = await push_proactive_speech(
            event_type="sedentary" if assessment.code == "SEDENTARY_ALERT" else "rasc_yellow",
            text=f"贴心提醒：{assessment.summary}。",
            halo_mode="amber",
            bypass_cooldown=False,
        )
        result["proactive"] = rec.__dict__

    return result
