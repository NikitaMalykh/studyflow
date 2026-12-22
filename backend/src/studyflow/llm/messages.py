from __future__ import annotations

import contextlib
import copy
import json
from typing import Any, Iterable

from .common import _IMAGE_REMOVED, _REASONING_KEYS, Message


def _reasoning_text(source: dict[str, Any]) -> str:
    for key in _REASONING_KEYS:
        value = source.get(key)
        if isinstance(value, str) and value:
            return value
        if isinstance(value, dict) and value.get("text"):
            return value["text"]
    return ""


def _normalize_message(*, message: Message, reasoning_field: str) -> Message:
    """Copy a history message: thinking under `reasoning_field`, replayable tool calls."""
    message = copy.deepcopy(dict(message))
    if message.get("role") != "assistant":
        return message
    reasoning_text = _reasoning_text(message)
    for key in _REASONING_KEYS:
        message.pop(key, None)
    if reasoning_text:
        message[reasoning_field] = reasoning_text
    if message.get("tool_calls"):
        message["tool_calls"] = [_replayable_call(call) for call in message["tool_calls"]]
    return message


def chat_to_text(
    chat: Any,
    *,
    reasoning_field: str = "reasoning",
    roles: Iterable[str] | None = None,
    last: int | None = None,
    with_tool_calls: bool = True,
    max_chars: int | None = None,
) -> str:
    """Render a filtered chat slice as JSON, or return an empty string for no entries.

    Only system, user and assistant text counts toward last. Keep intervening tool
    results and optionally calls. To fit max_chars, drop oldest entries first,
    then shorten the middle of the remaining message."""
    allowed = None if roles is None else {str(role) for role in roles}
    messages = _chat_messages(chat)
    if last is not None:
        messages = _last_text_messages(messages, last)
    entries = []
    for message in messages:
        entry = _chat_entry(message, reasoning_field=reasoning_field, with_tool_calls=with_tool_calls)
        if allowed is None or entry["role"] in allowed:
            entries.append(entry)
    return _fit_chat(entries, max_chars)


_TEXT_ROLES = ("system", "user", "assistant")


def _last_text_messages(messages: list[Message], count: int) -> list[Message]:
    """The end of `messages` that starts at the `count`-th text message from the back.

    Only the roles in `_TEXT_ROLES` are counted: a tool result, or the tool calls
    of an assistant message, do not move the start, but those between the start and
    the end of the chat stay in.
    """
    seen = 0
    for position in range(len(messages) - 1, -1, -1):
        if str(messages[position].get("role") or "assistant") in _TEXT_ROLES:
            seen += 1
            if seen == count:
                return messages[position:]
    return [] if count <= 0 else messages


def _chat_messages(chat: Any) -> list[Message]:
    """A slice, a single message or its rendering, as a list of messages."""
    if chat is None or chat == "":
        return []
    if isinstance(chat, str):
        text = chat.strip()
        if text[:1] in "[{":
            with contextlib.suppress(json.JSONDecodeError, TypeError, ValueError):
                return _chat_messages(json.loads(text))
        return [{"role": "assistant", "content": chat}]
    if isinstance(chat, dict):
        return [chat]
    return [message for message in chat if isinstance(message, dict)]


def _chat_entry(
    message: Message, *, reasoning_field: str = "reasoning", with_tool_calls: bool = True
) -> dict[str, Any]:
    """One message as it is shown to a verifier: role, text, thinking, calls."""
    role = str(message.get("role") or "assistant")
    entry: dict[str, Any] = {"role": role, "content": _plain_text(message.get("content"))}
    reasoning = message.get("reasoning") or message.get(reasoning_field) or _reasoning_text(message)
    if isinstance(reasoning, str) and reasoning:
        entry["reasoning"] = reasoning
    if with_tool_calls and message.get("tool_calls"):
        entry["tool_calls"] = [_call_brief(call) for call in message["tool_calls"] if isinstance(call, dict)]
    if role == "tool" and message.get("name"):
        entry["name"] = str(message["name"])
    return entry


def _plain_text(content: Any) -> str:
    """The text of a message: as it is, joined over parts, or spelled out."""
    if content is None:
        return ""
    if isinstance(content, str):
        return content
    if isinstance(content, list):
        return "".join(
            part.get("text", f"[{part.get('type', 'part')}]") if isinstance(part, dict) else str(part)
            for part in content
        )
    if isinstance(content, dict):
        return json.dumps(content, ensure_ascii=False)
    return str(content)


def _call_brief(call: dict[str, Any]) -> dict[str, Any]:
    """A tool call as a verifier reads it: the name and the arguments, parsed."""
    function = call.get("function")
    if isinstance(function, dict):
        name, arguments = str(function.get("name") or ""), function.get("arguments")
    else:
        name, arguments = str(call.get("name") or ""), call.get("arguments")
    if isinstance(arguments, str):
        with contextlib.suppress(json.JSONDecodeError, TypeError, ValueError):
            arguments = json.loads(arguments)
    return {"name": name, "arguments": {} if arguments is None else arguments}


_MIN_ENTRY_TEXT = 32  # how short the text of an entry may be cut down to
_MARK = 64  # what a "characters cut" note costs on top of the text it reports


def _fit_chat(entries: list[Message], max_chars: int | None) -> str:
    """Render a slice within `max_chars`, dropping the oldest entries first."""
    if not entries:
        return ""
    text = _render_chat(0, entries)
    if max_chars is None or len(text) <= max_chars:
        return text
    kept, dropped = list(entries), 0
    while len(kept) > 1:
        kept.pop(0)
        dropped += 1
        text = _render_chat(dropped, kept)
        if len(text) <= max_chars:
            return text
    # One entry is left and still too big: it loses text from the middle, and the
    # note about the front that went is the first thing to be paid for it.
    only = dict(kept[0])
    for note in (dropped, 0):
        for _ in range(6):
            text = _render_chat(note, [only])
            if len(text) <= max_chars:
                return text
            shrunk = _shrink_entry(only, len(text) - max_chars)
            if shrunk is None:
                break
            only = shrunk
    return text


def _render_chat(dropped: int, entries: list[Message]) -> str:
    """A slice as text, with the note about the entries that went in front of it."""
    return json.dumps([_omitted(dropped), *entries] if dropped else entries, ensure_ascii=False)


def _shrink_entry(entry: Message, by: int) -> Message | None:
    """A copy of an entry with `by` characters cut out of its longest text field.

    None says both its texts are already at their minimum and cutting it further
    would cost more than it saves.
    """
    key = max(("content", "reasoning"), key=lambda name: len(str(entry.get(name) or "")))
    text = str(entry.get(key) or "")
    if len(text) <= _MIN_ENTRY_TEXT:
        return None
    keep = max(_MIN_ENTRY_TEXT, len(text) - max(1, by) - _MARK)
    cut = f"{text[:keep]}\n[{len(text) - keep} characters cut]"
    return {**entry, key: cut if len(cut) < len(text) else text[:keep]}


def _omitted(count: int) -> Message:
    """The line saying how much of the front of a slice was cut away."""
    plural = "messages" if count != 1 else "message"
    return {"role": "system", "content": f"[{count} earlier {plural} omitted]"}


def _replayable_call(call: dict[str, Any]) -> dict[str, Any]:
    """Copy of a tool call whose `arguments` is a JSON object string.

    vLLM json-parses the arguments of every call in the history, so a single
    malformed call would otherwise make every later request of the chat fail.
    """
    function = dict(call.get("function") or {})
    arguments = function.get("arguments")
    if isinstance(arguments, dict):
        arguments = json.dumps(arguments, ensure_ascii=False)
    elif not isinstance(arguments, str) or not _is_json_object(arguments):
        arguments = "{}"
    function["arguments"] = arguments
    return {**call, "function": function}


def _is_json_object(text: str) -> bool:
    try:
        return isinstance(json.loads(text), dict)
    except json.JSONDecodeError:
        return False


def _answer_open_calls(messages: list[Message], text: str) -> None:
    """Give every tool call of the last tool-calling message a result, in place."""
    for position in range(len(messages) - 1, -1, -1):
        assistant = messages[position]
        if assistant.get("role") == "assistant" and assistant.get("tool_calls"):
            break
    else:
        return
    insert_at = position + 1
    answered = set()
    while insert_at < len(messages) and messages[insert_at].get("role") == "tool":
        answered.add(messages[insert_at].get("tool_call_id"))
        insert_at += 1
    messages[insert_at:insert_at] = [
        _tool_message(call["id"], _error_json(text)) for call in assistant["tool_calls"] if call["id"] not in answered
    ]


def _tool_message(call_id: str, content: str) -> Message:
    return {"role": "tool", "tool_call_id": call_id, "content": content}


def _error_json(text: str) -> str:
    return json.dumps({"error": text}, ensure_ascii=False)


def _limit_images(messages: list[Message], keep: int) -> list[Message]:
    """The messages with all but the last `keep` images replaced by a text note; the input is left alone."""
    keep = max(0, int(keep))
    limited = list(messages)
    seen = 0
    for position in range(len(limited) - 1, -1, -1):
        content = limited[position].get("content")
        if not isinstance(content, list):
            continue
        parts = list(content)
        changed = False
        for index in range(len(parts) - 1, -1, -1):
            part = parts[index]
            if isinstance(part, dict) and part.get("type") not in (None, "text"):
                seen += 1
                if seen > keep:
                    parts[index] = {"type": "text", "text": _IMAGE_REMOVED}
                    changed = True
        if changed:
            limited[position] = {**limited[position], "content": parts}
    return limited
