from __future__ import annotations

import asyncio
import functools
import time
from collections.abc import Awaitable, Callable, Iterable, Mapping
from dataclasses import dataclass
from datetime import datetime
from typing import Any, Final

from studyflow.solver.problem import SolverRunner

from ...chat.sanitize import Neutralizer
from ...core.config import Settings
from ...llm.errors import ToolError
from ...llm.schema import tool
from .. import digest
from ..draft import DraftError, PlannerDraft, TaskResult
from ..lang import LangError
from ..model import Task, require_utc
from ..values import ArgError, parse_ids
from .arguments import _argument_names, _clip, _frames, _safe_emit, clean_args
from .common import (
    _BUILD,
    _KEEP_KEYS,
    _LANG_PREFIX,
    _NAME_MAX,
    _READ,
    _REBUILDING,
    _REFUSAL_MAX,
    _RULE_PREFIX,
    _SHRINK_ORDER,
    APPLIED_PREFIX,
    BUILD_TOOL,
    CONFIRM_FAILED_TEXT,
    DECLINED_TEXT,
    DEFERRED_TEXT,
    DELETE_TOOLS,
    EDIT_TOOLS,
    INTERNAL_TEXT,
    LIMIT_CALLS_TEXT,
    LIMIT_OUTPUT_TEXT,
    NOTHING_TO_PLAN_TEXT,
    UNAVAILABLE_TEXT,
    ActivityCallback,
    CancelFlag,
    Confirmer,
    Rebuild,
    ToolStats,
    _Refusal,
    log,
)
from .rebuild import rebuild
from .registry import make_tools

# сессия хода


@dataclass(frozen=True, slots=True)
class _Slot:
    """Место запущенного инструмента в раунде: `synced` — учёт сошёлся; `defer` — позади есть ещё правка."""

    synced: bool
    defer: bool


class ToolSession:
    """Всё, что инструментам нужно от хода. Один экземпляр на ход; общего изменяемого состояния нет.

    Параметры: `draft` — рабочая копия; `settings`; `runner` — решатель (`SolverRunner`); `now` — «сейчас» хода
    (с поясом; один для всех вызовов и перестроений); `turn_id` — номер хода для версии расписания; `neutralize` —
    нейтрализатор служебных токенов (по умолчанию `Neutralizer(settings.extra_control_tags)`); `confirmer` —
    подтверждение удаления (без него удаление двух и более отказывается; спрашивает запущенный `delete_*`, один раз на
    карточку); `on_activity` — события активности;
    `cancel` — флаг отмены хода (тот же, что получает `LLM`): взведённый до начала перестроения, он его отменяет.
    """

    def __init__(
        self,
        draft: PlannerDraft,
        settings: Settings,
        runner: SolverRunner,
        *,
        now: datetime,
        turn_id: str | None = None,
        neutralize: Callable[[str], str] | None = None,
        confirmer: Confirmer | None = None,
        on_activity: ActivityCallback | None = None,
        cancel: CancelFlag | None = None,
    ) -> None:
        self.draft = draft
        self.settings = settings
        self.runner = runner
        self.now = require_utc("now", now)
        self.turn_id = turn_id
        self.neutralize: Callable[[str], str] = (
            neutralize if neutralize is not None else Neutralizer(settings.extra_control_tags)
        )
        self.confirmer = confirmer
        self.on_activity = on_activity
        self.cancel = cancel
        self.stats = ToolStats()
        self._round: list[str] = []  # имена допущенных стражем вызовов текущего раунда по порядку
        self._started = 0  # сколько из них уже запущено
        self._round_keys: set[tuple[str, int]] = set()  # (вид, номер) удалений, которые допустил страж в этом раунде
        self._approved: set[tuple[str, int]] = (
            set()
        )  # одобренные в этом ходе (показаны и подтверждены либо ниже порога): идут в счёт
        self._shown: set[tuple[str, int]] = set()  # показаны в карточке и подтверждены: повторно не спрашиваем
        self._refusal: str | None = None  # отказ пользователя (или недоступность вопроса): действует до конца хода
        self._lock = asyncio.Lock()  # перестроения одной сессии идут по одному
        self._tools: dict[str, Callable[..., Any]] | None = None
        self.chat: Any = None  # сюда `LLM` кладёт историю хода перед каждым обращением к стражу (если страж — сама сессия); модуль её не читает

    # то, что берёт автомат хода

    @property
    def tools(self) -> dict[str, Callable[..., Any]]:
        """Инструменты хода `{имя: корутина}` для `tool_registry` (создаются один раз)."""
        if self._tools is None:
            self._tools = make_tools(self)
        return self._tools

    def llm_options(self) -> dict[str, Any]:
        """Параметры `aprocess`, которые задаёт слой инструментов; остальные (`max_tokens`, `cancel`, …) — за автоматом хода."""
        return {
            "tool_registry": self.tools,
            "guard": self.guard,
            "approve": self.approve,
            "parallel_tools": False,  # правки зависят друг от друга, и учёт раунда рассчитан на порядок вызовов
            "max_tool_rounds": self.settings.tool_max_rounds,
            "tool_timeout": self.settings.tool_timeout,
            "max_tool_output": self.settings.tool_max_output,
        }

    @property
    def tz(self) -> str:
        """Пояс профиля копии (меняется `set_timezone` посреди хода)."""
        return self.draft.profile.timezone

    async def refresh(self) -> Rebuild | None:
        """Начало хода: если расписание устарело (смена даты, `stale_reason`, нет расписания при задачах) — перестроить.

        Неудача ход не отбрасывает: прежнее расписание остаётся, `stale_reason = "rebuild_failed"`. `CancelledError` — «Стоп».
        """
        if not (self.draft.outdated(self.now) or self.draft.rolled):
            return None
        return await self._rebuild()

    async def settle(self) -> Rebuild | None:
        """Конец хода: если копия не согласована (после последней правки перестроения не было) — страховочное перестроение.

        Согласована ли копия после него, видно по `draft.consistent`: при `Rebuild.applied == False` копия осталась грязной.
        """
        if self.draft.consistent:
            return None
        log.warning("ход закончился с несогласованной копией: страховочное перестроение")
        self.stats.insurance += 1
        return await self._rebuild()

    # хуки `LLM`

    def _limit_text(self) -> str | None:
        if self.stats.calls >= self.settings.tool_max_calls:
            return LIMIT_CALLS_TEXT
        return None

    async def guard(self, call: Mapping[str, Any]) -> bool | str:
        """Страж: лимит вызовов, учёт раунда и объединение удалений. Вызывается `LLM` для каждого допущенного `approve`
        вызова до запуска первого инструмента.

        Возвращает `True` либо строку отказа и ничего не бросает: текст исключения из стража `LLM` отдал бы модели.
        """
        try:
            return self._guard(call)
        except Exception as exc:  # noqa: BLE001 — такого быть не должно; вызов лучше отклонить, чем выдать модели текст исключения
            log.error("страж: сбой %s\n%s", type(exc).__name__, _frames(exc))
            self.stats.refused += 1
            return INTERNAL_TEXT

    async def __call__(self, call: Mapping[str, Any]) -> bool | str:
        """Сессию можно передать как `guard=session` (в бою удобнее `session.guard`: `LLM` тогда не ходит в поток)."""
        return await self.guard(call)

    def _guard(self, call: Mapping[str, Any]) -> bool | str:
        text = self._limit_text()
        if text is not None:
            self.stats.refused += 1
            return text
        name = str(call.get("name"))
        keys = self._delete_keys(
            name, call.get("arguments")
        )  # до любых изменений учёта: сбой здесь оставит его нетронутым
        if not self._round or self._started >= len(self._round):  # прежний раунд выполнен целиком: начался новый
            self._round, self._started, self._round_keys = [], 0, set()
            self.stats.rounds += 1
        self._round.append(name)
        self._round_keys |= keys  # только допущенное: отклонённый вызов объединения не пополняет
        self.stats.calls += 1
        return True

    async def approve(self, call: Mapping[str, Any]) -> bool | str:
        """Допуск удалений по лимитам хода и действующему отказу: `True` — вызов идёт к стражу, строка — отказ с этим текстом.

        Вопросов не задаёт; остальным инструментам всегда `True`.
        Возвращает только `True` или строку и ничего не бросает.
        """
        try:
            return self._approve(call)
        except Exception as exc:  # noqa: BLE001 — удалять без проверки нельзя, поэтому отказ, а не «пусть идёт»
            log.error("допуск удаления: сбой %s\n%s", type(exc).__name__, _frames(exc))
            self.stats.refused += 1
            return self._refuse(CONFIRM_FAILED_TEXT)

    def _approve(self, call: Mapping[str, Any]) -> bool | str:
        if call.get("name") not in DELETE_TOOLS:
            return True
        text = (
            self._limit_text() or self._refusal
        )  # тот же лимит, что у стража; отказ пользователя действует до конца хода
        if text is None:
            return True
        self.stats.refused += 1
        return text

    def _refuse(self, text: str) -> str:
        """Запомнить отказ до конца хода: остальные удаления отклонит `approve`, допущенные ранее — инструмент перед запуском.

        Текст — пользователя либо по умолчанию (пустой и из одних пробелов — по умолчанию); нейтрализован и не длиннее
        `_REFUSAL_MAX`. Счёт `refused` ведёт тот, кто отказывает вызову.
        """
        self._refusal = _clip(self.neutralize(text.strip() or DECLINED_TEXT), _REFUSAL_MAX)
        return self._refusal

    @staticmethod
    def _ids_argument(arguments: Any) -> Any:
        """`ids` из аргументов вызова так, как их увидит инструмент (после очистки строк); `None`, если их нет или они негодны."""
        if not isinstance(arguments, Mapping):
            return None
        try:
            return clean_args(arguments.get("ids"))
        except ArgError:
            return None

    def _delete_keys(self, name: str, arguments: Any) -> set[tuple[str, int]]:
        """Что удалит допускаемый вызов: `{(вид, номер)}`; пусто, если вызов не удаляет или его аргументы неверны."""
        if name not in DELETE_TOOLS:
            return set()
        targets = self._targets(name, self._ids_argument(arguments))
        return set() if targets is None else set(targets)

    def _targets(self, name: str, raw: Any) -> list[tuple[str, int]] | None:
        """Что удалит вызов: `(вид, номер)` существующих объектов; `None` — аргументы неверны (инструмент сам назовёт ошибку).

        Та же разборка и та же проверка существования, что у самих инструментов. Один неверный идентификатор — и весь
        вызов не удалит ничего, поэтому в объединение раунда он не входит.
        """
        prefix = DELETE_TOOLS[name]
        draft = self.draft
        try:
            nums = parse_ids(raw, prefix, "ids")
            if prefix == "T":
                return [(prefix, task.num) for task in draft.deletable_tasks(nums)]
            found = [draft.rule(num) if prefix == "R" else draft.event(num) for num in nums]
        except (ArgError, DraftError):
            return None
        return None if None in found else [(prefix, item.num) for item in found]  # type: ignore[union-attr]

    def _title_of(self, prefix: str, num: int) -> str | None:
        """Название существующего объекта (для карточки); `None` — его уже нет."""
        if prefix == "T":
            task = self.draft.tasks.get(num)
            return None if task is None else task.title
        if prefix == "R":
            rule = self.draft.rule(num)
            return None if rule is None else (rule.text or str(rule.spec.get("op", "")))
        event = self.draft.event(num)
        return None if event is None else event.title

    # учёт раунда

    def _enter(self, name: str) -> _Slot:
        """Инструмент запущен: найти его место среди допущенных вызовов раунда."""
        index = self._started
        self._started += 1
        self.stats.runs += 1
        if index < len(self._round) and self._round[index] == name:
            later = any(other in _REBUILDING_NAMES for other in self._round[index + 1 :])
            return _Slot(synced=True, defer=later)
        self.stats.insurance += 1
        log.warning(
            "учёт раунда разошёлся: инструмент %s запущен не по списку допущенных (допущено %d)", name, len(self._round)
        )
        return _Slot(synced=False, defer=False)

    def _emit(self, name: str, state: str, ok: bool | None) -> None:
        _safe_emit(self.on_activity, name, state, ok)

    async def _rebuild(self, *, max_chars: int = digest.SUMMARY_MAX_CHARS, announce: bool = True) -> Rebuild:
        async with self._lock:
            outcome = await rebuild(
                self.draft,
                self.runner,
                self.settings,
                now=self.now,
                turn_id=self.turn_id,
                neutralize=self.neutralize,
                on_activity=self.on_activity,
                announce=announce,
                cancel=self.cancel,
                max_chars=max_chars,
            )
        self.stats.rebuilds += 1
        if outcome.status != "ok":
            self.stats.rebuilds_failed += 1
        return outcome

    # обёртка инструмента

    def _register(
        self, kind: str, *, description: str | None = None
    ) -> Callable[[Callable[..., Awaitable[Any]]], Callable[..., Any]]:
        """Декоратор инструмента: общая обёртка и `@tool` с таймаутом.

        Таймаут: читающие — `tool_timeout`, правящие — `tool_build_timeout`, `delete_*` — `tool_build_timeout +
        confirm_timeout`: ожидание ответа пользователя идёт внутри вызова, а сам вызов может быть и последней правкой
        раунда с перестроением. Обёртка сохраняет сигнатуру, докстринг и аннотации (`functools.wraps`): по ним `LLM`
        строит схему и отбивает лишние аргументы, а `__llm_tool__` несёт собственный таймаут инструмента.
        """

        def decorate(fn: Callable[..., Awaitable[Any]]) -> Callable[..., Any]:
            name = fn.__name__
            if kind == _READ:
                timeout = self.settings.tool_timeout
            elif name in DELETE_TOOLS:
                timeout = self.settings.tool_build_timeout + self.settings.confirm_timeout
            else:
                timeout = self.settings.tool_build_timeout

            @functools.wraps(fn)
            async def wrapper(*args: Any, **kwargs: Any) -> str:
                return await self._invoke(name, kind, fn, kwargs)

            return tool(timeout=timeout, description=description)(wrapper)

        return decorate

    async def _invoke(self, name: str, kind: str, fn: Callable[..., Awaitable[Any]], kwargs: dict[str, Any]) -> str:
        started = time.monotonic()
        slot = self._enter(name)
        self._emit(name, "start", None)
        outcome = "cancelled"
        size = 0
        try:
            error: ToolError | None = None
            refusal = False
            text = ""
            try:
                self._precheck(name, kind)
                arguments = clean_args(kwargs)
                if name in DELETE_TOOLS:
                    await self._ensure_approved(name, arguments)
                core = await fn(**arguments)
                text = await self._success(kind, core, slot)
                outcome = "ok"
            except asyncio.CancelledError:
                raise
            except Exception as exc:  # noqa: BLE001
                internal = self._is_internal(exc)
                refusal = isinstance(exc, _Refusal)
                outcome = "refused" if refusal else "internal" if internal else "error"
                if internal:
                    self.stats.internal_errors += 1
                    log.error("инструмент %s: внутренняя ошибка %s\n%s", name, type(exc).__name__, _frames(exc))
                error = ToolError(await self._failure(name, kind, exc, slot, internal))
                text = str(error)
            size = len(text)
            self.stats.output_chars += size
            if error is not None:
                if refusal:
                    self.stats.refused += 1
                else:
                    self.stats.errors += 1
                raise error
            return text
        finally:
            self._emit(name, "end", outcome == "ok")
            log.info("инструмент %s: %s, %.2f с, ответ %d симв.", name, outcome, time.monotonic() - started, size)

    def _precheck(self, name: str, kind: str) -> None:
        if kind == _READ and self.stats.output_chars >= self.settings.tool_output_budget:
            raise ToolError(LIMIT_OUTPUT_TEXT)
        if name in DELETE_TOOLS and self._refusal is not None:
            raise _Refusal(
                self._refusal
            )  # отказ действует до конца хода: допущенные ранее вызовы раунда тоже не выполняются

    async def _ensure_approved(self, name: str, arguments: Mapping[str, Any]) -> None:
        """Вопрос пользователю об удалении: после проверки аргументов и до изменения копии.

        Вопрос задаёт первый запущенный вызов раунда, у которого есть ещё не показанные идентификаторы своего вида, и
        на объединение, которое он видит: допущенные стражем удаления раунда этого вида и его собственные. Ответ
        запоминается на весь ход, поэтому остальные вызовы раунда, чьи идентификаторы показаны, молча проходят. Без стража
        и `approve` (проводка забыта) вызов видит только себя и задаёт тот же вопрос: вторая линия защиты.
        Неверные аргументы вопроса не порождают: инструмент назовёт ошибку сам. Отказ — `_Refusal`.
        """
        targets = self._targets(name, arguments.get("ids"))
        if targets is None:
            return
        own = set(targets)
        if own <= self._shown:
            return  # всё это пользователь уже видел и подтвердил
        live = {key: title for key in self._round_keys | own if (title := self._title_of(*key)) is not None}
        threshold = self.settings.confirm_delete_min
        if threshold <= 0 or len(live.keys() | self._approved) < threshold:
            self._approved |= own  # ниже порога: удаляется без вопроса, но в счёт хода входит
            return
        if self.confirmer is None:
            raise _Refusal(self._refuse(UNAVAILABLE_TEXT))
        prefix = DELETE_TOOLS[name]
        card = sorted(
            key for key in live if key[0] == prefix and key not in self._shown
        )  # один вид: порядок — по номеру
        items = [(f"{kind}{num}", live[kind, num]) for kind, num in card]
        self.stats.confirms += 1
        log.info("подтверждение удаления: вопрос %s, объектов %d", name, len(items))
        try:
            answer = await self.confirmer.ask(name, items)
        except Exception as exc:  # noqa: BLE001 — «Стоп» (`CancelledError`) сюда не попадает: удалять без подтверждения нельзя, поэтому отказ
            log.error("подтверждение удаления: сбой %s\n%s", type(exc).__name__, _frames(exc))
            raise _Refusal(self._refuse(CONFIRM_FAILED_TEXT)) from None
        if answer is not True:
            log.info("подтверждение удаления: отказ")
            raise _Refusal(self._refuse(answer if isinstance(answer, str) else DECLINED_TEXT))
        log.info("подтверждение удаления: принято")
        self._shown.update(card)
        self._approved.update(card)

    @staticmethod
    def _is_internal(exc: BaseException) -> bool:
        return not isinstance(exc, ArgError | DraftError | LangError | ToolError)

    async def _success(self, kind: str, core: dict[str, Any], slot: _Slot) -> str:
        if kind in _REBUILDING:
            await self._attach_schedule(core, kind, slot)
        return self._finish(core)

    async def _attach_schedule(self, core: dict[str, Any], kind: str, slot: _Slot) -> None:
        """Поле `schedule` результата правки: пометка «будет перестроено» либо итог перестроения (последняя правка раунда)."""
        if kind == _BUILD:
            if not any(task.status == "active" for task in self.draft.tasks.values()) and self.draft.schedule is None:
                core["schedule"] = NOTHING_TO_PLAN_TEXT
                return
        elif not self.draft.dirty:
            return  # правка расписания не меняет (например, название) и перестраивать нечего
        if slot.defer:
            core["schedule"] = DEFERRED_TEXT
            return
        placeholder = self.neutralize(digest.dump({**core, "schedule": 0}))
        room = self.settings.tool_max_output - len(placeholder) + 1
        rebuilt = await self._rebuild(max_chars=max(min(room, digest.SUMMARY_MAX_CHARS), 120), announce=kind != _BUILD)
        core["schedule"] = rebuilt.summary

    async def _failure(self, name: str, kind: str, exc: Exception, slot: _Slot, internal: bool) -> str:
        """Текст `ToolError`; если упала последняя правка раунда, а раньше были применённые, — с итогом перестроения."""
        limit = self.settings.tool_max_output
        if internal:
            text = INTERNAL_TEXT
        elif isinstance(exc, LangError):
            head, path = _LANG_PREFIX.get(name, _RULE_PREFIX)
            text = f"{head}\n{exc.text(path)}"
        else:
            text = str(exc)
        text = _clip(self.neutralize(text), limit // 2)  # нейтрализация добавляет символы: режем уже после неё
        if kind in _REBUILDING and not slot.defer and self.draft.dirty:
            room = limit - len(text) - len(APPLIED_PREFIX) - 12
            rebuilt = await self._rebuild(
                max_chars=max(min(room, digest.SUMMARY_MAX_CHARS), 120), announce=kind != _BUILD
            )
            text += f"\n{APPLIED_PREFIX}{digest.dump(rebuilt.summary)}"
        return text

    def _finish(self, core: dict[str, Any]) -> str:
        """Результат — строка JSON, нейтрализованная целиком и не длиннее `tool_max_output`.

        Построители (`digest`) и сам модуль держат размер заранее; сжатие необязательных полей — страховка.
        """
        limit = self.settings.tool_max_output
        text = self.neutralize(digest.dump(core))
        if len(text) <= limit:
            return text
        log.warning("результат инструмента длиннее предела (%d > %d): необязательные поля отброшены", len(text), limit)
        trimmed = dict(core)
        for key in _SHRINK_ORDER:
            if trimmed.pop(key, None) is not None:
                text = self.neutralize(digest.dump(trimmed))
                if len(text) <= limit:
                    return text
        schedule = trimmed.get("schedule")
        if isinstance(schedule, dict):
            trimmed["schedule"] = {"status": schedule.get("status", "ok")}
        elif schedule is not None:
            trimmed["schedule"] = "см. get_schedule"
        for key in list(trimmed):  # крайняя мера: оставить только то, без чего ответ теряет смысл
            if len(self.neutralize(digest.dump(trimmed))) <= limit:
                break
            if key not in _KEEP_KEYS:
                trimmed.pop(key)
        text = self.neutralize(digest.dump(trimmed))
        return text if len(text) <= limit else self.neutralize(digest.dump({"ok": True}))

    # общие куски результатов

    def _task_row(self, task: Task) -> dict[str, Any]:
        """Задача как её хранит копия: короткие ключи `digest.task_rows`, без столбца «plan» (расписание ещё не перестроено)."""
        page = digest.task_rows(
            [task],
            profile=self.draft.profile,
            schedule=None,
            all_tasks=self.draft.tasks,
            max_chars=10**6,
            neutralize=self.neutralize,
        )
        row = dict(page["tasks"][0])
        row.pop("plan", None)
        return row

    def _task_core(self, result: TaskResult) -> dict[str, Any]:
        core: dict[str, Any] = {"ok": True, "id": f"T{result.num}"}
        if not result.changed:
            core["changed"] = False
        elif not result.created and result.fields:
            core["fields"] = _argument_names(result.fields)
        core["task"] = self._task_row(result.task)
        if result.completed:
            core["completed"] = True
        if result.reopened:
            core["reopened"] = True
        if result.notes:
            core["notes"] = list(result.notes)
        return core

    def _grading_names(self, keys: Iterable[str]) -> list[str]:
        grading = self.draft.profile.grading
        return [
            digest.one_line((grading[key]["course"] if key in grading else key) or "(без предмета)", _NAME_MAX)
            for key in keys
        ]


_REBUILDING_NAMES: Final = frozenset((*EDIT_TOOLS, BUILD_TOOL))
