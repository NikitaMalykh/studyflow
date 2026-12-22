from __future__ import annotations

import asyncio
import logging
import time
import uuid
from collections.abc import Sequence
from typing import TYPE_CHECKING, Final, Protocol

from ..api import public
from ..api.events import sse

if TYPE_CHECKING:  # pragma: no cover
    from .turns import Turn

log = logging.getLogger(__name__)

ACCEPTED: Final = "accepted"
DECLINED: Final = "declined"
EXPIRED: Final = "expired"
CANCELLED: Final = "cancelled"
RESULTS: Final = (ACCEPTED, DECLINED, EXPIRED, CANCELLED)  # `confirm_end.result`

TOO_MANY_TEXT: Final = (
    "Подтверждение показывает не больше {limit} объектов за один вопрос, а к удалению {count}: ничего не удалено. "
    "Предложи пользователю удалять частями, не больше {limit} за раз."
)


class SlotKeeper(Protocol):
    """Что `TurnConfirmer` берёт у менеджера ходов: слот инференса на время ожидания (`TurnManager.park` / `resume`)."""

    def park(self, turn: Turn) -> None: ...

    async def resume(self, turn: Turn) -> bool: ...


class PendingConfirm:
    """Открытый запрос подтверждения хода: данные для `hello` и единственный, необратимый исход.

    Атрибуты `confirm_id`, `kind`, `items` (пары `(id, название)`) и `deadline` (`time.monotonic()`) читает
    `public.active_turn`. Исход (`result`) задаётся один раз: ответ пользователя, срок, «Стоп» либо конец хода; пока он
    `None`, запрос открыт и лежит в `Turn.confirm`.
    """

    __slots__ = ("_settled", "_turn", "confirm_id", "deadline", "items", "kind", "opened", "result")

    def __init__(
        self, turn: Turn, confirm_id: str, kind: str, items: tuple[tuple[str, str], ...], deadline: float
    ) -> None:
        self._turn = turn
        self.confirm_id = confirm_id
        self.kind = kind
        self.items = items
        self.deadline = deadline
        self.opened = time.monotonic()
        self.result: str | None = None
        self._settled = asyncio.Event()  # взводится при закрытии: будит ожидание

    def settle(self, result: str) -> bool:
        """Закрыть запрос исходом `result`, если он ещё открыт: первый исход побеждает. `True` — закрыт этим вызовом.

        Синхронно и без блокировок: `Turn.confirm` снимается, событие `confirm_end` уходит подписчикам, ожидание
        просыпается — всё одним действием, чтобы снимок `hello` не разошёлся с потоком. После `turn_end` этого хода
        событие не публикуется: ожидание закрыл сам `turn_end` (`Turn.finished`).
        """
        if self.result is not None:
            return False
        if result not in RESULTS:
            raise ValueError(f"исход запроса подтверждения — одно из {', '.join(RESULTS)}, получено {result!r}")
        self.result = result
        turn = self._turn
        if turn.confirm is self:
            turn.confirm = None
        if not turn.finished:
            turn.hub.publish(sse("confirm_end", {"turn_id": turn.id, "confirm_id": self.confirm_id, "result": result}))
        log.info("ход %s: подтверждение закрыто: %s, объектов %d, %.1f с", turn.id, result, len(self.items), time.monotonic() - self.opened)
        self._settled.set()
        return True

    def answer(self, accept: bool) -> bool:
        """Ответ пользователя: `accepted` или `declined`. `False` — ответ ничего не изменил (запрос закрыт либо ход
        уже останавливается: его запрос закроется исходом `cancelled`, и принять удаление после «Стоп» нельзя)."""
        turn = self._turn
        if turn.finished or turn.cancel.is_set():
            return False
        return self.settle(ACCEPTED if accept is True else DECLINED)

    async def wait(self, timeout: float) -> str:
        """Дождаться исхода, но не дольше `timeout` секунд; по истечении срока запрос закрывается исходом `expired`.

        Отмена (`CancelledError`: «Стоп», таймаут хода, остановка сервиса) идёт мимо — её обрабатывает `ask`.
        Если ответ и срок совпали, побеждает тот, кто закрыл запрос первым.
        """
        try:
            async with asyncio.timeout(max(0.0, timeout)):
                await self._settled.wait()
        except TimeoutError:
            self.settle(EXPIRED)
        assert self.result is not None  # `wait` вернулся либо по `settle`, либо по сроку, который сам закрыл запрос
        return self.result


class TurnConfirmer:
    """`Confirmer` одного хода (`planner.tools.Confirmer`): спрашивает пользователя и отдаёт слот на время ожидания.

    `slots` — менеджер ходов (`park` / `resume`), `turn` — ход, чьи события и состояние это, `timeout` — срок ответа на
    один вопрос (`settings.confirm_timeout`). Вопросы одного хода идут по очереди (до трёх карточек: по виду объектов).
    """

    def __init__(self, slots: SlotKeeper, turn: Turn, *, timeout: float) -> None:
        self._slots = slots
        self._turn = turn
        self._timeout = timeout

    async def ask(self, kind: str, items: Sequence[tuple[str, str]]) -> bool | str:
        """Задать вопрос и дождаться исхода. `True` — принято и ход получил слот; `False` — отклонено, срок вышел либо
        ход остановлен (в том числе после ответа, пока он стоял за слотом); строка — отказ с этим текстом для модели
        (перечень длиннее, чем клиент покажет целиком).

        Исключение — ошибка кода (неверный вид, состав карточки, второй открытый запрос): запрос при этом не создан и
        состояние хода не изменено; инструменты ответят на него отказом. `CancelledError` («Стоп», таймаут хода или
        инструмента, остановка сервиса) не глотается: запрос закрывается исходом `cancelled`, слот не берётся.
        """
        turn = self._turn
        if turn.finished or turn.cancel.is_set():
            return False  # ход уже останавливается: карточка, которая тут же закроется, пользователю ни к чему
        if turn.confirm is not None:
            raise RuntimeError("у хода уже есть открытый запрос подтверждения")
        rows = tuple((ident, title) for ident, title in items)
        if len(rows) > public.CONFIRM_ITEMS_MAX:
            log.info("ход %s: подтверждение не задано: объектов %d, предел карточки %d", turn.id, len(rows), public.CONFIRM_ITEMS_MAX)
            return TOO_MANY_TEXT.format(limit=public.CONFIRM_ITEMS_MAX, count=len(rows))
        confirm_id = str(uuid.uuid4())
        event = public.confirm(turn.id, confirm_id, kind, rows, self._timeout)  # проверка состава: до любых изменений
        pending = PendingConfirm(turn, confirm_id, kind, rows, time.monotonic() + self._timeout)
        # Дальше до `park` — ни одного `await`: снимок `hello` либо видит запрос (и событие ему не придёт), либо не видит.
        turn.flush()  # сказанное до вопроса доходит до клиента раньше карточки
        turn.confirm = pending
        turn.hub.publish(sse("confirm", event))
        self._slots.park(turn)
        try:
            await pending.wait(self._timeout)
        except BaseException:  # «Стоп», таймаут хода или инструмента, остановка сервиса: сюда приходит `CancelledError`
            pending.settle(CANCELLED)
            raise
        resumed = await self._slots.resume(turn)  # запрос уже закрыт: ход, стоящий за слотом, плашку не держит
        return resumed and pending.result == ACCEPTED  # «Стоп» за слотом (`False`): принятое, но не начатое удаление не начинают
