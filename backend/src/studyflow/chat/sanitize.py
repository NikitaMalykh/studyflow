from __future__ import annotations

import re
from collections.abc import Iterable, Mapping
from typing import Any

ZWSP = "\u200b"

# Теги-токены модели вне формы <|…|> (из added_tokens токенизатора qwen3.8-flash-heretic;
# 23 из 33 служебных токенов этой модели имеют вид <|…|> и покрываются общим шаблоном).
BASE_CONTROL_TAGS = (
    "think",
    "tool_call",
    "tool_response",
    "tts_pad",
    "tts_text_bos",
    "tts_text_eod",
    "tts_text_bos_single",
)

# Управляющие символы, кроме табуляции и перевода строки (\r к этому моменту уже заменён).
_CONTROL_CHARS = {
    code: None
    for code in (*range(0x09), 0x0B, 0x0C, *range(0x0D, 0x20), *range(0x7F, 0xA0))
}


def clean_text(text: str) -> str:
    """Привести текст к виду, пригодному для хранения и отправки модели.

    Переводы строк → `\\n`; удаляются NUL и прочие управляющие символы (кроме `\\t`, `\\n`)
    и одиночные суррогаты — `jsonb` и UTF-8 их не принимают, и одна такая запись сломала бы
    сохранение хода целиком.
    """
    text = text.replace("\r\n", "\n").replace("\r", "\n")
    text = text.translate(_CONTROL_CHARS)
    return text.encode("utf-8", "ignore").decode("utf-8")


CLEAN_DEEP_MAX_DEPTH = 100


def clean_deep(value: Any, *, _depth: int = 0) -> Any:
    """`clean_text` для каждой строки JSON-значения на любой глубине: и значений, и ключей объектов.

    Нужна там, где в `jsonb` (или в запрос к модели) уходит дерево, а не одна строка: аргументы вызова
    инструмента после `json.loads` содержат настоящие NUL и одиночные суррогаты, если модель написала
    их escape-последовательностями (`\\u0000`, `\\ud800`). Возвращает новое значение из `dict`, `list`,
    `str`, `int`, `float`, `bool`, `None` (кортежи становятся списками); исходное не меняется.
    Значение не из JSON (в том числе нестроковый ключ) — `TypeError`; вложенность глубже
    `CLEAN_DEEP_MAX_DEPTH` — `ValueError`: вызывающий не упирается в предел рекурсии интерпретатора.
    """
    if isinstance(value, str):
        return clean_text(value)
    if value is None or isinstance(value, bool | int | float):
        return value
    if _depth >= CLEAN_DEEP_MAX_DEPTH:
        raise ValueError("слишком глубокая вложенность")
    if isinstance(value, Mapping):
        out: dict[str, Any] = {}
        for key, item in value.items():
            if not isinstance(key, str):
                raise TypeError("ключ объекта должен быть строкой")
            out[clean_text(key)] = clean_deep(item, _depth=_depth + 1)
        return out
    if isinstance(value, list | tuple):
        return [clean_deep(item, _depth=_depth + 1) for item in value]
    raise TypeError(f"значение типа {type(value).__name__} не является JSON-значением")


class Neutralizer:
    """Ставит U+200B после `<` у строк, которые токенизатор превратил бы в служебные токены."""

    def __init__(self, extra_tags: Iterable[str] = ()) -> None:
        names = {*BASE_CONTROL_TAGS}
        names.update(tag.strip("<>/ ") for tag in extra_tags if tag.strip("<>/ "))
        alternation = "|".join(re.escape(name) for name in sorted(names, key=len, reverse=True))
        # Все квантификаторы ограничены, поэтому время разбора линейно по длине текста.
        self._pattern = re.compile(
            rf"<(?=\|[^<>|\n]{{1,80}}\|>|｜[^<>｜\n]{{1,80}}｜>|/?(?:{alternation})>)",
            re.IGNORECASE,
        )

    def __call__(self, text: str) -> str:
        return self._pattern.sub("<" + ZWSP, text)


neutralize = Neutralizer()
