from __future__ import annotations

import json
import logging
from collections.abc import Iterable, Iterator, Mapping, Sequence
from dataclasses import dataclass, field
from typing import Any, Final

from ..storage.models import StoredMessage, content_text
from .sanitize import clean_deep, clean_text

log = logging.getLogger(__name__)

# Читающие инструменты: их результат устаревает сразу после хода, поэтому в трассе он не нужен целиком.
READ_TOOLS: Final = frozenset({"list_tasks", "get_schedule"})
READ_RESULT_MAX_BYTES: Final = 400  # результат читающего инструмента длиннее (байт UTF-8) заменяется пометкой

# Трасса целиком: сумма байт UTF-8 всех её строк. Один ход с такой трассой помещается в окно истории
# (160 000 байт) вместе с сообщением пользователя; обычная трасса — единицы килобайт.
TRACE_MAX_BYTES: Final = 64_000

OMITTED_NOTE: Final = (
    "вывод опущен: актуальное состояние — в справке; при необходимости вызови инструмент снова"
)
SHRUNK_NOTE: Final = (
    "вывод сокращён при сохранении: актуальное состояние — в справке; при необходимости вызови инструмент снова"
)

_ENCODING_ERRORS: Final = "replace"  # размер считается и для строки с одиночным суррогатом: она не бросает


# итог хода


@dataclass(slots=True)
class Outcome:
    save: bool  # True — записать ход в БД
    status: str  # done | length | cancelled | error — как попадёт в `turn_end`
    text: str = ""  # итоговый текст ответа (только при save)
    error_code: str | None = None
    usage: dict[str, Any] | None = None
    messages: list[StoredMessage] = field(default_factory=list)  # заполняется после записи
    trace: list[dict[str, Any]] | None = None  # трасса для `TurnRecord.trace` (только при save; None — инструментов не было)


def discard(status: str = "error", error_code: str | None = "internal") -> Outcome:
    return Outcome(save=False, status=status, error_code=error_code if status == "error" else None)


# Тип исключения из `chunk["error"]["type"]` → публичный код. Текст ошибки клиенту не уходит.
_UNAVAILABLE = {
    "APIConnectionError",
    "APITimeoutError",
    "InternalServerError",
    "RateLimitError",
    "AuthenticationError",
    "PermissionDeniedError",
    "NotFoundError",
    "ConnectError",
    "ReadTimeout",
    "ConnectTimeout",
}
_REJECTED = {"BadRequestError", "UnprocessableEntityError", "ConflictError", "ContentFilterFinishReasonError"}


def map_error(error: Any) -> str:
    kind = error.get("type") if isinstance(error, dict) else None
    if kind in _UNAVAILABLE:
        return "llm_unavailable"
    if kind in _REJECTED:
        return "llm_rejected"
    return "internal"


def _used_tools(messages: Iterable[Any]) -> bool:
    return any(isinstance(m, Mapping) and (m.get("role") == "tool" or m.get("tool_calls")) for m in messages)


def _ends_without_answer(messages: Sequence[Any]) -> bool:
    """Ход с инструментами кончился пустой репликой: итога для пользователя нет.

    Последний вызов модели после результатов инструментов вернул пустой текст (остались одни размышления
    или она сразу закончила). Видимый текст при этом может быть непустым — «Добавляю…» до вызова, — но
    пользователь не узнает исход (что не поместилось, что нарушено), а системный промпт требует сказать
    это именно в итоговом ответе: такой ход отбрасывается как «пустой ответ». Смотрится только последнее
    сообщение: если оно `tool` (вызов не выполнен из-за лимита раундов) или его нет, решает видимый текст.
    """
    last = messages[-1] if messages else None
    return (
        isinstance(last, Mapping)
        and last.get("role") == "assistant"
        and not last.get("tool_calls")
        and not clean_text(_text(last.get("content"))).strip()
    )


def classify(
    final: dict[str, Any] | None,
    visible_text: str,
    cancel_reason: str | None,
    *,
    settled: bool = True,
    tools_enabled: bool = True,
) -> Outcome:
    """Определить исход хода по финальному чанку, видимому тексту и причине отмены.

    Несогласованные правки нельзя сохранить без расписания. Ошибка модели имеет
    приоритет над отменой. Текст до вызова инструментов не заменяет финальный ответ."""
    if final is None:
        log.warning("поток завершился без финального чанка")
        return discard("error", "internal")

    reason = final.get("done_reason")
    usage = final.get("usage") if isinstance(final.get("usage"), dict) else None
    if reason == "error":
        error = final.get("error")
        log.warning("ЛЛМ завершила ход ошибкой: %s", (error or {}).get("type") if isinstance(error, dict) else error)
        return discard("error", map_error(error))

    produced = final.get("messages") or []
    if not tools_enabled and _used_tools(produced):
        log.warning("ход содержит вызов инструмента (done_reason=%s); инструменты не подключены", reason)
        return discard("error", "internal")
    allowed = ("stop", "length", "tool_rounds_exceeded", "cancelled") if tools_enabled else ("stop", "length", "cancelled")
    if reason not in allowed:
        log.warning("неизвестная причина завершения: %r", reason)
        return discard("error", "internal")

    text = clean_text(visible_text).strip()
    if not settled:
        return _discard_unsettled(reason, text, cancel_reason)
    if reason == "cancelled":
        if text:
            return Outcome(save=True, status="cancelled", text=text, usage=usage, trace=_trace_of(produced))
        if cancel_reason == "timeout":
            return discard("error", "timeout")
        if cancel_reason == "shutdown":
            return discard("error", "interrupted")
        return discard("cancelled")  # пользователь нажал «Стоп» до первого текста

    if not text or (tools_enabled and _used_tools(produced) and _ends_without_answer(produced)):
        return discard("error", "empty_answer")
    return Outcome(
        save=True, status="length" if reason == "length" else "done", text=text, usage=usage, trace=_trace_of(produced)
    )


def _discard_unsettled(reason: Any, text: str, cancel_reason: str | None) -> Outcome:
    """Рабочая копия не согласована: ход отбрасывается целиком."""
    if cancel_reason == "shutdown":
        return discard("error", "interrupted")
    if cancel_reason == "timeout" and not text:
        return discard("error", "timeout")
    if cancel_reason is None and reason != "cancelled":
        log.warning("рабочая копия не согласована в конце хода без отмены (done_reason=%s)", reason)
        return discard("error", "internal")
    return discard("cancelled")


def _trace_of(messages: Any) -> list[dict[str, Any]] | None:
    return prepare_trace(messages) if isinstance(messages, Sequence) else None


# видимый текст из частей


def part_gap(text: str) -> str:
    """Какие переводы строк дописать к `text`, чтобы следующая часть ответа началась после пустой строки.

    Нужна автомату хода при потоковой сборке: перед **первым непустым куском части**, идущей после раунда
    инструментов, к уже накопленному тексту добавляется `part_gap(text)`, а у самого куска отбрасываются
    начальные пробелы и переводы строк. Если текст уже кончается пустой строкой, дописывать нечего, одним
    переводом — дописывается один (поправка tools-turn/A14: склейка `"\\n\\n"` дала бы три). Пустой текст
    разделителя не требует.
    """
    if not text.strip():
        return ""
    newlines = text[len(text.rstrip()) :].count("\n")
    return "\n" * max(0, 2 - newlines)


# трасса: размер и проверка формата


def _text(value: Any) -> str:
    """Строка из значения поля сообщения (в сообщениях `LLM` это `str`; `None` — пусто)."""
    if value is None:
        return ""
    if isinstance(value, str):
        return value
    if isinstance(value, list):
        return content_text(value)
    return str(value)


def _size(text: str) -> int:
    return len(text.encode("utf-8", _ENCODING_ERRORS))


def message_strings(message: Mapping[str, Any]) -> Iterator[str]:
    """Все строки сообщения трассы, которые попадут в запрос: текст, идентификаторы, имена, аргументы."""
    for key in ("content", "tool_call_id"):
        value = message.get(key)
        if isinstance(value, str):
            yield value
    calls = message.get("tool_calls")
    if isinstance(calls, Sequence) and not isinstance(calls, str | bytes):
        for call in calls:
            if not isinstance(call, Mapping):
                continue
            function = call.get("function")
            values = [call.get("id")]
            if isinstance(function, Mapping):
                values += [function.get("name"), function.get("arguments")]
            for value in values:
                if isinstance(value, str):
                    yield value


def message_bytes(message: Mapping[str, Any]) -> int:
    """Размер сообщения трассы: байты UTF-8 всех его строк (цена для окна — `prompt.py`, плюс накладные расходы)."""
    return sum(_size(s) for s in message_strings(message))


def trace_bytes(trace: Iterable[Mapping[str, Any]]) -> int:
    return sum(message_bytes(m) for m in trace if isinstance(m, Mapping))


def _is_text(value: Any) -> bool:
    """Строка, которую можно закодировать в UTF-8 (одиночный суррогат — нельзя)."""
    if not isinstance(value, str):
        return False
    if value.isascii():
        return True
    try:
        value.encode("utf-8")
    except UnicodeEncodeError:
        return False
    return True


def _is_json_object(text: str) -> bool:
    try:
        return isinstance(json.loads(text), dict)
    except (ValueError, RecursionError):
        return False


def check_trace(trace: Any, *, max_bytes: int = TRACE_MAX_BYTES) -> str | None:
    """Проверить формат трассы: `None` — годна, иначе короткая причина (без значений из данных).

    Годная трасса — непустой список сообщений ролей `assistant` и `tool`. После `assistant` с `tool_calls`
    сразу идут результаты ровно этих вызовов, по одному на каждый (в любом порядке); идентификаторы вызова
    одного раунда различны (в разных раундах могут совпадать: сервер вправе нумеровать вызовы заново).
    `assistant` без вызовов — итоговый ответ, после него сообщений нет. Аргументы вызова — строка с
    JSON-объектом. Все строки кодируются в UTF-8. Вызов хотя бы один, размер не больше `max_bytes`.
    Остальное — «чужая версия формата» или повреждение: читатель заменяет такую трассу текстом ответа.
    """
    if isinstance(trace, str | bytes | Mapping) or not isinstance(trace, Sequence) or len(trace) == 0:
        return "трасса — не непустой список сообщений"
    pending: set[str] = set()  # вызовы последнего раунда, у которых ещё нет результата
    calls_total = 0
    finished = False  # был итоговый ответ без вызовов
    total = 0
    for message in trace:
        if finished:
            return "после итогового ответа есть ещё сообщения"
        if not isinstance(message, Mapping):
            return "сообщение трассы — не объект"
        role = message.get("role")
        if role == "assistant":
            if pending:
                return "у вызова нет результата"
            content = message.get("content")
            if content is not None and not _is_text(content):
                return "текст ответа — не строка или не кодируется в UTF-8"
            calls = message.get("tool_calls")
            if calls is None or (isinstance(calls, Sequence) and not isinstance(calls, str | bytes) and len(calls) == 0):
                finished = True
            else:
                reason = _check_calls(calls)
                if isinstance(reason, str):
                    return reason
                pending = reason
                calls_total += len(pending)
        elif role == "tool":
            call_id = message.get("tool_call_id")
            if not pending:
                return "результат без вызова"
            if not _is_text(call_id) or call_id not in pending:
                return "результат чужого или уже полученного вызова"
            if not _is_text(message.get("content")):
                return "результат вызова — не строка или не кодируется в UTF-8"
            pending.discard(call_id)
        else:
            return "сообщение неизвестной роли"
        total += message_bytes(message)
        if total > max_bytes:
            return "трасса слишком велика"
    if pending:
        return "у вызова нет результата"
    if calls_total == 0:
        return "в трассе нет вызовов инструментов"
    return None


def _check_calls(calls: Any) -> set[str] | str:
    """Идентификаторы вызовов раунда либо причина, по которой список вызовов негоден."""
    if isinstance(calls, str | bytes | Mapping) or not isinstance(calls, Sequence):
        return "tool_calls — не список"
    ids: set[str] = set()
    for call in calls:
        if not isinstance(call, Mapping):
            return "вызов — не объект"
        call_id, function = call.get("id"), call.get("function")
        if not _is_text(call_id) or not call_id:
            return "идентификатор вызова — не непустая строка"
        if call_id in ids:
            return "идентификатор вызова повторяется в раунде"
        if not isinstance(function, Mapping):
            return "у вызова нет описания function"
        name, arguments = function.get("name"), function.get("arguments")
        if not _is_text(name) or not name:
            return "имя инструмента — не непустая строка"
        if not _is_text(arguments) or not _is_json_object(arguments):
            return "аргументы вызова — не строка с JSON-объектом"
        ids.add(call_id)
    return ids


# трасса: подготовка к сохранению


def _clean_arguments(arguments: Any) -> str:
    """Аргументы вызова → компактная строка JSON-объекта без NUL и одиночных суррогатов.

    Порядок важен: сначала `clean_text` по сырому тексту (настоящий NUL внутри строкового литерала делает
    JSON негодным — после очистки он разбирается), потом разбор, потом очистка всех строк дерева (escape-
    последовательности `\\u0000` и `\\ud800` только при разборе становятся настоящими символами), потом
    запись без пробелов и без `\\uXXXX` для кириллицы. Негодное (не JSON, не объект, `NaN`, вложенность
    глубже предела) — `"{}"`, как у самого `LLM` в таких случаях.
    """
    try:
        value = json.loads(clean_text(arguments)) if isinstance(arguments, str) else arguments
        if not isinstance(value, Mapping):
            return "{}"
        return json.dumps(clean_deep(value), ensure_ascii=False, separators=(",", ":"), allow_nan=False)
    except (ValueError, TypeError, RecursionError):
        return "{}"


def _prepare_calls(calls: Any) -> list[dict[str, Any]]:
    if isinstance(calls, str | bytes | Mapping) or not isinstance(calls, Sequence):
        return []
    out: list[dict[str, Any]] = []
    for call in calls:
        if not isinstance(call, Mapping):
            continue
        function = call.get("function")
        function = function if isinstance(function, Mapping) else {}
        out.append(
            {
                "id": clean_text(_text(call.get("id"))),
                "type": "function",
                "function": {
                    "name": clean_text(_text(function.get("name"))),
                    "arguments": _clean_arguments(function.get("arguments")),
                },
            }
        )
    return out


def _shrink(trace: list[dict[str, Any]], max_bytes: int) -> list[dict[str, Any]] | None:
    """Уложить трассу в `max_bytes`: самые длинные результаты заменяются пометкой целиком, а не обрезаются.

    Результат — JSON-текст, обрезанный на середине, был бы негоден и для человека, и для модели. Заменяется
    результат с наибольшим размером (при равенстве — более ранний), пока трасса не уложится. Если и со всеми
    пометками не умещается (огромные аргументы или текст самой модели) — `None`: ход сохранится без трассы.
    """
    total = trace_bytes(trace)
    note = _size(SHRUNK_NOTE)
    candidates = sorted(
        (i for i, m in enumerate(trace) if m["role"] == "tool" and _size(m["content"]) > note),
        key=lambda i: (-_size(trace[i]["content"]), i),
    )
    out = [dict(m) for m in trace]
    for i in candidates:
        if total <= max_bytes:
            break
        total -= _size(out[i]["content"]) - note
        out[i]["content"] = SHRUNK_NOTE
    return out if total <= max_bytes else None


def prepare_trace(messages: Any, *, max_bytes: int = TRACE_MAX_BYTES) -> list[dict[str, Any]] | None:
    """Собрать из сообщений assistant и tool очищенную трассу без рассуждений модели.
    Имя инструмента ищем по ID вызова в том же раунде. Длинные результаты чтения
    заменяем заглушкой. Если трасса некорректна или превышает лимит, сохраняем
    только обычный текст ответа."""
    if isinstance(messages, str | bytes | Mapping) or not isinstance(messages, Sequence) or not messages:
        return None
    if not _used_tools(messages):
        return None
    prepared: list[dict[str, Any]] = []
    round_names: dict[str, str] = {}  # вызовы последнего `assistant` с вызовами: идентификатор → имя инструмента
    for message in messages:
        if not isinstance(message, Mapping):
            continue
        role = message.get("role")
        if role == "assistant":
            content = clean_text(_text(message.get("content")))
            calls = _prepare_calls(message.get("tool_calls"))
            if not calls and not content.strip():
                continue
            item: dict[str, Any] = {"role": "assistant", "content": content}
            if calls:
                item["tool_calls"] = calls
                round_names = {call["id"]: call["function"]["name"] for call in calls}
            prepared.append(item)
        elif role == "tool":
            call_id = clean_text(_text(message.get("tool_call_id")))
            content = clean_text(_text(message.get("content")))
            if round_names.get(call_id) in READ_TOOLS and _size(content) > READ_RESULT_MAX_BYTES:
                content = OMITTED_NOTE
            prepared.append({"role": "tool", "tool_call_id": call_id, "content": content})
    if trace_bytes(prepared) > max_bytes:
        shrunk = _shrink(prepared, max_bytes)
        if shrunk is None:
            log.warning("трасса хода не сохранена: не умещается в %d байт", max_bytes)
            return None
        prepared = shrunk
    problem = check_trace(prepared, max_bytes=max_bytes)
    if problem is not None:
        log.warning("трасса хода не сохранена: %s", problem)
        return None
    return prepared
