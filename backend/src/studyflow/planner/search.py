from __future__ import annotations

import datetime as dt
import unicodedata
from collections.abc import Iterable
from typing import Final

from .model import Task

SEARCH_LIMIT: Final = 300  # сколько совпадений возвращать самое большее (предел активных задач по умолчанию)

_QUERY_CHARS: Final = 400  # дальше запрос не читается: поиск не должен зависеть от длины мусора
_QUERY_WORDS: Final = 16  # слов запроса, которые учитываются
_ROOT_MIN: Final = 3  # общий корень — не короче трёх букв
_STOP_LEN: Final = 2  # слова не длиннее этого отбрасываются, если в запросе есть другие

_FAR_FUTURE: Final = dt.datetime.max.replace(tzinfo=dt.UTC)


def normalize_text(text: str) -> str:
    """Нормализованная строка для сравнения: `"Лаба №3, Физика!"` → `"лаба 3 физика"`."""
    text = unicodedata.normalize("NFKC", text.replace("№", " ")).casefold().replace("ё", "е")  # NFKC читает «№» как «No»
    kept = []
    for char in text:
        if unicodedata.category(char).startswith("M"):  # ударения и прочие комбинирующие знаки
            continue
        kept.append(char if char.isalnum() else " ")
    return " ".join("".join(kept).split())


def words_of(text: str) -> tuple[str, ...]:
    """Слова нормализованной строки."""
    return tuple(normalize_text(text).split())


def _common_prefix(left: str, right: str) -> int:
    count = 0
    for a, b in zip(left, right, strict=False):
        if a != b:
            break
        count += 1
    return count


def words_match(query_word: str, title_word: str) -> bool:
    """Слова равны либо имеют общий корень; цифры — только точно."""
    if query_word == title_word:
        return True
    if query_word.isdigit() or title_word.isdigit():
        return False
    shortest = min(len(query_word), len(title_word))
    return _common_prefix(query_word, title_word) >= max(_ROOT_MIN, shortest - 2)


def _significant(words: tuple[str, ...]) -> tuple[str, ...]:
    chosen = tuple(word for word in words if len(word) > _STOP_LEN or word.isdigit())
    return chosen or words


def _urgency(task: Task) -> tuple[bool, dt.datetime, int]:
    """Порядок внутри ступени: сначала срочные (срок раньше), без срока — после, затем по номеру."""
    return (task.deadline is None, task.deadline or _FAR_FUTURE, task.num)


def search_tasks(tasks: Iterable[Task], query: str, *, limit: int = SEARCH_LIMIT) -> list[Task]:
    """Задачи, подходящие под `query`, от лучших совпадений к худшим; не больше `limit`.

    Запрос без единого слова (пустой, из одной пунктуации) ничего не находит. Задачи любых статусов —
    фильтр по статусу делает вызывающий. Ничего не меняет.
    """
    if not isinstance(query, str):
        raise TypeError("запрос поиска должен быть строкой")
    if isinstance(limit, bool) or not isinstance(limit, int) or limit < 1:
        raise ValueError("limit должен быть целым числом не меньше 1")
    normalized = normalize_text(query[:_QUERY_CHARS])
    all_words = tuple(normalized.split()[:_QUERY_WORDS])
    if not all_words:
        return []
    wanted = _significant(all_words)
    normalized = " ".join(all_words)

    ranked: list[tuple[int, int, tuple[bool, dt.datetime, int], Task]] = []
    for task in tasks:
        title = normalize_text(task.title)
        if not title:
            continue
        if title == normalized:
            tier, matched = 0, len(wanted)
        elif title.startswith(normalized):
            tier, matched = 1, len(wanted)
        else:
            title_words = title.split()
            matched = sum(1 for word in wanted if any(words_match(word, other) for other in title_words))
            if matched == len(wanted):
                tier = 2
            elif matched:
                tier = 3
            else:
                continue
        ranked.append((tier, -matched if tier == 3 else 0, _urgency(task), task))
    ranked.sort(key=lambda row: row[:3])
    return [row[3] for row in ranked[:limit]]


__all__ = ["SEARCH_LIMIT", "normalize_text", "search_tasks", "words_match", "words_of"]
