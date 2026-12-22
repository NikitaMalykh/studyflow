from __future__ import annotations

import functools
from collections.abc import Callable
from typing import TYPE_CHECKING, Any

from .. import digest
from ..values import optional, parse_bool, parse_date
from .arguments import _node
from .common import _BUILD, _EDIT, _READ, _WARNINGS_MAX
from .rules import _SET_GRADING_DESCRIPTION

if TYPE_CHECKING:
    from .session import ToolSession


def schedule_tools(session: ToolSession) -> tuple[Callable[..., Any], ...]:
    draft = session.draft
    edit = functools.partial(session._register, _EDIT)
    read = functools.partial(session._register, _READ)

    @edit()
    async def set_timezone(timezone: str) -> dict[str, Any]:
        """Set the user's time zone (IANA name by city, e.g. Europe/Moscow); all times in the tools are in it.

        Args:
            timezone: Zone name, e.g. Asia/Novosibirsk
        """
        result = draft.set_timezone(timezone)
        return {"ok": True, "timezone": result.timezone, "changed": result.changed}

    @edit(description=_SET_GRADING_DESCRIPTION)
    async def set_grading(course: str, formula: dict | None = None, clear: bool = False) -> dict[str, Any]:
        """Set or erase the grading formula of a subject.

        Args:
            course: Subject, e.g. «Физика»
            formula: The formula — a number or a JSON object with an "op" field (grammar is in the tool description)
            clear: true — erase the formula of the subject (formula is then omitted)
        """
        result = draft.set_grading(
            course,
            None if formula is None else _node(formula, "formula", number=True),
            clear=False if clear is None else parse_bool(clear, "clear"),
        )
        core: dict[str, Any] = {"ok": True, "course": result.course or "", "changed": result.changed}
        if result.cleared:
            core["cleared"] = True
        if result.warnings:
            core["warnings"] = list(result.warnings[:_WARNINGS_MAX])
        return core

    @read()
    async def get_schedule(date_from: str | None = None, date_to: str | None = None) -> dict[str, Any]:
        """Show the schedule by day: the sessions of each day with task ids. At most 14 days per call; without arguments — a week from today.

        Args:
            date_from: First day, YYYY-MM-DD; default today
            date_to: Last day inclusive, YYYY-MM-DD; default 6 days after the first
        """
        window = draft.schedule_window(
            optional(parse_date, date_from, "date_from"), optional(parse_date, date_to, "date_to"), now=session.now
        )
        return digest.schedule_view(
            window, draft.tasks, max_chars=session.settings.tool_max_output, neutralize=session.neutralize
        )

    @session._register(_BUILD)
    async def build_schedule() -> dict[str, Any]:
        """Rebuild the schedule explicitly. After edits it rebuilds itself: call this only if the user asks to rebuild or the previous rebuild failed."""
        return {"ok": True}

    return set_timezone, set_grading, get_schedule, build_schedule
