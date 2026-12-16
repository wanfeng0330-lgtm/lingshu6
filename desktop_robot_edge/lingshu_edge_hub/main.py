"""灵枢边缘感知、RASC 2.0 安全护栏、本地中医 RAG、离线声纹、自动记忆抽取与仿 xiaozhi.me 智控台（Port 8002）。

访问本机智控台：
  http://127.0.0.1:8002/
"""

from __future__ import annotations

import asyncio
from collections import deque
import logging
import os
import re
import socket
from ipaddress import IPv4Address, ip_address
from secrets import compare_digest
import time
from contextlib import asynccontextmanager
from datetime import datetime, timedelta
from pathlib import Path
from typing import Any, Literal
from urllib.parse import urlsplit

import httpx
from fastapi import FastAPI, File, Form, HTTPException, Query, Request, UploadFile
from fastapi.responses import HTMLResponse, JSONResponse, Response, StreamingResponse
from pydantic import BaseModel, Field

from .access import DEVICE_POST_PATHS, allows_edge_request, bearer_headers
from .config import settings as edge_settings
from .event_bus import event_bus
from .health_history_store import RING_TIMEZONE, health_history_store
from .memory_bridge import KIND_LABELS, TIER_LABELS, memory_bridge
from .memory_extractor import extract_and_store_memories
from .proactive_bridge import (
    apply_rasc_state,
    handle_rasc_consequences,
    push_proactive_speech,
    request_safety_stop,
    retry_pending_manual_stop,
    send_udp_wake_to_s3,
    set_esp32_s3_ip,
    start_lan_discovery_server,
    stop_confirmation_text,
)
from .proactive_engine import proactive_engine
from .qring_service import QRingMonitorService
from .rag_kb import knowledge_base
from .rasc_gate import HEATING_MAX_C, HEATING_MIN_C, RascAssessment, check_action_allowed, evaluate_rasc
from .ring_sos import RingSos, RingSosEvent
from .ring_touch_service import QRingTouchDaemon
from .state_store import EdgeStateStore, RadarSnapshot, state_store, utc_now_iso
from .utterance_store import utterance_store
from .voice_config_manager import (
    DDSD_MODE_IDS,
    VOICE_BY_ID,
    compose_system_prompt,
    get_console_settings,
    match_voice,
    save_console_settings,
)
from .voiceprint_engine import VOICEPRINT_API_KEY, voiceprint_engine

logging.basicConfig(
    level=logging.INFO,
    format="%(asctime)s %(levelname)s %(name)s: %(message)s",
)

STATIC_DIR = Path(__file__).resolve().parent / "static"
REPO_ROOT = Path(__file__).resolve().parents[2]
LOCAL_MUSIC_DIR = Path(os.getenv("LINGSHU_MUSIC_DIR") or (REPO_ROOT / "xiaozhi-esp32-server" / "music"))
LOCAL_MUSIC_EXTS = {".mp3", ".wav", ".flac", ".m4a", ".ogg", ".p3"}


def _detect_online_lx_source() -> tuple[bool, str]:
    """检测小智配置中是否挂载了本地 LX 自定义音源脚本（不向前端暴露敏感路径细节）。"""
    env_p = (os.getenv("LINGSHU_LX_SOURCE_PATH") or "").strip()
    if env_p and Path(env_p).is_file():
        return True, Path(env_p).name
    cfg_path = REPO_ROOT / "xiaozhi-esp32-server" / "data" / ".config.yaml"
    if cfg_path.is_file():
        try:
            text = cfg_path.read_text(encoding="utf-8", errors="ignore")
            m = re.search(r"^\s*lx_source_path\s*:\s*['\"]?([^'\"\r\n#]+)['\"]?", text, re.MULTILINE)
            if m:
                raw_p = m.group(1).strip()
                if raw_p and Path(raw_p).is_file():
                    return True, Path(raw_p).name
        except Exception:
            pass
    return False, ""


def _list_local_music() -> list[dict[str, Any]]:
    if not LOCAL_MUSIC_DIR.exists():
        return []
    out: list[dict[str, Any]] = []
    for f in sorted(LOCAL_MUSIC_DIR.iterdir(), key=lambda p: p.name):
        if f.is_file() and f.suffix.lower() in LOCAL_MUSIC_EXTS:
            out.append(
                {
                    "filename": f.name,
                    "title": f.stem,
                    "ext": f.suffix.lower(),
                    "size_mb": round(f.stat().st_size / (1024 * 1024), 2),
                }
            )
    return out


async def _on_qring_arrive_home() -> None:
    assessment = evaluate_rasc(state_store.qring, state_store.radar)
    if assessment.level == "RED" or state_store.manual_estop_latched or state_store.ring_sos_active:
        return
    hr, spo2 = state_store.qring.fresh_vitals()
    vital_tip = (
        f"刚同步到您的指环数据，心率 {hr}、血氧 {spo2}%。"
        if (hr is not None and spo2 is not None)
        else "正在同步您的指环数据。"
    )
    await push_proactive_speech(
        event_type="welcome_home",
        text=f"欢迎回家！外面累不累？{vital_tip}要不要喝口温水歇一会儿？",
        halo_mode="warm_white",
        bypass_cooldown=False,
    )


_esp32_c3_gateway_ip: str = os.getenv("ESP32_C3_GATEWAY_IP", "").strip()
_received_gestures: dict[str, float] = {}
_qring_archive_lock = asyncio.Lock()
_ddsd_events: deque[dict[str, Any]] = deque(maxlen=30)
_ddsd_ignored_total: int = 0
_background_tasks: set[asyncio.Task[Any]] = set()
_sos_notice: asyncio.Task[Any] | None = None


def _start_background(coro) -> asyncio.Task[Any]:
    task = asyncio.create_task(coro)
    _background_tasks.add(task)
    task.add_done_callback(_background_tasks.discard)
    return task


def _queue_rasc(assessment: RascAssessment) -> None:
    changed = apply_rasc_state(assessment)
    if changed or assessment.requires_estop:
        _start_background(handle_rasc_consequences(assessment, applied_transition=changed))


async def _safety_watchdog() -> None:
    while True:
        if state_store.manual_estop_pending_reason is not None:
            _start_background(retry_pending_manual_stop())
        assessment = evaluate_rasc(state_store.qring, state_store.radar)
        changed = assessment.code != state_store.rasc_code
        _queue_rasc(assessment)
        if changed:
            event_bus.publish("rasc_upd", {"rasc": assessment.__dict__})
        await asyncio.sleep(1)


async def _send_ring_sos_notification(event: RingSosEvent) -> str:
    if not edge_settings.sos_notify_url:
        return "LOCAL_ONLY"
    hr, spo2 = state_store.qring.fresh_vitals()
    headers = {"Idempotency-Key": event.id}
    if edge_settings.sos_notify_token:
        headers["Authorization"] = f"Bearer {edge_settings.sos_notify_token}"
    try:
        async with httpx.AsyncClient(timeout=5.0, trust_env=False) as client:
            response = await client.post(
                edge_settings.sos_notify_url, headers=headers,
                json={"event": "ring_sos", "id": event.id, "started_at": event.started_at, "note": event.note,
                      "heart_rate_bpm": hr, "spo2_pct": spo2},
            )
        return "DISPATCHED" if 200 <= response.status_code < 300 else "FAILED"
    except httpx.HTTPError:
        return "FAILED"


def _publish_ring_sos(snapshot: dict[str, Any]) -> None:
    global _sos_notice
    status = snapshot["status"]
    state_store.ring_sos_active = status in ("PENDING", "SENDING")
    state_store.halo_mode = state_store.alert_halo(state_store.rasc_halo_mode)
    event_bus.publish("ring_sos", snapshot)
    if _sos_notice is not None and not _sos_notice.done():
        _sos_notice.cancel()
    messages = {
        "PENDING": "收到指环求助。如果是误触，请在十秒内说取消，或在指环上下滑。",
        "CANCELLED": "已取消本次指环求助。",
        "LOCAL_ONLY": "指环求助已在本地记录，未向家属发送通知。",
        "DISPATCHED": "通知服务已接收本次指环求助。",
        "FAILED": "指环求助通知发送失败，请使用其他方式联系家属。",
    }
    if status in messages:
        halo = "red_flash" if status != "CANCELLED" else state_store.halo_mode
        if status == "PENDING":
            send_udp_wake_to_s3(halo, "shocked", "收到指环求助")
        _sos_notice = _start_background(push_proactive_speech(
            event_type=f"ring_sos_{status.lower()}", text=messages[status],
            halo_mode=halo, bypass_cooldown=True,
        ))


ring_sos = RingSos(_publish_ring_sos, _send_ring_sos_notification)
demo_ring_sos = RingSos(lambda snapshot: event_bus.publish("demo_sos", snapshot))
demo_state = EdgeStateStore()
demo_state.radar = RadarSnapshot()
demo_state.home_devices["heating_belt"]["online"] = True


async def _on_qring_vitals_updated(_res: dict[str, Any]) -> None:
    rasc = evaluate_rasc(state_store.qring, state_store.radar)
    _queue_rasc(rasc)
    event_bus.publish(
        "rasc_upd",
        {
            "rasc": rasc.__dict__,
            "qring": {
                "connected": state_store.qring.connected,
                "battery_pct": state_store.qring.battery_pct,
                "heart_rate_bpm": state_store.qring.heart_rate_bpm,
                "spo2_pct": state_store.qring.spo2_pct,
                "source": state_store.qring.source,
            },
        },
    )
    asyncio.create_task(_trigger_xiaozhi_hot_reload(refresh_context_only=True))


async def _on_ring_touch_gesture(gesture: str, count: int) -> None:
    if gesture == "TRIPLE_TAP_SOS":
        event_bus.publish("ring_touch", {"gesture": gesture, "count": count, "msg": "🚨 指环纯电容三击触发紧急呼救！"})
        await ring_touch_sos_trigger(
            RingSosTriggerIn(mode="capacitive_triple_tap", therapy_active=False, tap_count=3, note="后台指环纯电容三击报警")
        )
    elif gesture in ("SWIPE_UP", "SWIPE_DOWN"):
        if gesture == "SWIPE_DOWN" and ring_sos.cancel():
            return
        delta = 1 if gesture == "SWIPE_UP" else -1
        temp = min(HEATING_MAX_C, max(HEATING_MIN_C, state_store.home_devices["heating_belt"]["temp_c"] + delta))
        try:
            await control_home_device(HomeDeviceActionIn(device="heating_belt", action="set_temp", temp_c=temp))
            msg = f"指环调节热敷目标温度至 {temp}℃"
        except HTTPException as exc:
            msg = f"指环调温未执行：{exc.detail}"
        event_bus.publish("ring_touch", {"gesture": gesture, "count": 0, "msg": msg})
    elif gesture == "TAP":
        event_bus.publish("ring_touch", {"gesture": gesture, "count": count, "msg": f"💍 感应到指环触控点击 ({count}/3，5.5秒内连点3下报警)"})


qring_service = QRingMonitorService(
    on_arrive_home=_on_qring_arrive_home,
    on_vitals_updated=_on_qring_vitals_updated,
)
ring_touch_daemon = QRingTouchDaemon(on_gesture=_on_ring_touch_gesture)


def _set_c3_gateway_ip(ip: str) -> None:
    global _esp32_c3_gateway_ip
    try:
        peer = IPv4Address(ip)
    except ValueError:
        return
    if not peer.is_loopback:
        _esp32_c3_gateway_ip = str(peer)


@asynccontextmanager
async def lifespan(_app: FastAPI):
    udp_transport = await start_lan_discovery_server()
    qring_service.start()
    ring_touch_daemon.start(asyncio.get_running_loop())
    watchdog = asyncio.create_task(_safety_watchdog())
    proactive_scheduler = asyncio.create_task(proactive_engine.run_scheduler_loop())
    try:
        yield
    finally:
        ring_touch_daemon.stop()
        await qring_service.stop()
        await ring_sos.close()
        await demo_ring_sos.close()
        tasks = [watchdog, proactive_scheduler, *_background_tasks]
        for task in tasks:
            task.cancel()
        await asyncio.gather(*tasks, return_exceptions=True)
        if udp_transport is not None:
            udp_transport.close()


app = FastAPI(
    title="灵枢智护 V5.3 · 边缘感知、热更新智控台、离线声纹与实时记忆中枢",
    version="5.3.0",
    description="对标并超越 xiaozhi.me 的全私有化居家康养桌面机器人智控中枢。",
    lifespan=lifespan,
)

@app.middleware("http")
async def require_lan_access(request: Request, call_next):
    path = request.url.path
    # 理疗端接口已有独立的 Bearer 校验。
    if request.method == "POST" and path in ("/api/safety/workbench", "/api/safety/reset"):
        return await call_next(request)
    peer = request.client.host if request.client else ""
    # 默认未配置 LINGSHU_DEVICE_TOKEN 时，放行局域网私有 IP 的硬件传感器上报（保持手机热点 UDP 免重烧体验）
    if not edge_settings.device_token and request.method == "POST" and path in DEVICE_POST_PATHS:
        try:
            if ip_address(peer).is_private or ip_address(peer).is_loopback:
                return await call_next(request)
        except ValueError:
            pass
    # 评委演示遥控台（/demo 与 /api/demo/*）：未配置 LINGSHU_ADMIN_TOKEN 时允许同局域网手机/平板同源遥控
    if not edge_settings.admin_token and (
        (request.method == "GET" and path in ("/demo", "/favicon.ico", "/api/demo/readiness"))
        or (request.method == "POST" and path.startswith("/api/demo/"))
    ):
        try:
            peer_ip = ip_address(peer)
            host = request.headers.get("host", "")
            origin = request.headers.get("origin", "")
            fetch_site = request.headers.get("sec-fetch-site", "")
            same_origin = not origin or urlsplit(origin).netloc.lower() == host.lower()
            if (peer_ip.is_private or peer_ip.is_loopback) and same_origin and fetch_site not in ("cross-site", "same-site"):
                return await call_next(request)
        except ValueError:
            pass
    if not allows_edge_request(
        peer=peer, path=path, method=request.method,
        host=request.headers.get("host", ""), origin=request.headers.get("origin", ""),
        fetch_site=request.headers.get("sec-fetch-site", ""),
        authorization=request.headers.get("authorization", ""),
        admin_token=edge_settings.admin_token, device_token=edge_settings.device_token,
        service_token=edge_settings.service_token,
    ):
        return JSONResponse({"detail": "此接口需要本机访问或相应的局域网凭据"}, status_code=403)
    return await call_next(request)


def _xiaozhi_http_base() -> str:
    return edge_settings.xiaozhi_proactive_url.split("/api/lingshu/")[0].rstrip("/")


async def _trigger_xiaozhi_hot_reload(refresh_context_only: bool = False) -> dict[str, Any]:
    url = f"{_xiaozhi_http_base()}/api/lingshu/hot_reload"
    try:
        async with httpx.AsyncClient(timeout=4.0, trust_env=False) as client:
            r = await client.post(
                url, json={"refresh_context_only": refresh_context_only}, headers=bearer_headers(edge_settings.service_token),
            )
            if r.status_code == 200:
                return {"reloaded": True, **r.json()}
            return {"reloaded": False, "status": r.status_code, "detail": r.text[:200]}
    except Exception as exc:
        return {"reloaded": False, "detail": str(exc)}


# ==============================================================================
# Pydantic 请求模型
# ==============================================================================
class RadarEventIn(BaseModel):
    device_id: str = "lingshu-v5-livingroom-01"
    voice_device_id: str = Field(default="", max_length=80)
    presence: bool
    target_state: str = Field(default="STATIONARY")
    distance_cm: int = Field(ge=0, le=1200)
    sedentary_minutes: int = Field(default=0, ge=0)
    distance_valid: bool | None = None
    sensor_ok: bool = True


class WorkbenchIn(BaseModel):
    active: bool


class VitalsSimulateIn(BaseModel):
    heart_rate_bpm: int = Field(ge=30, le=220)
    spo2_pct: int = Field(ge=60, le=100)
    battery_pct: int = Field(default=86, ge=0, le=100)
    presence_state: str = "HOME"


class HomeDeviceActionIn(BaseModel):
    device: str
    action: str
    temp_c: int | None = Field(default=None, ge=HEATING_MIN_C, le=HEATING_MAX_C)


class HomeDeviceOnlineIn(BaseModel):
    device: str
    online: bool


class QRingIngestIn(BaseModel):
    source: str = Field(default="esp32_c3_gateway")
    presence_state: Literal["HOME", "AWAY", "UNKNOWN"] = "HOME"
    rssi: int | None = None
    heart_rate_bpm: int | None = Field(default=None, ge=30, le=220)
    spo2_pct: int | None = Field(default=None, ge=60, le=100)
    battery_pct: int | None = Field(default=None, ge=0, le=100)
    measurement_attempted: bool = False
    heart_rate_attempted: bool | None = None
    spo2_attempted: bool | None = None
    ble_connected: bool | None = None
    gateway_boot_id: int | None = Field(default=None, ge=0, le=0xFFFFFFFF)
    wifi_epoch: int | None = Field(default=None, ge=1, le=0xFFFFFFFF)
    heart_rate_epoch: int | None = Field(default=None, ge=1, le=0xFFFFFFFF)
    spo2_epoch: int | None = Field(default=None, ge=1, le=0xFFFFFFFF)


class OutdoorSosIn(BaseModel):
    latitude: float | None = None
    longitude: float | None = None
    address_hint: str = ""
    note: str = "老人在户外触发一键紧急呼救"
    heart_rate_bpm: int | None = None
    spo2_pct: int | None = None


class RingSosTriggerIn(BaseModel):
    mode: str = Field(default="gesture_0202")
    therapy_active: bool = False
    simulated: bool = False
    tap_count: int = 1
    note: str = ""


class KBDocIn(BaseModel):
    name: str
    content: str


class MemoryEdgeIn(BaseModel):
    content: str
    kind: str = "fact"
    tier: str = ""
    tags: str = ""
    source: str = "console_manual"


class MemoryResolveIn(BaseModel):
    keyword: str = ""
    mem_id: int | None = None
    short_term_only: bool = False


class PromptProfileIn(BaseModel):
    assistant_name: str | None = None
    persona_tags: list[str] | None = None
    interaction_style: str | None = None
    language_style: str | None = None
    character_intro: str | None = None
    safety_rules: str | None = None


class VoiceSettingsIn(BaseModel):
    voice_query: str | None = None
    ddsd_mode: str | None = None


class ConsoleSettingsIn(BaseModel):
    voice_id: str | None = None
    voice_query: str | None = None
    llm_module: str | None = None
    prompt_profile: PromptProfileIn | None = None
    prompt: str | None = None
    voiceprint_threshold: float | None = None
    ddsd_mode: str | None = None
    skip_push: bool = False


class DDSDEventIn(BaseModel):
    text: str
    decision: str = "IGNORE"
    reason: str = ""
    layer: str = "L2"
    mode: str = "standard"
    speaker_name: str = ""
    rms: int = 0
    latency_ms: int = 0


class SpeakTestIn(BaseModel):
    text: str
    halo_mode: str = "warm_white"
    device_id: str | None = None


class VoicePreviewIn(BaseModel):
    voice_id: str = "Cherry"
    text: str = "哎呀，今天辛苦啦！我刚瞄了眼指环，你心跳稳稳当当的，快坐下歇会儿喝口温水吧！"


class RegisterFromUtteranceIn(BaseModel):
    utterance_id: str
    name: str
    description: str = ""
    speaker_id: str = ""


class ChatEventIn(BaseModel):
    role: str = "assistant"
    text: str
    speaker_name: str = ""
    device_id: str = ""
    trigger_memory: bool = False


# ==============================================================================
# 0. 仿 xiaozhi.me 私有智控台首页 & SSE 实时推送流
# ==============================================================================
@app.get("/favicon.ico", include_in_schema=False)
async def favicon_empty() -> Response:
    return Response(status_code=204)


@app.get("/", response_class=HTMLResponse, tags=["智控台"])
async def console_home() -> HTMLResponse:
    html_file = STATIC_DIR / "console.html"
    if not html_file.exists():
        return HTMLResponse("<h2>智控台前端文件尚未生成</h2>", status_code=503)
    return HTMLResponse(html_file.read_text(encoding="utf-8"))


@app.get("/api/events/stream", tags=["智控台"])
async def console_sse_stream() -> StreamingResponse:
    return StreamingResponse(
        event_bus.subscribe(),
        media_type="text/event-stream",
        headers={
            "Cache-Control": "no-cache",
            "Connection": "keep-alive",
            "X-Accel-Buffering": "no",
        },
    )


# ==============================================================================
# 1. 健康检查与状态总览
# ==============================================================================
@app.get("/api/health", tags=["运维"])
async def health() -> dict[str, Any]:
    rasc = evaluate_rasc(state_store.qring, state_store.radar)
    return {
        "status": "ok",
        "service": "lingshu-edge-hub",
        "version": "5.3.0",
        "rasc_level": rasc.level,
        "halo_mode": state_store.halo_mode,
        "kb_chunks": len(knowledge_base.chunks),
        "voiceprint_ready": voiceprint_engine.ready,
        "voiceprint_speakers": len(voiceprint_engine.speakers),
        "utterances_count": len(utterance_store.utterances),
        "qring_connected": state_store.qring.connected and (
            state_store.qring.source != "esp32_c3_gateway" or state_store.qring.gateway_online()
        ),
        "qring_battery_pct": state_store.qring.battery_pct,
        "qring_touch_active": ring_touch_daemon.active,
    }


@app.get("/api/vitals/latest", tags=["感知与安全"])
async def get_latest_snapshot() -> dict[str, Any]:
    rasc = evaluate_rasc(state_store.qring, state_store.radar)
    return {"rasc": rasc.__dict__, **state_store.snapshot()}


# ==============================================================================
# 2. 供小智后端拉取的 Context Providers 接口
# ==============================================================================
@app.get("/api/context", tags=["小智后端对接"])
async def xiaozhi_context_provider() -> dict[str, Any]:
    q = state_store.qring
    r = state_store.radar
    rasc = evaluate_rasc(q, r)
    hr, spo2 = q.fresh_vitals()
    cs = get_console_settings()
    presence_cn = {"HOME": "在家", "AWAY": "外出", "UNKNOWN": "待同步"}.get(q.presence_state, q.presence_state)
    rasc_cn = {"GREEN": "绿色安全正常", "YELLOW": "黄色轻度预警", "RED": "红色安全预警"}.get(rasc.level, rasc.level)

    online_caps: list[str] = ["本地中医养生知识库", "长期健康记忆档案", "18款声线与方言实时切换"]
    offline_caps: list[str] = ["越疆理疗机械臂(未连接)"]

    local_songs = _list_local_music()
    online_music_ok, online_src_name = _detect_online_lx_source()
    if online_music_ok:
        online_caps.append(
            f"在线音乐直连播放(已挂载 {online_src_name}，支持全网任意歌名/歌手/随机零落盘直连播放；本地保底曲库 {len(local_songs)} 首)"
        )
    elif local_songs:
        online_caps.append(f"本地音乐库(已在线，共 {len(local_songs)} 首，支持语音点歌/随机播放)")
    else:
        offline_caps.append("本地音乐库(曲库为空，暂无歌曲)")
    online_caps.append("实时天气查询、今日热点新闻播报、实时联网搜索与主动日程用药提醒")

    if q.connected:
        via_prefix = "已通过 ESP32-C3 微网关直连真机指环" if q.source == "esp32_c3_gateway" else "已直连真机指环"
        ring_conn_cn = f"{via_prefix} R08_1B01（电量 {q.battery_pct}%）" if q.battery_pct is not None else f"{via_prefix} R08_1B01"
        online_caps.insert(0, f"QRing真机指环({ring_conn_cn})")
        no_vital_hint = "指环已在线，等待下次30分钟巡检或点击测真机采集"
    else:
        ring_conn_cn = "未连接"
        offline_caps.append("QRing智能指环(当前未连接)")
        no_vital_hint = "暂未采集"

    if r.online:
        online_caps.append("24GHz毫米波存在雷达")
    else:
        offline_caps.append("24GHz毫米波雷达(未接硬件)")

    for key, dev in state_store.home_devices.items():
        if dev.get("online", False):
            online_caps.append(dev["name"])
        else:
            offline_caps.append(f"{dev['name']}(未接硬件)")

    ctx: dict[str, Any] = {
        "当前真实在线可用的功能": "、".join(online_caps),
        "当前未接硬件/不在线的功能(绝对不要主动推荐或询问用户要不要用)": "、".join(offline_caps),
        "指环连接状态": ring_conn_cn,
        "指环归家状态": presence_cn,
        "实时心率": f"{hr} 次/分" if hr is not None else no_vital_hint,
        "实时血氧": f"{spo2}%" if spo2 is not None else no_vital_hint,
        "安全状态": f"{rasc_cn}（{rasc.summary}）",
        "当前语音声线": cs["active_voice_info"]["name"],
        "智能防插嘴(旁白拒识)": {"off": "已关闭", "standard": "标准模式(已开启)", "strict": "严格模式(已开启)"}.get(
            cs.get("ddsd_mode", "standard"), "标准模式(已开启)"
        ),
        "长期健康记忆档案": memory_bridge.format_for_context(max_items=10),
    }
    if local_songs:
        ctx["本地音乐库现成歌曲"] = "、".join(f"《{s['title']}》" for s in local_songs[:20])

    # 注入今日日程/用药提醒，方便对话时随时问答与确认打卡
    active_rems = proactive_engine.list_reminders(only_enabled=True)
    if active_rems:
        ctx["今日日程与用药提醒"] = "；".join(
            f"{it['remind_time']} {it['title']}({'已确认' if it['acked_today'] else '待执行'})"
            for it in active_rems[:8]
        )

    # 仅当对应硬件真实在线时，才把它的详细状态注入上下文，彻底避免模型看到离线外设而误问用户！
    if r.online:
        ctx["客厅雷达人体存在"] = "有人" if r.presence else "无人"
        ctx["人与机身距离"] = f"{r.distance_cm} 厘米" if r.presence else "超出探测范围"
        ctx["连续静坐时长"] = f"{r.sedentary_minutes} 分钟"
    if state_store.home_devices["heating_belt"].get("online", False):
        hb = state_store.home_devices["heating_belt"]
        ctx["热敷腰带状态"] = f"开启({hb['temp_c']}℃)" if hb["on"] else "关闭"
    if state_store.home_devices["diffuser"].get("online", False):
        ctx["香薰机状态"] = "开启" if state_store.home_devices["diffuser"]["on"] else "关闭"
    if state_store.home_devices["pillbox"].get("online", False):
        ctx["今晚服药打卡"] = "已服药" if state_store.home_devices["pillbox"]["taken_evening"] else "尚未服药"

    return {"code": 0, "data": ctx}


# ==============================================================================
# 3. ESP32-S3 历史语音采集、实时对话流 & 对话自动抽记忆（对标 xiaozhi.me）
# ==============================================================================
@app.post("/api/utterances/ingest", tags=["语音与实时对话"])
async def ingest_esp32_utterance(
    text: str = Form(...),
    speaker_name: str = Form(default=""),
    device_id: str = Form(default="esp32-s3"),
    session_id: str = Form(default=""),
    file: UploadFile | None = File(default=None),
) -> dict[str, Any]:
    wav_bytes = await file.read() if file is not None else None
    rec = utterance_store.add_utterance(
        text=text,
        wav_bytes=wav_bytes,
        speaker_name=speaker_name,
        device_id=device_id,
        session_id=session_id,
    )
    proactive_engine.note_user_activity()
    event_bus.publish("utterance", rec)
    event_bus.publish(
        "chat",
        {
            "role": "user",
            "text": rec["text"],
            "speaker_name": rec["speaker_name"],
            "timestamp": rec["timestamp"],
            "utterance_id": rec["id"] if rec["has_audio"] else None,
            "audio_url": rec["audio_url"],
            "duration_sec": rec["duration_sec"],
        },
    )
    # 后台异步从自然对话中自动抽取长期记忆（不阻塞对话回复，抽到后 SSE 实时弹出到控制台！）
    asyncio.create_task(
        extract_and_store_memories(
            user_text=rec["text"],
            speaker_name=rec["speaker_name"],
            xiaozhi_http_base=_xiaozhi_http_base(),
        )
    )
    return {"ok": True, "utterance": rec}


@app.get("/api/utterances", tags=["语音与实时对话"])
async def list_recent_utterances(limit: int = Query(default=30, ge=1, le=50)) -> dict[str, Any]:
    items = utterance_store.list_utterances(limit=limit)
    return {"ok": True, "count": len(items), "utterances": items}


@app.get("/api/utterances/{utt_id}/audio", tags=["语音与实时对话"])
async def get_utterance_audio(utt_id: str) -> Response:
    wav_bytes = utterance_store.get_utterance_wav(utt_id)
    if wav_bytes is None:
        raise HTTPException(status_code=404, detail="录音不存在或已过期")
    return Response(content=wav_bytes, media_type="audio/wav")


@app.post("/api/chat/event", tags=["语音与实时对话"])
async def ingest_chat_event(evt: ChatEventIn) -> dict[str, Any]:
    msg = utterance_store.add_chat_message(
        role=evt.role,
        text=evt.text,
        speaker_name=evt.speaker_name,
    )
    if msg:
        event_bus.publish("chat", msg)
    if evt.role == "user":
        proactive_engine.note_user_activity()
    if evt.role == "user" and evt.trigger_memory and edge_settings.cloud_memory_enabled:
        asyncio.create_task(
            extract_and_store_memories(
                user_text=evt.text,
                speaker_name=evt.speaker_name,
                xiaozhi_http_base=_xiaozhi_http_base(),
            )
        )
    return {"ok": True, "message": msg}


@app.get("/api/chat/history", tags=["语音与实时对话"])
async def get_chat_history(limit: int = Query(default=50, ge=1, le=120)) -> dict[str, Any]:
    return {"ok": True, "messages": utterance_store.list_chat(limit=limit)}


@app.post("/api/chat/clear", tags=["语音与实时对话"])
async def clear_chat_history() -> dict[str, Any]:
    utterance_store.clear_chat()
    return {"ok": True}


@app.post("/api/ddsd/event", tags=["语音与实时对话"])
async def ingest_ddsd_event(evt: DDSDEventIn) -> dict[str, Any]:
    """记录并推送小灵静音过滤的旁白/电视/非指向性语音事件。"""
    global _ddsd_ignored_total
    _ddsd_ignored_total += 1
    rec = {
        "timestamp": utc_now_iso(),
        "text": evt.text.strip(),
        "decision": evt.decision,
        "reason": evt.reason,
        "layer": evt.layer,
        "mode": evt.mode,
        "speaker_name": evt.speaker_name or "未知说话人",
        "rms": int(evt.rms),
        "latency_ms": int(evt.latency_ms),
        "total_ignored": _ddsd_ignored_total,
    }
    _ddsd_events.appendleft(rec)
    event_bus.publish("ddsd_ignored", rec)
    return {"ok": True, "event": rec, "total_ignored": _ddsd_ignored_total}


@app.get("/api/ddsd/events", tags=["语音与实时对话"])
async def list_ddsd_events() -> dict[str, Any]:
    return {
        "ok": True,
        "mode": get_console_settings()["ddsd_mode"],
        "total_ignored": _ddsd_ignored_total,
        "events": list(_ddsd_events),
    }


# ==============================================================================
# 4. 本地中医调理知识库 RAG 接口
# ==============================================================================
@app.get("/api/kb/docs", tags=["中医知识库RAG"])
async def kb_list_docs() -> dict[str, Any]:
    return {
        "ok": True,
        "total_docs": len(knowledge_base.doc_stats),
        "total_chunks": len(knowledge_base.chunks),
        "docs": knowledge_base.list_docs(),
    }


@app.get("/api/kb/docs/{doc_name}", tags=["中医知识库RAG"])
async def kb_read_doc(doc_name: str) -> dict[str, Any]:
    content = knowledge_base.read_doc(doc_name)
    if content is None:
        raise HTTPException(status_code=404, detail="文档不存在")
    return {"ok": True, "name": doc_name, "content": content}


@app.post("/api/kb/docs", tags=["中医知识库RAG"])
async def kb_save_doc(doc: KBDocIn) -> dict[str, Any]:
    if not doc.name.strip() or not doc.content.strip():
        raise HTTPException(status_code=400, detail="文档名和内容不能为空")
    res = knowledge_base.save_doc(doc.name.strip(), doc.content)
    return {"ok": True, **res}


@app.post("/api/kb/upload", tags=["中医知识库RAG"])
async def kb_upload_doc(file: UploadFile = File(...)) -> dict[str, Any]:
    raw = await file.read()
    try:
        text = raw.decode("utf-8")
    except UnicodeDecodeError:
        text = raw.decode("gb18030", errors="ignore")
    if not text.strip():
        raise HTTPException(status_code=400, detail="上传文件内容为空")
    fname = file.filename or "uploaded_doc.md"
    res = knowledge_base.save_doc(fname, text)
    return {"ok": True, **res}


@app.delete("/api/kb/docs/{doc_name}", tags=["中医知识库RAG"])
async def kb_delete_doc(doc_name: str) -> dict[str, Any]:
    if not knowledge_base.delete_doc(doc_name):
        raise HTTPException(status_code=404, detail="文档不存在")
    return {"ok": True, "deleted": doc_name, "total_chunks": len(knowledge_base.chunks)}


@app.get("/api/kb/search", tags=["中医知识库RAG"])
async def kb_search(q: str = Query(..., min_length=1), top_k: int = Query(default=4, ge=1, le=10)) -> dict[str, Any]:
    hits = knowledge_base.search(q, top_k=top_k)
    return {"ok": True, "query": q, "count": len(hits), "hits": hits}


# ==============================================================================
# 4B. 本地音乐库管理（对接 D:\Lingshu\xiaozhi-esp32-server\music 与洛雪音乐下载目录）
# ==============================================================================
@app.get("/api/music/list", tags=["本地音乐库"])
async def music_list() -> dict[str, Any]:
    songs = _list_local_music()
    online_ok, online_name = _detect_online_lx_source()
    return {
        "ok": True,
        "online_source_enabled": online_ok,
        "online_source_name": online_name,
        "music_dir": str(LOCAL_MUSIC_DIR),
        "count": len(songs),
        "songs": songs,
    }


@app.post("/api/music/upload", tags=["本地音乐库"])
async def music_upload(file: UploadFile = File(...)) -> dict[str, Any]:
    raw_name = Path(file.filename or "track.mp3").name
    ext = Path(raw_name).suffix.lower()
    if ext not in LOCAL_MUSIC_EXTS:
        raise HTTPException(status_code=400, detail=f"仅支持 {', '.join(sorted(LOCAL_MUSIC_EXTS))} 格式音频")
    LOCAL_MUSIC_DIR.mkdir(parents=True, exist_ok=True)
    target = LOCAL_MUSIC_DIR / raw_name
    content = await file.read()
    if not content:
        raise HTTPException(status_code=400, detail="上传音频文件为空")
    target.write_bytes(content)
    asyncio.create_task(_trigger_xiaozhi_hot_reload(refresh_context_only=True))
    return {"ok": True, "filename": raw_name, "size_mb": round(len(content) / (1024 * 1024), 2)}


@app.get("/api/music/file/{filename}", tags=["本地音乐库"])
async def music_get_file(filename: str) -> Response:
    safe_name = Path(filename).name
    target = LOCAL_MUSIC_DIR / safe_name
    if not target.exists() or not target.is_file():
        raise HTTPException(status_code=404, detail="歌曲不存在")
    media_map = {".mp3": "audio/mpeg", ".wav": "audio/wav", ".flac": "audio/flac", ".m4a": "audio/mp4", ".ogg": "audio/ogg"}
    return Response(content=target.read_bytes(), media_type=media_map.get(target.suffix.lower(), "application/octet-stream"))


@app.delete("/api/music/{filename}", tags=["本地音乐库"])
async def music_delete(filename: str) -> dict[str, Any]:
    safe_name = Path(filename).name
    target = LOCAL_MUSIC_DIR / safe_name
    if not target.exists() or not target.is_file():
        raise HTTPException(status_code=404, detail="歌曲不存在")
    target.unlink()
    asyncio.create_task(_trigger_xiaozhi_hot_reload(refresh_context_only=True))
    return {"ok": True, "deleted": safe_name}


# ==============================================================================
# 5. 统一长期记忆接口（新增/语音写入/对话自动抽取全部 SSE 实时推送 + 热刷新小智上下文！）
# ==============================================================================
@app.get("/api/memory/all", tags=["长期记忆"])
async def memory_get_all() -> dict[str, Any]:
    edges = memory_bridge.list_edge_memories()
    return {
        "ok": True,
        "kind_labels": KIND_LABELS,
        "tier_labels": TIER_LABELS,
        "short_term_count": sum(1 for m in edges if m.get("tier") == "short_term"),
        "long_term_count": sum(1 for m in edges if m.get("tier") == "long_term"),
        "edge_memories": edges,
        "main_db_memories": memory_bridge.list_main_db_memories(limit=25),
        "xiaozhi_session_memory": memory_bridge.get_xiaozhi_session_memory(),
        "context_preview": memory_bridge.format_for_context(max_items=10),
    }


@app.post("/api/memory/edge", tags=["长期记忆"])
async def memory_add_edge(req: MemoryEdgeIn) -> dict[str, Any]:
    try:
        rec = memory_bridge.upsert_edge_memory(
            content=req.content,
            kind=req.kind,
            tags=req.tags,
            source=req.source,
            tier=req.tier,
        )
        event_bus.publish("memory_added", rec)
        asyncio.create_task(_trigger_xiaozhi_hot_reload(refresh_context_only=True))
        return {"ok": True, "item": rec}
    except ValueError as exc:
        raise HTTPException(status_code=400, detail=str(exc))


@app.post("/api/memory/edge/resolve", tags=["长期记忆"])
async def memory_resolve_edge(req: MemoryResolveIn) -> dict[str, Any]:
    mem_ids = [req.mem_id] if req.mem_id is not None else None
    deleted = memory_bridge.resolve_memories(
        mem_ids=mem_ids,
        keyword=req.keyword,
        short_term_only=req.short_term_only,
        fallback_recent_asked=True,
    )
    for rec in deleted:
        event_bus.publish(
            "memory_deleted",
            {"id": rec["id"], "content": rec["content"], "reason": "resolved"},
        )
    if deleted:
        asyncio.create_task(_trigger_xiaozhi_hot_reload(refresh_context_only=True))
    return {"ok": True, "deleted": deleted, "count": len(deleted)}


@app.delete("/api/memory/edge/{mem_id}", tags=["长期记忆"])
async def memory_delete_edge(mem_id: int) -> dict[str, Any]:
    if not memory_bridge.delete_edge_memory(mem_id):
        raise HTTPException(status_code=404, detail="记忆条目不存在")
    event_bus.publish("memory_deleted", {"id": mem_id})
    asyncio.create_task(_trigger_xiaozhi_hot_reload(refresh_context_only=True))
    return {"ok": True, "deleted_id": mem_id}


@app.post("/api/memory/xiaozhi/clear", tags=["长期记忆"])
async def memory_clear_xiaozhi() -> dict[str, Any]:
    cleared = memory_bridge.clear_xiaozhi_session_memory()
    return {"ok": True, "cleared": cleared}


# ==============================================================================
# 6. 本地离线 3D-Speaker 声纹识别接口（含 xiaozhi.me 同款「历史语音 1 键录声纹」！）
# ==============================================================================
@app.get("/voiceprint/health", tags=["离线声纹识别"])
async def voiceprint_health(key: str = "") -> dict[str, Any]:
    if key and key != VOICEPRINT_API_KEY:
        raise HTTPException(status_code=403, detail="invalid voiceprint key")
    return {
        "status": "healthy" if voiceprint_engine.ready else "degraded",
        "ready": voiceprint_engine.ready,
        "model": "3dspeaker_campplus_zh.onnx",
        "speakers_count": len(voiceprint_engine.speakers),
    }


@app.post("/voiceprint/identify", tags=["离线声纹识别"])
async def voiceprint_identify(
    file: UploadFile = File(...),
    speaker_ids: str = Form(default=""),
) -> dict[str, Any]:
    wav_bytes = await file.read()
    cand_list = [s.strip() for s in speaker_ids.split(",") if s.strip()] if speaker_ids else None
    try:
        return voiceprint_engine.identify(wav_bytes, candidate_ids=cand_list)
    except Exception as exc:
        return {"speaker_id": "", "speaker_name": "", "score": 0.0, "error": str(exc)}


@app.get("/api/voiceprint/speakers", tags=["离线声纹识别"])
async def voiceprint_list_speakers() -> dict[str, Any]:
    return {
        "ok": True,
        "ready": voiceprint_engine.ready,
        "speakers": voiceprint_engine.list_speakers(),
    }


@app.post("/api/voiceprint/register", tags=["离线声纹识别"])
async def voiceprint_register_speaker(
    name: str = Form(...),
    description: str = Form(default=""),
    speaker_id: str = Form(default=""),
    file: UploadFile = File(...),
) -> dict[str, Any]:
    wav_bytes = await file.read()
    try:
        info = voiceprint_engine.register_speaker(
            name=name, wav_bytes=wav_bytes, description=description, speaker_id=speaker_id or None
        )
        save_console_settings(voiceprint_speakers=voiceprint_engine.format_xiaozhi_speakers())
        hot = await _trigger_xiaozhi_hot_reload(refresh_context_only=False)
        event_bus.publish("voiceprint_upd", {"action": "registered", "speaker": info})
        return {"ok": True, "speaker": info, "total_speakers": len(voiceprint_engine.speakers), "hot_reload": hot}
    except Exception as exc:
        raise HTTPException(status_code=400, detail=str(exc))


@app.post("/api/voiceprint/register_from_utterance", tags=["离线声纹识别"])
async def voiceprint_register_from_utterance(req: RegisterFromUtteranceIn) -> dict[str, Any]:
    """xiaozhi.me 核心同款：直接从用户刚才对 ESP32-S3 说的某条历史语音中一键提取并注册声纹！"""
    wav_bytes = utterance_store.get_utterance_wav(req.utterance_id)
    if wav_bytes is None:
        raise HTTPException(status_code=404, detail="未找到该条历史语音录音文件")
    try:
        info = voiceprint_engine.register_speaker(
            name=req.name,
            wav_bytes=wav_bytes,
            description=req.description,
            speaker_id=req.speaker_id or None,
        )
        # 同步更新该条历史语音标签
        utt = utterance_store.get_utterance(req.utterance_id)
        if utt:
            utt["speaker_name"] = info["name"]
            utterance_store._save_utterances()
        save_console_settings(voiceprint_speakers=voiceprint_engine.format_xiaozhi_speakers())
        hot = await _trigger_xiaozhi_hot_reload(refresh_context_only=False)
        event_bus.publish("voiceprint_upd", {"action": "registered_from_utterance", "speaker": info})
        return {"ok": True, "speaker": info, "total_speakers": len(voiceprint_engine.speakers), "hot_reload": hot}
    except Exception as exc:
        raise HTTPException(status_code=400, detail=str(exc))


@app.delete("/api/voiceprint/speakers/{speaker_id}", tags=["离线声纹识别"])
async def voiceprint_delete_speaker(speaker_id: str) -> dict[str, Any]:
    if not voiceprint_engine.delete_speaker(speaker_id):
        raise HTTPException(status_code=404, detail="说话人不存在")
    save_console_settings(voiceprint_speakers=voiceprint_engine.format_xiaozhi_speakers())
    hot = await _trigger_xiaozhi_hot_reload(refresh_context_only=False)
    event_bus.publish("voiceprint_upd", {"action": "deleted", "speaker_id": speaker_id})
    return {"ok": True, "deleted": speaker_id, "hot_reload": hot}


# ==============================================================================
# 7. 结构化提示词、多声线 & 全量零重启热更新智控台接口
# ==============================================================================
@app.post("/api/console/preview_prompt", tags=["智控台"])
async def console_preview_prompt(profile: PromptProfileIn) -> dict[str, Any]:
    return {"ok": True, "prompt": compose_system_prompt(profile.model_dump(exclude_none=True))}


@app.get("/api/console/settings", tags=["智控台"])
async def console_get_settings() -> dict[str, Any]:
    cs = get_console_settings()
    online_devices: list[dict[str, Any]] = []
    try:
        async with httpx.AsyncClient(timeout=2.0, trust_env=False) as client:
            r = await client.get(
                f"{_xiaozhi_http_base()}/api/lingshu/devices", headers=bearer_headers(edge_settings.service_token),
            )
            if r.status_code == 200:
                online_devices = r.json().get("devices", [])
    except Exception:
        pass
    rasc = evaluate_rasc(state_store.qring, state_store.radar)
    return {
        "ok": True,
        "settings": cs,
        "online_devices": online_devices,
        "rasc": rasc.__dict__,
        "snapshot": state_store.snapshot(),
        "ring_sos": ring_sos.snapshot(),
        "demo_sos": demo_ring_sos.snapshot(),
        "demo": _demo_snapshot(),
        "kb_summary": {"docs": len(knowledge_base.doc_stats), "chunks": len(knowledge_base.chunks)},
        "voiceprint_summary": {"ready": voiceprint_engine.ready, "count": len(voiceprint_engine.speakers)},
        "utterances_count": len(utterance_store.utterances),
        "qring_runtime": {
            "enabled": edge_settings.qring_enabled,
            "mac": edge_settings.qring_mac,
            "measuring": qring_service.measuring,
            "touch_daemon_active": ring_touch_daemon.active,
        },
    }


@app.post("/api/console/settings", tags=["智控台"])
async def console_update_settings(req: ConsoleSettingsIn) -> dict[str, Any]:
    resolved_voice_id = req.voice_id
    if not resolved_voice_id and req.voice_query:
        matched = match_voice(req.voice_query)
        if not matched:
            raise HTTPException(status_code=404, detail=f"未匹配到声线：{req.voice_query}")
        resolved_voice_id = matched["id"]
    if resolved_voice_id and resolved_voice_id not in VOICE_BY_ID:
        raise HTTPException(status_code=400, detail=f"不支持的声线 ID：{resolved_voice_id}")
    if req.ddsd_mode is not None and req.ddsd_mode not in DDSD_MODE_IDS:
        raise HTTPException(status_code=400, detail=f"不支持的防插嘴模式：{req.ddsd_mode}")

    updated = save_console_settings(
        voice_id=resolved_voice_id,
        llm_module=req.llm_module,
        prompt_profile=req.prompt_profile.model_dump(exclude_none=True) if req.prompt_profile else None,
        raw_prompt=req.prompt,
        voiceprint_threshold=req.voiceprint_threshold,
        ddsd_mode=req.ddsd_mode,
    )
    hot_reload = None
    if not req.skip_push:
        hot_reload = await _trigger_xiaozhi_hot_reload(refresh_context_only=False)
    event_bus.publish(
        "settings_upd",
        {
            "active_voice": updated["active_voice_info"]["name"],
            "llm_module": updated["llm_module"],
            "ddsd_mode": updated["ddsd_mode"],
            "hot_reload": hot_reload,
        },
    )
    return {
        "ok": True,
        "settings": updated,
        "hot_reload": hot_reload,
        "restart_needed": False,
    }


@app.post("/api/console/speak_test", tags=["智控台"])
async def console_speak_test(req: SpeakTestIn) -> dict[str, Any]:
    if not req.text.strip():
        raise HTTPException(status_code=400, detail="播报文本不能为空")
    rec = await push_proactive_speech(
        event_type="console_test",
        text=req.text.strip(),
        halo_mode=req.halo_mode,
        device_id=req.device_id,
        bypass_cooldown=True,
    )
    return {"ok": True, "proactive": rec.__dict__}


@app.post("/api/voice/settings", tags=["小智联调"])
async def update_voice_tool_settings(req: VoiceSettingsIn) -> dict[str, Any]:
    return await console_update_settings(
        ConsoleSettingsIn(voice_query=req.voice_query, ddsd_mode=req.ddsd_mode, skip_push=True)
    )


@app.post("/api/console/voice_preview", tags=["智控台"])
async def console_voice_preview(req: VoicePreviewIn) -> Response:
    if req.voice_id not in VOICE_BY_ID:
        raise HTTPException(status_code=400, detail="未知音色 ID")
    voice_meta = VOICE_BY_ID[req.voice_id]

    # 若是 Qwen3-TTS-Flash 超拟人大模型音色，直接实时合成 24kHz WAV 返回试听
    if voice_meta.get("engine") == "qwen3":
        import base64
        import json
        import struct
        import yaml
        from .voice_config_manager import XIAOZHI_CONFIG

        try:
            cfg = yaml.safe_load(XIAOZHI_CONFIG.read_text(encoding="utf-8")) or {}
            q3 = (cfg.get("TTS") or {}).get("Qwen3TTSFlash") or {}
            qllm = (cfg.get("LLM") or {}).get("QwenFlash") or {}
            api_key = q3.get("api_key") or qllm.get("api_key") or ""
            base_url = (qllm.get("base_url") or "https://cn-beijing.maas.qianwenaiapi.com/compatible-mode/v1").rstrip("/")
            api_url = q3.get("api_url") or f"{base_url.split('/compatible-mode')[0]}/api/v1/services/aigc/multimodal-generation/generation"
            if api_key:
                pcm_parts: list[bytes] = []
                async with httpx.AsyncClient(timeout=18.0, trust_env=False) as client:
                    async with client.stream(
                        "POST",
                        api_url,
                        headers={
                            "Authorization": f"Bearer {api_key}",
                            "Content-Type": "application/json",
                            "X-DashScope-SSE": "enable",
                        },
                        json={
                            "model": q3.get("model") or "qwen3-tts-flash",
                            "input": {
                                "text": req.text.strip(),
                                "voice": req.voice_id,
                                "language_type": "Chinese",
                            },
                        },
                    ) as resp:
                        first_chunk = True
                        async for line in resp.aiter_lines():
                            if not line.startswith("data:"):
                                continue
                            raw_s = line[5:].strip()
                            if not raw_s:
                                continue
                            obj = json.loads(raw_s)
                            b64 = ((obj.get("output") or {}).get("audio") or {}).get("data") or ""
                            if not b64:
                                continue
                            chunk = base64.b64decode(b64)
                            if first_chunk:
                                first_chunk = False
                                if len(chunk) >= 44 and chunk[:4] == b"RIFF":
                                    chunk = chunk[44:]
                            if chunk:
                                pcm_parts.append(chunk)
                if pcm_parts:
                    pcm = b"".join(pcm_parts)
                    hdr = struct.pack(
                        "<4sI4s4sIHHIIHH4sI",
                        b"RIFF", 36 + len(pcm), b"WAVE", b"fmt ", 16, 1, 1, 24000, 48000, 2, 16, b"data", len(pcm),
                    )
                    return Response(content=hdr + pcm, media_type="audio/wav")
        except Exception as exc:
            logging.getLogger("lingshu.edge.tts_preview").warning("Qwen3 试听降级到 EdgeTTS: %s", exc)

    import edge_tts

    proxy = None
    if os.name == "nt":
        try:
            import winreg
            with winreg.OpenKey(
                winreg.HKEY_CURRENT_USER,
                r"Software\Microsoft\Windows\CurrentVersion\Internet Settings",
            ) as k:
                en, _ = winreg.QueryValueEx(k, "ProxyEnable")
                srv, _ = winreg.QueryValueEx(k, "ProxyServer")
                if en and srv:
                    s = str(srv).strip()
                    proxy = s if s.startswith(("http://", "https://")) else f"http://{s}"
        except Exception:
            pass

    edge_voice = req.voice_id if req.voice_id.startswith("zh-") else "zh-CN-XiaoxiaoNeural"

    async def _gen(px: str | None) -> bytes:
        comm = edge_tts.Communicate(req.text.strip(), voice=edge_voice, proxy=px)
        out = b""
        async for ch in comm.stream():
            if ch["type"] == "audio":
                out += ch["data"]
        return out

    try:
        audio = await _gen(proxy)
    except Exception:
        audio = await _gen(None)
    return Response(content=audio, media_type="audio/mpeg")


# ==============================================================================
# 8. 原有雷达 / QRing / SOS / 外设 / 模拟演示接口（完整保留 + SSE 推送）
# ==============================================================================
_last_radar_sse_sig: tuple[Any, ...] | None = None
_last_radar_sse_mono: float = 0.0
_last_radar_sse_dist: int = -1


@app.post("/api/radar/event", tags=["感知与安全"])
async def ingest_radar_event(evt: RadarEventIn, request: Request) -> dict[str, Any]:
    global _last_radar_sse_sig, _last_radar_sse_mono, _last_radar_sse_dist
    if request.client and request.client.host:
        set_esp32_s3_ip(request.client.host)
    was_present = state_store.radar.presence
    state_store.radar.device_id = evt.device_id
    state_store.radar.voice_device_id = evt.voice_device_id
    state_store.radar.online = True
    state_store.radar.presence = evt.presence
    state_store.radar.target_state = evt.target_state
    state_store.radar.distance_cm = evt.distance_cm
    state_store.radar.sedentary_minutes = evt.sedentary_minutes
    state_store.radar.distance_valid = evt.distance_cm > 0 and (
        evt.distance_valid is True or (evt.distance_valid is None and evt.distance_cm != 999)
    )
    state_store.radar.sensor_ok = evt.sensor_ok
    state_store.radar.received_at = time.monotonic()
    state_store.radar.updated_at = utc_now_iso()

    rasc = evaluate_rasc(state_store.qring, state_store.radar)
    _queue_rasc(rasc)

    welcome_rec = None
    if (not was_present) and evt.presence and state_store.qring.presence_state == "HOME" and rasc.level == "GREEN":
        _start_background(_on_qring_arrive_home())
        welcome_rec = True

    _start_background(
        proactive_engine.on_radar_presence_update(
            was_present=was_present,
            now_present=evt.presence,
            distance_cm=evt.distance_cm,
            sedentary_min=evt.sedentary_minutes,
        )
    )

    now_m = time.monotonic()
    cur_sig = (rasc.level, rasc.code, bool(evt.presence), int(evt.sedentary_minutes), bool(evt.sensor_ok))
    dist_jumped = _last_radar_sse_dist < 0 or abs(int(evt.distance_cm) - _last_radar_sse_dist) >= 15
    if cur_sig != _last_radar_sse_sig or dist_jumped or (now_m - _last_radar_sse_mono) >= 10.0:
        _last_radar_sse_sig = cur_sig
        _last_radar_sse_mono = now_m
        _last_radar_sse_dist = int(evt.distance_cm)
        event_bus.publish("rasc_upd", {"rasc": rasc.__dict__})
    return {
        "accepted": True,
        "should_wake_screen": evt.presence and evt.distance_cm <= edge_settings.radar_wake_cm,
        "recommended_halo": state_store.halo_mode,
        "estop_distance_cm": edge_settings.radar_estop_cm,
        "welcome_triggered": welcome_rec,
        "rasc": rasc.__dict__,
        "estop_pending": rasc.requires_estop and not state_store.auto_estop_confirmed,
        "estop": state_store.estop_result if rasc.requires_estop else None,
    }


class QRingGestureIn(BaseModel):
    gesture: Literal["TAP", "TRIPLE_TAP_SOS", "SWIPE_UP", "SWIPE_DOWN"]
    count: int = 0
    source: str = Field(default="esp32_c3_gateway")
    event_id: str | None = Field(default=None, min_length=1, max_length=64, pattern=r"^[A-Za-z0-9_-]+$")


@app.post("/api/qring/gesture", tags=["感知与安全"])
async def ingest_qring_gesture(payload: QRingGestureIn) -> dict[str, Any]:
    """接收 ESP32-C3 独立微网关上报的指环纯电容触控手势（彻底不经过电脑鼠标/蓝牙）。"""
    event_id = payload.event_id
    if event_id:
        now = time.monotonic()
        expired = [key for key, until in _received_gestures.items() if until <= now]
        for key in expired:
            del _received_gestures[key]
        if event_id in _received_gestures:
            if _received_gestures[event_id] == float("inf"):
                raise HTTPException(status_code=503, detail="手势正在处理，请重试")
            return {"accepted": True, "duplicate": True, "event_id": event_id}
        if len(_received_gestures) >= 4096:
            raise HTTPException(status_code=503, detail="手势接收窗口已满")
        _received_gestures[event_id] = float("inf")
    try:
        await _on_ring_touch_gesture(payload.gesture, payload.count)
    except BaseException:
        if event_id:
            _received_gestures.pop(event_id, None)
        raise
    if event_id:
        _received_gestures[event_id] = time.monotonic() + 600
    return {"accepted": True, "gesture": payload.gesture, "count": payload.count, "source": payload.source, "event_id": event_id}


async def _archive_qring_reading(payload: QRingIngestIn, sampled_at: datetime) -> None:
    try:
        async with _qring_archive_lock:
            await asyncio.to_thread(
                health_history_store.record_live_point,
                hr_bpm=payload.heart_rate_bpm, spo2_pct=payload.spo2_pct, source=payload.source,
                date_str=sampled_at.date().isoformat(), slot_idx=sampled_at.hour * 2 + sampled_at.minute // 30,
            )
    except Exception:
        logging.exception("无法归档指环读数")
        return
    event_bus.publish("health_history_upd", {"date": None})


def _accept_gateway_report(payload: QRingIngestIn) -> None:
    ring = state_store.qring
    boot, epoch = payload.gateway_boot_id, payload.wifi_epoch
    if (boot is None) != (epoch is None):
        raise HTTPException(status_code=422, detail="网关启动标识和 Wi-Fi 批次必须同时提供")
    if boot is None:
        # 兼容旧固件，但已启用批次校验的连接不能被无标识的迟到包覆盖。
        if ring.gateway_boot_id is not None:
            raise HTTPException(status_code=409, detail="缺少当前网关连接批次")
        if payload.heart_rate_epoch is not None or payload.spo2_epoch is not None:
            raise HTTPException(status_code=422, detail="采样批次缺少对应的网关批次")
    else:
        if boot in state_store.retired_gateway_boot_ids or (
            boot == ring.gateway_boot_id and ring.wifi_epoch is not None and epoch < ring.wifi_epoch
        ):
            raise HTTPException(status_code=409, detail="网关上报来自已结束的连接")
        # 非本轮读数不能进入实时状态、红警替换或历史归档。
        if payload.heart_rate_bpm is not None and payload.heart_rate_epoch != epoch:
            payload.heart_rate_bpm = None
            payload.heart_rate_attempted = True
        if payload.spo2_pct is not None and payload.spo2_epoch != epoch:
            payload.spo2_pct = None
            payload.spo2_attempted = True

    now = time.monotonic()
    changed = (boot, epoch) != (ring.gateway_boot_id, ring.wifi_epoch)
    if ring.source == payload.source and (changed or not ring.gateway_online(now=now)):
        ring.gateway_reconnected_at = now
        state_store.home_devices["heating_belt"]["on"] = False
    if ring.gateway_boot_id is not None and boot != ring.gateway_boot_id:
        state_store.retired_gateway_boot_ids.append(ring.gateway_boot_id)
    ring.gateway_boot_id = boot
    ring.wifi_epoch = epoch
    ring.gateway_seen_at = now
    ring.gateway_ble_connected = payload.ble_connected


@app.post("/api/qring/ingest", tags=["感知与安全"])
async def ingest_qring_data(payload: QRingIngestIn, request: Request) -> dict[str, Any]:
    if payload.source == "simulated":
        raise HTTPException(status_code=422, detail="模拟体征请使用演练接口")
    if payload.source == "esp32_c3_gateway":
        _accept_gateway_report(payload)
        if request.client and request.client.host:
            _set_c3_gateway_ip(request.client.host)
    prev_state = state_store.qring.presence_state
    source_changed = state_store.qring.source != payload.source
    state_store.qring.source = payload.source
    state_store.qring.presence_state = payload.presence_state
    state_store.qring.connected = payload.ble_connected if payload.ble_connected is not None else payload.presence_state == "HOME"
    if payload.rssi is not None:
        state_store.qring.rssi = payload.rssi
    if payload.presence_state == "HOME":
        reset_vitals = source_changed or prev_state != "HOME"
        hr_attempted = payload.heart_rate_attempted
        spo2_attempted = payload.spo2_attempted
        if hr_attempted is None:
            hr_attempted = payload.measurement_attempted
        if spo2_attempted is None:
            spo2_attempted = payload.measurement_attempted
        state_store.qring.update_vitals(
            payload.heart_rate_bpm, payload.spo2_pct,
            clear_missing=reset_vitals or hr_attempted,
            clear_missing_spo2=reset_vitals or spo2_attempted,
        )
    else:
        state_store.qring.update_vitals(None, None, clear_missing=True)
    if payload.battery_pct is not None:
        state_store.qring.battery_pct = payload.battery_pct
    state_store.qring.updated_at = utc_now_iso()
    rasc = evaluate_rasc(state_store.qring, state_store.radar)
    _queue_rasc(rasc)

    if payload.presence_state == "HOME" and (payload.heart_rate_bpm is not None or payload.spo2_pct is not None):
        _start_background(_archive_qring_reading(payload, datetime.now(RING_TIMEZONE)))

    if payload.presence_state != "HOME" or payload.source != "esp32_c3_gateway":
        state_store.qring_arrival_pending = False
    elif prev_state == "AWAY":
        state_store.qring_arrival_pending = True
    welcome_triggered = state_store.qring_arrival_pending and rasc.level == "GREEN"
    if welcome_triggered:
        state_store.qring_arrival_pending = False
        _start_background(_on_qring_arrive_home())

    event_bus.publish("rasc_upd", {"rasc": rasc.__dict__})
    return {
        "accepted": True,
        "prev_presence": prev_state,
        "curr_presence": payload.presence_state,
        "welcome_triggered": welcome_triggered,
        "rasc": rasc.__dict__,
        "estop_pending": rasc.requires_estop and not state_store.auto_estop_confirmed,
        "estop": state_store.estop_result if rasc.requires_estop else None,
    }


@app.post("/api/sos/outdoor", tags=["安全联动"])
async def outdoor_mobile_sos(sos: OutdoorSosIn) -> dict[str, Any]:
    state_store.qring.update_vitals(None, None, clear_missing=True)
    state_store.qring.source = "flutter_mobile_app"
    state_store.qring.presence_state = "AWAY"
    state_store.qring.connected = False
    state_store.qring.updated_at = utc_now_iso()
    _queue_rasc(evaluate_rasc(state_store.qring, state_store.radar))

    loc_txt = sos.address_hint or (
        f"经纬度 {sos.latitude:.5f}, {sos.longitude:.5f}"
        if (sos.latitude is not None and sos.longitude is not None)
        else "正在获取定位"
    )
    rec = await push_proactive_speech(
        event_type="outdoor_sos",
        text=f"紧急户外呼救！{sos.note}，位置：{loc_txt}，请家属立刻电话确认！",
        halo_mode="red_flash",
        bypass_cooldown=True,
    )
    return {"accepted": True, "location": loc_txt, "proactive": rec.__dict__}


@app.post("/api/qring/history_sync", tags=["感知与安全"])
async def ingest_qring_history_sync(payload: dict[str, Any], request: Request) -> dict[str, Any]:
    """接收 ESP32-C3 从指环 Flash 拉取的 24h 离线缓存（心率/血氧/计步/睡眠/硬件30分钟自动开关）。"""
    try:
        summary = await asyncio.to_thread(health_history_store.ingest_cache_sync, payload)
    except ValueError as exc:
        raise HTTPException(status_code=422, detail=str(exc)) from exc
    if request.client and request.client.host:
        _set_c3_gateway_ip(request.client.host)
    event_bus.publish("health_history_upd", summary)
    event_bus.publish("rasc_upd", {"rasc": evaluate_rasc(state_store.qring, state_store.radar).__dict__})
    return {"accepted": True, **summary}


@app.get("/api/qring/history", tags=["感知与安全"])
async def get_qring_history(date: str | None = Query(default=None)) -> dict[str, Any]:
    """获取仿 QRing App 全天 48 个半小时时段的心率/血氧/计步/睡眠分期看板数据。"""
    data = health_history_store.get_day_dashboard(date_str=date)
    c3_live: dict[str, Any] = {"gateway_ip": _esp32_c3_gateway_ip}
    if _esp32_c3_gateway_ip:
        try:
            async with httpx.AsyncClient(timeout=2.5, trust_env=False) as client:
                r = await client.get(f"http://{_esp32_c3_gateway_ip}/status", headers=bearer_headers(edge_settings.device_token))
                if r.status_code == 200:
                    c3_live.update(r.json())
                c3_live["reachable"] = r.status_code == 200
        except Exception:
            c3_live["reachable"] = False
    data["c3_gateway"] = c3_live
    return data


@app.post("/api/qring/sync_cache", tags=["感知与安全"])
async def trigger_qring_cache_sync() -> dict[str, Any]:
    """通知 ESP32-C3 立即从指环 Flash 拉取最新离线缓存（心率/血氧/计步/睡眠）。"""
    if not _esp32_c3_gateway_ip:
        return {"ok": False, "error": "尚未检测到 ESP32-C3 微网关 IP"}
    try:
        async with httpx.AsyncClient(timeout=5.0, trust_env=False) as client:
            r = await client.get(f"http://{_esp32_c3_gateway_ip}/sync_cache", headers=bearer_headers(edge_settings.device_token))
            return {"ok": r.status_code == 200, "gateway_ip": _esp32_c3_gateway_ip, **(r.json() if r.status_code == 200 else {})}
    except Exception as exc:
        return {"ok": False, "error": f"连接 ESP32-C3 ({_esp32_c3_gateway_ip}) 失败: {exc!r}"}


class BleModeIn(BaseModel):
    mode: str = Field(description="stay (居家常连守护) | burst (每30分短连共享) | release (临时让出60秒给手机App)")


@app.post("/api/qring/ble_mode", tags=["感知与安全"])
async def set_qring_ble_mode(req: BleModeIn) -> dict[str, Any]:
    """一键切换 ESP32-C3 与手机端指环蓝牙共存策略。"""
    if not _esp32_c3_gateway_ip:
        return {"ok": False, "error": "尚未检测到 ESP32-C3 微网关 IP"}
    m = req.mode.strip().lower()
    if m == "release":
        url = f"http://{_esp32_c3_gateway_ip}/release"
    elif m in ("stay", "burst"):
        url = f"http://{_esp32_c3_gateway_ip}/mode?mode={m}"
    else:
        raise HTTPException(status_code=400, detail="mode 仅支持 stay / burst / release")
    try:
        async with httpx.AsyncClient(timeout=5.0, trust_env=False) as client:
            r = await client.get(url, headers=bearer_headers(edge_settings.device_token))
            res = r.json() if r.status_code == 200 else {"ok": False, "status": r.status_code}
        if not res.get("ok"):
            return {"mode": m, "gateway_ip": _esp32_c3_gateway_ip, **res}
        if m in ("stay", "burst"):
            health_history_store.set_meta("c3_mode", m)
        event_bus.publish("health_history_upd", {"mode": m})
        return {"ok": True, "mode": m, "gateway_ip": _esp32_c3_gateway_ip, **res}
    except Exception as exc:
        return {"ok": False, "error": f"切换失败: {exc!r}"}


@app.post("/api/qring/measure_now", tags=["感知与安全"])
async def qring_measure_now(measure_spo2: bool = Query(default=True)) -> dict[str, Any]:
    """按需立即触发真机指环采样：优先交由 ESP32-C3 微网关执行，否则回退本机 WinRT。"""
    if not edge_settings.qring_enabled and _esp32_c3_gateway_ip:
        try:
            async with httpx.AsyncClient(timeout=5.0, trust_env=False) as client:
                r = await client.get(
                    f"http://{_esp32_c3_gateway_ip}/measure",
                    params={"measure_spo2": "true" if measure_spo2 else "false"},
                    headers=bearer_headers(edge_settings.device_token),
                )
                data = r.json() if r.status_code == 200 else {"ok": False, "status": r.status_code}
            return {
                "ok": bool(data.get("ok")),
                "result": {"source": "esp32_c3_gateway", "gateway_ip": _esp32_c3_gateway_ip, **data},
                "qring": state_store.snapshot()["qring"],
            }
        except Exception as exc:
            return {"ok": False, "result": {"error": f"通知 ESP32-C3 采样失败: {exc!r}"}, "qring": state_store.snapshot()["qring"]}
    res = await qring_service.poll_now(measure_hr=True, measure_spo2=measure_spo2, force_live=True)
    return {
        "ok": bool(res.get("ok")),
        "result": res,
        "qring": state_store.snapshot()["qring"],
    }


@app.post("/api/sos/ring_trigger", tags=["安全联动"])
async def ring_touch_sos_trigger(req: RingSosTriggerIn) -> dict[str, Any]:
    if req.simulated:
        if req.therapy_active or req.mode == "accel_triple_tap":
            return {"action": "SIMULATED_ESTOP", "countdown_sec": 0}
        started = demo_ring_sos.start(req.note, True)
        return {"action": "PENDING_10S_CONFIRM" if started else "DEDUP_SKIPPED", **demo_ring_sos.snapshot()}
    if req.therapy_active or req.mode == "accel_triple_tap" or (
        state_store.radar.cr5_workbench_active
    ):
        result = await manual_safety_estop(f"指环手势触发理疗急停 ({req.mode})")
        return {"action": "IMMEDIATE_ESTOP", "countdown_sec": 0, **result}
    started = ring_sos.start(req.note, False)
    return {"action": "PENDING_10S_CONFIRM" if started else "DEDUP_SKIPPED", **ring_sos.snapshot()}


@app.post("/api/sos/cancel", tags=["安全联动"])
async def cancel_pending_sos(reason: str = "老人语音或按键确认误触取消", sos_id: str | None = None) -> dict[str, Any]:
    session = demo_ring_sos if sos_id and sos_id == demo_ring_sos.snapshot().get("id") else ring_sos
    return {"cancelled": session.cancel(sos_id), "reason": reason, "sos": session.snapshot()}


@app.post("/api/sos/confirm", tags=["安全联动"])
async def confirm_pending_sos(sos_id: str | None = None) -> dict[str, Any]:
    session = demo_ring_sos if sos_id and sos_id == demo_ring_sos.snapshot().get("id") else ring_sos
    return {"confirmed": session.confirm(sos_id), "sos": session.snapshot()}


@app.get("/api/sos/ring_status", tags=["安全联动"])
async def get_ring_sos_status(simulated: bool = False) -> dict[str, Any]:
    return (demo_ring_sos if simulated else ring_sos).snapshot()


@app.post("/api/home/device_online", tags=["居家干预"])
async def set_home_device_online(req: HomeDeviceOnlineIn) -> dict[str, Any]:
    if req.device not in state_store.home_devices:
        raise HTTPException(status_code=404, detail=f"未知居家外设: {req.device}")
    state_store.home_devices[req.device]["online"] = req.online
    if not req.online and "on" in state_store.home_devices[req.device]:
        state_store.home_devices[req.device]["on"] = False
    event_bus.publish("rasc_upd", {"rasc": evaluate_rasc(state_store.qring, state_store.radar).__dict__})
    asyncio.create_task(_trigger_xiaozhi_hot_reload(refresh_context_only=True))
    return {"ok": True, "device": state_store.home_devices[req.device]}


@app.post("/api/home/device", tags=["居家干预"])
async def control_home_device(req: HomeDeviceActionIn) -> dict[str, Any]:
    if req.device not in state_store.home_devices:
        raise HTTPException(status_code=404, detail=f"未知居家外设: {req.device}")

    dev_obj = state_store.home_devices[req.device]
    is_belt = req.device == "heating_belt"
    if not dev_obj.get("online", False) and not (is_belt and req.action == "off"):
        raise HTTPException(status_code=503, detail=f"{dev_obj['name']} 当前未接入硬件（不在线），暂无法操作")

    rasc = evaluate_rasc(state_store.qring, state_store.radar)
    if not rasc.allow_heating_belt:
        state_store.home_devices["heating_belt"]["on"] = False
    if is_belt:
        _apply_belt_action(req, dev_obj, rasc, locked=state_store.manual_estop_latched or state_store.estop_in_progress)
    elif req.device == "diffuser" and req.action in ("on", "off"):
        state_store.home_devices["diffuser"]["on"] = req.action == "on"
    elif req.device == "pillbox" and req.action == "mark_taken":
        state_store.home_devices["pillbox"]["taken_evening"] = True
    else:
        raise HTTPException(status_code=422, detail="该外设不支持此操作")

    event_bus.publish("rasc_upd", {"rasc": rasc.__dict__})
    return {"ok": True, "device": dev_obj, "rasc_level": rasc.level}


def _apply_belt_action(req: HomeDeviceActionIn, belt: dict[str, Any], rasc: RascAssessment, *, locked: bool = False) -> None:
    if req.action == "off":
        belt["on"] = False
        return
    if req.action not in ("on", "set_temp"):
        raise HTTPException(status_code=422, detail="热敷腰带不支持此操作")
    if locked:
        raise HTTPException(status_code=409, detail="急停仍有效，热敷控制已锁止")
    allowed, msg = check_action_allowed(f"heating_belt_{req.action}", rasc)
    if not allowed:
        raise HTTPException(status_code=409, detail=msg)
    if req.action == "set_temp" and req.temp_c is None:
        raise HTTPException(status_code=422, detail="调温需要提供目标温度")
    if req.action == "on":
        belt["on"] = True
    if req.temp_c is not None:
        belt["temp_c"] = req.temp_c


def _require_core_control(request: Request) -> None:
    token = edge_settings.core_api_token
    expected = f"Bearer {token}".encode("utf-8")
    provided = request.headers.get("authorization", "").encode("utf-8")
    if not token or not compare_digest(provided, expected):
        raise HTTPException(status_code=403, detail="理疗端鉴权失败")


@app.post("/api/safety/workbench", tags=["安全联动"])
async def set_workbench_state(req: WorkbenchIn, request: Request) -> dict[str, Any]:
    _require_core_control(request)
    if req.active and state_store.qring.source == "simulated":
        state_store.qring.update_vitals(None, None, clear_missing=True)
    state_store.radar.cr5_workbench_active = req.active
    assessment = evaluate_rasc(state_store.qring, state_store.radar)
    _queue_rasc(assessment)
    event_bus.publish("rasc_upd", {"rasc": assessment.__dict__})
    return {"active": req.active, "rasc": assessment.__dict__}


@app.post("/api/safety/reset", tags=["安全联动"])
async def reset_safety_stop(request: Request) -> dict[str, Any]:
    _require_core_control(request)
    assessment = evaluate_rasc(state_store.qring, state_store.radar)
    if assessment.level == "RED" or state_store.estop_in_progress or state_store.manual_estop_pending_reason is not None:
        raise HTTPException(status_code=409, detail="危险状态或急停尚在处理，不能解除锁止")
    state_store.manual_estop_latched = False
    apply_rasc_state(assessment)
    event_bus.publish("rasc_upd", {"rasc": assessment.__dict__})
    return {"reset": True, "rasc": assessment.__dict__}


@app.post("/api/safety/estop", tags=["安全联动"])
async def manual_safety_estop(reason: str = "桌面机器人/语音触发紧急急停") -> dict[str, Any]:
    send_udp_wake_to_s3("red_flash", "shocked", "收到急停请求")
    estop_res = await request_safety_stop(reason, manual=True)
    _start_background(push_proactive_speech(
        event_type="intrusion_estop",
        text=stop_confirmation_text(estop_res),
        halo_mode="red_flash",
        bypass_cooldown=True,
    ))
    return {"estop": estop_res, "heating_control": "locked"}


@app.post("/api/simulate/vitals", tags=["模拟联调"])
async def simulate_vitals(sim: VitalsSimulateIn) -> dict[str, Any]:
    if state_store.radar.cr5_workbench_active:
        raise HTTPException(status_code=409, detail="理疗工位启用期间不能注入模拟体征")
    qring = demo_state.qring
    qring.connected = sim.presence_state == "HOME"
    qring.presence_state = sim.presence_state
    qring.update_vitals(sim.heart_rate_bpm, sim.spo2_pct)
    qring.battery_pct = sim.battery_pct
    qring.source = "simulated"
    qring.updated_at = utc_now_iso()
    return _demo_snapshot()


def _demo_snapshot() -> dict[str, Any]:
    rasc = evaluate_rasc(demo_state.qring, demo_state.radar)
    belt = demo_state.home_devices["heating_belt"]
    if not rasc.allow_heating_belt:
        belt["on"] = False
    hr, spo2 = demo_state.qring.fresh_vitals()
    return {
        "rasc": rasc.__dict__, "simulated": True, "heating_belt": belt.copy(),
        "heart_rate_bpm": hr, "spo2_pct": spo2,
    }


@app.post("/api/simulate/heating", tags=["模拟联调"])
async def simulate_heating(req: HomeDeviceActionIn) -> dict[str, Any]:
    if req.device != "heating_belt":
        raise HTTPException(status_code=422, detail="此演练仅支持热敷腰带")
    assessment = evaluate_rasc(demo_state.qring, demo_state.radar)
    belt = demo_state.home_devices["heating_belt"]
    if not assessment.allow_heating_belt:
        belt["on"] = False
    _apply_belt_action(req, belt, assessment)
    return _demo_snapshot()


@app.post("/api/simulate/arrival", tags=["模拟联调"])
async def simulate_arrival(
    heart_rate_bpm: int = Query(default=74, ge=30, le=220),
    spo2_pct: int = Query(default=98, ge=60, le=100),
) -> dict[str, Any]:
    result = await simulate_vitals(VitalsSimulateIn(heart_rate_bpm=heart_rate_bpm, spo2_pct=spo2_pct, battery_pct=88))
    return {"event": "arrival_home_welcome", **result}


# ==============================================================================
# 9. 主动健康与生活关怀调度引擎（日程/用药闭环 + 晨间简报 + 久坐主动聊 + AI自主巡检）
# ==============================================================================
class ReminderCreateIn(BaseModel):
    title: str = Field(..., min_length=1, max_length=80)
    remind_time: str = Field(default="")
    content: str = Field(default="", max_length=200)
    category: str = Field(default="life")
    repeat_type: str = Field(default="daily")
    remind_date: str = Field(default="")
    priority: str = Field(default="medium")
    require_ack: bool | None = None
    delay_minutes: int | None = Field(default=None, ge=1, le=1440)
    created_by: str = Field(default="console")


class ReminderAckIn(BaseModel):
    reminder_id: int | None = None
    keyword: str = Field(default="")


class ReminderDeleteIn(BaseModel):
    reminder_id: int | None = None
    keyword: str = Field(default="")


class ProactivePrefsIn(BaseModel):
    enabled: bool | None = None
    morning_briefing_enabled: bool | None = None
    morning_window_start: str | None = None
    morning_window_end: str | None = None
    sedentary_chat_enabled: bool | None = None
    sedentary_threshold_min: int | None = Field(default=None, ge=5, le=240)
    ai_autonomous_scan_enabled: bool | None = None
    ai_scan_interval_min: int | None = Field(default=None, ge=5, le=240)
    quiet_start: str | None = None
    quiet_end: str | None = None
    global_cooldown_min: int | None = Field(default=None, ge=1, le=180)
    sedentary_cooldown_min: int | None = Field(default=None, ge=5, le=360)
    city: str | None = None


class ProactiveTriggerIn(BaseModel):
    kind: Literal["morning_briefing", "sedentary_companion", "ai_autonomous_scan", "check_reminders"] = "ai_autonomous_scan"
    force: bool = True


@app.get("/api/proactive/state", tags=["主动关怀引擎"])
async def get_proactive_engine_state() -> dict[str, Any]:
    return {
        "ok": True,
        "prefs": proactive_engine.get_prefs(),
        "reminders": proactive_engine.list_reminders(),
        "adherence": proactive_engine.get_adherence_summary(),
        "logs": proactive_engine.list_logs(limit=25),
    }


@app.post("/api/proactive/prefs", tags=["主动关怀引擎"])
async def update_proactive_engine_prefs(req: ProactivePrefsIn) -> dict[str, Any]:
    updates = {k: v for k, v in req.model_dump().items() if v is not None}
    prefs = proactive_engine.update_prefs(updates)
    return {"ok": True, "prefs": prefs}


@app.post("/api/proactive/trigger", tags=["主动关怀引擎"])
async def trigger_proactive_engine(req: ProactiveTriggerIn) -> dict[str, Any]:
    if req.kind == "morning_briefing":
        return await proactive_engine.trigger_morning_briefing(force=req.force)
    if req.kind == "sedentary_companion":
        return await proactive_engine.trigger_sedentary_companion(force=req.force)
    if req.kind == "check_reminders":
        res = await proactive_engine.evaluate_reminders()
        return {"ok": True, "fired_count": len(res), "results": res}
    return await proactive_engine.trigger_ai_autonomous_scan(force=req.force)


@app.get("/api/reminders", tags=["主动关怀引擎"])
async def list_care_reminders() -> dict[str, Any]:
    return {
        "ok": True,
        "reminders": proactive_engine.list_reminders(),
        "adherence": proactive_engine.get_adherence_summary(),
    }


@app.post("/api/reminders", tags=["主动关怀引擎"])
async def create_care_reminder(req: ReminderCreateIn) -> dict[str, Any]:
    try:
        rec = proactive_engine.create_reminder(
            title=req.title,
            remind_time=req.remind_time,
            content=req.content,
            category=req.category,
            repeat_type=req.repeat_type,
            remind_date=req.remind_date,
            priority=req.priority,
            require_ack=req.require_ack,
            delay_minutes=req.delay_minutes,
            created_by=req.created_by,
        )
        return {"ok": True, "reminder": rec, "adherence": proactive_engine.get_adherence_summary()}
    except ValueError as exc:
        raise HTTPException(status_code=400, detail=str(exc)) from exc


@app.post("/api/reminders/ack", tags=["主动关怀引擎"])
async def ack_care_reminder(req: ReminderAckIn) -> dict[str, Any]:
    rec = proactive_engine.acknowledge_reminder(reminder_id=req.reminder_id, keyword=req.keyword)
    if rec is None:
        return {"ok": False, "message": "当前没有待确认的提醒事项", "adherence": proactive_engine.get_adherence_summary()}
    return {"ok": True, "reminder": rec, "adherence": proactive_engine.get_adherence_summary()}


@app.post("/api/reminders/delete", tags=["主动关怀引擎"])
async def delete_care_reminder_post(req: ReminderDeleteIn) -> dict[str, Any]:
    if req.reminder_id is not None:
        ok = proactive_engine.delete_reminder(req.reminder_id)
        return {"ok": ok, "deleted_id": req.reminder_id}
    rec = proactive_engine.delete_reminder_by_keyword(req.keyword)
    return {"ok": rec is not None, "deleted": rec}


@app.delete("/api/reminders/{reminder_id}", tags=["主动关怀引擎"])
async def delete_care_reminder(reminder_id: int) -> dict[str, Any]:
    ok = proactive_engine.delete_reminder(reminder_id)
    if not ok:
        raise HTTPException(status_code=404, detail="提醒不存在")
    return {"ok": True, "deleted_id": reminder_id}


# ==============================================================================
# 8. 评委现场演示总控台 API（所有演示功能 100% 人工可控，支持电脑/手机无线遥控）
# ==============================================================================
class DemoEmotionIn(BaseModel):
    emotion: str = "happy"
    halo_mode: str = ""
    subtitle: str = ""


class DemoSpeakIn(BaseModel):
    text: str
    emotion: str = ""
    halo_mode: str = "warm_white"


class DemoMusicIn(BaseModel):
    action: Literal["play", "stop"] = "play"
    song_name: str = "青花瓷"


class DemoVoiceSampleIn(BaseModel):
    voice_query: str = "北京话"
    speak_sample: bool = True


class DemoSosIn(BaseModel):
    active: bool = True


class DemoDdsdIn(BaseModel):
    ddsd_mode: Literal["off", "standard", "strict"] = "standard"


class DemoQRingActionIn(BaseModel):
    action: Literal["measure_now", "history_sync", "simulate_yellow", "simulate_green"] = "measure_now"


class DemoMemoryResolveIn(BaseModel):
    keyword: str = "头疼"
    speak_confirm: bool = True


class DemoProactiveNowIn(BaseModel):
    kind: Literal["morning_briefing", "sedentary_companion", "ai_autonomous_scan"] = "morning_briefing"


def _detect_lan_ip() -> str:
    try:
        with socket.socket(socket.AF_INET, socket.SOCK_DGRAM) as sock:
            sock.connect(("8.8.8.8", 80))
            ip = sock.getsockname()[0]
            if ip and not ip.startswith("127."):
                return ip
    except Exception:
        pass
    return "127.0.0.1"


@app.get("/demo", response_class=HTMLResponse, tags=["评委演示总控"])
async def demo_remote_page() -> HTMLResponse:
    """手机/平板/电脑直达「🎯 评委演示遥控台」独立遥控页面。"""
    demo_file = STATIC_DIR / "demo.html"
    if demo_file.exists():
        return HTMLResponse(demo_file.read_text(encoding="utf-8"))
    index = STATIC_DIR / "console.html"
    if not index.exists():
        return HTMLResponse("<h3>Demo console missing</h3>", status_code=404)
    return HTMLResponse(index.read_text(encoding="utf-8"))


@app.get("/api/demo/readiness", tags=["评委演示总控"])
async def demo_readiness() -> dict[str, Any]:
    s3_devices: list[dict[str, Any]] = []
    try:
        dev_url = edge_settings.xiaozhi_proactive_url.replace("/api/lingshu/speak", "/api/lingshu/devices")
        async with httpx.AsyncClient(timeout=2.0, trust_env=False) as client:
            r = await client.get(dev_url, headers=bearer_headers(edge_settings.service_token))
            if r.status_code == 200:
                s3_devices = r.json().get("devices") or []
    except Exception:
        pass

    q = state_store.qring
    rad = state_store.radar
    cs = get_console_settings()
    rasc = evaluate_rasc(q, rad)
    demo_snap = _demo_snapshot()
    online_music_ok, online_src_name = _detect_online_lx_source()
    local_songs = _list_local_music()
    short_mems = memory_bridge.list_edge_memories(tier="short_term")
    long_mems = memory_bridge.list_edge_memories(tier="long_term")
    reminders = proactive_engine.list_reminders(only_enabled=True)
    hr, spo2 = q.fresh_vitals()
    lan_ip = _detect_lan_ip()

    return {
        "ok": True,
        "lan_ip": lan_ip,
        "lan_demo_url": f"http://{lan_ip}:8002/demo",
        "s3_ws_online": len(s3_devices) > 0,
        "s3_devices": s3_devices,
        "radar_online": rad.online,
        "radar_presence": rad.presence,
        "radar_dist_cm": rad.distance_cm,
        "c3_online": q.gateway_online(),
        "c3_ip": _esp32_c3_gateway_ip,
        "ring_connected": q.connected,
        "ring_battery": q.battery_pct,
        "ring_hr": hr if hr is not None else q.heart_rate_bpm,
        "ring_spo2": spo2 if spo2 is not None else q.spo2_pct,
        "rasc_level": rasc.level,
        "rasc_code": rasc.code,
        "rasc_summary": rasc.summary,
        "demo_rasc_level": demo_snap["rasc"]["level"],
        "demo_hr": demo_snap["heart_rate_bpm"],
        "demo_spo2": demo_snap["spo2_pct"],
        "online_music_enabled": online_music_ok,
        "online_music_name": online_src_name,
        "local_music_count": len(local_songs),
        "short_memories": short_mems,
        "long_memory_count": len(long_mems),
        "reminders": reminders,
        "ddsd_mode": cs.get("ddsd_mode", "standard"),
        "active_voice": cs["active_voice_info"]["name"],
        "active_voice_id": cs["active_voice_info"]["id"],
        "halo_mode": state_store.halo_mode,
        "sos_active": bool(state_store.ring_sos_active or state_store.manual_estop_latched),
    }


@app.post("/api/demo/prepare", tags=["评委演示总控"])
async def demo_prepare_stage() -> dict[str, Any]:
    """一键演练复位：解除遗留红警、复位演示体征、确保短期头疼随访记忆就绪、热同步小智上下文。"""
    ring_sos.cancel()
    demo_ring_sos.cancel()
    state_store.ring_sos_active = False
    state_store.manual_estop_latched = False
    state_store.halo_mode = "warm_white"
    event_bus.publish("ring_sos", {"active": False, "reason": "demo_prepare"})
    event_bus.publish("demo_sos", {"active": False, "reason": "demo_prepare"})
    if not state_store.radar.cr5_workbench_active:
        await simulate_vitals(VitalsSimulateIn(heart_rate_bpm=76, spo2_pct=98, battery_pct=88))

    # 确保有一条适合随访的短期不适记忆（若上次演练删掉了则自动补种并重置随访冷却）
    existing_short = [m for m in memory_bridge.list_edge_memories(tier="short_term") if "头疼" in m.get("content", "") or "头痛" in m.get("content", "")]
    aged_ts = (datetime.now(RING_TIMEZONE) - timedelta(hours=3)).isoformat(timespec="seconds")
    if existing_short:
        items = memory_bridge._load_edge_items()
        for it in items:
            if int(it.get("id", -1)) == int(existing_short[0]["id"]):
                it["last_followup_at"] = ""
                it["followup_count"] = 0
                it["updated_at"] = aged_ts
        memory_bridge._save_edge_items(items)
        seeded = memory_bridge.get_edge_memory(int(existing_short[0]["id"]))
    else:
        seeded = memory_bridge.upsert_edge_memory(
            content="今天头疼不太舒服",
            kind="symptom",
            tier="short_term",
            tags="演示随访,头痛",
            source="console_manual",
        )
        items = memory_bridge._load_edge_items()
        for it in items:
            if int(it.get("id", -1)) == int(seeded["id"]):
                it["updated_at"] = aged_ts
        memory_bridge._save_edge_items(items)
        event_bus.publish("memory_added", seeded)

    asyncio.create_task(_trigger_xiaozhi_hot_reload(refresh_context_only=True))
    return {"ok": True, "message": "演练环境已复位：红警已清零，演示体征已归绿，短期头疼随访记忆已就绪", "seeded_memory": seeded}


@app.post("/api/demo/ddsd", tags=["评委演示总控"])
async def demo_set_ddsd_mode(req: DemoDdsdIn) -> dict[str, Any]:
    saved = save_console_settings(ddsd_mode=req.ddsd_mode)
    hot = await _trigger_xiaozhi_hot_reload(refresh_context_only=False)
    event_bus.publish(
        "settings_upd",
        {
            "active_voice": saved["active_voice_info"]["name"],
            "llm_module": saved["llm_module"],
            "ddsd_mode": saved["ddsd_mode"],
            "hot_reload": hot,
        },
    )
    return {"ok": True, "ddsd_mode": saved["ddsd_mode"], "hot_reload": hot}


@app.post("/api/demo/qring_action", tags=["评委演示总控"])
async def demo_qring_action(req: DemoQRingActionIn) -> dict[str, Any]:
    if req.action == "measure_now":
        return await qring_measure_now(measure_spo2=True)
    if req.action == "history_sync":
        return await trigger_qring_cache_sync()
    if req.action == "simulate_yellow":
        snap = await simulate_vitals(VitalsSimulateIn(heart_rate_bpm=118, spo2_pct=95, battery_pct=86))
        await push_proactive_speech(
            event_type="demo_rasc_yellow",
            text="注意啦，模拟监测到心率偏高到 118 次每分，RASC 安全护栏已自动降级为黄灯预警，建议先深呼吸歇一歇，暂缓高强度热敷。",
            halo_mode="amber",
            bypass_cooldown=True,
            emotion="confused",
        )
        return {"ok": True, "action": req.action, "demo": snap}
    snap = await simulate_vitals(VitalsSimulateIn(heart_rate_bpm=76, spo2_pct=98, battery_pct=88))
    await push_proactive_speech(
        event_type="demo_rasc_green",
        text="太好了，模拟体征已恢复正常，心率 76、血氧 98%，RASC 安全护栏已切回绿灯安全通行状态！",
        halo_mode="warm_white",
        bypass_cooldown=True,
        emotion="happy",
    )
    return {"ok": True, "action": req.action, "demo": snap}


@app.post("/api/demo/memory_resolve", tags=["评委演示总控"])
async def demo_memory_resolve(req: DemoMemoryResolveIn) -> dict[str, Any]:
    kw = (req.keyword or "头疼").strip()
    deleted = memory_bridge.resolve_memories(
        keyword=kw,
        short_term_only=True,
        fallback_recent_asked=True,
    )
    for rec in deleted:
        event_bus.publish(
            "memory_deleted",
            {"id": rec["id"], "content": rec["content"], "reason": "demo_resolved"},
        )
    if deleted:
        asyncio.create_task(_trigger_xiaozhi_hot_reload(refresh_context_only=True))
    speak_status = None
    if req.speak_confirm:
        if deleted:
            titles = "、".join(d.get("content", "") for d in deleted[:2])
            line = f"太好啦！听说您已经舒服多了，我顺手把刚才那条短期记录「{titles}」自动删掉啦，长期健康档案都稳稳留着呢！"
            emo = "happy"
        else:
            line = "当前没有待销项的短期不适记录啦，说明您今天状态挺不错！"
            emo = "relaxed"
        rec = await push_proactive_speech(
            event_type="demo_memory_resolved",
            text=line,
            halo_mode="warm_white",
            bypass_cooldown=True,
            emotion=emo,
        )
        speak_status = rec.delivery_status
    return {"ok": True, "deleted": deleted, "count": len(deleted), "speak_status": speak_status}


@app.post("/api/demo/proactive_now", tags=["评委演示总控"])
async def demo_proactive_now(req: DemoProactiveNowIn) -> dict[str, Any]:
    if req.kind == "morning_briefing":
        return await proactive_engine.trigger_morning_briefing(force=True)
    if req.kind == "sedentary_companion":
        return await proactive_engine.trigger_sedentary_companion(force=True)
    return await proactive_engine.trigger_ai_autonomous_scan(force=True)


@app.post("/api/demo/medication_ack", tags=["评委演示总控"])
async def demo_medication_ack() -> dict[str, Any]:
    rec = proactive_engine.acknowledge_reminder(keyword="药")
    if rec is None:
        unacked = [r for r in proactive_engine.list_reminders(only_enabled=True) if r.get("category") == "medication" and not r.get("acked_today")]
        if unacked:
            rec = proactive_engine.acknowledge_reminder(reminder_id=int(unacked[0]["id"]))
    if rec is None:
        return {"ok": False, "message": "今天所有吃药提醒都已打卡完成啦", "adherence": proactive_engine.get_adherence_summary()}
    sp = await push_proactive_speech(
        event_type="demo_medication_acked",
        text=f"收到！今天的「{rec['title']}」已经帮您打卡完成啦，按时吃药真棒，记得多喝两口温水哦！",
        halo_mode="warm_white",
        bypass_cooldown=True,
        emotion="happy",
    )
    return {
        "ok": True,
        "reminder": rec,
        "adherence": proactive_engine.get_adherence_summary(),
        "delivery_status": sp.delivery_status,
    }


@app.post("/api/demo/emotion", tags=["评委演示总控"])
async def demo_set_emotion(req: DemoEmotionIn) -> dict[str, Any]:
    emo = (req.emotion or "happy").strip().lower()
    halo = (req.halo_mode or ("red_flash" if emo == "sos" else "warm_white")).strip()
    url = edge_settings.xiaozhi_proactive_url.replace("/api/lingshu/speak", "/api/lingshu/emotion")
    pushed = 0
    try:
        async with httpx.AsyncClient(timeout=3.0, trust_env=False) as client:
            r = await client.post(
                url,
                json={"emotion": emo, "halo_mode": halo, "subtitle": req.subtitle},
                headers=bearer_headers(edge_settings.service_token),
            )
            if r.status_code == 200:
                pushed = int(r.json().get("pushed_connections") or 0)
    except Exception:
        pass

    udp_sent = False
    if pushed == 0:
        # 若 ESP32-S3 当前处于待命态未连 WS，直接通过 UDP 9002 毫秒级唤醒并切表情！
        udp_sent = send_udp_wake_to_s3(halo, emo, req.subtitle or "")
    return {"ok": pushed > 0 or udp_sent, "emotion": emo, "pushed_ws": pushed, "woke_udp": udp_sent}


@app.post("/api/demo/speak", tags=["评委演示总控"])
async def demo_speak_now(req: DemoSpeakIn) -> dict[str, Any]:
    txt = (req.text or "").strip()
    if not txt:
        raise HTTPException(status_code=400, detail="播报内容不能为空")
    rec = await push_proactive_speech(
        event_type="demo_director",
        text=txt,
        halo_mode=req.halo_mode or "warm_white",
        bypass_cooldown=True,
        emotion=req.emotion or "",
    )
    return {
        "ok": rec.delivered_to_xiaozhi or rec.delivery_status == "text_only",
        "delivery_status": rec.delivery_status,
        "detail": rec.detail,
        "text": txt,
    }


@app.post("/api/demo/music", tags=["评委演示总控"])
async def demo_music_control(req: DemoMusicIn) -> dict[str, Any]:
    url = edge_settings.xiaozhi_proactive_url.replace("/api/lingshu/speak", "/api/lingshu/play_music")
    headers = bearer_headers(edge_settings.service_token)
    payload = {"action": req.action, "song_name": (req.song_name or "random").strip() or "random"}

    async with httpx.AsyncClient(timeout=14.0, trust_env=False) as client:
        for attempt in range(6):
            try:
                r = await client.post(url, json=payload, headers=headers)
            except Exception as exc:
                return {"ok": False, "error": f"连接语音服务失败: {exc}"}
            if r.status_code == 200:
                return r.json()
            if r.status_code == 503 and req.action == "play" and attempt == 0:
                send_udp_wake_to_s3("warm_white", "music", f"正在点播《{payload['song_name']}》")
            elif r.status_code != 503:
                try:
                    return r.json()
                except Exception:
                    return {"ok": False, "error": f"HTTP {r.status_code}"}
            await asyncio.sleep(0.6)
    return {"ok": False, "error": "ESP32-S3 当前处于待命或未连网，请先喊一声“小灵小灵”或按机身键唤醒后再试"}


@app.post("/api/demo/voice_sample", tags=["评委演示总控"])
async def demo_switch_voice_and_speak(req: DemoVoiceSampleIn) -> dict[str, Any]:
    q = (req.voice_query or "北京话").strip()
    matched = VOICE_BY_ID.get(q) or match_voice(q)
    if not matched:
        raise HTTPException(status_code=404, detail=f"未匹配到声线: {q}")
    saved = save_console_settings(voice_id=matched["id"])
    hot = await _trigger_xiaozhi_hot_reload(refresh_context_only=False)
    event_bus.publish(
        "settings_upd",
        {
            "active_voice": saved["active_voice_info"]["name"],
            "llm_module": saved["llm_module"],
            "ddsd_mode": saved["ddsd_mode"],
            "hot_reload": hot,
        },
    )

    sample_lines = {
        "Dylan": "得嘞各位评委老师好！咱现在切到地道北京话了，听着还带劲儿不？",
        "Sunny": "各位评委老师好嘛！我现在换成四川话喽，是不是听起来巴适得很呀？",
        "Kiki": "各位评委老师好呀！宜家已经切换做粤语啦，请多多指教！",
        "Jada": "各位评委老师好呀，现在已经切换到上海话啦，听起来灵伐？",
        "Peter": "各位评委老师您吉祥！咱这就切到天津话了，听着是不是特喜庆特乐呵？",
        "zh-CN-liaoning-XiaobeiNeural": "各位评委老师好呀！咱这就切到东北话了，老热情老接地气了！",
        "Cherry": "各位评委老师好，我现在切换回温暖自然的普通话啦，随时听候您的提问。",
        "Vivian": "哈喽各位评委老师！我现在换成元气满满的小智同款女声啦，请多多关照！",
    }
    speak_res = None
    if req.speak_sample:
        line = sample_lines.get(matched["id"], f"各位评委老师好，我已经实时切换成{matched['name']}啦！")
        rec = await push_proactive_speech(
            event_type="demo_voice_switch",
            text=line,
            halo_mode="warm_white",
            bypass_cooldown=True,
            emotion="winking",
        )
        speak_res = rec.delivery_status
    return {"ok": True, "voice": matched, "speak_status": speak_res, "hot_reload": hot}


@app.post("/api/demo/memory_followup_now", tags=["评委演示总控"])
async def demo_memory_followup_now() -> dict[str, Any]:
    """一键演示“主动问询短期头疼症状 -> 用户答不疼了自动删记忆”闭环！"""
    syms = [m for m in memory_bridge.list_edge_memories(tier="short_term") if m.get("is_symptom")]
    if not syms:
        sym = memory_bridge.upsert_edge_memory(
            content="今天头疼不太舒服",
            kind="symptom",
            tier="short_term",
            tags="演示随访,头痛",
            source="console_manual",
        )
        event_bus.publish("memory_added", sym)
    else:
        sym = syms[0]

    speech = f"对了，之前听您说「{sym['content']}」，现在好些了吗、还疼不疼呀？要是已经好利索了跟我说一声，我顺手把这条临时记录给您删掉！"
    rec = await push_proactive_speech(
        event_type="demo_symptom_followup",
        text=speech,
        halo_mode="warm_white",
        bypass_cooldown=True,
        emotion="loving",
    )
    memory_bridge.mark_followup_asked(int(sym["id"]))
    return {
        "ok": rec.delivered_to_xiaozhi or rec.delivery_status == "text_only",
        "delivery_status": rec.delivery_status,
        "memory": sym,
        "speech": speech,
    }


@app.post("/api/demo/medication_now", tags=["评委演示总控"])
async def demo_medication_now() -> dict[str, Any]:
    """一键演示到点吃药主动提醒（无需等倒计时），同步建好今日待打卡吃药任务供后续语音打卡。"""
    existing = [r for r in proactive_engine.list_reminders(only_enabled=True) if r.get("category") == "medication" and not r.get("acked_today")]
    if existing:
        rem = existing[0]
    else:
        now_hm = datetime.now(RING_TIMEZONE).strftime("%H:%M")
        rem = proactive_engine.create_reminder(
            title="吃降压药",
            remind_time=now_hm,
            content="饭后温水服一片",
            category="medication",
            repeat_type="daily",
            priority="high",
            require_ack=True,
            created_by="demo_console",
        )
    speech = f"到点啦！现在该「{rem['title']}」了，记得用温水服下哦。吃完跟我说一声「我吃过药了」，我马上帮您打卡！"
    rec = await push_proactive_speech(
        event_type="demo_medication_due",
        text=speech,
        halo_mode="amber",
        bypass_cooldown=True,
        emotion="medicine",
    )
    return {
        "ok": rec.delivered_to_xiaozhi or rec.delivery_status == "text_only",
        "delivery_status": rec.delivery_status,
        "reminder": rem,
        "speech": speech,
    }


@app.post("/api/demo/sos_toggle", tags=["评委演示总控"])
async def demo_sos_toggle(req: DemoSosIn) -> dict[str, Any]:
    if req.active:
        state_store.ring_sos_active = True
        state_store.halo_mode = "red_flash"
        msg = "检测到指环三击紧急呼救！已启动 10 秒防误触倒计时，如果误碰请直接说「取消」！"
        event_bus.publish("ring_sos", {"active": True, "countdown_sec": 10, "message": msg})
        rec = await push_proactive_speech(
            event_type="ring_sos",
            text=msg,
            halo_mode="red_flash",
            bypass_cooldown=True,
            emotion="sos",
        )
        return {"ok": True, "active": True, "delivery_status": rec.delivery_status}

    ring_sos.cancel()
    demo_ring_sos.cancel()
    state_store.ring_sos_active = False
    state_store.manual_estop_latched = False
    state_store.halo_mode = "warm_white"
    event_bus.publish("ring_sos", {"active": False, "message": "已解除紧急呼救，恢复暖白安全状态"})
    event_bus.publish("demo_sos", {"active": False})
    rec = await push_proactive_speech(
        event_type="sos_cancelled",
        text="好的，紧急呼救已取消，我已恢复暖白安全守候状态，请放心！",
        halo_mode="warm_white",
        bypass_cooldown=True,
        emotion="relaxed",
    )
    return {"ok": True, "active": False, "delivery_status": rec.delivery_status}
