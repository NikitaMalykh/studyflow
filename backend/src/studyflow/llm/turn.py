from __future__ import annotations

import asyncio
import contextlib
import functools
import time
from typing import TYPE_CHECKING, Any, AsyncIterator, Callable, Iterable

from .common import (
    _DECLINED,
    _END,
    _GUARD_DECLINED,
    _NO_GUARD,
    _STUB_BLANK_LOOP,
    _STUB_CANCELLED,
    _STUB_FAILED,
    _STUB_TOOL_LIMIT,
    _STUB_TRUNCATED,
    _TOOL_ATTR,
    _TOOL_LIMIT_STEERING,
    _TOOL_REQUIRED_STEERING,
    Approver,
    Chunk,
    Message,
    ToolRegistry,
    log,
)
from .errors import EndTurn, ToolError, _BlankLoop, _Cancelled
from .messages import _answer_open_calls, _chat_entry, _error_json, _limit_images, _reasoning_text, _tool_message
from .streaming import _CancelWatcher, _close_stream, _Completion, _next_or_end
from .tools import (
    _bind_arguments,
    _call,
    _call_unknown,
    _display_tool_call,
    _noted_output,
    _parse_arguments,
    _tool_output,
    _ToolJob,
    _truncate,
)
from .usage import _Usage

if TYPE_CHECKING:
    from .engine import LLM


class _Turn:
    """One `aprocess()` call: its request, the messages it produced, its token counts."""

    def __init__(
        self,
        llm: LLM,
        *,
        watcher: _CancelWatcher,
        max_tool_rounds: int | None,
        parallel_tools: bool,
        tool_timeout: float | None,
        max_tool_output: int | None,
        approve: Approver | None,
        guard: Approver | None,
        keep_images: int | None = None,
        unknown_tool: Callable[[str, dict[str, Any]], Any] | None = None,
    ) -> None:
        self.llm = llm
        self.watcher = watcher
        self.max_tool_rounds = max_tool_rounds
        self.parallel_tools = parallel_tools
        self.tool_timeout = tool_timeout
        self.max_tool_output = max_tool_output
        self.approve = approve
        self.guard = guard
        self.keep_images = keep_images
        self.unknown_tool = unknown_tool
        self.ended = False  # a tool raised EndTurn in the round that just ran
        self.request: dict[str, Any] = {}
        self.history: list[Message] = []
        self.tools: ToolRegistry = {}
        self.new_messages: list[Message] = []
        self.usage = _Usage()
        self.started = time.monotonic()

    async def run(self) -> AsyncIterator[Chunk]:
        rounds_done = 0
        while True:
            capped = self.max_tool_rounds is not None and rounds_done >= self.max_tool_rounds
            request = self._request(offer_tools=not capped, steer=capped and rounds_done > 0)
            completion = _Completion()
            try:
                async with contextlib.aclosing(self._stream(request, completion)) as chunks:
                    async for chunk in chunks:
                        yield chunk
            except _Cancelled:
                if completion.content or completion.reasoning:
                    self.new_messages.append(completion.message(self.llm._reasoning_field, with_tool_calls=False))
                yield self.final("cancelled")
                return

            self.usage.add(completion.usage)
            calls = completion.finish()
            self.new_messages.append(completion.message(self.llm._reasoning_field))
            if not calls:
                hit_cap = capped and rounds_done > 0
                yield self.final("tool_rounds_exceeded" if hit_cap else completion.finish_reason or "stop")
                return

            yield self.llm._chunk(
                {
                    "role": "assistant",
                    "content": "",
                    "tool_calls": [_display_tool_call(call) for call in calls],
                }
            )
            if completion.finish_reason == "length":
                # Arguments cut off mid-way; a half-written call must not run.
                for chunk in self._stub_calls(calls, _STUB_TRUNCATED):
                    yield chunk
                yield self.final("length")
                return
            if capped:
                # Servers that force the tool parser can call tools even when
                # none are offered.
                for chunk in self._stub_calls(calls, _STUB_TOOL_LIMIT):
                    yield chunk
                yield self.final("tool_rounds_exceeded")
                return

            try:
                async with contextlib.aclosing(self._run_tools(calls)) as chunks:
                    async for chunk in chunks:
                        yield chunk
            except _Cancelled:
                yield self.final("cancelled")
                return
            rounds_done += 1
            if self.ended:
                yield self.final("tool_ended")
                return

    def final(self, done_reason: str, *, error: dict[str, str] | None = None) -> Chunk:
        _answer_open_calls(
            self.new_messages,
            _STUB_CANCELLED if done_reason == "cancelled" else _STUB_FAILED,
        )
        chunk = self.llm._chunk({"role": "assistant", "content": ""}, done=True)
        chunk["done_reason"] = done_reason
        chunk["total_duration"] = int((time.monotonic() - self.started) * 1e9)
        if self.usage.reported:
            chunk["prompt_eval_count"] = self.usage.prompt_tokens
            chunk["eval_count"] = self.usage.completion_tokens
            chunk["usage"] = self.usage.summary()
        chunk["messages"] = self.new_messages
        if error is not None:
            chunk["error"] = error
        log.debug("turn done: %s", done_reason)
        return chunk

    def _request(self, *, offer_tools: bool, steer: bool) -> dict[str, Any]:
        request = dict(self.request)
        if not offer_tools:
            request.pop("tools", None)
            request.pop("tool_choice", None)
        messages = [*self.history, *self.new_messages]
        if self.keep_images is not None:
            messages = _limit_images(messages, self.keep_images)
        if steer:
            # Sent but not recorded: the messages handed back stay the
            # conversation the client already has.
            messages.append({"role": "user", "content": _TOOL_LIMIT_STEERING})
        request["messages"] = messages
        return request

    async def _stream(self, request: dict[str, Any], completion: _Completion) -> AsyncIterator[Chunk]:
        """Yield the deltas of one completion, collecting them into `completion`."""
        log.debug(
            "request: %d messages, %d tools",
            len(request["messages"]),
            len(request.get("tools", ())),
        )
        stream = await self.llm._open_stream(request, self.watcher)
        chunks = aiter(stream)
        try:
            while (raw := await self.watcher.race(_next_or_end(chunks))) is not _END:
                completion.usage = getattr(raw, "usage", None) or completion.usage
                if not raw.choices:  # the usage chunk has none
                    continue
                choice = raw.choices[0]
                self._check_choice(choice)
                completion.finish_reason = choice.finish_reason or completion.finish_reason
                if choice.delta is None:
                    continue
                # model_dump keeps the non-standard reasoning field of the delta.
                delta = choice.delta.model_dump()

                reasoning_text = _reasoning_text(delta)
                if reasoning_text:
                    completion.reasoning.append(reasoning_text)
                    yield self.llm._chunk({"role": "assistant", "content": "", "reasoning": reasoning_text})
                if delta.get("content"):
                    completion.content.append(delta["content"])
                    yield self.llm._chunk({"role": "assistant", "content": delta["content"]})
                completion.add_tool_deltas(delta.get("tool_calls") or [])
        finally:
            await _close_stream(chunks, stream)

    def _check_choice(self, choice: Any) -> None:
        """Look at each streamed choice before it is collected; raising stops the stream."""

    async def _run_tools(self, calls: list[dict[str, Any]]) -> AsyncIterator[Chunk]:
        """Run one round of tool calls, yielding each result as it arrives."""
        jobs = [self._prepare(call) for call in calls]
        try:
            # Approvals go one at a time, in call order, before anything runs.
            round_ids = [job.call_id for job in jobs]
            for job in jobs:
                if job.output is None and self.approve is not None:
                    await self._ask_approval(job)
                if job.output is None:
                    await self._ask_guard(job, round_ids)
                if job.output is not None:
                    yield self._tool_chunk(job)
            runnable = [job for job in jobs if job.output is None]
            if self.parallel_tools and len(runnable) > 1:
                async with contextlib.aclosing(self._execute_concurrently(runnable)) as finished:
                    async for job in finished:
                        yield self._tool_chunk(job)
            else:
                for job in runnable:
                    job.output, job.images = await self.watcher.race(self._call_tool(job))
                    yield self._tool_chunk(job)
        finally:
            self._record(jobs)

    def _prepare(self, call: dict[str, Any]) -> _ToolJob:
        job = _ToolJob(
            call_id=call["id"],
            name=call["function"]["name"],
            raw_arguments=call["function"]["arguments"],
        )
        try:
            arguments = _parse_arguments(job.raw_arguments)
            handler = self.tools.get(job.name)
            if handler is None and self.unknown_tool is not None:
                handler = functools.partial(_call_unknown, self.unknown_tool, job.name)
            if handler is None:
                raise LookupError(f"Tool '{job.name}' not found; available: {', '.join(self.tools) or 'none'}")
            job.handler = handler
            job.arguments = _bind_arguments(handler, arguments)
            spec = getattr(handler, _TOOL_ATTR, None)
            job.timeout = spec.timeout if spec is not None and spec.timeout is not None else self.tool_timeout
        except Exception as exc:
            job.output = _error_json(f"{type(exc).__name__}: {exc}")
        return job

    async def _ask_approval(self, job: _ToolJob) -> None:
        public = {"id": job.call_id, "name": job.name, "arguments": job.arguments}
        try:
            decision = await self.watcher.race(_call(self.approve, public))
        except _Cancelled:
            raise
        except Exception as exc:
            job.output = _error_json(f"Approval failed: {type(exc).__name__}: {exc}")
            return
        if isinstance(decision, str):
            job.output = _error_json(decision or _DECLINED)
        elif not decision:
            job.output = _error_json(_DECLINED)
        if job.output is not None:
            log.info("tool %s: declined", job.name)

    async def _ask_guard(self, job: _ToolJob, pending: Iterable[str] = ()) -> None:
        """Put one prepared call to the guard; a rejection fills job.output.

        The guard's `chat` field takes the whole chat the agent has so far, so a
        verifier can judge what the agent made of the answers it already had.
        The round under review is left out of it: the chat ends where the call
        being vetted begins, and a guard that saw the call in its past would veto
        a call for being the call it is.
        """
        if self.guard is None:
            job.output = _error_json(_NO_GUARD)
            log.info("tool %s: rejected (no guard)", job.name)
            return
        public = {"id": job.call_id, "name": job.name, "arguments": job.arguments}
        slice_ = self._guard_slice(pending)
        with contextlib.suppress(AttributeError, TypeError):  # a guard with no such field
            self.guard.chat = slice_
        try:
            decision = await self.watcher.race(_call(self.guard, public))
        except _Cancelled:
            raise
        except Exception as exc:
            job.output = _error_json(f"Guard failed: {type(exc).__name__}: {exc}")
            return
        note = ""
        if isinstance(decision, dict):
            note = str(decision.get("verdict") or decision.get("reason") or "")
            decision = bool(decision.get("accept"))
        if isinstance(decision, str):
            job.output = _error_json(decision or _GUARD_DECLINED)
        elif not decision:
            job.output = _error_json(note or _GUARD_DECLINED)
        elif note:
            job.note = note  # accepted: the verdict goes to the model with the result
        if job.output is not None:
            log.info("tool %s: rejected by guard", job.name)

    def _guard_slice(self, pending: Iterable[str] = ()) -> list[Message]:
        """The chat a guard is shown: all of it, up to the round being vetted.

        Nothing is cut off the front: the system messages, the user's messages
        and every earlier round with its thinking and tool results go over. How
        much of it a verifier or a manager reads is their own `context_messages`.
        `pending` names the calls of the round being vetted, and they are struck
        out of the chat: nothing of it has an answer yet, and a guard is better
        off reading a past that ended. The chat goes over as messages; the
        verifier renders them into text itself.
        """
        skip = set(pending)
        entries = []
        for message in [*self.history, *self.new_messages]:
            calls = message.get("tool_calls")
            if skip and calls:
                message = {
                    **message,
                    "tool_calls": [call for call in calls if call.get("id") not in skip],
                }
            entries.append(_chat_entry(message, reasoning_field=self.llm._reasoning_field))
        return entries

    async def _execute_concurrently(self, jobs: list[_ToolJob]) -> AsyncIterator[_ToolJob]:
        tasks = {asyncio.ensure_future(self._call_tool(job)): job for job in jobs}
        pending = set(tasks)
        try:
            while pending:
                done, pending = await self.watcher.race(asyncio.wait(pending, return_when=asyncio.FIRST_COMPLETED))
                for task in done:
                    job = tasks[task]
                    job.output, job.images = task.result()
                    yield job
        finally:
            for task in pending:
                task.cancel()

    async def _call_tool(self, job: _ToolJob) -> tuple[str, list[dict[str, Any]]]:
        """Run one call; every failure becomes an {"error": ...} result for the model."""
        started = time.monotonic()
        deadline = asyncio.timeout(job.timeout)
        images: list[dict[str, Any]] = []
        try:
            async with deadline:
                result = await _call(job.handler, **job.arguments)
        except EndTurn as exc:
            self.ended = True
            result = str(exc) or "done"
            log.info("tool %s: ended the turn in %.2f s", job.name, time.monotonic() - started)
            output, images = _tool_output(result, self.max_tool_output)
            return output, images
        except Exception as exc:
            if isinstance(exc, TimeoutError) and deadline.expired():
                status, text = "timeout", f"Timed out after {job.timeout:g} s"
            elif isinstance(exc, ToolError):
                status, text = "error", str(exc)
            else:
                status, text = "error", f"{type(exc).__name__}: {exc}"
            output = _error_json(_truncate(text, self.max_tool_output))
        else:
            status = "ok"
            output, images = _tool_output(result, self.max_tool_output)
        log.info("tool %s: %s in %.2f s", job.name, status, time.monotonic() - started)
        return output, images

    def _tool_chunk(self, job: _ToolJob) -> Chunk:
        return self.llm._chunk(
            {
                "role": "tool",
                "tool_call_id": job.call_id,
                "name": job.name,
                "content": _noted_output(job),
            }
        )

    def _record(self, jobs: list[_ToolJob]) -> None:
        """Append finished results in call order, then one user message with their images.

        OpenAI accepts only text in tool messages, so images go right after the
        round's tool results; unfinished calls are answered later by
        `_answer_open_calls`, which inserts before that user message.
        """
        images: list[dict[str, Any]] = []
        for job in jobs:
            if job.output is None:
                continue
            self.new_messages.append(_tool_message(job.call_id, _noted_output(job)))
            if job.images:
                images.append({"type": "text", "text": f"Images from {job.name} ({job.call_id}):"})
                images.extend(job.images)
        if images:
            self.new_messages.append({"role": "user", "content": images})

    def _stub_calls(self, calls: list[dict[str, Any]], text: str) -> list[Chunk]:
        """Answer calls that will not run, so the history stays replayable."""
        chunks = []
        for call in calls:
            content = _error_json(text)
            self.new_messages.append(_tool_message(call["id"], content))
            chunks.append(
                self.llm._chunk(
                    {
                        "role": "tool",
                        "tool_call_id": call["id"],
                        "name": call["function"]["name"],
                        "content": content,
                    }
                )
            )
        return chunks


class _ToolTurn(_Turn):
    """One `aprocess_tool()` call: one reply that has to call a tool, then the results of its calls."""

    def __init__(self, llm: LLM, *, attempts: int, max_blank_tokens: int | None, **options: Any) -> None:
        super().__init__(llm, **options)
        self.attempts = attempts
        self.max_blank_tokens = max_blank_tokens
        self.blank_tokens = 0  # whitespace-only tokens in a row in the current reply

    async def run(self) -> AsyncIterator[Chunk]:
        steer = False
        for attempt in range(1, self.attempts + 1):
            request = self._request(offer_tools=True, steer=False)
            if steer:
                # Sent but not recorded, as the tool limit steering is.
                request["messages"].append({"role": "user", "content": _TOOL_REQUIRED_STEERING})
            completion = _Completion()
            self.blank_tokens = 0
            cut_off = None  # why the reply's call is incomplete, as its stub says
            try:
                async with contextlib.aclosing(self._stream(request, completion)) as chunks:
                    async for chunk in chunks:
                        yield chunk
            except _Cancelled:
                if completion.content or completion.reasoning:
                    self.new_messages.append(completion.message(self.llm._reasoning_field, with_tool_calls=False))
                yield self.final("cancelled")
                return
            except _BlankLoop:
                # The stream is closed by now, which stops the server generating.
                log.warning("reply %d of %d kept writing whitespace; stopped it", attempt, self.attempts)
                cut_off = _STUB_BLANK_LOOP

            self.usage.add(completion.usage)
            calls = completion.finish()
            if completion.finish_reason == "length":
                cut_off = _STUB_TRUNCATED
            if calls and cut_off is None:
                break
            if attempt < self.attempts:
                log.warning("reply %d of %d has no complete tool call; asking again", attempt, self.attempts)
            steer = not calls

        self.new_messages.append(completion.message(self.llm._reasoning_field))
        if not calls:
            yield self.final("length" if cut_off else "no_tool_call")
            return

        yield self.llm._chunk(
            {
                "role": "assistant",
                "content": "",
                "tool_calls": [_display_tool_call(call) for call in calls],
            }
        )
        if cut_off is not None:
            # Arguments cut off mid-way; a half-written call must not run.
            for chunk in self._stub_calls(calls, cut_off):
                yield chunk
            yield self.final("length")
            return

        try:
            async with contextlib.aclosing(self._run_tools(calls)) as chunks:
                async for chunk in chunks:
                    yield chunk
        except _Cancelled:
            yield self.final("cancelled")
            return
        yield self.final("tool_calls")

    def _check_choice(self, choice: Any) -> None:
        if self.max_blank_tokens is None:
            return
        logprobs = getattr(choice, "logprobs", None)
        for entry in getattr(logprobs, "content", None) or ():
            self.blank_tokens = 0 if entry.token.strip() else self.blank_tokens + 1
        if self.blank_tokens > self.max_blank_tokens:
            raise _BlankLoop
