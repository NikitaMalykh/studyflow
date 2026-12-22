from __future__ import annotations

import bisect
import logging
from collections import defaultdict
from collections.abc import Callable, Collection, Sequence
from dataclasses import dataclass, replace
from typing import Final

from ortools.sat.python import cp_model

from studyflow.planner.calendar import Window
from studyflow.planner.model import ScheduleItem
from .cancel import CancelToken
from .compile import (
    CompileOptions,
    ModelRefused,
    Prepared,
    TaskPlan,
    compile_problem,
    prepare,
)
from .problem import Unscheduled

log = logging.getLogger(__name__)

SQUEEZE_SOLVES: Final = 8  # дожим ядра: не больше повторных решений на подзадачу
TOTAL_DTIME: Final = 2.0  # потолок суммарного детерминированного времени всех решений одного `explain`
WALL_CAP: Final = 5.0  # страховка по часам стены на одно решение, секунды; в норме решает детерминированный предел
PROBE_TASKS: Final = 200  # потолок суммарного числа задач во всех подзадачах одного `explain` (длинные цепочки предшественников)
_COMPETITORS: Final = 3  # сколько главных конкурентов (и предков цепочки) называть
_PRIORITY_FIRST: Final = {"must": 0, "high": 1, "normal": 1, "low": 1}

__all__ = ["PROBE_TASKS", "SQUEEZE_SOLVES", "TOTAL_DTIME", "WALL_CAP", "chain_fit", "explain", "squeeze_core"]


# чистые помощники


def squeeze_core(
    core: Collection[int],
    shrink: Callable[[frozenset[int]], frozenset[int] | None],
    *,
    solves: int = SQUEEZE_SOLVES,
) -> tuple[int, ...]:
    """Дожим ядра удалением по одному правилу (по возрастанию номера), не больше `solves` вызовов `shrink`.

    `shrink(rest)` проверяет «без этого правила всё ещё нельзя»: возвращает новое ядро (подмножество `rest`), если с
    допущениями `rest` модель по-прежнему `INFEASIBLE`, и `None`, если она разрешима (правило нужно) или решить не
    удалось (на неизвестное не полагаемся — правило остаётся). Ядро после дожима не больше исходного; если оно было
    минимально, оно не меняется (второй круг ничего не убирает). Минимальность гарантирована при `len(core) ≤ solves`.
    """
    current = frozenset(core)
    spent = 0
    for rule in sorted(core):
        if spent >= solves:
            break
        if rule not in current:
            continue  # решатель уже убрал его вместе с другим правилом
        spent += 1
        rest = current - {rule}
        smaller = shrink(rest)
        if smaller is not None:
            current = frozenset(smaller) & rest
    return tuple(sorted(current))


class _Slots:
    """Время часов занятий в слотах: сколько слотов окон лежит в промежутке или в объединении промежутков.

    Префиксные суммы длин окон и `bisect`: запрос стоит `O(log n)` (цепочка из сотен задач не должна считаться долго).
    Окна — по возрастанию и не пересекаются (контракт `calendar.free_windows`).
    """

    __slots__ = ("cum", "his", "los")

    def __init__(self, windows: Sequence[Window]) -> None:
        self.los = [window.lo for window in windows]
        self.his = [window.hi for window in windows]
        self.cum = [0]  # cum[i] — слотов в окнах до i-го (не включая)
        for window in windows:
            self.cum.append(self.cum[-1] + window.hi - window.lo)

    def before(self, slot: int) -> int:
        """Слотов окон левее `slot`."""
        index = bisect.bisect_right(self.his, slot)  # окна, закончившиеся не позже `slot`, — целиком
        total = self.cum[index]
        if index < len(self.los) and slot > self.los[index]:
            total += slot - self.los[index]  # окно, внутри которого `slot`, — частично
        return total

    def span(self, lo: int, hi: int) -> int:
        """Слотов окон внутри `[lo, hi)`."""
        return self.before(hi) - self.before(lo) if hi > lo else 0

    def union(self, spans: Sequence[tuple[int, int]]) -> int:
        """Слотов окон, попавших хотя бы в один из промежутков (пересечения считаются один раз)."""
        total = 0
        start = end = None
        for lo, hi in sorted(span for span in spans if span[1] > span[0]):
            if end is None or lo > end:
                if start is not None and end is not None:
                    total += self.span(start, end)
                start, end = lo, hi
            else:
                end = max(end, hi)
        if start is not None and end is not None:
            total += self.span(start, end)
        return total


def chain_fit(free: Prepared, num: int) -> tuple[int, int, tuple[int, ...]] | None:
    """Помещается ли задача вместе с цепочкой предшественников: `(нужно, помещается, предки)` в слотах; `None` — предков нет.

    `free` — подготовка **без правил** (`compile.prepare` на условии без правил): только окна, сроки и «не раньше».
    Границы сдвигаются вдоль зависимостей: предшественник не начнётся раньше начала своих предшественников и обязан
    кончить до срока последователя (`earliest` растёт вниз по цепочке, `latest` падает вверх). `нужно` — сумма остатков
    цепочки; `помещается` — не больше объединения окон внутри этих границ и не больше суммы того, что каждая задача
    может набрать в своих границах поодиночке: `помещается < нужно` — задача вместе с цепочкой не встаёт до срока.
    """
    plans = free.plans
    preds: dict[int, list[int]] = defaultdict(list)
    for first, then in free.dep_edges:
        preds[then].append(first)
    members = {num}
    stack = [num]
    while stack:
        for first in preds[stack.pop()]:
            if first not in members:
                members.add(first)
                stack.append(first)
    if len(members) == 1:
        return None
    succs: dict[int, list[int]] = defaultdict(list)
    for first, then in free.dep_edges:
        if first in members and then in members:
            succs[first].append(then)
    order = sorted(members, key=lambda n: (free.rank[n], n))  # предки раньше последователей
    earliest: dict[int, int] = {}
    for n in order:
        earliest[n] = max([plans[n].lower, *(earliest[p] for p in preds[n])])
    latest: dict[int, int] = {}
    for n in reversed(order):
        latest[n] = min([plans[n].upper, *(latest[s] for s in succs[n])])
    slots = _Slots(free.windows)
    need = sum(plans[n].remaining for n in members)
    alone = sum(min(plans[n].remaining, slots.span(earliest[n], latest[n])) for n in members)
    together = slots.union([(earliest[n], latest[n]) for n in members])
    return need, min(alone, together), tuple(sorted(members - {num}))


def _order_key(plan: TaskPlan) -> tuple[int, int, int, int]:
    """Порядок записей: `must`, затем задачи со сроком по сроку, затем без срока, при равенстве — по номеру."""
    task = plan.task
    deadline = int(task.deadline.timestamp()) if task.deadline is not None else 1 << 62
    return (_PRIORITY_FIRST[task.priority], 0 if task.deadline is not None else 1, deadline, task.num)


# подзадача «ядро конфликта правил»


@dataclass(frozen=True, slots=True)
class _Verdict:
    """Исход подзадачи: `conflict` (с ядром), `feasible` (одна со всеми правилами ставится), `free` (не ставится и без
    правил: пустое ядро), `unknown` (лимит, отказ сборки, отмена не в счёт — она пробрасывается)."""

    kind: str
    rules: tuple[int, ...] = ()


_UNKNOWN: Final = _Verdict("unknown")


class _Budget:
    """Расход дорогой части за один `explain`: число подзадач и суммарное детерминированное время решений."""

    __slots__ = ("ceiling", "dtime", "limit", "probes", "tasks")

    def __init__(self, limit: int, ceiling: float) -> None:
        self.limit = limit
        self.ceiling = ceiling
        self.probes = 0
        self.dtime = 0.0
        self.tasks = 0  # сколько задач уже вошло в подзадачи: цепочка из сотни предшественников — подзадача из сотни задач

    def may_probe(self) -> bool:
        return self.probes < self.limit and self.dtime < self.ceiling and self.tasks < PROBE_TASKS

    def may_solve(self) -> bool:
        return self.dtime < self.ceiling


@dataclass(slots=True)
class _Entry:
    """Запись одной задачи в работе: готовая (или запасная, если нужна подзадача) и ранг подзадачи (`None` — не нужна)."""

    plan: TaskPlan
    position: int
    record: Unscheduled
    rank: int | None = None


class _Explainer:
    """Один вызов `explain`: общие значения (занятость окон, предшественники) и ленивые варианты подготовки."""

    def __init__(self, prepared: Prepared, items: Sequence[ScheduleItem], cancel: CancelToken | None) -> None:
        self.prepared = prepared
        self.problem = prepared.problem
        self.params = self.problem.params
        self.grid = prepared.grid
        self.step = self.grid.step_min
        self.cancel = cancel
        self.items = tuple(items)
        self.standing = {item.task for item in items}
        self.preds: dict[int, list[int]] = defaultdict(list)
        for first, then in prepared.dep_edges:
            self.preds[then].append(first)
        self.rule_nums = frozenset(rule.num for rule in self.problem.rules)
        self.hard = any(rule.hard for rule in self.problem.rules)
        limit = self.params.explain_limit
        self.budget = _Budget(limit, min(TOTAL_DTIME, limit * self.params.explain_dtime))
        self.busy = self._busy(items)
        self._variants: dict[tuple[int, frozenset[int]], TaskPlan | None] = {}
        self._free: Prepared | None = None
        self._free_built = False

    # служебное
    def _check(self) -> None:
        if self.cancel is not None:
            self.cancel.raise_if_set()

    def _busy(self, items: Sequence[ScheduleItem]) -> dict[int, list[tuple[int, int, int]]]:
        """Занятость окон сессиями: окно → [(задача, начало, конец)] в слотах."""
        busy: dict[int, list[tuple[int, int, int]]] = defaultdict(list)
        windows = self.prepared.windows  # по возрастанию, не пересекаются
        starts = [window.lo for window in windows]
        for item in items:
            start, end = self.grid.slot_floor(item.start), self.grid.slot_ceil(item.end)
            index = bisect.bisect_right(starts, start) - 1
            if index >= 0 and start < windows[index].hi:
                busy[windows[index].idx].append((item.task, start, end))
        return busy

    def _variant(self, num: int, keep: Collection[int]) -> TaskPlan | None:
        """План задачи при правилах `keep` (номера): та же `prepare`, условие с урезанным списком правил; `None` — отказ сборки."""
        key = (num, frozenset(keep))
        if key not in self._variants:
            kept = tuple(rule for rule in self.problem.rules if rule.num in key[1])
            try:
                sub = prepare(replace(self.problem, rules=kept), focus=num, days=self.prepared.horizon_days, cancel=self.cancel)
                self._variants[key] = sub.plans[num]
            except ModelRefused:
                self._variants[key] = None
        return self._variants[key]

    def _free_prepared(self) -> Prepared | None:
        """Подготовка без правил для всех задач на горизонте основной сборки (один раз за вызов); `None` — отказ сборки."""
        if not self._free_built:
            self._free_built = True
            try:
                self._free = prepare(replace(self.problem, rules=()), days=self.prepared.horizon_days, cancel=self.cancel)
            except ModelRefused:
                self._free = None
        return self._free

    # записи
    def _generic(self, plan: TaskPlan) -> Unscheduled:
        """Запасная запись при сбое разбора задачи."""
        return Unscheduled(plan.num, "no_capacity", need_min=plan.remaining * self.step, free_min=0, demand_min=0)

    def _chain_record(self, num: int, fit: tuple[int, int, tuple[int, ...]]) -> Unscheduled:
        need, free, ancestors = fit
        plans = self.prepared.plans
        main = sorted(ancestors, key=lambda n: (-plans[n].remaining if n in plans else 0, n))[:_COMPETITORS]
        return Unscheduled(num, "chain_no_time", need_min=need * self.step, free_min=free * self.step, tasks=tuple(main))

    def _crowded(self, plan: TaskPlan, *, with_tasks: bool) -> tuple[Unscheduled, bool]:
        """`no_capacity`: сама помещается, но кусок занят чужими сессиями; второе значение — места осталось достаточно."""
        free = plan.capacity if plan.task.splittable else sum(piece.length for piece in plan.cands)
        overlap: dict[int, int] = defaultdict(int)  # чужая задача → слотов в кусках этой задачи
        for piece in plan.cands:
            for other, start, end in self.busy.get(piece.window, ()):
                taken = min(end, piece.hi) - max(start, piece.lo)
                if taken > 0 and other != plan.num:
                    overlap[other] += taken
        demand = sum(overlap.values())
        rivals = tuple(other for other, _ in sorted(overlap.items(), key=lambda pair: (-pair[1], pair[0]))[:_COMPETITORS]) if with_tasks else ()
        record = Unscheduled(
            plan.num, "no_capacity", need_min=plan.remaining * self.step, free_min=free * self.step,
            demand_min=demand * self.step, tasks=rivals,
        )  # fmt: skip
        return record, free - demand >= plan.remaining

    # дешёвые проверки
    def _cheap(self, plan: TaskPlan, position: int) -> _Entry:
        """Причина по арифметике (проверки 1–5, 7–9 из таблицы); для задач, которым могут мешать правила, — запасная запись и ранг."""
        task, num, step = plan.task, plan.num, self.step
        need = plan.remaining * step

        def final(record: Unscheduled, rank: int | None = None) -> _Entry:
            return _Entry(plan, position, record, rank)

        if task.deadline is not None and not task.late_allowed and self.grid.slot_floor(task.deadline) <= self.grid.now_slot:
            return final(Unscheduled(num, "deadline_passed"))
        blockers = tuple(sorted(first for first in self.preds.get(num, ()) if first not in self.standing))
        if blockers:
            return final(Unscheduled(num, "dependency", tasks=blockers))
        base = plan
        pins = self.prepared.pin_rules.get(num, ())
        if pins and plan.reason is not None:
            loosened = self._variant(num, self.rule_nums - set(pins))  # без закреплений, прочие правила остаются
            if loosened is None or loosened.reason is None:  # закрепления — причина (или проверить нечем: они и названы)
                return final(Unscheduled(num, "pin_unavailable", rules=tuple(sorted(pins))))
            base = loosened  # закрепления ни при чём: задача не ставится и без них
        if base.reason == "too_long" and not task.splittable:
            return final(Unscheduled(num, "too_long_for_window", need_min=need, longest_min=(base.longest or 0) * step))
        if base.reason == "session_limits":
            return final(Unscheduled(num, "session_limits", need_min=need, free_min=base.capacity * step))
        if base.reason is not None:  # статические правила оставили задаче слишком мало времени, а без них?
            fallback = Unscheduled(num, "no_time_before_deadline", need_min=need, free_min=base.free * step)
            free = self._free_prepared()
            if free is not None:
                own = free.plans[num]
                if own.reason == "too_long" and not task.splittable:
                    return final(Unscheduled(num, "too_long_for_window", need_min=need, longest_min=(own.longest or 0) * step))
                if own.reason == "session_limits":
                    return final(Unscheduled(num, "session_limits", need_min=need, free_min=own.capacity * step))
                if own.reason in ("no_window", "no_time", "too_long"):
                    return final(Unscheduled(num, "no_time_before_deadline", need_min=need, free_min=own.free * step))
                fit = chain_fit(free, num)
                if fit is not None and fit[1] < fit[0]:
                    return final(self._chain_record(num, fit))
            return final(fallback, 0 if self.hard else None)  # время отрезали правила: ядро скажет, какие
        if self.preds.get(num):  # встаёт сама по себе, но у неё есть предшественники: а цепочка целиком?
            free = self._free_prepared()
            fit = chain_fit(free, num) if free is not None else None
            if fit is not None and fit[1] < fit[0]:
                return final(self._chain_record(num, fit))
        record, room = self._crowded(plan, with_tasks=position < self.params.explain_limit)
        return final(record, (1 if room else 2) if self.hard else None)

    # подзадача
    def _probe(self, num: int) -> _Verdict:
        """Подзадача «ядро конфликта правил» для задачи `num`; отмена пробрасывается."""
        problem, params, cancel = self.problem, self.params, self.cancel
        self.budget.probes += 1
        try:
            sub = prepare(problem, static_rules=False, focus=num, days=self.prepared.horizon_days, cancel=cancel)
            self.budget.tasks += len(sub.plans)
            if not sub.plans[num].can_stand:
                return _UNKNOWN  # без правил не ставится: причина — арифметика, ядро ни при чём
            compiled = compile_problem(
                problem, CompileOptions(focus=num, force=(num,), assume_rules=True, objective=False, placed=self.items),
                cancel=cancel, prepared=sub,
            )  # fmt: skip
        except ModelRefused:
            return _UNKNOWN
        model, literals = compiled.model, compiled.assumptions
        if model.validate():
            log.warning("объяснение задачи T%d: подзадача собрана неверно", num)
            return _UNKNOWN

        def solve(assumed: Collection[int]) -> tuple[int, frozenset[int]]:
            """Одно решение под допущениями `assumed`: статус и ядро (номера правил) при `INFEASIBLE`."""
            model.clear_assumptions()
            model.add_assumptions([literals[rule] for rule in sorted(assumed)])
            solver = cp_model.CpSolver()
            options = solver.parameters
            options.num_workers = 1
            options.random_seed = params.seed
            options.max_deterministic_time = params.explain_dtime
            options.max_time_in_seconds = min(params.wall_max, WALL_CAP)
            options.log_search_progress = False
            if cancel is not None:
                cancel.raise_if_set()
                cancel.attach(solver.stop_search)
            try:
                if cancel is not None:
                    cancel.raise_if_set()
                status = solver.solve(model)
            finally:
                if cancel is not None:
                    cancel.detach()
            if cancel is not None:
                cancel.raise_if_set()
            self.budget.dtime += solver.response_proto.deterministic_time
            if status != cp_model.INFEASIBLE:
                return status, frozenset()
            indices = set(solver.sufficient_assumptions_for_infeasibility())
            return status, frozenset(rule for rule in assumed if literals[rule].Index() in indices)

        def shrink(rest: frozenset[int]) -> frozenset[int] | None:
            if not self.budget.may_solve():
                return None
            status, core = solve(rest)
            return core if status == cp_model.INFEASIBLE else None

        status, core = solve(literals)
        if status in (cp_model.OPTIMAL, cp_model.FEASIBLE):
            return _Verdict("feasible")
        if status != cp_model.INFEASIBLE:
            return _UNKNOWN
        squeezed = squeeze_core(core, shrink) if core else ()
        return _Verdict("conflict", squeezed) if squeezed else _Verdict("free")

    def _settle(self, entry: _Entry, verdict: _Verdict) -> Unscheduled:
        """Запись после подзадачи: ядро — `rules_conflict`; «не ставится и без правил» — арифметика; иначе запасная запись."""
        num = entry.plan.num
        if verdict.kind == "conflict":
            return Unscheduled(num, "rules_conflict", rules=verdict.rules)
        if verdict.kind == "free":
            free = self._free_prepared()
            if free is not None:
                fit = chain_fit(free, num)
                if fit is not None:
                    return self._chain_record(num, fit)
                own = free.plans[num]
                return Unscheduled(num, "no_time_before_deadline", need_min=own.remaining * self.step, free_min=own.free * self.step)
        return entry.record

    # вызов
    def run(self) -> tuple[Unscheduled, ...]:
        pending = sorted((plan for num, plan in self.prepared.plans.items() if num not in self.standing), key=_order_key)
        entries: list[_Entry] = []
        for position, plan in enumerate(pending):
            self._check()
            try:
                entries.append(self._cheap(plan, position))
            except Exception as exc:  # noqa: BLE001 — объяснение не должно превращать годное расписание в отказ
                log.warning("объяснение задачи T%d не удалось: %s", plan.num, type(exc).__name__)
                entries.append(_Entry(plan, position, self._generic(plan)))
        for entry in sorted((e for e in entries if e.rank is not None), key=lambda e: (e.rank, e.position)):
            self._check()
            if not self.budget.may_probe():
                break
            try:
                entry.record = self._settle(entry, self._probe(entry.plan.num))
            except Exception as exc:  # noqa: BLE001 — остаётся запись арифметики
                log.warning("объяснение задачи T%d (подзадача) не удалось: %s", entry.plan.num, type(exc).__name__)
        return tuple(entry.record for entry in entries)


def explain(
    prepared: Prepared,
    items: Sequence[ScheduleItem],
    *,
    cancel: CancelToken | None = None,
) -> tuple[Unscheduled, ...]:
    """Записи «вне расписания» для всех активных задач с остатком, которых нет среди `items`."""
    return _Explainer(prepared, items, cancel).run()
