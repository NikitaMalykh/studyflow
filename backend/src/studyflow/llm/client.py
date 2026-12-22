from __future__ import annotations

import asyncio
import contextlib
import json
import logging
import re
import threading
import time
import uuid
from collections.abc import AsyncIterator, Callable, Iterable
from datetime import UTC, datetime, timedelta
from types import SimpleNamespace
from typing import Any, Final, Protocol
from zoneinfo import ZoneInfo

from ..core.config import Settings

log = logging.getLogger(__name__)


class LlmClient(Protocol):
    def aprocess(self, chat: Any, reasoning: Any = ..., **options: Any) -> AsyncIterator[dict[str, Any]]: ...
    async def aclose(self) -> None: ...


class RealLLM:
    """`llm.LLM` поверх `openai.AsyncOpenAI`; профиль размышлений закреплён настройкой."""

    def __init__(self, settings: Settings) -> None:
        import httpx
        import openai

        from .engine import LLM

        # Логгеры SDK на уровне DEBUG печатают тела запросов — а там тексты и картинки пользователей.
        # openai 3.x ходит через httpx2/httpcore2, прежние имена оставлены для старых версий.
        for name in ("openai", "httpx", "httpcore", "httpx2", "httpcore2"):
            logging.getLogger(name).setLevel(logging.WARNING)

        self._api = openai.AsyncOpenAI(
            base_url=settings.llm_base_url,
            api_key=settings.llm_api_key,
            timeout=httpx.Timeout(settings.llm_timeout, connect=5.0),
            max_retries=1,
        )
        self._llm = LLM(self._api, settings.llm_model, reasoning_profile=settings.llm_profile)

    def aprocess(self, chat: Any, reasoning: Any = "off", **options: Any) -> AsyncIterator[dict[str, Any]]:
        return self._llm.aprocess(chat, reasoning, **options)

    async def aclose(self) -> None:
        await self._api.close()


def _last_user_text(chat: Any) -> str:
    for message in reversed(list(chat)):
        if message.get("role") != "user":
            continue
        content = message.get("content")
        if isinstance(content, str):
            return content
        return "".join(p.get("text", "") for p in content or [] if isinstance(p, dict) and p.get("type") == "text")
    return ""


# Что `FakeLLM` передаёт настоящему `llm.LLM` в команде `/plan` из параметров `aprocess` автомата хода.
_LLM_OPTIONS = (
    "max_tokens", "keep_images", "tool_registry", "guard", "approve", "parallel_tools",
    "max_tool_rounds", "tool_timeout", "max_tool_output",
)  # fmt: skip

# Строка `prompt.time_note`, из которой команда `/plan` узнаёт пояс пользователя: «(служебная справка: сейчас 13:15, Europe/Moscow; …»
_ZONE_IN_NOTE = re.compile(r"служебная справка: сейчас \d{1,2}:\d{2}, ([A-Za-z0-9_+\-/]{1,64});")

# Задачи команды `/plan`: (название, часов, срок через столько дней, баллов).
PLAN_TASKS = (("Лабораторная", 3, 3, 10), ("Реферат", 2, 5, 5))

# Начало справки о состоянии в последнем сообщении пользователя (`prompt.time_note`): всё до неё написал пользователь.
_NOTE_MARK = "\n\n(служебная справка"

# Строка задачи в справке (`planner/digest.py`): «T7 | Лабораторная | …». Из них команда `/clear` берёт идентификаторы.
_TASK_ROW = re.compile(r"^T([1-9][0-9]{0,5}) \|", re.MULTILINE)


# Полный текст для команды `/long`: 59 предложений, которые можно разбить на части.
_LONG_TEXT: Final = " ".join(f"This is sentence {i} of the long test response from Studyflow." for i in range(1, 60))
# Сколько слов отдавать при первом вызове `/long` перед имитацией обрыва по лимиту длины.
_LONG_PART_WORDS: Final = 150


class FakeLLM:
    """Потоковая имитация модели для демо и проверки ошибок.

    `/plan` и `/clear` запускают настоящий цикл вызова инструментов с подменным
    клиентом OpenAI. Двух задач из `/plan` достаточно для запроса подтверждения
    при удалении. Если в тексте есть обе команды, приоритет у `/plan`."""

    def __init__(self, delay: float = 0.03, *, clock: Callable[[], datetime] | None = None) -> None:
        self.delay = delay
        self._clock = clock or (lambda: datetime.now(UTC))  # «сегодня» для сроков команды `/plan`

    @staticmethod
    def _chunk(message: dict[str, Any], **extra: Any) -> dict[str, Any]:
        return {
            "model": "fake",
            "created_at": datetime.now(UTC).isoformat(),
            "message": message,
            "done": False,
            **extra,
        }

    def _reply(self, prompt: str) -> str:
        shown = prompt.split("\n\n(служебная справка")[0].strip()
        if "/long" in prompt:
            return _LONG_TEXT
        if shown:
            return f"Это тестовый ответ Studyflow без настоящей модели. Вы написали: «{shown[:300]}». Всё работает."
        return "Это тестовый ответ Studyflow без настоящей модели. Картинку я получил."

    async def aprocess(
        self, chat: Any, reasoning: Any = "off", *, cancel: Any = None, **options: Any
    ) -> AsyncIterator[dict[str, Any]]:
        # Вставка-продолжение живёт рядом с системным промптом; импорт отложенный, как у `llm.LLM` ниже.
        from ..chat.prompt import CONTINUATION_PROMPT

        started = time.monotonic()
        prompt = _last_user_text(chat)
        delay = self.delay * (10 if "/slow" in prompt else 1)
        spoken: list[str] = []

        async def pause() -> bool:
            """True, если за время паузы пришла отмена."""
            if isinstance(cancel, asyncio.Event):
                try:
                    await asyncio.wait_for(cancel.wait(), delay)
                    return True
                except TimeoutError:
                    return False
            await asyncio.sleep(delay)
            return isinstance(cancel, threading.Event) and cancel.is_set()

        def final(reason: str, **extra: Any) -> dict[str, Any]:
            text = "".join(spoken)
            return {
                **self._chunk({"role": "assistant", "content": ""}),
                "done": True,
                "done_reason": reason,
                "total_duration": int((time.monotonic() - started) * 1e9),
                "messages": [{"role": "assistant", "content": text}] if text else [],
                **extra,
            }

        if "/error" in prompt:
            await pause()
            yield final("error", error={"type": "APIConnectionError", "message": "имитация сбоя сервера ЛЛМ"})
            return
        if "/empty" in prompt:
            yield final("stop")
            return
        # Команду ищем только в том, что написал пользователь: справка о состоянии в конце сообщения (названия задач) — не команда.
        written = prompt.split(_NOTE_MARK)[0]
        if "/plan" in written and options.get("tool_registry"):
            async with contextlib.aclosing(self._plan_turn(chat, reasoning, cancel, options)) as chunks:
                async for item in chunks:
                    yield item
            return
        if "/clear" in written and options.get("tool_registry"):
            async with contextlib.aclosing(self._clear_turn(chat, reasoning, cancel, options)) as chunks:
                async for item in chunks:
                    yield item
            return

        # Команда `/long`: имитация обрыва ответа по лимиту длины (done_reason == "length").
        # При первом вызове отдаёт только первую часть текста и завершается с "length";
        # при продолжении (в истории уже есть ответ ассистента после /long) — досказывает остаток с "stop".
        # Ищем последнее пользовательское сообщение, которое не является вставкой-продолжением,
        # и проверяем, содержит ли оно /long. Служебная справка в конце сообщения — не команда.
        last_user_long: str | None = None
        for message in reversed(list(chat)):
            if message.get("role") != "user":
                continue
            content = message.get("content")
            if not isinstance(content, str):
                continue
            written = content.split(_NOTE_MARK)[0]
            if written != CONTINUATION_PROMPT:
                last_user_long = written
                break

        if last_user_long is not None and "/long" in last_user_long:
            all_words = _LONG_TEXT.split(" ")
            # Считаем только ответы ассистента ПОСЛЕ последнего пользовательского /long.
            # Вставка CONTINUATION_PROMPT и более старые ответы не учитываются.
            found_long = False
            words_after = 0
            for message in list(chat):
                role = message.get("role")
                content = message.get("content")
                if role == "user":
                    written = content.split(_NOTE_MARK)[0] if isinstance(content, str) else ""
                    if written == CONTINUATION_PROMPT:
                        continue
                    if "/long" in written:
                        found_long = True
                        words_after = 0
                        continue
                if found_long and role == "assistant" and isinstance(content, str) and content:
                    words_after += len(content.split())

            if words_after > 0:
                # Продолжение: досказываем остаток.
                words = all_words[words_after:]
                reason = "stop"
            else:
                # Первый вызов: отдаём только начальную часть и обрываемся.
                words = all_words[:_LONG_PART_WORDS]
                reason = "length"

            for index, word in enumerate(words):
                if await pause():
                    yield final("cancelled")
                    return
                piece = word if index == 0 else " " + word
                spoken.append(piece)
                yield self._chunk({"role": "assistant", "content": piece})

            tokens = max(1, len("".join(spoken)) // 4)
            yield final(reason, usage={"prompt_tokens": 1, "completion_tokens": tokens, "total_tokens": tokens + 1})
            return

        words = self._reply(written).split(" ")
        for index, word in enumerate(words):
            if await pause():
                yield final("cancelled")
                return
            piece = word if index == 0 else " " + word
            spoken.append(piece)
            yield self._chunk({"role": "assistant", "content": piece})
        tokens = max(1, len("".join(spoken)) // 4)
        yield final("stop", usage={"prompt_tokens": 1, "completion_tokens": tokens, "total_tokens": tokens + 1})

    def _plan_turn(
        self, chat: Any, reasoning: Any, cancel: Any, options: dict[str, Any]
    ) -> AsyncIterator[dict[str, Any]]:
        """Ход команды `/plan`: настоящий `llm.LLM` над поддельным клиентом, который отвечает двумя ответами модели.

        Первый — слова и вызовы `add_task` (по `PLAN_TASKS`), второй, после результатов инструментов, — итоговый текст.
        «Сегодня» для сроков берётся в поясе пользователя из служебной строки запроса (так же, как её пишет `prompt.py`).
        """
        # отложенный импорт: имитация без планировщика `LLM` не загружает
        from .engine import LLM

        today = self._clock().astimezone(_zone_from(chat)).date()
        api = _PlanApi(self.delay, today)
        llm = LLM(api, "fake", reasoning_profile="none")
        kept = {name: options[name] for name in _LLM_OPTIONS if name in options}
        return llm.aprocess(chat, reasoning, cancel=cancel, **kept)

    def _clear_turn(
        self, chat: Any, reasoning: Any, cancel: Any, options: dict[str, Any]
    ) -> AsyncIterator[dict[str, Any]]:
        """Ход команды `/clear`: настоящий `llm.LLM` над поддельным клиентом, который отвечает вызовом `delete_tasks`.

        Первый ответ модели — слова и один вызов `delete_tasks` по всем задачам из справки о состоянии в конце сообщения
        (как настоящая модель, поддельная знает о задачах только то, что в справке); задач меньше порога подтверждения —
        вызов всё равно идёт. Второй ответ, после результата инструмента, — итоговый текст. В справке нет задач — один текст.
        """
        from .engine import LLM

        api = _ClearApi(self.delay, _task_ids(_last_user_text(chat)))
        llm = LLM(api, "fake", reasoning_profile="none")
        kept = {name: options[name] for name in _LLM_OPTIONS if name in options}
        return llm.aprocess(chat, reasoning, cancel=cancel, **kept)

    async def aclose(self) -> None:
        return None


def _zone_from(chat: Any) -> ZoneInfo:
    """Пояс пользователя из служебной строки последнего сообщения; нет строки или имя неизвестно — UTC."""
    found = _ZONE_IN_NOTE.search(_last_user_text(chat))
    if found is not None:
        with contextlib.suppress(Exception):  # имя, которое нельзя загрузить, — повод взять UTC, а не упасть
            return ZoneInfo(found.group(1))
    return ZoneInfo("UTC")


class _PlanStream:
    """Поток одного ответа модели для `/plan`: `(пауза?, чанк)` по порядку; `close()` — как у настоящего потока."""

    def __init__(self, items: Iterable[tuple[bool, Any]], delay: float) -> None:
        self._items = items
        self._delay = delay

    def __aiter__(self) -> AsyncIterator[Any]:
        return self._generate()

    async def _generate(self) -> AsyncIterator[Any]:
        for pause, item in self._items:
            if pause:
                await asyncio.sleep(self._delay)  # слово за словом; отмену снимает `LLM`, отменяя ожидание потока
            yield item

    async def close(self) -> None:
        return None


class _PlanApi:
    """Поддельный клиент `openai` для `/plan`: на запрос без результатов инструментов отвечает вызовами, с ними — итогом.

    Что считать результатами, решает хвост истории после последнего сообщения пользователя: старые ходы чата
    (трассы, развёрнутые в запрос) этого не меняют.
    """

    base_url = "http://fake.invalid/v1"

    def __init__(self, delay: float, today: Any) -> None:
        self._delay = delay
        self._today = today
        self._titles = [title for title, *_ in PLAN_TASKS]
        self.chat = SimpleNamespace(completions=SimpleNamespace(create=self._create))

    async def _create(self, **request: Any) -> _PlanStream:
        tail = _tail_after_user(request["messages"])
        results = [m for m in tail if m.get("role") == "tool"]
        items = self._answer(results) if results else self._announce()
        return _PlanStream(items, self._delay)

    def _announce(self) -> list[tuple[bool, Any]]:
        """Слова «Добавляю…» и два вызова `add_task` с аргументами строкой JSON — как их присылает сервер."""
        items = [(True, _text_chunk(word)) for word in _words("Добавляю две задачи в план.")]
        calls = []
        for title, hours, days, points in PLAN_TASKS:
            arguments = {
                "title": title,
                "hours": hours,
                "deadline": (self._today + timedelta(days=days)).isoformat(),
                "points": points,
            }
            calls.append((f"call_{uuid.uuid4().hex[:12]}", "add_task", json.dumps(arguments, ensure_ascii=False)))
        items += [(False, _calls_chunk(calls)), (False, _finish_chunk("tool_calls")), (False, _usage_chunk())]
        return items

    def _answer(self, results: list[dict[str, Any]]) -> list[tuple[bool, Any]]:
        words = _words(_plan_answer(self._titles, results))
        return [*((True, _text_chunk(word)) for word in words), (False, _finish_chunk("stop")), (False, _usage_chunk())]


def _task_ids(prompt: str) -> list[str]:
    """Идентификаторы задач из справки о состоянии в конце сообщения (строки `T7 | название | …`), по порядку, без повторов."""
    _, mark, note = prompt.partition(_NOTE_MARK)
    if not mark:
        return []
    found: list[str] = []
    for number in _TASK_ROW.findall(note):
        ident = f"T{number}"
        if ident not in found:
            found.append(ident)
    return found


class _ClearApi:
    """Поддельный клиент `openai` для `/clear`: на запрос без результатов инструментов отвечает вызовом, с ними — итогом."""

    base_url = "http://fake.invalid/v1"

    def __init__(self, delay: float, ids: list[str]) -> None:
        self._delay = delay
        self._ids = ids
        self.chat = SimpleNamespace(completions=SimpleNamespace(create=self._create))

    async def _create(self, **request: Any) -> _PlanStream:
        tail = _tail_after_user(request["messages"])
        results = [m for m in tail if m.get("role") == "tool"]
        items = self._answer(results) if results else self._announce()
        return _PlanStream(items, self._delay)

    def _announce(self) -> list[tuple[bool, Any]]:
        """Слова «Удаляю…» и один вызов `delete_tasks` со всеми идентификаторами (аргументы — строка JSON, как у сервера)."""
        if not self._ids:
            return self._said("Удалять нечего: в справке нет активных задач.")
        items = [(True, _text_chunk(word)) for word in _words("Удаляю все задачи.")]
        call = (f"call_{uuid.uuid4().hex[:12]}", "delete_tasks", json.dumps({"ids": self._ids}, ensure_ascii=False))
        return [*items, (False, _calls_chunk([call])), (False, _finish_chunk("tool_calls")), (False, _usage_chunk())]

    def _answer(self, results: list[dict[str, Any]]) -> list[tuple[bool, Any]]:
        return self._said(_clear_answer(results))

    @staticmethod
    def _said(text: str) -> list[tuple[bool, Any]]:
        words = _words(text)
        return [*((True, _text_chunk(word)) for word in words), (False, _finish_chunk("stop")), (False, _usage_chunk())]


def _clear_answer(results: list[dict[str, Any]]) -> str:
    """Итоговый текст по результату `delete_tasks`: сколько удалено, либо что пользователь не подтвердил, либо ошибка."""
    try:
        data = json.loads(results[0].get("content") or "")
    except ValueError:
        data = None
    if isinstance(data, dict) and data.get("ok") is True:
        deleted, more = data.get("deleted"), data.get("deleted_more")
        count = (len(deleted) if isinstance(deleted, list) else 0) + (more if isinstance(more, int) else 0)
        return f"Готово: удалено задач: {count}."
    error = data.get("error") if isinstance(data, dict) else None
    if (
        isinstance(error, str) and "не подтвердил" in error
    ):  # `planner.tools.DECLINED_TEXT`: отказ пользователя или истёкший срок
        return "Не удалил: удаление не подтверждено, задачи остались на месте."
    return "Ничего не удалил: инструмент вернул ошибку."


def _tail_after_user(messages: list[dict[str, Any]]) -> list[dict[str, Any]]:
    for index in range(len(messages) - 1, -1, -1):
        if messages[index].get("role") == "user":
            return messages[index + 1 :]
    return list(messages)


def _words(text: str) -> list[str]:
    parts = text.split(" ")
    return [parts[0], *(" " + word for word in parts[1:])]


def _plan_answer(titles: list[str], results: list[dict[str, Any]]) -> str:
    """Итоговый текст по результатам `add_task`: что добавлено, что с расписанием (по итогу последнего вызова)."""
    added: list[str] = []
    failed = 0
    schedule: Any = None
    for title, message in zip(titles, results, strict=False):
        try:
            data = json.loads(message.get("content") or "")
        except ValueError:
            data = None
        if isinstance(data, dict) and data.get("ok") is True:
            added.append(f"«{title}» ({data.get('id', '?')})")
            if isinstance(data.get("schedule"), dict):
                schedule = data["schedule"]
        else:
            failed += 1
    parts = [f"Готово: добавил {' и '.join(added)}." if added else "Ничего не добавил: инструмент вернул ошибку."]
    if failed and added:
        parts.append(f"Не удалось добавить задач: {failed}.")
    if isinstance(schedule, dict) and schedule.get("status") == "ok":
        planned, total = schedule.get("planned"), schedule.get("total")
        parts.append(f"Расписание перестроено: в нём {planned} из {total} задач.")
        unscheduled = schedule.get("unscheduled")
        if isinstance(unscheduled, list) and unscheduled:
            parts.append(f"Не поместились: {len(unscheduled)}.")
    elif isinstance(schedule, dict):
        parts.append("Расписание перестроить не удалось, прежнее остаётся.")
    return " ".join(parts)


# Чанки потока настоящего `openai` (классы импортируются при первом `/plan`, а не при загрузке модуля).


def _chunk_of(delta: Any = None, finish: str | None = None, usage: Any = None) -> Any:
    from openai.types.chat import ChatCompletionChunk
    from openai.types.chat.chat_completion_chunk import Choice

    choices = (
        [] if delta is None and finish is None else [Choice(index=0, delta=delta or _delta(), finish_reason=finish)]
    )
    return ChatCompletionChunk(
        id="fake", created=0, model="fake", object="chat.completion.chunk", choices=choices, usage=usage
    )


def _delta(**fields: Any) -> Any:
    from openai.types.chat.chat_completion_chunk import ChoiceDelta

    return ChoiceDelta(**fields)


def _text_chunk(text: str) -> Any:
    return _chunk_of(_delta(content=text))


def _finish_chunk(reason: str) -> Any:
    return _chunk_of(finish=reason)


def _usage_chunk() -> Any:
    from openai.types import CompletionUsage

    return _chunk_of(usage=CompletionUsage(prompt_tokens=10, completion_tokens=5, total_tokens=15))


def _calls_chunk(calls: list[tuple[str, str, str]]) -> Any:
    """Один чанк с несколькими вызовами: `(id вызова, имя, аргументы — строка JSON)`."""
    from openai.types.chat.chat_completion_chunk import (
        ChoiceDeltaToolCall,
        ChoiceDeltaToolCallFunction,
    )

    return _chunk_of(
        _delta(
            tool_calls=[
                ChoiceDeltaToolCall(
                    index=index,
                    id=call_id,
                    type="function",
                    function=ChoiceDeltaToolCallFunction(name=name, arguments=arguments),
                )
                for index, (call_id, name, arguments) in enumerate(calls)
            ]
        )
    )


def make_llm(settings: Settings) -> LlmClient:
    if settings.llm_mode == "fake":
        log.warning("LLM_MODE=fake: ответы имитируются, сервер ЛЛМ не используется")
        return FakeLLM()
    return RealLLM(settings)
