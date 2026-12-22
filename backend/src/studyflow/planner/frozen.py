from __future__ import annotations

import copy
import math
from collections.abc import Iterable, Mapping
from typing import Any

from .checks import ModelError


def _readonly(name: str):
    def method(self, *args: Any, **kwargs: Any):
        raise TypeError(f"{type(self).__name__} неизменяем: {name}() недоступен")

    method.__name__ = name
    return method


class FrozenDict(dict):
    """Словарь, который нельзя изменить после создания."""

    __slots__ = ()

    __setitem__ = _readonly("__setitem__")
    __delitem__ = _readonly("__delitem__")
    __ior__ = _readonly("__ior__")
    clear = _readonly("clear")
    pop = _readonly("pop")
    popitem = _readonly("popitem")
    setdefault = _readonly("setdefault")
    update = _readonly("update")

    def __hash__(self) -> int:  # type: ignore[override]
        return hash(frozenset(self.items()))

    def __reduce__(self):
        return (FrozenDict, (dict(self),))

    def __copy__(self) -> FrozenDict:
        return self

    def __deepcopy__(self, memo: dict[int, Any]) -> FrozenDict:
        return FrozenDict((copy.deepcopy(k, memo), copy.deepcopy(v, memo)) for k, v in self.items())


class FrozenList(list):
    """Список, который нельзя изменить после создания."""

    __slots__ = ()

    __setitem__ = _readonly("__setitem__")
    __delitem__ = _readonly("__delitem__")
    __iadd__ = _readonly("__iadd__")
    __imul__ = _readonly("__imul__")
    append = _readonly("append")
    clear = _readonly("clear")
    extend = _readonly("extend")
    insert = _readonly("insert")
    pop = _readonly("pop")
    remove = _readonly("remove")
    reverse = _readonly("reverse")
    sort = _readonly("sort")

    def __hash__(self) -> int:  # type: ignore[override]
        return hash(tuple(self))

    def __reduce__(self):
        return (FrozenList, (list(self),))

    def __copy__(self) -> FrozenList:
        return self

    def __deepcopy__(self, memo: dict[int, Any]) -> FrozenList:
        return FrozenList(copy.deepcopy(v, memo) for v in self)


def freeze(value: Any, _path: str = "значение") -> Any:
    """Глубоко заморозить JSON-подобное значение: dict → FrozenDict, list → FrozenList, tuple остаётся tuple.

    Допустимы `dict` (ключи — строки), `list`, `tuple`, `str`, `int`, `float` (конечный), `bool`,
    `None`. Остальное — `ModelError` с путём до места: так в отчёт или дерево правила не попадут
    `datetime`, `Decimal` или `NaN`, которые потом не запишутся в JSON.
    """
    if value is None or isinstance(value, (bool, int, str)):
        return value
    if isinstance(value, float):
        if not math.isfinite(value):
            raise ModelError(f"{_path}: NaN и бесконечности в JSON недопустимы")
        return value
    if isinstance(value, Mapping):
        items = []
        for key, item in value.items():
            if not isinstance(key, str):
                raise ModelError(f"{_path}: ключ {key!r} — не строка")
            items.append((key, freeze(item, f"{_path}.{key}")))
        return FrozenDict(items)
    if isinstance(value, list):
        return FrozenList(freeze(item, f"{_path}[{i}]") for i, item in enumerate(value))
    if isinstance(value, tuple):
        return tuple(freeze(item, f"{_path}[{i}]") for i, item in enumerate(value))
    raise ModelError(f"{_path}: значение типа {type(value).__name__} не является JSON-значением")


def thaw(value: Any) -> Any:
    """Обратное к `freeze`: обычные `dict` и `list` (кортежи тоже становятся списками) — для `json.dumps`."""
    if isinstance(value, Mapping):
        return {key: thaw(item) for key, item in value.items()}
    if isinstance(value, (list, tuple)):
        return [thaw(item) for item in value]
    return value


def frozen_mapping(items: Iterable[tuple[Any, Any]] | Mapping[Any, Any]) -> FrozenDict:
    """Неглубокая заморозка словаря с любыми ключами (например, `{номер: Task}`), ключи по возрастанию."""
    pairs = items.items() if isinstance(items, Mapping) else items
    return FrozenDict(sorted(pairs, key=lambda pair: pair[0]))
