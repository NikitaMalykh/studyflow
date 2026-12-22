from __future__ import annotations

import asyncio
import inspect
import json
from dataclasses import dataclass, field
from typing import Any, Callable

from .errors import ToolArgumentError


@dataclass
class _ToolJob:
    """One tool call of a round, from parsing to its result."""

    call_id: str
    name: str
    raw_arguments: str
    handler: Callable[..., Any] | None = None
    arguments: dict[str, Any] = field(default_factory=dict)
    timeout: float | None = None
    output: str | None = None  # set once the call has a result or an error
    note: str = ""  # the guard's verdict to report along with an accepted result
    images: list[dict[str, Any]] = field(default_factory=list)


async def _call_unknown(handler: Callable[..., Any], name: str, /, **arguments: Any) -> Any:
    """A call of a tool the registry does not hold, put to the turn's `unknown_tool`."""
    return await _call(handler, name, arguments)


async def _call(fn: Callable[..., Any], /, *args: Any, **kwargs: Any) -> Any:
    """Await an async callable in this loop; run a sync one in a worker thread."""
    if inspect.iscoroutinefunction(inspect.unwrap(fn)):
        return await fn(*args, **kwargs)
    result = await asyncio.to_thread(fn, *args, **kwargs)
    if inspect.isawaitable(result):
        result = await result
    return result


def _noted_output(job: _ToolJob) -> str:
    """A tool result with the guard's verdict in front of it, when there is one."""
    if not job.note or job.output is None:
        return job.output
    verdict = json.dumps({"verification": job.note}, ensure_ascii=False)
    return f"{verdict}\n{job.output}"


def _parse_arguments(raw_arguments: str) -> dict[str, Any]:
    # Models emit an empty string for a call without arguments.
    if not raw_arguments.strip():
        return {}
    try:
        arguments = json.loads(raw_arguments)
    except json.JSONDecodeError as exc:
        raise ToolArgumentError(f"arguments are not valid JSON ({exc}); send a JSON object") from None
    if not isinstance(arguments, dict):
        raise ToolArgumentError("arguments must be a JSON object")
    return arguments


def _display_tool_call(call: dict[str, Any]) -> dict[str, Any]:
    """Tool call for display: arguments as an object where they parse."""
    raw_arguments = call["function"]["arguments"]
    try:
        arguments = json.loads(raw_arguments) if raw_arguments.strip() else {}
    except json.JSONDecodeError:
        arguments = raw_arguments
    return {
        "id": call["id"],
        "type": call["type"],
        "function": {"name": call["function"]["name"], "arguments": arguments},
    }


def _bind_arguments(handler: Callable[..., Any], arguments: dict[str, Any]) -> dict[str, Any]:
    """Check the model's arguments against the handler's signature."""
    try:
        parameters = list(inspect.signature(handler).parameters.values())
    except (TypeError, ValueError):  # no signature to check against
        return arguments
    named = [p for p in parameters if p.kind in (p.POSITIONAL_OR_KEYWORD, p.KEYWORD_ONLY)]
    problems = []
    if not any(p.kind is p.VAR_KEYWORD for p in parameters):
        if unexpected := sorted(set(arguments) - {p.name for p in named}):
            problems.append(f"unexpected argument(s): {', '.join(unexpected)}")
    if missing := [p.name for p in named if p.default is p.empty and p.name not in arguments]:
        problems.append(f"missing required argument(s): {', '.join(missing)}")
    if problems:
        accepted = ", ".join(p.name for p in named) or "none"
        raise ToolArgumentError(f"{'; '.join(problems)}. Accepted arguments: {accepted}")
    return arguments


def _tool_output(result: Any, limit: int | None) -> tuple[str, list[dict[str, Any]]]:
    """Text for the tool message, and the image parts of the result."""
    images: list[dict[str, Any]] = []
    if _is_content_parts(result):
        text = "\n".join(part.get("text", "") for part in result if part["type"] == "text")
        images = [part for part in result if part["type"] != "text"]
    elif isinstance(result, str):
        text = result
    else:
        text = json.dumps(result, ensure_ascii=False, default=str)
    text = _truncate(text, limit)
    if images:
        text = f"{text}\n[{len(images)} image(s) follow in the next message]".lstrip()
    return text, images


def _is_content_parts(result: Any) -> bool:
    return (
        isinstance(result, list) and bool(result) and all(isinstance(part, dict) and "type" in part for part in result)
    )


def _truncate(text: str, limit: int | None) -> str:
    """Cut the middle out of text longer than `limit`: errors tend to sit at the end."""
    if limit is None or len(text) <= limit:
        return text
    head = limit // 2
    tail = limit - head
    return f"{text[:head]}\n[... {len(text) - limit} characters truncated ...]\n{text[len(text) - tail :]}"
