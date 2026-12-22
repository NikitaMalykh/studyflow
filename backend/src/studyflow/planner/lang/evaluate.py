from __future__ import annotations

import datetime as dt
import itertools
from collections import defaultdict
from collections.abc import Iterable, Mapping
from dataclasses import dataclass, field
from fractions import Fraction
from typing import Any, Final

from ..checks import ModelError, check_choice, check_int, put
from ..limits import DEFAULT_GRID_MINUTES, LATE_PERCENT_MAX
from .scalars import ScalarError, parse_number, parse_stamp, parse_task_id
from .schema import (
    Scope,
    TaskFacts,
    day_ok,
    points_to_fraction,
    referenced_tasks,
    select_tasks,
    time_window,
)


class EvalError(ValueError):
    """Дерево нельзя вычислить: неизвестная операция, делитель ноль и т. п. Проверенное `check` дерево такого не даёт."""


# состояние


@dataclass(frozen=True, slots=True)
class EvalTask:
    """Задача в итоговом расписании.

    `scheduled` — есть хотя бы одна сессия (у выполненной задачи сессий нет); `late` — закончена после срока
    (только у стоящих в расписании). `points` — `None`, если баллов нет (в формулах вносит 0).
    """

    num: int
    course: str | None = None
    kind: str | None = None
    points: Fraction | None = None
    status: str = "active"
    late_percent: int = 0
    scheduled: bool = False
    late: bool = False

    def __post_init__(self) -> None:
        put(
            self,
            num=check_int("задача: номер", self.num, 1),
            points=points_to_fraction(self.points),
            status=check_choice("задача: статус", self.status, ("active", "done")),
            late_percent=check_int("задача: late_percent", self.late_percent, 0, LATE_PERCENT_MAX),
        )
        if not isinstance(self.scheduled, bool) or not isinstance(self.late, bool):
            raise ModelError("задача: scheduled и late — булевы значения")
        if self.late and not self.scheduled:
            raise ModelError(f"T{self.num}: опоздать может только задача, стоящая в расписании")

    @classmethod
    def from_facts(cls, facts: TaskFacts, *, scheduled: bool = False, late: bool = False) -> EvalTask:
        return cls(
            num=facts.num, course=facts.course, kind=facts.kind, points=facts.points, status=facts.status,
            late_percent=facts.late_percent, scheduled=scheduled, late=late,
        )  # fmt: skip

    @property
    def points_value(self) -> Fraction:
        return Fraction(0) if self.points is None else self.points


def credit(task: EvalTask) -> Fraction:
    """Доля зачёта: 1 — выполнена или стоит в срок; `late_percent / 100` — стоит с опозданием; 0 — в расписании нет."""
    if task.status == "done":
        return Fraction(1)
    if not task.scheduled:
        return Fraction(0)
    return Fraction(task.late_percent, 100) if task.late else Fraction(1)


def is_done(task: EvalTask) -> bool:
    """`done(T)` ⇔ `credit(T) = 1`: опоздавшая задача зачтена полностью только при `late_percent = 100`."""
    return credit(task) == 1


def is_scheduled(task: EvalTask) -> bool:
    """`scheduled(T)`: стоит в расписании, в срок или с опозданием; у выполненной ложно."""
    return task.status != "done" and task.scheduled


@dataclass(frozen=True, slots=True)
class EvalSession:
    task: int
    start: dt.datetime
    end: dt.datetime

    def __post_init__(self) -> None:
        for name, value in (("начало", self.start), ("конец", self.end)):
            if not isinstance(value, dt.datetime) or value.tzinfo is None or value.utcoffset() is None:
                raise ModelError(f"сессия T{self.task}: {name} должно быть моментом с поясом")
        if self.end.astimezone(dt.UTC) <= self.start.astimezone(dt.UTC):  # по моментам: при одном `tzinfo` Python сравнивает «настенное» время
            raise ModelError(f"сессия T{self.task}: конец не позже начала")


@dataclass(frozen=True, slots=True)
class Segment:
    """Кусок сессии в пределах одних местных суток (почти всегда — вся сессия).

    `start_min` / `end_min` — время суток по настенным часам (минуты от местной полуночи, конец суток — 1440),
    `minutes` — настоящая длительность; `start` / `end` — моменты (для порядка `order` и `pin`).
    """

    task: int
    day: dt.date
    start_min: Fraction
    end_min: Fraction
    minutes: Fraction
    start: dt.datetime
    end: dt.datetime


def _minutes_of(delta: dt.timedelta) -> Fraction:
    return Fraction(delta.days * 86_400 + delta.seconds, 60) + Fraction(delta.microseconds, 60_000_000)


def _clock(moment: dt.datetime) -> Fraction:
    return Fraction(moment.hour * 3600 + moment.minute * 60 + moment.second, 60) + Fraction(moment.microsecond, 60_000_000)


_EPOCH: Final = dt.datetime(1970, 1, 1, tzinfo=dt.UTC)
_SECOND: Final = dt.timedelta(seconds=1)


def _offset_change(tz: dt.tzinfo, start: dt.datetime, end: dt.datetime) -> dt.datetime | None:
    """Момент перевода часов внутри `(start, end)` (секундная точность) либо `None`.

    Внутри одного куска смещение пояса постоянно, и настенные часы идут равномерно: конец куска по часам — это начало
    плюс его длина. Перевод внутри сессии (пропуск 02:00–03:00 или повтор часа) делит её на два куска, иначе
    «настенный» отрезок `[01:30, 03:30)` покрывал бы несуществующий час, а сессия, кончающаяся в момент перевода назад,
    получала бы конец по часам после перевода. Считается, что в пределах одних суток перевод один.
    """
    before = start.astimezone(tz).utcoffset()
    if (end - dt.timedelta(microseconds=1)).astimezone(tz).utcoffset() == before:
        return None
    low = (start - _EPOCH) // _SECOND  # здесь смещение прежнее: перевод лежит на целой секунде не позже начала
    high = -((_EPOCH - end) // _SECOND)  # здесь смещение уже другое
    while low + 1 < high:
        middle = (low + high) // 2
        if (_EPOCH + dt.timedelta(seconds=middle)).astimezone(tz).utcoffset() == before:
            low = middle
        else:
            high = middle
    change = _EPOCH + dt.timedelta(seconds=high)
    return change if start < change < end else None


def split_session(session: EvalSession, tz: dt.tzinfo) -> list[Segment]:
    """Разделить сессию по местным суткам и по переводу часов: окна не пересекают полночь, поэтому обычно кусок один.

    Все сравнения и разности — по моментам UTC: у двух `datetime` с одним и тем же `tzinfo` Python сравнивает и
    вычитает «настенное» время и не видит перевода часов. У каждого куска смещение пояса постоянно
    (`_offset_change`), поэтому `end_min = start_min + minutes`.
    """
    segments: list[Segment] = []
    cursor = session.start.astimezone(dt.UTC)
    end = session.end.astimezone(dt.UTC)
    for _ in range(400):
        local = cursor.astimezone(tz)
        midnight = dt.datetime.combine(local.date() + dt.timedelta(days=1), dt.time.min, tzinfo=tz).astimezone(dt.UTC)
        stop = min(end, midnight)
        change = _offset_change(tz, cursor, stop)
        if change is not None:
            stop = change
        start_min, minutes = _clock(local), _minutes_of(stop - cursor)
        segments.append(
            Segment(task=session.task, day=local.date(), start_min=start_min, end_min=start_min + minutes, minutes=minutes, start=cursor, end=stop)
        )
        if stop >= end or stop <= cursor:
            break
        cursor = stop
    return segments


@dataclass(frozen=True, eq=False)
class EvalState:
    """Итоговое расписание для вычислителя: задачи, сессии, пояс. Строится один раз, затем только читается."""

    tasks: tuple[EvalTask, ...] = ()
    sessions: tuple[EvalSession, ...] = ()
    tz: dt.tzinfo = dt.UTC
    by_num: Mapping[int, EvalTask] = field(init=False, repr=False)
    segments: tuple[Segment, ...] = field(init=False, repr=False)

    def __post_init__(self) -> None:
        tasks = tuple(self.tasks)
        by_num: dict[int, EvalTask] = {}
        for task in tasks:
            if not isinstance(task, EvalTask):
                raise ModelError(f"состояние: ожидался EvalTask, получено {task!r}")
            if task.num in by_num:
                raise ModelError(f"состояние: T{task.num} повторяется")
            by_num[task.num] = task
        sessions = tuple(self.sessions)
        segments = [seg for session in sessions for seg in split_session(session, self.tz)]
        segments.sort(key=lambda seg: (seg.start, seg.task))
        put(self, tasks=tasks, sessions=sessions, by_num=by_num, segments=tuple(segments))

    @classmethod
    def build(
        cls,
        facts: Iterable[TaskFacts],
        items: Iterable[tuple[int, dt.datetime, dt.datetime]] = (),
        *,
        tz: dt.tzinfo = dt.UTC,
        deadlines: Mapping[int, dt.datetime | None] | None = None,
    ) -> EvalState:
        """Из фактов о задачах и сессий `(задача, начало, конец)`.

        `scheduled` — у задач (не выполненных), у которых есть сессия; `late` — последняя сессия закончилась
        строго позже срока (`deadlines[номер]`; срока нет — не опоздала).
        """
        sessions = [EvalSession(task, start, end) for task, start, end in items]
        last_end: dict[int, dt.datetime] = {}
        for session in sessions:
            end = session.end.astimezone(dt.UTC)
            last_end[session.task] = max(last_end.get(session.task, end), end)
        deadlines = deadlines or {}
        tasks = []
        for fact in facts:
            stands = fact.num in last_end and fact.status != "done"
            deadline = deadlines.get(fact.num)
            late = stands and deadline is not None and last_end[fact.num] > deadline.astimezone(dt.UTC)
            tasks.append(EvalTask.from_facts(fact, scheduled=stands, late=late))
        return cls(tasks=tuple(tasks), sessions=tuple(sessions), tz=tz)

    @classmethod
    def from_model(cls, tasks: Iterable[Any], items: Iterable[Any], tz: dt.tzinfo = dt.UTC) -> EvalState:
        """Из задач (`planner.model.Task`: `num`, `course`, `kind`, `points`, `status`, `late_percent`, `deadline`) и
        сессий (`ScheduleItem`: `task`, `start`, `end`) — так `Problem.tasks` и `Solution.items` превращаются в состояние.

        Одно место, где «стоит в расписании» и «опоздала» выводятся из сессий и срока: `scheduled` — у невыполненной
        задачи есть сессия, `late` — последняя сессия закончилась строго позже срока (срока нет — не опоздала).
        Удалённые задачи пропускаются.
        """
        facts: list[TaskFacts] = []
        deadlines: dict[int, dt.datetime | None] = {}
        for task in tasks:
            if task.status == "deleted":
                continue
            facts.append(TaskFacts(num=task.num, course=task.course, kind=task.kind, points=task.points, status=task.status, late_percent=task.late_percent))
            deadlines[task.num] = task.deadline
        return cls.build(facts, [(item.task, item.start, item.end) for item in items], tz=tz, deadlines=deadlines)

    def task(self, num: int) -> EvalTask | None:
        return self.by_num.get(num)

    def select(self, selector: Mapping[str, Any] | None, scope: Scope | None = None) -> list[EvalTask]:
        """Задачи под канонический отбор `tasks` (или `None` — все) и предмет формулы."""
        return select_tasks(self.tasks, selector, scope)


# числа и условия

_CMP: Final = {
    ">=": lambda a, b: a >= b,
    "<=": lambda a, b: a <= b,
    ">": lambda a, b: a > b,
    "<": lambda a, b: a < b,
    "==": lambda a, b: a == b,
    "!=": lambda a, b: a != b,
}


_day_ok = day_ok  # прежнее имя: фильтр дней один на весь пакет (`schema.day_ok`)


def _floor(value: Fraction) -> int:
    return value.numerator // value.denominator


def _step(node: Mapping[str, Any], x: Fraction, scope: Scope | None, st: EvalState) -> Fraction:
    levels = sorted(((_num(t, st, scope), _num(v, st, scope)) for t, v in node["levels"]), key=lambda pair: pair[0])
    below = _num(node["below"], st, scope) if node.get("below") is not None else Fraction(0)
    value = below
    for threshold, level in levels:
        if threshold <= x:
            value = level
        else:
            break
    return value


def _piecewise(node: Mapping[str, Any], x: Fraction, scope: Scope | None, st: EvalState) -> Fraction:
    pts = sorted(((_num(px, st, scope), _num(py, st, scope)) for px, py in node["points"]), key=lambda pair: pair[0])
    if x <= pts[0][0]:
        return pts[0][1]
    if x >= pts[-1][0]:
        return pts[-1][1]
    for (x0, y0), (x1, y1) in itertools.pairwise(pts):
        if x0 <= x <= x1:
            return y0 + (y1 - y0) * (x - x0) / (x1 - x0)
    raise EvalError("piecewise: точки не упорядочены")  # недостижимо при различных x


def _hours(node: Mapping[str, Any], st: EvalState, scope: Scope | None) -> Fraction:
    chosen = {task.num for task in st.select(node.get("tasks"), scope)}
    minutes = sum((seg.minutes for seg in st.segments if seg.task in chosen and _day_ok(node, seg.day)), Fraction(0))
    return minutes / 60


def _num(node: Any, st: EvalState, scope: Scope | None) -> Fraction:
    if not isinstance(node, Mapping):
        try:
            return parse_number(node)
        except ScalarError as exc:
            raise EvalError(str(exc)) from None
    op = node.get("op")
    if op in ("points", "count", "total", "total_points"):
        chosen = st.select(node.get("tasks"), scope)
        if op == "points":
            return sum((task.points_value * credit(task) for task in chosen), Fraction(0))
        if op == "count":
            return Fraction(sum(1 for task in chosen if is_done(task)))
        if op == "total":
            return Fraction(len(chosen))
        return sum((task.points_value for task in chosen), Fraction(0))
    if op == "hours":
        return _hours(node, st, scope)
    if op in ("add", "sub", "mul", "min", "max", "div"):
        args = [_num(arg, st, scope) for arg in node["args"]]
        if op == "add":
            return sum(args, Fraction(0))
        if op == "sub":
            return args[0] - args[1]
        if op == "mul":
            result = Fraction(1)
            for value in args:
                result *= value
            return result
        if op == "min":
            return min(args)
        if op == "max":
            return max(args)
        if args[1] == 0:
            raise EvalError("деление на ноль")
        return args[0] / args[1]
    if op in ("floor", "ceil", "round"):
        value = _num(node["arg"], st, scope)
        if op == "floor":
            return Fraction(_floor(value))
        if op == "ceil":
            return Fraction(-_floor(-value))
        return Fraction(_floor(value + Fraction(1, 2)))  # половины вверх, не банковское округление
    if op == "if":
        return _num(node["then"] if _bool(node["cond"], st, scope) else node["else"], st, scope)
    if op == "step":
        return _step(node, _num(node["x"], st, scope), scope, st)
    if op == "piecewise":
        return _piecewise(node, _num(node["x"], st, scope), scope, st)
    raise EvalError(f"операция {op!r} не числовая")


def _bool(node: Any, st: EvalState, scope: Scope | None) -> bool:
    if not isinstance(node, Mapping):
        raise EvalError(f"ожидалось условие, получено {node!r}")
    op = node.get("op")
    if op in _CMP:
        left, right = (_num(arg, st, scope) for arg in node["args"])
        return bool(_CMP[op](left, right))
    if op == "and":
        return all(_bool(arg, st, scope) for arg in node["args"])
    if op == "or":
        return any(_bool(arg, st, scope) for arg in node["args"])
    if op == "not":
        return not _bool(node["arg"], st, scope)
    if op in ("scheduled", "done"):
        task = st.task(parse_task_id(node["task"]))
        if task is None:
            return False  # задачи нет в состоянии (удалена): условие ложно
        return is_scheduled(task) if op == "scheduled" else is_done(task)
    raise EvalError(f"операция {op!r} не условие")


def evaluate_num(node: Any, state: EvalState, *, scope: Scope | None = None) -> Fraction:
    """Значение числового дерева на итоговом расписании, точной дробью.

    `scope` — предмет формулы (`Scope.of("Физика")`; `Scope.of(None)` — задачи без предмета): отбор `tasks`
    неявно сужается им. Правила (`if` с условием) работают без `scope`.
    """
    try:
        return _num(node, state, scope)
    except (KeyError, TypeError, IndexError, ZeroDivisionError, ScalarError) as exc:
        raise EvalError(f"дерево не вычисляется ({type(exc).__name__}: {exc}); проверьте его check_formula") from None


def evaluate_bool(node: Any, state: EvalState, *, scope: Scope | None = None) -> bool:
    """Истинность условия на итоговом расписании."""
    try:
        return _bool(node, state, scope)
    except (KeyError, TypeError, IndexError, ZeroDivisionError, ScalarError) as exc:
        raise EvalError(f"дерево не вычисляется ({type(exc).__name__}: {exc}); проверьте его check_rule") from None


# баллы предметов


def expected_points(grading: Mapping[str, Mapping[str, Any]], state: EvalState) -> Fraction:
    """Итоговые ожидаемые баллы: сумма формул предметов + баллы зачтённых задач без формулы предмета.

    `grading` — `{ключ предмета: {"course": …, "formula": дерево}}`; ключ — нормализованный предмет, `""` —
    формула задач без предмета. Предмет без формулы вносит `Σ points · credit` по своим задачам (включая задачи без
    предмета, пока своей формулы для них нет). Пока формул нет вовсе — сумма баллов зачтённых задач.
    """
    scopes = {Scope.of(key): entry["formula"] for key, entry in grading.items()}
    total = Fraction(0)
    for scope, formula in scopes.items():
        total += evaluate_num(formula, state, scope=scope)
    for task in state.tasks:
        if Scope.of(task.course) not in scopes:
            total += task.points_value * credit(task)
    return total


def has_points(grading: Mapping[str, Mapping[str, Any]], state: EvalState) -> bool:
    """Есть ли у условия баллы: задана хотя бы одна формула либо хотя бы у одной задачи баллы заданы (`points is not None`).

    Без них `Solution.points` — `None`, а не «0.00»: итог не определён, а не равен нулю.
    """
    return bool(grading) or any(task.points is not None for task in state.tasks)


# утверждения

_FLAG: Final = "flag"
_MINUTES: Final = "min"
_COUNT: Final = "count"


@dataclass(frozen=True, slots=True)
class Violation:
    """Мера нарушения правила. `unit`: `min` — минуты работы, `count` — число лишних задач, `flag` — «нарушено / нет».

    `amount` равен нулю тогда и только тогда, когда правило выполнено (`violated = False`); у `flag` он 0 или 1.
    В `Solution.soft_violations` пара `(правило, amount)` у `unit = min`, и `(правило, None)` у остальных.
    """

    violated: bool
    amount: int = 0
    unit: str = _FLAG


def _int_ceil(value: Fraction) -> int:
    return -_floor(-value)


def _flag(violated: bool) -> Violation:
    return Violation(violated, 1 if violated else 0, _FLAG)


_window = time_window  # прежнее имя: время суток правила — `schema.time_window`


def _overlap(seg: Segment, window: tuple[int, int]) -> Fraction:
    return max(Fraction(0), min(seg.end_min, window[1]) - max(seg.start_min, window[0]))


def _selected_segments(node: Mapping[str, Any], st: EvalState) -> list[Segment]:
    chosen = {task.num for task in st.select(node.get("tasks"))}
    return [seg for seg in st.segments if seg.task in chosen]


def _per_day(node: Mapping[str, Any], st: EvalState) -> dict[dt.date, list[Segment]]:
    days: dict[dt.date, list[Segment]] = defaultdict(list)
    for seg in _selected_segments(node, st):
        if _day_ok(node, seg.day):
            days[seg.day].append(seg)
    return days


def _excess_minutes(total: Fraction, limit_min: Fraction, grid: int) -> int:
    """Слоты сверх лимита, в минутах: сессии лежат на сетке, лимит округляется вниз до слота."""
    over = _int_ceil(total / grid) - _floor(limit_min / grid)
    return max(0, over) * grid


def measure_rule(node: Mapping[str, Any], state: EvalState, *, grid_minutes: int = DEFAULT_GRID_MINUTES) -> Violation:
    """Нарушено ли каноническое правило на итоговом расписании и насколько."""
    op = node.get("op")
    try:
        return _measure(op, node, state, grid_minutes)
    except (KeyError, TypeError, IndexError, ZeroDivisionError, ScalarError) as exc:
        raise EvalError(f"правило не вычисляется ({type(exc).__name__}: {exc}); проверьте его check_rule") from None


def _measure(op: Any, node: Mapping[str, Any], st: EvalState, grid: int) -> Violation:
    if op == "no_work":
        window = _window(node)
        segs = [seg for seg in _selected_segments(node, st) if _day_ok(node, seg.day)]
        amount = sum((seg.minutes if window is None else _overlap(seg, window) for seg in segs), Fraction(0))
        return Violation(amount > 0, _int_ceil(amount), _MINUTES)
    if op == "only_work":
        window = _window(node)
        outside = Fraction(0)
        for seg in _selected_segments(node, st):
            if not _day_ok(node, seg.day):
                outside += seg.minutes
            elif window is not None:
                outside += seg.minutes - min(seg.minutes, _overlap(seg, window))
        return Violation(outside > 0, _int_ceil(outside), _MINUTES)
    if op == "max_hours_per_day":
        limit = Fraction(parse_number(node["hours"])) * 60
        totals = {day: sum((seg.minutes for seg in segs), Fraction(0)) for day, segs in _per_day(node, st).items()}
        violated = any(total > limit for total in totals.values())
        return Violation(violated, sum(_excess_minutes(total, limit, grid) for total in totals.values()), _MINUTES)
    if op == "max_tasks_per_day":
        limit = int(parse_number(node["limit"]))
        counts = [len({seg.task for seg in segs}) for segs in _per_day(node, st).values()]
        over = sum(max(0, n - limit) for n in counts)
        return Violation(over > 0, over, _COUNT)
    if op == "max_hours_per_week":
        limit = Fraction(parse_number(node["hours"])) * 60
        weeks: dict[tuple[int, int], Fraction] = defaultdict(Fraction)
        for seg in _selected_segments(node, st):
            weeks[seg.day.isocalendar()[:2]] += seg.minutes
        violated = any(total > limit for total in weeks.values())
        return Violation(violated, sum(_excess_minutes(total, limit, grid) for total in weeks.values()), _MINUTES)
    if op == "order":
        first, then = parse_task_id(node["first"]), parse_task_id(node["then"])
        if first == then:
            return _flag(False)  # `check_rule` такого не пропускает; компилятор такое правило не применяет, и вычислитель обязан с ним согласиться
        a = [seg for seg in st.segments if seg.task == first]
        b = [seg for seg in st.segments if seg.task == then]
        if not a or not b or first not in st.by_num or then not in st.by_num:
            return _flag(False)  # «если стоят обе»: правило не действует
        return _flag(min(seg.start for seg in b) < max(seg.end for seg in a))
    if op == "pin":
        task = parse_task_id(node["task"])
        own = [seg for seg in st.segments if seg.task == task]
        if not own or task not in st.by_num:
            return _flag(False)
        day, minutes = parse_stamp(node["start"])
        earliest = min(own, key=lambda seg: seg.start)
        return _flag((earliest.day, earliest.start_min) != (day, minutes))
    if op == "all_of":
        return _flag(any(_measure(item.get("op"), item, st, grid).violated for item in node["rules"]))
    if op == "any_of":
        return _flag(all(_measure(item.get("op"), item, st, grid).violated for item in node["rules"]))
    if op == "if":
        branch = node["then"] if _bool(node["cond"], st, None) else node.get("else")
        if branch is None:
            return _flag(False)
        return _flag(_measure(branch.get("op"), branch, st, grid).violated)
    raise EvalError(f"операция {op!r} не утверждение")


def evaluate_rule(node: Mapping[str, Any], state: EvalState) -> bool:
    """Выполнено ли каноническое правило на итоговом расписании (жёсткая проверка `verify`)."""
    return not measure_rule(node, state).violated


def referenced_but_missing(node: Any, state: EvalState | Iterable[int]) -> frozenset[int]:
    """Номера задач, на которые ссылается дерево, но которых нет среди существующих (`inactive_refs` отчёта).

    `state` — итоговое состояние (`EvalState`) либо просто номера существующих задач (активных и выполненных).
    """
    existing = state.by_num if isinstance(state, EvalState) else set(state)
    return frozenset(num for num in referenced_tasks(node) if num not in existing)
