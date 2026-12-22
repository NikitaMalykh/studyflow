from __future__ import annotations

import datetime as dt
from dataclasses import dataclass
from typing import Any, Literal

from ..model import Event, Rule, Schedule, ScheduleItem, Task

# ошибки


class DraftError(ValueError):
    """Операция отклонена: **ошибка для модели**. `str(error)` — русский текст, что не так и что допустимо.

    `code` — машинный признак причины (`unknown_task`, `deleted_task`, `limit_tasks`, `dependency_cycle`, …);
    `field` — имя аргумента, если ошибка относится к одному из них. Копия при этом не изменена.
    """

    def __init__(self, message: str, *, code: str = "rejected", field: str | None = None) -> None:
        super().__init__(message)
        self.message = message
        self.code = code
        self.field = field

    def __reduce__(self) -> tuple[Any, ...]:
        return (_rebuild_draft_error, (self.message, self.code, self.field))


def _rebuild_draft_error(message: str, code: str, field: str | None) -> DraftError:
    return DraftError(message, code=code, field=field)


class DraftStateError(RuntimeError):
    """**Ошибка кода**, а не модели: копия и условие решателя разошлись (например, `apply_solution` получил
    `Problem`, собранный до последней правки). Модели такой текст не показывают."""


# результаты операций


@dataclass(frozen=True, slots=True)
class TaskResult:
    """Итог `add_task` / `update_task` / `complete_task` / `log_progress`.

    `task` — состояние после операции; `changed=False` — ничего не изменилось (повторная отметка, те же
    значения); `fields` — имена изменённых полей `Task`; `completed` / `reopened` — задача стала выполненной /
    вернулась в работу; `notes` — предупреждения для модели (короткие русские фразы).
    """

    num: int
    task: Task
    changed: bool = True
    created: bool = False
    fields: tuple[str, ...] = ()
    completed: bool = False
    reopened: bool = False
    notes: tuple[str, ...] = ()


@dataclass(frozen=True, slots=True)
class DeleteTasksResult:
    """Итог `delete_tasks`: `tasks` — удалённые (до удаления, со статусом, названием и т. п.).

    `rules` — правила, ссылающиеся на удалённые задачи (в том числе выключенные): они не удаляются и снова
    действуют после `restore_tasks`, пока ссылки неактивны, их молча исключает сборка условия; `grading` —
    ключи предметов, чьи формулы ссылаются на удалённые; `dependents` — задачи, ожидавшие удалённых: ожидание
    снято до восстановления.
    """

    deleted: tuple[int, ...]
    tasks: tuple[Task, ...] = ()
    rules: tuple[int, ...] = ()
    grading: tuple[str, ...] = ()
    dependents: tuple[int, ...] = ()


@dataclass(frozen=True, slots=True)
class RestoreTasksResult:
    """Итог `restore_tasks`: `tasks` — восстановленные; `rules` — правила, ссылки которых снова действуют;
    `dependents` — задачи, чьё ожидание восстановленных снова действует."""

    restored: tuple[int, ...]
    tasks: tuple[Task, ...] = ()
    rules: tuple[int, ...] = ()
    grading: tuple[str, ...] = ()
    dependents: tuple[int, ...] = ()


@dataclass(frozen=True, slots=True)
class RuleResult:
    """Итог `add_rule` / `update_rule`. `warnings` — `lang.selector_warnings`: отбор не совпал ни с одной задачей."""

    num: int
    rule: Rule
    changed: bool = True
    created: bool = False
    fields: tuple[str, ...] = ()
    warnings: tuple[str, ...] = ()


@dataclass(frozen=True, slots=True)
class DeleteRulesResult:
    deleted: tuple[int, ...]
    rules: tuple[Rule, ...] = ()


@dataclass(frozen=True, slots=True)
class EventResult:
    num: int
    event: Event


@dataclass(frozen=True, slots=True)
class DeleteEventsResult:
    deleted: tuple[int, ...]
    events: tuple[Event, ...] = ()


@dataclass(frozen=True, slots=True)
class TimezoneResult:
    """Итог `set_timezone`: `changed` — пояс изменился (расписание устарело); `source_changed` — изменился
    только источник («user» вместо «default»/«browser»)."""

    timezone: str
    changed: bool
    source_changed: bool = False


@dataclass(frozen=True, slots=True)
class GradingResult:
    """Итог `set_grading`: `key` — ключ предмета (`""` — задачи без предмета); `cleared` — формула удалена."""

    key: str
    course: str | None
    changed: bool
    cleared: bool = False
    warnings: tuple[str, ...] = ()


@dataclass(frozen=True, slots=True)
class ScheduleWindow:
    """Выборка `get_schedule`: местные даты `date_from`…`date_to` включительно, не больше `SCHEDULE_MAX_DAYS`.

    `sessions` — сессии активных задач, начавшиеся в эти сутки, по `(start, task)`; `version` — `None`, если
    расписания нет; `stale` — расписание не отражает данные (правки без перестроения, смена даты, неудача).
    """

    date_from: dt.date
    date_to: dt.date
    timezone: str
    version: int | None
    stale: bool
    sessions: tuple[ScheduleItem, ...]


@dataclass(frozen=True, slots=True)
class ApplyResult:
    """Итог `apply_solution`.

    * `status`: `ok` — новая версия записана в копию; `failed` — прежнее расписание осталось, выставлен
      `stale_reason = "rebuild_failed"`; `cancelled` — решение отменено (`failure == "cancelled"`), копия не
      изменена и **остаётся грязной**: вызывающий решает, что делать с ходом.
    * `failure` — код из `solver.problem.FAILURE_CODES` (только у `failed` и `cancelled`);
    * `schedule` — новая версия (`ok`); `previous` — расписание до применения (может быть `None`);
    * `version` — номер версии, которая действует после применения (новая либо прежняя, либо `None`);
    * `start` — момент, с которого сравниваются расписания: первый слот сетки не раньше `now`;
    * `heavy_rules` — номера самых «тяжёлых» правил при `failure == "model_too_large"` (из `stats`) либо правило,
      названное отказом `invalid_problem` (`stats.rule`).
    """

    status: Literal["ok", "failed", "cancelled"]
    now: dt.datetime
    start: dt.datetime
    failure: str | None = None
    schedule: Schedule | None = None
    previous: Schedule | None = None
    version: int | None = None
    heavy_rules: tuple[int, ...] = ()
