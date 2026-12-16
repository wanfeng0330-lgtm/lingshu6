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
from ipaddress import IPv4Address
from typing import Any

import httpx

from .access import bearer_headers
from .config import settings
from .event_bus import event_bus
from .rasc_gate import RascAssessment
from .state_store import ProactiveRecord, state_store, utc_now_iso

logger = logging.getLogger("lingshu.edge.proactive")
ESTOP_RETRY_SEC = 5

_esp32_s3_ip: str = os.getenv("ESP32_S3_IP", "").strip()
ESP32_S3_WAKE_UDP_PORT = 9002
ESP32_LAN_DISCOVERY_PORT = 9003


class _LanDiscoveryProtocol(asyncio.DatagramProtocol):
    """响应 ESP32-S3 / ESP32-C3 的局域网 UDP 9003 广播发现，彻底解决热点重开换 IP 失联问题。"""

    def __init__(self) -> None:
        self._transport: asyncio.DatagramTransport | None = None

    def connection_made(self, transport: asyncio.BaseTransport) -> None:
        self._transport = transport  # type: ignore[assignment]

    def datagram_received(self, data: bytes, addr: tuple[str, int]) -> None:
        msg = data.decode("utf-8", errors="ignore").strip()
        if not msg.startswith("WHO_IS_LINGSHU_HUB"):
            return
        parts = msg.split("|")
        role = parts[1].strip().lower() if len(parts) >= 2 else ""
        src_ip = addr[0]
        if role not in ("c3", "s3"):
            return
        if role == "s3":
            set_esp32_s3_ip(src_ip)
        reply = f"LINGSHU_HUB|{settings.edge_port}|8003|8001".encode("utf-8")
        if self._transport is not None:
            self._transport.sendto(reply, addr)
        logger.info("UDP 9003 局域网自动发现响应 [%s] %s:%d -> %s", role or "esp32", src_ip, addr[1], reply.decode())


async def start_lan_discovery_server() -> asyncio.DatagramTransport | None:
    try:
        loop = asyncio.get_running_loop()
        sock = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
        sock.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)
        sock.setsockopt(socket.SOL_SOCKET, socket.SO_BROADCAST, 1)
        sock.bind(("0.0.0.0", ESP32_LAN_DISCOVERY_PORT))
        transport, _ = await loop.create_datagram_endpoint(
            lambda: _LanDiscoveryProtocol(),
            sock=sock,
        )
        logger.info("UDP %d 局域网自动发现服务已就绪（热点切换免重烧）", ESP32_LAN_DISCOVERY_PORT)
        return transport
    except Exception as exc:
        logger.warning("启动 UDP %d 自动发现服务失败（不影响主服务）: %s", ESP32_LAN_DISCOVERY_PORT, exc)
        return None


def set_esp32_s3_ip(ip: str) -> None:
    global _esp32_s3_ip
    try:
        peer = IPv4Address(ip)
    except ValueError:
        return
    if not peer.is_loopback:
        _esp32_s3_ip = str(peer)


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
    emotion: str = "",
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

    halo_mode = state_store.alert_halo(halo_mode)
    state_store.halo_mode = halo_mode
    default_target = state_store.radar.voice_device_id or settings.default_device_id
    target = device_id or default_target
    payload = {"device_id": target, "event_type": event_type, "text": text, "halo_mode": halo_mode}
    if emotion:
        payload["emotion"] = emotion
    status = "unavailable"
    detail = "未确认语音服务接收"

    async def dispatch() -> None:
        nonlocal status, detail
        async with httpx.AsyncClient(timeout=3.0, trust_env=False) as client:
            headers = bearer_headers(settings.service_token)
            for attempt in range(7):
                response = await client.post(settings.xiaozhi_proactive_url, json=payload, headers=headers)
                try:
                    body = response.json()
                except ValueError:
                    body = {}
                reported = body.get("delivery_status") if isinstance(body, dict) else None
                detail = f"HTTP {response.status_code}"
                if (response.status_code, reported) in ((202, "queued"), (200, "text_only")):
                    status = reported
                    break
                if response.status_code != 503 or reported not in ("offline", "tts_unavailable", "busy"):
                    status = "failed"
                    break

                status = reported
                if attempt == 0 and reported == "offline" and target == default_target:
                    if not _esp32_s3_ip:
                        try:
                            dev_url = settings.xiaozhi_proactive_url.replace("/api/lingshu/speak", "/api/lingshu/devices")
                            dr = await client.get(dev_url, headers=headers)
                            if dr.status_code == 200:
                                for d in (dr.json().get("devices") or []):
                                    if d.get("client_ip"):
                                        set_esp32_s3_ip(str(d["client_ip"]))
                                        break
                        except Exception:
                            pass
                    wake_emo = emotion or ("sos" if halo_mode == "red_flash" else "greeting")
                    send_udp_wake_to_s3(halo_mode, wake_emo, text)
                if attempt == 6:
                    break
                if attempt == 5 and reported == "tts_unavailable":
                    payload["allow_text_only"] = True
                await asyncio.sleep(0.6)

    try:
        await asyncio.wait_for(dispatch(), timeout=8.0)
    except (asyncio.TimeoutError, httpx.HTTPError) as exc:
        status = "unconfirmed"
        detail = f"语音服务请求中断或超时：{type(exc).__name__}"
    delivered = status == "queued"

    event_bus.publish(
        "proactive_alert",
        {
            "event_type": event_type,
            "text": text,
            "halo_mode": halo_mode,
            "delivered": delivered,
            "delivery_status": status,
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
        delivery_status=status,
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
            accepted = 200 <= resp.status_code < 300
            try:
                body = resp.json()
            except ValueError:
                body = None
            confirmed = accepted and isinstance(body, dict) and body.get("stopped") is True
            return {
                "triggered": accepted,
                "confirmed": confirmed,
                "status_code": resp.status_code,
                "reason": reason,
            }
    except Exception as exc:
        logger.warning("联动机械臂急停接口失败: %s", exc)
        return {"triggered": False, "confirmed": False, "status_code": 0, "reason": reason}


async def request_safety_stop(reason: str, *, manual: bool = False) -> dict[str, Any]:
    state_store.home_devices["heating_belt"]["on"] = False
    if manual:
        state_store.manual_estop_latched = True
        state_store.manual_estop_pending_reason = reason
        state_store.last_manual_estop_at = None
    state_store.halo_mode = "red_flash"
    if state_store.estop_in_progress:
        return {"triggered": False, "confirmed": False, "pending": True, "reason": reason}

    state_store.estop_in_progress = True
    if state_store.manual_estop_pending_reason is not None:
        state_store.last_manual_estop_at = time.monotonic()
    state_store.estop_result = {"triggered": False, "confirmed": False, "pending": True, "reason": reason}
    event_bus.publish("rasc_upd", {})
    try:
        state_store.estop_result = await trigger_core_robot_estop(reason)
        if state_store.estop_result.get("confirmed") is True:
            state_store.manual_estop_pending_reason = None
        return state_store.estop_result
    except asyncio.CancelledError:
        state_store.estop_result = {"triggered": False, "confirmed": False, "interrupted": True, "reason": reason}
        raise
    finally:
        state_store.estop_in_progress = False
        event_bus.publish("rasc_upd", {})


async def retry_pending_manual_stop() -> None:
    reason = state_store.manual_estop_pending_reason
    last_attempt = state_store.last_manual_estop_at
    if reason is None or state_store.estop_in_progress or (
        last_attempt is not None and time.monotonic() - last_attempt < ESTOP_RETRY_SEC
    ):
        return
    result = await request_safety_stop(reason)
    if result.get("confirmed"):
        await push_proactive_speech(
            event_type="intrusion_estop", text=stop_confirmation_text(result),
            halo_mode="red_flash", bypass_cooldown=True,
        )


def stop_confirmation_text(result: dict[str, Any]) -> str:
    if result.get("confirmed"):
        return "理疗端已确认机械臂停止，热敷控制已锁止。"
    return "热敷控制已锁止。机械臂停止尚未确认，请使用设备上的急停按钮并检查现场。"


def apply_rasc_state(assessment: RascAssessment) -> bool:
    changed = state_store.rasc_code != assessment.code
    if changed or not assessment.requires_estop:
        state_store.last_auto_estop_at = None
        state_store.auto_estop_confirmed = False
    state_store.rasc_code = assessment.code
    state_store.rasc_halo_mode = assessment.recommended_halo
    if not assessment.allow_heating_belt:
        state_store.home_devices["heating_belt"]["on"] = False
    state_store.halo_mode = state_store.alert_halo(assessment.recommended_halo)
    return changed


async def handle_rasc_consequences(
    assessment: RascAssessment, *, applied_transition: bool | None = None,
) -> dict[str, Any]:
    """锁止动作先于网络 I/O，自动急停未确认时按间隔重试。"""
    changed = apply_rasc_state(assessment) if applied_transition is None else applied_transition
    result: dict[str, Any] = {"rasc": assessment.__dict__, "proactive": None, "estop": None}

    if assessment.level == "RED":
        now = time.monotonic()
        last_attempt = state_store.last_auto_estop_at
        if (
            assessment.requires_estop and not state_store.auto_estop_confirmed and not state_store.estop_in_progress
            and (last_attempt is None or now - last_attempt >= ESTOP_RETRY_SEC)
        ):
            state_store.last_auto_estop_at = now
            if changed or last_attempt is None:
                send_udp_wake_to_s3("red_flash", "shocked", assessment.summary)
            result["estop"] = await request_safety_stop(assessment.summary)
            if state_store.rasc_code == assessment.code and state_store.last_auto_estop_at == now:
                state_store.auto_estop_confirmed = result["estop"]["confirmed"]
            if changed or last_attempt is None or result["estop"]["confirmed"]:
                rec = await push_proactive_speech(
                    event_type="intrusion_estop" if assessment.code.startswith("WORKBENCH_") else "rasc_red",
                    text=f"{assessment.summary}。{stop_confirmation_text(result['estop'])}",
                    halo_mode="red_flash",
                    bypass_cooldown=True,
                )
                result["proactive"] = rec.__dict__
    elif changed and assessment.level == "YELLOW" and assessment.code != "VITALS_UNAVAILABLE":
        rec = await push_proactive_speech(
            event_type="sedentary" if assessment.code == "SEDENTARY_ALERT" else "rasc_yellow",
            text=f"贴心提醒：{assessment.summary}。",
            halo_mode="amber",
            bypass_cooldown=False,
        )
        result["proactive"] = rec.__dict__

    return result
