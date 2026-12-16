"""开源小智 Python 后端 v0.9.8「主动播报 / 零重启热更新 / 录音与对话上报」挂接模块。

已挂接路由（Port 8003）：
- POST /api/lingshu/speak       : 主动推送语音与光环模式到 ESP32-S3
- GET  /api/lingshu/devices     : 查询在线 ESP32-S3 设备列表
- POST /api/lingshu/set_voice   : 瞬时热切换在线设备 TTS 声线
- POST /api/lingshu/hot_reload  : 零重启热重载 Prompt、LLM 模型、声线、声纹阈值与动态上下文！
"""

from __future__ import annotations

import asyncio
import json
import logging
import os
import uuid
from typing import Any
from secrets import compare_digest
from ipaddress import ip_address

import httpx

logger = logging.getLogger("xiaozhi.lingshu.proactive")
EDGE_HUB_URL = os.getenv("LINGSHU_EDGE_HUB_URL", "http://127.0.0.1:8002").rstrip("/")


def _voice_api_allowed(request: Any) -> bool:
    try:
        if request.remote and ip_address(request.remote).is_loopback:
            return True
    except ValueError:
        pass
    token = os.getenv("LINGSHU_SERVICE_TOKEN", "")
    return bool(token) and compare_digest(
        request.headers.get("Authorization", "").encode(), ("Bearer " + token).encode()
    )


def _edge_headers() -> dict[str, str]:
    token = os.getenv("LINGSHU_SERVICE_TOKEN", "")
    return {"Authorization": f"Bearer {token}"} if token else {}


def _voice_id(device_id: str) -> str:
    return device_id.lower() if len(device_id) == 17 and device_id.count(":") == 5 else device_id


class OnlineDeviceRegistry:
    """维护在线 ESP32-S3 桌面机器人连接表及 WebSocketServer 实例引用。"""

    def __init__(self) -> None:
        self._conns: dict[str, Any] = {}
        self.ws_server: Any = None

    def register(self, device_id: str | None, conn: Any) -> None:
        key = device_id or getattr(conn, "session_id", "unknown")
        self._conns[_voice_id(key)] = conn
        logger.info("灵枢桌面端已在线注册 | device_id=%s (在线数=%d)", key, len(self._conns))

    def unregister(self, device_id: str | None, conn: Any | None = None) -> None:
        key = device_id or (getattr(conn, "session_id", None) if conn else None)
        if not key:
            return
        key = _voice_id(key)
        if conn is None or self._conns.get(key) is conn:
            self._conns.pop(key, None)

    def get(self, device_id: str | None = None) -> Any | None:
        raw = (device_id or "").strip()
        if raw and raw.lower() not in ("auto", "default", "*", "lingshu-v5-livingroom-01"):
            return self._conns.get(_voice_id(raw))
        if raw:
            hit = self._conns.get(_voice_id(raw))
            if hit is not None:
                return hit
        # 默认逻辑设备 ID 或未指定时，仅在单设备在线场景下路由到该设备
        return next(iter(self._conns.values())) if len(self._conns) == 1 else None

    def list_devices(self) -> list[dict[str, Any]]:
        return [
            {
                "device_id": dev_id,
                "session_id": getattr(c, "session_id", None),
                "client_ip": getattr(c, "client_ip", None),
                "tts_ready": getattr(c, "tts", None) is not None,
                "voice": getattr(getattr(c, "tts", None), "voice", None),
                "llm_model": getattr(getattr(c, "llm", None), "model_name", None),
            }
            for dev_id, c in self._conns.items()
        ]


device_registry = OnlineDeviceRegistry()


async def report_utterance_async(
    device_id: str | None,
    session_id: str | None,
    text: str,
    speaker_name: str | None = None,
    wav_bytes: bytes | None = None,
) -> None:
    """后台异步将 ESP32-S3 采集的原始 16kHz WAV 与识别文本上报给 8002（零阻塞对话延迟）。"""
    clean = (text or "").strip()
    if not clean:
        return
    try:
        data = {
            "text": clean,
            "speaker_name": speaker_name or "",
            "device_id": device_id or "esp32-s3",
            "session_id": session_id or "",
        }
        files = None
        if wav_bytes and len(wav_bytes) > 44:
            files = {"file": ("utterance.wav", wav_bytes, "audio/wav")}
        async with httpx.AsyncClient(timeout=4.0, trust_env=False, headers=_edge_headers()) as client:
            await client.post(f"{EDGE_HUB_URL}/api/utterances/ingest", data=data, files=files)
    except Exception as exc:
        logger.debug("上报用户语音片段给 8002 失败（忽略不影响对话）: %s", exc)


async def report_chat_event_async(
    role: str,
    text: str,
    speaker_name: str = "",
    device_id: str = "",
    trigger_memory: bool = False,
) -> None:
    """后台异步将对话消息（助手回复或文本输入）上报给 8002 以实时 SSE 推送到智控台。"""
    clean = (text or "").strip()
    if not clean:
        return
    try:
        async with httpx.AsyncClient(timeout=3.0, trust_env=False, headers=_edge_headers()) as client:
            await client.post(
                f"{EDGE_HUB_URL}/api/chat/event",
                json={
                    "role": role,
                    "text": clean,
                    "speaker_name": speaker_name,
                    "device_id": device_id,
                    "trigger_memory": trigger_memory,
                },
            )
    except Exception as exc:
        logger.debug("上报聊天消息给 8002 失败（忽略）: %s", exc)


async def report_ddsd_event_async(
    text: str,
    decision: str,
    reason: str,
    layer: str,
    mode: str,
    speaker_name: str = "",
    rms: int = 0,
    latency_ms: int = 0,
) -> None:
    """后台异步将 DDSD 静默拦截事件上报给 8002 智控台（零阻塞对话）。"""
    clean = (text or "").strip()
    if not clean:
        return
    try:
        async with httpx.AsyncClient(timeout=2.5, trust_env=False, headers=_edge_headers()) as client:
            await client.post(
                f"{EDGE_HUB_URL}/api/ddsd/event",
                json={
                    "text": clean,
                    "decision": decision,
                    "reason": reason,
                    "layer": layer,
                    "mode": mode,
                    "speaker_name": speaker_name,
                    "rms": int(rms),
                    "latency_ms": int(latency_ms),
                },
            )
    except Exception:
        pass


async def send_proactive_to_conn(
    conn: Any,
    text: str,
    halo_mode: str = "warm_white",
    *,
    allow_text_only: bool = False,
    emotion_override: str = "",
) -> dict[str, Any]:
    """报告文本下发或 TTS 入队状态。"""
    ws = getattr(conn, "websocket", None)
    tts = getattr(conn, "tts", None)
    if ws is None:
        return {"ok": False, "delivery_status": "offline"}
    ready = getattr(tts, "tts_text_queue", None) is not None
    if not ready and not allow_text_only:
        return {"ok": False, "delivery_status": "tts_unavailable"}
    if getattr(conn, "client_is_speaking", False) or getattr(conn, "is_playing_music", False):
        return {"ok": False, "delivery_status": "busy"}

    sid = uuid.uuid4().hex if ready else None
    queued = False
    if ready:
        conn.sentence_id = sid
        conn.client_is_speaking = True
    if emotion_override:
        emotion = emotion_override.strip().lower()
    elif halo_mode == "red_flash":
        emotion = "sos"
    else:
        from core.utils.textUtils import infer_emotion_from_text
        inferred, _ = infer_emotion_from_text(text)
        emotion = inferred if inferred != "happy" else ("greeting" if halo_mode == "warm_white" else "relaxed")
    try:
        await ws.send(json.dumps({"type": "lingshu_halo", "mode": halo_mode}))
        await ws.send(json.dumps({"type": "llm", "emotion": emotion, "text": ""}))
        if not ready:
            await ws.send(json.dumps({
                "type": "stt", "text": text, "session_id": getattr(conn, "session_id", ""),
            }, ensure_ascii=False))
            return {"ok": True, "delivery_status": "text_only"}

        from core.handle.sendAudioHandle import send_tts_message
        from core.providers.tts.dto.dto import ContentType, SentenceType, TTSMessageDTO

        conn.client_abort = False
        await send_tts_message(conn, "start")
        tts.tts_text_queue.put(TTSMessageDTO(sentence_id=sid, sentence_type=SentenceType.FIRST, content_type=ContentType.ACTION))
        tts.tts_text_queue.put(TTSMessageDTO(sentence_id=sid, sentence_type=SentenceType.MIDDLE, content_type=ContentType.TEXT, content_detail=text))
        tts.tts_text_queue.put(TTSMessageDTO(sentence_id=sid, sentence_type=SentenceType.LAST, content_type=ContentType.ACTION))
        queued = True
    except Exception:
        logger.exception("主动消息下发失败")
        return {"ok": False, "delivery_status": "failed"}
    finally:
        if ready and not queued and conn.sentence_id == sid:
            conn.client_is_speaking = False

    dialogue = getattr(conn, "dialogue", None)
    if dialogue is not None and hasattr(dialogue, "put"):
        try:
            from core.utils.dialogue import Message
            dialogue.put(Message(role="assistant", content=text))
        except Exception:
            logger.warning("无法记录主动播报的对话上下文", exc_info=True)
    asyncio.create_task(report_chat_event_async("assistant", f"[播报已排队] {text}", "灵枢智护", getattr(conn, "device_id", "")))
    return {"ok": True, "delivery_status": "queued", "sentence_id": sid}


async def handle_proactive_speak(request: Any) -> Any:
    from aiohttp import web

    if not _voice_api_allowed(request):
        raise web.HTTPForbidden()
    try:
        body = await request.json()
    except ValueError:
        body = None
    if not isinstance(body, dict):
        return web.json_response({"ok": False, "error": "请求体必须是 JSON 对象"}, status=400)
    device_id = body.get("device_id")
    text = body.get("text")
    if not isinstance(device_id, str) or not device_id.strip() or not isinstance(text, str) or not text.strip():
        return web.json_response({"ok": False, "error": "必须指定设备 ID 和播报内容"}, status=400)
    conn = device_registry.get(device_id)
    if conn is None:
        return web.json_response({"ok": False, "delivery_status": "offline"}, status=503)

    result = await send_proactive_to_conn(
        conn,
        text.strip(),
        body.get("halo_mode", "warm_white"),
        allow_text_only=body.get("allow_text_only") is True,
        emotion_override=str(body.get("emotion") or ""),
    )
    status = 202 if result["delivery_status"] == "queued" else 200 if result["ok"] else (
        503 if result["delivery_status"] in ("offline", "tts_unavailable", "busy") else 502
    )
    return web.json_response(result, status=status)


async def handle_list_devices(_request: Any) -> Any:
    from aiohttp import web

    if not _voice_api_allowed(_request):
        raise web.HTTPForbidden()

    devices = device_registry.list_devices()
    return web.json_response({"ok": True, "count": len(devices), "devices": devices})


async def handle_set_voice(request: Any) -> Any:
    from aiohttp import web

    if not _voice_api_allowed(request):
        raise web.HTTPForbidden()

    body = await request.json()
    voice = (body.get("voice") or "").strip()
    if not voice:
        return web.json_response({"ok": False, "error": "voice 不能为空"}, status=400)

    updated = 0
    if device_registry.ws_server is not None:
        sel_tts = device_registry.ws_server.config.get("selected_module", {}).get("TTS") or "Qwen3TTSFlash"
        device_registry.ws_server.config.setdefault("TTS", {}).setdefault(sel_tts, {})["voice"] = voice
        device_registry.ws_server.config.setdefault("TTS", {}).setdefault("Qwen3TTSFlash", {})["voice"] = voice
        if voice.startswith(("zh-", "en-", "ja-", "ko-")):
            device_registry.ws_server.config.setdefault("TTS", {}).setdefault("EdgeTTS", {})["voice"] = voice
    for conn in list(device_registry._conns.values()):
        tts = getattr(conn, "tts", None)
        if tts is not None and hasattr(tts, "voice"):
            tts.voice = voice
            updated += 1
        cfg = getattr(conn, "config", None)
        if isinstance(cfg, dict):
            sel_tts = cfg.get("selected_module", {}).get("TTS") or "Qwen3TTSFlash"
            cfg.setdefault("TTS", {}).setdefault(sel_tts, {})["voice"] = voice
            cfg.setdefault("TTS", {}).setdefault("Qwen3TTSFlash", {})["voice"] = voice
    return web.json_response({"ok": True, "voice": voice, "updated_connections": updated})


async def handle_hot_reload(request: Any) -> Any:
    """零重启热重载：实时生效 Prompt、LLM 大模型、TTS 声线、声纹阈值与最新记忆上下文！"""
    from aiohttp import web

    if not _voice_api_allowed(request):
        raise web.HTTPForbidden()
    from config.settings import load_config
    from core.utils import llm as llm_utils
    from core.utils.cache.manager import CacheType, cache_manager

    try:
        body = await request.json()
    except Exception:
        body = {}
    refresh_context_only = bool(body.get("refresh_context_only", False))

    ws_server = device_registry.ws_server
    if ws_server is None:
        return web.json_response({"ok": False, "error": "ws_server 句柄未绑定"}, status=500)

    new_llm_instance = None
    active_llm_name = None
    active_voice = None
    prompt_len = 0

    if not refresh_context_only:
        # 必须先清除 main_config 缓存，否则 load_config() 会直接返回旧缓存！
        cache_manager.delete(CacheType.CONFIG, "main_config")
        new_cfg = await load_config()
        # 保留现有 auth_key 避免 token 失效
        if "auth_key" in ws_server.config.get("server", {}):
            new_cfg.setdefault("server", {})["auth_key"] = ws_server.config["server"]["auth_key"]

        old_llm_name = ws_server.config.get("selected_module", {}).get("LLM")
        active_llm_name = new_cfg.get("selected_module", {}).get("LLM")
        sel_tts_name = new_cfg.get("selected_module", {}).get("TTS") or "Qwen3TTSFlash"
        active_voice = (
            new_cfg.get("TTS", {}).get(sel_tts_name, {}).get("voice")
            or new_cfg.get("TTS", {}).get("Qwen3TTSFlash", {}).get("voice")
            or new_cfg.get("TTS", {}).get("EdgeTTS", {}).get("voice")
        )
        prompt_len = len(new_cfg.get("prompt", ""))

        # 更新全局配置字典（影响之后所有新连入的 ESP32-S3）
        ws_server.config["prompt"] = new_cfg.get("prompt", ws_server.config.get("prompt", ""))
        ws_server.config["TTS"] = new_cfg.get("TTS", ws_server.config.get("TTS", {}))
        ws_server.config["LLM"] = new_cfg.get("LLM", ws_server.config.get("LLM", {}))
        ws_server.config["selected_module"] = new_cfg.get("selected_module", ws_server.config.get("selected_module", {}))
        ws_server.config["voiceprint"] = new_cfg.get("voiceprint", ws_server.config.get("voiceprint", {}))
        ws_server.config["Memory"] = new_cfg.get("Memory", ws_server.config.get("Memory", {}))
        ws_server.config["Intent"] = new_cfg.get("Intent", ws_server.config.get("Intent", {}))
        ws_server.config["ddsd"] = new_cfg.get("ddsd", ws_server.config.get("ddsd", {"mode": "standard"}))

        # 清理 PromptManager 的设备提示词缓存，防止返回旧 Prompt
        cache_manager.clear(CacheType.DEVICE_PROMPT)

        # 若切换了 LLM 模型（如 QwenFlash <-> Qwen38Flash），立刻实例化新 LLM
        if active_llm_name and active_llm_name in ws_server.config.get("LLM", {}):
            if active_llm_name != old_llm_name or ws_server._llm is None:
                llm_cfg = ws_server.config["LLM"][active_llm_name]
                llm_type = llm_cfg.get("type", active_llm_name)
                new_llm_instance = llm_utils.create_instance(llm_type, llm_cfg)
                ws_server._llm = new_llm_instance
            else:
                new_llm_instance = ws_server._llm

    # 遍历所有当前在线的 ESP32-S3 连接，原地热刷新！
    reloaded_conns = 0
    for conn in list(device_registry._conns.values()):
        try:
            if not refresh_context_only:
                conn.config["prompt"] = ws_server.config["prompt"]
                conn.config["TTS"] = ws_server.config["TTS"]
                conn.config["LLM"] = ws_server.config["LLM"]
                conn.config["selected_module"] = ws_server.config["selected_module"]
                conn.config["voiceprint"] = ws_server.config["voiceprint"]
                conn.config["Intent"] = ws_server.config.get("Intent", conn.config.get("Intent", {}))
                conn.config["ddsd"] = ws_server.config.get("ddsd", {"mode": "standard"})
                if active_voice and getattr(conn, "tts", None) is not None and hasattr(conn.tts, "voice"):
                    conn.tts.voice = active_voice
                if new_llm_instance is not None:
                    conn.llm = new_llm_instance
                    if getattr(conn, "memory", None) is not None and hasattr(conn.memory, "set_llm"):
                        conn.memory.set_llm(new_llm_instance)
                    if getattr(conn, "intent", None) is not None and hasattr(conn.intent, "set_llm"):
                        conn.intent.set_llm(new_llm_instance)
                if getattr(conn, "intent", None) is not None and hasattr(conn.intent, "promot"):
                    conn.intent.promot = ""
                from core.utils.voiceprint_provider import refresh_connection_voiceprint
                await asyncio.to_thread(refresh_connection_voiceprint, conn)
            # 仅刷新本地 8002 动态上下文（~8ms，不重新请求公网天气/IP定位防超时），并原地重建增强提示词！
            pm = getattr(conn, "prompt_manager", None)
            if pm is not None:
                loop = asyncio.get_running_loop()
                def _fast_refresh_prompt(c=conn, p=pm):
                    if hasattr(p, "context_provider") and getattr(c, "device_id", None):
                        p.context_data = p.context_provider.fetch_all(c.device_id)
                    enhanced = p.build_enhanced_prompt(
                        c.config["prompt"],
                        c.device_id,
                        c.client_ip,
                        emoji_enabled=(c.features or {}).get("emoji", True),
                    )
                    if enhanced:
                        c.change_system_prompt(enhanced)
                await loop.run_in_executor(None, _fast_refresh_prompt)
            reloaded_conns += 1
        except Exception as exc:
            logger.warning("热更新在线连接 %s 失败: %s", getattr(conn, "device_id", "?"), exc)

    sel_tts_final = ws_server.config.get("selected_module", {}).get("TTS") or "Qwen3TTSFlash"
    return web.json_response(
        {
            "ok": True,
            "refresh_context_only": refresh_context_only,
            "reloaded_connections": reloaded_conns,
            "active_llm": active_llm_name or ws_server.config.get("selected_module", {}).get("LLM"),
            "active_tts": sel_tts_final,
            "active_voice": active_voice
            or ws_server.config.get("TTS", {}).get(sel_tts_final, {}).get("voice")
            or ws_server.config.get("TTS", {}).get("EdgeTTS", {}).get("voice"),
            "ddsd_mode": (ws_server.config.get("ddsd") or {}).get("mode", "standard"),
            "prompt_length": prompt_len or len(ws_server.config.get("prompt", "")),
        }
    )


async def handle_demo_emotion(request: Any) -> Any:
    """演示总控：毫秒级直接向在线 ESP32-S3 推送任意 30FPS 表情/场景动画（及可选光环/字幕）。"""
    from aiohttp import web
    from core.utils.textUtils import EMOTION_TO_EMOJI, VALID_EMOTIONS, send_emotion

    if not _voice_api_allowed(request):
        raise web.HTTPForbidden()
    try:
        body = await request.json()
    except Exception:
        body = {}
    emotion = str(body.get("emotion") or "happy").strip().lower()
    if emotion not in VALID_EMOTIONS:
        emotion = "happy"
    halo_mode = str(body.get("halo_mode") or "").strip()
    subtitle = str(body.get("subtitle") or "").strip()

    pushed = 0
    for conn in list(device_registry._conns.values()):
        ws = getattr(conn, "websocket", None)
        if ws is None:
            continue
        try:
            if halo_mode:
                await ws.send(json.dumps({"type": "lingshu_halo", "mode": halo_mode}))
            await send_emotion(conn, emotion, emoji=EMOTION_TO_EMOJI.get(emotion, "🙂"), force=True)
            if subtitle:
                await ws.send(
                    json.dumps(
                        {
                            "type": "tts",
                            "state": "sentence_start",
                            "text": subtitle,
                            "session_id": getattr(conn, "session_id", ""),
                        },
                        ensure_ascii=False,
                    )
                )
            pushed += 1
        except Exception as exc:
            logger.warning("推送演示表情失败: %s", exc)
    return web.json_response({"ok": pushed > 0, "emotion": emotion, "pushed_connections": pushed})


async def handle_demo_play_music(request: Any) -> Any:
    """演示总控：一键在 ESP32-S3 上触发全网零落盘在线点歌（含霓虹耳机频谱）或瞬时停止。"""
    from aiohttp import web
    from core.handle.abortHandle import handleAbortMessage
    from core.utils.textUtils import send_emotion
    from plugins_func.functions.play_music import play_music

    if not _voice_api_allowed(request):
        raise web.HTTPForbidden()
    try:
        body = await request.json()
    except Exception:
        body = {}
    action = str(body.get("action") or "play").strip().lower()
    song_name = str(body.get("song_name") or "random").strip() or "random"

    conns = list(device_registry._conns.values())
    if not conns:
        return web.json_response(
            {"ok": False, "delivery_status": "offline", "error": "ESP32-S3 未连入语音会话"}, status=503
        )

    if action == "stop":
        stopped = 0
        for conn in conns:
            try:
                await handleAbortMessage(conn)
                await send_emotion(conn, "neutral", force=True)
                stopped += 1
            except Exception as exc:
                logger.warning("停止演示音乐失败: %s", exc)
        return web.json_response({"ok": True, "action": "stop", "stopped_connections": stopped})

    conn = conns[-1]
    tts = getattr(conn, "tts", None)
    if tts is None or getattr(tts, "tts_text_queue", None) is None:
        return web.json_response({"ok": False, "error": "TTS 通道尚未就绪，请稍候 1 秒再试"}, status=503)
    try:
        if getattr(conn, "client_is_speaking", False) or getattr(conn, "is_playing_music", False):
            await handleAbortMessage(conn)
            await asyncio.sleep(0.08)
        conn.client_abort = False
        conn.sentence_id = uuid.uuid4().hex
        conn.client_is_speaking = True
        res = await play_music(conn, song_name=song_name, _direct_wrap=True)
        from plugins_func.register import Action
        detail = str(getattr(res, "result", "") or "")
        spoken = str(getattr(res, "response", "") or "")
        if getattr(res, "action", None) != Action.RECORD:
            conn.client_is_speaking = False
            conn.is_playing_music = False
            return web.json_response(
                {"ok": False, "action": "play", "song_name": song_name, "error": detail or "未找到可播歌曲"},
                status=404,
            )
        if spoken:
            asyncio.create_task(
                report_chat_event_async("assistant", f"[演示点歌] {spoken}", "灵枢智护", getattr(conn, "device_id", ""))
            )
        return web.json_response(
            {
                "ok": True,
                "action": "play",
                "song_name": song_name,
                "detail": detail,
                "spoken": spoken,
            }
        )
    except Exception as exc:
        conn.client_is_speaking = False
        conn.is_playing_music = False
        logger.exception("演示点歌触发失败")
        return web.json_response({"ok": False, "error": str(exc)}, status=500)
