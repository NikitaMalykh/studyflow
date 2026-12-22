from __future__ import annotations

import bisect
import datetime as dt
import math
from collections import defaultdict, deque
from collections.abc import Callable, Iterable, Mapping, Sequence
from dataclasses import dataclass, field, replace
from fractions import Fraction
from typing import Any, Final, Literal

from ortools.sat.python import cp_model

from studyflow.planner.calendar import (
    CalendarError,
    Grid,
    Window,
    check_windows,
    free_windows,
    horizon_days,
    make_grid,
    wall_moment,
)
from studyflow.planner.frozen import frozen_mapping
from studyflow.planner.lang import (
    BoundsEnv,
    BoundsError,
    Scope,
    day_ok,
    grading_bounds,
    has_time_of_day,
    iter_static_rules,
    objective_scale,
    select_tasks,
    static_order_edges,
    time_window,
    tree_bounds,
    walk,
)
from studyflow.planner.lang.scalars import parse_number, parse_stamp, parse_task_id
from studyflow.planner.limits import CANDIDATES_SHRINK, OBJECTIVE_LIMIT
from studyflow.planner.model import ScheduleItem, Task
from studyflow.planner.values import get_zone
from .cancel import CancelToken
from .expr import Budget, ExprCompiler, ModelTooLarge, Num
from .normalize import Placed
from .problem import Problem, effective_session_bounds, remaining_slots

STATIC_OPS: Final = ("no_work", "only_work", "pin")  # применяются отсевом кандидатов, пока правило жёсткое и верхнего уровня


# отказ сборки


class ModelRefused(Exception):
    """Сборка прервана: условие нарушает предпосылки компилятора или модель слишком велика.

    `code` — код `Solution.failure` (`invalid_problem` или `model_too_large`); `stats` — JSON без текстов
    пользователя (числа и номера). `plan` превращает исключение в `Solution(status="failed")`.
    """

    def __init__(self, code: str, message: str, stats: Mapping[str, Any] | None = None) -> None:
        super().__init__(message)
        self.code = code
        self.stats: dict[str, Any] = dict(stats or {})


# результат подготовки


@dataclass(frozen=True, slots=True)
class Piece:
    """Кусок окна, доступный задаче: слоты `[lo, hi)` внутри окна `window` суток `day`; `at` — закреплённое начало."""

    window: int
    day: int
    lo: int
    hi: int
    at: int | None = None

    @property
    def length(self) -> int:
        return self.hi - self.lo


@dataclass(frozen=True, slots=True)
class TaskPlan:
    """Что известно о задаче до построения модели (чистая арифметика по сетке).

    * `remaining` — остаток в слотах; `smin`, `smax` — границы одной сессии (`effective_session_bounds`);
    * `lower`, `upper` — допустимые слоты начала и конца: «сейчас» и «не раньше» снизу, срок (у не опаздывающей) и
      горизонт сверху; `late_at` — срок в слотах у опаздывающей задачи (`late_allowed`, срок внутри горизонта), иначе `None`;
    * `pieces` — все куски; `longest` — длина самого длинного;
    * `cands` — куски, в которых помещается минимальная сессия; пусто, если задача не может стоять;
    * `capacity` — сколько слотов задача могла бы занять в кандидатах: Σ `min(smax, длина)` (считается и у задачи,
      которая не может стоять: объяснение `session_limits` называет её);
    * `reason` — почему не может стоять (`None` — может): `no_window` (нет ни одного куска), `pinned` (куски есть, но
      закрепление не оставляет начала: момент вне кусков, не на сетке, два разных), `too_long` (неделимая длиннее любого
      куска), `no_time` (кусков суммарно меньше остатка), `session_limits` (времени хватает, но границы сессий не дают
      набрать остаток), `dependency` (предшественник не может стоять; он назван в `blocked_by`).
    """

    task: Task
    remaining: int
    smin: int
    smax: int
    lower: int
    upper: int
    late_at: int | None
    pieces: tuple[Piece, ...]
    longest: int | None
    cands: tuple[Piece, ...]
    capacity: int
    reason: str | None = None
    blocked_by: tuple[int, ...] = ()

    @property
    def num(self) -> int:
        return self.task.num

    @property
    def can_stand(self) -> bool:
        return bool(self.cands)

    @property
    def free(self) -> int:
        """Сколько слотов свободно в кусках задачи: Σ длин (для объяснения «свободно / нужно»)."""
        return sum(piece.length for piece in self.pieces)


@dataclass(frozen=True, slots=True)
class Prepared:
    """Итог подготовки: всё, что нужно модели и объяснениям, без `ortools`.

    * `plans` — активные задачи с остатком (номер → `TaskPlan`); `done` — номера выполненных;
    * `dep_edges` — зависимости `(предшественник, задача)` между активными (выполненный предшественник условие
      удовлетворяет, ссылки на отсутствующие задачи отброшены молча); `order_edges` — жёсткие `order` верхнего уровня
      (только при `static_rules`); `rank` — глубина в графе порядка (источники — 0): по ней укладка упорядочивает окно;
    * `static_rules` — правила верхнего уровня применены отсевом (иначе всё идёт под литералами);
    * `pin_rules`, `cut_rules` — номера правил, закрепляющих задачу / отрезавших у неё время (для объяснений);
    * `candidates` — число кандидатов; `horizon_days` — суток в горизонте; `shrunk` — горизонт сокращён до минимального.
    """

    problem: Problem
    grid: Grid
    windows: tuple[Window, ...]
    plans: Mapping[int, TaskPlan]
    done: frozenset[int]
    dep_edges: tuple[tuple[int, int], ...]
    order_edges: tuple[tuple[int, int], ...]
    rank: Mapping[int, int]
    static_rules: bool
    pin_rules: Mapping[int, tuple[int, ...]]
    cut_rules: Mapping[int, tuple[int, ...]]
    candidates: int
    horizon_days: int
    shrunk: bool

    def stats(self) -> dict[str, Any]:
        """Размеры подготовки для `Solution.stats`."""
        return {
            "tasks": len(self.plans),
            "done_tasks": len(self.done),
            "standing_tasks": sum(1 for plan in self.plans.values() if plan.can_stand),
            "windows": len(self.windows),
            "candidates": self.candidates,
            "horizon_days": self.horizon_days,
            "horizon_shrunk": self.shrunk,
        }


class _Overflow(Exception):
    """Кандидатов больше предела: счёт прерван, как только предел превышен (память и время не растут)."""

    def __init__(self, count: int) -> None:
        super().__init__(count)
        self.count = count


@dataclass(frozen=True, slots=True)
class _Static:
    """Жёсткое правило верхнего уровня, режущее куски: `no_work`, `only_work` или `pin`."""

    rule: int
    op: str
    node: Mapping[str, Any]
    selected: frozenset[int]
    at: int | None = None  # pin: слот закрепления; `None` — такого начала не бывает (пропуск часов, не на сетке)


# подготовка


def _pin_slot(grid: Grid, node: Mapping[str, Any]) -> int | None:
    """Слот закрепления `pin.start` (местное время профиля): первое вхождение, на сетке; `None` — начала нет.

    Те же правила, что у `verify`: несуществующее местное время (пропуск при переводе часов) и время не на сетке
    закрепить нельзя — кусков у задачи нет.
    """
    day, minutes = parse_stamp(node["start"])
    moment = wall_moment(grid.tz, day, minutes)
    local = moment.astimezone(grid.tz)
    if local.date() != day or local.hour * 60 + local.minute != minutes:
        return None
    slot = grid.slot_floor(moment)
    return slot if grid.moment(slot) == moment else None


def _collect_statics(problem: Problem, grid: Grid) -> tuple[_Static, ...]:
    found: list[_Static] = []
    for rule in problem.rules:
        if not rule.hard:
            continue
        for node in iter_static_rules(rule.spec):
            op = node.get("op")
            if op in ("no_work", "only_work"):
                chosen = frozenset(task.num for task in select_tasks(problem.tasks, node.get("tasks")))
                found.append(_Static(rule.num, op, node, chosen))
            elif op == "pin":
                found.append(_Static(rule.num, op, node, frozenset({parse_task_id(node["task"])}), _pin_slot(grid, node)))
    return tuple(found)


def _collect_slices(problem: Problem) -> tuple[tuple[str, Mapping[str, Any], tuple[int, int], frozenset[int]], ...]:
    """Все срезы времени суток правил (`no_work` / `only_work` с `time_from` / `time_to`, на любой глубине):
    `(op, узел, время, отобранные задачи)` — по их границам режутся куски делимых задач (`_Preparer._split`)."""
    found = []
    for rule in problem.rules:
        for _, node in walk(rule.spec):
            if node.get("op") in ("no_work", "only_work") and (timed := time_window(node)) is not None:
                chosen = frozenset(task.num for task in select_tasks(problem.tasks, node.get("tasks")))
                found.append((node["op"], node, timed, chosen))
    return tuple(found)


def _find_cycle(nodes: Iterable[int], edges: Iterable[tuple[int, int]]) -> list[int] | None:
    """Цикл `[a, b, …, a]` в графе `edges` или `None`; обход устойчив (по возрастанию номеров)."""
    following: dict[int, list[int]] = defaultdict(list)
    for first, then in sorted(set(edges)):
        following[first].append(then)
    colour: dict[int, int] = {}
    for start in sorted(nodes):
        if start in colour:
            continue
        colour[start] = 1
        path = [start]
        cursors = [iter(following[start])]
        while cursors:
            for nxt in cursors[-1]:
                state = colour.get(nxt, 0)
                if state == 1:
                    return [*path[path.index(nxt) :], nxt]
                if state == 0:
                    colour[nxt] = 1
                    path.append(nxt)
                    cursors.append(iter(following[nxt]))
                    break
            else:
                colour[path.pop()] = 2
                cursors.pop()
    return None


def _ranks(nodes: Iterable[int], edges: Iterable[tuple[int, int]]) -> dict[int, int]:
    """Глубина в графе порядка: источники — 0, у остальных — на 1 больше наибольшей глубины предшественников."""
    nodes = sorted(nodes)
    incoming: dict[int, int] = {num: 0 for num in nodes}
    following: dict[int, list[int]] = defaultdict(list)
    for first, then in sorted(set(edges)):
        following[first].append(then)
        incoming[then] += 1
    rank = {num: 0 for num in nodes}
    queue = deque(num for num in nodes if incoming[num] == 0)
    while queue:
        current = queue.popleft()
        for then in following[current]:
            rank[then] = max(rank[then], rank[current] + 1)
            incoming[then] -= 1
            if incoming[then] == 0:
                queue.append(then)
    return rank


class _Preparer:
    """Одна попытка подготовки на заданном горизонте (`days` суток) с пределом числа кандидатов."""

    def __init__(
        self,
        problem: Problem,
        days: int,
        *,
        limit: int,
        static_rules: bool,
        focus: int | None,
        cancel: CancelToken | None,
    ) -> None:
        self.problem = problem
        self.limit = limit
        self.static_rules = static_rules
        self.focus = focus
        self.cancel = cancel
        try:
            self.grid = make_grid(problem.now, problem.timezone, days, problem.grid_minutes)
            self.windows = tuple(free_windows(self.grid, problem.work_hours, problem.events))
            check_windows(self.windows, self.grid)
        except (CalendarError, OverflowError) as exc:
            raise ModelRefused("invalid_problem", "календарь не строится из условия", {"calendar_error": type(exc).__name__}) from None
        self.win_hi = [window.hi for window in self.windows]
        self.statics = _collect_statics(problem, self.grid) if static_rules else ()
        self.slices = _collect_slices(problem)
        self._spans: dict[tuple[int, int, int, bool], tuple[int, int]] = {}
        self.count = 0

    # куски
    def _span(self, day: int, window: tuple[int, int], *, inward: bool) -> tuple[int, int]:
        key = (day, window[0], window[1], inward)
        cached = self._spans.get(key)
        if cached is None:
            cached = self._spans[key] = self.grid.span_slots(day, window[0], window[1], inward=inward)
        return cached

    def _base(self, lower: int, upper: int) -> list[Piece]:
        out: list[Piece] = []
        for window in self.windows[bisect.bisect_right(self.win_hi, lower) :]:
            if window.lo >= upper:
                break
            lo, hi = max(window.lo, lower), min(window.hi, upper)
            if hi > lo:
                out.append(Piece(window.idx, window.day, lo, hi))
        return out

    def _cut(self, pieces: list[Piece], static: _Static) -> list[Piece]:
        node = static.node
        timed = time_window(node)
        out: list[Piece] = []
        for piece in pieces:
            local = self.grid.dates[piece.day]
            if static.op == "no_work":
                if not day_ok(node, local):
                    out.append(piece)
                elif timed is not None:
                    lo, hi = self._span(piece.day, timed, inward=False)
                    if hi <= lo or hi <= piece.lo or lo >= piece.hi:
                        out.append(piece)
                        continue
                    if lo > piece.lo:
                        out.append(replace(piece, hi=lo))
                    if hi < piece.hi:
                        out.append(replace(piece, lo=hi))
            elif day_ok(node, local):  # only_work
                if timed is None:
                    out.append(piece)
                else:
                    lo, hi = self._span(piece.day, timed, inward=True)
                    lo, hi = max(lo, piece.lo), min(hi, piece.hi)
                    if hi > lo:
                        out.append(replace(piece, lo=lo, hi=hi))
        return out

    def _split(self, pieces: list[Piece], num: int) -> list[Piece]:
        """Куски делимой задачи, разрезанные по границам всех срезов времени суток, где она отобрана (и под `if` /
        `any_of`): так срез под литералом запрещает кусок целиком, а сессии по обе его стороны лежат в разных кусках."""
        out: list[Piece] = []
        for piece in pieces:
            local = self.grid.dates[piece.day]
            points: set[int] = set()
            for op, node, timed, selected in self.slices:
                if num in selected and day_ok(node, local):
                    lo, hi = self._span(piece.day, timed, inward=op == "only_work")
                    if hi > lo:
                        points.update(point for point in (lo, hi) if piece.lo < point < piece.hi)
            lo = piece.lo
            for point in sorted(points):
                out.append(replace(piece, lo=lo, hi=point))
                lo = point
            out.append(replace(piece, lo=lo))
        return out

    @staticmethod
    def _pin_cut(pieces: list[Piece], static: _Static) -> list[Piece]:
        """Закрепление режет куски так же, как у `verify`: остаётся только кусок с моментом закрепления, от него до конца куска."""
        at = static.at
        if at is None:
            return []
        return [replace(piece, lo=at) for piece in pieces if piece.lo <= at < piece.hi]

    # задача
    def plan_of(self, task: Task) -> tuple[TaskPlan, list[int], list[int]]:
        """План задачи, а также номера закрепляющих и режущих правил."""
        grid = self.grid
        horizon = grid.horizon
        lower = grid.now_slot
        if task.not_before is not None:
            lower = max(lower, grid.slot_ceil(task.not_before))
        upper, late_at = horizon, None
        if task.deadline is not None:
            deadline = grid.slot_floor(task.deadline)
            if task.late_allowed:
                late_at = deadline if deadline < horizon else None
            else:
                upper = min(horizon, deadline)
        pieces = self._base(lower, upper)
        pins: list[int] = []
        cuts: list[int] = []
        mine = [static for static in self.statics if task.num in static.selected]
        for static in mine:  # в порядке правил, как у `verify`: порядок влияет на куски (срез после закрепления делит его кусок)
            before = sum(piece.length for piece in pieces)
            if static.op == "pin":
                pieces = self._pin_cut(pieces, static)
                if static.rule not in pins:
                    pins.append(static.rule)
                continue
            pieces = self._cut(pieces, static)
            if sum(piece.length for piece in pieces) < before and static.rule not in cuts:
                cuts.append(static.rule)
        if task.splittable:
            pieces = self._split(pieces, task.num)
        usable = pieces  # куски, в которых задача может стоять: у закреплённой — только начинающийся ровно в закреплённый момент
        moments = {static.at for static in mine if static.op == "pin"}
        if moments:
            (at, *rest) = moments
            usable = [replace(piece, at=at) for piece in pieces if piece.lo == at] if at is not None and not rest else []
        remaining = remaining_slots(task, grid.step_min)
        longest = max((piece.length for piece in pieces), default=None)
        if task.splittable:
            smin, smax = effective_session_bounds(task, remaining, longest, grid_minutes=grid.step_min)
        else:
            smin = smax = remaining
        cands = tuple(piece for piece in usable if piece.length >= smin)
        capacity = sum(min(smax, piece.length) for piece in cands)
        reason = None
        if not pieces:
            reason = "no_window"
        elif not usable:
            reason = "pinned"  # куски есть, но закрепление (или два разных закрепления) не оставляет места для начала
        elif not cands:
            reason = "too_long"
        elif sum(piece.length for piece in usable) < remaining:
            reason = "no_time"
        elif task.splittable and capacity < remaining:
            reason = "session_limits"
        if reason is not None:
            cands = ()
        plan = TaskPlan(
            task=task, remaining=remaining, smin=smin, smax=smax, lower=lower, upper=upper, late_at=late_at,
            pieces=tuple(pieces), longest=longest, cands=cands, capacity=capacity, reason=reason,
        )  # fmt: skip
        return plan, pins, sorted(cuts)

    def run(self) -> Prepared:
        problem = self.problem
        grid = self.grid
        tasks = {task.num: task for task in problem.tasks}
        active = [task for task in problem.tasks if task.status == "active"]
        for task in active:
            if remaining_slots(task, grid.step_min) == 0:
                raise ModelRefused("invalid_problem", "активная задача без остатка работы", {"task": task.num, "reason": "no_remaining"})
        live = {task.num for task in active}
        dep_edges = sorted({(dep, task.num) for task in active for dep in task.depends_on if dep in live})
        order_edges: list[tuple[int, int]] = []
        if self.static_rules:
            for rule in problem.rules:
                if rule.hard:
                    order_edges.extend((a, b) for a, b in static_order_edges(rule.spec) if a in live and b in live and a != b)
        order_edges = sorted(set(order_edges) - set(dep_edges))
        cycle = _find_cycle(live, [*dep_edges, *order_edges])
        if cycle is not None:
            raise ModelRefused("invalid_problem", "цикл в графе порядка", {"cycle": cycle})
        rank = _ranks(live, [*dep_edges, *order_edges])
        wanted = sorted(live)
        if self.focus is not None:
            wanted = sorted(self._ancestors(self.focus, dep_edges) & live)
        plans: dict[int, TaskPlan] = {}
        pin_rules: dict[int, tuple[int, ...]] = {}
        cut_rules: dict[int, tuple[int, ...]] = {}
        for num in wanted:
            if self.cancel is not None:
                self.cancel.raise_if_set()
            plan, pins, cuts = self.plan_of(tasks[num])
            self.count += len(plan.cands)
            if self.count > self.limit:
                raise _Overflow(self.count)
            plans[num] = plan
            if pins:
                pin_rules[num] = tuple(pins)
            if cuts:
                cut_rules[num] = tuple(cuts)
        preds: dict[int, list[int]] = defaultdict(list)
        for first, then in dep_edges:
            preds[then].append(first)
        for num in sorted(plans, key=lambda n: (rank[n], n)):  # предшественники раньше: блокировка идёт по цепочке
            plan = plans[num]
            bad = tuple(sorted(dep for dep in preds[num] if dep in plans and plans[dep].reason is not None))
            if plan.reason is None and bad:
                plans[num] = replace(plan, cands=(), reason="dependency", blocked_by=bad)
        done = frozenset(task.num for task in problem.tasks if task.status == "done")
        return Prepared(
            problem=problem, grid=grid, windows=self.windows, plans=frozen_mapping(plans), done=done,
            dep_edges=tuple(edge for edge in dep_edges if edge[0] in plans and edge[1] in plans),
            order_edges=tuple(edge for edge in order_edges if edge[0] in plans and edge[1] in plans),
            rank=frozen_mapping({num: rank[num] for num in plans}), static_rules=self.static_rules,
            pin_rules=frozen_mapping(pin_rules), cut_rules=frozen_mapping(cut_rules),
            candidates=sum(len(plan.cands) for plan in plans.values()), horizon_days=grid.days, shrunk=False,
        )  # fmt: skip

    @staticmethod
    def _ancestors(num: int, edges: Sequence[tuple[int, int]]) -> set[int]:
        """Задача и все её предшественники по зависимостям."""
        preds: dict[int, list[int]] = defaultdict(list)
        for first, then in edges:
            preds[then].append(first)
        found = {num}
        stack = [num]
        while stack:
            for dep in preds[stack.pop()]:
                if dep not in found:
                    found.add(dep)
                    stack.append(dep)
        return found


def prepare(
    problem: Problem,
    *,
    static_rules: bool = True,
    focus: int | None = None,
    days: int | None = None,
    cancel: CancelToken | None = None,
) -> Prepared:
    """Подготовка условия к сборке модели (чистый Python).

    * `static_rules=False` — правила пользователя не режут кандидатов (режим допущений для объяснений);
    * `focus=N` — только задача N и её предшественники по `depends_on` (подзадача объяснения);
    * `days` — горизонт в сутках (по умолчанию `calendar.horizon_days`); заданный, он не сокращается.

    Предел кандидатов: задачи × куски считаются до создания переменных и прерываются, как
    только предел превышен. Больше `min(CANDIDATES_SHRINK, params.max_candidates)` — горизонт сокращается до
    `horizon_days_min`, кандидаты строятся заново; всё ещё больше `params.max_candidates` — `ModelRefused("model_too_large")`.

    Бросает `ModelRefused("invalid_problem")` (цикл порядка, активная задача без остатка, календарь не строится из
    условия) и `SolveCancelled`.
    """
    params = problem.params
    try:
        full = horizon_days(problem.tasks, problem.now, get_zone(problem.timezone), problem.horizon_days_min, problem.horizon_days_max)
    except (CalendarError, ValueError, OverflowError) as exc:  # OverflowError: «сейчас» у предела дат (9999-12-31) при переводе в пояс
        raise ModelRefused("invalid_problem", "календарь не строится из условия", {"calendar_error": type(exc).__name__}) from None
    if days is not None:
        full = days
    shrinkable = days is None and full > problem.horizon_days_min
    try:
        return _Preparer(
            problem, full, limit=min(CANDIDATES_SHRINK, params.max_candidates) if shrinkable else params.max_candidates,
            static_rules=static_rules, focus=focus, cancel=cancel,
        ).run()  # fmt: skip
    except _Overflow as overflow:
        first = overflow.count
    if not shrinkable:
        raise ModelRefused("model_too_large", "кандидатов больше предела", _overflow_stats(problem, full, first))
    try:
        small = _Preparer(problem, problem.horizon_days_min, limit=params.max_candidates, static_rules=static_rules, focus=focus, cancel=cancel).run()
    except _Overflow as overflow:
        raise ModelRefused("model_too_large", "кандидатов больше предела", _overflow_stats(problem, problem.horizon_days_min, overflow.count)) from None
    return replace(small, shrunk=True)


def _overflow_stats(problem: Problem, days: int, count: int) -> dict[str, Any]:
    return {
        "tasks": sum(1 for task in problem.tasks if task.status == "active"),
        "candidates_over": count,  # счёт прерван на этом числе: настоящее больше или равно
        "max_candidates": problem.params.max_candidates,
        "horizon_days": days,
        "reason": "candidates",
    }


# модель

Lit = cp_model.LiteralT


@dataclass(frozen=True, slots=True)
class CompileOptions:
    """Параметры сборки: одна сборка для полной модели, объяснений и сверок (без копипасты).

    * `intervals` — `needed`: интервалы только в сложных окнах (гибрид); `all`: во всех окнах (эталон точности);
    * `objective` — построить цель и подсказки (`False` — только ограничения: подзадача объяснения);
    * `hints`, `stability` — подсказки и штраф за уход из прежних окон по `problem.previous`;
    * `focus` — в модель входят только эта задача и её предшественники по `depends_on`;
    * `force` — задачи, которые обязаны стоять (`x = 1`); задача, которая не может стоять, — `ValueError`;
    * `assume_rules` — правила пользователя не режут кандидатов, а каждое жёсткое правило лежит под своим
      литералом-допущением (`Compiled.assumptions`, объявлены `add_assumptions`); мягкие правила в этом режиме не
      участвуют;
    * `placed` — сессии найденного расписания: листья правил (`scheduled`, `done`, `on_time`, `hours`) по активным
      задачам вне модели (`focus`) — константы из них, а не «не стоит» (подзадача объяснения).
    """

    intervals: Literal["needed", "all"] = "needed"
    objective: bool = True
    hints: bool = True
    stability: bool = True
    focus: int | None = None
    force: tuple[int, ...] = ()
    assume_rules: bool = False
    placed: tuple[ScheduleItem, ...] = ()

    def __post_init__(self) -> None:
        if self.intervals not in ("needed", "all"):
            raise ValueError(f"intervals: needed или all, получено {self.intervals!r}")


class _Sizer:
    """Размер модели (ограничения и члены их сумм; 0.md: language-formulas/A1): общий счётчик `Budget`, вклад правил — по номерам."""

    __slots__ = ("budget", "by_rule")

    def __init__(self, budget: Budget) -> None:
        self.budget = budget
        self.by_rule: dict[int, int] = defaultdict(int)

    def add(self, count: int, rule: int | None = None) -> None:
        self.budget.add_size(count)  # `ModelTooLarge(kind="size")`
        if rule is not None:
            self.by_rule[rule] += count


def _const(lit: Any) -> bool | None:
    """`True` / `False`, если литерал — константа (`bool`, `0`, `1`), иначе `None`."""
    return bool(lit) if isinstance(lit, bool | int) else None


def _neg(lit: Any) -> Any:
    value = _const(lit)
    return (not value) if value is not None else lit.Not()


class _Lin:
    """Накопитель линейной суммы `const + Σ coeff · expr` (целые): собирается один раз `weighted_sum`, считается в `int`."""

    __slots__ = ("coeffs", "const", "exprs")

    def __init__(self) -> None:
        self.exprs: list[Any] = []
        self.coeffs: list[int] = []
        self.const = 0

    def add(self, expr: Any, coeff: int = 1) -> None:
        if not coeff:
            return
        if isinstance(expr, int):
            self.const += coeff * expr
        else:
            self.exprs.append(expr)
            self.coeffs.append(coeff)

    def add_lit(self, lit: Lit, coeff: int = 1) -> None:
        """Слагаемое `coeff · [литерал]`: константа и отрицание разворачиваются."""
        value = _const(lit)
        if value is not None:
            self.const += coeff * value
        elif isinstance(lit, cp_model.IntVar):
            self.add(lit, coeff)
        else:
            self.const += coeff
            self.add(lit.Not(), -coeff)

    def extend(self, other: _Lin, factor: int = 1) -> None:
        self.const += factor * other.const
        for expr, coeff in zip(other.exprs, other.coeffs, strict=True):
            self.add(expr, factor * coeff)

    def __len__(self) -> int:
        return len(self.exprs)

    def expr(self) -> Any:
        if not self.exprs:
            return self.const
        return cp_model.LinearExpr.weighted_sum(self.exprs, self.coeffs) + self.const

    def value(self, solver: cp_model.CpSolver) -> int:
        """Значение суммы по решению: целыми числами Python (`objective_value` — `float`, выше 2^53 теряет разряды)."""
        return self.const + sum(coeff * int(solver.value(expr)) for expr, coeff in zip(self.exprs, self.coeffs, strict=True))


class Cand:
    """Кандидат: задача × кусок окна. `p` — сессия есть; `size` — размер-константа (неделимая) или `z` — переменная.

    `lo`, `hi` — наименьший и наибольший размер сессии в слотах. `start`, `end`, `interval` появляются, только когда
    окно кандидата сложное (`_Builder.times`).
    """

    __slots__ = ("end", "hi", "interval", "lo", "p", "piece", "size", "start", "task", "z")

    def __init__(self, task: int, piece: Piece, p: Lit, size: int | None, z: cp_model.IntVar | None, lo: int, hi: int) -> None:
        self.task = task
        self.piece = piece
        self.p = p
        self.size = size
        self.z = z
        self.lo = lo
        self.hi = hi
        self.start: cp_model.IntVar | None = None
        self.end: Any = None
        self.interval: Any = None

    @property
    def term(self) -> tuple[Any, int]:
        """Слотов работы в кандидате как `var · coeff`: `p · r` у неделимой, `z` у делимой."""
        return (self.p, self.size) if self.z is None else (self.z, 1)  # type: ignore[return-value]


@dataclass(slots=True)
class Compiled:
    """Собранная модель и всё, что нужно, чтобы прочитать решение и сделать подзадачу (контракт для `solve` и объяснений).

    * `x[задача]` — литерал «стоит в расписании» (есть только у задач, которые могут стоять); `cands[задача]` —
      кандидаты; `late[задача]` — литерал «опоздала» (только у опаздывающих, у которых возможно опоздание);
    * `complex_windows` — номера окон с интервалами; `primary` / `secondary` — цели (`None` без `objective`);
    * `points` — баллы в числителях при знаменателе `objective["den"]` (без сдвига): сверяется с `expected_points`;
    * `objective` — масштабы первичной цели: `den`, `shift`, `span`, `weight` (`M`), `gap` (абсолютный зазор первой
      фазы), `top`, `n_must`, `points_lo`, `points_hi`;
    * `assumptions[правило]` — литерал-допущение (только `assume_rules`);
    * `disabled_formulas` — индексы (в `sorted(problem.grading)`) формул, отключённых до сборки (числа слишком велики);
    * `disabled_rules` — номера правил, отключённых при сборке: числа их условий `if` не проходят границы (`conditions_fit`);
    * `stats` — размеры модели и разбор расхода термов (JSON, без текстов пользователя).
    """

    prepared: Prepared
    options: CompileOptions
    model: cp_model.CpModel
    x: dict[int, Lit]
    cands: dict[int, list[Cand]]
    late: dict[int, Lit]
    complex_windows: frozenset[int]
    primary: _Lin | None = None
    secondary: _Lin | None = None
    points: _Lin | None = None
    objective: dict[str, int] = field(default_factory=dict)
    assumptions: dict[int, Lit] = field(default_factory=dict)
    disabled_formulas: tuple[int, ...] = ()
    disabled_rules: tuple[int, ...] = ()
    stats: dict[str, Any] = field(default_factory=dict)

    @property
    def trivial(self) -> bool:
        """Ни одна задача не может стоять: решать нечего, расписание пусто."""
        return not self.x

    def placed(self, solver: cp_model.CpSolver) -> list[Placed]:
        """Сессии из решения: у кандидатов сложных окон — время начала, у простых `None` (его назначает укладка)."""
        out: list[Placed] = []
        for num in sorted(self.cands):
            if not solver.boolean_value(self.x[num]):
                continue
            for cand in self.cands[num]:
                if solver.boolean_value(cand.p):
                    size = cand.size if cand.z is None else int(solver.value(cand.z))
                    start = None if cand.start is None else int(solver.value(cand.start))
                    out.append(Placed(num, cand.piece.window, size, start))  # type: ignore[arg-type]
        return out


class _Leaves:
    """Листья формул над переменными модели: реализация `expr.Leaves` (граница с пакетом B-expr, `B-interface.md`).

    Активная задача вне модели (`focus`) с сессиями в `CompileOptions.placed` — константа по найденному расписанию:
    стоит, опоздала (конец последней сессии позже срока), слоты по местным дням.
    """

    def __init__(self, builder: _Builder) -> None:
        self._b = builder
        self._fixed: dict[int, tuple[bool, list[ScheduleItem]]] = {}
        tasks = {task.num: task for task in builder.problem.tasks}
        for item in builder.options.placed:
            task = tasks.get(item.task)
            if task is not None and task.status == "active" and item.task not in builder.prep.plans:
                self._fixed.setdefault(item.task, (False, []))[1].append(item)
        for num, (_, items) in self._fixed.items():
            deadline = tasks[num].deadline
            self._fixed[num] = (deadline is not None and max(item.end for item in items) > deadline, items)

    def scheduled(self, task: int) -> Lit:
        if task in self._fixed:
            return True
        return self._b.x.get(task, False)

    def on_time(self, task: int) -> Lit:
        if task in self._b.prep.done:
            return True
        if task in self._fixed:
            return not self._fixed[task][0]
        return self._b.ontime.get(task, False)

    def late(self, task: int) -> Lit:
        if task in self._fixed:
            return self._fixed[task][0]
        return self._b.late.get(task, False)

    def hours(self, tasks: Sequence[int], day_ok: Callable[[dt.date], bool]) -> Any:
        lin = _Lin()
        grid = self._b.grid
        for num in tasks:
            for cand in self._b.cands.get(num, ()):
                if day_ok(grid.dates[cand.piece.day]):
                    var, coeff = cand.term
                    lin.add(var, coeff)
            for item in self._fixed.get(num, (False, ()))[1]:
                start = grid.slot_floor(item.start)
                if day_ok(grid.dates[grid.day_of(start, clamp=True)]):
                    lin.const += grid.slot_ceil(item.end) - start
        return lin.expr()


class _Builder:
    """Одна сборка модели; методы идут в порядке построения."""

    def __init__(self, prepared: Prepared, options: CompileOptions, cancel: CancelToken | None) -> None:
        self.prep = prepared
        self.problem = prepared.problem
        self.options = options
        self.cancel = cancel
        self.grid = prepared.grid
        params = self.problem.params
        self.model = cp_model.CpModel()
        self.budget = Budget(params.max_terms, size_limit=params.max_model_size)
        self.sizer = _Sizer(self.budget)
        self.rule: int | None = None  # правило, чьи термы считаются сейчас
        self.rule_terms: dict[int, int] = defaultdict(int)
        self.window_of = {window.idx: window for window in prepared.windows}
        self.x: dict[int, Lit] = {}
        self.cands: dict[int, list[Cand]] = {}
        self.by_window: dict[int, list[Cand]] = defaultdict(list)
        self.by_task_window: dict[tuple[int, int], list[Cand]] = defaultdict(list)
        self.late: dict[int, Lit] = {}
        self.ontime: dict[int, Lit] = {}
        self.complex: set[int] = set()
        self.secondary = _Lin()
        self.idle = _Lin()
        self.points = _Lin()
        self.primary = _Lin()
        self.scale: dict[str, int] = {}
        self.disabled: tuple[int, ...] = ()
        self.disabled_rules: list[int] = []
        self.idle_scale = 1
        self.assumptions: dict[int, Lit] = {}
        self._first: dict[int, cp_model.IntVar] = {}
        self._last: dict[int, cp_model.IntVar] = {}
        self._present: dict[tuple[int, int], Lit] = {}
        self._spans: dict[tuple[int, int, int, bool], tuple[int, int]] = {}
        self._expr: ExprCompiler | None = None

    # служебное
    def check(self) -> None:
        if self.cancel is not None:
            self.cancel.raise_if_set()

    def spend(self, count: int) -> None:
        """Термы дерева пользователя: бюджет (`ModelTooLarge`) и разбор по правилам для `heavy_rules`."""
        self.budget.spend(count)
        if self.rule is not None:
            self.rule_terms[self.rule] += count

    def add(self, constraint: Any, *guards: Lit, cost: int = 2) -> None:
        """`model.add(constraint)`, действующее только при истинных `guards`; константы разворачиваются.

        Ложная константа среди `guards` — ограничение не нужно; истинные константы отбрасываются. `cost` — вклад в
        размер модели (1 + число слагаемых), литералы-условия добавляются к нему сами.
        """
        lits: list[Lit] = []
        for guard in guards:
            value = _const(guard)
            if value is False:
                return
            if value is None:
                lits.append(guard)
        self.sizer.add(cost + len(lits), self.rule)
        created = self.model.add(constraint)
        if lits:
            created.only_enforce_if(lits)

    def imply(self, left: Lit, right: Lit) -> None:
        """`left ⇒ right` для литералов и констант."""
        left_value, right_value = _const(left), _const(right)
        if left_value is False or right_value is True:
            return
        self.sizer.add(2, self.rule)
        if left_value is True:
            self.model.add_bool_or([right])
        elif right_value is False:
            self.model.add_bool_or([_neg(left)])
        else:
            self.model.add_implication(left, right)

    def clause(self, lits: Sequence[Lit]) -> None:
        """Хотя бы один из литералов истинен (константы разворачиваются)."""
        rest: list[Lit] = []
        for lit in lits:
            value = _const(lit)
            if value is True:
                return
            if value is None:
                rest.append(lit)
        self.sizer.add(1 + len(rest), self.rule)
        self.model.add_bool_or(rest)

    def conj(self, left: Lit, right: Lit) -> Lit:
        """Литерал `left ∧ right` (полная реификация; константы и совпадения не создают переменных)."""
        left_value, right_value = _const(left), _const(right)
        if left_value is False or right_value is False:
            return False
        if left_value is True:
            return right
        if right_value is True or left is right:
            return left
        result = self.new_bool()
        self.sizer.add(3 + 3, self.rule)
        self.model.add_bool_and([left, right]).only_enforce_if(result)
        self.model.add_bool_or([_neg(left), _neg(right)]).only_enforce_if(result.Not())
        return result

    def new_bool(self) -> cp_model.IntVar:
        self.sizer.add(1, self.rule)
        return self.model.new_bool_var("")

    def new_int(self, lo: int, hi: int) -> cp_model.IntVar:
        self.sizer.add(1, self.rule)
        return self.model.new_int_var(lo, hi, "")

    @property
    def expr(self) -> ExprCompiler:
        if self._expr is None:
            self._expr = ExprCompiler(self.model, self.problem, _Leaves(self), budget=self.budget)
        return self._expr

    # задачи, кандидаты
    def tasks(self) -> None:
        """`x[i]`, `p[i,w]`, размеры; сумма размеров равна остатку, когда задача стоит; неделимая — одна сессия."""
        for num in sorted(self.prep.plans):
            self.check()
            plan = self.prep.plans[num]
            if not plan.cands:
                continue
            x = self.new_bool()
            self.x[num] = x
            single = len(plan.cands) == 1
            cands: list[Cand] = []
            for piece in plan.cands:
                p = x if single else self.new_bool()
                if plan.task.splittable:
                    hi = min(plan.smax, piece.length)
                    z = self.new_int(0, hi)
                    cand = Cand(num, piece, p, None, z, plan.smin, hi)
                    if not single:
                        self.add(z <= hi * p, cost=3)
                        self.add(z >= plan.smin * p, cost=3)
                else:
                    cand = Cand(num, piece, p, plan.remaining, None, plan.remaining, plan.remaining)
                cands.append(cand)
                self.by_window[piece.window].append(cand)
                self.by_task_window[num, piece.window].append(cand)
            self.cands[num] = cands
            if plan.task.splittable:
                self.add(cp_model.LinearExpr.sum([cand.z for cand in cands]) == plan.remaining * x, cost=1 + len(cands))
            elif not single:
                self.add(cp_model.LinearExpr.sum([cand.p for cand in cands]) == x, cost=1 + len(cands))
        for num in self.options.force:
            if num not in self.x:
                raise ValueError(f"задача T{num} не может стоять в расписании: ставить её принудительно нельзя")
            self.add(self.x[num] == 1, cost=1)

    def times(self, cand: Cand) -> tuple[cp_model.IntVar, Any]:
        """Начало и конец сессии кандидата; первое обращение делает его окно сложным (интервал и `NoOverlap`)."""
        if cand.start is None:
            piece = cand.piece
            last = piece.lo if piece.at is not None else piece.hi - cand.lo
            start = self.new_int(piece.lo, last)
            if cand.z is None:
                end: Any = start + cand.size  # type: ignore[operator]
                interval = self.model.new_optional_fixed_size_interval_var(start, cand.size, cand.p, "")
            else:
                end = self.new_int(piece.lo + cand.lo, piece.hi)
                interval = self.model.new_optional_interval_var(start, cand.z, end, cand.p, "")
            self.sizer.add(4, self.rule)
            cand.start, cand.end, cand.interval = start, end, interval
            self.complex.add(piece.window)
        return cand.start, cand.end  # type: ignore[return-value]

    # зависимости и порядок
    def window_bound(self, num: int, *, first: bool) -> cp_model.IntVar:
        """Номер первого / последнего окна задачи: достаточно односторонней связи с `p` (используется только в `≤`)."""
        store = self._first if first else self._last
        if num not in store:
            var = store[num] = self.new_int(0, max(len(self.prep.windows) - 1, 0))
            for cand in self.cands[num]:
                window = cand.piece.window
                self.add(var <= window if first else var >= window, cand.p, cost=2)
        return store[num]

    def dependencies(self) -> None:
        """Зависимость `A → B`: `x[B] ⇒ x[A]` и порядок окон; порядок внутри общего сложного окна — в `windows()`."""
        for first, then in self.prep.dep_edges:
            self.check()
            if first in self.x and then in self.x:
                self.imply(self.x[then], self.x[first])
                self.add(self.window_bound(first, first=False) <= self.window_bound(then, first=True), self.x[then], cost=3)
        for first, then in self.prep.order_edges:
            if first in self.x and then in self.x:
                self.add(self.window_bound(first, first=False) <= self.window_bound(then, first=True), cost=3)

    # опоздание
    def lateness(self) -> None:
        """`late[i]` ⇔ есть сессия после срока (связь в обе стороны: от неё зависят `done` и баллы формул).

        Куски делятся на три вида по сроку `D` (в слотах): целиком до него (`hi ≤ D`) — никогда не опоздание; целиком после
        (`lo ≥ D`) — опоздание, если есть сессия; срок внутри куска — опоздание, если сессия кончается позже `D`
        (литерал `over`; кусок и его окно получают интервал). `on_time[i] = x[i] − late[i]`.
        """
        for num in sorted(self.cands):
            deadline = self.prep.plans[num].late_at
            if deadline is None:
                self.ontime[num] = self.x[num]
                continue
            self.check()
            lits: list[Lit] = []
            for cand in self.cands[num]:
                piece = cand.piece
                if piece.hi <= deadline:
                    continue
                if piece.lo >= deadline:
                    lits.append(cand.p)
                    continue
                _, end = self.times(cand)
                over = self.new_bool()
                self.imply(over, cand.p)
                self.add(end >= deadline + 1, over, cost=2)
                self.add(end <= deadline, cand.p, over.Not(), cost=2)
                lits.append(over)
            if not lits:
                self.ontime[num] = self.x[num]
                continue
            late = lits[0] if len(lits) == 1 else self.new_bool()
            if len(lits) > 1:
                for lit in lits:
                    self.imply(lit, late)
                self.clause([late.Not(), *lits])  # type: ignore[union-attr]
            self.late[num] = late
            if late is self.x[num]:
                self.ontime[num] = False
            else:
                ontime = self.new_bool()
                self.add(ontime + late == self.x[num], cost=3)  # type: ignore[operator]
                self.ontime[num] = ontime

    # правила
    def selected(self, node: Mapping[str, Any]) -> list[int]:
        """Номера задач отбора `tasks`, которые могут стоять (по возрастанию)."""
        chosen = {task.num for task in select_tasks(self.problem.tasks, node.get("tasks"))}
        return [num for num in sorted(self.cands) if num in chosen]

    def span(self, day: int, window: tuple[int, int], *, inward: bool) -> tuple[int, int]:
        key = (day, window[0], window[1], inward)
        if key not in self._spans:
            self._spans[key] = self.grid.span_slots(day, window[0], window[1], inward=inward)
        return self._spans[key]

    def limit_slots(self, hours: Any) -> int:
        """`⌊часы · 60 / шаг⌋` слотов: сессии лежат на сетке, лимит округляется вниз до слота (как у `measure_rule`)."""
        return math.floor(parse_number(hours) * 60 / self.grid.step_min)

    def cands_by_day(self, node: Mapping[str, Any]) -> dict[int, list[Cand]]:
        days: dict[int, list[Cand]] = defaultdict(list)
        for num in self.selected(node):
            for cand in self.cands[num]:
                if day_ok(node, self.grid.dates[cand.piece.day]):
                    days[cand.piece.day].append(cand)
        return days

    def rules(self) -> None:
        """Все правила пользователя: жёсткие верхнего уровня — статически (в `prepare`) либо ограничениями,
        вложенные в `any_of` / `if` и мягкие — под литералами; в режиме допущений — каждое жёсткое под своим литералом."""
        for rule in self.problem.rules:
            self.check()
            self.rule = rule.num
            if not self.conditions_fit(rule.spec):
                self.disabled_rules.append(rule.num)
                continue
            if self.options.assume_rules:
                if rule.hard:
                    literal = self.new_bool()
                    self.assumptions[rule.num] = literal
                    self.node(rule.spec, literal)
            elif rule.hard:
                for node in iter_static_rules(rule.spec):
                    if self.prep.static_rules and node.get("op") in (*STATIC_OPS, "order"):
                        continue  # применено отсевом кандидатов и графом порядка
                    self.node(node, True)
            else:
                self.soft(rule)
        self.rule = None
        if self.assumptions:
            self.model.add_assumptions(list(self.assumptions.values()))

    def conditions_fit(self, node: Mapping[str, Any]) -> bool:
        """Условия `if` правила проходят границы при нынешних данных (проверка до первого ограничения правила).

        `check_rule` проверял их на задачах момента добавления; данные с тех пор могли вырасти (баллы, число задач),
        и числа условия — выйти за 2^50. Такое правило отключается целиком (`Compiled.disabled_rules`), а не роняет
        всё условие, как формула БРС (`disabled_formulas`); статические части верхнего уровня, уже применённые
        подготовкой, остаются в силе.
        """
        op = node.get("op")
        if op in ("all_of", "any_of"):
            return all(self.conditions_fit(child) for child in node["rules"])
        if op != "if":
            return True
        try:
            self.expr.check_cond(node["cond"])
        except BoundsError:
            return False
        return all(self.conditions_fit(child) for child in (node["then"], node.get("else")) if child is not None)

    def node(self, node: Mapping[str, Any], guard: Lit) -> None:
        """Утверждение под литералом `guard` (константа `True` — без условия); расход термов — до построения."""
        self.check()
        self.spend(1)
        getattr(self, f"op_{node['op']}")(node, guard)

    def op_all_of(self, node: Mapping[str, Any], guard: Lit) -> None:
        for child in node["rules"]:
            self.node(child, guard)

    def op_any_of(self, node: Mapping[str, Any], guard: Lit) -> None:
        """Ветвь у каждого узла своя: `guard ⇒ ∨ b_k`, ветвь действует только при своём литерале (ошибка черновика № 2)."""
        children = node["rules"]
        self.spend(len(children))
        branches = [self.new_bool() for _ in children]
        for branch in branches:
            self.imply(branch, guard)
        self.clause([_neg(guard), *branches])
        for branch, child in zip(branches, children, strict=True):
            self.node(child, branch)

    def cond(self, node: Mapping[str, Any]) -> Lit:
        """Условие `if` через `ExprCompiler` (полная реификация); расход разбирается по правилам."""
        before_terms, before_size = self.budget.spent, self.budget.size
        try:
            lit = self.expr.cond(node)
        except BoundsError:  # числа условия при выросших данных вышли за 2^50: правило не собирается, его называют
            raise ModelRefused("invalid_problem", "условие правила не помещается в границы", {"rule": self.rule, "reason": "number_too_big"}) from None
        if self.rule is not None:
            self.rule_terms[self.rule] += self.budget.spent - before_terms
            self.sizer.by_rule[self.rule] += self.budget.size - before_size
        return lit

    def op_if(self, node: Mapping[str, Any], guard: Lit) -> None:
        """Условие — свободный реифицированный литерал, его не навязывают: ветви действуют при `guard ∧ c` и `guard ∧ ¬c` (№ 3)."""
        cond = self.cond(node["cond"])
        self.node(node["then"], self.conj(guard, cond))
        if node.get("else") is not None:
            self.node(node["else"], self.conj(guard, _neg(cond)))

    def forbid(self, cand: Cand, cut: tuple[int, int] | None, guard: Lit) -> None:
        """Запретить кандидату срез `[cut]` (или весь кусок) при `guard`: целиком — `guard ⇒ ¬p`, частично — сессия
        целиком до среза либо целиком после него (дизъюнкция по кускам, поправка A2)."""
        piece = cand.piece
        if cut is None or (cut[0] <= piece.lo and cut[1] >= piece.hi):
            self.imply(guard, _neg(cand.p))
            return
        before_ok = cut[0] - piece.lo >= cand.lo
        after_ok = piece.hi - cut[1] >= cand.lo
        if not before_ok and not after_ok:
            self.imply(guard, _neg(cand.p))
            return
        start, end = self.times(cand)
        if before_ok and after_ok:
            side = self.new_bool()
            self.add(end <= cut[0], guard, cand.p, side, cost=2)
            self.add(start >= cut[1], guard, cand.p, side.Not(), cost=2)
        elif before_ok:
            self.add(end <= cut[0], guard, cand.p, cost=2)
        else:
            self.add(start >= cut[1], guard, cand.p, cost=2)

    def op_no_work(self, node: Mapping[str, Any], guard: Lit, measure: _Lin | None = None) -> None:
        timed = time_window(node)
        hits: list[tuple[Cand, tuple[int, int] | None]] = []
        for num in self.selected(node):
            for cand in self.cands[num]:
                piece = cand.piece
                if not day_ok(node, self.grid.dates[piece.day]):
                    continue
                if timed is None:
                    hits.append((cand, None))
                    continue
                lo, hi = self.span(piece.day, timed, inward=False)
                if hi > lo and lo < piece.hi and hi > piece.lo:
                    hits.append((cand, (lo, hi)))
        self.spend(len(hits))
        for cand, cut in hits:
            if measure is None:
                self.forbid(cand, cut, guard)
            else:
                var, coeff = cand.term
                measure.add(var, coeff)

    def op_only_work(self, node: Mapping[str, Any], guard: Lit, measure: _Lin | None = None) -> None:
        timed = time_window(node)
        hits: list[tuple[Cand, tuple[int, int] | None]] = []  # None — запрещён целиком; пара — разрешено только внутри
        for num in self.selected(node):
            for cand in self.cands[num]:
                piece = cand.piece
                if not day_ok(node, self.grid.dates[piece.day]):
                    hits.append((cand, None))
                    continue
                if timed is None:
                    continue
                lo, hi = self.span(piece.day, timed, inward=True)
                lo, hi = max(lo, piece.lo), min(hi, piece.hi)
                if hi - lo < cand.lo:
                    hits.append((cand, None))
                elif lo > piece.lo or hi < piece.hi:
                    hits.append((cand, (lo, hi)))
        self.spend(len(hits))
        for cand, allowed in hits:
            if measure is not None:
                var, coeff = cand.term
                measure.add(var, coeff)
            elif allowed is None:
                self.imply(guard, _neg(cand.p))
            else:
                start, end = self.times(cand)
                if allowed[0] > cand.piece.lo:
                    self.add(start >= allowed[0], guard, cand.p, cost=2)
                if allowed[1] < cand.piece.hi:
                    self.add(end <= allowed[1], guard, cand.p, cost=2)

    def limit(self, expr: Any, bound: int, over: int, guard: Lit, measure: _Lin | None, cost: int) -> None:
        """`expr ≤ bound` при `guard`; у мягкого правила — `expr ≤ bound + излишек`, излишек (до `over`) идёт в `measure`."""
        if measure is None:
            self.add(expr <= bound, guard, cost=cost)
        else:
            excess = self.new_int(0, over)
            self.add(expr <= bound + excess, cost=cost + 1)
            measure.add(excess)

    def op_max_hours_per_day(self, node: Mapping[str, Any], guard: Lit, measure: _Lin | None = None) -> None:
        bound = self.limit_slots(node["hours"])
        for _, cands in sorted(self.cands_by_day(node).items()):
            top = sum(cand.hi for cand in cands)
            if top <= bound:
                continue
            self.spend(len(cands) + 1)
            self.limit(self.amount_lin(cands).expr(), bound, top - bound, guard, measure, 1 + len(cands))

    def op_max_hours_per_week(self, node: Mapping[str, Any], guard: Lit, measure: _Lin | None = None) -> None:
        bound = self.limit_slots(node["hours"])
        weeks: dict[tuple[int, int], list[Cand]] = defaultdict(list)
        for num in self.selected(node):
            for cand in self.cands[num]:
                year, week, _ = self.grid.dates[cand.piece.day].isocalendar()
                weeks[year, week].append(cand)
        for _, cands in sorted(weeks.items()):
            top = sum(cand.hi for cand in cands)
            if top <= bound:
                continue
            self.spend(len(cands) + 1)
            self.limit(self.amount_lin(cands).expr(), bound, top - bound, guard, measure, 1 + len(cands))

    def op_max_tasks_per_day(self, node: Mapping[str, Any], guard: Lit, measure: _Lin | None = None) -> None:
        """Не больше `limit` разных задач в день; признак «задача стоит в этот день» реифицирован полностью (№ 4)."""
        bound = int(parse_number(node["limit"]))
        for day, cands in sorted(self.cands_by_day(node).items()):
            tasks = sorted({cand.task for cand in cands})
            if len(tasks) <= bound:
                continue
            self.spend(len(cands) + 1)
            flags = [self.present(num, day) for num in tasks]
            self.limit(cp_model.LinearExpr.sum(flags), bound, len(tasks) - bound, guard, measure, 1 + len(flags))

    def op_order(self, node: Mapping[str, Any], guard: Lit) -> None:
        """Если стоят обе, `then` начинается не раньше конца `first`: окна по номерам, в общих окнах — по времени."""
        first, then = parse_task_id(node["first"]), parse_task_id(node["then"])
        if first not in self.cands or then not in self.cands or first == then:
            return  # одной из задач в расписании не будет: порядок ничего не значит
        common = sorted({c.piece.window for c in self.cands[first]} & {c.piece.window for c in self.cands[then]})
        pairs = [(a, b) for window in common for a in self.by_task_window[first, window] for b in self.by_task_window[then, window]]
        self.spend(1 + len(pairs))
        self.add(self.window_bound(first, first=False) <= self.window_bound(then, first=True), guard, cost=3)
        for before, after in pairs:
            _, end = self.times(before)
            start, _ = self.times(after)
            self.add(end <= start, guard, before.p, after.p, cost=3)

    def op_pin(self, node: Mapping[str, Any], guard: Lit) -> None:
        """Задача, если стоит, начинается ровно в `start`: единственный кандидат с этим моментом, остальные запрещены."""
        num = parse_task_id(node["task"])
        if num not in self.cands:
            return
        at = _pin_slot(self.grid, node)
        cands = self.cands[num]
        hit = None if at is None else next((cand for cand in cands if cand.piece.lo <= at < cand.piece.hi), None)
        self.spend(1 + len(cands))
        for cand in cands:
            if cand is hit:
                start, _ = self.times(cand)
                self.add(start == at, guard, cand.p, cost=2)
            else:
                self.imply(guard, _neg(cand.p))

    def soft(self, rule: Any) -> None:
        """Мягкое правило: штрафуется мера нарушения вторичной целью, а не запрещается.

        Меры в слотах (`no_work`, `only_work`, `max_hours_*`) — вес × `soft_per_slot`; число лишних задач
        (`max_tasks_per_day`) и «нарушено / нет» (`order`, `pin`, `all_of`, `any_of`, `if`) — вес × `soft_flag`. Мера
        «нарушено / нет» — булева `v`; правило, как жёсткое, действует при `¬v`.
        """
        node, weights = rule.spec, self.problem.params.weights
        op = node["op"]
        self.spend(1)
        if op in ("no_work", "only_work", "max_hours_per_day", "max_hours_per_week", "max_tasks_per_day") and not has_time_of_day(node):
            measure = _Lin()
            getattr(self, f"op_{op}")(node, True, measure)
            unit = weights.soft_flag if op == "max_tasks_per_day" else weights.soft_per_slot
            self.secondary.extend(measure, rule.weight * unit)
            return
        violated = self.new_bool()
        self.secondary.add(violated, rule.weight * weights.soft_flag)
        self.node(node, violated.Not())

    # окна
    def windows(self) -> None:
        """Сложные окна: интервалы у всех кандидатов, `NoOverlap`, порядок внутри окна; ёмкость — у всех окон."""
        everywhere = self.options.intervals == "all"
        edges = [*self.prep.dep_edges, *self.prep.order_edges]
        for widx in sorted(self.by_window):
            self.check()
            cands = self.by_window[widx]
            window = self.window_of[widx]
            if everywhere or any(c.piece.lo != window.lo or c.piece.hi != window.hi or c.piece.at is not None for c in cands):
                self.complex.add(widx)  # кусок короче окна (срок, «не раньше», срез правила) или закреплён: время решает
            if widx in self.complex:
                for cand in cands:
                    self.times(cand)
                if len(cands) > 1:
                    self.sizer.add(len(cands) + 1, self.rule)
                    self.model.add_no_overlap([cand.interval for cand in cands])
                for first, then in edges:
                    for before in self.by_task_window.get((first, widx), ()):
                        for after in self.by_task_window.get((then, widx), ()):
                            self.add(before.end <= after.start, before.p, after.p, cost=3)
            if sum(cand.hi for cand in cands) > window.length:
                self.add(self.amount_lin(cands).expr() <= window.length, cost=1 + len(cands))

    # присутствие задачи в день
    def amount_lin(self, cands: Iterable[Cand]) -> _Lin:
        lin = _Lin()
        for cand in cands:
            var, coeff = cand.term
            lin.add(var, coeff)
        return lin

    def present(self, num: int, day: int) -> Lit:
        """Задача стоит в этот день: `y ⇔ ∨ p` по её кандидатам дня (полная реификация: ошибка черновика № 4)."""
        key = (num, day)
        if key not in self._present:
            ps = [cand.p for cand in self.cands.get(num, ()) if cand.piece.day == day]
            if not ps:
                self._present[key] = False
            elif len(ps) == 1:
                self._present[key] = ps[0]
            else:
                y = self.new_bool()
                self.sizer.add(1 + len(ps), self.rule)
                self.model.add_max_equality(y, ps)
                self._present[key] = y
        return self._present[key]

    # цель
    def formula_victim(self, enabled: Mapping[str, Mapping[str, Any]]) -> str | None:
        """Какую формулу отключить, когда границы или цель не помещаются в предел: первую, чьё дерево не проходит
        `tree_bounds`, иначе с наибольшим размахом; `None` — формул не осталось."""
        problem = self.problem
        worst: str | None = None
        worst_span = Fraction(-1)
        for key in sorted(enabled):
            env = BoundsEnv.from_tasks(problem.tasks, scope=Scope.of(key), grid_minutes=problem.grid_minutes, horizon_days=problem.horizon_days_max)
            try:
                interval = tree_bounds(enabled[key]["formula"], env)
            except BoundsError:
                return key
            if interval is None:
                return key
            if interval.hi - interval.lo > worst_span:
                worst, worst_span = key, interval.hi - interval.lo
        return worst

    def objective(self) -> None:
        """Первичная цель `M·(обязательные) + (баллы − сдвиг) + условные баллы` и вторичная (штрафы).

        `M = размах + 1 + абсолютный зазор остановки`: решение в пределах зазора от оптимума не может отдать обязательную
        задачу за баллы (поправки A4, A5). Формула, не проходящая границы (числа выросли вместе с данными), отключается до
        сборки — её предмет считается как предмет без формулы — и называется в `disabled_formulas`.
        """
        problem = self.problem
        params = problem.params
        weights = params.weights
        plans = self.prep.plans
        keys = sorted(problem.grading)
        enabled = {key: problem.grading[key] for key in keys}
        standing = sorted(self.x)
        n_must = sum(1 for num in standing if plans[num].task.priority == "must")
        conditional_max = sum(weights.priority_points[plans[num].task.priority] for num in standing)
        nums: dict[str, Num] = {}
        disabled: set[str] = set()
        while True:
            try:
                interval = grading_bounds(enabled, problem.tasks, grid_minutes=problem.grid_minutes, horizon_days=problem.horizon_days_max)
                scale = objective_scale(interval, n_must, conditional_max)
            except BoundsError:
                victim = self.formula_victim(enabled)
                if victim is None:
                    raise ModelRefused("invalid_problem", "цель расписания не помещается в предел", {"reason": "objective_too_big"}) from None
                disabled.add(victim)
                del enabled[victim]
                nums.pop(victim, None)
                continue
            broken = None
            for key in sorted(enabled):
                if key not in nums:
                    self.check()
                    try:
                        nums[key] = self.expr.num(enabled[key]["formula"], scope=Scope.of(key))
                    except BoundsError:  # модель не тронута: `ExprCompiler` проверяет дерево до первого ограничения
                        broken = key
                        break
            if broken is None:
                break
            disabled.add(broken)
            del enabled[broken]
        self.disabled = tuple(sorted(keys.index(key) for key in disabled))
        den = scale.den
        gap = math.floor(Fraction(params.gap) * scale.span)  # вниз: зазор не больше gap · размаха, на малых числах — ноль
        weight = scale.weight + gap
        if weight * n_must + scale.span >= OBJECTIVE_LIMIT:
            gap, weight = 0, scale.weight  # зазор не должен выводить цель за предел
        points = self.points
        scopes = {Scope.of(key) for key in enabled}
        for task in problem.tasks:
            if task.points is None or Scope.of(task.course) in scopes:
                continue
            value = Fraction(task.points) * den
            if value.denominator != 1:
                raise ModelRefused("invalid_problem", "баллы не приводятся к общему знаменателю", {"task": task.num})
            if task.status == "done":
                points.const += int(value)
            elif task.num in self.x:
                points.add_lit(self.ontime[task.num], int(value))
                if task.num in self.late and task.late_percent:
                    part = value * task.late_percent / 100
                    if part.denominator != 1:
                        raise ModelRefused("invalid_problem", "баллы опоздавшей задачи не приводятся к общему знаменателю", {"task": task.num})
                    points.add_lit(self.late[task.num], int(part))
        for key in sorted(enabled):
            num = nums[key]
            if den % num.den:
                raise AssertionError(f"знаменатель формулы {num.den} не делит общий {den}")
            points.add(num.num, den // num.den)
        primary = self.primary
        primary.const = -scale.shift
        for num in standing:
            if plans[num].task.priority == "must":
                primary.add_lit(self.x[num], weight)
            primary.add_lit(self.x[num], weights.priority_points[plans[num].task.priority] * den)
        primary.extend(points)
        self.scale = {
            "den": den, "shift": scale.shift, "span": scale.span, "weight": weight, "gap": gap, "top": weight * n_must + scale.span,
            "n_must": n_must, "points_lo": interval.num_lo, "points_hi": interval.num_hi,
        }  # fmt: skip
        self.penalties()
        self.scale["secondary_scale"] = self.idle_scale

    def penalties(self) -> None:
        """Вторичная цель: ранние сроки, простой в сложных окнах, опоздания, уход из прежних окон (стабильность)."""
        weights = self.problem.params.weights
        sec = self.secondary
        grid = self.grid
        for num in sorted(self.cands):
            self.check()
            deadline = self.prep.plans[num].late_at
            deadline_day = grid.day_of(max(deadline - 1, 0), clamp=True) if deadline is not None else 0
            for cand in self.cands[num]:
                var, coeff = cand.term
                piece = cand.piece
                if weights.early_per_slot_day and piece.day:
                    sec.add(var, weights.early_per_slot_day * piece.day * coeff)
                skipped = self.window_of[piece.window].cost  # работа поверх пропускаемого события: цена за слот — по его приоритету
                if skipped and weights.skip_per_slot:
                    sec.add(var, weights.skip_per_slot * skipped * coeff)
                if deadline is not None and weights.late_per_slot_day and piece.hi > deadline:
                    if piece.lo >= deadline:
                        sec.add(var, weights.late_per_slot_day * max(1, piece.day - deadline_day) * coeff)
                    else:  # срок внутри куска: штрафуются слоты после срока
                        late_slots = self.new_int(0, piece.hi - deadline)
                        self.add(late_slots >= cand.end - deadline, cand.p, cost=3)
                        sec.add(late_slots, weights.late_per_slot_day)
        if self.options.stability and weights.moved_per_slot:
            for (num, index), (old, _) in self.fold_previous().items():
                cand = self.cands[num][index]
                if cand.z is None:
                    sec.const += weights.moved_per_slot * old
                    sec.add_lit(cand.p, -weights.moved_per_slot * min(old, cand.size))  # type: ignore[type-var]
                else:
                    gone = self.new_int(0, old)
                    self.add(gone + cand.z >= old, cost=3)
                    sec.add(gone, weights.moved_per_slot)
        self.idle_penalty()

    def idle_penalty(self) -> None:
        """Простой в сложных окнах — самый младший уровень вторичной цели: слоты окна от начала до конца последней
        сессии, не занятые работой (`простой ≥ конец последней − начало окна − Σ работы`).

        Нужен, чтобы время в сложном окне не получалось случайным (пустоты между сессиями и перед первой). Он не должен
        влиять на выбор окон и задач, поэтому остальные штрафы умножаются на `K = 1 + Σ длин сложных окон` — больше
        любого возможного простоя: простой разрешает только равенства (лексикографически, без третьей фазы).
        """
        weight = self.problem.params.weights.left_per_slot
        for widx in sorted(self.complex) if weight else ():
            cands = self.by_window[widx]
            window = self.window_of[widx]
            last = self.new_int(window.lo, window.hi)
            for cand in cands:
                self.add(last >= cand.end, cand.p, cost=2)
            idle = self.new_int(0, window.length)
            self.add(idle >= last - window.lo - self.amount_lin(cands).expr(), cost=2 + len(cands))
            self.idle.add(idle, weight)
        if len(self.idle):
            real = self.secondary
            self.secondary = _Lin()
            self.idle_scale = 1 + sum(self.window_of[widx].length for widx in self.complex) * weight
            self.secondary.extend(real, self.idle_scale)
            self.secondary.extend(self.idle)

    # подсказки
    def fold_previous(self) -> dict[tuple[int, int], tuple[int, int]]:
        """Прошлое расписание, свёрнутое по паре (задача, кусок): `(суммарная прошлая длина, прежнее начало)` в слотах (A1).

        Каждая переменная получает не больше одной подсказки: CP-SAT считает дубль ошибкой модели (`MODEL_INVALID`), а
        две прошлые сессии одной задачи после правки часов или событий легко попадают в один кусок.
        """
        grid = self.grid
        old: dict[tuple[int, int], int] = defaultdict(int)
        first: dict[tuple[int, int], int] = {}
        starts = {num: [cand.piece.lo for cand in cands] for num, cands in self.cands.items()}
        for item in self.problem.previous:
            cands = self.cands.get(item.task)
            if not cands:
                continue
            start = max(grid.slot_floor(item.start), grid.now_slot)
            end = grid.slot_ceil(item.end)
            if end <= start:
                continue
            index = bisect.bisect_right(starts[item.task], start) - 1
            if index < 0 or start >= cands[index].piece.hi:
                continue
            key = (item.task, index)
            old[key] += min(end, cands[index].piece.hi) - start
            first[key] = min(first.get(key, start), start)
        return {key: (min(length, self.cands[key[0]][key[1]].piece.length), first[key]) for key, length in sorted(old.items())}

    def add_hints(self) -> None:
        """`add_hint` по свёрнутому прошлому: `x`, `p`, размер и начало — каждая переменная не больше одного раза."""
        hinted: set[int] = set()

        def hint(var: Any, value: int) -> None:
            if isinstance(var, cp_model.IntVar) and var.index not in hinted:
                hinted.add(var.index)
                self.model.add_hint(var, value)

        standing: set[int] = set()
        for (num, index), (old, start) in self.fold_previous().items():
            cand = self.cands[num][index]
            standing.add(num)
            hint(cand.p, 1)
            size = cand.size if cand.z is None else min(max(old, cand.lo), cand.hi)
            if cand.z is not None:
                hint(cand.z, size)
            if cand.start is not None:
                hint(cand.start, cand.piece.lo if cand.piece.at is not None else min(max(start, cand.piece.lo), cand.piece.hi - size))
        for num in sorted(standing):
            hint(self.x[num], 1)

    def heavy_rules(self, kind: str = "terms") -> list[int]:
        """Номера трёх правил с наибольшим расходом: термов (`terms`) или размера модели (`size`)."""
        spent = self.rule_terms if kind == "terms" else self.sizer.by_rule
        return [num for num, _ in sorted(spent.items(), key=lambda item: (-item[1], item[0]))[:3]]

    def finish(self) -> Compiled:
        model = self.model
        stats: dict[str, Any] = self.prep.stats()
        stats.update(
            {
                "complex_windows": len(self.complex),
                "intervals": sum(1 for cands in self.cands.values() for cand in cands if cand.interval is not None),
                "model_vars": len(model.proto.variables),
                "model_constraints": len(model.proto.constraints),
                "model_size": self.budget.size,
                "terms": self.budget.spent,
                "heavy_rules": self.heavy_rules(),
            }
        )
        return Compiled(
            prepared=self.prep, options=self.options, model=model, x=self.x, cands=self.cands, late=self.late,
            complex_windows=frozenset(self.complex),
            primary=self.primary if self.options.objective else None,
            secondary=self.secondary if self.options.objective else None,
            points=self.points if self.options.objective else None,
            objective=self.scale, assumptions=self.assumptions, disabled_formulas=self.disabled,
            disabled_rules=tuple(self.disabled_rules), stats=stats,
        )  # fmt: skip


def compile_problem(
    problem: Problem,
    options: CompileOptions | None = None,
    *,
    cancel: CancelToken | None = None,
    prepared: Prepared | None = None,
) -> Compiled:
    """Подготовка и сборка модели. `prepared` — готовая подготовка (иначе строится по `options`).

    Бросает `ModelRefused` (`invalid_problem`, `model_too_large`) и `SolveCancelled`. Исчерпанный бюджет термов или
    размер модели (`expr.ModelTooLarge`) становятся `ModelRefused("model_too_large")` с разбором: `kind` (`terms` /
    `size`), `terms`, `model_size`, `heavy_rules` — три правила с наибольшим расходом.
    """
    options = options or CompileOptions()
    if prepared is None:
        prepared = prepare(problem, static_rules=not options.assume_rules, focus=options.focus, cancel=cancel)
    builder = _Builder(prepared, options, cancel)
    try:
        builder.tasks()
        builder.lateness()
        builder.dependencies()
        builder.rules()
        builder.windows()
        if options.objective:
            builder.objective()
            if options.hints:
                builder.add_hints()
    except ModelTooLarge as exc:
        params = problem.params
        raise ModelRefused(
            "model_too_large", "правила и формулы слишком велики",
            {
                "kind": exc.kind, "terms": builder.budget.spent, "max_terms": params.max_terms,
                "model_size": builder.budget.size, "max_model_size": params.max_model_size,
                "heavy_rules": builder.heavy_rules(exc.kind),
            },
        ) from None  # fmt: skip
    return builder.finish()


__all__ = [
    "STATIC_OPS",
    "Cand",
    "CompileOptions",
    "Compiled",
    "ModelRefused",
    "Piece",
    "Prepared",
    "TaskPlan",
    "compile_problem",
    "prepare",
]
