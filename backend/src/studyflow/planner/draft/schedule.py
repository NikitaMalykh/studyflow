from __future__ import annotations

import datetime as dt
from collections.abc import Sequence
from dataclasses import replace
from typing import Any

from studyflow.solver.problem import Problem, Solution, SolveParams

from ...core.config import Settings
from ..calendar import make_grid
from ..frozen import thaw
from ..lang import referenced_but_missing
from ..limits import PAST_KEEP_DAYS
from ..model import Schedule, ScheduleItem, Task, require_utc
from ..values import local_date_of
from .results import ApplyResult, DraftStateError
from .state import _ALL_DAY
from .validation import _sorted_values


class ScheduleOperations:
    # решатель

    def _problem_tasks(self) -> tuple[Task, ...]:
        """Задачи условия: активные и выполненные; ожидание неактивной задачи (удалённой, стёртой) исключено."""
        out = []
        for task in _sorted_values(self._tasks.values()):
            alive = tuple(dep for dep in task.depends_on if dep in self._tasks)
            out.append(task if alive == task.depends_on else replace(task, depends_on=alive))
        return tuple(out)

    def _previous(self, now: dt.datetime) -> tuple[ScheduleItem, ...]:
        if self._schedule is None:
            return ()
        future = (item for item in self._schedule.items if item.end > now)
        return tuple(sorted(future, key=lambda item: (item.task, item.start, item.end)))  # порядок `Problem.previous`

    def problem(self, now: dt.datetime, settings: Settings) -> Problem:
        """Собрать неизменяемое условие решателя из рабочей копии.
        Порядок по номерам стабилизирует input_hash. Ограничения времени задают правила.
        Из прошлого расписания переносим только сессии, которые ещё не закончились."""
        now = require_utc("now", now)
        return Problem(
            now=now,
            timezone=self._profile.timezone,
            work_hours=_ALL_DAY,
            grid_minutes=settings.grid_minutes,
            horizon_days_min=settings.horizon_days_min,
            horizon_days_max=settings.horizon_days_max,
            events=_sorted_values(self._events.values()),
            tasks=self._problem_tasks(),
            rules=tuple(rule for rule in _sorted_values(self._rules.values()) if rule.enabled),
            grading=self._profile.grading,
            previous=self._previous(now),
            params=SolveParams.from_settings(settings),
        )

    def _problem_is_current(self, problem: Problem) -> bool:
        return (
            problem.timezone == self._profile.timezone
            and problem.grading == self._profile.grading
            and problem.events == _sorted_values(self._events.values())
            and problem.tasks == self._problem_tasks()
            and problem.rules == tuple(rule for rule in _sorted_values(self._rules.values()) if rule.enabled)
            and problem.previous == self._previous(problem.now)
        )

    def _inactive_refs(self, problem: Problem) -> list[dict[str, Any]]:
        """Правила и формулы условия со ссылками на задачи, которых в условии нет (удалены или стёрты)."""
        alive = {task.num for task in problem.tasks}
        refs: list[dict[str, Any]] = []
        for rule in problem.rules:
            missing = sorted(referenced_but_missing(rule.spec, alive))
            if missing:
                refs.append({"rule": rule.num, "tasks": missing})
        for key in sorted(problem.grading):
            missing = sorted(referenced_but_missing(problem.grading[key]["formula"], alive))
            if missing:
                refs.append({"formula": key, "tasks": missing})
        return refs

    def apply_solution(
        self, problem: Problem, solution: Solution, *, now: dt.datetime, turn_id: str | None
    ) -> ApplyResult:
        """Применить результат к рабочей копии. В пределах хода повторная сборка
        заменяет промежуточное расписание под тем же номером версии.
        При сбое сохраняем прежнее расписание с отметкой rebuild_failed.
        При отмене копия остаётся несогласованной, решение о фиксации принимает оркестратор."""
        now = require_utc("now", now)
        if not isinstance(problem, Problem) or not isinstance(solution, Solution):
            raise TypeError("apply_solution(problem: Problem, solution: Solution, …)")
        if problem.now != now:
            raise DraftStateError("момент перестроения не совпадает с «сейчас» условия решателя")
        if not self._problem_is_current(problem):
            raise DraftStateError(
                "условие решателя устарело: копия менялась после problem() или расписание уже применено"
            )
        previous = self._schedule
        start = _first_slot(now, problem)
        if solution.status == "failed" and solution.failure == "cancelled":
            return ApplyResult(
                status="cancelled", now=now, start=start, failure="cancelled", previous=previous,
                version=None if previous is None else previous.version,
            )  # fmt: skip
        if solution.status == "failed":
            if self._profile.stale_reason != "rebuild_failed":
                self._profile = replace(self._profile, stale_reason="rebuild_failed")
            self._dirty = False
            heavy = solution.stats.get("heavy_rules", ())
            if isinstance(rule := solution.stats.get("rule"), int) and not isinstance(rule, bool):
                heavy = (
                    rule,
                )  # отказ сборки назвал правило (invalid_problem): модель сможет его упростить или удалить
            return ApplyResult(
                status="failed",
                now=now,
                start=start,
                failure=solution.failure,
                previous=previous,
                version=None if previous is None else previous.version,
                heavy_rules=tuple(n for n in heavy if isinstance(n, int) and not isinstance(n, bool))
                if isinstance(heavy, Sequence)
                else (),
            )
        assert solution.horizon_start is not None and solution.horizon_end is not None
        if (
            self._new_schedule is not None
        ):  # второе перестроение в этом ходе заменяет первое под тем же номером: в хранилище пойдёт одна версия
            version = self._new_schedule.version
        else:
            version = max(self._profile.next_version, 1 if previous is None else previous.version + 1)
        report = solution.report()
        report["inactive_refs"] = self._inactive_refs(problem)
        # Прошлое не пересчитывается: прошедшие сессии прежней версии переходят в новую как есть, но не старше
        # `PAST_KEEP_DAYS` суток; разовые события старше этого срока и еженедельные с давно истёкшим `valid_to` стираются.
        cutoff = local_date_of(now, problem.timezone) - dt.timedelta(days=PAST_KEEP_DAYS)
        past = (
            ()
            if previous is None
            else tuple(
                item
                for item in previous.items
                if item.end <= now and local_date_of(item.start, problem.timezone) >= cutoff
            )
        )
        for num in [num for num, event in self._events.items() if (event.date or event.valid_to or cutoff) < cutoff]:
            del self._events[num]  # разовые в прошлом и еженедельные с истёкшим сроком действия
        schedule = Schedule(
            version=version,
            built_at=now,
            timezone=problem.timezone,
            horizon_start=solution.horizon_start,
            horizon_end=solution.horizon_end,
            items=(*past, *solution.items),
            input_hash=problem.input_hash(),
            report=report,
            solver=thaw(solution.stats),
            problem=problem.to_json(),
            turn_id=turn_id,
        )
        self._profile = replace(self._profile, next_version=version + 1, stale_reason=None)
        self._schedule = schedule
        self._new_schedule = schedule
        self._dirty = False
        return ApplyResult(status="ok", now=now, start=start, schedule=schedule, previous=previous, version=version)


def _first_slot(now: dt.datetime, problem: Problem) -> dt.datetime:
    """Первый слот сетки решателя не раньше `now`: с него новое расписание можно сравнивать со старым."""
    grid = make_grid(now, problem.timezone, 1, problem.grid_minutes)
    return grid.moment(grid.now_slot)
