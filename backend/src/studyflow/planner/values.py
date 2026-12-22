from __future__ import annotations

import difflib
import functools
import inspect
import math
import re
import unicodedata
import zoneinfo
from collections.abc import Callable, Iterable, Mapping, Sequence
from datetime import UTC, date, datetime, time, timedelta, timezone, tzinfo
from decimal import ROUND_HALF_UP, Decimal
from fractions import Fraction
from typing import Any, Final, Literal

from ..chat.sanitize import clean_text
from .limits import (
    COURSE_MAX,
    EVENT_TITLE_MAX,
    ID_MAX,
    KIND_MAX,
    LATE_PERCENT_MAX,
    POINTS_DECIMALS,
    POINTS_MAX,
    PRIORITIES,
    RULE_WEIGHT_MAX,
    RULE_WEIGHT_MIN,
    TASK_DURATION_MAX,
    TASK_DURATION_MIN,
    TIMEZONE_NAME_MAX,
    TITLE_MAX,
)

__all__ = [
    "WEEKDAY_FULL",
    "WEEKDAY_SHORT",
    "YEAR_MAX",
    "YEAR_MIN",
    "ArgError",
    "clean_course",
    "clean_event_title",
    "clean_kind",
    "clean_label",
    "clean_title",
    "course_key",
    "format_deadline",
    "format_id",
    "format_weekdays",
    "get_zone",
    "hhmm_to_minutes",
    "local_date_of",
    "minutes_to_hhmm",
    "optional",
    "parse_bool",
    "parse_choice",
    "parse_clear_fields",
    "parse_date",
    "parse_decimal",
    "parse_duration",
    "parse_fraction",
    "parse_hhmm",
    "parse_hours",
    "parse_id",
    "parse_ids",
    "parse_int",
    "parse_late",
    "parse_moment",
    "parse_percent",
    "parse_points",
    "parse_priority",
    "parse_span",
    "parse_time_range",
    "parse_timezone",
    "parse_weekdays",
    "parse_weight",
]

YEAR_MIN: Final = 2000  # даты вне этих лет — почти наверняка опечатка и источник переполнения при переводе в UTC
YEAR_MAX: Final = 2100
_SHOWN_MAX: Final = 40  # сколько символов чужого значения цитируется в тексте ошибки


# ошибка


class ArgError(ValueError):
    """Неверный аргумент инструмента: `field` — имя аргумента, `message` — что не так и что допустимо.

    `str(error)` — «поле: сообщение»; его слой инструментов отдаёт модели (после нейтрализации
    служебных токенов целиком, поправка security-resources/A10). Номер элемента списка входит в имя
    поля: `ids[1]`.
    """

    def __init__(self, field: str, message: str) -> None:
        super().__init__(f"{field}: {message}" if field else message)
        self.field = field
        self.message = message

    def __reduce__(self):
        return (type(self), (self.field, self.message))


class _Misuse(Exception):
    """Неверный вызов самой функции (например, неизвестный вид идентификатора): ошибка программиста, а не модели.

    Не превращается в `ArgError`, чтобы ошибка в коде инструмента не пряталась за «неверным значением».
    """


def _fail(field: str, message: str) -> ArgError:
    return ArgError(field, message)


def _shown(value: Any) -> str:
    """Чужое значение для текста ошибки: одна строка, не длиннее `_SHOWN_MAX`, без раскрытия больших структур."""
    if isinstance(value, str):
        text = _clean_line(value[: 4 * _SHOWN_MAX])
        if len(text) > _SHOWN_MAX:
            text = text[: _SHOWN_MAX - 1] + "…"
        return f"«{text}»"
    if value is None:
        return "null"
    if isinstance(value, bool):
        return "true" if value else "false"
    if isinstance(value, int):
        return str(value) if value.bit_length() < 64 else "очень большое число"
    if isinstance(value, float):
        return repr(value)
    if isinstance(value, Decimal):
        return str(value) if value.is_finite() and abs(value.adjusted()) < 20 else "очень большое число"
    if isinstance(value, list | tuple):
        return "список"
    if isinstance(value, Mapping):
        return "объект"
    return type(value).__name__


def _total[R](function: Callable[..., R]) -> Callable[..., R]:
    """Гарантия «значение или `ArgError`»: любое иное исключение превращается в `ArgError` с причиной в `__cause__`.

    Сюда не должно попадать ничего: тест с мусорными значениями проверяет, что `__cause__` пуст.
    """
    signature = inspect.signature(function)
    default_field: Any = signature.parameters["field"].default if "field" in signature.parameters else "значение"
    if default_field is inspect.Parameter.empty:
        default_field = "значение"

    @functools.wraps(function)
    def wrapper(*args: Any, **kwargs: Any) -> R:
        bound = signature.bind(*args, **kwargs)  # неверный вызов (не те аргументы) — ошибка программиста: TypeError как есть
        try:
            return function(*bound.args, **bound.kwargs)
        except (ArgError, _Misuse):
            raise
        except Exception as exc:
            raise ArgError(str(bound.arguments.get("field", default_field)), "значение не удалось разобрать; проверьте формат") from exc

    return wrapper


def optional[R](parser: Callable[..., R], value: Any, *args: Any, **kwargs: Any) -> R | None:
    """`None` остаётся `None` (аргумент не передан), остальное разбирает `parser(value, *args, **kwargs)`."""
    return None if value is None else parser(value, *args, **kwargs)


# идентификаторы

# Буква → вид идентификатора. Кириллические Т и Е выглядят как латинские; кириллическая Р похожа на
# латинскую P, а не на R, но «Р3» вместо «R3» — та же путаница, и неоднозначности нет (буквы P среди
# видов нет), поэтому принимается тоже. Коды символов записаны явно, чтобы файл нельзя было испортить
# невидимой подменой.
_ID_LETTERS: Final = {
    "T": "T", "t": "T", "\N{CYRILLIC CAPITAL LETTER TE}": "T", "\N{CYRILLIC SMALL LETTER TE}": "T",
    "R": "R", "r": "R", "\N{CYRILLIC CAPITAL LETTER ER}": "R", "\N{CYRILLIC SMALL LETTER ER}": "R",
    "E": "E", "e": "E", "\N{CYRILLIC CAPITAL LETTER IE}": "E", "\N{CYRILLIC SMALL LETTER IE}": "E",
}  # fmt: skip
_ID_NAMES: Final = {"T": "задачи", "R": "правила", "E": "занятого времени"}
_ID_TEXT: Final = re.compile(r"(?:(?P<letter>[^\d\s#_№-])[\s#_№-]*)?(?P<number>[0-9]{1,12})")
_ID_SEPARATORS: Final = re.compile(r"[\s,;\[\]]+")


def format_id(kind: str, num: int) -> str:
    """`("T", 7)` → `"T7"`: вид идентификатора для модели и интерфейса."""
    if kind not in _ID_NAMES:
        raise _Misuse(f"неизвестный вид идентификатора {kind!r}")
    return f"{kind}{num}"


@_total
def parse_id(value: Any, kind: str, field: str = "id") -> int:
    """Идентификатор → число: `T7`, `t7`, `Т7` (кириллицей), `T 7`, `7`, `7.0` → 7 для `kind="T"`.

    `kind` — `"T"` (задача), `"R"` (правило) или `"E"` (занятое время). Идентификатор другого вида
    (`R3` там, где нужна задача) — ошибка с пояснением. Число — от 1 до `ID_MAX`; ведущие нули
    допустимы (`T07`), идентификатор с буквой, но без числа — нет.
    """
    if kind not in _ID_NAMES:
        raise _Misuse(f"неизвестный вид идентификатора {kind!r}")
    example = f"{kind}7"
    expected = f"нужен идентификатор {_ID_NAMES[kind]} вида {example} (число от 1 до {ID_MAX})"
    if isinstance(value, bool):
        raise _fail(field, f"{expected}, получено {_shown(value)}")
    if isinstance(value, float):
        number = int(value) if math.isfinite(value) and value == int(value) else None
    elif isinstance(value, int):
        number = value
    elif isinstance(value, str):
        text = value.strip()
        match = _ID_TEXT.fullmatch(text) if len(text) <= 32 else None
        if match is None:
            raise _fail(field, f"{expected}, получено {_shown(value)}")
        letter = match["letter"]
        if letter is not None:
            found = _ID_LETTERS.get(letter)
            if found is None:
                raise _fail(field, f"{expected}, получено {_shown(value)}")
            if found != kind:
                raise _fail(field, f"{_shown(value)} — идентификатор {_ID_NAMES[found]}, а здесь {expected}")
        number = int(match["number"])
    else:
        raise _fail(field, f"{expected}, получено {_shown(value)}")
    if number is None or not (1 <= number <= ID_MAX):
        raise _fail(field, f"{expected}, получено {_shown(value)}")
    return number


@_total
def parse_ids(
    value: Any,
    kind: str,
    field: str = "ids",
    *,
    allow_empty: bool = False,
    max_items: int = 1000,
) -> tuple[int, ...]:
    """Список идентификаторов → числа, без повторов, в порядке первого появления.

    Принимает список, один идентификатор или строку со списком через запятую, точку с запятой или
    пробел (`"T1, T2"`). Ошибка в элементе называется полем `ids[2]`.
    """
    if isinstance(value, str):
        text = value.strip()
        if len(text) > 20_000:
            raise _fail(field, f"слишком длинная строка; допустимо не больше {max_items} идентификаторов")
        items: Sequence[Any] = [part.strip("\"'") for part in _ID_SEPARATORS.split(text) if part.strip("\"'")]
    elif isinstance(value, list | tuple):
        items = value
    elif value is None:
        raise _fail(field, f"нужен список идентификаторов вида {kind}7")
    else:
        items = [value]
    if len(items) > max_items:
        raise _fail(field, f"слишком много идентификаторов: {len(items)}, допустимо не больше {max_items}")
    if not items:
        if allow_empty:
            return ()
        raise _fail(field, f"список пуст; нужен хотя бы один идентификатор вида {kind}7")
    return tuple(dict.fromkeys(parse_id(item, kind, f"{field}[{index}]") for index, item in enumerate(items)))


# подписи

# Невидимые «заполнители»: не относятся к категории Cf, но отображаются пустотой. Подпись из них
# выглядела бы пустой, оставаясь непустой для проверки длины.
_FILLERS: Final = frozenset(map(chr, (0x034F, 0x115F, 0x1160, 0x17B4, 0x17B5, 0x180B, 0x180C, 0x180D, 0x2800, 0x3164, 0xFFA0)))


def _visible(char: str) -> bool:
    code = ord(char)
    if 0xE0000 <= code <= 0xE01EF:  # «теги» и селекторы вариантов: невидимый текст для модели
        return False
    return char not in _FILLERS and unicodedata.category(char) != "Cf"


# Управляющие символы, которые Python считает пробелами (VT, FF, FS, GS, RS, US, NEL): `clean_text` их
# удалил бы и склеил слова, поэтому до него они становятся обычным пробелом.
_SPACE_CONTROLS: Final = {code: " " for code in (0x0B, 0x0C, 0x1C, 0x1D, 0x1E, 0x1F, 0x85)}


def _clean_line(text: str) -> str:
    """Ядро `clean_label` без проверки длины: одна строка без управляющих и невидимых символов."""
    text = unicodedata.normalize("NFC", clean_text(text.translate(_SPACE_CONTROLS)))
    text = "".join(char for char in text if _visible(char))
    return unicodedata.normalize("NFC", " ".join(text.split()))


@_total
def clean_label(s: Any, max_len: int, *, field: str = "название") -> str:
    """Подпись, которую пользователь через модель задаёт сам (поправка security-resources/A10).

    `clean_text` → NFC (не NFKC) → удалить символы категории Cf (нулевой ширины, управление
    направлением письма U+202A–202E и U+2066–2069, U+FEFF, U+00AD) и диапазон U+E0000–E01EF («теги» —
    невидимый текст) → переводы строк, табуляции, U+2028/U+2029 и прочие юникодные пробелы одним
    пробелом, края обрезаются → длина после очистки `1…max_len`, иначе `ArgError`. Составные эмодзи с
    U+200D при этом распадаются — допустимо.

    `clean_label` применяется только при вводе: он удаляет U+200B и вернул бы служебному токену силу,
    поэтому нейтрализация (`sanitize.neutralize`) всегда идёт после него и последней.
    """
    if not isinstance(s, str):
        raise _fail(field, f"ожидалась строка, получено {_shown(s)}")
    if max_len < 1:
        raise _Misuse("max_len должен быть не меньше 1")
    if len(s) > max(8 * max_len, 2000):
        raise _fail(field, f"слишком длинное значение; допустимо не больше {max_len} символов")
    text = _clean_line(s)
    if not text:
        raise _fail(field, "значение пустое (управляющие и невидимые символы не считаются)")
    if len(text) > max_len:
        raise _fail(field, f"слишком длинное: {len(text)} символов, допустимо не больше {max_len}")
    return text


def clean_title(s: Any, field: str = "title") -> str:
    """Название задачи: 1…`TITLE_MAX` символов."""
    return clean_label(s, TITLE_MAX, field=field)


def clean_event_title(s: Any, field: str = "title") -> str:
    """Название занятого времени: 1…`EVENT_TITLE_MAX` символов."""
    return clean_label(s, EVENT_TITLE_MAX, field=field)


def clean_course(s: Any, field: str = "course") -> str:
    """Предмет: 1…`COURSE_MAX` символов (в том числе `tasks.course` деревьев правил и формул)."""
    return clean_label(s, COURSE_MAX, field=field)


def clean_kind(s: Any, field: str = "kind") -> str:
    """Вид работы: 1…`KIND_MAX` символов (в том числе `tasks.kind` деревьев правил и формул)."""
    return clean_label(s, KIND_MAX, field=field)


def course_key(course: str | None) -> str:
    """Ключ предмета для `grading` и сравнения по предмету: `clean_label(...).casefold()`; нет предмета → `""`.

    Мягкий вариант: не бросает при пустом значении и не проверяет длину (подпись уже сохранена).
    """
    if not isinstance(course, str) or not course:
        return ""
    return _clean_line(course).casefold()


# числа и булевы значения

_NUMBER: Final = re.compile(r"[+-]?[0-9]{1,15}(?:[.,][0-9]{1,9})?")
_NUMBER_LIMIT: Final = Decimal(10) ** 15
_BOOL_TRUE: Final = frozenset({"true", "yes", "y", "on", "1", "да", "истина", "верно"})
_BOOL_FALSE: Final = frozenset({"false", "no", "n", "off", "0", "нет", "ложь", "неверно"})


def _to_decimal(value: Any, field: str, what: str) -> Decimal:
    """Любое допустимое число → `Decimal`, не больше 10¹⁵ по модулю. Остальное — `ArgError`.

    Порядок важен: строка проверяется шаблоном до `Decimal(...)`; `float` — на конечность; `bool` — отказ.
    """
    if isinstance(value, bool):
        raise _fail(field, f"ожидалось {what}, получено {_shown(value)} (логическое значение — не число)")
    if isinstance(value, int):
        if value.bit_length() > 60:
            raise _fail(field, "слишком большое число; допустимо по модулю не больше 10^15")
        number = Decimal(value)
    elif isinstance(value, float):
        if not math.isfinite(value):
            raise _fail(field, f"ожидалось конечное {what}, получено {value!r} (NaN и бесконечности не принимаются)")
        number = Decimal(repr(value))
    elif isinstance(value, Decimal):
        if not value.is_finite():
            raise _fail(field, f"ожидалось конечное {what}, получено {_shown(value)}")
        number = value
    elif isinstance(value, str):
        text = value.strip()
        if _NUMBER.fullmatch(text) is None:
            raise _fail(field, f"ожидалось {what} вида 12 или 1,5 (только цифры 0–9, без экспоненты, пробелов и слов), получено {_shown(value)}")
        number = Decimal(text.replace(",", "."))
    else:
        raise _fail(field, f"ожидалось {what}, получено {_shown(value)}")
    if abs(number) > _NUMBER_LIMIT:
        raise _fail(field, "слишком большое число; допустимо по модулю не больше 10^15")
    return number


def _bound(value: Decimal | float | str | None) -> Decimal | None:
    return None if value is None else Decimal(str(value))


def _range_text(lo: Decimal | None, hi: Decimal | None) -> str:
    def plain(number: Decimal) -> str:
        return format(number.normalize(), "f")

    if lo is not None and hi is not None:
        return f"допустимо от {plain(lo)} до {plain(hi)}"
    if lo is not None:
        return f"допустимо не меньше {plain(lo)}"
    if hi is not None:
        return f"допустимо не больше {plain(hi)}"
    return ""


def _check_range(number: Decimal, lo: Decimal | None, hi: Decimal | None, field: str, shown: Any, what: str) -> None:
    # Форма «not (lo <= x <= hi)» отвергает и NaN; здесь он уже отсеян, но форма — часть правила A6.
    if not ((lo is None or number >= lo) and (hi is None or number <= hi)):
        raise _fail(field, f"{what} вне границ: {_range_text(lo, hi)}; получено {_shown(shown)}")


@_total
def parse_decimal(
    value: Any,
    field: str = "значение",
    *,
    lo: Decimal | float | str | None = None,
    hi: Decimal | float | str | None = None,
    what: str = "число",
) -> Decimal:
    """Конечное число (целое, `float`, `Decimal` или строка `12`, `1,5`, `-3`) → точный `Decimal`; границы включительно."""
    number = _to_decimal(value, field, what)
    _check_range(number, _bound(lo), _bound(hi), field, value, what)
    return number


@_total
def parse_fraction(
    value: Any,
    field: str = "значение",
    *,
    lo: Decimal | float | str | None = None,
    hi: Decimal | float | str | None = None,
    what: str = "число",
) -> Fraction:
    """То же, что `parse_decimal`, но точная дробь: `0.4` → `Fraction(2, 5)` (для чисел в деревьях правил и формул)."""
    return Fraction(parse_decimal(value, field, lo=lo, hi=hi, what=what))


@_total
def parse_int(
    value: Any,
    field: str = "значение",
    *,
    lo: int | None = None,
    hi: int | None = None,
    what: str = "целое число",
) -> int:
    """Целое число: `3`, `3.0`, `"3"`, `"3,0"`; дробное (`3.5`) — ошибка; границы включительно."""
    number = _to_decimal(value, field, what)
    if number != number.to_integral_value():
        raise _fail(field, f"ожидалось {what}, получено {_shown(value)} (дробь недопустима)")
    _check_range(number, _bound(lo), _bound(hi), field, value, what)
    return int(number)


@_total
def parse_bool(value: Any, field: str = "значение") -> bool:
    """`true`/`false`; терпимо: `"True"`, `"да"`, `"нет"`, `"yes"`, `"1"`/`"0"`, числа `1` и `0`. Остальное — ошибка."""
    if isinstance(value, bool):
        return value
    if isinstance(value, int) and value in (0, 1):
        return bool(value)
    if isinstance(value, float) and value in (0.0, 1.0):
        return bool(value)
    if isinstance(value, str):
        text = value.strip().casefold()
        if text in _BOOL_TRUE:
            return True
        if text in _BOOL_FALSE:
            return False
    raise _fail(field, f"ожидалось true или false, получено {_shown(value)}")


def _fmt_minutes(minutes: int) -> str:
    if minutes < 60:
        return f"{minutes} мин"
    hours = Decimal(minutes) / 60
    text = format(hours.quantize(Decimal("0.01")).normalize(), "f").replace(".", ",")
    return f"{text} ч"


@_total
def parse_hours(
    value: Any,
    field: str = "hours",
    *,
    min_minutes: int = 1,
    max_minutes: int = TASK_DURATION_MAX,
) -> int:
    """Часы → целые минуты: `1,5` → 90, `"0.25"` → 15, `0.1` → 6. Дробные минуты — округление половиной вверх.

    Границы заданы в минутах и проверяются по округлённому значению (`0.0833` ч при минимуме 5 минут
    проходит); выход за них — ошибка с границами в часах.
    """
    hours = _to_decimal(value, field, "число часов")
    minutes = int((hours * 60).to_integral_value(rounding=ROUND_HALF_UP))
    if not (min_minutes <= minutes <= max_minutes):
        raise _fail(
            field,
            f"допустимо от {_fmt_minutes(min_minutes)} до {_fmt_minutes(max_minutes)}; получено {_shown(value)} (часов)",
        )
    return minutes


def parse_duration(value: Any, field: str = "hours") -> int:
    """Длительность задачи в часах → минуты, `TASK_DURATION_MIN`…`TASK_DURATION_MAX` (5 минут … 200 часов)."""
    return parse_hours(value, field, min_minutes=TASK_DURATION_MIN, max_minutes=TASK_DURATION_MAX)


_POINTS_QUANT: Final = Decimal(1).scaleb(-POINTS_DECIMALS)


@_total
def parse_points(value: Any, field: str = "points") -> Decimal:
    """Баллы: `0 … 9 999 999,99`, в виде `Decimal` ровно с двумя знаками; лишние знаки округляются половиной вверх.

    Отрицательные (в том числе `-0,001`), `NaN`, бесконечности и значения вне диапазона — ошибка
    (`points >= 0` в БД пропустил бы `NaN`; здесь он не доходит). Результат всегда в виде `10.00`,
    «минус нуля» не бывает.
    """
    number = _to_decimal(value, field, "число баллов")
    if not (number >= 0):
        raise _fail(field, f"баллы не могут быть отрицательными: допустимо от 0 до {POINTS_MAX}; получено {_shown(value)}")
    rounded = number.quantize(_POINTS_QUANT, rounding=ROUND_HALF_UP)
    if not (rounded <= POINTS_MAX):
        raise _fail(field, f"баллы вне границ: допустимо от 0 до {POINTS_MAX}; получено {_shown(value)}")
    return rounded if rounded else Decimal(0).quantize(_POINTS_QUANT)


@_total
def parse_percent(value: Any, field: str = "late_percent") -> int:
    """Доля баллов при опоздании, целое `0…100`; допустим знак процента: `"50%"`."""
    if isinstance(value, str) and value.strip().endswith("%"):
        value = value.strip()[:-1]
    return parse_int(value, field, lo=0, hi=LATE_PERCENT_MAX, what="целое число процентов")


@_total
def parse_weight(value: Any, field: str = "weight") -> int:
    """Вес мягкого правила, целое `1…10`."""
    return parse_int(value, field, lo=RULE_WEIGHT_MIN, hi=RULE_WEIGHT_MAX, what="целое число (вес правила)")


# перечисления


@_total
def parse_choice(
    value: Any,
    field: str,
    options: Sequence[str],
    *,
    aliases: Mapping[str, str] | None = None,
) -> str:
    """Одно из `options` без учёта регистра и пробелов по краям; `aliases` — синонимы (ключи в нижнем регистре)."""
    if isinstance(value, str):
        text = " ".join(value.split()).casefold()
        for option in options:
            if text == option.casefold():
                return option
        if aliases is not None and text in aliases:
            return aliases[text]
    raise _fail(field, f"допустимо одно из: {', '.join(options)}; получено {_shown(value)}")


_PRIORITY_ALIASES: Final = {
    "низкая": "low", "низкий": "low", "неважная": "low", "неважный": "low", "minor": "low",
    "обычная": "normal", "обычный": "normal", "нормальная": "normal", "нормальный": "normal",
    "средняя": "normal", "средний": "normal", "medium": "normal", "default": "normal",
    "высокая": "high", "высокий": "high", "важная": "high", "важный": "high",
    "обязательная": "must", "обязательный": "must", "критичная": "must", "критичный": "must",
    "critical": "must", "required": "must", "mandatory": "must",
}  # fmt: skip


@_total
def parse_priority(value: Any, field: str = "priority") -> str:
    """Важность: `low`, `normal`, `high`, `must`; терпимо — регистр и русские слова («высокая», «обязательная»)."""
    return parse_choice(value, field, PRIORITIES, aliases=_PRIORITY_ALIASES)


_LATE_ALIASES: Final = {
    "allowed": True, "allow": True, "true": True, "yes": True, "да": True, "можно": True, "разрешено": True, "разрешить": True,
    "never": False, "forbidden": False, "false": False, "no": False, "нет": False, "нельзя": False, "запрещено": False,
}  # fmt: skip


@_total
def parse_late(value: Any, field: str = "late") -> bool:
    """Можно ли закончить после срока: `allowed` → `True`, `never` → `False` (терпимо также `true`/`false`, «можно»/«нельзя»)."""
    if isinstance(value, bool):
        return value
    if isinstance(value, str):
        answer = _LATE_ALIASES.get(" ".join(value.split()).casefold())
        if answer is not None:
            return answer
    raise _fail(field, f"допустимо never (нельзя) или allowed (можно); получено {_shown(value)}")


@_total
def parse_clear_fields(value: Any, allowed: Sequence[str], field: str = "clear") -> tuple[str, ...]:
    """Список имён полей для очистки: каждое — из `allowed`; без повторов, в порядке `allowed`."""
    if value is None:
        return ()
    if isinstance(value, str):
        value = [part for part in re.split(r"[\s,;]+", value.strip()) if part]
    if not isinstance(value, list | tuple):
        raise _fail(field, f"нужен список имён полей: {', '.join(allowed)}; получено {_shown(value)}")
    if len(value) > 64:
        raise _fail(field, f"слишком длинный список; допустимы только поля: {', '.join(allowed)}")
    chosen = {parse_choice(item, f"{field}[{index}]", allowed) for index, item in enumerate(value)}
    return tuple(name for name in allowed if name in chosen)


# время суток и промежутки

_HHMM: Final = re.compile(r"(?P<h>[0-9]{1,2}):(?P<m>[0-9]{2})(?::(?P<s>00))?")
_DASHES: Final = r"\-\N{HYPHEN}\N{NON-BREAKING HYPHEN}\N{FIGURE DASH}\N{EN DASH}\N{EM DASH}\N{MINUS SIGN}"  # тире для классов [...] регулярных выражений
_SPAN_SPLIT: Final = re.compile(rf"\s*[{_DASHES}]\s*")


def minutes_to_hhmm(minutes: int) -> str:
    """`1020` → `"17:00"`, `1440` → `"24:00"` (только как конец промежутка)."""
    if not (0 <= minutes <= 1440):
        raise ValueError(f"минуты суток вне 0…1440: {minutes}")
    return f"{minutes // 60:02d}:{minutes % 60:02d}"


@_total
def hhmm_to_minutes(text: Any, field: str = "время", *, end: bool = False) -> int:
    """`"17:00"` → 1020; терпимо — `"9:00"`, `"17:00:00"`. `"24:00"` допустимо только при `end=True`."""
    if not isinstance(text, str):
        raise _fail(field, f"ожидалось время суток вида ЧЧ:ММ, получено {_shown(text)}")
    match = _HHMM.fullmatch(text.strip()) if len(text) <= 16 else None
    expected = "ожидалось время суток вида ЧЧ:ММ (например 09:00 или 17:30"
    if match is None:
        raise _fail(field, f"{expected}{'; 24:00 — конец суток' if end else ''}), получено {_shown(text)}")
    hours, minutes = int(match["h"]), int(match["m"])
    if minutes > 59 or hours > 24 or (hours == 24 and minutes != 0):
        raise _fail(field, f"{expected}): часы 0–23, минуты 0–59; получено {_shown(text)}")
    if hours == 24 and not end:
        raise _fail(field, f"24:00 допустимо только как конец промежутка; для начала используйте 00:00 (получено {_shown(text)})")
    return hours * 60 + minutes


@_total
def parse_hhmm(value: Any, field: str = "время", *, end: bool = False) -> str:
    """Время суток → каноническая строка `ЧЧ:ММ` (`"9:00"` → `"09:00"`); `24:00` только при `end=True`."""
    return minutes_to_hhmm(hhmm_to_minutes(value, field, end=end))


@_total
def parse_time_range(
    start: Any,
    end: Any,
    *,
    start_field: str = "start",
    end_field: str = "end",
) -> tuple[str, str]:
    """Начало и конец в одних сутках → канонические `("ЧЧ:ММ", "ЧЧ:ММ")`; конец строго позже начала.

    Промежуток через полночь здесь не принимается: его записывают двумя (`22:00–24:00` и `00:00–02:00`).
    """
    low = hhmm_to_minutes(start, start_field)
    high = hhmm_to_minutes(end, end_field, end=True)
    if high <= low:
        raise _fail(
            end_field,
            f"конец {minutes_to_hhmm(high)} не позже начала {minutes_to_hhmm(low)}; промежуток через полночь "
            f"записывают двумя частями: до 24:00 и после 00:00",
        )
    return minutes_to_hhmm(low), minutes_to_hhmm(high)


@_total
def parse_span(value: Any, field: str = "windows") -> tuple[str, str]:
    """Промежуток `"17:00-21:00"` → `("17:00", "21:00")`; тире любое (`-`, `–`, `—`), `24:00` — конец суток; пара `["17:00", "21:00"]` тоже."""
    if isinstance(value, list | tuple) and len(value) == 2:  # пара ["17:00", "21:00"] — тот же промежуток
        return parse_time_range(value[0], value[1], start_field=field, end_field=field)
    if not isinstance(value, str):
        raise _fail(field, f'ожидался промежуток вида "17:00-21:00", получено {_shown(value)}')
    parts = _SPAN_SPLIT.split(value.strip()) if len(value) <= 40 else []
    if len(parts) != 2 or not all(_HHMM.fullmatch(part.strip()) for part in parts):
        raise _fail(field, f'ожидался промежуток вида "17:00-21:00" (два времени ЧЧ:ММ через тире), получено {_shown(value)}')
    return parse_time_range(parts[0], parts[1], start_field=field, end_field=field)


# дни недели

WEEKDAY_SHORT: Final = ("пн", "вт", "ср", "чт", "пт", "сб", "вс")
WEEKDAY_FULL: Final = ("понедельник", "вторник", "среда", "четверг", "пятница", "суббота", "воскресенье")
_WEEKDAY_EN: Final = (
    ("mon", "monday"), ("tue", "tuesday"), ("wed", "wednesday"), ("thu", "thursday"),
    ("fri", "friday"), ("sat", "saturday"), ("sun", "sunday"),
)  # fmt: skip
_WEEKDAY_RU_OBLIQUE: Final = (  # сокращения и падежи, которые встречаются в речи («в среду», «по субботам» — до корня)
    ("пон", "понедельника", "понедельникам"), ("втор", "вторника", "вторникам"), ("сред", "среду", "среды", "средам"),
    ("четв", "четверга", "четвергам"), ("пятн", "пятницу", "пятницы", "пятницам"),
    ("суб", "субботу", "субботы", "субботам"), ("воскр", "воскресенья", "воскресеньям"),
)  # fmt: skip


def _weekday_names() -> dict[str, int]:
    names: dict[str, int] = {}
    for number in range(1, 8):
        for name in (WEEKDAY_SHORT[number - 1], WEEKDAY_FULL[number - 1], *_WEEKDAY_EN[number - 1], *_WEEKDAY_RU_OBLIQUE[number - 1]):
            names[name] = number
    return names


_WEEKDAY_NAMES: Final = _weekday_names()
_WORKDAYS: Final = (1, 2, 3, 4, 5)
_WEEKEND: Final = (6, 7)
_EVERY_DAY: Final = (1, 2, 3, 4, 5, 6, 7)
_WEEKDAY_GROUPS: Final = {
    "будни": _WORKDAYS, "будние": _WORKDAYS, "будние дни": _WORKDAYS, "рабочие": _WORKDAYS, "рабочие дни": _WORKDAYS,
    "weekdays": _WORKDAYS, "workdays": _WORKDAYS, "workweek": _WORKDAYS,
    "выходные": _WEEKEND, "выходные дни": _WEEKEND, "weekend": _WEEKEND, "weekends": _WEEKEND,
    "ежедневно": _EVERY_DAY, "каждый день": _EVERY_DAY, "все дни": _EVERY_DAY, "все": _EVERY_DAY,
    "daily": _EVERY_DAY, "everyday": _EVERY_DAY, "every day": _EVERY_DAY, "all": _EVERY_DAY,
}  # fmt: skip
_WEEKDAY_RANGE: Final = re.compile(rf"(?P<a>[^\s{_DASHES}]+)\s*[{_DASHES}]\s*(?P<b>[^\s{_DASHES}]+)")


def _weekday_number(token: str) -> int | None:
    token = token.strip().strip(".").casefold()
    if token.isascii() and token.isdigit() and len(token) <= 2:
        number = int(token)
        return number if 1 <= number <= 7 else None
    return _WEEKDAY_NAMES.get(token)


def _weekday_token(token: str) -> tuple[int, ...] | None:
    text = " ".join(token.split()).strip(".").casefold()
    if not text:
        return None
    group = _WEEKDAY_GROUPS.get(text)
    if group is not None:
        return group
    number = _weekday_number(text)
    if number is not None:
        return (number,)
    match = _WEEKDAY_RANGE.fullmatch(text)
    if match is not None:
        first, last = _weekday_number(match["a"]), _weekday_number(match["b"])
        if first is not None and last is not None and first <= last:
            return tuple(range(first, last + 1))
    return None


def _weekdays_from_text(text: str, field: str) -> list[int]:
    if len(text) > 200:
        raise _fail(field, "слишком длинная строка; нужен список дней недели")
    whole = _weekday_token(text)
    if whole is not None:
        return list(whole)
    parts = [part for part in re.split(r"[,;]+", text) if part.strip()]
    if len(parts) <= 1:
        parts = text.split()
    days: list[int] = []
    for part in parts:
        found = _weekday_token(part)
        if found is None:
            hint = "; воскресенье — 7, а не 0" if part.strip() in ("0", "8") else ""
            raise _fail(field, f"неизвестный день недели {_shown(part)}; допустимо 1 (пн) … 7 (вс) или названия: пн, вт, ср, чт, пт, сб, вс{hint}")
        days.extend(found)
    return days


@_total
def parse_weekdays(value: Any, field: str = "weekdays", *, allow_empty: bool = False) -> tuple[int, ...]:
    """Дни недели ISO (1 — понедельник … 7 — воскресенье) → по возрастанию, без повторов.

    Принимает числа `1…7`, строки `"3"`, названия (`пн`, `вторник`, `mon`), промежутки (`пн-пт`, `1-5`),
    группы (`будни`, `выходные`, `ежедневно`), список из них или строку через запятую. Ноль и восемь —
    ошибка (воскресенье — 7, а не 0).
    """
    items: Sequence[Any] = value if isinstance(value, list | tuple) else [value]
    if len(items) > 64:
        raise _fail(field, "слишком длинный список дней недели")
    days: list[int] = []
    for index, item in enumerate(items):
        name = f"{field}[{index}]" if isinstance(value, list | tuple) else field
        if isinstance(item, bool) or item is None:
            raise _fail(name, f"ожидался день недели 1 (пн) … 7 (вс), получено {_shown(item)}")
        if isinstance(item, float) and math.isfinite(item) and item == int(item):
            item = int(item)
        if isinstance(item, int):
            if not (1 <= item <= 7):
                raise _fail(name, f"день недели должен быть от 1 (понедельник) до 7 (воскресенье), получено {item}; воскресенье — 7, а не 0")
            days.append(item)
        elif isinstance(item, str):
            days.extend(_weekdays_from_text(item, name))
        else:
            raise _fail(name, f"ожидался день недели 1 (пн) … 7 (вс), получено {_shown(item)}")
    result = tuple(sorted(set(days)))
    if not result and not allow_empty:
        raise _fail(field, "список дней недели пуст; нужен хотя бы один день: 1 (пн) … 7 (вс)")
    return result


def format_weekdays(days: Iterable[int]) -> str:
    """`(1,2,3,4,5)` → `"пн–пт"`, `(6,7)` → `"сб, вс"`, `(2,4)` → `"вт, чт"`, все семь → `"ежедневно"`."""
    ordered = sorted(set(days))
    if any(isinstance(day, bool) or not isinstance(day, int) or not (1 <= day <= 7) for day in ordered):
        raise _Misuse(f"дни недели должны быть числами 1…7, получено {ordered!r}")
    if ordered == list(_EVERY_DAY):
        return "ежедневно"
    runs: list[list[int]] = []
    for day in ordered:
        if runs and day == runs[-1][-1] + 1:
            runs[-1].append(day)
        else:
            runs.append([day])
    parts: list[str] = []
    for run in runs:
        if len(run) >= 3:
            parts.append(f"{WEEKDAY_SHORT[run[0] - 1]}–{WEEKDAY_SHORT[run[-1] - 1]}")
        else:
            parts.extend(WEEKDAY_SHORT[day - 1] for day in run)
    return ", ".join(parts)


# часовой пояс

_ZONE_CHARS: Final = re.compile(r"[A-Za-z0-9_+\-/]+")
_ZONE_FORBIDDEN: Final = frozenset({"Factory", "localtime", "posixrules"})


@functools.lru_cache(maxsize=1)
def _known_zones() -> frozenset[str]:
    return frozenset(zoneinfo.available_timezones()) - _ZONE_FORBIDDEN


@functools.lru_cache(maxsize=1)
def _zones_by_casefold() -> Mapping[str, str]:
    """Имя без учёта регистра → настоящее имя; неоднозначные (если бы нашлись) не включаются."""
    seen: dict[str, str | None] = {}
    for name in _known_zones():
        key = name.casefold()
        seen[key] = None if key in seen else name
    return {key: name for key, name in seen.items() if name is not None}


@functools.lru_cache(maxsize=256)
def _load_zone(key: str) -> zoneinfo.ZoneInfo:
    return zoneinfo.ZoneInfo(key)


def _zone_hint(text: str) -> str:
    known = _known_zones()
    tail = text.rsplit("/", 1)[-1].casefold()
    close = sorted(name for name in known if name.rsplit("/", 1)[-1].casefold() == tail)[:3]
    if not close:
        close = difflib.get_close_matches(text, sorted(known), n=3, cutoff=0.6)
    return f"; возможно, вы имели в виду: {', '.join(close)}" if close else ""


@_total
def parse_timezone(value: Any, field: str = "timezone") -> str:
    """Имя часового пояса IANA → каноническое имя (`Europe/Moscow`).

    Поправка security-resources/A12: имя из `zoneinfo.available_timezones()` за вычетом `Factory`,
    `localtime`, `posixrules`; длина ≤ 64; символы `[A-Za-z0-9_+-/]`; зона действительно загружается.
    Регистр не важен (`europe/moscow` → `Europe/Moscow`). Смещения вида `UTC+3` не принимаются: у них
    нет перехода на летнее время, нужен пояс по городу.
    """
    expected = "нужно имя пояса IANA по городу, например Europe/Moscow, Asia/Novosibirsk или America/New_York"
    if not isinstance(value, str):
        raise _fail(field, f"{expected}; получено {_shown(value)}")
    text = value.strip()
    if not text:
        raise _fail(field, f"{expected}; получена пустая строка")
    if len(text) > TIMEZONE_NAME_MAX or _ZONE_CHARS.fullmatch(text) is None:
        raise _fail(field, f"{expected}; допустимы латинские буквы, цифры и символы _ + - / (не длиннее {TIMEZONE_NAME_MAX}); получено {_shown(value)}")
    known = _known_zones()
    name = text if text in known else _zones_by_casefold().get(text.casefold())
    if name is None:
        raise _fail(field, f"неизвестный часовой пояс {_shown(value)}; {expected}{_zone_hint(text)}")
    try:
        _load_zone(name)
    except Exception:  # noqa: BLE001  — файл зоны повреждён или недоступен
        raise _fail(field, f"часовой пояс {_shown(value)} не удалось загрузить; выберите другой") from None
    return name


def get_zone(name: str | tzinfo) -> zoneinfo.ZoneInfo:
    """`ZoneInfo` по имени (проверенному `parse_timezone` либо любому допустимому); `ZoneInfo` возвращается как есть.

    Бросает только `ArgError`. Результат кэшируется: календарь вызывает функцию на каждый день горизонта.
    """
    if isinstance(name, zoneinfo.ZoneInfo):
        return name
    if isinstance(name, tzinfo):
        raise ArgError("timezone", "нужен часовой пояс IANA (ZoneInfo или его имя)")
    return _load_zone(parse_timezone(name))


# даты и моменты

_DATE: Final = re.compile(r"(?P<y>[0-9]{4})-(?P<mo>[0-9]{2})-(?P<d>[0-9]{2})")
_MOMENT: Final = re.compile(
    r"(?P<y>[0-9]{4})-(?P<mo>[0-9]{2})-(?P<d>[0-9]{2})"
    r"[ Tt\xa0\N{NARROW NO-BREAK SPACE}]+"
    r"(?P<h>[0-9]{1,2}):(?P<mi>[0-9]{2})"
    r"(?::(?P<s>[0-9]{2})(?:[.,](?P<f>[0-9]{1,6}))?)?"
    r"(?:\s*(?P<z>[Zz]|[+-][0-9]{2}(?::?[0-9]{2})?))?"
)
_MOMENT_HINT: Final = "ожидалось время вида ГГГГ-ММ-ДД ЧЧ:ММ (местное; можно с поясом, например 2026-11-20T18:00:00+03:00) или дата ГГГГ-ММ-ДД"


def _make_date(match: re.Match[str], field: str, shown: Any) -> date:
    year, month, day = int(match["y"]), int(match["mo"]), int(match["d"])
    if not (YEAR_MIN <= year <= YEAR_MAX):
        raise _fail(field, f"год должен быть от {YEAR_MIN} до {YEAR_MAX}, получено {_shown(shown)}")
    try:
        return date(year, month, day)
    except ValueError:
        raise _fail(field, f"такой даты нет в календаре: {_shown(shown)}") from None


@_total
def parse_date(value: Any, field: str = "date") -> date:
    """Дата `ГГГГ-ММ-ДД` (только ASCII-цифры, настоящая дата, год 2000–2100) → `datetime.date`."""
    if isinstance(value, datetime):
        raise _fail(field, f"ожидалась дата ГГГГ-ММ-ДД без времени, получено {_shown(value.isoformat())}")
    if isinstance(value, date):
        return value
    if not isinstance(value, str):
        raise _fail(field, f"ожидалась дата вида ГГГГ-ММ-ДД, получено {_shown(value)}")
    text = value.strip()
    match = _DATE.fullmatch(text) if len(text) <= 16 else None
    if match is None:
        raise _fail(field, f"ожидалась дата вида ГГГГ-ММ-ДД (например 2026-11-20), получено {_shown(value)}")
    return _make_date(match, field, value)


def _zone_of(tz: str | tzinfo, field: str) -> tzinfo:
    try:
        return get_zone(tz) if isinstance(tz, str) else tz
    except ArgError as exc:
        raise _fail(field, f"неверный часовой пояс профиля: {exc.message}") from None


def _utc_offset(text: str, field: str, shown: Any) -> timezone:
    if text in ("Z", "z"):
        return UTC
    sign = -1 if text[0] == "-" else 1
    digits = text[1:].replace(":", "")
    hours, minutes = int(digits[:2]), int(digits[2:] or 0)
    if hours > 23 or minutes > 59:
        raise _fail(field, f"неверное смещение пояса в {_shown(shown)}: часы 0–23, минуты 0–59")
    return timezone(sign * timedelta(hours=hours, minutes=minutes))


@_total
def parse_moment(
    value: Any,
    tz: str | tzinfo,
    field: str = "deadline",
    *,
    date_only: Literal["end", "start", "error"] = "end",
) -> datetime:
    """Местное время пользователя → момент UTC (`datetime` с поясом `UTC`).

    * `2026-11-20 18:00` (можно `T` вместо пробела, секунды `:30`, `18:00` без ведущего нуля) — местное
      время в поясе `tz`;
    * `2026-11-20T18:00:00+03:00`, `…Z`, `…+0300` — время с поясом, переводится в **тот же** момент
      (ошибка черновика № 11: срок с поясом и без пояса — один момент);
    * `2026-11-20` без времени: `date_only="end"` — конец этого дня (местная полночь следующего:
      срок «до 20 ноября»), `"start"` — начало дня («не раньше 20 ноября»), `"error"` — ошибка
      (закрепление `pin.start` требует время);
    * `24:00` — конец суток (то же, что 00:00 следующего дня).

    Несуществующее местное время (перевод часов вперёд) сдвигается вперёд на длину пропуска,
    повторяющееся (назад) — первое из двух вхождений. Принимает и готовый `datetime` с поясом (наивный
    — ошибка), и `date`.
    """
    if date_only not in ("end", "start", "error"):
        raise _Misuse(f"date_only: допустимо end, start или error, получено {date_only!r}")
    if isinstance(value, datetime):
        if value.tzinfo is None or value.utcoffset() is None:
            raise _fail(field, "время без пояса недопустимо: нужен момент с поясом либо строка с местным временем")
        return value.astimezone(UTC)
    zone = _zone_of(tz, field)
    if isinstance(value, date):
        return _bare_date_moment(value, zone, field, date_only)
    if not isinstance(value, str):
        raise _fail(field, f"{_MOMENT_HINT}; получено {_shown(value)}")
    text = value.strip()
    if len(text) > 48:
        raise _fail(field, f"{_MOMENT_HINT}; получено {_shown(value)}")
    if _DATE.fullmatch(text):
        return _bare_date_moment(parse_date(text, field), zone, field, date_only)
    match = _MOMENT.fullmatch(text)
    if match is None:
        raise _fail(field, f"{_MOMENT_HINT}; получено {_shown(value)}")
    day = _make_date(match, field, value)
    hours, minutes = int(match["h"]), int(match["mi"])
    seconds = int(match["s"] or 0)
    micro = int((match["f"] or "0").ljust(6, "0"))
    if minutes > 59 or seconds > 59 or hours > 24 or (hours == 24 and (minutes or seconds or micro)):
        raise _fail(field, f"неверное время суток в {_shown(value)}: часы 0–23 (24:00 — конец суток), минуты и секунды 0–59")
    if hours == 24:
        day, hours = day + timedelta(days=1), 0
    naive = datetime(day.year, day.month, day.day, hours, minutes, seconds, micro)
    if match["z"] is not None:
        return naive.replace(tzinfo=_utc_offset(match["z"], field, value)).astimezone(UTC)
    return naive.replace(tzinfo=zone).astimezone(UTC)


def _bare_date_moment(day: date, zone: tzinfo, field: str, date_only: str) -> datetime:
    if date_only == "error":
        raise _fail(field, "нужна дата со временем в формате ГГГГ-ММ-ДД ЧЧ:ММ, одной даты недостаточно")
    if not (YEAR_MIN <= day.year <= YEAR_MAX):
        raise _fail(field, f"год должен быть от {YEAR_MIN} до {YEAR_MAX}, получено {day.year}")
    if date_only == "end":
        day += timedelta(days=1)
    return datetime(day.year, day.month, day.day, tzinfo=zone).astimezone(UTC)


def _aware_utc(moment: Any, field: str = "момент") -> datetime:
    if not isinstance(moment, datetime) or moment.tzinfo is None or moment.utcoffset() is None:
        raise _fail(field, "нужен момент времени с поясом (время без пояса недопустимо)")
    return moment.astimezone(UTC)


def format_deadline(moment: datetime, tz: str | tzinfo) -> str:
    """Срок для справки: ровно местная полночь — это «конец предыдущего дня», пишется одной датой (`2026-11-30`).

    Иначе `ГГГГ-ММ-ДД ЧЧ:ММ`. Обратное к `parse_moment(..., date_only="end")`.
    """
    local = _aware_utc(moment).astimezone(_zone_of(tz, "timezone"))
    if local.time() == time(0) and local.fold == 0:
        return (local.date() - timedelta(days=1)).isoformat()
    return local.strftime("%Y-%m-%d %H:%M")


def local_date_of(moment: datetime, tz: str | tzinfo) -> date:
    """Местная календарная дата момента (для «расписание устарело», горизонта и подписей дней)."""
    return _aware_utc(moment).astimezone(_zone_of(tz, "timezone")).date()
