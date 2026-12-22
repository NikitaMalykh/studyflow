from __future__ import annotations

import asyncio
import inspect
import json
import threading
import uuid
from typing import Any, Awaitable, Iterable

from .common import _END, Message
from .errors import _Cancelled
from .messages import _replayable_call


class _Completion:
    """Accumulates the deltas of one streamed completion."""

    def __init__(self) -> None:
        self.content: list[str] = []
        self.reasoning: list[str] = []
        self.finish_reason: str | None = None
        self.usage: Any = None
        self._calls: dict[int, dict[str, Any]] = {}

    def add_tool_deltas(self, deltas: Iterable[dict[str, Any]]) -> None:
        """Merge streamed tool-call fragments, keyed by call index."""
        for delta in deltas:
            index = delta.get("index")
            if index is None:
                index = self._index_without_hint(delta.get("id"))
            call = self._calls.setdefault(
                index,
                {"id": "", "type": "function", "function": {"name": "", "arguments": ""}},
            )
            call["id"] = call["id"] or delta.get("id") or ""
            function = delta.get("function") or {}
            call["function"]["name"] = call["function"]["name"] or function.get("name") or ""
            arguments = function.get("arguments") or ""
            if not isinstance(arguments, str):
                arguments = json.dumps(arguments, ensure_ascii=False)
            call["function"]["arguments"] += arguments

    def _index_without_hint(self, call_id: str | None) -> int:
        # Servers that leave out the index send whole calls: a new id is a new call.
        if not self._calls:
            return 0
        last = max(self._calls)
        if call_id and self._calls[last]["id"] and call_id != self._calls[last]["id"]:
            return last + 1
        return last

    def finish(self) -> list[dict[str, Any]]:
        """The tool calls in order, each with an id; arguments as streamed."""
        calls = [self._calls[index] for index in sorted(self._calls)]
        for call in calls:
            call["id"] = call["id"] or f"call_{uuid.uuid4().hex}"
        return calls

    def message(self, reasoning_field: str, *, with_tool_calls: bool = True) -> Message:
        message: Message = {"role": "assistant", "content": "".join(self.content)}
        if self.reasoning:
            message[reasoning_field] = "".join(self.reasoning)
        if with_tool_calls and self._calls:
            message["tool_calls"] = [_replayable_call(call) for call in self.finish()]
        return message


class _CancelWatcher:
    """Races awaitables against the caller's cancel event (asyncio or threading)."""

    def __init__(self, event: asyncio.Event | threading.Event | None) -> None:
        self._event = event
        self._watch: asyncio.Future[Any] | None = None

    async def race(self, awaitable: Awaitable[Any]) -> Any:
        if self._event is None:
            return await awaitable
        if self._watch is None:
            self._watch = asyncio.ensure_future(self._wait())
        task = asyncio.ensure_future(awaitable)
        try:
            await asyncio.wait({task, self._watch}, return_when=asyncio.FIRST_COMPLETED)
        except asyncio.CancelledError:
            await _cancel_and_wait(task)
            raise
        if task.done():
            return task.result()
        await _cancel_and_wait(task)
        raise _Cancelled

    async def _wait(self) -> None:
        if isinstance(self._event, asyncio.Event):
            await self._event.wait()
            return
        while not self._event.is_set():
            await asyncio.sleep(0.05)

    def close(self) -> None:
        if self._watch is not None:
            self._watch.cancel()


class _ThreadedStream:
    """Async view of a blocking SDK stream; each chunk is read in a worker thread."""

    def __init__(self, stream: Any) -> None:
        self._stream = stream
        self._chunks = iter(stream)

    def __aiter__(self) -> _ThreadedStream:
        return self

    async def __anext__(self) -> Any:
        chunk = await asyncio.to_thread(next, self._chunks, _END)
        if chunk is _END:
            raise StopAsyncIteration
        return chunk

    def close(self) -> None:
        close = getattr(self._stream, "close", None)
        if close is not None:
            close()


async def _cancel_and_wait(task: asyncio.Future[Any]) -> None:
    """Cancel `task` and let it unwind, without swallowing our own cancellation."""
    task.cancel()
    try:
        await task
    except asyncio.CancelledError:
        current = asyncio.current_task()
        if current is not None and current.cancelling():
            raise
    except Exception:
        pass


async def _settle() -> None:
    """Let tasks still pending on this loop finish, e.g. async generator finalizers."""
    await asyncio.sleep(0)
    current = asyncio.current_task()
    pending = [task for task in asyncio.all_tasks() if task is not current]
    if pending:
        await asyncio.wait(pending, timeout=1.0)


async def _next_or_end(iterator: Any) -> Any:
    try:
        return await anext(iterator)
    except StopAsyncIteration:
        return _END


async def _close_stream(chunks: Any, stream: Any) -> None:
    if chunks is not stream and hasattr(chunks, "aclose"):
        await chunks.aclose()
    close = getattr(stream, "close", None)
    if close is not None:
        result = close()
        if inspect.isawaitable(result):
            await result
