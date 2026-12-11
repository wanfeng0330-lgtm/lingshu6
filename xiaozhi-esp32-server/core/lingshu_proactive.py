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

import httpx

logger = logging.getLogger("xiaozhi.lingshu.proactive")
EDGE_HUB_URL = os.getenv("LINGSHU_EDGE_HUB_URL", "http://127.0.0.1:8002").rstrip("/")


class OnlineDeviceRegistry:
    """维护在线 ESP32-S3 桌面机器人连接表及 WebSocketServer 实例引用。"""

    def __init__(self) -> None:
        self._conns: dict[str, Any] = {}
        self.ws_server: Any = None

    def register(self, device_id: str | None, conn: Any) -> None:
        key = device_id or getattr(conn, "session_id", "unknown")
        self._conns[key] = conn
        logger.info("灵枢桌面端已在线注册 | device_id=%s (在线数=%d)", key, len(self._conns))

    def unregister(self, device_id: str | None, conn: Any | None = None) -> None:
        key = device_id or (getattr(conn, "session_id", None) if conn else None)
        if not key:
            return
        if conn is None or self._conns.get(key) is conn:
            self._conns.pop(key, None)

    def get(self, device_id: str | None = None) -> Any | None:
        if device_id and device_id in self._conns:
            return self._conns[device_id]
        return next(iter(self._conns.values()), None)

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
        async with httpx.AsyncClient(timeout=4.0, trust_env=False) as client:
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
        async with httpx.AsyncClient(timeout=3.0, trust_env=False) as client:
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
        async with httpx.AsyncClient(timeout=2.5, trust_env=False) as client:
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


async def send_proactive_to_conn(conn: Any, text: str, halo_mode: str = "warm_white") -> dict[str, Any]:
    """向在线 ESP32 ConnectionHandler 下发主动光环指令与 TTS 音频流。"""
    ws = getattr(conn, "websocket", None)
    if ws is None:
        return {"ok": False, "error": "连接对象缺少 websocket 句柄"}

    halo_frame = {"type": "lingshu_halo", "mode": halo_mode}
    emo = "shocked" if halo_mode == "red_flash" else ("happy" if halo_mode == "warm_white" else "neutral")
    try:
        await ws.send(json.dumps(halo_frame, ensure_ascii=False))
        await ws.send(json.dumps({"type": "llm", "emotion": emo, "text": ""}, ensure_ascii=False))
    except Exception as exc:
        logger.warning("发送光环/表情帧异常（忽略继续播报）: %s", exc)

    dialogue = getattr(conn, "dialogue", None)
    if dialogue is not None and hasattr(dialogue, "put"):
        try:
            from core.utils.dialogue import Message
            dialogue.put(Message(role="assistant", content=text))
        except Exception as exc:
            logger.warning("写入主动播报上下文失败（忽略）: %s", exc)

    asyncio.create_task(report_chat_event_async("assistant", f"[主动播报] {text}", "灵枢智护", getattr(conn, "device_id", "")))

    # 若 ESP32 刚刚被 UDP 从待命态唤醒建连，等待最多 4 秒让 ConnectionHandler 完成 TTS 组件初始化
    tts = getattr(conn, "tts", None)
    for _ in range(26):
        if tts is not None and hasattr(tts, "tts_text_queue"):
            break
        await asyncio.sleep(0.15)
        tts = getattr(conn, "tts", None)

    if tts is not None and hasattr(tts, "tts_text_queue"):
        from core.handle.sendAudioHandle import send_tts_message
        from core.providers.tts.dto.dto import ContentType, SentenceType, TTSMessageDTO

        sid = str(uuid.uuid4().hex)
        conn.sentence_id = sid
        conn.client_abort = False
        conn.client_is_speaking = True
        await send_tts_message(conn, "start")
        tts.tts_text_queue.put(
            TTSMessageDTO(sentence_id=sid, sentence_type=SentenceType.FIRST, content_type=ContentType.ACTION)
        )
        tts.tts_text_queue.put(
            TTSMessageDTO(sentence_id=sid, sentence_type=SentenceType.MIDDLE, content_type=ContentType.TEXT, content_detail=text)
        )
        tts.tts_text_queue.put(
            TTSMessageDTO(sentence_id=sid, sentence_type=SentenceType.LAST, content_type=ContentType.ACTION)
        )
        return {"ok": True, "mode": "tts_dto_v098", "sentence_id": sid, "text": text, "halo_mode": halo_mode}

    await ws.send(
        json.dumps(
            {"type": "tts", "state": "sentence_start", "text": text, "session_id": getattr(conn, "session_id", "")},
            ensure_ascii=False,
        )
    )
    return {"ok": True, "mode": "text_frame_fallback", "text": text, "halo_mode": halo_mode}


async def handle_proactive_speak(request: Any) -> Any:
    from aiohttp import web

    body = await request.json()
    device_id = body.get("device_id")
    text = (body.get("text") or "").strip()
    halo_mode = body.get("halo_mode", "warm_white")
    if not text:
        return web.json_response({"ok": False, "error": "text 不能为空"}, status=400)

    conn = device_registry.get(device_id)
    if conn is None:
        return web.json_response(
            {"ok": False, "error": f"目标设备不在线: {device_id}", "online_devices": device_registry.list_devices()},
            status=503,
        )

    res = await send_proactive_to_conn(conn, text=text, halo_mode=halo_mode)
    return web.json_response(res, status=200 if res.get("ok") else 500)


async def handle_list_devices(_request: Any) -> Any:
    from aiohttp import web

    devices = device_registry.list_devices()
    return web.json_response({"ok": True, "count": len(devices), "devices": devices})


async def handle_set_voice(request: Any) -> Any:
    from aiohttp import web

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
                vp_prov = getattr(conn, "voiceprint_provider", None)
                if vp_prov is not None:
                    if hasattr(vp_prov, "reload_config"):
                        vp_prov.reload_config(ws_server.config.get("voiceprint", {}))
                    else:
                        vp_prov.similarity_threshold = float(
                            ws_server.config.get("voiceprint", {}).get("similarity_threshold", vp_prov.similarity_threshold)
                        )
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
