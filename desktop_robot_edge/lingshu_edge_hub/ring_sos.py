"""指环 SOS 倒计时和通知状态。"""

from __future__ import annotations

import asyncio
import math
import time
from collections.abc import Awaitable, Callable
from dataclasses import asdict, dataclass
from typing import Any
from uuid import uuid4

from .state_store import utc_now_iso


@dataclass
class RingSosEvent:
    id: str
    note: str
    simulated: bool
    started_at: str
    status: str = "PENDING"


class RingSos:
    def __init__(
        self,
        publish: Callable[[dict[str, Any]], None],
        deliver: Callable[[RingSosEvent], Awaitable[str]] | None = None,
        *,
        countdown_sec: float = 10,
    ) -> None:
        self.publish = publish
        self.deliver = deliver
        self.countdown_sec = countdown_sec
        self.current: RingSosEvent | None = None
        self.deadline = 0.0
        self.timer: asyncio.Task[None] | None = None
        self.delivery: asyncio.Task[None] | None = None

    def snapshot(self) -> dict[str, Any]:
        if self.current is None:
            return {"status": "IDLE", "countdown_sec": 0}
        remaining = max(0, math.ceil(self.deadline - time.monotonic())) if self.current.status == "PENDING" else 0
        return {**asdict(self.current), "countdown_sec": remaining}

    def start(self, note: str, simulated: bool) -> bool:
        if self.current and self.current.status in ("PENDING", "SENDING"):
            if not self.current.simulated or simulated:
                return False
            # 实际触发可以接替正在倒计时的演示。
            if self.current.status == "SENDING":
                return False
            self._cancel_timer()
        event = RingSosEvent(uuid4().hex, note, simulated, utc_now_iso())
        self.current = event
        self.deadline = time.monotonic() + self.countdown_sec
        self.timer = asyncio.create_task(self._expire(event))
        self.publish(self.snapshot())
        return True

    def cancel(self, sos_id: str | None = None) -> bool:
        if not self._matches_pending(sos_id) or time.monotonic() >= self.deadline:
            return False
        self._cancel_timer()
        self.current.status = "CANCELLED"
        self.publish(self.snapshot())
        return True

    def confirm(self, sos_id: str | None = None) -> bool:
        if not self._matches_pending(sos_id):
            return False
        self._cancel_timer()
        self._begin_delivery(self.current)
        return True

    def _matches_pending(self, sos_id: str | None) -> bool:
        return self.current is not None and self.current.status == "PENDING" and (
            sos_id is None or self.current.id == sos_id
        )

    def _cancel_timer(self) -> None:
        if self.timer is not None:
            self.timer.cancel()
            self.timer = None

    async def _expire(self, event: RingSosEvent) -> None:
        await asyncio.sleep(max(0.0, self.deadline - time.monotonic()))
        if self.current is event and event.status == "PENDING":
            self.timer = None
            self._begin_delivery(event)

    def _begin_delivery(self, event: RingSosEvent) -> None:
        event.status = "SENDING"
        self.delivery = asyncio.create_task(self._deliver(event))
        self.publish(self.snapshot())

    async def _deliver(self, event: RingSosEvent) -> None:
        try:
            event.status = "LOCAL_ONLY" if event.simulated or self.deliver is None else await self.deliver(event)
        except Exception:
            event.status = "FAILED"
        self.publish(self.snapshot())

    async def close(self) -> None:
        tasks = [task for task in (self.timer, self.delivery) if task is not None]
        for task in tasks:
            task.cancel()
        await asyncio.gather(*tasks, return_exceptions=True)
        self.timer = self.delivery = None
        if self.current and self.current.status in ("PENDING", "SENDING"):
            self.current.status = "INTERRUPTED"
            self.publish(self.snapshot())
