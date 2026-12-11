"""灵枢边缘感知、RASC 2.0 安全护栏、本地中医 RAG、离线声纹、自动记忆抽取与仿 xiaozhi.me 智控台（Port 8002）。

访问本机智控台：
  http://127.0.0.1:8002/
"""

from __future__ import annotations

import asyncio
from collections import deque
import logging
import os
import time
from contextlib import asynccontextmanager
from pathlib import Path
from typing import Any

import httpx
from fastapi import FastAPI, File, Form, HTTPException, Query, Request, UploadFile
from fastapi.middleware.cors import CORSMiddleware
from fastapi.responses import HTMLResponse, Response, StreamingResponse
from pydantic import BaseModel, Field

from .config import settings as edge_settings
from .event_bus import event_bus
from .health_history_store import health_history_store
from .memory_bridge import KIND_LABELS, memory_bridge
from .memory_extractor import extract_and_store_memories
from .proactive_bridge import (
    handle_rasc_consequences,
    push_proactive_speech,
    set_esp32_s3_ip,
    start_lan_discovery_server,
    trigger_core_robot_estop,
)
from .qring_service import QRingMonitorService
from .rag_kb import knowledge_base
from .rasc_gate import check_action_allowed, evaluate_rasc
from .ring_touch_service import QRingTouchDaemon
from .state_store import state_store, utc_now_iso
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
    hr = state_store.qring.heart_rate_bpm
    spo2 = state_store.qring.spo2_pct
    vital_tip = (
        f"刚同步到您的指环数据，心率 {hr}、血氧 {spo2}%，都很平稳。"
        if (hr is not None and spo2 is not None)
        else "正在同步您的指环数据。"
    )
    await push_proactive_speech(
        event_type="welcome_home",
        text=f"欢迎回家！外面累不累？{vital_tip}要不要喝口温水歇一会儿？",
        halo_mode="warm_white",
        bypass_cooldown=False,
    )


_last_sos_trigger_ts: float = 0.0
_esp32_c3_gateway_ip: str = os.getenv("ESP32_C3_GATEWAY_IP", "10.42.177.3").strip()
_ddsd_events: deque[dict[str, Any]] = deque(maxlen=30)
_ddsd_ignored_total: int = 0


async def _on_qring_vitals_updated(res: dict[str, Any]) -> None:
    rasc = evaluate_rasc(state_store.qring, state_store.radar)
    if res.get("heart_rate_bpm") is not None or res.get("spo2_pct") is not None:
        await handle_rasc_consequences(rasc)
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
    elif gesture == "SWIPE_UP":
        belt = state_store.home_devices["heating_belt"]
        belt["temp_c"] = min(50, int(belt["temp_c"]) + 1)
        event_bus.publish("ring_touch", {"gesture": gesture, "count": 0, "msg": f"💍 指环上滑：热敷目标温度调高至 {belt['temp_c']}℃"})
        event_bus.publish("rasc_upd", {"rasc": evaluate_rasc(state_store.qring, state_store.radar).__dict__})
    elif gesture == "SWIPE_DOWN":
        if state_store.halo_mode == "red_flash":
            event_bus.publish("ring_touch", {"gesture": gesture, "count": 0, "msg": "💍 指环下滑：隔空取消误触报警！"})
            await cancel_pending_sos(reason="指环纯电容下滑确认取消误触")
        else:
            belt = state_store.home_devices["heating_belt"]
            belt["temp_c"] = max(35, int(belt["temp_c"]) - 1)
            event_bus.publish("ring_touch", {"gesture": gesture, "count": 0, "msg": f"💍 指环下滑：热敷目标温度调低至 {belt['temp_c']}℃"})
            event_bus.publish("rasc_upd", {"rasc": evaluate_rasc(state_store.qring, state_store.radar).__dict__})
    elif gesture == "TAP":
        event_bus.publish("ring_touch", {"gesture": gesture, "count": count, "msg": f"💍 感应到指环触控点击 ({count}/3，5.5秒内连点3下报警)"})


qring_service = QRingMonitorService(
    on_arrive_home=_on_qring_arrive_home,
    on_vitals_updated=_on_qring_vitals_updated,
)
ring_touch_daemon = QRingTouchDaemon(on_gesture=_on_ring_touch_gesture)


def _set_c3_gateway_ip(ip: str) -> None:
    global _esp32_c3_gateway_ip
    if ip and ip != "127.0.0.1":
        _esp32_c3_gateway_ip = ip


@asynccontextmanager
async def lifespan(_app: FastAPI):
    udp_transport = await start_lan_discovery_server(on_c3_ip=_set_c3_gateway_ip)
    qring_service.start()
    ring_touch_daemon.start(asyncio.get_running_loop())
    yield
    ring_touch_daemon.stop()
    await qring_service.stop()
    if udp_transport is not None:
        udp_transport.close()


app = FastAPI(
    title="灵枢智护 V5.3 · 边缘感知、热更新智控台、离线声纹与实时记忆中枢",
    version="5.3.0",
    description="对标并超越 xiaozhi.me 的全私有化居家康养桌面机器人智控中枢。",
    lifespan=lifespan,
)

app.add_middleware(
    CORSMiddleware,
    allow_origins=["*"],
    allow_credentials=True,
    allow_methods=["*"],
    allow_headers=["*"],
)


def _xiaozhi_http_base() -> str:
    return edge_settings.xiaozhi_proactive_url.split("/api/lingshu/")[0].rstrip("/")


async def _trigger_xiaozhi_hot_reload(refresh_context_only: bool = False) -> dict[str, Any]:
    url = f"{_xiaozhi_http_base()}/api/lingshu/hot_reload"
    try:
        async with httpx.AsyncClient(timeout=4.0, trust_env=False) as client:
            r = await client.post(url, json={"refresh_context_only": refresh_context_only})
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
    presence: bool
    target_state: str = Field(default="STATIONARY")
    distance_cm: int = Field(ge=0, le=1200)
    sedentary_minutes: int = Field(default=0, ge=0)
    cr5_workbench_active: bool = False


class VitalsSimulateIn(BaseModel):
    heart_rate_bpm: int = Field(ge=30, le=220)
    spo2_pct: int = Field(ge=60, le=100)
    battery_pct: int = Field(default=86, ge=0, le=100)
    presence_state: str = "HOME"


class HomeDeviceActionIn(BaseModel):
    device: str
    action: str
    temp_c: int | None = Field(default=None, ge=35, le=50)


class HomeDeviceOnlineIn(BaseModel):
    device: str
    online: bool


class QRingIngestIn(BaseModel):
    source: str = Field(default="esp32_c3_gateway")
    presence_state: str = Field(default="HOME")
    rssi: int | None = None
    heart_rate_bpm: int | None = Field(default=None, ge=30, le=220)
    spo2_pct: int | None = Field(default=None, ge=60, le=100)
    battery_pct: int | None = Field(default=None, ge=0, le=100)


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
    tap_count: int = 1
    note: str = ""


class KBDocIn(BaseModel):
    name: str
    content: str


class MemoryEdgeIn(BaseModel):
    content: str
    kind: str = "fact"
    tags: str = ""
    source: str = "console_manual"


class PromptProfileIn(BaseModel):
    assistant_name: str | None = None
    persona_tags: list[str] | None = None
    interaction_style: str | None = None
    language_style: str | None = None
    character_intro: str | None = None
    safety_rules: str | None = None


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
        "qring_connected": state_store.qring.connected,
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
    cs = get_console_settings()
    presence_cn = {"HOME": "在家", "AWAY": "外出", "UNKNOWN": "待同步"}.get(q.presence_state, q.presence_state)
    rasc_cn = {"GREEN": "绿色安全正常", "YELLOW": "黄色轻度预警", "RED": "红色安全预警"}.get(rasc.level, rasc.level)

    online_caps: list[str] = ["本地中医养生知识库", "长期健康记忆档案", "18款声线与方言实时切换"]
    offline_caps: list[str] = ["越疆理疗机械臂(未连接)"]

    local_songs = _list_local_music()
    if local_songs:
        online_caps.append(f"本地音乐库(已在线，共 {len(local_songs)} 首，支持语音点歌/随机播放)")
    else:
        offline_caps.append("本地音乐库(曲库为空，暂无歌曲)")
    online_caps.append("实时天气查询、今日热点新闻播报与实时联网搜索")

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
        "实时心率": f"{q.heart_rate_bpm} 次/分" if q.heart_rate_bpm is not None else no_vital_hint,
        "实时血氧": f"{q.spo2_pct}%" if q.spo2_pct is not None else no_vital_hint,
        "安全状态": f"{rasc_cn}（{rasc.summary}）",
        "当前语音声线": cs["active_voice_info"]["name"],
        "智能防插嘴(旁白拒识)": {"off": "已关闭", "standard": "标准模式(已开启)", "strict": "严格模式(已开启)"}.get(
            cs.get("ddsd_mode", "standard"), "标准模式(已开启)"
        ),
        "长期健康记忆档案": memory_bridge.format_for_context(max_items=10),
    }
    if local_songs:
        ctx["本地音乐库现成歌曲"] = "、".join(f"《{s['title']}》" for s in local_songs[:20])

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
    if evt.role == "user" and evt.trigger_memory:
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
    return {
        "ok": True,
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
    return {
        "ok": True,
        "kind_labels": KIND_LABELS,
        "edge_memories": memory_bridge.list_edge_memories(),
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
        )
        event_bus.publish("memory_added", rec)
        asyncio.create_task(_trigger_xiaozhi_hot_reload(refresh_context_only=True))
        return {"ok": True, "item": rec}
    except ValueError as exc:
        raise HTTPException(status_code=400, detail=str(exc))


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
            r = await client.get(f"{_xiaozhi_http_base()}/api/lingshu/devices")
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
@app.post("/api/radar/event", tags=["感知与安全"])
async def ingest_radar_event(evt: RadarEventIn, request: Request) -> dict[str, Any]:
    if request.client and request.client.host:
        set_esp32_s3_ip(request.client.host)
    was_present = state_store.radar.presence
    state_store.radar.device_id = evt.device_id
    state_store.radar.online = True
    state_store.radar.presence = evt.presence
    state_store.radar.target_state = evt.target_state
    state_store.radar.distance_cm = evt.distance_cm
    state_store.radar.sedentary_minutes = evt.sedentary_minutes
    state_store.radar.cr5_workbench_active = evt.cr5_workbench_active
    state_store.radar.updated_at = utc_now_iso()

    rasc = evaluate_rasc(state_store.qring, state_store.radar)
    consequences = await handle_rasc_consequences(rasc)

    welcome_rec = None
    if (not was_present) and evt.presence and state_store.qring.presence_state == "HOME" and rasc.level == "GREEN":
        await _on_qring_arrive_home()
        welcome_rec = state_store.proactive_history[-1].__dict__ if state_store.proactive_history else None

    event_bus.publish("rasc_upd", {"rasc": rasc.__dict__})
    return {
        "accepted": True,
        "should_wake_screen": evt.presence and evt.distance_cm <= 250,
        "recommended_halo": rasc.recommended_halo,
        "welcome_triggered": welcome_rec,
        **consequences,
    }


class QRingGestureIn(BaseModel):
    gesture: str
    count: int = 0
    source: str = Field(default="esp32_c3_gateway")


@app.post("/api/qring/gesture", tags=["感知与安全"])
async def ingest_qring_gesture(payload: QRingGestureIn) -> dict[str, Any]:
    """接收 ESP32-C3 独立微网关上报的指环纯电容触控手势（彻底不经过电脑鼠标/蓝牙）。"""
    await _on_ring_touch_gesture(payload.gesture, payload.count)
    return {"accepted": True, "gesture": payload.gesture, "count": payload.count, "source": payload.source}


@app.post("/api/qring/ingest", tags=["感知与安全"])
async def ingest_qring_data(payload: QRingIngestIn, request: Request) -> dict[str, Any]:
    global _esp32_c3_gateway_ip
    if payload.source == "esp32_c3_gateway" and request.client and request.client.host:
        _esp32_c3_gateway_ip = request.client.host
    prev_state = state_store.qring.presence_state
    state_store.qring.source = payload.source
    state_store.qring.presence_state = payload.presence_state
    state_store.qring.connected = payload.presence_state == "HOME"
    if payload.rssi is not None:
        state_store.qring.rssi = payload.rssi
    if payload.heart_rate_bpm is not None:
        state_store.qring.heart_rate_bpm = payload.heart_rate_bpm
    if payload.spo2_pct is not None:
        state_store.qring.spo2_pct = payload.spo2_pct
    if payload.battery_pct is not None:
        state_store.qring.battery_pct = payload.battery_pct
    state_store.qring.updated_at = utc_now_iso()

    # 将每次实时/30分钟巡检到的真实心率、血氧自动归档到当日对应半小时时段（仿 QRing App 时间轴）
    if payload.source != "simulated" and (payload.heart_rate_bpm is not None or payload.spo2_pct is not None):
        health_history_store.record_live_point(
            hr_bpm=payload.heart_rate_bpm,
            spo2_pct=payload.spo2_pct,
            source=payload.source,
        )
        event_bus.publish("health_history_upd", {"date": None})

    rasc = evaluate_rasc(state_store.qring, state_store.radar)
    consequences = await handle_rasc_consequences(rasc)

    welcome_triggered = False
    if (
        payload.source == "esp32_c3_gateway"
        and prev_state == "AWAY"
        and payload.presence_state == "HOME"
        and rasc.level == "GREEN"
    ):
        await _on_qring_arrive_home()
        welcome_triggered = True

    event_bus.publish("rasc_upd", {"rasc": rasc.__dict__})
    return {
        "accepted": True,
        "prev_presence": prev_state,
        "curr_presence": payload.presence_state,
        "welcome_triggered": welcome_triggered,
        **consequences,
    }


@app.post("/api/sos/outdoor", tags=["安全联动"])
async def outdoor_mobile_sos(sos: OutdoorSosIn) -> dict[str, Any]:
    if sos.heart_rate_bpm is not None:
        state_store.qring.heart_rate_bpm = sos.heart_rate_bpm
    if sos.spo2_pct is not None:
        state_store.qring.spo2_pct = sos.spo2_pct
    state_store.qring.source = "flutter_mobile_app"
    state_store.qring.presence_state = "AWAY"
    state_store.qring.updated_at = utc_now_iso()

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
    global _esp32_c3_gateway_ip
    if request.client and request.client.host and request.client.host != "127.0.0.1":
        _esp32_c3_gateway_ip = request.client.host
    summary = health_history_store.ingest_cache_sync(payload)
    if summary.get("latest_spo2") and state_store.qring.spo2_pct is None:
        state_store.qring.spo2_pct = int(summary["latest_spo2"])
    if summary.get("latest_hr") and state_store.qring.heart_rate_bpm is None:
        state_store.qring.heart_rate_bpm = int(summary["latest_hr"])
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
                r = await client.get(f"http://{_esp32_c3_gateway_ip}/status")
                if r.status_code == 200:
                    c3_live.update(r.json())
        except Exception:
            c3_live["reachable"] = False
        else:
            c3_live["reachable"] = True
    data["c3_gateway"] = c3_live
    return data


@app.post("/api/qring/sync_cache", tags=["感知与安全"])
async def trigger_qring_cache_sync() -> dict[str, Any]:
    """通知 ESP32-C3 立即从指环 Flash 拉取最新离线缓存（心率/血氧/计步/睡眠）。"""
    if not _esp32_c3_gateway_ip:
        return {"ok": False, "error": "尚未检测到 ESP32-C3 微网关 IP"}
    try:
        async with httpx.AsyncClient(timeout=5.0, trust_env=False) as client:
            r = await client.get(f"http://{_esp32_c3_gateway_ip}/sync_cache")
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
            r = await client.get(url)
            res = r.json() if r.status_code == 200 else {"ok": False}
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
                r = await client.get(f"http://{_esp32_c3_gateway_ip}/measure")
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
    global _last_sos_trigger_ts
    now_m = time.monotonic()
    # 防止后台守护与独立弹窗演示台同时触发造成 3 秒内双播报
    if req.mode == "capacitive_triple_tap" and (now_m - _last_sos_trigger_ts) < 3.0:
        return {"action": "DEDUP_SKIPPED", "countdown_sec": 10}
    _last_sos_trigger_ts = now_m

    if req.therapy_active or req.mode == "accel_triple_tap":
        state_store.home_devices["heating_belt"]["on"] = False
        estop_res = await trigger_core_robot_estop(f"指环手势/连击触发理疗硬急停 ({req.mode})")
        rec = await push_proactive_speech(
            event_type="ring_therapy_estop",
            text="收到指环急停指令！已立刻暂停越疆机械臂和热敷，请问是力道重了还是身体不舒服？",
            halo_mode="red_flash",
            bypass_cooldown=True,
        )
        return {"action": "IMMEDIATE_ESTOP", "countdown_sec": 0, "estop": estop_res, "proactive": rec.__dict__}

    rec = await push_proactive_speech(
        event_type="ring_sos_pending",
        text="收到您的指环求助信号！如果是不小心碰到了，请说取消或在指环上下滑取消；10 秒后将自动通知家人并发送实时心率血氧！",
        halo_mode="red_flash",
        bypass_cooldown=True,
    )
    return {"action": "PENDING_10S_CONFIRM", "countdown_sec": 10, "proactive": rec.__dict__}


@app.post("/api/sos/cancel", tags=["安全联动"])
async def cancel_pending_sos(reason: str = "老人语音或按键确认误触取消") -> dict[str, Any]:
    state_store.halo_mode = "warm_white"
    rec = await push_proactive_speech(
        event_type="ring_sos_cancelled",
        text="好的，已为您取消本次指环求助提醒，有需要随时叫我。",
        halo_mode="warm_white",
        bypass_cooldown=True,
    )
    return {"cancelled": True, "reason": reason, "proactive": rec.__dict__}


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
    if not dev_obj.get("online", False):
        raise HTTPException(status_code=503, detail=f"{dev_obj['name']} 当前未接入硬件（不在线），暂无法操作")

    rasc = evaluate_rasc(state_store.qring, state_store.radar)
    if req.device == "heating_belt" and req.action == "on":
        allowed, msg = check_action_allowed("heating_belt_on", rasc)
        if not allowed:
            raise HTTPException(status_code=409, detail=msg)
        state_store.home_devices["heating_belt"]["on"] = True
        if req.temp_c is not None:
            state_store.home_devices["heating_belt"]["temp_c"] = req.temp_c
    elif req.device == "heating_belt" and req.action == "off":
        state_store.home_devices["heating_belt"]["on"] = False
    elif req.device == "diffuser":
        state_store.home_devices["diffuser"]["on"] = req.action == "on"
    elif req.device == "pillbox" and req.action == "mark_taken":
        state_store.home_devices["pillbox"]["taken_evening"] = True

    return {"ok": True, "device": state_store.home_devices[req.device], "rasc_level": rasc.level}


@app.post("/api/safety/estop", tags=["安全联动"])
async def manual_safety_estop(reason: str = "桌面机器人/语音触发紧急急停") -> dict[str, Any]:
    state_store.home_devices["heating_belt"]["on"] = False
    estop_res = await trigger_core_robot_estop(reason)
    rec = await push_proactive_speech(
        event_type="intrusion_estop",
        text="已立刻为您执行紧急停止，热敷与理疗设备已全部断开。",
        halo_mode="red_flash",
        bypass_cooldown=True,
    )
    return {"estop": estop_res, "proactive": rec.__dict__}


@app.post("/api/simulate/vitals", tags=["模拟联调"])
async def simulate_vitals(sim: VitalsSimulateIn) -> dict[str, Any]:
    state_store.qring.connected = True
    state_store.qring.presence_state = sim.presence_state
    state_store.qring.heart_rate_bpm = sim.heart_rate_bpm
    state_store.qring.spo2_pct = sim.spo2_pct
    state_store.qring.battery_pct = sim.battery_pct
    state_store.qring.source = "simulated"
    state_store.qring.updated_at = utc_now_iso()

    rasc = evaluate_rasc(state_store.qring, state_store.radar)
    res = await handle_rasc_consequences(rasc)
    event_bus.publish("rasc_upd", {"rasc": rasc.__dict__})
    return res


@app.post("/api/simulate/arrival", tags=["模拟联调"])
async def simulate_arrival(heart_rate_bpm: int = 74, spo2_pct: int = 98, distance_cm: int = 210) -> dict[str, Any]:
    state_store.qring.presence_state = "HOME"
    state_store.qring.heart_rate_bpm = heart_rate_bpm
    state_store.qring.spo2_pct = spo2_pct
    state_store.qring.battery_pct = 88
    state_store.qring.source = "simulated"
    state_store.qring.updated_at = utc_now_iso()

    state_store.radar.online = True
    state_store.radar.presence = True
    state_store.radar.target_state = "MOVING"
    state_store.radar.distance_cm = distance_cm
    state_store.radar.sedentary_minutes = 0
    state_store.radar.cr5_workbench_active = False
    state_store.radar.updated_at = utc_now_iso()

    rec = await push_proactive_speech(
        event_type="welcome_home",
        text=f"欢迎回家！外面辛苦啦，指环显示您现在心率 {heart_rate_bpm}、血氧 {spo2_pct}%，状态很好，要不要喝口温水歇一会儿？",
        halo_mode="warm_white",
        bypass_cooldown=True,
    )
    event_bus.publish("rasc_upd", {"rasc": evaluate_rasc(state_store.qring, state_store.radar).__dict__})
    return {
        "event": "arrival_home_welcome",
        "proactive": rec.__dict__,
        "context_preview": (await xiaozhi_context_provider())["data"],
    }
