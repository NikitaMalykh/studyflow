from __future__ import annotations

import datetime as dt
from collections.abc import Iterable, Sequence
from dataclasses import fields as dc_fields
from decimal import Decimal
from typing import Any

from ..checks import ModelError, check_int
from ..limits import POINTS_MAX, TASK_DURATION_MAX, TASK_DURATION_MIN, WEEKDAYS
from ..model import Task, require_utc
from ..values import ArgError
from .results import DraftError
from .state import _LISTED_IDS

# помощники


def _tid(num: int) -> str:
    return f"T{num}"


def _ids_text(nums: Iterable[int], prefix: str, *, limit: int = _LISTED_IDS) -> str:
    ordered = sorted(nums)
    shown = ", ".join(f"{prefix}{num}" for num in ordered[:limit])
    return shown if len(ordered) <= limit else f"{shown} … (всего {len(ordered)})"


def _bad(field: str, message: str, code: str = "bad_value") -> DraftError:
    return DraftError(f"{field}: {message}", code=code, field=field)


def _label(cleaner: Any, value: Any, field: str) -> str:
    """Подпись, очищенная `values.clean_*`; `ArgError` превращается в `DraftError` с тем же текстом."""
    try:
        return cleaner(value, field)
    except ArgError as exc:
        raise DraftError(str(exc), code="bad_value", field=exc.field) from None


def _minutes(field: str, value: Any) -> int:
    minutes = check_int(field, value)
    if not TASK_DURATION_MIN <= minutes <= TASK_DURATION_MAX:
        raise _bad(
            field, f"допустимо от {TASK_DURATION_MIN} минут до {TASK_DURATION_MAX // 60} часов; получено {minutes} мин"
        )
    return minutes


def _points(value: Any) -> Decimal | None:
    if value is None:
        return None
    if isinstance(value, bool) or not isinstance(value, int | Decimal):
        raise ModelError(
            f"points: ожидалось Decimal или целое число, получено {value!r}"
        )  # ошибка кода: `parse_points` даёт Decimal
    number = Decimal(value)
    if not number.is_finite() or not Decimal(0) <= number <= POINTS_MAX:
        raise _bad("points", f"допустимо от 0 до {POINTS_MAX}")
    exact = number.quantize(Decimal("0.01"))  # в границах 0…POINTS_MAX квантование не бросает
    if exact != number:
        raise _bad("points", "не больше двух знаков после запятой")
    return exact


def _weekdays(field: str, value: Any) -> tuple[int, ...]:
    """Дни недели по возрастанию без повторов; день вне 1…7 — ошибка для модели (понедельник — 1)."""
    if isinstance(value, str | bytes) or not isinstance(value, Iterable):
        raise ModelError(f"{field}: ожидался список дней недели, получено {value!r}")
    days = sorted({check_int(f"{field}[]", day) for day in value})
    for day in days:
        if day not in WEEKDAYS:
            raise _bad(field, f"день недели должен быть от 1 (понедельник) до 7 (воскресенье); получено {day}")
    return tuple(days)


def _moment(field: str, value: Any) -> dt.datetime | None:
    return None if value is None else require_utc(field, value)


def _task_fields_changed(old: Task, new: Task) -> tuple[str, ...]:
    return tuple(f.name for f in dc_fields(Task) if getattr(old, f.name) != getattr(new, f.name))


def _sorted_values[T](values: Iterable[T]) -> tuple[T, ...]:
    return tuple(sorted(values, key=lambda item: item.num))  # type: ignore[attr-defined]


def _chain_text(chain: Sequence[int]) -> str:
    return " → ".join(_tid(num) for num in chain)
