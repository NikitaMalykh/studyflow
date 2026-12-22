from __future__ import annotations

import functools
from collections.abc import Callable
from typing import TYPE_CHECKING, Any

from .. import digest
from ..draft import CLEARABLE_FIELDS, MAX_AFTER, STATUS_FILTERS
from ..limits import TASK_DURATION_MAX, TASK_DURATION_MIN
from ..values import (
    optional,
    parse_bool,
    parse_choice,
    parse_clear_fields,
    parse_duration,
    parse_hours,
    parse_id,
    parse_ids,
    parse_int,
    parse_late,
    parse_moment,
    parse_percent,
    parse_points,
    parse_priority,
)
from .arguments import _named, _text_arg
from .common import _EDIT, _LISTED, _READ, _STALE_FIELD, LateMode, Priority, StatusFilter

if TYPE_CHECKING:
    from .session import ToolSession


def task_tools(session: ToolSession) -> tuple[Callable[..., Any], ...]:
    draft = session.draft
    edit = functools.partial(session._register, _EDIT)
    read = functools.partial(session._register, _READ)

    @edit()
    async def add_task(
        title: str,
        hours: float,
        deadline: str | None = None,
        course: str | None = None,
        kind: str | None = None,
        points: float | None = None,
        priority: Priority = "normal",
        splittable: bool | None = None,
        not_before: str | None = None,
        after: list[str] | None = None,
        late: LateMode | None = None,
        late_percent: int | None = None,
        min_session_hours: float | None = None,
        max_session_hours: float | None = None,
    ) -> dict[str, Any]:
        """Add a study task: work the student has to DO (homework, lab report, exam preparation, reading). The scheduler finds time for it. Returns its id (T7). Times are local, YYYY-MM-DD HH:MM. Never use it for classes, lectures or other commitments with a fixed time: those are busy time (add_event).

        Args:
            title: Short task title, up to 120 characters
            hours: Hours of work needed, e.g. 3 or 1.5 (from 5 minutes to 200 hours)
            deadline: Deadline, YYYY-MM-DD HH:MM; a date without time means the end of that day
            course: Subject as the user names it, e.g. «Физика»
            kind: Kind of work: lab, test, homework, exam, project, reading or your own word
            points: Points awarded for finishing on time
            priority: Importance: must — mandatory, scheduled before everything else
            splittable: Whether it may be split into several sessions; omitted — yes if the task is longer than 2 hours
            not_before: Must not start earlier than this: YYYY-MM-DD HH:MM; a date alone means the start of that day
            after: Ids of tasks that must be finished first, e.g. ["T3"]
            late: allowed — may be finished after the deadline (share of points — late_percent), never — may not
            late_percent: Share of points (0–100) awarded when late; a share above 0 allows lateness; to allow it with no points pass late=allowed and late_percent=0
            min_session_hours: Shortest session of a splittable task, hours (default 1; above 3 — also pass max_session_hours)
            max_session_hours: Longest session of a splittable task, hours (default 3)
        """
        result = draft.add_task(
            title=title,
            duration_min=parse_duration(hours, "hours"),
            now=session.now,
            deadline=optional(parse_moment, deadline, session.tz, "deadline"),
            course=course,
            kind=kind,
            points=optional(parse_points, points, "points"),
            priority=parse_priority(priority if priority is not None else "normal", "priority"),
            splittable=optional(parse_bool, splittable, "splittable"),
            not_before=optional(parse_moment, not_before, session.tz, "not_before", date_only="start"),
            after=optional(parse_ids, after, "T", "after", allow_empty=True, max_items=MAX_AFTER) or (),
            late_allowed=optional(parse_late, late, "late"),
            late_percent=optional(parse_percent, late_percent, "late_percent"),
            min_session_min=optional(parse_hours, min_session_hours, "min_session_hours", min_minutes=TASK_DURATION_MIN, max_minutes=TASK_DURATION_MAX),
            max_session_min=optional(parse_hours, max_session_hours, "max_session_hours", min_minutes=TASK_DURATION_MIN, max_minutes=TASK_DURATION_MAX),
        )  # fmt: skip
        return session._task_core(result)

    @edit()
    async def update_task(
        id: str,
        title: str | None = None,
        hours: float | None = None,
        deadline: str | None = None,
        course: str | None = None,
        kind: str | None = None,
        points: float | None = None,
        priority: Priority | None = None,
        splittable: bool | None = None,
        not_before: str | None = None,
        after: list[str] | None = None,
        late: LateMode | None = None,
        late_percent: int | None = None,
        min_session_hours: float | None = None,
        max_session_hours: float | None = None,
        clear: list[str] | None = None,
    ) -> dict[str, Any]:
        """Change fields of a task: pass only what changes. Fields are the same as in add_task.

        Args:
            id: Task id, e.g. T7
            title: New title
            hours: New total duration in hours (time already done is kept)
            deadline: New deadline, YYYY-MM-DD HH:MM or a date (then the end of that day)
            course: New subject
            kind: New kind of work
            points: New points for finishing on time
            priority: New importance
            splittable: Whether it may be split into sessions
            not_before: New "not before": YYYY-MM-DD HH:MM or a date (then the start of that day)
            after: New full list of predecessors (replaces the old one), e.g. ["T3"]; an empty list removes all
            late: allowed — may be finished after the deadline, never — may not
            late_percent: Share of points (0–100) awarded when late
            min_session_hours: Shortest session of a splittable task, hours
            max_session_hours: Longest session of a splittable task, hours
            clear: Fields to clear: deadline, course, kind, points, not_before, after, min_session_hours, max_session_hours
        """
        result = draft.update_task(
            parse_id(id, "T", "id"),
            now=session.now,
            title=title,
            duration_min=optional(parse_duration, hours, "hours"),
            deadline=optional(parse_moment, deadline, session.tz, "deadline"),
            course=course,
            kind=kind,
            points=optional(parse_points, points, "points"),
            priority=optional(parse_priority, priority, "priority"),
            splittable=optional(parse_bool, splittable, "splittable"),
            not_before=optional(parse_moment, not_before, session.tz, "not_before", date_only="start"),
            after=optional(parse_ids, after, "T", "after", allow_empty=True, max_items=MAX_AFTER),
            late_allowed=optional(parse_late, late, "late"),
            late_percent=optional(parse_percent, late_percent, "late_percent"),
            min_session_min=optional(parse_hours, min_session_hours, "min_session_hours", min_minutes=TASK_DURATION_MIN, max_minutes=TASK_DURATION_MAX),
            max_session_min=optional(parse_hours, max_session_hours, "max_session_hours", min_minutes=TASK_DURATION_MIN, max_minutes=TASK_DURATION_MAX),
            clear=parse_clear_fields(clear, CLEARABLE_FIELDS, "clear"),
        )  # fmt: skip
        return session._task_core(result)

    @edit()
    async def complete_task(id: str, done: bool = True) -> dict[str, Any]:
        """Mark a task as done (done=true) or put it back to work (done=false).

        Args:
            id: Task id, e.g. T7
            done: true — done, false — back to work
        """
        flag = True if done is None else parse_bool(done, "done")
        return session._task_core(draft.complete_task(parse_id(id, "T", "id"), flag, now=session.now))

    @edit()
    async def log_progress(id: str, hours: float) -> dict[str, Any]:
        """Record how much time has already been spent on a task: the remainder shrinks, and at zero the task becomes done.

        Args:
            id: Task id, e.g. T7
            hours: Hours done (added to what is already recorded), e.g. 1.5
        """
        minutes = parse_hours(hours, "hours", min_minutes=1, max_minutes=TASK_DURATION_MAX)
        return session._task_core(draft.log_progress(parse_id(id, "T", "id"), minutes, now=session.now))

    @edit()
    async def delete_tasks(ids: list[str]) -> dict[str, Any]:
        """Delete tasks (soft: for 30 days they can be brought back with restore_tasks). Pass several tasks in ONE call.

        Deleting two or more tasks, rules or events in one turn is confirmed by the user.

        Args:
            ids: Task ids, e.g. ["T1", "T4"]
        """
        result = draft.delete_tasks(parse_ids(ids, "T", "ids"), now=session.now)
        named, more = _named("T", ((task.num, task.title) for task in result.tasks))
        core: dict[str, Any] = {"ok": True, "deleted": named}
        if more:
            core["deleted_more"] = more
        if result.rules:
            core["rules"] = [f"R{num}" for num in result.rules[:_LISTED]]  # правила со ссылками на удалённые остаются
        if result.grading:
            core["grading"] = session._grading_names(result.grading[:_LISTED])
        if result.dependents:
            core["released"] = [f"T{num}" for num in result.dependents[:_LISTED]]  # задачи, переставшие ждать удалённых
        return core

    @edit()
    async def restore_tasks(ids: list[str]) -> dict[str, Any]:
        """Bring back deleted tasks (within 30 days after deletion).

        Args:
            ids: Ids of deleted tasks, e.g. ["T1", "T4"]
        """
        result = draft.restore_tasks(parse_ids(ids, "T", "ids"), now=session.now)
        named, more = _named("T", ((task.num, task.title) for task in result.tasks))
        core: dict[str, Any] = {"ok": True, "restored": named}
        if more:
            core["restored_more"] = more
        if result.rules:
            core["rules"] = [f"R{num}" for num in result.rules[:_LISTED]]
        if result.grading:
            core["grading"] = session._grading_names(result.grading[:_LISTED])
        if result.dependents:
            core["released"] = [f"T{num}" for num in result.dependents[:_LISTED]]
        return core

    @read()
    async def list_tasks(
        status: StatusFilter = "active", query: str | None = None, course: str | None = None, offset: int = 0
    ) -> dict[str, Any]:
        """List tasks with their place in the schedule. Narrow the request first (query, course, status); page through only when the full list is needed.

        Args:
            status: active — in work (default), done — finished, deleted — deleted, all — everything
            query: Part of the title to search for, e.g. «лаба»
            course: Only tasks of this subject
            offset: How many first rows to skip (default 0); to continue pass the value of next from the previous answer
        """
        tasks = draft.find_tasks(
            status=parse_choice("active" if status is None else status, "status", STATUS_FILTERS),
            query=_text_arg(query, "query"),
            course=_text_arg(course, "course"),
        )
        stale = draft.dirty  # план в строках ниже ещё не перестроен после правок этого шага
        page = digest.task_rows(
            tasks,
            profile=draft.profile,
            schedule=draft.schedule,
            all_tasks=draft.tasks,
            offset=parse_int(0 if offset is None else offset, "offset", lo=0, hi=1_000_000),
            max_chars=session.settings.tool_max_output - (len(_STALE_FIELD) if stale else 0),
            neutralize=session.neutralize,
        )
        if stale:
            page["stale"] = True
        return page

    return add_task, update_task, complete_task, log_progress, delete_tasks, restore_tasks, list_tasks
