from __future__ import annotations

import datetime as dt
import itertools
import json
import re
from collections.abc import Iterable, Mapping, Sequence
from dataclasses import dataclass, field
from decimal import Decimal, InvalidOperation
from typing import Any, Final, Literal

from .checks import (
    ModelError,
    check_bool,
    check_choice,
    check_int,
    check_opt_int,
    check_opt_text,
    check_text,
    exact_keys,
    json_list,
    put,
)
from .frozen import FrozenDict, freeze, frozen_mapping, thaw
from .limits import (
    EVENT_PRIORITY_MAX,
    ID_MAX,
    LATE_PERCENT_MAX,
    POINTS_DECIMALS,
    POINTS_MAX,
    PRIORITIES,
    RULE_WEIGHT_DEFAULT,
    RULE_WEIGHT_MAX,
    RULE_WEIGHT_MIN,
    STALE_REASONS,
    TASK_STATUSES,
    TIMEZONE_SOURCES,
    WEEKDAYS,
)

UTC: Final = dt.UTC

Priority = Literal["low", "normal", "high", "must"]
TaskStatus = Literal["active", "done", "deleted"]

_POINTS_QUANT: Final = Decimal(1).scaleb(-POINTS_DECIMALS)  # Decimal("0.01")
_POINTS_TEXT: Final = re.compile(r"[0-9]{1,7}\.[0-9]{2}")  # только ASCII-цифры (security-resources/A6)
_HHMM: Final = re.compile(r"(?:[01][0-9]|2[0-3]):[0-5][0-9]")


def _ids(name: str, value: Any, *, lo: int = 1, hi: int = ID_MAX) -> tuple[int, ...]:
    """Набор номеров: по возрастанию, без повторов (порядок не несёт смысла, а хэш должен быть устойчив)."""
    if isinstance(value, (str, bytes)) or not isinstance(value, Iterable):
        raise ModelError(f"{name}: ожидался список номеров, получено {value!r}")
    return tuple(sorted({check_int(f"{name}[]", item, lo, hi) for item in value}))


def _key_of(item: Any) -> int | None:
    return getattr(item, "num", None)


def _by_num(name: str, value: Any, cls: type) -> FrozenDict:
    """Словарь `{num: объект}` из словаря или из списка объектов; номера совпадают с `num` объектов."""
    items = list(value.items()) if isinstance(value, Mapping) else [(_key_of(o), o) for o in value]
    out: dict[int, Any] = {}
    for num, obj in items:
        if not isinstance(obj, cls):
            raise ModelError(f"{name}: ожидался {cls.__name__}, получено {obj!r}")
        if num != obj.num:
            raise ModelError(f"{name}: ключ {num} не совпадает с номером {obj.num}")
        if num in out:
            raise ModelError(f"{name}: номер {num} повторяется")
        out[num] = obj
    return frozen_mapping(out)


def tuple_by_num(name: str, value: Any, cls: type) -> tuple[Any, ...]:
    """Кортеж объектов по возрастанию `num`, номера не повторяются."""
    items = list(value)
    for obj in items:
        if not isinstance(obj, cls):
            raise ModelError(f"{name}: ожидался {cls.__name__}, получено {obj!r}")
    items.sort(key=_key_of)
    for left, right in itertools.pairwise(items):
        if left.num == right.num:
            raise ModelError(f"{name}: номер {left.num} повторяется")
    return tuple(items)


# время


def as_utc(name: str, value: dt.datetime | None) -> dt.datetime | None:
    """Момент времени в UTC; `None` остаётся `None`; время без пояса — `ModelError`."""
    if value is None:
        return None
    if not isinstance(value, dt.datetime):
        raise ModelError(f"{name}: ожидался datetime, получено {value!r}")
    if value.tzinfo is None or value.utcoffset() is None:
        raise ModelError(f"{name}: время без пояса недопустимо (нужен datetime с поясом; внутри — UTC)")
    return value.astimezone(UTC)


def require_utc(name: str, value: dt.datetime | None) -> dt.datetime:
    """То же, что `as_utc`, но `None` недопустим."""
    moment = as_utc(name, value)
    if moment is None:
        raise ModelError(f"{name}: момент времени обязателен")
    return moment


def utc_iso(value: dt.datetime) -> str:
    """Канонический JSON-вид момента: `2026-11-18T07:15:30Z` (с микросекундами, только если они есть)."""
    moment = require_utc("момент", value)
    text = moment.isoformat(timespec="microseconds" if moment.microsecond else "seconds")
    return text.removesuffix("+00:00") + "Z"


def _iso_or_none(value: dt.datetime | None) -> str | None:
    return None if value is None else utc_iso(value)


def parse_utc(name: str, text: Any) -> dt.datetime:
    """Момент из строки ISO 8601; пояс обязателен (`Z` или смещение), результат — UTC."""
    if not isinstance(text, str):
        raise ModelError(f"{name}: ожидалась строка с моментом времени, получено {text!r}")
    try:
        moment = dt.datetime.fromisoformat(text)
    except ValueError:
        raise ModelError(f"{name}: не момент времени ISO 8601: {text!r}") from None
    return require_utc(name, moment)


def _parse_utc_or_none(name: str, text: Any) -> dt.datetime | None:
    return None if text is None else parse_utc(name, text)


def _date_or_none(name: str, value: Any) -> dt.date | None:
    if value is None:
        return None
    if isinstance(value, dt.datetime) or not isinstance(value, dt.date):
        raise ModelError(f"{name}: ожидалась дата без времени, получено {value!r}")
    return value


def _parse_date_or_none(name: str, text: Any) -> dt.date | None:
    if text is None:
        return None
    try:
        return dt.date.fromisoformat(text)
    except (TypeError, ValueError):
        raise ModelError(f"{name}: ожидалась дата ГГГГ-ММ-ДД, получено {text!r}") from None


def canonical_json(value: Any) -> str:
    """Канонический JSON: ключи по порядку, без пробелов, кириллица как есть, NaN запрещён.

    Из него считается `Problem.input_hash()`: одно состояние данных — одна строка, при любом
    порядке ключей на входе.
    """
    return json.dumps(value, sort_keys=True, separators=(",", ":"), ensure_ascii=False, allow_nan=False)


# окна решателя (`Problem.work_hours`)


def _minutes(name: str, text: Any, *, end: bool) -> int:
    if not isinstance(text, str) or not (_HHMM.fullmatch(text) or (end and text == "24:00")):
        raise ModelError(f"{name}: ожидалось время суток «ЧЧ:ММ» (для конца допустимо 24:00), получено {text!r}")
    return int(text[:2]) * 60 + int(text[3:])


def _day_of(key: Any) -> int:
    if isinstance(key, str) and key.isascii() and key.isdigit():
        key = int(key)
    if isinstance(key, bool) or not isinstance(key, int) or key not in WEEKDAYS:
        raise ModelError(f"часы занятий: день недели должен быть 1…7, получено {key!r}")
    return key


def normalize_work_hours(value: Any) -> FrozenDict:
    """Канонический недельный шаблон: `{1…7: ((с, до), …)}`, все семь дней, промежутки по возрастанию.

    Принимает словарь `{день: [[с, до], …]}` (ключи — числа или строки `"1"`…`"7"`, как в JSON)
    или последовательность пар `(день, промежутки)`; недостающие дни — пустые. Пустой промежуток
    (`до ≤ с`), неверное время и пересечения — `ModelError`. Соприкасающиеся промежутки допустимы.
    """
    pairs = list(value.items()) if isinstance(value, Mapping) else list(value)
    days: dict[int, tuple[tuple[str, str], ...]] = {}
    for day_key, intervals in pairs:
        day = _day_of(day_key)
        if day in days:
            raise ModelError(f"часы занятий: день {day} указан дважды")
        parsed: list[tuple[int, int, str, str]] = []
        for item in intervals:
            if isinstance(item, (str, bytes)) or not isinstance(item, Sequence) or len(item) != 2:
                raise ModelError(f"часы занятий, день {day}: ожидалась пара [с, до], получено {item!r}")
            start, stop = item
            low = _minutes(f"часы занятий, день {day}", start, end=False)
            high = _minutes(f"часы занятий, день {day}", stop, end=True)
            if high <= low:
                raise ModelError(f"часы занятий, день {day}: промежуток {start}–{stop} пуст или перевёрнут")
            parsed.append((low, high, start, stop))
        parsed.sort()
        for left, right in itertools.pairwise(parsed):
            if left[1] > right[0]:
                raise ModelError(f"часы занятий, день {day}: промежутки {left[2]}–{left[3]} и {right[2]}–{right[3]} пересекаются")
        days[day] = tuple((start, stop) for _, _, start, stop in parsed)
    return frozen_mapping({day: days.get(day, ()) for day in WEEKDAYS})


def work_hours_to_json(work_hours: Mapping[int, Any]) -> dict[str, list[list[str]]]:
    """`{"1": [["17:00", "21:00"]], …, "7": []}` — вид в БД и в `GET /api/plan`."""
    return {str(day): [[start, stop] for start, stop in intervals] for day, intervals in sorted(work_hours.items())}


# задача


def _points(value: Any) -> Decimal | None:
    if value is None:
        return None
    if isinstance(value, bool) or not isinstance(value, (int, Decimal)):
        raise ModelError(f"баллы: ожидалось Decimal или целое число, получено {value!r}")
    try:
        number = Decimal(value)
        if not number.is_finite():
            raise ModelError(f"баллы: число должно быть конечным, получено {value!r}")
        rounded = number.quantize(_POINTS_QUANT)
    except InvalidOperation:
        raise ModelError(f"баллы: слишком большое число {value!r}") from None
    if rounded != number:
        raise ModelError(f"баллы: не больше {POINTS_DECIMALS} знаков после запятой, получено {value!r}")
    if not Decimal(0) <= rounded <= POINTS_MAX:
        raise ModelError(f"баллы: допустимо 0…{POINTS_MAX}, получено {value!r}")
    return rounded


_TASK_KEYS: Final = (
    "num", "title", "duration_min", "course", "kind", "done_min", "deadline", "late_allowed", "late_percent",
    "not_before", "points", "priority", "splittable", "min_session_min", "max_session_min", "depends_on",
    "status", "completed_at", "deleted_at", "created_at",
)  # fmt: skip


@dataclass(frozen=True, slots=True)
class Task:
    """Учебная задача. `num` — число из идентификатора `T<num>`; остаток работы — `remaining_min`."""

    num: int
    title: str
    duration_min: int
    course: str | None = None
    kind: str | None = None
    done_min: int = 0
    deadline: dt.datetime | None = None
    late_allowed: bool = False
    late_percent: int = 0
    not_before: dt.datetime | None = None
    points: Decimal | None = None  # ровно два знака (Decimal("10.00")); None — задача без баллов
    priority: Priority = "normal"
    splittable: bool = False
    min_session_min: int | None = None  # None — DEFAULT_MIN_SESSION_MIN (60)
    max_session_min: int | None = None  # None — DEFAULT_MAX_SESSION_MIN (180)
    depends_on: tuple[int, ...] = ()  # номера задач; по возрастанию, без повторов
    status: TaskStatus = "active"
    completed_at: dt.datetime | None = None
    deleted_at: dt.datetime | None = None
    created_at: dt.datetime | None = None

    def __post_init__(self) -> None:
        num = check_int("задача: номер", self.num, 1, ID_MAX)
        depends = _ids(f"T{num}: зависимости", self.depends_on)
        if num in depends:
            raise ModelError(f"T{num}: задача не может зависеть от самой себя")
        min_session = check_opt_int(f"T{num}: min_session_min", self.min_session_min, 1)
        max_session = check_opt_int(f"T{num}: max_session_min", self.max_session_min, 1)
        if min_session is not None and max_session is not None and min_session > max_session:
            raise ModelError(f"T{num}: минимальная сессия {min_session} больше максимальной {max_session}")
        put(
            self,
            num=num,
            title=check_text(f"T{num}: название", self.title),
            duration_min=check_int(f"T{num}: duration_min", self.duration_min, 1),
            course=check_opt_text(f"T{num}: предмет", self.course),
            kind=check_opt_text(f"T{num}: вид", self.kind),
            done_min=check_int(f"T{num}: done_min", self.done_min, 0),
            deadline=as_utc(f"T{num}: срок", self.deadline),
            late_allowed=check_bool(f"T{num}: late_allowed", self.late_allowed),
            late_percent=check_int(f"T{num}: late_percent", self.late_percent, 0, LATE_PERCENT_MAX),
            not_before=as_utc(f"T{num}: не раньше", self.not_before),
            points=_points(self.points),
            priority=check_choice(f"T{num}: важность", self.priority, PRIORITIES),
            splittable=check_bool(f"T{num}: splittable", self.splittable),
            min_session_min=min_session,
            max_session_min=max_session,
            depends_on=depends,
            status=check_choice(f"T{num}: статус", self.status, TASK_STATUSES),
            completed_at=as_utc(f"T{num}: completed_at", self.completed_at),
            deleted_at=as_utc(f"T{num}: deleted_at", self.deleted_at),
            created_at=as_utc(f"T{num}: created_at", self.created_at),
        )

    @property
    def remaining_min(self) -> int:
        """Сколько работы осталось (минуты), не меньше нуля."""
        return max(0, self.duration_min - self.done_min)

    def to_json(self) -> dict[str, Any]:
        return {
            "num": self.num,
            "title": self.title,
            "duration_min": self.duration_min,
            "course": self.course,
            "kind": self.kind,
            "done_min": self.done_min,
            "deadline": _iso_or_none(self.deadline),
            "late_allowed": self.late_allowed,
            "late_percent": self.late_percent,
            "not_before": _iso_or_none(self.not_before),
            "points": None if self.points is None else format(self.points, "f"),
            "priority": self.priority,
            "splittable": self.splittable,
            "min_session_min": self.min_session_min,
            "max_session_min": self.max_session_min,
            "depends_on": list(self.depends_on),
            "status": self.status,
            "completed_at": _iso_or_none(self.completed_at),
            "deleted_at": _iso_or_none(self.deleted_at),
            "created_at": _iso_or_none(self.created_at),
        }

    @classmethod
    def from_json(cls, data: Mapping[str, Any]) -> Task:
        exact_keys("задача", data, _TASK_KEYS)
        points = data["points"]
        if points is not None:
            if not isinstance(points, str) or not _POINTS_TEXT.fullmatch(points):
                raise ModelError(f"задача: баллы ожидались строкой вида «10.00», получено {points!r}")
            points = Decimal(points)
        return cls(
            num=data["num"],
            title=data["title"],
            duration_min=data["duration_min"],
            course=data["course"],
            kind=data["kind"],
            done_min=data["done_min"],
            deadline=_parse_utc_or_none("срок", data["deadline"]),
            late_allowed=data["late_allowed"],
            late_percent=data["late_percent"],
            not_before=_parse_utc_or_none("не раньше", data["not_before"]),
            points=points,
            priority=data["priority"],
            splittable=data["splittable"],
            min_session_min=data["min_session_min"],
            max_session_min=data["max_session_min"],
            depends_on=json_list("зависимости", data["depends_on"]),
            status=data["status"],
            completed_at=_parse_utc_or_none("completed_at", data["completed_at"]),
            deleted_at=_parse_utc_or_none("deleted_at", data["deleted_at"]),
            created_at=_parse_utc_or_none("created_at", data["created_at"]),
        )


# правило


@dataclass(frozen=True, slots=True)
class Rule:
    """Правило пользователя. `spec` — проверенное каноническое дерево, `text` строит сервер."""

    num: int
    spec: Mapping[str, Any]  # FrozenDict; обязательное поле "op"
    hard: bool = True
    weight: int = RULE_WEIGHT_DEFAULT  # 1…10, действует только у мягких
    enabled: bool = True
    text: str = ""

    def __post_init__(self) -> None:
        num = check_int("правило: номер", self.num, 1, ID_MAX)
        if not isinstance(self.spec, Mapping) or not isinstance(self.spec.get("op"), str):
            raise ModelError(f"R{num}: spec должен быть объектом с полем op")
        put(
            self,
            num=num,
            spec=freeze(self.spec, f"R{num}.spec"),
            hard=check_bool(f"R{num}: hard", self.hard),
            weight=check_int(f"R{num}: weight", self.weight, RULE_WEIGHT_MIN, RULE_WEIGHT_MAX),
            enabled=check_bool(f"R{num}: enabled", self.enabled),
            text=check_text(f"R{num}: text", self.text, empty=True),
        )

    def to_json(self) -> dict[str, Any]:
        return {
            "num": self.num,
            "spec": thaw(self.spec),
            "hard": self.hard,
            "weight": self.weight,
            "enabled": self.enabled,
            "text": self.text,
        }

    @classmethod
    def from_json(cls, data: Mapping[str, Any]) -> Rule:
        exact_keys("правило", data, ("num", "spec", "hard", "weight", "enabled", "text"))
        return cls(**{key: data[key] for key in ("num", "spec", "hard", "weight", "enabled", "text")})


# занятое время


@dataclass(frozen=True, slots=True)
class Event:
    """Занятое время: еженедельное (`weekdays`) либо разовое (`date`) — ровно одно из двух.

    `time_from`/`time_to` — местное время «ЧЧ:ММ» (`time_to` может быть «24:00»). `valid_from` и
    `valid_to` — необязательные границы действия еженедельного события, даты включительно.
    `priority` — 0…20: насколько нежелательно ставить задачу поверх события (пропускать его). 20 — нельзя
    вовсе (время вырезается из окон), 0 — время считается свободным, между ними — цена за слот во вторичной цели.
    `skip_dates` — даты, в которые еженедельное событие не действует (пользователь пропускает его в этот день).
    """

    num: int
    title: str
    time_from: str
    time_to: str
    weekdays: tuple[int, ...] | None = None  # 1…7, по возрастанию
    date: dt.date | None = None
    valid_from: dt.date | None = None
    valid_to: dt.date | None = None
    priority: int = EVENT_PRIORITY_MAX
    skip_dates: tuple[dt.date, ...] = ()  # по возрастанию, без повторов; только у еженедельных

    def __post_init__(self) -> None:
        num = check_int("событие: номер", self.num, 1, ID_MAX)
        label = f"E{num}"
        if (self.weekdays is None) == (self.date is None):
            raise ModelError(f"{label}: нужно задать ровно одно из weekdays и date")
        low = _minutes(f"{label}: time_from", self.time_from, end=False)
        high = _minutes(f"{label}: time_to", self.time_to, end=True)
        if high <= low:
            raise ModelError(f"{label}: время окончания {self.time_to} не позже начала {self.time_from}")
        weekdays = None
        if self.weekdays is not None:
            weekdays = _ids(f"{label}: weekdays", self.weekdays, lo=1, hi=7)
            if not weekdays:
                raise ModelError(f"{label}: weekdays не должен быть пустым")
        valid_from = _date_or_none(f"{label}: valid_from", self.valid_from)
        valid_to = _date_or_none(f"{label}: valid_to", self.valid_to)
        if valid_from is not None and valid_to is not None and valid_to < valid_from:
            raise ModelError(f"{label}: valid_to раньше valid_from")
        put(
            self,
            num=num,
            title=check_text(f"{label}: название", self.title),
            weekdays=weekdays,
            date=_date_or_none(f"{label}: date", self.date),
            valid_from=valid_from,
            valid_to=valid_to,
            priority=check_int(f"{label}: priority", self.priority, 0, EVENT_PRIORITY_MAX),
            skip_dates=tuple(sorted({_date_or_none(f"{label}: skip_dates", day) for day in self.skip_dates} - {None})),
        )
        if self.skip_dates and self.date is not None:
            raise ModelError(f"{label}: skip_dates бывают только у еженедельных событий")

    def applies(self, day: dt.date) -> bool:
        """Действует ли событие в местные сутки `day` (то же правило у `calendar` и `verify`)."""
        if self.date is not None:
            return self.date == day
        if day in self.skip_dates:
            return False
        if self.valid_from is not None and day < self.valid_from:
            return False
        if self.valid_to is not None and day > self.valid_to:
            return False
        return self.weekdays is not None and day.isoweekday() in self.weekdays

    def to_json(self) -> dict[str, Any]:
        return {
            "num": self.num,
            "title": self.title,
            "time_from": self.time_from,
            "time_to": self.time_to,
            "weekdays": None if self.weekdays is None else list(self.weekdays),
            "date": None if self.date is None else self.date.isoformat(),
            "valid_from": None if self.valid_from is None else self.valid_from.isoformat(),
            "valid_to": None if self.valid_to is None else self.valid_to.isoformat(),
            "priority": self.priority,
            "skip_dates": [day.isoformat() for day in self.skip_dates],
        }

    @classmethod
    def from_json(cls, data: Mapping[str, Any]) -> Event:
        if isinstance(data, Mapping):  # условия, сохранённые до появления приоритета и пропусков
            data = {"priority": EVENT_PRIORITY_MAX, "skip_dates": [], **data}
        exact_keys("событие", data, ("num", "title", "time_from", "time_to", "weekdays", "date", "valid_from", "valid_to", "priority", "skip_dates"))
        weekdays = data["weekdays"]
        return cls(
            num=data["num"],
            title=data["title"],
            time_from=data["time_from"],
            time_to=data["time_to"],
            weekdays=None if weekdays is None else json_list("weekdays", weekdays),
            date=_parse_date_or_none("date", data["date"]),
            valid_from=_parse_date_or_none("valid_from", data["valid_from"]),
            valid_to=_parse_date_or_none("valid_to", data["valid_to"]),
            priority=data["priority"],
            skip_dates=tuple(_parse_date_or_none("skip_dates", day) for day in json_list("skip_dates", data["skip_dates"])),
        )


# профиль


@dataclass(frozen=True, slots=True)
class Profile:
    """Профиль планировщика пользователя (одна строка `planners`).

    Обязателен `timezone`; новый пользователь получает профиль фабрикой `default_profile(...)`.
    """

    timezone: str
    revision: int = 0
    timezone_source: str = "default"  # default | browser | user
    grading: Mapping[str, Mapping[str, Any]] = field(default_factory=FrozenDict)  # {ключ предмета: {"course", "formula"}}
    next_task: int = 1
    next_rule: int = 1
    next_event: int = 1
    next_version: int = 1
    stale_reason: str | None = None  # rebuild_failed | timezone_changed

    def __post_init__(self) -> None:
        if not isinstance(self.grading, Mapping):
            raise ModelError("профиль: grading должен быть объектом")
        stale = self.stale_reason
        if stale is not None:
            check_choice("профиль: stale_reason", stale, STALE_REASONS)
        put(
            self,
            timezone=check_text("профиль: пояс", self.timezone),
            revision=check_int("профиль: revision", self.revision, 0),
            timezone_source=check_choice("профиль: источник пояса", self.timezone_source, TIMEZONE_SOURCES),
            grading=freeze(self.grading, "профиль.grading"),
            next_task=check_int("профиль: next_task", self.next_task, 1),
            next_rule=check_int("профиль: next_rule", self.next_rule, 1),
            next_event=check_int("профиль: next_event", self.next_event, 1),
            next_version=check_int("профиль: next_version", self.next_version, 1),
        )


def default_profile(timezone: str) -> Profile:
    """Профиль нового пользователя: счётчики с единицы. Каждый вызов строит свой объект."""
    return Profile(timezone=timezone)


# расписание


@dataclass(frozen=True, slots=True)
class ScheduleItem:
    """Одна сессия: задача `task` занимается с `start` до `end` (UTC, `end` позже `start`)."""

    task: int
    start: dt.datetime
    end: dt.datetime

    def __post_init__(self) -> None:
        task = check_int("сессия: задача", self.task, 1, ID_MAX)
        start = require_utc(f"сессия T{task}: начало", self.start)
        end = require_utc(f"сессия T{task}: конец", self.end)
        if end <= start:
            raise ModelError(f"сессия T{task}: конец {utc_iso(end)} не позже начала {utc_iso(start)}")
        put(self, task=task, start=start, end=end)

    def sort_key(self) -> tuple[dt.datetime, int, dt.datetime]:
        return (self.start, self.task, self.end)

    def to_json(self) -> dict[str, Any]:
        return {"task": self.task, "start": utc_iso(self.start), "end": utc_iso(self.end)}

    @classmethod
    def from_json(cls, data: Mapping[str, Any]) -> ScheduleItem:
        exact_keys("сессия", data, ("task", "start", "end"))
        return cls(task=data["task"], start=parse_utc("начало", data["start"]), end=parse_utc("конец", data["end"]))


def _items(name: str, value: Iterable[ScheduleItem]) -> tuple[ScheduleItem, ...]:
    items = list(value)
    for item in items:
        if not isinstance(item, ScheduleItem):
            raise ModelError(f"{name}: ожидался ScheduleItem, получено {item!r}")
    items.sort(key=ScheduleItem.sort_key)
    return tuple(items)


@dataclass(frozen=True, slots=True)
class Schedule:
    """Версия расписания: что куда встало и условие, по которому оно построено.

    `items` отсортированы по `(start, task, end)`. `report`, `solver`, `problem` — JSON-значения
    (заморожены); `problem` — результат `Problem.to_json()` (для воспроизведения), `input_hash` —
    `Problem.input_hash()`. `report` строит `Solution.report()` плюс ключи пакета E1.
    """

    version: int
    built_at: dt.datetime
    timezone: str
    horizon_start: dt.datetime
    horizon_end: dt.datetime
    items: tuple[ScheduleItem, ...]
    input_hash: str
    report: Mapping[str, Any] = field(default_factory=FrozenDict)
    solver: Mapping[str, Any] = field(default_factory=FrozenDict)
    problem: Mapping[str, Any] | None = None
    turn_id: str | None = None

    def __post_init__(self) -> None:
        start = require_utc("расписание: начало горизонта", self.horizon_start)
        end = require_utc("расписание: конец горизонта", self.horizon_end)
        if end <= start:
            raise ModelError("расписание: горизонт пуст или перевёрнут")
        if self.problem is not None and not isinstance(self.problem, Mapping):
            raise ModelError("расписание: problem должен быть объектом или None")
        put(
            self,
            version=check_int("расписание: версия", self.version, 1),
            built_at=require_utc("расписание: built_at", self.built_at),
            timezone=check_text("расписание: пояс", self.timezone),
            horizon_start=start,
            horizon_end=end,
            items=_items("расписание: сессии", self.items),
            input_hash=check_text("расписание: input_hash", self.input_hash, empty=True),
            report=freeze(self.report, "расписание.report"),
            solver=freeze(self.solver, "расписание.solver"),
            problem=None if self.problem is None else freeze(self.problem, "расписание.problem"),
            turn_id=check_opt_text("расписание: turn_id", self.turn_id),
        )

    def to_json(self) -> dict[str, Any]:
        return {
            "version": self.version,
            "built_at": utc_iso(self.built_at),
            "timezone": self.timezone,
            "horizon_start": utc_iso(self.horizon_start),
            "horizon_end": utc_iso(self.horizon_end),
            "items": [item.to_json() for item in self.items],
            "input_hash": self.input_hash,
            "report": thaw(self.report),
            "solver": thaw(self.solver),
            "problem": None if self.problem is None else thaw(self.problem),
            "turn_id": self.turn_id,
        }

    @classmethod
    def from_json(cls, data: Mapping[str, Any]) -> Schedule:
        keys = ("version", "built_at", "timezone", "horizon_start", "horizon_end", "items", "input_hash", "report", "solver", "problem", "turn_id")
        exact_keys("расписание", data, keys)
        return cls(
            version=data["version"],
            built_at=parse_utc("built_at", data["built_at"]),
            timezone=data["timezone"],
            horizon_start=parse_utc("начало горизонта", data["horizon_start"]),
            horizon_end=parse_utc("конец горизонта", data["horizon_end"]),
            items=tuple(ScheduleItem.from_json(item) for item in json_list("сессии", data["items"])),
            input_hash=data["input_hash"],
            report=data["report"],
            solver=data["solver"],
            problem=data["problem"],
            turn_id=data["turn_id"],
        )


# состояние и фиксация


@dataclass(frozen=True, slots=True)
class PlanInfo:
    """Сведения для `hello` и события `plan`: `{"revision": 41, "version": 12}`."""

    revision: int = 0  # 0 — у пользователя ещё ничего нет
    version: int | None = None  # номер текущей версии расписания

    def __post_init__(self) -> None:
        put(self, revision=check_int("PlanInfo.revision", self.revision, 0), version=check_opt_int("PlanInfo.version", self.version, 1))


def _deleted_order(task: Task) -> tuple[dt.datetime, int]:
    return (task.deleted_at or dt.datetime.min.replace(tzinfo=UTC), task.num)


@dataclass(frozen=True, slots=True)
class PlannerState:
    """Снимок данных планировщика пользователя (результат `load_planner`).

    `tasks`, `rules`, `events` — `{num: объект}` по возрастанию номера (можно передать и список
    объектов). `tasks` — только активные и выполненные; `deleted` — мягко удалённые не старше
    30 дней, не больше `max_tasks` последних, по убыванию `(deleted_at, num)`: порядок задаёт
    модель, обе реализации хранилища отдают одинаковое.
    """

    profile: Profile
    tasks: Mapping[int, Task] = field(default_factory=FrozenDict)
    deleted: tuple[Task, ...] = ()
    rules: Mapping[int, Rule] = field(default_factory=FrozenDict)
    events: Mapping[int, Event] = field(default_factory=FrozenDict)
    schedule: Schedule | None = None

    def __post_init__(self) -> None:
        if not isinstance(self.profile, Profile):
            raise ModelError("состояние: profile должен быть Profile")
        if self.schedule is not None and not isinstance(self.schedule, Schedule):
            raise ModelError("состояние: schedule должен быть Schedule или None")
        tasks = _by_num("состояние: задачи", self.tasks, Task)
        for task in tasks.values():
            if task.status == "deleted":
                raise ModelError(f"состояние: T{task.num} удалена, её место в deleted")
        deleted = tuple_by_num("состояние: удалённые", self.deleted, Task)
        for task in deleted:
            if task.status != "deleted":
                raise ModelError(f"состояние: T{task.num} в deleted, но статус {task.status}")
            if task.num in tasks:
                raise ModelError(f"состояние: T{task.num} одновременно в tasks и в deleted")
        put(
            self,
            tasks=tasks,
            deleted=tuple(sorted(deleted, key=_deleted_order, reverse=True)),
            rules=_by_num("состояние: правила", self.rules, Rule),
            events=_by_num("состояние: события", self.events, Event),
        )


@dataclass(frozen=True, slots=True)
class PlannerCommit:
    """Что записать вместе с ходом (`TurnRecord.planner`), одной транзакцией.

    `profile` — полный новый профиль (счётчики, пояс, формулы, `stale_reason`); поле
    `profile.revision` хранилище игнорирует: новая ревизия — `base_revision + 1`. `tasks` — вставленные
    и изменённые задачи целиком (в том числе удалённые и восстановленные), `rules_upsert` и
    `events_upsert` — то же для правил и событий, `*_delete` — номера окончательно удаляемых.
    `schedule` — новая версия расписания либо `None`. Всё по возрастанию номера, без повторов.
    """

    base_revision: int
    profile: Profile
    tasks: tuple[Task, ...] = ()
    rules_upsert: tuple[Rule, ...] = ()
    rules_delete: tuple[int, ...] = ()
    events_upsert: tuple[Event, ...] = ()
    events_delete: tuple[int, ...] = ()
    schedule: Schedule | None = None

    def __post_init__(self) -> None:
        if not isinstance(self.profile, Profile):
            raise ModelError("фиксация: profile должен быть Profile")
        if self.schedule is not None and not isinstance(self.schedule, Schedule):
            raise ModelError("фиксация: schedule должен быть Schedule или None")
        rules_upsert = tuple_by_num("фиксация: правила", self.rules_upsert, Rule)
        rules_delete = _ids("фиксация: удаляемые правила", self.rules_delete)
        events_upsert = tuple_by_num("фиксация: события", self.events_upsert, Event)
        events_delete = _ids("фиксация: удаляемые события", self.events_delete)
        if {r.num for r in rules_upsert} & set(rules_delete):
            raise ModelError("фиксация: правило одновременно записывается и удаляется")
        if {e.num for e in events_upsert} & set(events_delete):
            raise ModelError("фиксация: событие одновременно записывается и удаляется")
        put(
            self,
            base_revision=check_int("фиксация: base_revision", self.base_revision, 0),
            tasks=tuple_by_num("фиксация: задачи", self.tasks, Task),
            rules_upsert=rules_upsert,
            rules_delete=rules_delete,
            events_upsert=events_upsert,
            events_delete=events_delete,
        )
