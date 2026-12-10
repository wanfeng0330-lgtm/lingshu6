"""灵枢智护 · 实时 SSE (Server-Sent Events) 事件总线。

用于将以下事件毫秒级推送到所有打开的智控台浏览器页面：
- utterance       : ESP32-S3 刚刚说完一句语音（含文字、声纹结果、可试听 WAV 链接）
- chat            : 对话流新增消息（用户/助手）
- memory_added    : 对话自动抽取或手动写入了新长期记忆条目（控制台立刻高亮弹出！）
- voiceprint_upd  : 声纹名单更新
- settings_upd    : 提示词/声线/模型热更新完成
- rasc_upd        : 体征或 RASC 安全级别变化
"""

from __future__ import annotations

import asyncio
import json
from typing import Any, AsyncIterator


class ConsoleEventBus:
    def __init__(self) -> None:
        self._subscribers: set[asyncio.Queue[str]] = set()

    def publish(self, event_type: str, data: dict[str, Any]) -> None:
        payload = f"event: {event_type}\ndata: {json.dumps(data, ensure_ascii=False)}\n\n"
        dead: list[asyncio.Queue[str]] = []
        for q in list(self._subscribers):
            try:
                q.put_nowait(payload)
            except asyncio.QueueFull:
                try:
                    q.get_nowait()
                    q.put_nowait(payload)
                except Exception:
                    dead.append(q)
            except Exception:
                dead.append(q)
        for q in dead:
            self._subscribers.discard(q)

    async def subscribe(self) -> AsyncIterator[str]:
        q: asyncio.Queue[str] = asyncio.Queue(maxsize=100)
        self._subscribers.add(q)
        try:
            yield f"event: connected\ndata: {json.dumps({'ok': True})}\n\n"
            while True:
                try:
                    msg = await asyncio.wait_for(q.get(), timeout=20.0)
                    yield msg
                except asyncio.TimeoutError:
                    yield ": keepalive\n\n"
        finally:
            self._subscribers.discard(q)


event_bus = ConsoleEventBus()
