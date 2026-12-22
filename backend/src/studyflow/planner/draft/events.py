from __future__ import annotations

import datetime as dt
from collections.abc import Iterable
from dataclasses import replace
from typing import Any

from ..checks import ModelError, check_int
from ..limits import EVENT_PRIORITY_MAX
from ..model import Event, require_utc
from ..values import ArgError, clean_event_title, local_date_of, parse_time_range
from .results import DeleteEventsResult, DraftError, EventResult
from .validation import _bad, _label, _weekdays


class EventOperations:
    # занятое время

    def add_event(
        self,
        title: str,
        time_from: str,
        time_to: str,
        *,
        weekdays: Iterable[int] | None = None,
        date: dt.date | None = None,
        valid_from: dt.date | None = None,
        valid_to: dt.date | None = None,
        now: dt.datetime | None = None,
        priority: int | None = None,
    ) -> EventResult:
        """Занятое время: еженедельное (`weekdays`) либо разовое (`date`) — ровно одно из двух.

        `time_from` / `time_to` — местное «ЧЧ:ММ» (конец допускает 24:00); `valid_from` / `valid_to` — границы
        действия еженедельного события (включительно). С `now` разовое событие принимается только в окне
        планирования: не позже последнего дня горизонта (`horizon_days_max` суток, считая сегодня).
        `priority` — 0…20 (см. `Event`), без значения — 20: пропускать нельзя.
        """
        if len(self._events) >= self._settings.max_events:
            raise DraftError(
                f"достигнут предел {self._settings.max_events} событий занятого времени: удалите ненужные (delete_events)",
                code="limit_events",
            )
        num = self._next_id("next_event", "занятого времени")
        name = _label(clean_event_title, title, "title")
        try:
            low, high = parse_time_range(time_from, time_to, start_field="time_from", end_field="time_to")
        except ArgError as exc:
            raise DraftError(str(exc), code="bad_value", field=exc.field) from None
        if (weekdays is None) == (date is None):
            raise DraftError("нужно ровно одно из weekdays (еженедельно) и date (разово)", code="conflict")
        days: tuple[int, ...] | None = None
        if weekdays is not None:
            days = _weekdays("weekdays", weekdays)
            if not days:
                raise _bad(
                    "weekdays", "список пуст: нужен хотя бы один день недели (1 — понедельник … 7 — воскресенье)"
                )
        if date is not None and (valid_from is not None or valid_to is not None):
            raise _bad(
                "valid_from", "границы действия valid_from / valid_to бывают только у еженедельных событий", "conflict"
            )
        if date is not None and now is not None:
            last = local_date_of(require_utc("now", now), self._profile.timezone) + dt.timedelta(
                days=self._settings.horizon_days_max - 1
            )
            if date > last:
                raise _bad(
                    "date",
                    f"планирование доступно только до {last.isoformat()} включительно: событие на {date.isoformat()} добавить пока нельзя",
                )
        if valid_from is not None and valid_to is not None and valid_to < valid_from:
            raise _bad("valid_to", "valid_to раньше valid_from")
        event = Event(
            num=num, title=name, time_from=low, time_to=high, weekdays=days, date=date, valid_from=valid_from, valid_to=valid_to,
            priority=EVENT_PRIORITY_MAX if priority is None else self._event_priority(priority),
        )  # fmt: skip
        self._events[num] = event
        self._profile = replace(self._profile, next_event=num + 1)
        self._touch()
        return EventResult(num=num, event=event)

    @staticmethod
    def _event_priority(value: Any) -> int:
        if isinstance(value, bool) or not isinstance(value, int) or not (0 <= value <= EVENT_PRIORITY_MAX):
            raise _bad(
                "priority", f"приоритет занятого времени — целое от 0 до {EVENT_PRIORITY_MAX}, получено {value!r}"
            )
        return value

    def set_event_priority(self, nums: Iterable[int], priority: int) -> tuple[Event, ...]:
        """Задать приоритет (0…20) перечисленным событиям; возвращает их новый вид."""
        value = self._event_priority(priority)
        if isinstance(nums, str | bytes) or not isinstance(nums, Iterable):
            raise ModelError(f"ids: ожидался список номеров, получено {nums!r}")
        unique = list(dict.fromkeys(check_int("ids[]", num, 1) for num in nums))
        if not unique:
            raise DraftError("список ids пуст: назовите события", code="empty_list", field="ids")
        updated = tuple(replace(self._event_ref(num, "ids"), priority=value) for num in unique)
        if any(self._events[event.num] != event for event in updated):
            for event in updated:
                self._events[event.num] = event
            self._touch()
        return updated

    def skip_events(self, nums: Iterable[int], dates: Iterable[dt.date], *, undo: bool = False) -> tuple[Event, ...]:
        """Еженедельные события не действуют в перечисленные даты (`undo` — вернуть их в эти даты).

        Каждая дата должна приходиться хотя бы на одно из событий (его день недели и срок действия): иначе пропуск
        ничего бы не изменил, а модель сообщила бы пользователю о несделанном. Событие, на которое дата не
        приходится, она не затрагивает.
        """
        if isinstance(nums, str | bytes) or not isinstance(nums, Iterable):
            raise ModelError(f"ids: ожидался список номеров, получено {nums!r}")
        events = [self._event_ref(num, "ids") for num in dict.fromkeys(check_int("ids[]", num, 1) for num in nums)]
        days = sorted(set(dates))
        if not events or not days:
            raise DraftError(
                "нужны и ids, и dates: какие события и в какие даты пропускаются", code="empty_list", field="ids"
            )
        for event in events:
            if event.date is not None:
                raise _bad("ids", f"E{event.num} — разовое событие: его не пропускают, а удаляют (delete_events)")
        updated: list[Event] = []
        for day in days:
            if not any(replace(event, skip_dates=()).applies(day) for event in events):
                raise _bad(
                    "dates",
                    f"{day.isoformat()} не приходится ни на одно из названных событий (день недели или срок действия не тот)",
                )
        for event in events:
            mine = {day for day in days if replace(event, skip_dates=()).applies(day)}
            new = tuple(sorted(set(event.skip_dates) - mine if undo else set(event.skip_dates) | mine))
            updated.append(replace(event, skip_dates=new[-60:]))
        if any(self._events[event.num] != event for event in updated):
            for event in updated:
                self._events[event.num] = event
            self._touch()
        return tuple(updated)

    def delete_events(self, nums: Iterable[int]) -> DeleteEventsResult:
        """Удалить занятое время насовсем."""
        if isinstance(nums, str | bytes) or not isinstance(nums, Iterable):
            raise ModelError(f"ids: ожидался список номеров, получено {nums!r}")
        unique = list(dict.fromkeys(check_int("ids[]", num, 1) for num in nums))
        if not unique:
            raise DraftError("список ids пуст: назовите события для удаления", code="empty_list", field="ids")
        victims = tuple(self._event_ref(num, "ids") for num in unique)
        for event in victims:
            del self._events[event.num]
        self._touch()
        return DeleteEventsResult(deleted=tuple(event.num for event in victims), events=victims)
