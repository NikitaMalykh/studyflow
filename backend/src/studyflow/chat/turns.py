from __future__ import annotations

import asyncio
import contextlib
import functools
import logging
import time
import traceback
import uuid
from collections.abc import Awaitable, Callable
from dataclasses import dataclass
from datetime import UTC, datetime
from typing import TYPE_CHECKING, Any

from ..api import public
from ..core.config import Settings
from .confirm import CANCELLED, PendingConfirm, TurnConfirmer
from ..api.events import Subscriber, sse
from ..llm.client import LlmClient
from ..storage.models import AttachmentData, NewImage, Page, TurnRecord, user_content
from .outcome import Outcome, classify, discard, part_gap
from ..planner.draft import PlannerDraft
from ..planner.model import PlanInfo
from ..planner.tools import Confirmer, ToolSession, rebuild
from .prompt import BuiltRequest, CONTINUATION_PROMPT, build_request
from .sanitize import Neutralizer, clean_text
from ..storage.store import PlannerCommitError, PlannerConflict, Store, describe_error

if TYPE_CHECKING:  # pragma: no cover
    from studyflow.solver.problem import SolverRunner

log = logging.getLogger(__name__)

# Причины завершения, при которых ход вообще может быть сохранён (те же, что принимает `classify` с инструментами):
# при остальных ход будет отброшен, и страховочное перестроение копии незачем.
_SAVABLE_REASONS = frozenset({"stop", "length", "tool_rounds_exceeded", "cancelled"})


def _log_failure(emit: Callable[..., None], what: str, exc: BaseException) -> None:
    """В журнал — тип исключения, `sqlstate` и кадры стека, без текста исключения.

    Текст исключения несёт данные пользователя: asyncpg кладёт в него строку, нарушившую ограничение
    (`DETAIL: Failing row contains (…)`), а `KeyError` — значение ключа (поправка security-resources/A9).
    Поэтому в `turns.py` нет ни `exc_info=True`, ни `log.exception`.
    """
    emit("%s: %s\n%s", what, describe_error(exc), "".join(traceback.format_tb(exc.__traceback__)))


class TurnInProgress(Exception):
    """У пользователя уже есть активный ход."""


class Busy(Exception):
    """Очередь на инференс заполнена."""


class Unavailable(Exception):
    """Сервис останавливается."""


@dataclass(slots=True)
class Replay:
    """Повтор запроса, который уже принят: ответ — TurnInfo того хода."""

    info: dict[str, Any]


_ROLL_WAIT = 8.0  # секунд на перестроение при открытии плана: меньше таймаута JSON-вызова шлюза (10 с)


@dataclass(frozen=True, slots=True)
class TimezoneChange:
    """Итог `TurnManager.set_timezone`: пояс, который действует после запроса, и записал ли его этот запрос."""

    timezone: str
    applied: bool


class Reservation:
    """Занятый слот пользователя на время подготовки хода (разбор тела, обработка картинок) либо записи пояса."""

    __slots__ = ("client_msg_id", "hub")

    def __init__(self, hub: Hub, client_msg_id: str) -> None:
        self.hub = hub
        self.client_msg_id = client_msg_id


class Turn:
    def __init__(self, hub: Hub, client_msg_id: str, text_in: str, images: list[NewImage], delta_interval: float):
        self.id = str(uuid.uuid4())
        self.hub = hub
        self.user_id = hub.user_id
        self.client_msg_id = client_msg_id
        self.text_in = text_in
        self.images = images
        self.state = "queued"
        self.queued = False  # учтён в очереди менеджера (см. TurnManager._queued)
        self.text = ""  # видимая часть ответа, накопленная к этому моменту
        self.cancel = asyncio.Event()
        self.cancel_reason: str | None = None
        self.finished = False
        self.task: asyncio.Task[None] | None = None
        self.watchdog: asyncio.TimerHandle | None = None
        self.hard_cancel: asyncio.TimerHandle | None = None
        self.committing = False  # началась запись в БД: `_hard_cancel` её не прерывает (см. `_commit`)
        self.created = time.monotonic()
        self._delta_interval = delta_interval
        self._pending: list[str] = []
        self._flush_handle: asyncio.TimerHandle | None = None
        # Этап «расписание»:
        self.holds = False  # ход держит слот инференса (`TurnManager.park` / `resume`)
        self.parked = False  # слот отдан на время карточки подтверждения: ход учтён в `TurnManager._parked`
        self.new_part = False  # следующий кусок текста начинает новую часть ответа: после раунда инструментов
        self.activity_stack: list[str] = []  # начатые и не законченные вызовы инструментов; текущий — последний
        self.confirm: PendingConfirm | None = None  # ожидающий ответа запрос подтверждения (confirm_id, kind, items, deadline)
        self.draft: PlannerDraft | None = None  # рабочая копия данных планировщика; живёт до конца хода

    @property
    def activity(self) -> str | None:
        """Инструмент, который выполняется сейчас (вершина стека), для `hello.active_turn.activity`."""
        return self.activity_stack[-1] if self.activity_stack else None

    def end_activity(self, tool: str) -> bool:
        """Снять с вершины стека последний вызов этого инструмента (вложенная пара `build_schedule` — тоже)."""
        for index in range(len(self.activity_stack) - 1, -1, -1):
            if self.activity_stack[index] == tool:
                del self.activity_stack[index]
                return True
        return False

    def add_text(self, piece: str) -> None:
        """Добавить кусок ответа; дельты склеиваются в пачки раз в `delta_interval`.

        Части ответа, разделённые раундом инструментов, соединяются пустой строкой (ARCHITECTURE §8.4, поправка
        tools-turn/A14): у первого непустого куска части после раунда отбрасываются начальные пробелы, и перед ним
        дописывается `part_gap(text)` — недостающие переводы строк. Разделитель идёт обычной дельтой, поэтому
        поток и итоговый текст совпадают.
        """
        piece = clean_text(piece)
        if not self.text or self.new_part:
            piece = piece.lstrip()  # пустые строки в начале ответа (и части) не показываем
        if not piece:
            return
        if self.new_part:
            piece = part_gap(self.text) + piece
            self.new_part = False
        first = not self.text
        self.text += piece
        self._pending.append(piece)
        if self._flush_handle is None:
            delay = 0 if first else self._delta_interval  # первый токен — без задержки
            self._flush_handle = asyncio.get_running_loop().call_later(delay, self.flush)

    def flush(self) -> None:
        if self._flush_handle is not None:
            self._flush_handle.cancel()
            self._flush_handle = None
        if self._pending:
            text = "".join(self._pending)
            self._pending.clear()
            self.hub.publish(sse("delta", {"turn_id": self.id, "text": text}))

    def cancel_timers(self) -> None:
        for handle in (self.watchdog, self.hard_cancel, self._flush_handle):
            if handle is not None:
                handle.cancel()
        self.watchdog = self.hard_cancel = self._flush_handle = None


class Hub:
    """Всё, что относится к одному пользователю: активный ход, подписчики, блокировка."""

    def __init__(self, user_id: str) -> None:
        self.user_id = user_id
        self.lock = asyncio.Lock()
        # Сколько запросов ждут `lock` или держат его. Одного `lock.locked()` мало: после `release()` он сразу ложен,
        # а ожидающий получит блокировку только на следующем шаге цикла — хаб удалился бы из-под него.
        self.lockers = 0
        self.active: Reservation | Turn | None = None
        self.subs: list[Subscriber] = []

    @property
    def turn(self) -> Turn | None:
        return self.active if isinstance(self.active, Turn) else None

    def publish(self, frame: bytes) -> None:
        for sub in list(self.subs):
            if not sub.push(frame):  # умер от переполнения: его стрим оборвётся, клиент переподключится
                self.subs.remove(sub)

    def idle(self) -> bool:
        return self.active is None and not self.subs and not self.lockers and not self.lock.locked()


class TurnManager:
    def __init__(
        self,
        settings: Settings,
        store: Store,
        llm: LlmClient,
        *,
        clock: Callable[[], datetime] | None = None,
        neutralizer: Callable[[str], str] | None = None,
        runner: SolverRunner | None = None,
    ) -> None:
        self.s = settings
        self.store = store
        self.llm = llm
        # Решатель расписания. `app.py` создаёт и закрывает его сам и передаёт сюда; без него (тесты) при включённом
        # планировщике `ThreadRunner` создаётся лениво, при первом ходе с инструментами, и закрывается в `shutdown()`.
        self.runner = runner
        self._owns_runner = False
        self.clock = clock or (lambda: datetime.now(UTC))
        self.neutralize = neutralizer or Neutralizer(settings.extra_control_tags)
        self._hubs: dict[str, Hub] = {}
        self._sem = asyncio.Semaphore(settings.llm_concurrency)
        self._running = 0  # ходы, занявшие слот инференса
        self._queued = 0  # ходы, созданные (или вернувшиеся из `park`), но ещё не занявшие слот и не завершённые
        self._parked = 0  # ходы, отдавшие слот на время карточки (`park`): вернувшись, они встанут в очередь
        self._tasks: set[asyncio.Task[None]] = set()
        self._closing = False
        self._sweeper: asyncio.Task[None] | None = None

    # жизненный цикл

    async def startup(self) -> None:
        self._sweeper = asyncio.create_task(self._sweep_loop(), name="subscriber-sweeper")

    def begin_shutdown(self) -> None:
        """Остановка сервиса, шаг 1 (синхронный): новые ходы и стримы не принимаются, текущие ходы останавливаются."""
        self._closing = True
        for hub in list(self._hubs.values()):
            if hub.turn is not None:
                self._request_cancel(hub.turn, "shutdown")

    async def drain(self) -> None:
        """Шаг 2: дождаться записи частичных ответов и только потом проститься со стримами.

        Порядок важен: подписчики должны успеть получить `turn_end` с сохранённым частичным ответом,
        а уже после него — `bye`. Стримы закрываются сами, поэтому uvicorn не ждёт их до таймаута.
        """
        self.begin_shutdown()
        if self._tasks:
            _, pending = await asyncio.wait(set(self._tasks), timeout=self.s.shutdown_wait)
            for task in pending:
                task.cancel()
            if pending:
                await asyncio.gather(*pending, return_exceptions=True)
        for hub in list(self._hubs.values()):
            for sub in list(hub.subs):
                sub.push(sse("bye", {"reason": "shutdown"}))
                sub.close()

    async def shutdown(self) -> None:
        """Шаг 3: закрыть решатель (если он создан здесь), клиент ЛЛМ и хранилище (в конце lifespan)."""
        await self.drain()
        if self._sweeper is not None:
            self._sweeper.cancel()
            with contextlib.suppress(asyncio.CancelledError):
                await self._sweeper
        if self._owns_runner and self.runner is not None:
            try:
                await self.runner.close()
            except Exception as exc:  # noqa: BLE001 — остановка сервиса должна дойти до конца
                _log_failure(log.warning, "не удалось закрыть решатель, созданный менеджером ходов", exc)
        for resource in (self.llm, self.store):
            closer = getattr(resource, "aclose", None) or getattr(resource, "close", None)
            if closer is not None:
                try:
                    await closer()
                except Exception as exc:  # noqa: BLE001
                    _log_failure(log.warning, f"не удалось закрыть {type(resource).__name__}", exc)

    # создание хода

    def _hub(self, user_id: str) -> Hub:
        hub = self._hubs.get(user_id)
        if hub is None:
            hub = self._hubs[user_id] = Hub(user_id)
        return hub

    def _gc(self, hub: Hub) -> None:
        if hub.idle() and self._hubs.get(hub.user_id) is hub:
            del self._hubs[hub.user_id]

    async def reserve(self, user_id: str, client_msg_id: str) -> Reservation | Replay:
        """Занять слот пользователя или сообщить, почему нельзя.

        Слот занимается синхронно, до первого `await`: два параллельных запроса не пройдут оба.
        """
        if self._closing:
            raise Unavailable
        hub = self._hub(user_id)
        active = hub.active
        if active is not None:
            if isinstance(active, Turn) and active.client_msg_id == client_msg_id:
                return Replay(public.turn_info(active))
            raise TurnInProgress
        if self._would_wait() > self.s.queue_max:  # ранний отказ, до загрузки тела; окончательно решает begin()
            self._gc(hub)
            raise Busy
        reservation = Reservation(hub, client_msg_id)
        hub.active = reservation
        try:
            stored = await self.store.find_turn_by_client_id(user_id, client_msg_id)
        except BaseException:
            self.release(reservation)
            raise
        if stored is not None:  # этот запрос уже был принят и закончился: дубль не создаём
            self.release(reservation)
            return Replay(public.stored_turn_info(stored))
        return reservation

    def release(self, reservation: Reservation) -> None:
        """Подготовка не удалась (плохая картинка, обрыв загрузки): слот свободен."""
        hub = reservation.hub
        if hub.active is reservation:
            hub.active = None
            self._gc(hub)

    def _would_wait(self) -> int:
        """Сколько ходов будет стоять в очереди, если добавить ещё один (с учётом ещё не стартовавших).

        Ходы, ждущие ответа на карточку (`park`), считаются стоящими в очереди: `resume` ставит их туда без проверки
        предела — уже идущий ход не отклоняется, — поэтому место для них держится заранее.
        """
        free = max(0, self.s.llm_concurrency - self._running)
        return max(0, self._queued + self._parked + 1 - free)

    def _dequeue(self, turn: Turn) -> None:
        if turn.queued:
            turn.queued = False
            self._queued -= 1

    def _unpark(self, turn: Turn) -> None:
        if turn.parked:
            turn.parked = False
            self._parked -= 1

    def begin(self, reservation: Reservation, text: str, images: list[NewImage]) -> dict[str, Any]:
        """Создать ход из подготовленных данных. Синхронно: между проверкой слота и запуском нет `await`.

        Окончательное решение об очереди принимается здесь: пока шла загрузка, могли подготовиться
        другие запросы. Если очередь заполнена, слот возвращается и бросается `Busy`.
        """
        hub = reservation.hub
        if hub.active is not reservation:
            raise RuntimeError("слот пользователя уже не принадлежит этому запросу")
        if self._closing:  # слот заняли до начала остановки, а загрузка закончилась после неё
            self.release(reservation)
            raise Unavailable
        if self._would_wait() > self.s.queue_max:
            self.release(reservation)
            raise Busy
        turn = Turn(hub, reservation.client_msg_id, text, list(images), self.s.delta_interval)
        turn.queued = True
        self._queued += 1
        hub.active = turn
        loop = asyncio.get_running_loop()
        turn.watchdog = loop.call_later(self.s.turn_timeout, self._on_timeout, turn)
        turn.task = asyncio.create_task(self._run(hub, turn), name=f"turn-{turn.id}")
        self._tasks.add(turn.task)
        turn.task.add_done_callback(functools.partial(self._on_task_done, hub, turn))
        info = public.turn_info(turn)
        hub.publish(sse("turn_start", info))
        log.info("ход %s начат: user=%s картинок=%d", turn.id, _short(hub.user_id), len(images))
        return info

    # часовой пояс браузера

    async def set_timezone(self, user_id: str, timezone_name: str) -> TimezoneChange:
        """Записать пояс браузера, сохраняя приоритет ручного выбора.

        reserve() и begin() не берут hub.lock. Занимаем слот без await, чтобы новый ход
        не прочитал старую ревизию во время записи. Публикуем plan под блокировкой,
        чтобы подписчик получил изменение в hello или следующим событием."""
        if self._closing:
            raise Unavailable
        hub = self._hub(user_id)
        hub.lockers += 1
        try:
            async with hub.lock:
                if hub.active is not None:
                    raise TurnInProgress
                marker = Reservation(hub, "")
                hub.active = marker
                try:
                    applied = await self.store.set_timezone(user_id, timezone_name, "browser")
                    effective = timezone_name if applied else await self._profile_timezone(user_id, timezone_name)
                    if applied:
                        await self._announce_plan(hub, user_id)
                finally:
                    self.release(marker)
        finally:
            hub.lockers -= 1
            self._gc(hub)
        return TimezoneChange(timezone=effective, applied=applied)

    async def roll_day(self, user_id: str) -> bool:
        """Открытие плана: если дата сменилась, перестроить расписание на новое окно. `True` — записана новая версия.

        Новый день в конце окна становится доступен решателю (еженедельное занятое время он накладывает сам),
        прошедшие сессии переходят в новую версию без пересчёта, старше двух недель — стираются. Слот пользователя
        занимается, как в `set_timezone`; идёт ход — ничего не делаем: ход перестроит расписание сам. Блокировка
        на время решения не держится, только слот. Неудача решателя записывается (`stale_reason`), и повторять её
        при каждом открытии не будем: следующую попытку сделает ход.
        """
        if self._closing or not self.s.planner_enabled:
            return False
        hub = self._hub(user_id)
        hub.lockers += 1
        try:
            async with hub.lock:
                if hub.active is not None:
                    return False
                marker = Reservation(hub, "")
                hub.active = marker
            try:
                now = self.clock()
                draft = PlannerDraft(await self.store.load_planner(user_id), self.s)
                if not draft.day_changed(now):
                    return False
                outcome = await asyncio.wait_for(
                    rebuild(draft, self._solver(), self.s, now=now, turn_id=None, neutralize=self.neutralize, announce=False),
                    timeout=_ROLL_WAIT,
                )
                commit = draft.commit()
                if commit is None:
                    return False
                async with hub.lock:
                    await self.store.commit_planner(user_id, commit)
                    await self._announce_plan(hub, user_id)
                return outcome.status == "ok"
            finally:
                self.release(marker)
        finally:
            hub.lockers -= 1
            self._gc(hub)

    async def clear_chat(self, user_id: str) -> None:
        """`POST /internal/chat/clear`: удалить переписку с моделью. План, профиль и системный промпт не меняются.

        Слот пользователя занимается так же, как в `set_timezone`: идёт ход или приём сообщения — `TurnInProgress`,
        иначе ход записал бы свои сообщения в уже очищенный чат. Ревизия плана читается до удаления: её сбой
        ничего не удаляет. Всем вкладкам уходит новый `hello` с пустой лентой — он заменяет состояние клиента целиком.
        """
        if self._closing:
            raise Unavailable
        hub = self._hub(user_id)
        hub.lockers += 1
        try:
            async with hub.lock:
                if hub.active is not None:
                    raise TurnInProgress
                marker = Reservation(hub, "")
                hub.active = marker
                try:
                    planner = self.s.planner_enabled
                    hello: dict[str, Any] = {"v": 2 if planner else 1, "messages": [], "has_more": False, "active_turn": None}
                    if planner:
                        hello["plan"] = public.plan_info(await self.store.plan_info(user_id))
                    await self.store.clear_chat(user_id)
                    hub.publish(sse("hello", hello))
                finally:
                    self.release(marker)
        finally:
            hub.lockers -= 1
            self._gc(hub)
        log.info("чат очищен: user=%s", _short(user_id))

    async def _profile_timezone(self, user_id: str, fallback: str) -> str:
        """Пояс профиля, который остался в силе (запись не понадобилась); при сбое чтения — присланный."""
        try:
            return (await self.store.load_planner(user_id)).profile.timezone
        except Exception as exc:  # noqa: BLE001 — запись уже решена, ответ не должен из-за этого терять смысл
            _log_failure(log.warning, "не удалось прочитать пояс профиля для ответа", exc)
            return fallback

    async def _announce_plan(self, hub: Hub, user_id: str) -> None:
        """Событие `plan` после записи пояса. Запись уже состоялась: сбой чтения ревизии её не отменяет."""
        try:
            info = await self.store.plan_info(user_id)
        except Exception as exc:  # noqa: BLE001
            _log_failure(log.warning, "не удалось прочитать ревизию данных после записи пояса: событие plan не послано", exc)
            return
        hub.publish(sse("plan", public.plan_info(info)))

    # остановка

    def cancel(self, user_id: str, turn_id: str) -> None:
        """«Стоп»: безопасен для неизвестного, уже завершённого и чужого хода."""
        hub = self._hubs.get(user_id)
        turn = hub.turn if hub is not None else None
        if turn is not None and turn.id == turn_id:
            self._request_cancel(turn, "user")

    def _request_cancel(self, turn: Turn, reason: str) -> None:
        if turn.finished or turn.cancel.is_set():
            return
        turn.cancel_reason = reason
        turn.cancel.set()
        turn.hard_cancel = asyncio.get_running_loop().call_later(self.s.cancel_grace, self._hard_cancel, turn)

    def _on_timeout(self, turn: Turn) -> None:
        self._request_cancel(turn, "timeout")

    def _hard_cancel(self, turn: Turn) -> None:
        if turn.committing:  # запись уже идёт: её ограничивают свои пределы, а итог хода — то, что записано
            return
        if not turn.finished and turn.task is not None and not turn.task.done():
            log.warning("ход %s не остановился за %.1f с, снимаю задачу", turn.id, self.s.cancel_grace)
            turn.task.cancel()

    # подтверждения (подробности — в `confirm.py`)

    def confirmer_for(self, turn: Turn) -> Confirmer | None:
        """Подтверждение удаления для инструментов этого хода: `ToolSession(confirmer=…)`; вызывается один раз на ход.

        Объект задаёт вопрос пользователю (событие `confirm`, `turn.confirm`, ожидание ответа до `confirm_timeout`,
        `confirm_end`) и на время ожидания отдаёт слот инференса: `park(turn)` перед ожиданием и `await resume(turn)`
        после него (подробности — `confirm.py`). Без него инструменты отклоняют удаление двух и более объектов за ход сами.
        """
        return TurnConfirmer(self, turn, timeout=self.s.confirm_timeout)

    def answer_confirm(self, user_id: str, turn_id: str, confirm_id: str, accept: bool) -> None:
        """Ответ пользователя на запрос подтверждения (`POST /internal/chat/confirm`).

        Синхронно и без блокировок: не ждёт ни запись хода, ни снимок `hello`. Ответ принимает ход **этого** пользователя
        с этим `turn_id` и открытым запросом с этим `confirm_id`, из любой его вкладки; всё остальное — чужой пользователь,
        неизвестный, уже закрытый или повторный запрос, ответ после «Стоп» — безвредно игнорируется, и снаружи это не
        отличить (HTTP отвечает на всё `200 {"ok": true}`). Первый ответ побеждает, итог сообщает событие `confirm_end`.
        """
        hub = self._hubs.get(user_id)  # ход ищется только среди ходов этого пользователя: чужой запрос недостижим
        turn = hub.turn if hub is not None else None
        if turn is None or turn.id != turn_id:
            return
        pending = turn.confirm
        if pending is None or pending.confirm_id != confirm_id:
            return
        pending.answer(accept is True)

    def park(self, turn: Turn) -> None:
        """Отдать слот инференса на время ожидания, пока модель не генерирует (ответ пользователя на карточку).

        Без этого `LLM_CONCURRENCY` ходов, не ответивших на карточку, останавливали бы чат всем на `CONFIRM_TIMEOUT`
        (поправка security-resources/A4). Синхронно и идемпотентно: у хода без слота (уже отдан, ход отменён и слот
        не брал заново) ничего не происходит. Парный вызов — `resume`: после ответа на карточку, до запуска инструмента
        и до следующего запроса к модели (если инструмент снят по таймауту посреди ожидания слота, слот возвращает
        `_generate` — перед следующим запросом). Пока слот отдан, ход учтён в `_parked` (см. `_would_wait`).
        """
        if turn.holds:
            self._drop_slot(turn)
            turn.parked = True
            self._parked += 1

    async def resume(self, turn: Turn) -> bool:
        """Взять слот инференса заново после `park`; ждёт в очереди, но не дольше «Стоп» хода.

        `True` — слот у хода (в том числе если он и не отдавался). `False` — ход отменён (пользователь, таймаут,
        остановка сервиса), слот не взят и `holds` ложно: `_produce` его тогда не отпустит. Пока ход ждёт слот,
        он считается стоящим в очереди (`queue_max`). Исключение (жёсткая отмена задачи) слот тоже не оставляет.
        """
        self._unpark(turn)
        if turn.holds:
            return True
        if not turn.queued:
            turn.queued = True
            self._queued += 1
        try:
            got = await self._acquire(turn)
        finally:
            self._dequeue(turn)
        if not got:
            return False
        self._running += 1
        turn.holds = True
        return True

    def _drop_slot(self, turn: Turn) -> None:
        """Отпустить слот инференса, если ход его держит (`holds`), и ровно один раз."""
        if turn.holds:
            turn.holds = False
            self._running -= 1
            self._sem.release()

    # выполнение хода

    def _on_task_done(self, hub: Hub, turn: Turn, task: asyncio.Task[None]) -> None:
        self._tasks.discard(task)
        if not turn.finished:  # задачу сняли до первого шага или она упала мимо наших обработчиков
            self._finish(hub, turn, discard("error", "interrupted"))

    async def _run(self, hub: Hub, turn: Turn) -> None:
        try:
            outcome = await self._produce(turn)
        except asyncio.CancelledError:
            self._finish(hub, turn, discard("error", "interrupted"))
            raise
        except Exception as exc:  # noqa: BLE001
            _log_failure(log.error, f"ход {turn.id}: сбой при генерации", exc)
            outcome = discard("error", "internal")
        try:
            if outcome.save:
                await self._commit(hub, turn, outcome)
            else:
                self._finish(hub, turn, outcome)
        except asyncio.CancelledError:
            self._finish(hub, turn, discard("error", "interrupted"))
            raise
        except Exception as exc:  # noqa: BLE001
            _log_failure(log.error, f"ход {turn.id}: сбой при завершении", exc)
            self._finish(hub, turn, discard("error", "internal"))

    async def _produce(self, turn: Turn) -> Outcome:
        if not await self._acquire(turn):  # отменён, пока ждал очередь
            return self._cancelled(turn)
        self._running += 1
        self._dequeue(turn)
        turn.holds = True
        try:
            turn.state = "running"
            turn.hub.publish(sse("status", {"turn_id": turn.id, "state": "running"}))
            if self.s.planner_enabled:
                return await self._produce_with_tools(turn)
            request = await self._build(turn)
            if turn.cancel.is_set():  # LLM не заметил бы Event, взведённый до начала стрима
                return self._cancelled(turn)
            final = await self._generate(turn, request)
            return classify(final, turn.text, turn.cancel_reason, tools_enabled=False)
        finally:
            self._drop_slot(turn)

    async def _produce_with_tools(self, turn: Turn) -> Outcome:
        """Ход с планировщиком: рабочая копия, автоперестроение, запрос со справкой, раунды инструментов, согласование."""
        now = self.clock()  # один «сейчас» на ход: справка, инструменты, перестроения и системный промпт видят один момент
        draft = PlannerDraft(await self.store.load_planner(turn.user_id), self.s)  # одно чтение на ход
        turn.draft = draft
        session = ToolSession(
            draft,
            self.s,
            self._solver(),
            now=now,
            turn_id=turn.id,
            neutralize=self.neutralize,
            confirmer=self.confirmer_for(turn),
            on_activity=functools.partial(self._on_activity, turn),
            cancel=turn.cancel,
        )
        if await self._refresh(turn, session) or turn.cancel.is_set():
            return self._cancelled(turn)  # текста ещё нет: исход «Стоп» до первого текста
        request = await build_request(
            store=self.store,
            settings=self.s,
            user_id=turn.user_id,
            text=turn.text_in,
            images=turn.images,
            now=now,
            neutralize=self.neutralize,
            planner_enabled=True,
            digest=self._digest(turn, draft, now),
            tz_name=draft.profile.timezone,
        )
        self._log_built(turn, request)
        if turn.cancel.is_set():
            return self._cancelled(turn)
        final = await self._generate(turn, request, session)
        settled = await self._settle(turn, session, final)
        self._log_tools(turn, session)
        return classify(final, turn.text, turn.cancel_reason, settled=settled, tools_enabled=True)

    def _cancelled(self, turn: Turn) -> Outcome:
        return classify({"done_reason": "cancelled", "messages": []}, turn.text, turn.cancel_reason, tools_enabled=self.s.planner_enabled)

    def _solver(self) -> SolverRunner:
        """Решатель хода: переданный менеджеру либо `ThreadRunner`, созданный здесь при первом ходе с инструментами."""
        if self.runner is None:
            # отложенный импорт: без планировщика `ortools` и `solver/` не загружаются вовсе
            from studyflow.solver.runner import ThreadRunner

            self.runner = ThreadRunner.from_settings(self.s)
            self._owns_runner = True
        return self.runner

    async def _interruptible(self, turn: Turn, make: Callable[[], Awaitable[None]]) -> bool:
        """Выполнить `make()` в гонке с «Стоп» хода (образец — `_acquire`); `True` — «Стоп» пришёл раньше.

        В этом случае работа отменяется и дожидается раскрутки: корутина перестроения получает `CancelledError`,
        решатель останавливается сам (`SolverRunner.solve`), `finally` инструментов снимают активность. Так «Стоп»,
        таймаут хода и остановка сервиса действуют сразу — в том числе пока перестроение стоит в очереди пула, — и ход
        не доходит до принудительного снятия задачи за `cancel_grace`. Если оба события случились одновременно,
        работа считается законченной: вызывающий всё равно проверяет `turn.cancel`.
        """
        if turn.cancel.is_set():
            return True
        work = asyncio.ensure_future(make())
        stopped = asyncio.ensure_future(turn.cancel.wait())
        try:
            await asyncio.wait({work, stopped}, return_when=asyncio.FIRST_COMPLETED)
        except asyncio.CancelledError:  # жёсткая отмена хода: ни работа, ни ожидание не остаются висеть
            stopped.cancel()
            work.cancel()
            await asyncio.gather(work, stopped, return_exceptions=True)
            raise
        stopped.cancel()
        if work.done():
            await asyncio.gather(stopped, return_exceptions=True)
            work.result()  # исключение работы (её обёртки их гасят) — вызывающему
            return False
        work.cancel()
        await asyncio.gather(work, stopped, return_exceptions=True)
        return True

    async def _refresh(self, turn: Turn, session: ToolSession) -> bool:
        """Автоперестроение в начале хода, если расписание устарело. `True` — ход остановлен.

        Защищено от исключений (поправка security-resources/A7): сбой не блокирует чат — ход идёт дальше с прежним
        расписанием (`stale_reason` выставляет сама копия, если сбой был в решателе), а попытка повторится в начале
        следующего хода. В этом ходе второй попытки нет: `settle()` перестраивает только грязную копию.
        """

        async def run() -> None:
            try:
                await session.refresh()
            except asyncio.CancelledError:
                raise
            except Exception as exc:  # noqa: BLE001
                _log_failure(log.error, f"ход {turn.id}: автоперестроение в начале хода не выполнено, ход идёт с прежним расписанием", exc)

        return await self._interruptible(turn, run)

    async def _settle(self, turn: Turn, session: ToolSession, final: dict[str, Any] | None) -> bool:
        """Согласовать копию перед фиксацией; `True` — согласована (`draft.consistent`) и ход можно сохранять.

        Копия не согласована, если после последней правки не было завершённого перестроения. Тогда ход, который
        может быть сохранён, перестраивает расписание страховочно, в гонке со «Стоп» (поправка tools-turn/A8). Ход,
        который всё равно будет отброшен (ошибка ЛЛМ, неизвестная причина), решатель не тревожит. «Стоп» до начала
        или во время страховки оставляет копию грязной: `settled=False`, и `classify` отбросит ход целиком, а не
        сохранит частичный ответ с правками без нового расписания.
        """
        draft = session.draft
        if draft.consistent:
            return True
        if not isinstance(final, dict) or final.get("done_reason") not in _SAVABLE_REASONS:
            return False  # ход всё равно будет отброшен: решатель не тревожим

        async def run() -> None:
            try:
                await session.settle()
            except asyncio.CancelledError:
                raise
            except Exception as exc:  # noqa: BLE001
                _log_failure(log.error, f"ход {turn.id}: страховочное перестроение перед фиксацией не выполнено", exc)

        await self._interruptible(turn, run)
        return draft.consistent

    def _digest(self, turn: Turn, draft: PlannerDraft, now: datetime) -> str | None:
        """Справка о состоянии для запроса; сломанные данные не должны навсегда блокировать чат — без справки ход идёт."""
        try:
            return draft.digest(now, neutralize=self.neutralize)
        except Exception as exc:  # noqa: BLE001
            _log_failure(log.error, f"ход {turn.id}: справка о состоянии не построена, запрос уйдёт без неё", exc)
            return None

    def _on_activity(self, turn: Turn, tool: str, state: str, ok: bool | None) -> None:
        """Обратный вызов `ToolSession`: стек активности хода и событие `activity` подписчикам.

        Синхронно, как и снимок `hello`: подписчик, подключившийся между двумя вызовами, видит либо состояние до
        события (и получит его), либо после (и не получит). Накопленный текст уходит раньше события, чтобы порядок
        в потоке повторял порядок происходящего. Исключение (неверное имя) уходит в `ToolSession`, он его гасит.
        """
        if turn.finished or state not in ("start", "end"):
            return
        name = public.activity(tool)["tool"]
        if state == "start":
            turn.activity_stack.append(name)
        else:
            turn.end_activity(name)
        turn.flush()
        payload: dict[str, Any] = {"turn_id": turn.id, "tool": name, "state": state}
        if state == "end":
            payload["ok"] = bool(ok)
        turn.hub.publish(sse("activity", payload))

    async def _acquire(self, turn: Turn) -> bool:
        """Занять слот инференса, не теряя возможности отмены в очереди."""
        if turn.cancel.is_set():
            return False
        if not self._sem.locked():
            await self._sem.acquire()  # свободен: берётся без ожидания
            return True
        acquire = asyncio.ensure_future(self._sem.acquire())
        cancelled = asyncio.ensure_future(turn.cancel.wait())
        try:
            await asyncio.wait({acquire, cancelled}, return_when=asyncio.FIRST_COMPLETED)
        except asyncio.CancelledError:
            cancelled.cancel()
            acquire.cancel()
            await asyncio.gather(acquire, cancelled, return_exceptions=True)
            if self._got_slot(acquire):
                self._sem.release()
            raise
        cancelled.cancel()
        if turn.cancel.is_set():
            acquire.cancel()
            await asyncio.gather(acquire, cancelled, return_exceptions=True)
            if self._got_slot(acquire):  # слот достался в тот же момент — возвращаем
                self._sem.release()
            return False
        return True

    @staticmethod
    def _got_slot(acquire: asyncio.Future[Any]) -> bool:
        return acquire.done() and not acquire.cancelled() and acquire.exception() is None

    async def _build(self, turn: Turn) -> BuiltRequest:
        request = await build_request(
            store=self.store,
            settings=self.s,
            user_id=turn.user_id,
            text=turn.text_in,
            images=turn.images,
            now=self.clock(),
            neutralize=self.neutralize,
        )
        self._log_built(turn, request)
        return request

    @staticmethod
    def _log_built(turn: Turn, request: BuiltRequest) -> None:
        log.info(
            "ход %s: запрос собран, истории=%d сообщений, ≈%d байт, окно=%s",
            turn.id, request.history_rows, request.approx_bytes, request.window_start,
        )  # fmt: skip

    @staticmethod
    def _log_tools(turn: Turn, session: ToolSession) -> None:
        """Счётчики инструментов хода в журнал: только числа, ни названий, ни аргументов."""
        stats = session.stats
        if not (stats.calls or stats.rebuilds):
            return
        log.info(
            "ход %s: инструменты: раундов=%d вызовов=%d запущено=%d ошибок=%d отказов=%d вопросов=%d "
            "перестроений=%d (неудачных %d) страховок=%d",
            turn.id, stats.rounds, stats.calls, stats.runs, stats.errors, stats.refused, stats.confirms,
            stats.rebuilds, stats.rebuilds_failed, stats.insurance,
        )  # fmt: skip

    async def _generate(self, turn: Turn, request: BuiltRequest, session: ToolSession | None = None) -> dict[str, Any] | None:
        """Дочитать поток до финального чанка с историей и статусом.
        Видимый текст собираем только из ответов ассистента. Вызов инструмента
        разделяет части ответа. При обрыве по длине объединяем сообщения всех попыток."""
        max_attempts = self.s.llm_continuation_max_attempts
        original_messages = list(request.messages)
        all_messages: list[dict[str, Any]] = []
        attempts = 0

        final: dict[str, Any] | None = None
        last_final: dict[str, Any] | None = None  # последний успешно полученный финальный чанк

        while True:
            final = None  # сбрасываем перед каждой попыткой, чтобы не унести данные прошлой
            if session is None:
                options: dict[str, Any] = {
                    "max_tokens": self.s.llm_max_tokens,
                    "max_tool_rounds": 0,  # инструментов нет: иначе один ход мог бы породить до 33 запросов
                    "keep_images": self.s.keep_images,
                    "cancel": turn.cancel,
                }
            else:
                tool_options = session.llm_options()
                options = {
                    **tool_options,
                    # раунды инструментов считаются на ход: продолжение получает остаток
                    "max_tool_rounds": max(0, tool_options["max_tool_rounds"] - session.stats.rounds),
                    "max_tokens": self.s.llm_max_tokens,
                    "keep_images": self.s.keep_images,
                    "cancel": turn.cancel,
                }

            async with contextlib.aclosing(self.llm.aprocess(request.messages, self.s.llm_reasoning, **options)) as chunks:
                async for chunk in chunks:
                    if chunk.get("done"):
                        final = chunk
                        continue
                    message = chunk.get("message") or {}
                    # Размышления, вызовы и результаты инструментов клиенту не отправляются.
                    if message.get("role") == "tool" or message.get("tool_calls"):
                        turn.new_part = True
                        if message.get("role") == "tool" and not turn.holds:
                            # Слот отдан на время карточки и не вернулся (`ask` прервали посреди ожидания слота: таймаут
                            # инструмента): к модели следующим запросом ход идёт со слотом. У отменённого хода — ничего.
                            await self.resume(turn)
                    elif message.get("role") == "assistant" and message.get("content"):
                        turn.add_text(message["content"])

            if final is None:
                # Поток завершился без финального чанка на повторной попытке:
                # возвращаем последний удачный чанк с накопленными сообщениями, чтобы не потерять текст.
                if last_final is not None:
                    last_final["messages"] = all_messages
                    return last_final
                return None

            last_final = final
            attempt_messages = final.get("messages") or []
            all_messages.extend(attempt_messages)

            reason = final.get("done_reason")
            # `turn.text` проверяем, чтобы не продолжать обрыв на размышлениях/аргументах вызова,
            # когда видимого текста ещё нет.
            if (
                reason == "length"
                and turn.text
                and attempts < max_attempts
                and not turn.cancel.is_set()
            ):
                attempts += 1
                # Минимум защиты от склейки без пробела: если текст не заканчивается пробельным символом,
                # добавляем его перед следующей частью обычной дельтой, чтобы поток и итоговый текст совпадали.
                if not turn.new_part and turn.text and not turn.text[-1].isspace():
                    turn.add_text(" ")
                continuation_messages = [
                    *original_messages,
                    *all_messages,
                    {"role": "user", "content": CONTINUATION_PROMPT},
                ]
                request = BuiltRequest(
                    messages=continuation_messages,
                    window_start=request.window_start,
                    history_rows=request.history_rows,
                    approx_bytes=request.approx_bytes,
                )
                continue

            break

        if final is not None and all_messages:
            final["messages"] = all_messages
        return final

    async def _commit(self, hub: Hub, turn: Turn, outcome: Outcome) -> None:
        draft = turn.draft
        record = TurnRecord(
            turn_id=turn.id,
            user_id=turn.user_id,
            client_msg_id=turn.client_msg_id,
            status=outcome.status,
            user_content=user_content(turn.text_in, turn.images),
            images=tuple(turn.images),
            assistant_text=outcome.text,
            model=self.s.llm_model,
            usage=outcome.usage,
            trace=outcome.trace,
            planner=draft.commit() if draft is not None else None,
        )
        hub.lockers += 1
        try:
            async with hub.lock:  # та же блокировка, под которой строится снимок для `hello`
                if turn.finished:
                    return
                # Начатая запись доводится до конца, и ход завершается тем, что записано. Таймер `cancel_grace` её не
                # прерывает (`committing`): она ограничена своими пределами. Отмена задачи (остановка сервиса) не обрывает
                # уже отправленную транзакцию — она могла примениться, — а только запрещает новые попытки и чтение ревизии.
                turn.committing = True
                interrupted = False
                stored = None
                for attempt in range(1, self.s.commit_attempts + 1):
                    write = asyncio.ensure_future(self.store.commit_turn(record))
                    try:
                        stored = await asyncio.shield(write)
                        break
                    except asyncio.CancelledError:
                        interrupted = True
                        stored = await self._outlast(turn, write)
                        break
                    except (PlannerConflict, PlannerCommitError) as exc:
                        # Ревизия данных разошлась либо правки нарушают инварианты хранилища: повтор ничего не изменит.
                        _log_failure(log.error, f"ход {turn.id}: правки планировщика не приняты хранилищем, повтора нет", exc)
                        break
                    except Exception as exc:  # noqa: BLE001
                        _log_failure(log.warning, f"ход {turn.id}: запись в БД не удалась (попытка {attempt})", exc)
                        if attempt < self.s.commit_attempts:
                            await asyncio.sleep(self.s.commit_retry_delay * attempt)  # отмена здесь: ничего не записано
                if stored is None:
                    self._finish(hub, turn, discard("error", "storage_failed"))
                else:
                    outcome.messages = stored
                    # Ревизия читается до `_finish`, а не после: `turn_end` и `plan` уходят подписчикам одним синхронным
                    # действием, и между ними не может начаться следующий ход.
                    info = None
                    if record.planner is not None:
                        if not interrupted:
                            try:
                                info = await self._saved_info(turn, record)
                            except asyncio.CancelledError:
                                interrupted = True
                        if info is None:
                            info = self._committed_info(turn, record)
                    self._finish(hub, turn, outcome)
                    if info is not None:
                        hub.publish(sse("plan", public.plan_info(info)))
                if interrupted:
                    raise asyncio.CancelledError  # ход уже завершён тем, что записано; задача отменяется как просили
        finally:
            hub.lockers -= 1
            self._gc(hub)  # внутри блока блокировка ещё занята, и `_finish` убрать хаб не мог

    @staticmethod
    async def _outlast(turn: Turn, write: asyncio.Future[Any]) -> Any:
        """Задачу хода отменили посреди записи: дождаться исхода уже отправленной транзакции; `None` — не записано.

        Ждётся только эта попытка (не дольше таймаута одной команды хранилища), повторов нет.
        """
        while not write.done():
            with contextlib.suppress(asyncio.CancelledError):
                await asyncio.wait({write})
        if write.cancelled():
            return None
        exc = write.exception()
        if exc is not None:
            _log_failure(log.warning, f"ход {turn.id}: запись в БД не удалась (задача хода отменена)", exc)
            return None
        return write.result()

    async def _saved_info(self, turn: Turn, record: TurnRecord) -> PlanInfo:
        """`PlanInfo` после фиксации правок планировщика (событие `plan`): из хранилища, при сбое чтения — по самой фиксации.

        Хранилище поднимает ревизию ровно на 1 и пишет версию расписания из фиксации (или оставляет прежнюю, которую
        копия прочитала в начале хода): отсутствие события оставило бы панель плана устаревшей до следующего хода.
        """
        try:
            return await self.store.plan_info(turn.user_id)
        except asyncio.CancelledError:
            raise
        except Exception as exc:  # noqa: BLE001
            _log_failure(log.warning, f"ход {turn.id}: ревизия данных после записи не прочитана, событие plan строится по записи", exc)
        return self._committed_info(turn, record)

    @staticmethod
    def _committed_info(turn: Turn, record: TurnRecord) -> PlanInfo:
        """`PlanInfo` по самой фиксации, без чтения хранилища."""
        commit = record.planner
        assert commit is not None
        if commit.schedule is not None:
            version: int | None = commit.schedule.version
        else:
            loaded = turn.draft.loaded_schedule if turn.draft is not None else None
            version = None if loaded is None else loaded.version
        return PlanInfo(revision=commit.base_revision + 1, version=version)

    def _finish(self, hub: Hub, turn: Turn, outcome: Outcome) -> None:
        """Единственный выход из хода: синхронно, один раз."""
        if turn.finished:
            return
        turn.finished = True
        self._dequeue(turn)
        self._unpark(turn)
        turn.flush()  # накопленный, но не отправленный кусок текста уходит до turn_end
        turn.cancel_timers()
        turn.activity_stack.clear()  # клиент сбрасывает активность по turn_end; ход «забывается» целиком
        pending, turn.confirm = turn.confirm, None
        turn.draft = None
        if hub.active is turn:
            hub.active = None
        messages = outcome.messages if outcome.save else []
        hub.publish(sse("turn_end", public.turn_end(turn.id, outcome.status, messages, outcome.error_code)))
        log.info(
            "ход %s завершён: %s%s за %.1f с",
            turn.id,
            outcome.status,
            f"/{outcome.error_code}" if outcome.error_code else "",
            time.monotonic() - turn.created,
        )
        if pending is not None:
            self._close_pending(turn, pending)
        self._gc(hub)

    @staticmethod
    def _close_pending(turn: Turn, pending: PendingConfirm) -> None:
        """Запрос подтверждения остался открытым к концу хода (в обычном ходе раскрутка `ask` закрывает его раньше).

        Его закрывает сам `turn_end`: `Turn.finished` уже истинно, поэтому `confirm_end` не публикуется, а ожидание
        просыпается. Сбой здесь не должен прерывать выход из хода, который к этому моменту уже состоялся.
        """
        try:
            pending.settle(CANCELLED)
        except Exception as exc:  # noqa: BLE001
            _log_failure(log.error, f"ход {turn.id}: запрос подтверждения не закрыт при завершении хода", exc)

    # стрим событий

    async def subscribe(self, user_id: str) -> Subscriber:
        """Открыть стрим: первым в очереди подписчика стоит `hello` со снимком состояния.

        С планировщиком — версия 2: `plan` (ревизия данных и номер версии расписания), в активном ходе — `activity` и
        `confirm`; без него — версия 1, как на этапе «чат».
        """
        if self._closing:
            raise Unavailable
        hub = self._hub(user_id)
        hub.lockers += 1
        try:
            async with hub.lock:
                page = await self.store.latest_page(user_id, self.s.hello_messages)
                planner = self.s.planner_enabled
                plan = await self.store.plan_info(user_id) if planner else None  # до блока без `await`: снимок согласован
                # Дальше до конца блока — ни одного `await`: снимок и подписка неделимы.
                turn = hub.turn
                if turn is not None:
                    turn.flush()  # иначе накопленный кусок ушёл бы и в снимок, и отдельной дельтой
                sub = Subscriber(
                    max_frames=self.s.sub_max_frames,
                    max_bytes=self.s.sub_max_bytes,
                    ping_interval=self.s.ping_interval,
                    on_close=functools.partial(self._unsubscribe, hub),
                )
                while len(hub.subs) >= self.s.max_streams_per_user:
                    oldest = hub.subs.pop(0)
                    oldest.push(sse("bye", {"reason": "too_many_streams"}))
                    oldest.close()
                hub.subs.append(sub)
                hello: dict[str, Any] = {
                    "v": 2 if planner else 1,
                    "messages": public.page(page.messages),
                    "has_more": page.has_more,
                    "active_turn": public.active_turn(turn, planner=planner) if turn is not None else None,
                }
                if plan is not None:
                    hello["plan"] = public.plan_info(plan)
                sub.push(sse("hello", hello))
                return sub
        finally:
            hub.lockers -= 1
            self._gc(hub)

    def _unsubscribe(self, hub: Hub, sub: Subscriber) -> None:
        if sub in hub.subs:
            hub.subs.remove(sub)
        self._gc(hub)

    def sweep(self, now: float | None = None) -> None:
        """Убрать подписчиков, чей стрим перестал «дышать» (клиент ушёл, а генератор не запускался)."""
        now = time.monotonic() if now is None else now
        for hub in list(self._hubs.values()):
            for sub in list(hub.subs):
                if sub.stale(now, self.s.ping_interval * 3):
                    sub.kill()
                    hub.subs.remove(sub)
            self._gc(hub)

    async def _sweep_loop(self) -> None:
        while True:
            await asyncio.sleep(max(self.s.ping_interval, 1.0))
            self.sweep()

    # чтение

    async def history(self, user_id: str, before_id: int, limit: int) -> Page:
        return await self.store.history_page(user_id, before_id, max(1, min(limit, self.s.history_max)))

    async def get_attachment(self, user_id: str, attachment_id: str) -> AttachmentData | None:
        """Картинки хода, который ещё не записан, лежат в памяти и сразу доступны всем вкладкам."""
        hub = self._hubs.get(user_id)
        turn = hub.turn if hub is not None else None
        if turn is not None:
            for image in turn.images:
                if image.id == attachment_id:
                    return AttachmentData(image.mime, image.data)
        return await self.store.get_attachment(user_id, attachment_id)

    async def healthy(self) -> bool:
        return await self.store.ping()


def _short(user_id: str) -> str:
    return user_id[:10] + "…" if len(user_id) > 10 else user_id
