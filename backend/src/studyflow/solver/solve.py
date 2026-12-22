from __future__ import annotations

import datetime as dt
from typing import Any

from ortools.sat.python import cp_model

from studyflow.planner.lang import EvalState, expected_points, has_points, measure_rule
from studyflow.planner.model import ScheduleItem
from .cancel import CancelToken, SolveCancelled
from .compile import Compiled, CompileOptions, ModelRefused, compile_problem
from .explain import explain
from .normalize import normalize
from .problem import Problem, Solution, SolveParams, enabled_grading, format_points
from .verify import verify

_MINUTE = dt.timedelta(minutes=1)
_SOLVED = (cp_model.OPTIMAL, cp_model.FEASIBLE)
_FAILURES = {cp_model.INFEASIBLE: "infeasible", cp_model.MODEL_INVALID: "model_invalid"}


def plan(problem: Problem, cancel: CancelToken) -> Solution:
    """Расписание по условию: `ok` (возможно частичное) либо `failed` с кодом из `FAILURE_CODES`."""
    try:
        cancel.raise_if_set()
        return _plan(problem, cancel)
    except SolveCancelled:
        return Solution(status="failed", failure="cancelled")
    except ModelRefused as refusal:
        return Solution(status="failed", failure=refusal.code, stats=refusal.stats)


def _failed(code: str, stats: dict[str, Any]) -> Solution:
    return Solution(status="failed", failure=code, stats=stats)


def _plan(problem: Problem, cancel: CancelToken) -> Solution:
    compiled = compile_problem(problem, CompileOptions(), cancel=cancel)
    stats: dict[str, Any] = dict(compiled.stats)
    stats["seed"] = problem.params.seed
    stats["disabled_formulas"] = list(compiled.disabled_formulas)
    stats["disabled_rules"] = list(compiled.disabled_rules)
    prepared = compiled.prepared
    placed = []
    final: cp_model.CpSolver | None = None
    if compiled.trivial:
        stats.update({"phase1": "none", "phase2_state": "none", "time_capped": False, "gap_stopped": False})
    else:
        outcome = _optimize(problem, compiled, cancel, stats)
        if isinstance(outcome, Solution):
            return outcome
        placed, final = outcome
    grid = prepared.grid
    slots = normalize(
        placed,
        {window.idx: window.lo for window in prepared.windows},
        {window.idx: window.hi for window in prepared.windows},
        prepared.rank,
        {num: plan_of.task.deadline for num, plan_of in prepared.plans.items()},
    )
    items = tuple(ScheduleItem(task, grid.moment(start), grid.moment(end)) for task, start, end in slots)
    state = EvalState.from_model(problem.tasks, items, grid.tz)
    grading = enabled_grading(problem.grading, compiled.disabled_formulas)  # отключённая формула не учитывается: её предмет — как без формулы
    problem_points = expected_points(grading, state)
    if final is not None and compiled.points is not None:
        mismatch = _points_mismatch(problem, compiled, final, state)
        if mismatch is not None:
            stats["points_mismatch"] = mismatch
            return _failed("internal", stats)
    stats["terms"] = compiled.stats.get("terms", 0)
    del final, compiled
    cancel.raise_if_set()
    unscheduled = explain(prepared, items, cancel=cancel)
    solution = Solution(
        status="ok",
        items=items,
        unscheduled=unscheduled,
        late=_late(problem, items),
        soft_violations=_soft_violations(problem, state),
        points=format_points(problem_points) if has_points(grading, state) else None,
        horizon_start=grid.start,
        horizon_end=grid.end,
        stats=stats,
    )
    errors = verify(problem, solution)
    if errors:
        return _failed("verify_failed", {**stats, "verify": errors[:10], "verify_count": len(errors)})
    return solution


# фазы


def _solver(params: SolveParams, dtime: float, *, absolute_gap: float, relative_gap: float) -> cp_model.CpSolver:
    solver = cp_model.CpSolver()
    options = solver.parameters
    options.num_workers = params.workers
    options.random_seed = params.seed
    options.max_deterministic_time = dtime
    options.max_time_in_seconds = params.wall_max
    options.absolute_gap_limit = absolute_gap
    options.relative_gap_limit = relative_gap
    options.log_search_progress = False
    return solver


def _run(model: cp_model.CpModel, solver: cp_model.CpSolver, cancel: CancelToken) -> Any:
    """Одна фаза: `solve` с подключённой остановкой; отмена проверяется до и после, раньше разбора `UNKNOWN`."""
    cancel.raise_if_set()
    cancel.attach(solver.stop_search)
    try:
        cancel.raise_if_set()
        try:
            status = solver.solve(model)
        except IndexError:  # ortools 9.15: «absl::btree_map::at» из предрешения при подсказке на всю модель; без подсказки решается
            model.clear_hints()
            status = solver.solve(model)
    finally:
        cancel.detach()
    cancel.raise_if_set()
    return status


def _hint_empty(model: cp_model.CpModel, compiled: Compiled, params: SolveParams, dtime: float, cancel: CancelToken) -> None:
    """Полная подсказка «ни одна задача не стоит»: решение модели при допущениях `x = 0` (все вспомогательные
    переменные получают значения — частичная подсказка из одних `x`, `p`, `z` решатель не достраивал); не нашлось —
    подсказка частичная, как раньше."""
    model.clear_hints()
    lits = [compiled.x[num] for num in sorted(compiled.x) if isinstance(compiled.x[num], cp_model.IntVar)]
    model.add_assumptions([lit.Not() for lit in lits])
    probe = _solver(params, dtime, absolute_gap=0.0, relative_gap=1.0)  # любое допустимое решение, оптимум не нужен
    try:
        status = _run(model, probe, cancel)
    finally:
        model.clear_assumptions()
    if status in _SOLVED:
        solution = list(probe.response_proto.solution)
        model.proto.solution_hint.vars.extend(range(len(solution)))
        model.proto.solution_hint.values.extend(solution)
        return
    hinted: set[int] = set()
    for num in sorted(compiled.x):
        for var in (compiled.x[num], *(cand.p for cand in compiled.cands[num]), *(cand.z for cand in compiled.cands[num])):
            if isinstance(var, cp_model.IntVar) and var.index not in hinted:
                hinted.add(var.index)
                model.add_hint(var, 0)


def _phase(solver: cp_model.CpSolver, status: Any, limit: float) -> dict[str, Any]:
    """Итог фазы для статистики: только воспроизводимое (статус, детерминированное время, лимит) — без часов стены."""
    return {"status": solver.status_name(status), "dtime": round(solver.response_proto.deterministic_time, 3), "limit": round(limit, 3)}


def _capped(solver: cp_model.CpSolver, status: Any, wall_max: float) -> bool:
    """Остановка по часам, а не по детерминированному лимиту: `time_capped` — единственное, что связано с часами стены."""
    return bool(status != cp_model.OPTIMAL and solver.wall_time >= 0.98 * wall_max)


def _optimize(problem: Problem, compiled: Compiled, cancel: CancelToken, stats: dict[str, Any]) -> tuple[list, cp_model.CpSolver] | Solution:
    params = problem.params
    model = compiled.model
    primary, secondary, scale = compiled.primary, compiled.secondary, compiled.objective
    assert primary is not None and secondary is not None
    cancel.raise_if_set()  # сборка могла идти долго: до проверки модели и создания решателя
    dtime1 = min(max(0.5 + compiled.prepared.candidates / 1200, params.dtime_min), params.dtime_max)
    dtime2 = dtime1 / 2
    invalid = model.validate()
    if invalid:
        stats["validate"] = invalid[:200]
        return _failed("model_invalid", stats)
    model.maximize(primary.expr())
    first = _solver(params, dtime1, absolute_gap=float(scale["gap"]), relative_gap=0.0)
    status = _run(model, first, cancel)
    if status == cp_model.UNKNOWN and compiled.x:
        # За лимит не найдено ни одного решения, хотя пустое расписание допустимо всегда: поиск без подсказки к нему не приходит
        # (измерено: 9 задач, сетка 5 минут, лимит 1,0 — UNKNOWN; с подсказкой «ничего не стоит» — OPTIMAL за 0,6 с).
        stats["empty_hint"] = True
        _hint_empty(model, compiled, params, dtime1 / 10, cancel)
        first = _solver(params, dtime1, absolute_gap=float(scale["gap"]), relative_gap=0.0)
        status = _run(model, first, cancel)
        if status == cp_model.FEASIBLE and not any(first.boolean_value(lit) for lit in compiled.x.values()):
            status = cp_model.UNKNOWN  # дошли лишь до подсказки: «ничего не стоит» — не результат, прежнее расписание остаётся
    stats["phase1"] = _phase(first, status, dtime1)
    stats["time_capped"] = _capped(first, status, params.wall_max)
    if status not in _SOLVED:
        return _failed(_FAILURES.get(status, "no_solution"), stats)
    best = primary.value(first)
    stats["primary"] = best
    stats["gap_stopped"] = status == cp_model.OPTIMAL and first.best_objective_bound - first.objective_value > 0.5
    placed, final = compiled.placed(first), first
    stats["phase2_state"] = "none"
    if len(secondary):
        model.add(primary.expr() >= best)
        model.clear_hints()
        solution = list(first.response_proto.solution)
        model.proto.solution_hint.vars.extend(range(len(solution)))
        model.proto.solution_hint.values.extend(solution)
        model.minimize(secondary.expr())
        stats["phase2_state"] = "skipped"
        if not model.validate():
            second = _solver(params, dtime2, absolute_gap=0.0, relative_gap=params.gap)
            try:
                status = _run(model, second, cancel)
            except IndexError:  # и без подсказки не решилась: вторая фаза необязательна, остаётся решение первой
                status = cp_model.UNKNOWN
                stats["phase2"] = {"status": "UNKNOWN", "dtime": 0.0, "limit": round(dtime2, 3)}  # у решателя, не вернувшего ответ, статистики нет
            else:
                stats["phase2"] = _phase(second, status, dtime2)
                stats["time_capped"] = stats["time_capped"] or _capped(second, status, params.wall_max)
            if status in _SOLVED:
                stats["phase2_state"] = "ok"
                total = secondary.value(second)
                stats["secondary"], stats["idle"] = divmod(total, scale["secondary_scale"])
                placed, final = compiled.placed(second), second
    return placed, final


# итог по готовому расписанию


def _points_mismatch(problem: Problem, compiled: Compiled, solver: cp_model.CpSolver, state: EvalState) -> dict[str, Any] | None:
    """Баллы модели против вычислителя по итоговому расписанию: расхождение — внутренняя ошибка сборки."""
    assert compiled.points is not None
    den = compiled.objective["den"]
    model_numerator = compiled.points.value(solver)
    expected = expected_points(enabled_grading(problem.grading, compiled.disabled_formulas), state)
    if expected * den == model_numerator:
        return None
    return {"model": model_numerator, "den": den, "expected": str(expected)}


def _late(problem: Problem, items: tuple[ScheduleItem, ...]) -> tuple[tuple[int, int], ...]:
    last: dict[int, dt.datetime] = {}
    for item in items:
        last[item.task] = max(last.get(item.task, item.end), item.end)
    out = []
    for task in problem.tasks:
        if task.status != "active" or not task.late_allowed or task.deadline is None or task.num not in last:
            continue
        if last[task.num] > task.deadline:
            out.append((task.num, -((task.deadline - last[task.num]) // _MINUTE)))  # вверх до целой минуты
    return tuple(out)


def _soft_violations(problem: Problem, state: EvalState) -> tuple[tuple[int, int | None], ...]:
    out: list[tuple[int, int | None]] = []
    for rule in problem.rules:
        if rule.hard:
            continue
        measure = measure_rule(rule.spec, state, grid_minutes=problem.grid_minutes)
        if measure.violated:
            out.append((rule.num, measure.amount if measure.unit == "min" else None))
    return tuple(out)
