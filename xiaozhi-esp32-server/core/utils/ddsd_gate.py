"""灵枢智护 · 多模态传感器上下文与指向性模式辅助模块 (DDSD Helpers)。

供 `intent_llm` 统一语义路由调用，零硬编码关键词表：
- get_ddsd_mode(conn): 读取实时防插嘴模式 (off / standard / strict)
- compute_pcm_rms(pcm_bytes): <0.5ms 计算 16kHz PCM 音量能量 (RMS)
- get_cached_radar_hint(): 3 秒 TTL 读取 :8002 LD2410C 毫米波雷达在线/人在/距离状态
"""

from __future__ import annotations

import array
import math
import os
import time
from typing import Any

import httpx

EDGE_HUB_URL = os.getenv("LINGSHU_EDGE_HUB_URL", "http://127.0.0.1:8002").rstrip("/")
VALID_DDSD_MODES = frozenset({"off", "standard", "strict"})

_RADAR_CACHE: dict[str, Any] = {"ts": 0.0, "data": {"online": False}}
_HTTP_CLIENT: httpx.AsyncClient | None = None


def get_ddsd_mode(conn: Any) -> str:
    cfg = getattr(conn, "config", None) or {}
    mode = str((cfg.get("ddsd") or {}).get("mode", "standard")).strip().lower()
    return mode if mode in VALID_DDSD_MODES else "standard"


def compute_pcm_rms(pcm_bytes: bytes) -> int:
    """快速计算 16kHz 16-bit PCM 均方根音量（<0.5ms）。"""
    if not pcm_bytes or len(pcm_bytes) < 4:
        return 0
    usable = len(pcm_bytes) - (len(pcm_bytes) % 2)
    samples = array.array("h")
    samples.frombytes(pcm_bytes[:usable])
    n = len(samples)
    if n == 0:
        return 0
    step = 2 if n > 16000 else 1
    view = samples[::step]
    sq_sum = sum(s * s for s in view)
    return int(math.sqrt(sq_sum / max(1, len(view))))


def _get_http_client() -> httpx.AsyncClient:
    global _HTTP_CLIENT
    if _HTTP_CLIENT is None or _HTTP_CLIENT.is_closed:
        _HTTP_CLIENT = httpx.AsyncClient(timeout=1.0, trust_env=False)
    return _HTTP_CLIENT


async def get_cached_radar_hint() -> dict[str, Any]:
    """带 3 秒本地缓存的毫米波雷达在线与距离感知。"""
    now = time.monotonic()
    if now - float(_RADAR_CACHE["ts"]) < 3.0:
        return _RADAR_CACHE["data"]
    try:
        resp = await _get_http_client().get(
            f"{EDGE_HUB_URL}/api/vitals/latest", timeout=0.45,
            headers={"Authorization": f"Bearer {token}"} if (token := os.getenv("LINGSHU_SERVICE_TOKEN")) else {},
        )
        if resp.status_code == 200:
            radar = resp.json().get("radar") or {"online": False}
            _RADAR_CACHE["ts"] = now
            _RADAR_CACHE["data"] = radar
            return radar
    except Exception:
        pass
    _RADAR_CACHE["ts"] = now
    return _RADAR_CACHE["data"]
