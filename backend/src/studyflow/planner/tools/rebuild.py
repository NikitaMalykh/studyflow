from __future__ import annotations

import asyncio
import time
from collections.abc import Callable
from datetime import datetime
from typing import Any

from studyflow.solver.problem import Problem, Solution, SolverRunner

from ...chat.sanitize import Neutralizer
from ...core.config import Settings
from .. import digest
from ..draft import ApplyResult, PlannerDraft
from .arguments import _frames, _input_hash, _safe_emit
from .common import BUILD_TOOL, ActivityCallback, CancelFlag, Rebuild, log

# перестроение


async def _solve(runner: SolverRunner, problem: Problem, wait: float) -> Solution:
    """Решить не дольше `wait` секунд; по истечении — `Solution(failed, "timeout")`, решение при этом остановлено.

    Внешняя отмена (`CancelledError`) проходит насквозь: `runner.solve` получает её и останавливает решатель.
    """
    scope = asyncio.timeout(wait)
    try:
        async with scope:
            return await runner.solve(problem)
    except TimeoutError:
        if scope.expired():
            return Solution(status="failed", failure="timeout")
        raise


def _summarize(
    status: str,
    result: ApplyResult | None,
    solution: Solution,
    draft: PlannerDraft,
    nz: Callable[[str], str],
    max_chars: int,
) -> dict[str, Any]:
    try:
        if result is None:
            if status == "cancelled":
                return {"status": "cancelled"}
            return {"status": "failed", "failure": solution.failure or "internal"}
        return digest.rebuild_summary(
            result,
            draft.tasks,
            timezone=draft.profile.timezone,
            neutralize=nz,
            max_chars=max_chars,
            events=draft.events,
        )
    except Exception as exc:  # noqa: BLE001 — итог для модели не должен ронять уже применённое перестроение
        log.error("итог перестроения не построен: %s\n%s", type(exc).__name__, _frames(exc))
        return {"status": status}


async def rebuild(
    draft: PlannerDraft,
    runner: SolverRunner,
    settings: Settings,
    *,
    now: datetime,
    turn_id: str | None,
    neutralize: Callable[[str], str] | None = None,
    on_activity: ActivityCallback | None = None,
    announce: bool = True,
    cancel: CancelFlag | None = None,
    max_chars: int = digest.SUMMARY_MAX_CHARS,
) -> Rebuild:
    """Перестроить расписание копии: `problem` → `runner.solve` (не дольше `solver_wait_max`) → `apply_solution`.

    Единственное место перестроения: через него идут правка внутри вызова, `build_schedule`, начало хода и страховка
    перед фиксацией. Ничего не бросает, кроме `CancelledError` (внешняя отмена: решатель остановлен, копия не менялась
    и остаётся грязной). Любое исключение решателя (`FakeRunner` бросает его, `ThreadRunner` отдаёт
    `Solution(failed, internal)`) и сборки условия становится `failed` / `internal`: правка уже в копии, и модель
    должна узнать, что она применена, а расписание — нет. В журнал идут тип исключения, кадры стека и `input_hash`.
    `announce` — парой `activity` с `tool="build_schedule"`; `build_schedule` как инструмент пару уже выдал сам.
    `max_chars` — предел длины итога для модели (остальное в ответе вызова вычтено заранее).
    """
    nz = neutralize if neutralize is not None else Neutralizer(settings.extra_control_tags)
    started = time.monotonic()
    if announce:
        _safe_emit(on_activity, BUILD_TOOL, "start", None)
    ok = False
    try:
        problem: Problem | None = None
        stopped = cancel is not None and cancel.is_set()  # ход уже остановлен: решение не начинаем
        if stopped:
            solution = Solution(status="failed", failure="cancelled")
        else:
            try:
                problem = draft.problem(now, settings)
                solution = await _solve(runner, problem, settings.solver_wait_max)
            except asyncio.CancelledError:
                raise
            except Exception as exc:  # noqa: BLE001
                log.error(
                    "перестроение: сбой %s; input_hash=%s\n%s", type(exc).__name__, _input_hash(problem), _frames(exc)
                )
                solution = Solution(status="failed", failure="internal")
        result: ApplyResult | None = None
        if problem is not None:
            try:
                result = draft.apply_solution(problem, solution, now=now, turn_id=turn_id)
            except Exception as exc:  # noqa: BLE001 — ошибка кода (устаревшее условие, не `Solution`)
                log.error(
                    "перестроение: результат не принят %s; input_hash=%s\n%s",
                    type(exc).__name__,
                    _input_hash(problem),
                    _frames(exc),
                )
                solution = Solution(status="failed", failure="internal")
        status = result.status if result is not None else ("cancelled" if stopped else "failed")
        summary = _summarize(status, result, solution, draft, nz, max_chars)
        seconds = time.monotonic() - started
        ok = status == "ok"
        log.info("перестроение: %s%s за %.2f с", status, f"/{solution.failure}" if solution.failure else "", seconds)
        return Rebuild(
            status=status,
            applied=result is not None,
            summary=summary,
            solution=solution,
            seconds=seconds,
            result=result,
        )
    finally:
        if announce:
            _safe_emit(on_activity, BUILD_TOOL, "end", ok)
