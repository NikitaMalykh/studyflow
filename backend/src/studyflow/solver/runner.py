from __future__ import annotations

import asyncio
import ctypes
import functools
import importlib
import logging
import sys
import threading
import time
import traceback
from collections.abc import Callable
from concurrent.futures import Future, ThreadPoolExecutor
from typing import TYPE_CHECKING

from .cancel import CancelToken, SolveCancelled
from .problem import Problem, Solution

if TYPE_CHECKING:
    from studyflow.core.config import Settings

log = logging.getLogger(__name__)

PlanFn = Callable[[Problem, CancelToken], Solution]

STOP_INTERVAL = 0.05  # как часто повторять остановку отменённого решения, секунд
CLOSE_TIMEOUT = 5.0  # сколько `close()` ждёт, пока отменённые решения вернут потоки, секунд
STUCK_AFTER = 10.0  # через сколько секунд после отмены писать в журнал, что поток не вернулся


# вспомогательные функции


def default_plan(problem: Problem, token: CancelToken) -> Solution:
    """`solver.solve.plan`; импорт — при первом решении (или прогреве), а не при импорте этого модуля."""
    from .solve import plan

    return plan(problem, token)


def warm_up() -> None:
    """Прогрев: импорт `ortools` (≈0,6 с, ≈85 МиБ) и модуля `solve`, чтобы первое решение не платило за него.

    Модуль `solve` пишется отдельным пакетом; пока его нет, это не ошибка прогрева. Пробное решение
    не нужно: замер показал, что первое решение крошечной модели после импорта занимает ≈1 мс.
    """
    importlib.import_module("ortools.sat.python.cp_model")
    try:
        importlib.import_module(".solve", __package__)
    except ModuleNotFoundError as exc:
        if exc.name != f"{__package__}.solve":
            raise


@functools.lru_cache(maxsize=1)
def _libc_malloc_trim():
    """Функция `malloc_trim` из glibc или `None` (не Linux, musl): тогда возврат памяти молча пропускается."""
    if not sys.platform.startswith("linux"):
        return None
    try:
        function = ctypes.CDLL("libc.so.6").malloc_trim
    except (OSError, AttributeError):
        return None
    function.argtypes = [ctypes.c_size_t]
    function.restype = ctypes.c_int
    return function


def malloc_trim() -> None:
    """Вернуть ОС свободную память кучи: `malloc_trim(0)` из glibc; без glibc — ничего не делает."""
    function = _libc_malloc_trim()
    if function is not None:
        function(0)


def _input_hash(problem: Problem | None) -> str:
    try:
        return problem.input_hash()  # type: ignore[union-attr]
    except Exception:  # noqa: BLE001 — журнал не должен падать из-за хэша
        return "?"


def _frames(exc: BaseException, depth: int = 4) -> str:
    """Тип исключения и кадры стека без его текста.

    Текст исключения несёт значения (`KeyError: 'Физика'`, `Invalid literal for Fraction: '…'`), то есть
    данные пользователя (security-resources/A9), поэтому в журнал он не попадает. Цепочку причин
    (`__cause__`, `__context__`) пишем так же, не глубже `depth` исключений.
    """
    parts: list[str] = []
    seen: set[int] = set()
    current: BaseException | None = exc
    while current is not None and id(current) not in seen and len(parts) < depth:
        seen.add(id(current))
        kind = type(current)
        parts.append(f"{kind.__module__}.{kind.__qualname__}\n{''.join(traceback.format_tb(current.__traceback__))}")
        current = current.__cause__ or current.__context__
    return "\n— вызвано —\n".join(parts)


def _failed(failure: str, **stats: str) -> Solution:
    return Solution(status="failed", failure=failure, stats=stats)


# задание


class _Job:
    """Одно решение: условие, его токен и состояние. Состояние меняют только под `ThreadRunner._lock`.

    `state`: `queued` (ждёт поток) → `running` (поток взял) → `done`; либо `queued` → `dropped`
    (снято до старта, `plan_fn` не вызывалась).
    """

    __slots__ = ("cancelled_at", "future", "problem", "started", "state", "submitted", "token", "waiter", "warned")

    def __init__(self, problem: Problem) -> None:
        self.problem: Problem | None = problem
        self.token = CancelToken()
        self.future: Future[Solution] | None = None  # из пула потоков
        self.waiter: asyncio.Future[Solution] | None = None  # то, чего ждёт `solve()`
        self.state = "queued"
        self.submitted = time.monotonic()
        self.started: float | None = None
        self.cancelled_at: float | None = None  # когда ожидающую корутину отменили
        self.warned = False  # предупреждение «поток не вернулся» пишем один раз


# раннер


class ThreadRunner:
    """`SolverRunner` на выделенном пуле потоков. Создаётся один на сервис и закрывается при остановке.

    * `concurrency` — размер пула и число одновременных решений (`SOLVER_CONCURRENCY`);
    * `plan_fn(problem, token) -> Solution` — решатель; по умолчанию лениво импортируемый
      `solver.solve.plan`, в тестах подставляется поддельный;
    * `warmup` — функция прогрева для `prewarm()` (`None` — прогрева нет);
    * `trim` — возврат памяти после каждого решения (`None` — не возвращать);
    * `stop_interval` — период повторной остановки отменённого решения;
    * `close_timeout` — сколько `close()` ждёт потоки отменённых решений;
    * `stuck_after` — через сколько секунд после отмены предупредить о незавершённом потоке.

    Конструктор не запускает ни потоков, ни прогрева и не требует цикла событий; потоки пула
    создаются при первом решении.
    """

    def __init__(
        self,
        concurrency: int = 2,
        *,
        plan_fn: PlanFn | None = None,
        warmup: Callable[[], None] | None = warm_up,
        trim: Callable[[], None] | None = malloc_trim,
        stop_interval: float = STOP_INTERVAL,
        close_timeout: float = CLOSE_TIMEOUT,
        stuck_after: float = STUCK_AFTER,
    ) -> None:
        if concurrency < 1:
            raise ValueError(f"concurrency должно быть не меньше 1, получено {concurrency}")
        self._plan_fn: PlanFn = plan_fn or default_plan
        self._warmup = warmup
        self._trim = trim
        self._stop_interval = stop_interval
        self._close_timeout = close_timeout
        self._stuck_after = stuck_after
        self._pool = ThreadPoolExecutor(max_workers=concurrency, thread_name_prefix="solver")
        self._lock = threading.Lock()  # счётчики, `_jobs` и `_Job.state`; под замком ничего не вызывается
        self._queued = 0
        self._running = 0
        self._jobs: set[_Job] = set()  # задания в очереди и в потоках
        self._closed = False
        self._zombies: set[_Job] = set()  # отменённые, но ещё идущие в потоке (только из цикла событий)
        self._ticker: asyncio.TimerHandle | None = None
        self._loop: asyncio.AbstractEventLoop | None = None
        self._warm_thread: threading.Thread | None = None

    @classmethod
    def from_settings(cls, settings: Settings, plan_fn: PlanFn | None = None) -> ThreadRunner:
        """Раннер с размером пула `solver_concurrency`; остальное — по умолчанию."""
        return cls(settings.solver_concurrency, plan_fn=plan_fn)

    # SolverRunner

    async def solve(self, problem: Problem) -> Solution:
        """Решить условие в потоке пула.

        Возвращает результат `plan_fn`; её исключение превращается в `failed` / `internal`.
        Отмена (`CancelledError`) останавливает решение и пробрасывается сразу, не дожидаясь потока.
        После `close()` бросает `RuntimeError`.
        """
        if self._closed:
            raise RuntimeError("решатель остановлен")
        loop = asyncio.get_running_loop()
        job = _Job(problem)
        with self._lock:
            self._queued += 1
            self._jobs.add(job)
        try:
            job.future = self._pool.submit(self._work, job)
        except BaseException:
            self._drop(job)
            raise
        job.future.add_done_callback(functools.partial(self._on_done, job))
        job.waiter = asyncio.wrap_future(job.future, loop=loop)
        try:
            return await job.waiter
        except asyncio.CancelledError:
            self._abandon(job)
            raise

    def stats(self) -> dict[str, int]:
        """`{"running": n, "queued": n}`: потоки, занятые решениями (в том числе отменёнными, но не вернувшимися), и очередь."""
        with self._lock:
            return {"running": self._running, "queued": self._queued}

    async def close(self) -> None:
        """Остановить пул: отменить всё и дождаться потоков, но не дольше `close_timeout`.

        Новые `solve()` отклоняются. Ожидающие `solve()` получают `CancelledError`, как при «Стоп»;
        очередь снимается без запуска, токены идущих решений взводятся, и остановка повторяется,
        пока потоки не вернутся или не истечёт время. Потоки, не успевшие вернуться, остаются
        в фоне (убить поток нельзя), о них пишется предупреждение; пул закрывается без ожидания.
        Повторный вызов безопасен.
        """
        self._closed = True
        with self._lock:
            jobs = list(self._jobs)
        now = time.monotonic()
        for job in jobs:
            if job.cancelled_at is None:
                job.cancelled_at = now
            job.token.set()
            if job.waiter is not None:
                job.waiter.cancel()  # ожидающая solve() получит CancelledError и сама дожмёт остановку
            if job.future is not None:
                job.future.cancel()  # ещё не взятое потоком не запустится
        loop = asyncio.get_running_loop()
        deadline = loop.time() + self._close_timeout
        alive = self._alive_jobs()
        while alive and loop.time() < deadline:
            for job in alive:
                job.token.stop_again()
            await asyncio.sleep(min(self._stop_interval, max(0.0, deadline - loop.time())))
            alive = self._alive_jobs()
        if self._ticker is not None:
            self._ticker.cancel()
            self._ticker = None
        self._zombies.clear()
        if alive:
            log.warning(
                "остановка решателя: не вернулись потоки (%d) за %.1f с; они остаются в фоне", len(alive), self._close_timeout
            )
        self._pool.shutdown(wait=not alive, cancel_futures=True)

    # прогрев

    def prewarm(self) -> None:
        """Запустить прогрев в фоновом потоке и сразу вернуться (цикл событий не блокируется).

        Повторный вызов, вызов без функции прогрева и вызов после `close()` ничего не делают.
        Сбой прогрева — не ошибка: первое решение само импортирует всё, что нужно.
        """
        with self._lock:
            if self._warmup is None or self._warm_thread is not None or self._closed:
                return
            thread = threading.Thread(target=self._run_warmup, name="solver-warmup", daemon=True)
            self._warm_thread = thread
        thread.start()

    def _run_warmup(self) -> None:
        started = time.monotonic()
        try:
            self._warmup()  # type: ignore[misc]
        except Exception as exc:  # noqa: BLE001 — сбой прогрева не фатален
            log.warning("прогрев решателя не удался (%s: %s); первое решение импортирует всё само", type(exc).__name__, exc)
        else:
            log.info("прогрев решателя завершён за %.2f с", time.monotonic() - started)

    # поток пула

    def _work(self, job: _Job) -> Solution:
        """Тело задания: выполняется в потоке пула."""
        with self._lock:
            job.state = "running"
            job.started = time.monotonic()
            self._queued -= 1
            self._running += 1
        try:
            if job.token.is_set():  # отмена пришла, пока поток брал задание: решать незачем
                return _failed("cancelled")
            try:
                return self._call_plan(job)
            finally:
                self._release_memory()  # только после настоящего решения, при любом его исходе
        finally:
            self._finish(job)

    def _call_plan(self, job: _Job) -> Solution:
        problem = job.problem
        started = time.monotonic()
        try:
            result = self._plan_fn(problem, job.token)  # type: ignore[arg-type]
        except SolveCancelled:  # plan должна ловить её сама; это страховка
            result = _failed("cancelled")
        except Exception as exc:  # noqa: BLE001 — любое исключение решателя становится failed / internal
            log.error(
                "решатель: необработанное исключение %s; input_hash=%s\n%s",
                type(exc).__name__,
                _input_hash(problem),
                _frames(exc),
            )
            result = _failed("internal", error=type(exc).__name__)
        else:
            if not isinstance(result, Solution):
                log.error("решатель вернул %s вместо Solution; input_hash=%s", type(result).__name__, _input_hash(problem))
                result = _failed("internal", error="not_a_solution")
        finally:
            job.token.detach()  # подключённая остановка ссылается на решатель: не держим его
        waited = (job.started or started) - job.submitted
        log.info(
            "решение: %s%s, в очереди %.2f с, расчёт %.2f с",
            result.status,
            f"/{result.failure}" if result.failure else "",
            waited,
            time.monotonic() - started,
        )
        return result

    def _release_memory(self) -> None:
        if self._trim is None:
            return
        try:
            self._trim()
        except Exception as exc:  # noqa: BLE001 — сбой возврата памяти не должен ломать решение
            log.warning("возврат памяти ОС не удался: %s", type(exc).__name__)

    def _finish(self, job: _Job) -> None:
        with self._lock:
            job.state = "done"
            self._running -= 1
            self._jobs.discard(job)
        job.problem = None
        if job.cancelled_at is not None:
            lag = time.monotonic() - job.cancelled_at
            log.log(
                logging.WARNING if lag > 1.0 else logging.INFO,
                "отменённое решение остановилось через %.2f с после отмены",
                lag,
            )

    # учёт и отмена (цикл событий)

    def _on_done(self, job: _Job, future: Future[Solution]) -> None:
        """Вызывается в потоке, завершившем или отменившем `future`."""
        if future.cancelled():
            self._drop(job)

    def _drop(self, job: _Job) -> None:
        """Задание снято до старта: в очереди его больше нет, условие можно отпустить."""
        with self._lock:
            if job.state == "queued":
                job.state = "dropped"
                self._queued -= 1
            self._jobs.discard(job)
        job.problem = None

    def _alive_jobs(self) -> list[_Job]:
        with self._lock:
            jobs = list(self._jobs)
        return [job for job in jobs if job.future is not None and not job.future.done()]

    def _abandon(self, job: _Job) -> None:
        """Ожидающую корутину отменили: остановить решение, не ожидая поток."""
        if job.cancelled_at is None:
            job.cancelled_at = time.monotonic()
        job.token.set()  # решатель остановится сам; stop_search() вызовется сразу, если он уже подключён
        future = job.future
        if future is None or future.cancel():  # ещё в очереди: не стартует и слот не занимает
            return
        if not future.done():  # поток работает: дожимаем остановку, пока он не вернётся
            self._watch(job)

    def _watch(self, job: _Job) -> None:
        self._zombies.add(job)
        if self._ticker is None:
            self._loop = asyncio.get_running_loop()
            self._ticker = self._loop.call_later(self._stop_interval, self._tick)

    def _tick(self) -> None:
        """Повторить остановку всех отменённых решений, которые ещё идут (каждые ~50 мс)."""
        self._ticker = None
        now = time.monotonic()
        for job in list(self._zombies):
            future = job.future
            if future is None or future.done():
                self._zombies.discard(job)
                continue
            job.token.stop_again()
            if not job.warned and job.cancelled_at is not None and now - job.cancelled_at > self._stuck_after:
                job.warned = True
                log.warning(
                    "отменённое решение не остановилось за %.0f с: поток пула занят, место в пуле не освобождено",
                    now - job.cancelled_at,
                )
        if self._zombies and self._loop is not None and not self._closed:
            self._ticker = self._loop.call_later(self._stop_interval, self._tick)
