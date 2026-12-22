from __future__ import annotations

import logging
import re
from enum import Enum
from typing import Any, Awaitable, Callable

log = logging.getLogger(__name__)

Message = dict[str, Any]
Chunk = dict[str, Any]
ToolRegistry = dict[str, Callable[..., Any]]
# Gets {"id", "name", "arguments"} before a tool call runs. Returns True to run
# it, False to decline, or a string: decline and tell the model why. A dict
# {"accept": bool, "verdict": str} decides the same way and additionally has
# `verdict` reported to the model with the call's result, accepted or not.
# May be async.
Approver = Callable[[dict[str, Any]], "bool | str | dict[str, Any] | Awaitable[Any]"]

# Spellings servers use for thinking text, in stream deltas and in history.
_REASONING_KEYS = ("reasoning_content", "reasoning", "thinking", "thought")

_PROFILES = ("native_openai", "gpt_oss", "qwen_vllm", "deepseek", "none")

# Sampling parameters outside the OpenAI API; SGLang and vLLM read them from
# `extra_body`.
_EXTRA_SAMPLING = ("top_k", "min_p", "repetition_penalty")

# o1/o3/o4 and gpt-5 (but not the non-reasoning gpt-5-chat), optionally behind
# an "openai/" prefix; anchored so that e.g. "marco-o1" does not match.
_OPENAI_REASONING_MODEL = re.compile(r"^(?:openai/)?(?:o[134](?:-|$)|gpt-5(?!.*chat))")
_QWEN_MODEL = re.compile(r"qwen|qwq")

# Sent (unrecorded) when the tool round cap is hit, to get an answer anyway.
_TOOL_LIMIT_STEERING = (
    "You have reached the tool call limit for this turn and no more tools are "
    "available. Answer the user's request now using only the results already "
    "collected; say what you did not manage to find out."
)
# Sent (unrecorded) to ask again when a reply that had to call a tool did not.
_TOOL_REQUIRED_STEERING = (
    "Your reply must be a call of one of the tools offered; a reply without a "
    "tool call is not accepted. Call the tool now."
)
_STUB_TOOL_LIMIT = "Tool call limit reached; the call was not executed."
_STUB_TRUNCATED = "The reply hit the token limit while this call was being written; it was not executed."
_STUB_BLANK_LOOP = "The reply kept writing whitespace inside this call and was stopped; the call was not executed."
_STUB_CANCELLED = "Cancelled by the user; the call did not finish."
_STUB_FAILED = "The turn failed before this call finished."
_DECLINED = "The user declined this tool call."
_NO_GUARD = "No guard verifier configured: the tool call was rejected."
_GUARD_DECLINED = "The guard verifier rejected this tool call."
_IMAGE_REMOVED = "[image removed from the conversation to save context]"

_TOOL_ATTR = "__llm_tool__"
_END = object()


class Reasoning(str, Enum):
    OFF = "off"
    LOW = "low"
    MEDIUM = "medium"
    HIGH = "high"
