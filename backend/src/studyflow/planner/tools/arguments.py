from __future__ import annotations

import json
import traceback
from collections.abc import Iterable
from typing import Any

from studyflow.solver.problem import Problem

from ...chat.sanitize import clean_text
from .. import digest
from ..values import ArgError
from .common import (
    _ARG_MAX_DEPTH,
    _ARG_MAX_NODES,
    _FIELD_ARGUMENT,
    _LISTED,
    _NAME_MAX,
    _QUERY_MAX,
    ActivityCallback,
    log,
)

# строки, аргументы, журнал


def clean_args(value: Any) -> Any:
    """Рекурсивно очистить строки аргументов (значения и ключи) `sanitize.clean_text`: без NUL и одиночных суррогатов.

    Списки и словари возвращаются новыми; прочие значения — как есть. Слишком глубокий или слишком большой аргумент —
    `ArgError` (деревья правил — 6 уровней и 64 узла; остальное — списки и строки).
    """
    budget = [_ARG_MAX_NODES]

    def walk(item: Any, depth: int) -> Any:
        budget[0] -= 1
        if budget[0] < 0:
            raise ArgError("аргументы", "слишком большой аргумент: упростите вызов или разбейте его на несколько")
        if isinstance(item, str):
            return clean_text(item)
        if isinstance(item, list | tuple):
            if depth >= _ARG_MAX_DEPTH:
                raise ArgError("аргументы", "слишком глубокая вложенность")
            return [walk(part, depth + 1) for part in item]
        if isinstance(item, dict):
            if depth >= _ARG_MAX_DEPTH:
                raise ArgError("аргументы", "слишком глубокая вложенность")
            return {
                (clean_text(key) if isinstance(key, str) else key): walk(part, depth + 1) for key, part in item.items()
            }
        return item

    return walk(value, 0)


def _frames(exc: BaseException, depth: int = 3) -> str:
    """Тип исключения и кадры стека — без текста исключения (он несёт значения пользователя).

    Цепочку причин пишем так же, не глубже `depth` исключений.
    """
    parts: list[str] = []
    seen: set[int] = set()
    current: BaseException | None = exc
    while current is not None and id(current) not in seen and len(parts) < depth:
        seen.add(id(current))
        kind = type(current)
        parts.append(f"{kind.__module__}.{kind.__qualname__}\n{''.join(traceback.format_tb(current.__traceback__))}")
        current = current.__cause__ or current.__context__
    return "\n— вызвано —\n".join(parts)


def _clip(text: str, limit: int) -> str:
    return text if len(text) <= limit else text[: max(limit - 1, 0)].rstrip() + "…"


def _input_hash(problem: Problem | None) -> str:
    try:
        return problem.input_hash() if problem is not None else "?"
    except Exception:  # noqa: BLE001 — журнал не должен падать из-за хэша
        return "?"


def _safe_emit(callback: ActivityCallback | None, tool_name: str, state: str, ok: bool | None) -> None:
    """Событие активности наружу; обратный вызов не может сломать ни инструмент, ни перестроение."""
    if callback is None:
        return
    try:
        callback(tool_name, state, ok)
    except Exception as exc:  # noqa: BLE001
        log.warning("событие активности не доставлено (%s)", type(exc).__name__)


def _node(value: Any, field: str, *, number: bool = False) -> Any:
    """Дерево правила или формулы из аргумента: объект; строка с JSON-объектом тоже годится (модели так иногда делают).

    Строки внутри разобранной строки очищаются ещё раз: `json.loads` превращает escape-последовательности в настоящие символы.
    """
    if isinstance(value, str):
        if len(value) > 20_000:
            raise ArgError(field, 'слишком длинное описание; нужен JSON-объект с полем "op"')
        try:
            parsed = json.loads(value)
        except (ValueError, RecursionError):
            raise ArgError(field, 'нужен JSON-объект с полем "op", а получена строка, не являющаяся JSON') from None
        value = clean_args(parsed)
    if isinstance(value, dict) or (number and isinstance(value, int | float) and not isinstance(value, bool)):
        return value
    raise ArgError(field, 'нужен JSON-объект с полем "op"' + (" (или число)" if number else ""))


def _text_arg(value: Any, field: str) -> str | None:
    """Необязательная строка поиска или фильтра: числа становятся строками, пустое — «не передано»."""
    if value is None:
        return None
    if isinstance(value, bool) or not isinstance(value, str | int | float):
        raise ArgError(field, "нужна строка")
    text = " ".join(str(value).split())
    if len(text) > _QUERY_MAX:
        raise ArgError(field, f"слишком длинная строка: допустимо не больше {_QUERY_MAX} символов")
    return text or None


def _argument_names(fields: Iterable[str]) -> list[str]:
    """Поля задачи копии → имена аргументов инструментов (`duration_min` → `hours`), без повторов, в порядке полей."""
    names = (_FIELD_ARGUMENT.get(name, name) for name in fields)
    return list(dict.fromkeys(names))


def _named(prefix: str, pairs: Iterable[tuple[int, str]], limit: int = _LISTED) -> tuple[list[str], int]:
    """`["T1 Лаба 3", …]` — не больше `limit` штук; второе число — сколько не показано."""
    items = [(num, title) for num, title in pairs]
    shown = [f"{prefix}{num} {digest.one_line(title, _NAME_MAX)}".rstrip() for num, title in items[:limit]]
    return shown, max(len(items) - limit, 0)
