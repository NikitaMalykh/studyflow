"""Stream OpenAI-compatible chat as assistant deltas and tool results.

Parallel results may arrive out of order. The final chunk carries done_reason,
usage when available, total_duration in nanoseconds and replayable messages.
Each tool call has a result, even if the turn was interrupted."""

from __future__ import annotations

import asyncio
import contextlib
import copy
import inspect
import threading
import weakref
from datetime import datetime, timezone
from typing import Any, AsyncIterator, Callable, Iterable, Iterator
from urllib.parse import urlparse

from .common import (
    _END,
    _EXTRA_SAMPLING,
    _OPENAI_REASONING_MODEL,
    _PROFILES,
    _QWEN_MODEL,
    Approver,
    Chunk,
    Message,
    Reasoning,
    ToolRegistry,
    log,
)
from .messages import _normalize_message
from .schema import _normalize_registry, _resolve_schema, _strict_tool
from .streaming import _CancelWatcher, _next_or_end, _settle, _ThreadedStream
from .turn import _ToolTurn, _Turn


class LLM:
    """Streaming chat with automatic tool execution; see the module docstring."""

    Reasoning = Reasoning

    # Sampling sent for parameters the caller leaves as None, by profile and by
    # whether thinking is on. Other profiles get the server's own defaults.
    SAMPLING_DEFAULTS: dict[tuple[str, bool], dict[str, Any]] = {
        # Qwen3 model card recommendations.
        ("qwen_vllm", True): {"temperature": 0.6, "top_p": 0.95, "top_k": 20, "min_p": 0.0},
        ("qwen_vllm", False): {"temperature": 0.7, "top_p": 0.8, "top_k": 20, "min_p": 0.0},
        # gpt-oss model card recommendation; it always thinks.
        ("gpt_oss", True): {"temperature": 1.0, "top_p": 1.0},
        ("gpt_oss", False): {"temperature": 1.0, "top_p": 1.0},
    }

    def __init__(
        self,
        api: Any,
        modelid: str,
        *,
        reasoning_profile: str = "auto",
        reasoning_map: dict[Reasoning | str, Any] | None = None,
        reasoning_field: str = "reasoning_content",
        include_usage: bool = True,
    ) -> None:
        """Wrap a streaming chat client. Blocking clients run in worker threads.

        The profile sets sampling defaults and maps reasoning levels to request parameters.
        reasoning_map overrides individual levels. Set reasoning_field to the provider's
        history key and disable include_usage if the server rejects stream options."""
        if reasoning_profile != "auto" and reasoning_profile not in _PROFILES:
            raise ValueError(
                f"Unknown reasoning_profile {reasoning_profile!r}; use 'auto' or one of {', '.join(_PROFILES)}"
            )
        self.api = api
        self.modelid = modelid
        self._reasoning_field = reasoning_field
        self._include_usage = include_usage
        self._reasoning_map = {_to_reasoning(level): value for level, value in (reasoning_map or {}).items()}
        self._reasoning_profile = _detect_profile(modelid) if reasoning_profile == "auto" else reasoning_profile
        self._deepseek_api = _api_host(api).endswith("deepseek.com")
        self._loops = threading.local()

    async def aprocess(
        self,
        chat: Iterable[Message],
        reasoning: Reasoning | str = Reasoning.OFF,
        *,
        temperature: float | None = None,
        top_p: float | None = None,
        top_k: int | None = None,
        min_p: float | None = None,
        repetition_penalty: float | None = None,
        presence_penalty: float | None = None,
        frequency_penalty: float | None = None,
        max_tokens: int | None = None,
        stop: str | list[str] | None = None,
        tool_registry: ToolRegistry | Iterable[Callable[..., Any]] | None = None,
        tool_schema: list[dict[str, Any]] | None = None,
        max_tool_rounds: int | None = 32,
        parallel_tools: bool = True,
        tool_timeout: float | None = 300.0,
        max_tool_output: int | None = 30_000,
        approve: Approver | None = None,
        guard: Approver | None = None,
        unknown_tool: Callable[[str, dict[str, Any]], Any] | None = None,
        keep_images: int | None = None,
        cancel: asyncio.Event | threading.Event | None = None,
    ) -> AsyncIterator[Chunk]:
        """Stream a turn without mutating chat. Append the final chunk's messages to replay it.

        Calls require guard approval, even with an unknown_tool handler. The guard sees
        history before the current round and checks each call separately. Disable
        parallel_tools for dependent edits. A timeout discards a sync tool's result
        but cannot stop its thread. keep_images limits requests, preserving history.

        At the round limit the model gets one last request without tools. EndTurn
        finishes the current round. Cancellation and errors preserve partial output
        in the final chunk. Check done_reason before saving it."""
        turn = _Turn(
            self,
            watcher=_CancelWatcher(cancel),
            max_tool_rounds=max_tool_rounds,
            parallel_tools=parallel_tools,
            tool_timeout=tool_timeout,
            max_tool_output=max_tool_output,
            approve=approve,
            guard=guard,
            unknown_tool=unknown_tool,
            keep_images=keep_images,
        )
        try:
            turn.tools = _normalize_registry(tool_registry)
            turn.request = self._build_request(
                reasoning=_to_reasoning(reasoning),
                sampling={
                    "temperature": temperature,
                    "top_p": top_p,
                    "top_k": top_k,
                    "min_p": min_p,
                    "repetition_penalty": repetition_penalty,
                    "presence_penalty": presence_penalty,
                    "frequency_penalty": frequency_penalty,
                    "max_tokens": max_tokens,
                    "stop": stop,
                },
                tools=_resolve_schema(turn.tools, tool_schema),
            )
            turn.history = [
                _normalize_message(message=message, reasoning_field=self._reasoning_field) for message in chat
            ]
            async with contextlib.aclosing(turn.run()) as chunks:
                async for chunk in chunks:
                    yield chunk
        except Exception as exc:
            log.exception("LLM turn failed")
            yield turn.final("error", error={"type": type(exc).__name__, "message": str(exc)})
        finally:
            turn.watcher.close()

    def process(
        self, chat: Iterable[Message], reasoning: Reasoning | str = Reasoning.OFF, **options: Any
    ) -> Iterator[Chunk]:
        """Blocking twin of `aprocess()`: same arguments, same chunks.

        For scripts and worker threads, with an `openai.OpenAI` client (an
        `AsyncOpenAI` one works too, but its connections then live on this
        thread's private loop). Inside a running event loop it raises, because
        blocking there would stall the loop. Pass `cancel` as a
        `threading.Event` to stop the turn from another thread.
        """
        try:
            asyncio.get_running_loop()
        except RuntimeError:
            pass
        else:
            raise RuntimeError(
                "LLM.process() would block the running event loop; use `async for chunk in llm.aprocess(...)` instead"
            )
        # One loop per thread for the LLM's lifetime: an async client's
        # connection pool must not outlive the loop it was used on.
        loop = getattr(self._loops, "loop", None)
        if loop is None or loop.is_closed():
            loop = self._loops.loop = asyncio.new_event_loop()
            weakref.finalize(self, loop.close)
        chunks = self.aprocess(chat, reasoning, **options)
        try:
            while (chunk := loop.run_until_complete(_next_or_end(chunks))) is not _END:
                yield chunk
        finally:
            loop.run_until_complete(chunks.aclose())
            loop.run_until_complete(_settle())

    async def aprocess_tool(
        self,
        chat: Iterable[Message],
        reasoning: Reasoning | str = Reasoning.OFF,
        *,
        temperature: float | None = None,
        top_p: float | None = None,
        top_k: int | None = None,
        min_p: float | None = None,
        repetition_penalty: float | None = None,
        presence_penalty: float | None = None,
        frequency_penalty: float | None = None,
        max_tokens: int | None = None,
        stop: str | list[str] | None = None,
        tool_registry: ToolRegistry | Iterable[Callable[..., Any]] | None = None,
        tool_schema: list[dict[str, Any]] | None = None,
        tool_name: str | None = None,
        attempts: int = 3,
        strict: bool = True,
        max_blank_tokens: int | None = 64,
        parallel_tools: bool = True,
        tool_timeout: float | None = 300.0,
        max_tool_output: int | None = 30_000,
        approve: Approver | None = None,
        guard: Approver | None = None,
        keep_images: int | None = None,
        cancel: asyncio.Event | threading.Event | None = None,
    ) -> AsyncIterator[Chunk]:
        """Require a tool call, execute every call in the reply and stop without a follow-up.

        For a specific tool, offer only that tool with tool_choice="required" to avoid
        SGLang loops. A reply can still contain multiple calls. Strict schemas require
        all properties and additionalProperties=false on OpenAI.

        Retry missing, truncated or whitespace-looping calls up to attempts. Deltas from
        discarded replies may already have streamed but are excluded from messages.
        The final reason tool_calls covers rejected and failed calls too. Exhausted
        retries yield no_tool_call or length."""
        turn = _ToolTurn(
            self,
            attempts=attempts,
            max_blank_tokens=max_blank_tokens,
            watcher=_CancelWatcher(cancel),
            max_tool_rounds=1,
            parallel_tools=parallel_tools,
            tool_timeout=tool_timeout,
            max_tool_output=max_tool_output,
            approve=approve,
            guard=guard,
            keep_images=keep_images,
        )
        try:
            if attempts < 1:
                raise ValueError("attempts must be at least 1")
            if max_blank_tokens is not None and max_blank_tokens < 1:
                raise ValueError("max_blank_tokens must be at least 1 or None")
            turn.tools = _normalize_registry(tool_registry)
            tools = _resolve_schema(turn.tools, tool_schema)
            if tool_name is not None:
                tools = [entry for entry in tools if (entry.get("function") or {}).get("name") == tool_name]
                if not tools:
                    raise ValueError(f"Tool '{tool_name}' is not among the tools offered")
                turn.tools = {name: handler for name, handler in turn.tools.items() if name == tool_name}
            if not tools:
                raise ValueError("aprocess_tool() needs at least one tool to call")
            turn.request = self._build_request(
                reasoning=_to_reasoning(reasoning),
                sampling={
                    "temperature": temperature,
                    "top_p": top_p,
                    "top_k": top_k,
                    "min_p": min_p,
                    "repetition_penalty": repetition_penalty,
                    "presence_penalty": presence_penalty,
                    "frequency_penalty": frequency_penalty,
                    "max_tokens": max_tokens,
                    "stop": stop,
                },
                tools=[_strict_tool(entry) for entry in tools] if strict else tools,
            )
            turn.request["tool_choice"] = "required"
            if max_blank_tokens is not None and self._reasoning_profile != "native_openai":
                turn.request["logprobs"] = True
            turn.history = [
                _normalize_message(message=message, reasoning_field=self._reasoning_field) for message in chat
            ]
            async with contextlib.aclosing(turn.run()) as chunks:
                async for chunk in chunks:
                    yield chunk
        except Exception as exc:
            log.exception("LLM tool turn failed")
            yield turn.final("error", error={"type": type(exc).__name__, "message": str(exc)})
        finally:
            turn.watcher.close()

    def process_tool(
        self, chat: Iterable[Message], reasoning: Reasoning | str = Reasoning.OFF, **options: Any
    ) -> Iterator[Chunk]:
        """Blocking twin of `aprocess_tool()`: same arguments, same chunks; see `process()`."""
        try:
            asyncio.get_running_loop()
        except RuntimeError:
            pass
        else:
            raise RuntimeError(
                "LLM.process_tool() would block the running event loop; "
                "use `async for chunk in llm.aprocess_tool(...)` instead"
            )
        loop = getattr(self._loops, "loop", None)
        if loop is None or loop.is_closed():
            loop = self._loops.loop = asyncio.new_event_loop()
            weakref.finalize(self, loop.close)
        chunks = self.aprocess_tool(chat, reasoning, **options)
        try:
            while (chunk := loop.run_until_complete(_next_or_end(chunks))) is not _END:
                yield chunk
        finally:
            loop.run_until_complete(chunks.aclose())
            loop.run_until_complete(_settle())

    async def _open_stream(self, request: dict[str, Any], watcher: _CancelWatcher) -> Any:
        create = self.api.chat.completions.create
        if inspect.iscoroutinefunction(inspect.unwrap(create)):
            return await watcher.race(create(**request))

        abandoned = threading.Event()

        def open_blocking() -> Any:
            stream = create(**request)
            if abandoned.is_set():  # cancelled while the request was in flight
                stream.close()
            return stream

        try:
            return _ThreadedStream(await watcher.race(asyncio.to_thread(open_blocking)))
        except BaseException:
            abandoned.set()
            raise

    def _build_request(
        self,
        *,
        reasoning: Reasoning,
        sampling: dict[str, Any],
        tools: list[dict[str, Any]],
    ) -> dict[str, Any]:
        profile = self._reasoning_profile
        defaults = self.SAMPLING_DEFAULTS.get((profile, reasoning != Reasoning.OFF), {})
        values = {**defaults, **{k: v for k, v in sampling.items() if v is not None}}

        request: dict[str, Any] = {"model": self.modelid, "stream": True}
        if self._include_usage:
            request["stream_options"] = {"include_usage": True}
        extra_body: dict[str, Any] = {}
        for key, value in values.items():
            if key in _EXTRA_SAMPLING:
                if profile == "native_openai":
                    log.warning("%s is not an OpenAI API parameter; not sent", key)
                else:
                    extra_body[key] = value
            elif key == "max_tokens" and profile == "native_openai":
                # OpenAI reasoning models reject max_tokens.
                request["max_completion_tokens"] = value
            else:
                request[key] = value
        if tools:
            request["tools"] = tools
            request["tool_choice"] = "auto"

        reasoning_params = self._reasoning_params(reasoning)
        extra_body.update(reasoning_params.pop("extra_body", {}))
        request.update(reasoning_params)
        if extra_body:
            request["extra_body"] = extra_body
        return request

    def _reasoning_params(self, reasoning: Reasoning) -> dict[str, Any]:
        if reasoning in self._reasoning_map:
            mapped = self._reasoning_map[reasoning]
            if isinstance(mapped, dict):
                return copy.deepcopy(mapped)
            return {"reasoning_effort": str(mapped)}

        enabled = reasoning != Reasoning.OFF
        profile = self._reasoning_profile
        if profile == "native_openai":
            return {"reasoning_effort": reasoning.value} if enabled else {}
        if profile == "gpt_oss":
            # gpt-oss cannot stop thinking; OFF asks for the least of it.
            return {"reasoning_effort": reasoning.value if enabled else Reasoning.LOW.value}
        if profile == "qwen_vllm":
            # enable_thinking is the Qwen template switch; reasoning_effort only
            # matters to servers and templates that grade the thinking budget.
            params: dict[str, Any] = {"extra_body": {"chat_template_kwargs": {"enable_thinking": enabled}}}
            if enabled:
                params["reasoning_effort"] = reasoning.value
            return params
        if profile == "deepseek":
            if self._deepseek_api:
                # The DeepSeek API thinks by default; it has to be turned off.
                return {"extra_body": {"thinking": {"type": "enabled" if enabled else "disabled"}}}
            # Self-hosted DeepSeek V3.x: the chat template switch (vLLM, SGLang).
            return {"extra_body": {"chat_template_kwargs": {"thinking": enabled}}}
        return {}

    def _chunk(self, message: Message, *, done: bool = False) -> Chunk:
        return {
            "model": self.modelid,
            "created_at": datetime.now(timezone.utc).isoformat(),
            "message": message,
            "done": done,
        }


def _to_reasoning(value: Reasoning | str) -> Reasoning:
    if isinstance(value, Reasoning):
        return value
    try:
        return Reasoning(str(value).lower())
    except ValueError:
        levels = ", ".join(level.value for level in Reasoning)
        raise ValueError(f"Unknown reasoning level {value!r}; use one of {levels}") from None


def _detect_profile(modelid: str) -> str:
    model = modelid.lower()
    if _OPENAI_REASONING_MODEL.search(model):
        return "native_openai"
    if "gpt-oss" in model:
        return "gpt_oss"
    if "deepseek" in model:
        # R1 and its distills always think; there is nothing to switch.
        return "none" if "deepseek-r1" in model else "deepseek"
    if _QWEN_MODEL.search(model):
        return "qwen_vllm"
    return "none"


def _api_host(api: Any) -> str:
    try:
        return urlparse(str(getattr(api, "base_url", "") or "")).hostname or ""
    except ValueError:
        return ""
