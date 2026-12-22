from __future__ import annotations

import asyncio
import json
import time
from collections import deque
from collections.abc import AsyncIterator, Callable
from typing import Any


def sse(event: str, data: Any) -> bytes:
    """Один кадр SSE. JSON в одну строку: переводы строк внутри строк экранируются."""
    payload = json.dumps(data, ensure_ascii=False, separators=(",", ":"))
    return f"event: {event}\ndata: {payload}\n\n".encode()


PING_FRAME = sse("ping", {})


class Subscriber:
    """Один открытый стрим одного пользователя."""

    def __init__(
        self,
        *,
        max_frames: int = 2000,
        max_bytes: int = 1024 * 1024,
        ping_interval: float = 15.0,
        on_close: Callable[[Subscriber], None] | None = None,
    ) -> None:
        self._frames: deque[bytes] = deque()
        self._bytes = 0
        self._max_frames = max_frames
        self._max_bytes = max_bytes
        self._ping_interval = ping_interval
        self._on_close = on_close
        self._wake = asyncio.Event()
        self.dead = False  # оборвать сразу, остаток очереди не досылать
        self.closing = False  # досылать накопленное и закончить
        self.last_seen = time.monotonic()  # когда генератор последний раз «дышал»

    def push(self, frame: bytes) -> bool:
        """Поставить кадр в очередь. False — подписчик умер (в том числе от переполнения)."""
        if self.dead or self.closing:
            return not self.dead
        if len(self._frames) >= self._max_frames or self._bytes + len(frame) > self._max_bytes:
            self.kill()
            return False
        self._frames.append(frame)
        self._bytes += len(frame)
        self._wake.set()
        return True

    def kill(self) -> None:
        self.dead = True
        self._frames.clear()
        self._bytes = 0
        self._wake.set()

    def close(self) -> None:
        """Корректное завершение: всё накопленное будет отправлено, затем стрим закроется."""
        self.closing = True
        self._wake.set()

    def stale(self, now: float, limit: float) -> bool:
        return now - self.last_seen > limit

    async def stream(self) -> AsyncIterator[bytes]:
        """Тело ответа: кадры по мере появления, `ping` при тишине. Пачка кадров — одним куском."""
        try:
            while True:
                self.last_seen = time.monotonic()
                if self.dead:
                    return
                if self._frames:
                    chunk = b"".join(self._frames)
                    self._frames.clear()
                    self._bytes = 0
                    yield chunk
                    continue
                if self.closing:
                    return
                self._wake.clear()
                try:
                    await asyncio.wait_for(self._wake.wait(), self._ping_interval)
                except TimeoutError:
                    if not (self._frames or self.dead or self.closing):
                        yield PING_FRAME
        finally:
            self.dead = True
            self._frames.clear()
            self._bytes = 0
            if self._on_close is not None:
                self._on_close(self)
