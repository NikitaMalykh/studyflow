from __future__ import annotations


class ToolArgumentError(ValueError):
    """The model's arguments do not fit the tool; reported back to the model."""


class ToolError(Exception):
    """A tool failure whose message goes to the model as is, without the class name."""


class EndTurn(Exception):
    """Raised by a tool to end the turn after this round of calls: the call's result
    is the message, and the model is not asked again (`done_reason: "tool_ended"`)."""


class _Cancelled(Exception):
    """The caller's cancel event was set."""


class _BlankLoop(Exception):
    """A reply that has to call a tool kept writing whitespace; its stream is stopped."""
