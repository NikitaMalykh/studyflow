from __future__ import annotations

import logging
import threading
from collections.abc import Callable

log = logging.getLogger(__name__)


class SolveCancelled(BaseException):
    """Решение отменено: способ выйти из глубоких циклов сборки и фаз, не передавая флаг вверх руками.

    Наследует `BaseException`, а не `Exception`, как `asyncio.CancelledError`: тогда общий
    `except Exception` в решателе не превратит отмену в `failed` / `internal`. `plan` обязан поймать
    её сам и вернуть `Solution(status="failed", failure="cancelled")`; на случай, если не поймал,
    её ловит и `ThreadRunner`.
    """


class CancelToken:
    """Флаг отмены с подключаемой функцией остановки решателя.

    `set()` взводит флаг (один раз; повтор ничего не делает) и вызывает подключённый `stop`.
    `attach(stop)` подключает остановку текущего решателя (следующий `attach` заменяет предыдущий:
    у каждой фазы свой `CpSolver`); если флаг уже взведён, `stop` вызывается сразу. `detach()`
    отключает его. `stop_again()` повторяет вызов `stop` у взведённого токена — так `ThreadRunner`
    дожимает решатель, у которого `stop_search()` пришёлся до начала `solve()`.

    Гарантия: если токен взводят и подключают `stop` одновременно из разных потоков, `stop` вызван
    ровно один раз (либо в `set`, либо в `attach`), а не ноль и не два. `stop` может быть вызван
    и сразу после `detach()`, если вызов начался раньше него: он должен быть безопасен в любой момент.
    """

    __slots__ = ("_event", "_lock", "_stop", "_stop_failed")

    def __init__(self) -> None:
        self._event = threading.Event()
        self._lock = threading.Lock()
        self._stop: Callable[[], None] | None = None
        self._stop_failed = False  # об ошибке остановки пишем в журнал один раз, а не каждые 50 мс

    def set(self) -> None:
        """Взвести флаг и остановить подключённый решатель. Повторный вызов ничего не делает."""
        with self._lock:
            if self._event.is_set():
                return
            self._event.set()
            stop = self._stop
        if stop is not None:
            self._call(stop)

    def is_set(self) -> bool:
        """Взведён ли флаг. Дёшево: годится для проверки в каждом шаге цикла сборки."""
        return self._event.is_set()

    def raise_if_set(self) -> None:
        """Бросить `SolveCancelled`, если флаг взведён."""
        if self._event.is_set():
            raise SolveCancelled

    def wait(self, timeout: float | None = None) -> bool:
        """Ждать, пока флаг не взведут (не дольше `timeout` секунд); `True` — взведён."""
        return self._event.wait(timeout)

    def attach(self, stop: Callable[[], None]) -> None:
        """Подключить остановку решателя (обычно `solver.stop_search`); взведённый токен вызывает её сразу."""
        if not callable(stop):
            raise TypeError("attach: stop должен быть вызываемым без аргументов")
        with self._lock:
            self._stop = stop
            fire = self._event.is_set()
        if fire:
            self._call(stop)

    def detach(self) -> None:
        """Отключить остановку (решатель закончил или заменён следующим)."""
        with self._lock:
            self._stop = None

    def stop_again(self) -> bool:
        """Повторить остановку: вызвать `stop` у взведённого токена. `False` — нечего повторять."""
        with self._lock:
            stop = self._stop if self._event.is_set() else None
        if stop is None:
            return False
        self._call(stop)
        return True

    def _call(self, stop: Callable[[], None]) -> None:
        try:
            stop()
        except Exception as exc:  # noqa: BLE001 — остановка не должна ронять ни runner, ни решатель
            if not self._stop_failed:
                self._stop_failed = True
                log.warning("остановка решателя не удалась: %s", type(exc).__name__)

    def __repr__(self) -> str:
        return f"CancelToken(set={self._event.is_set()}, attached={self._stop is not None})"
