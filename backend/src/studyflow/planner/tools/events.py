from __future__ import annotations

import functools
from collections.abc import Callable
from typing import TYPE_CHECKING, Any

from .. import digest
from ..values import ArgError, optional, parse_date, parse_ids, parse_weekdays
from .arguments import _named
from .common import _EDIT

if TYPE_CHECKING:
    from .session import ToolSession


def event_tools(session: ToolSession) -> tuple[Callable[..., Any], ...]:
    draft = session.draft
    edit = functools.partial(session._register, _EDIT)

    @edit()
    async def add_event(
        title: str,
        start: str,
        end: str,
        weekdays: list[int] | None = None,
        date: str | None = None,
        valid_from: str | None = None,
        valid_to: str | None = None,
        priority: int | None = None,
    ) -> dict[str, Any]:
        """Add busy time: a commitment with a fixed time (class, lecture, seminar, training, job). Tasks are not scheduled over it unless its priority allows skipping. Weekly — weekdays; one-off — date. The same time slot on several weekdays is ONE call listing all those weekdays; do not add busy time that the state note already lists (E…), except to raise its priority for a period (same event again with valid_from, valid_to and a higher priority).

        Args:
            title: Title, e.g. «Матанализ, лекция»
            start: Start, HH:MM
            end: End, HH:MM (may be 24:00); write an interval crossing midnight as two events
            weekdays: For a weekly event: weekdays, 1 = Monday … 7 = Sunday, e.g. [1, 3]
            date: For a one-off event: date YYYY-MM-DD, no later than two weeks ahead
            valid_from: The weekly event applies from this date (YYYY-MM-DD, inclusive)
            valid_to: The weekly event applies through this date (YYYY-MM-DD, inclusive)
            priority: How bad it is to skip this event by scheduling a task over it, 0–20: 20 (default) — can never be skipped; 1–19 — skipped only when tasks do not fit otherwise, lowest first; 0 — the time counts as free
        """
        result = draft.add_event(
            title,
            start,
            end,
            weekdays=optional(parse_weekdays, weekdays, "weekdays"),
            date=optional(parse_date, date, "date"),
            valid_from=optional(parse_date, valid_from, "valid_from"),
            valid_to=optional(parse_date, valid_to, "valid_to"),
            now=session.now,
            priority=priority,
        )
        return {"ok": True, "id": f"E{result.num}", "event": digest.event_text(result.event)}

    @edit()
    async def set_event_priority(ids: list[str], priority: int) -> dict[str, Any]:
        """Set the skip priority of existing busy time. Pass all events that get the same priority in ONE call.

        Args:
            ids: Busy-time ids, e.g. ["E1", "E2"]
            priority: 0–20: 20 — can never be skipped; 1–19 — a task may be scheduled over it only when tasks do not fit otherwise, lowest first; 0 — the time counts as free
        """
        events = draft.set_event_priority(parse_ids(ids, "E", "ids"), priority)
        return {"ok": True, "events": [digest.event_text(event) for event in events[:20]]}

    @edit()
    async def skip_events(ids: list[str], dates: list[str], undo: bool = False) -> dict[str, Any]:
        """Cancel weekly busy time on specific dates: on those dates it does not apply and its time is free; other weeks are untouched. Use it when the user will not attend something on a given day ("today I am not going", "tomorrow I skip the first class"). Pass all events of that day in ONE call.

        Args:
            ids: Ids of the weekly busy time, e.g. ["E5", "E12"]
            dates: The dates it is skipped on, YYYY-MM-DD, e.g. ["2026-11-20"]
            undo: true — bring the events back on these dates
        """
        if not isinstance(dates, list | tuple):
            raise ArgError("dates", 'a list of dates is needed, e.g. ["2026-11-20"]')
        days = [parse_date(day, f"dates[{index}]") for index, day in enumerate(dates)]
        events = draft.skip_events(parse_ids(ids, "E", "ids"), days, undo=bool(undo))
        return {"ok": True, "events": [digest.event_text(event) for event in events[:20]]}

    @edit()
    async def delete_events(ids: list[str]) -> dict[str, Any]:
        """Delete busy time permanently. Pass several events in ONE call.

        Deleting two or more tasks, rules or events in one turn is confirmed by the user.

        Args:
            ids: Busy-time ids, e.g. ["E1", "E2"]
        """
        result = draft.delete_events(parse_ids(ids, "E", "ids"))
        named, more = _named("E", ((event.num, event.title) for event in result.events))
        core: dict[str, Any] = {"ok": True, "deleted": named}
        if more:
            core["deleted_more"] = more
        return core

    return add_event, set_event_priority, skip_events, delete_events
