from __future__ import annotations

import datetime as dt
import functools
import re
from collections.abc import Iterable
from fractions import Fraction
from typing import Any, Final

from .. import values
from ..values import ArgError

_STAMP: Final = re.compile(r"([0-9]{4}-[0-9]{2}-[0-9]{2})[ T]([0-9]{1,2}:[0-9]{2})(?::([0-9]{2}))?")
_TEXT_MAX: Final = 64  # длиннее — строка заведомо не момент времени


class ScalarError(ValueError):
    """Значение не годится; текст — по-русски, без пути до узла."""


def _call(function: Any, *args: Any, **kwargs: Any) -> Any:
    try:
        return function(*args, **kwargs)
    except ArgError as exc:
        raise ScalarError(exc.message) from None


def quote(value: Any) -> str:
    """Чужое значение для текста ошибки: одна строка, не длиннее 40 символов, без раскрытия больших структур.

    Это приём `values.py` (`_shown`): публичного имени у него нет, поэтому берётся приватное — одно на оба пакета.
    """
    return values._shown(value)


# числа


def parse_number(value: Any) -> Fraction:
    """JSON-число или числовая строка → точная дробь (`0.4` → 2/5); иначе `ScalarError`."""
    return _call(values.parse_fraction, value, "")


def parse_int(value: Any) -> int:
    """Целое число (`5`, `5.0`, `"5"`); дробное — `ScalarError`. Границы проверяет вызывающий формой `not (lo <= x <= hi)`."""
    return _call(values.parse_int, value, "")


def emit_number(value: Fraction) -> int | float:
    """Каноническая запись константы: целое остаётся `int`, дробь — десятичный `float` (кратчайшая запись)."""
    if value.denominator == 1:
        return int(value)
    number = float(value)
    if Fraction(repr(number)) != value:  # константы приходят из десятичных записей, поэтому сюда не попасть
        raise ScalarError(f"число {value} нельзя записать конечной десятичной дробью")
    return number


def format_fraction(value: Fraction, digits: int = 6) -> str:
    """Дробь для текста: `5`, `0.4`, `0.333333…` (не больше `digits` знаков)."""
    if value.denominator == 1:
        return str(value.numerator)
    sign = "-" if value < 0 else ""
    value = abs(value)
    whole, rest = divmod(value.numerator, value.denominator)
    text = ""
    for _ in range(digits):
        rest *= 10
        digit, rest = divmod(rest, value.denominator)
        text += str(digit)
        if rest == 0:
            return f"{sign}{whole}.{text}"
    return f"{sign}{whole}.{text}…"


# идентификаторы


def parse_task_id(value: Any) -> int:
    """`T7`, `t7`, `Т7` (кириллицей), `T 7`, `7` → 7; иначе `ScalarError`."""
    return _call(values.parse_id, value, "T", "")


def format_task_id(number: int) -> str:
    return values.format_id("T", number)


# подписи


def clean_label(value: Any, max_len: int) -> str:
    """Подпись `1…max_len` символов: одна строка без управляющих и невидимых символов (`values.clean_label`)."""
    return _call(values.clean_label, value, max_len, field="")


def clean_course(value: Any) -> str:
    """Предмет (`tasks.course`): `clean_label` до `COURSE_MAX` символов."""
    return _call(values.clean_course, value, "")


def clean_kind(value: Any) -> str:
    """Вид работы (`tasks.kind`): `clean_label` до `KIND_MAX` символов."""
    return _call(values.clean_kind, value, "")


@functools.lru_cache(maxsize=8192)
def normalize_label(value: str | None) -> str:
    """Ключ для сравнения подписей (`values.course_key`): без регистра, пробелов по краям и невидимых символов; `None` → `""`.

    Результаты кэшируются: отбор задач сравнивает предмет и вид каждой задачи на каждом узле дерева.
    """
    return values.course_key(value)


# даты, время, дни недели


def parse_date(value: Any) -> dt.date:
    """Настоящая дата `ГГГГ-ММ-ДД` (год 2000…2100)."""
    return _call(values.parse_date, value, "")


def parse_time(value: Any, *, end: bool = False) -> int:
    """Время суток `ЧЧ:ММ` → минуты от полуночи; `24:00` допустимо только как конец интервала (`end=True`)."""
    return _call(values.hhmm_to_minutes, value, "", end=end)


def format_time(minutes: int) -> str:
    """Минуты от полуночи → `ЧЧ:ММ` (1440 → `24:00`)."""
    return values.minutes_to_hhmm(minutes)


def parse_stamp(value: Any) -> tuple[dt.date, int]:
    """Местное время без пояса `ГГГГ-ММ-ДД ЧЧ:ММ` (допустимы `T` вместо пробела и секунды `:00`) → (дата, минуты).

    Пояс здесь не читается: правило хранит локальное значение, а пояс профиля применяет компилятор (A14). Время
    с поясом (`Z`, `+03:00`) отклоняется: его нельзя молча считать местным.
    """
    if not isinstance(value, str) or len(value) > _TEXT_MAX:
        raise ScalarError(f"ожидалось местное время ГГГГ-ММ-ДД ЧЧ:ММ, получено {quote(value)}")
    match = _STAMP.fullmatch(value.strip())
    if not match or match.group(3) not in (None, "00"):
        raise ScalarError(f"ожидалось местное время ГГГГ-ММ-ДД ЧЧ:ММ без пояса и без секунд, получено {quote(value)}")
    return parse_date(match.group(1)), parse_time(match.group(2))


def format_stamp(day: dt.date, minutes: int) -> str:
    return f"{day.isoformat()} {format_time(minutes)}"


def parse_weekday(value: Any) -> tuple[int, ...]:
    """Один элемент списка дней → дни недели ISO (1 — пн … 7 — вс): число, название, промежуток, группа (`будни`)."""
    return _call(values.parse_weekdays, value, "")


def format_weekdays(days: Iterable[int]) -> str:
    """`(1, 2, 3, 4, 5)` → `пн–пт`, `(6, 7)` → `сб, вс`, все семь → `ежедневно` (`values.format_weekdays`)."""
    return values.format_weekdays(days)
