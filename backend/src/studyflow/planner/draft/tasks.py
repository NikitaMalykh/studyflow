from __future__ import annotations

import datetime as dt
from collections.abc import Iterable
from dataclasses import fields as dc_fields
from dataclasses import replace
from decimal import Decimal
from typing import Any

from ..checks import ModelError, check_bool, check_int
from ..limits import DEFAULT_MAX_SESSION_MIN, DELETED_KEEP_DAYS, LATE_PERCENT_MAX, PRIORITIES, TASK_DURATION_MAX
from ..model import Task, require_utc
from ..values import clean_course, clean_kind, clean_title
from .results import DeleteTasksResult, DraftError, RestoreTasksResult, TaskResult
from .state import _CLEAR_ARGUMENT, _EDITED_BY_NAME, _TASK_FIELD_OF_CLEAR, CLEARABLE_FIELDS, SPLITTABLE_OVER_MIN
from .validation import _bad, _ids_text, _label, _minutes, _moment, _points, _task_fields_changed, _tid


class TaskOperations:
    # задачи

    def add_task(
        self,
        *,
        title: str,
        duration_min: int,
        now: dt.datetime,
        deadline: dt.datetime | None = None,
        course: str | None = None,
        kind: str | None = None,
        points: Decimal | None = None,
        priority: str = "normal",
        splittable: bool | None = None,
        not_before: dt.datetime | None = None,
        after: Iterable[int] = (),
        late_allowed: bool | None = None,
        late_percent: int | None = None,
        min_session_min: int | None = None,
        max_session_min: int | None = None,
    ) -> TaskResult:
        """Добавить задачу.

        `splittable=None` — «да» для задач длиннее 2 часов. `late_allowed=None`: опоздание разрешено, если
        задан `late_percent`; `late_percent` без значения при разрешённом опоздании — 0 %. Номер — из счётчика
        профиля (`next_task`), счётчик растёт и не возвращается.
        """
        now = require_utc("now", now)
        title = _label(clean_title, title, "title")
        duration = _minutes("duration_min", duration_min)
        course = None if course is None else _label(clean_course, course, "course")
        kind = None if kind is None else _label(clean_kind, kind, "kind")
        priority = self._priority(priority)
        deadline_at, not_before_at = _moment("deadline", deadline), _moment("not_before", not_before)
        self._check_window(deadline_at, not_before_at)
        late, percent, notes = self._late(None, late_allowed, late_percent)
        min_session, max_session = self._session_bounds(min_session_min, max_session_min)
        self._check_capacity(active_add=1, total_add=1)
        num = self._next_id("next_task", "задач")
        depends = self._deps(after, owner=num, tasks=self._tasks)
        if deadline_at is not None and deadline_at <= now:
            notes += ("срок уже прошёл: задача не поместится в расписание (если не разрешено опоздание)",)
        task = Task(
            num=num,
            title=title,
            duration_min=duration,
            course=course,
            kind=kind,
            deadline=deadline_at,
            late_allowed=late,
            late_percent=percent,
            not_before=not_before_at,
            points=_points(points),
            priority=priority,
            splittable=(duration > SPLITTABLE_OVER_MIN) if splittable is None else check_bool("splittable", splittable),
            min_session_min=min_session,
            max_session_min=max_session,
            depends_on=depends,
            status="active",
            created_at=now,
        )
        self._tasks[num] = task
        self._profile = replace(self._profile, next_task=num + 1)
        self._touch()
        return TaskResult(num=num, task=task, created=True, fields=tuple(f.name for f in dc_fields(Task)), notes=notes)

    def update_task(
        self,
        num: int,
        *,
        now: dt.datetime,
        title: str | None = None,
        duration_min: int | None = None,
        deadline: dt.datetime | None = None,
        course: str | None = None,
        kind: str | None = None,
        points: Decimal | None = None,
        priority: str | None = None,
        splittable: bool | None = None,
        not_before: dt.datetime | None = None,
        after: Iterable[int] | None = None,
        late_allowed: bool | None = None,
        late_percent: int | None = None,
        min_session_min: int | None = None,
        max_session_min: int | None = None,
        clear: Iterable[str] = (),
    ) -> TaskResult:
        """Изменить только переданное; `clear` — имена полей (`CLEARABLE_FIELDS`), которые надо очистить.

        `None` у аргумента — «не передан». `after` заменяет список предшественников целиком (проверка циклов).
        Остаток работы после правки `duration_min` не больше нуля — задача становится выполненной. Повтор
        прежних значений ничего не меняет (`changed=False`).
        """
        now = require_utc("now", now)
        task = self._task_ref(num)
        wanted = self._clear_set(clear)
        given = {
            "title": title, "duration_min": duration_min, "deadline": deadline, "course": course, "kind": kind,
            "points": points, "priority": priority, "splittable": splittable, "not_before": not_before,
            "after": after, "late_allowed": late_allowed, "late_percent": late_percent,
            "min_session_min": min_session_min, "max_session_min": max_session_min,
        }  # fmt: skip
        for name in wanted:
            if given[_CLEAR_ARGUMENT[name]] is not None:
                raise _bad("clear", f"поле {name} одновременно задаётся и очищается", "conflict")
        if not wanted and all(value is None for value in given.values()):
            raise DraftError(
                "не передано ни одного поля для изменения: укажите новые значения или clear", code="empty_update"
            )
        changes: dict[str, Any] = {}
        if title is not None:
            changes["title"] = _label(clean_title, title, "title")
        if duration_min is not None:
            changes["duration_min"] = _minutes("duration_min", duration_min)
        if course is not None:
            changes["course"] = _label(clean_course, course, "course")
        if kind is not None:
            changes["kind"] = _label(clean_kind, kind, "kind")
        if priority is not None:
            changes["priority"] = self._priority(priority)
        if points is not None:
            changes["points"] = _points(points)
        if splittable is not None:
            changes["splittable"] = check_bool("splittable", splittable)
        if deadline is not None:
            changes["deadline"] = require_utc("deadline", deadline)
        if not_before is not None:
            changes["not_before"] = require_utc("not_before", not_before)
        for name in wanted:
            if name == "after":
                changes["depends_on"] = ()
            elif name not in ("min_session_hours", "max_session_hours"):
                changes[_TASK_FIELD_OF_CLEAR[name]] = None
        if after is not None:
            changes["depends_on"] = self._deps(after, owner=num, tasks=self._tasks)
        if late_allowed is not None or late_percent is not None:
            changes["late_allowed"], changes["late_percent"], _ = self._late(task, late_allowed, late_percent)
        if (
            any(name in wanted for name in ("min_session_hours", "max_session_hours"))
            or min_session_min is not None
            or max_session_min is not None
        ):
            low = None if "min_session_hours" in wanted else task.min_session_min
            high = None if "max_session_hours" in wanted else task.max_session_min
            changes["min_session_min"], changes["max_session_min"] = self._session_bounds(
                low if min_session_min is None else min_session_min,
                high if max_session_min is None else max_session_min,
            )
        updated = replace(task, **changes)
        if "deadline" in changes or "not_before" in changes:
            self._check_window(updated.deadline, updated.not_before)
        notes: tuple[str, ...] = ()
        if updated.done_min > updated.duration_min:  # сделанное не бывает больше всей длительности
            updated = replace(updated, done_min=updated.duration_min)
            notes += ("сделанное время урезано до новой длительности",)
        if changes.get("deadline") is not None and changes["deadline"] <= now:
            notes += ("срок уже прошёл: задача не поместится в расписание (если не разрешено опоздание)",)
        completed = False
        if updated.status == "active" and updated.remaining_min == 0:
            updated = replace(updated, status="done", completed_at=now)
            completed = True
            notes += ("сделанное время не меньше длительности: задача отмечена выполненной",)
        if "depends_on" in changes and updated.status == "active":
            self._check_cycles({**self._tasks, num: updated}, {num})
        if updated == task:
            return TaskResult(num=num, task=task, changed=False, notes=notes)
        changed_fields = _task_fields_changed(task, updated)
        self._tasks[num] = updated
        if "title" in changed_fields:
            self._refresh_rule_texts({num})
        if not set(changed_fields) <= set(_EDITED_BY_NAME):
            self._touch()
        return TaskResult(num=num, task=updated, fields=changed_fields, completed=completed, notes=notes)

    def complete_task(self, num: int, done: bool = True, *, now: dt.datetime) -> TaskResult:
        """Отметить выполненной (`done=True`) или вернуть в работу (`done=False`); повтор безвреден."""
        now = require_utc("now", now)
        done = check_bool("done", done)
        task = self._task_ref(num)
        if done:
            if task.status == "done":
                return TaskResult(num=num, task=task, changed=False)
            updated = replace(task, status="done", completed_at=now)
            self._tasks[num] = updated
            self._touch()
            return TaskResult(num=num, task=updated, fields=("status", "completed_at"), completed=True)
        if task.status == "active":
            return TaskResult(num=num, task=task, changed=False)
        if task.remaining_min == 0:
            raise DraftError(
                f"{_tid(num)} выполнена полностью (сделано {task.done_min} из {task.duration_min} мин): чтобы вернуть "
                "в работу, сначала увеличьте длительность (update_task, hours)",
                code="no_remaining",
            )
        self._check_capacity(active_add=1, total_add=0)
        updated = replace(task, status="active", completed_at=None)
        self._check_cycles({**self._tasks, num: updated}, {num})
        self._tasks[num] = updated
        self._touch()
        return TaskResult(num=num, task=updated, fields=("status", "completed_at"), reopened=True)

    def log_progress(self, num: int, minutes: int, *, now: dt.datetime) -> TaskResult:
        """Добавить сделанное время (минуты); остаток не больше нуля — задача выполнена.

        Сверх остатка не записывается: `done_min` не больше `duration_min`, о лишнем говорит `notes`.
        """
        now = require_utc("now", now)
        task = self._task_ref(num)
        spent = check_int("minutes", minutes)
        if not 1 <= spent <= TASK_DURATION_MAX:
            raise _bad("hours", f"допустимо от 1 минуты до {TASK_DURATION_MAX // 60} часов; получено {spent} мин")
        if task.status == "done":
            raise DraftError(
                f"{_tid(num)} уже выполнена; вернуть в работу — complete_task с done=false", code="already_done"
            )
        total = task.done_min + spent
        notes: tuple[str, ...] = ()
        if total >= task.duration_min:
            if total > task.duration_min:
                notes = (f"записано сверх остатка: учтено {task.duration_min - task.done_min} мин из {spent}",)
            updated = replace(task, done_min=task.duration_min, status="done", completed_at=now)
        else:
            updated = replace(task, done_min=total)
        self._tasks[num] = updated
        self._touch()
        return TaskResult(
            num=num,
            task=updated,
            fields=_task_fields_changed(task, updated),
            completed=updated.status == "done",
            notes=notes,
        )

    def deletable_tasks(self, nums: Iterable[int]) -> tuple[Task, ...]:
        """Задачи, которые можно удалить, в порядке вызова без повторов; иначе `DraftError` (как у `delete_tasks`).

        Для `approve` (подтверждение удаления): ту же проверку выполняет сам `delete_tasks`.
        """
        if isinstance(nums, str | bytes) or not isinstance(nums, Iterable):
            raise ModelError(f"ids: ожидался список номеров, получено {nums!r}")
        unique = list(dict.fromkeys(check_int("ids[]", num, 1) for num in nums))
        if not unique:
            raise DraftError("список ids пуст: назовите задачи для удаления", code="empty_list", field="ids")
        return tuple(self._task_ref(num, "ids") for num in unique)

    def delete_tasks(self, nums: Iterable[int], *, now: dt.datetime) -> DeleteTasksResult:
        """Удалить мягко: статус `deleted`, `deleted_at = now`; восстановить можно 30 дней (`restore_tasks`).

        Правила и формулы со ссылками на удалённые остаются (ссылки неактивны, сборка условия их исключает),
        зависимые задачи освобождаются от ожидания до восстановления.
        """
        now = require_utc("now", now)
        victims = self.deletable_tasks(nums)
        gone = {task.num for task in victims}
        rules, grading = self._referencing(gone)
        dependents = tuple(
            sorted(task.num for task in self._tasks.values() if task.num not in gone and gone & set(task.depends_on))
        )
        for task in victims:
            del self._tasks[task.num]
            self._deleted[task.num] = replace(task, status="deleted", deleted_at=now)
        self._touch()
        return DeleteTasksResult(
            deleted=tuple(task.num for task in victims),
            tasks=victims,
            rules=rules,
            grading=grading,
            dependents=dependents,
        )

    def restorable(self, now: dt.datetime) -> tuple[int, ...]:
        """Номера удалённых задач, которые ещё можно вернуть: удалены не раньше, чем 30 суток назад (включительно)."""
        now = require_utc("now", now)
        cutoff = now - dt.timedelta(days=DELETED_KEEP_DAYS)
        return tuple(
            num
            for num, task in sorted(self._deleted.items())
            if task.deleted_at is not None and task.deleted_at >= cutoff
        )

    def restore_tasks(self, nums: Iterable[int], *, now: dt.datetime) -> RestoreTasksResult:
        """Вернуть удалённые задачи (не старше 30 дней, лимиты позволяют, циклов нет); всё или ничего.

        Статус восстановленной — `done`, если она была выполнена (`completed_at` задан), иначе `active`.
        Ссылки правил и ожидания зависимых задач снова действуют; цикл, который они образуют, — ошибка.
        """
        now = require_utc("now", now)
        if isinstance(nums, str | bytes) or not isinstance(nums, Iterable):
            raise ModelError(f"ids: ожидался список номеров, получено {nums!r}")
        wanted = list(dict.fromkeys(check_int("ids[]", num, 1) for num in nums))
        if not wanted:
            raise DraftError("список ids пуст: назовите задачи для восстановления", code="empty_list", field="ids")
        available = set(self.restorable(now))
        for num in wanted:
            if num in self._tasks:
                raise DraftError(f"{_tid(num)} не удалена: восстанавливать нечего", code="not_deleted", field="ids")
            if num not in available:
                have = _ids_text(available, "T") if available else "удалённых задач нет"
                raise DraftError(
                    f"{_tid(num)} не найдена среди удалённых за {DELETED_KEEP_DAYS} дней "
                    f"(хранятся не больше {self._settings.max_tasks} последних); можно вернуть: {have}",
                    code="not_restorable",
                    field="ids",
                )
        revived = {
            num: replace(
                self._deleted[num],
                status="done" if self._deleted[num].completed_at is not None else "active",
                deleted_at=None,
            )
            for num in wanted
        }
        self._check_capacity(
            active_add=sum(1 for task in revived.values() if task.status == "active"), total_add=len(revived)
        )
        prospective = {**self._tasks, **revived}
        self._check_cycles(prospective, set(revived))
        back = set(revived)
        rules, grading = self._referencing(back)
        dependents = tuple(
            sorted(task.num for task in prospective.values() if task.num not in back and back & set(task.depends_on))
        )
        for num, task in revived.items():
            del self._deleted[num]
            self._tasks[num] = task
        self._touch()
        return RestoreTasksResult(
            restored=tuple(wanted), tasks=tuple(revived.values()), rules=rules, grading=grading, dependents=dependents
        )

    def _clear_set(self, clear: Iterable[str]) -> tuple[str, ...]:
        if isinstance(clear, str | bytes) or not isinstance(clear, Iterable):
            raise ModelError(f"clear: ожидался список имён полей, получено {clear!r}")
        names = tuple(dict.fromkeys(clear))
        for name in names:
            if name not in CLEARABLE_FIELDS:
                raise _bad("clear", f"очищать можно только поля: {', '.join(CLEARABLE_FIELDS)}; получено {name!r}")
        return names

    def _check_window(self, deadline: dt.datetime | None, not_before: dt.datetime | None) -> None:
        if deadline is not None and not_before is not None and deadline <= not_before:
            raise _bad("deadline", "срок должен быть позже «не раньше» (not_before)")

    def _priority(self, priority: Any) -> str:
        if priority not in PRIORITIES:
            raise _bad("priority", f"допустимо одно из: {', '.join(PRIORITIES)}; получено {priority!r}")
        return priority

    def _late(self, task: Task | None, allowed: bool | None, percent: int | None) -> tuple[bool, int, tuple[str, ...]]:
        """Опоздание: `(late_allowed, late_percent, замечания)` по переданным значениям и прежним полям задачи.

        `allowed=None`: опоздание разрешено, если `percent > 0`; иначе остаётся как было. Запрещённое опоздание
        обнуляет долю; `percent > 0` при явном запрете — противоречие. Разрешено без `percent` — прежняя доля
        (у новой задачи — 0 %, с замечанием).
        """
        if percent is not None:
            percent = check_int("late_percent", percent)
            if not 0 <= percent <= LATE_PERCENT_MAX:
                raise _bad("late_percent", f"допустимо от 0 до {LATE_PERCENT_MAX} процентов; получено {percent}")
        if allowed is not None:
            allowed = check_bool("late_allowed", allowed)
        was_allowed = False if task is None else task.late_allowed
        was_percent = 0 if task is None else task.late_percent
        if allowed is None:
            allowed = True if (percent or 0) > 0 else was_allowed
        if not allowed:
            if percent:
                raise _bad("late_percent", "доля баллов при опоздании имеет смысл только при late=allowed", "conflict")
            return False, 0, ()
        if percent is not None:
            return True, percent, ()
        if was_allowed:
            return True, was_percent, ()
        return True, 0, ("опоздание разрешено, доля баллов 0 %: укажите late_percent, если часть баллов засчитывается",)

    def _session_bounds(self, low: int | None, high: int | None) -> tuple[int | None, int | None]:
        """Границы одной сессии делимой задачи (минуты): `min ≤ max`, каждая из `5 мин … 200 ч`."""
        new_low = None if low is None else _minutes("min_session_min", low)
        new_high = None if high is None else _minutes("max_session_min", high)
        if new_low is not None and new_high is not None and new_low > new_high:
            raise _bad(
                "min_session_hours",
                f"минимальная сессия ({new_low} мин) больше максимальной ({new_high} мин)",
                "conflict",
            )
        if (
            new_low is not None and new_high is None and new_low > DEFAULT_MAX_SESSION_MIN
        ):  # иначе решатель молча урежет минимум
            raise _bad(
                "min_session_hours",
                f"минимальная сессия ({new_low} мин) больше максимальной по умолчанию ({DEFAULT_MAX_SESSION_MIN} мин): "
                "укажите и max_session_hours не меньше минимума",
                "conflict",
            )
        return new_low, new_high
