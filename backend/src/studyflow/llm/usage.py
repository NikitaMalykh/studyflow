from __future__ import annotations

from dataclasses import dataclass
from typing import Any


@dataclass
class _Usage:
    """Token counts summed over the completions of a turn."""

    prompt_tokens: int = 0
    completion_tokens: int = 0
    context_tokens: int = 0
    reported: bool = False

    def add(self, usage: Any) -> None:
        if usage is None:
            return
        prompt = getattr(usage, "prompt_tokens", None) or 0
        completion = getattr(usage, "completion_tokens", None) or 0
        self.prompt_tokens += prompt
        self.completion_tokens += completion
        # What the conversation occupies after the latest completion.
        self.context_tokens = prompt + completion
        self.reported = True

    def summary(self) -> dict[str, int]:
        return {
            "prompt_tokens": self.prompt_tokens,
            "completion_tokens": self.completion_tokens,
            "total_tokens": self.prompt_tokens + self.completion_tokens,
            "context_tokens": self.context_tokens,
        }
