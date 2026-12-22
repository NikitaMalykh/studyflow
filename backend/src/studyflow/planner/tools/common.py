from __future__ import annotations

import asyncio
import logging
import threading
from collections.abc import Callable, Sequence
from dataclasses import dataclass
from typing import Any, Final, Literal, Protocol, runtime_checkable

from studyflow.solver.problem import Solution

from ...llm.errors import ToolError
from ..draft import ApplyResult

log = logging.getLogger(__name__)

# типы аннотаций: только уровень модуля (иначе `LLM` теряет типы всей схемы)

Priority = Literal["low", "normal", "high", "must"]
LateMode = Literal["never", "allowed"]
StatusFilter = Literal["active", "done", "deleted", "all"]

ActivityCallback = Callable[[str, str, "bool | None"], None]
CancelFlag = asyncio.Event | threading.Event

# состав инструментов

EDIT_TOOLS: Final = (
    "add_task", "update_task", "complete_task", "log_progress", "delete_tasks", "restore_tasks",
    "add_rule", "update_rule", "delete_rules", "add_event", "set_event_priority", "skip_events", "delete_events", "set_timezone", "set_grading",
)  # fmt: skip
READ_TOOLS: Final = ("list_tasks", "get_schedule")
BUILD_TOOL: Final = "build_schedule"
TOOL_NAMES: Final = (
    "add_task", "update_task", "complete_task", "log_progress", "delete_tasks", "restore_tasks", "list_tasks",
    "add_rule", "update_rule", "delete_rules", "add_event", "set_event_priority", "skip_events", "delete_events", "set_timezone", "set_grading",
    "get_schedule", "build_schedule",
)  # fmt: skip
DELETE_TOOLS: Final = {
    "delete_tasks": "T",
    "delete_rules": "R",
    "delete_events": "E",
}  # инструмент → вид идентификатора

_EDIT: Final = "edit"
_READ: Final = "read"
_BUILD: Final = "build"
_REBUILDING: Final = (_EDIT, _BUILD)  # виды вызовов, после которых нужно перестроение

# тексты для модели

DEFERRED_TEXT: Final = "будет перестроено после остальных правок этого шага"
NOTHING_TO_PLAN_TEXT: Final = "активных задач нет: строить расписание не из чего"
INTERNAL_TEXT: Final = "Внутренняя ошибка инструмента"
LIMIT_CALLS_TEXT: Final = "лимит вызовов за ход исчерпан; ответь по уже полученному"
LIMIT_OUTPUT_TEXT: Final = "лимит размера результатов за ход исчерпан; ответь по уже полученному"
# Проба G3 (живая модель, 3 из 3): «не подтвердил» она читала как «ещё не подтвердил» и в ответе просила подтвердить
# заново — сразу после того, как пользователь нажал «Отмена». Поэтому текст прямо говорит об отказе и о том, что делать.
# Слова «не подтвердил» нужны и `FakeLLM` (`llm_client.py`): по ним он узнаёт отказ.
DECLINED_TEXT: Final = (
    "Пользователь не подтвердил удаление: отказался или не ответил. Ничего не удалено. "
    "Скажи, что удаление отменено, не предлагай подтвердить его снова и не повторяй вызов."
)
UNAVAILABLE_TEXT: Final = (
    "Подтверждение недоступно: удаление двух и более объектов за один ход без подтверждения пользователя "
    "не выполняется; ничего не удалено."
)
CONFIRM_FAILED_TEXT: Final = "Не удалось получить подтверждение пользователя: ничего не удалено."
APPLIED_PREFIX: Final = "остальные правки применены; расписание: "

_ARG_MAX_DEPTH: Final = 32  # глубина аргумента: деревья правил — 6, запас на обёртки
_ARG_MAX_NODES: Final = 20_000  # узлов в аргументах одного вызова
_QUERY_MAX: Final = 200  # длина строки поиска
_LISTED: Final = 12  # сколько названий удалённого и восстановленного показывает результат (остальное — счётчиком)
_NAME_MAX: Final = 40  # длина названия в таких перечнях
_WARNINGS_MAX: Final = 5
_REFUSAL_MAX: Final = 500  # текст отказа пользователя модели не длиннее
_STALE_FIELD: Final = ',"stale":true'  # дописывается к странице `list_tasks`, пока копия грязная
_LANG_PREFIX: Final = {"set_grading": ("Формула не принята:", "formula")}  # остальные деревья — правила
_RULE_PREFIX: Final = ("Правило не принято:", "rule")
_SHRINK_ORDER: Final = (
    "task",
    "warnings",
    "notes",
    "rules",
    "grading",
    "released",
    "event",
    "text",
    "hours",
)  # чем пожертвовать первым
_KEEP_KEYS: Final = ("ok", "id", "schedule")  # без них ответ теряет смысл
_FIELD_ARGUMENT: Final = {  # поле задачи → аргумент инструмента, которым его меняют
    "duration_min": "hours",
    "depends_on": "after",
    "late_allowed": "late",
    "min_session_min": "min_session_hours",
    "max_session_min": "max_session_hours",
    "completed_at": "status",
}

# то, что видит автомат хода


class _Refusal(ToolError):
    """Отказ удалять (пользователь не подтвердил, вопрос недоступен или упал): модель получает его как ошибку инструмента,
    а `ToolStats` считает его отказом (`refused`), а не ошибкой (`errors`)."""


@runtime_checkable
class Confirmer(Protocol):
    """Спрашивает у пользователя, можно ли удалять (этап F). Изменения собираются в commit() после завершения хода."""

    async def ask(self, kind: str, items: Sequence[tuple[str, str]]) -> bool | str:
        """Задать вопрос и дождаться ответа. Его вызывает запущенный `delete_*` — внутри вызова инструмента, после
        проверки аргументов и до изменения копии, — ровно один раз на карточку.

        `kind` — `delete_tasks`, `delete_rules` или `delete_events`; `items` — непустой список пар (`"T1"`, название) всех
        ещё не показанных существующих объектов этого вида из удалений раунда, по номеру (у правила — текст, который
        строит сервер). Возвращает `True` (подтверждено), строку (отказ с этим текстом для модели) или
        `False` (отказ с текстом по умолчанию); всё прочее считается отказом. Исключение — отказ с `CONFIRM_FAILED_TEXT`
        (его текст в журнал не пишется). `CancelledError` («Стоп», таймаут инструмента) пробрасывается дальше и отказа
        не создаёт.
        """
        ...


@dataclass(slots=True)
class ToolStats:
    """Счётчики хода для журнала (ни названий, ни текстов): изменяемы, живут в сессии."""

    rounds: int = 0  # раунды, в которых хотя бы один вызов допущен стражем
    calls: int = 0  # вызовов допущено стражем (лимит `tool_max_calls`)
    runs: int = 0  # инструментов запущено
    errors: int = 0  # ответов `ToolError`, кроме отказов (в том числе внутренних ошибок)
    internal_errors: int = 0  # неожиданных исключений внутри инструментов
    refused: int = 0  # вызовов, отклонённых стражем, `approve` или отказом пользователя (лимиты, «нет» на карточку)
    confirms: int = 0  # вопросов пользователю: одна карточка — один вопрос
    output_chars: int = 0  # символов результатов и ошибок, отданных модели
    rebuilds: int = 0  # перестроений расписания (в том числе неудачных)
    rebuilds_failed: int = 0
    insurance: int = 0  # раз, когда учёт раунда разошёлся с действительностью (страховочное перестроение)


@dataclass(frozen=True, slots=True)
class Rebuild:
    """Итог `rebuild`: что решатель вернул, принято ли это копией, что сказать модели.

    * `status` — `ok` (новая версия расписания в копии), `failed` (прежнее расписание осталось,
      `stale_reason = "rebuild_failed"`), `cancelled` (копия не менялась и осталась грязной);
    * `applied` — копия приняла результат (`apply_solution` дошла до конца). `False` бывает при `failed` и `cancelled`
      без решения: условие собрать не удалось (ошибка кода) либо ход уже остановлен — тогда копия остаётся грязной;
      автомат хода не должен считать её согласованной (проверять `draft.consistent`);
    * `summary` — итог для модели (`digest.rebuild_summary`), готов к `digest.dump`;
    * `solution` — что вернул решатель (при сбое — `Solution(failed, …)`); `seconds` — сколько заняло.
    """

    status: Literal["ok", "failed", "cancelled"]
    applied: bool
    summary: dict[str, Any]
    solution: Solution
    seconds: float
    result: ApplyResult | None = None
