from __future__ import annotations

from collections.abc import Callable
from typing import TYPE_CHECKING, Any

from .events import event_tools
from .rules import rule_tools
from .schedule import schedule_tools
from .tasks import task_tools

if TYPE_CHECKING:
    from .session import ToolSession


def make_tools(session: ToolSession) -> dict[str, Callable[..., Any]]:
    """Собрать инструменты в порядке, в котором их получает модель."""
    registry = (
        *task_tools(session),
        *rule_tools(session),
        *event_tools(session),
        *schedule_tools(session),
    )
    return {fn.__llm_tool__.name: fn for fn in registry}
