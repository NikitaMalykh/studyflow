from __future__ import annotations

import math
from collections.abc import Iterable, Mapping, Sequence
from typing import Any


class ModelError(ValueError):
    """Данные не соответствуют модели планировщика; текст — для разработчика и журнала."""


def check_int(name: str, value: Any, lo: int | None = None, hi: int | None = None) -> int:
    if isinstance(value, bool) or not isinstance(value, int):
        raise ModelError(f"{name}: ожидалось целое число, получено {value!r}")
    if (lo is not None and value < lo) or (hi is not None and value > hi):
        raise ModelError(f"{name}: значение {value} вне диапазона {lo}…{hi}")
    return value


def check_opt_int(name: str, value: Any, lo: int | None = None, hi: int | None = None) -> int | None:
    return None if value is None else check_int(name, value, lo, hi)


def check_float(name: str, value: Any, lo: float | None = None, hi: float | None = None) -> float:
    """Конечное число; целое приводится к `float`, чтобы 30 и 30.0 давали один JSON и один хэш."""
    if isinstance(value, bool) or not isinstance(value, int | float):
        raise ModelError(f"{name}: ожидалось число, получено {value!r}")
    number = float(value)
    if not math.isfinite(number):
        raise ModelError(f"{name}: число должно быть конечным, получено {value!r}")
    if not ((lo is None or number >= lo) and (hi is None or number <= hi)):  # NaN уже отсеян, форма — на всякий случай
        raise ModelError(f"{name}: значение {number} вне диапазона {lo}…{hi}")
    return number


def check_bool(name: str, value: Any) -> bool:
    if not isinstance(value, bool):
        raise ModelError(f"{name}: ожидалось true или false, получено {value!r}")
    return value


def check_text(name: str, value: Any, *, empty: bool = False) -> str:
    if not isinstance(value, str):
        raise ModelError(f"{name}: ожидалась строка, получено {value!r}")
    if not empty and value.strip() == "":
        raise ModelError(f"{name}: строка не должна быть пустой")
    return value


def check_opt_text(name: str, value: Any) -> str | None:
    return None if value is None else check_text(name, value, empty=True)


def check_choice(name: str, value: Any, options: Sequence[str]) -> str:
    if not isinstance(value, str) or value not in options:
        raise ModelError(f"{name}: допустимо одно из {', '.join(options)}; получено {value!r}")
    return value


def put(obj: Any, **values: Any) -> None:
    """Записать поля в неизменяемый экземпляр (только из `__post_init__`)."""
    for key, value in values.items():
        object.__setattr__(obj, key, value)


def exact_keys(label: str, data: Any, keys: Iterable[str]) -> None:
    """JSON-объект должен содержать ровно эти ключи."""
    if not isinstance(data, Mapping):
        raise ModelError(f"{label}: ожидался JSON-объект, получено {type(data).__name__}")
    expected, actual = set(keys), set(data)
    if expected != actual:
        raise ModelError(f"{label}: нет полей {sorted(expected - actual)}, лишние поля {sorted(actual - expected)}")


def json_list(name: str, value: Any) -> tuple[Any, ...]:
    if not isinstance(value, list | tuple):
        raise ModelError(f"{name}: ожидался JSON-массив, получено {value!r}")
    return tuple(value)
