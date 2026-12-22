from __future__ import annotations

from types import MappingProxyType
from typing import Any, Final

from ..limits import MAX_LIST_ITEMS, WEEKDAYS

# константы

# Поля, которые `update_task` умеет очищать; имена — как у аргументов `add_task` / `update_task`.
CLEARABLE_FIELDS: Final = (
    "deadline", "course", "kind", "points", "not_before", "after", "min_session_hours", "max_session_hours",
)  # fmt: skip
_CLEAR_ARGUMENT: Final = MappingProxyType(  # какой аргумент `update_task` противоречит очистке поля
    {
        "deadline": "deadline", "course": "course", "kind": "kind", "points": "points", "not_before": "not_before",
        "after": "after", "min_session_hours": "min_session_min", "max_session_hours": "max_session_min",
    }
)  # fmt: skip
_TASK_FIELD_OF_CLEAR: Final = MappingProxyType(
    {
        "deadline": "deadline", "course": "course", "kind": "kind", "points": "points", "not_before": "not_before",
        "after": "depends_on", "min_session_hours": "min_session_min", "max_session_hours": "max_session_min",
    }
)  # fmt: skip

STATUS_FILTERS: Final = ("active", "done", "deleted", "all")  # значения `status` у `list_tasks`
SPLITTABLE_OVER_MIN: Final = 120  # `splittable` без значения — «да» для задач длиннее 2 часов
SCHEDULE_MAX_DAYS: Final = 14  # `get_schedule`: не больше стольких суток за вызов
# Часов занятий как настройки нет: решателю доступны все сутки, время суток ограничивают правила
# (`no_work` / `only_work`) и занятое время.
_ALL_DAY: Final = tuple((day, (("00:00", "24:00"),)) for day in WEEKDAYS)
SCHEDULE_DEFAULT_DAYS: Final = 7  # без `date_to` — неделя от `date_from`
MAX_AFTER: Final = MAX_LIST_ITEMS  # предшественников у одной задачи
_LISTED_IDS: Final = 12  # сколько идентификаторов называют тексты ошибок («есть: T1, T2, …»)
_EDITED_BY_NAME: Final = ("title",)  # правки только этих полей решение не меняют: перестроение не нужно


class _Diff:
    """Что изменилось в копии относительно состояния, прочитанного в начале хода."""

    __slots__ = ("events_delete", "events_upsert", "profile", "rules_delete", "rules_upsert", "schedule", "tasks")

    def __init__(self, **values: Any) -> None:
        for name in self.__slots__:
            setattr(self, name, values[name])

    def empty(self) -> bool:
        return not (
            self.tasks or self.rules_upsert or self.rules_delete or self.events_upsert or self.events_delete
            or self.profile or self.schedule is not None
        )  # fmt: skip
