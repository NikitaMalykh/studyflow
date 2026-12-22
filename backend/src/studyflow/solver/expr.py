from __future__ import annotations

import datetime as dt
import itertools
import json
import math
import numbers
from collections.abc import Callable, Mapping, Sequence
from dataclasses import dataclass
from fractions import Fraction
from functools import partial
from types import MappingProxyType
from typing import TYPE_CHECKING, Any, Final, Protocol, runtime_checkable

from ortools.sat.python import cp_model

from studyflow.planner.lang import (
    BoundsEnv,
    BoundsError,
    Interval,
    day_ok,
    dependence,
    referenced_tasks,
    select_tasks,
    tree_bounds,
)
from studyflow.planner.lang.schema import DEP_SCHEDULE, children
from studyflow.planner.limits import MAX_LIST_ITEMS, NUMBER_LIMIT, OBJECTIVE_LIMIT

if TYPE_CHECKING:
    from studyflow.planner.lang import Scope
    from studyflow.planner.model import Task
    from .problem import Problem

__all__ = ["Budget", "ExprCompiler", "Leaves", "Lit", "ModelTooLarge", "Num"]

Lit = cp_model.LiteralT  # литерал: булева переменная, её отрицание или константа (в наших результатах — Python bool)
LinearExprT = cp_model.LinearExprT

_VAR_LIMIT: Final = OBJECTIVE_LIMIT  # CP-SAT не принимает области вне ±2^62: потолок границ переменных
# Аргумент `add` / `sub` / `min` / `max` / `if`, приведённый к знаменателю узла, обязан укладываться в 2^56: тогда сумма
# до `MAX_LIST_ITEMS` таких слагаемых в одном ограничении ещё не выходит за 2^62. `lang.bounds` проверяет только сам узел.
_ARG_LIMIT: Final = OBJECTIVE_LIMIT // MAX_LIST_ITEMS
_SCALED_OPS: Final = frozenset({"add", "sub", "min", "max", "if"})  # аргументы приводятся к знаменателю узла
_Key = tuple[str | None, str]  # (предмет или None, каноническая запись узла)


# листья расписания


@runtime_checkable
class Leaves(Protocol):
    """Что формулы знают о расписании. Реализует B-core (над своими переменными), использует `expr`."""

    def scheduled(self, task: int) -> Lit:
        """Задача стоит в расписании (в срок или с опозданием). У выполненной (status=done) — константа False."""
        ...

    def on_time(self, task: int) -> Lit:
        """credit(T) = 1: задача выполнена (константа True) либо стоит и закончена не позже срока."""
        ...

    def late(self, task: int) -> Lit:
        """credit(T) = late_percent/100: стоит и закончена после срока. Только у late_allowed, иначе константа False.

        Инварианты: on_time и late не бывают истинны вместе; у невыполненной scheduled == (on_time или late).
        """
        ...

    def hours(self, tasks: Sequence[int], day_ok: Callable[[dt.date], bool]) -> LinearExprT:
        """Слотов работы (не часов!) отобранных задач в местные дни d, для которых day_ok(d); 0 допустим.

        Компилятор правил сам переведёт слоты в часы (знаменатель `hours` из lang.bounds).
        """
        ...


# результат и счётчики


@dataclass(frozen=True, slots=True, eq=False)
class Num:
    """Число: значение = `num / den`; `lo` / `hi` — границы числителя (включительно), из `lang.bounds`.

    `eq=False`: сравнение выражений CP-SAT даёт не `bool`, а ограничение, поэтому `==` — по тождеству объекта.
    Числитель — Python `int`, если значение известно (константа), иначе линейное выражение CP-SAT.
    """

    num: LinearExprT
    den: int
    lo: int
    hi: int


class ModelTooLarge(Exception):
    """Бюджет термов (`SolveParams.max_terms`) или размер модели (`max_model_size`) исчерпаны.

    `kind` — что именно исчерпано: `"terms"` (бюджет термов) или `"size"` (ограничения и члены сумм).
    Текст — для журнала разработчика, пользователю не показывается.
    """

    def __init__(self, message: str, *, kind: str = "terms") -> None:
        super().__init__(message)
        self.kind = kind


def _count_arg(name: str, value: Any) -> int:
    if isinstance(value, bool) or not isinstance(value, int) or value < 0:
        raise ValueError(f"{name}: ожидалось целое число не меньше нуля, получено {value!r}")
    return value


class Budget:
    """Общий счётчик термов деревьев правил и формул (поправка security-resources/A2) и размера модели.

    Один объект на сборку: им пользуются и `ExprCompiler`, и B-core при построении правил под литералами, поэтому
    `spent` растёт монотонно и по приросту можно найти самые дорогие правила (`stats["heavy_rules"]`).

    * `spend(n)` — потратить `n` термов; если `spent + n > limit` — `ModelTooLarge`, счёт не меняется.
    * `add_size(n)` — учесть `n` единиц размера модели (ограничения и члены сумм); если задан `size_limit` и
      `size + n > size_limit` — `ModelTooLarge`, счёт не меняется. Без `size_limit` предел проверяет вызывающий
      (`ExprCompiler` берёт `problem.params.max_model_size`).
    """

    __slots__ = ("_limit", "_size", "_size_limit", "_spent")

    def __init__(self, limit: int, *, size_limit: int | None = None) -> None:
        self._limit = _count_arg("limit", limit)
        self._size_limit = None if size_limit is None else _count_arg("size_limit", size_limit)
        self._spent = 0
        self._size = 0

    @property
    def limit(self) -> int:
        return self._limit

    @property
    def spent(self) -> int:
        return self._spent

    def spend(self, n: int = 1) -> None:
        n = _count_arg("n", n)
        if self._spent + n > self._limit:
            raise ModelTooLarge(f"правила и формулы слишком велики: {self._spent + n} термов при пределе {self._limit}")
        self._spent += n

    @property
    def size_limit(self) -> int | None:
        return self._size_limit

    @property
    def size(self) -> int:
        return self._size

    def add_size(self, n: int = 1) -> None:
        n = _count_arg("n", n)
        if self._size_limit is not None and self._size + n > self._size_limit:
            raise ModelTooLarge(
                f"модель слишком велика: {self._size + n} единиц размера при пределе {self._size_limit}", kind="size"
            )
        self._size += n


# малые помощники

# Сравнения: операция → (основа, поменять операнды, отрицать). `>` и `<` — отрицания `<=` и `>=`, `!=` — отрицание `==`:
# у пары операций общий литерал и одна пара ограничений.
_CMP_BASE: Final = MappingProxyType(
    {
        ">=": ("ge", False, False),
        "<=": ("ge", True, False),
        ">": ("ge", True, True),
        "<": ("ge", False, True),
        "==": ("eq", False, False),
        "!=": ("eq", False, True),
    }
)


def _whole(value: Fraction, what: str) -> int:
    """Целое значение дроби; нецелое — нарушение инварианта (знаменатель из `bounds` обязан это гарантировать)."""
    if value.denominator != 1:
        raise AssertionError(f"{what}: ожидалось целое, получено {value}")
    return value.numerator


def _too_big() -> BoundsError:
    return BoundsError(
        "number_too_big", "числа слишком велики или дроби слишком мелки; округлите коэффициенты или упростите формулу"
    )


def _lcm(first: int, second: int) -> int:
    return first // math.gcd(first, second) * second


def _op_name(node: Any) -> str:
    op = node.get("op") if isinstance(node, Mapping) else None
    return repr(op)[:40]


def _norm_lit(value: Any) -> Lit:
    """Литерал от `Leaves`: числа 0 / 1 и numpy-булевы превращаются в Python `bool`, остальное — как есть."""
    if isinstance(value, bool):
        return value
    if isinstance(value, numbers.Integral):
        if int(value) not in (0, 1):
            raise ValueError(f"литерал листа: допустимы 0 и 1, получено {value!r}")
        return bool(int(value))
    return value


def _negate(lit: Lit) -> Lit:
    return (not lit) if isinstance(lit, bool) else ~lit


def _sum(parts: Sequence[LinearExprT]) -> LinearExprT:
    """Сумма целых и выражений: константы складываются, без переменных остаётся `int`."""
    const = 0
    exprs: list[Any] = []
    for part in parts:
        if isinstance(part, int):
            const += part
        else:
            exprs.append(part)
    if not exprs:
        return const
    total = exprs[0] if len(exprs) == 1 else cp_model.LinearExpr.sum(exprs)
    return total + const if const else total


def _weighted(terms: Sequence[tuple[Lit, int]], const: int = 0) -> LinearExprT:
    """`const + Σ коэффициент · литерал`: литералы-константы и нулевые коэффициенты сворачиваются."""
    lits: list[Any] = []
    coefs: list[int] = []
    for lit, coef in terms:
        if coef == 0:
            continue
        if isinstance(lit, bool):
            if lit:
                const += coef
            continue
        lits.append(lit)
        coefs.append(coef)
    if not lits:
        return const
    expr = cp_model.LinearExpr.weighted_sum(lits, coefs)
    return expr + const if const else expr


def _members(proto: Any) -> int:
    """Члены ограничения: переменные и литералы, литералы включения; у `lin_max` / `lin_min` — по одному на аргумент."""
    members = len(proto.enforcement_literal)
    if proto.has_linear():
        return members + len(proto.linear.vars)
    if proto.has_bool_or():
        return members + len(proto.bool_or.literals)
    if proto.has_bool_and():
        return members + len(proto.bool_and.literals)
    if proto.has_lin_max():
        exprs = proto.lin_max.exprs
        return members + len(proto.lin_max.target.vars) + len(exprs) + sum(len(expr.vars) for expr in exprs)
    return members + 1


def _step_value(levels: Sequence[tuple[Fraction, Fraction]], below: Fraction, x: Fraction) -> Fraction:
    """Значение `step` в точке: наибольший порог не выше `x` (порог включается); ниже всех — `below`."""
    value = below
    for threshold, level in levels:
        if threshold <= x:
            value = level
        else:
            break
    return value


def _piecewise_value(points: Sequence[tuple[Fraction, Fraction]], x: Fraction) -> Fraction:
    """Значение ломаной: вне крайних точек постоянна, между ними — линейная интерполяция."""
    if x <= points[0][0]:
        return points[0][1]
    if x >= points[-1][0]:
        return points[-1][1]
    for (x0, y0), (x1, y1) in itertools.pairwise(points):
        if x0 <= x <= x1:
            return y0 + (y1 - y0) * (x - x0) / (x1 - x0)
    raise AssertionError("точки ломаной не упорядочены")


def _span(num: Num) -> tuple[int, int]:
    """Границы числителя: у константы — её значение, иначе `lo` / `hi`."""
    if isinstance(num.num, int):
        return num.num, num.num
    return num.lo, num.hi


def _range(num: Num) -> tuple[Fraction, Fraction]:
    """Границы значения: у константы — точка, иначе `lo / den` … `hi / den`."""
    low, high = _span(num)
    return Fraction(low, num.den), Fraction(high, num.den)


def _decide(base: str, left: tuple[Fraction, Fraction], right: tuple[Fraction, Fraction]) -> bool | None:
    """Решается ли сравнение границами операндов: `True` / `False` либо `None` (зависит от расписания)."""
    (left_lo, left_hi), (right_lo, right_hi) = left, right
    if base == "ge":
        if left_lo >= right_hi:
            return True
        if left_hi < right_lo:
            return False
        return None
    if left_lo == left_hi == right_lo == right_hi:
        return True
    if left_hi < right_lo or right_hi < left_lo:
        return False
    return None


# компилятор


class ExprCompiler:
    """Компилятор чисел и условий в CP-SAT."""

    def __init__(self, model: cp_model.CpModel, problem: Problem, leaves: Leaves, *, budget: Budget) -> None:
        self._model = model
        self._problem = problem
        self._leaves = leaves
        self._budget = budget
        self._tasks: dict[int, Task] = {task.num: task for task in problem.tasks}
        self._size_limit: int = problem.params.max_model_size
        self._added = 0
        self._envs: dict[str | None, BoundsEnv] = {}
        self._bounds: dict[_Key, Interval | None] = {}
        self._nums: dict[_Key, Num] = {}
        self._lits: dict[_Key, Lit] = {}
        self._cmps: dict[tuple[Any, ...], Lit] = {}
        self._num_ops: dict[str, Callable[[Mapping[str, Any], Scope | None, Interval], Num]] = {
            "points": self._h_points,
            "count": self._h_count,
            "hours": self._h_hours,
            "add": self._h_add,
            "sub": self._h_sub,
            "mul": self._h_mul,
            "div": self._h_div,
            "min": partial(self._h_minmax, is_min=True),
            "max": partial(self._h_minmax, is_min=False),
            "floor": partial(self._h_round, how="floor"),
            "ceil": partial(self._h_round, how="ceil"),
            "round": partial(self._h_round, how="round"),
            "if": self._h_if,
            "step": self._h_step,
            "piecewise": self._h_piecewise,
        }
        self._cond_ops: dict[str, Callable[[Mapping[str, Any], Scope | None], Lit]] = {
            **{op: self._c_cmp for op in _CMP_BASE},
            "and": partial(self._c_and_or, is_and=True),
            "or": partial(self._c_and_or, is_and=False),
            "not": self._c_not,
            "scheduled": self._c_scheduled,
            "done": self._c_done,
        }

    # публичный интерфейс

    @property
    def budget(self) -> Budget:
        return self._budget

    @property
    def size(self) -> int:
        """Сколько единиц размера модели добавил этот компилятор (ограничения и их члены)."""
        return self._added

    def num(self, node: Any, *, scope: Scope | None = None) -> Num:
        """Число (JSON-число или узел NUM канонического вида); `scope` — сужение отбора предметом формулы БРС."""
        hit = self._nums.get(self._key(node, scope))
        if hit is not None:
            return hit
        self._precheck(node, scope)
        return self._num(node, scope)

    def cond(self, node: Any, *, scope: Scope | None = None) -> Lit:
        """Условие (узел BOOL): литерал, связанный с условием В ОБЕ СТОРОНЫ; константа — Python `bool`."""
        key = self._key(node, scope)
        if key in self._lits:
            return self._lits[key]
        self._precheck(node, scope)
        return self._cond(node, scope)

    def check_cond(self, node: Any) -> None:
        """Проверить условие по числам, ничего не добавляя в модель: не проходит — `BoundsError` (как у `cond`)."""
        self._precheck(node, None)

    # ключи, границы, счётчики

    @staticmethod
    def _key(node: Any, scope: Scope | None) -> _Key:
        text = json.dumps(node, sort_keys=True, separators=(",", ":"), ensure_ascii=False)
        return (None if scope is None else scope.course, text)

    def _env(self, scope: Scope | None) -> BoundsEnv:
        name = None if scope is None else scope.course
        env = self._envs.get(name)
        if env is None:
            env = BoundsEnv.from_tasks(
                self._problem.tasks,
                scope=scope,
                grid_minutes=self._problem.grid_minutes,
                horizon_days=self._problem.horizon_days_max,
            )
            self._envs[name] = env
        return env

    def _interval(self, node: Any, scope: Scope | None) -> Interval | None:
        """Границы узла из `lang.bounds` (запоминаются); у условий и утверждений — `None`."""
        key = self._key(node, scope)
        if key not in self._bounds:
            try:
                self._bounds[key] = tree_bounds(node, self._env(scope))
            except (KeyError, TypeError, IndexError, AttributeError) as exc:
                raise ValueError(f"дерево не каноническое: {type(exc).__name__}: {exc}") from None
        return self._bounds[key]

    def _precheck(self, node: Any, scope: Scope | None) -> None:
        """Всё, что может отвергнуть дерево по числам, — до первого ограничения: границы узлов и приведение аргументов.

        `lang.bounds` проверяет сами узлы, но не числители аргументов `add` / `sub` / `min` / `max` / `if`, умноженные
        на общий знаменатель узла: при очень разных знаменателях они могут выйти за 2^50. Такое дерево — тоже
        `BoundsError("number_too_big")`, и модель при этом не тронута.
        """
        self._interval(node, scope)
        self._check_scaling(node, scope, "")

    def _check_scaling(self, node: Any, scope: Scope | None, path: str) -> None:
        if not isinstance(node, Mapping):
            return
        iv = self._interval(node, scope)
        if iv is not None and iv.lo == iv.hi:  # узел свёрнётся в константу, детей никто не компилирует
            return
        for child_path, child in children(node, path):
            self._check_scaling(child, scope, child_path)
            if iv is None or node.get("op") not in _SCALED_OPS:
                continue
            child_iv = self._interval(child, scope)
            if child_iv is None or iv.den % child_iv.den:
                continue
            if max(abs(child_iv.num_lo), abs(child_iv.num_hi)) * (iv.den // child_iv.den) > _ARG_LIMIT:
                error = _too_big()
                error.path = child_path
                raise error

    def _account(self, constraint: cp_model.Constraint) -> None:
        """Учесть в размере модели только что добавленное ограничение (после литералов включения)."""
        units = 1 + _members(constraint.proto)
        self._added += units
        self._budget.add_size(units)
        if self._budget.size_limit is None and self._budget.size > self._size_limit:
            raise ModelTooLarge(
                f"модель слишком велика: {self._budget.size} единиц размера при пределе {self._size_limit}", kind="size"
            )

    def _constraint(self, constraint: cp_model.Constraint, *enforce: Lit) -> None:
        if enforce:
            constraint.only_enforce_if(*enforce)
        self._account(constraint)

    def _int_var(self, low: int, high: int) -> cp_model.IntVar:
        if low > high:
            raise AssertionError(f"пустая область переменной [{low}, {high}]")
        if max(abs(low), abs(high)) > _VAR_LIMIT:
            raise _too_big()
        return self._model.new_int_var(low, high, "")

    def _bool_var(self) -> cp_model.IntVar:
        return self._model.new_bool_var("")

    def _min_eq(self, target: Any, exprs: Sequence[Any]) -> None:
        self._constraint(self._model.add_min_equality(target, list(exprs)))

    def _max_eq(self, target: Any, exprs: Sequence[Any]) -> None:
        self._constraint(self._model.add_max_equality(target, list(exprs)))

    # числа

    def _num(self, node: Any, scope: Scope | None) -> Num:
        key = self._key(node, scope)
        hit = self._nums.get(key)
        if hit is not None:
            return hit
        iv = self._interval(node, scope)
        if iv is None:
            raise ValueError(f"ожидалось число, получено условие или утверждение {_op_name(node)}")
        if iv.lo == iv.hi:  # значение известно по границам: детей не компилируем
            self._budget.spend(1)
            result = self._const(iv.lo, iv)
        else:
            handler = self._num_ops.get(node.get("op")) if isinstance(node, Mapping) else None
            if handler is None:
                raise ValueError(f"неизвестная числовая операция {_op_name(node)}")
            result = handler(node, scope, iv)
        if isinstance(result.num, int) and not iv.num_lo <= result.num <= iv.num_hi:
            raise AssertionError(f"константа {result.num} вне границ узла [{iv.num_lo}, {iv.num_hi}]")
        self._nums[key] = result
        return result

    @staticmethod
    def _mk(expr: LinearExprT, iv: Interval) -> Num:
        return Num(expr, iv.den, iv.num_lo, iv.num_hi)

    def _const(self, value: Fraction, iv: Interval) -> Num:
        return self._mk(_whole(value * iv.den, "числитель константы"), iv)

    @staticmethod
    def _align(num: Num, den: int) -> LinearExprT:
        """Числитель, приведённый к знаменателю `den` (кратному `num.den`); результат больше 2^56 — `BoundsError`."""
        mult, rest = divmod(den, num.den)
        if rest:
            raise AssertionError(f"знаменатель {den} не кратен знаменателю аргумента {num.den}")
        if mult == 1:
            return num.num
        low, high = _span(num)
        if max(abs(low), abs(high)) * mult > _ARG_LIMIT:
            raise _too_big()
        return num.num * mult

    def _scaled(self, child: Num, factor: Fraction, iv: Interval) -> Num:
        """`child · factor` в знаменателе узла: множитель числителя обязан быть целым."""
        mult = _whole(factor * iv.den / child.den, "множитель числителя")
        low, high = _span(child)
        if max(abs(low), abs(high)) * abs(mult) > NUMBER_LIMIT:
            raise _too_big()
        return self._mk(child.num * mult, iv)

    def _constant(self, node: Any, scope: Scope | None) -> Fraction:
        """Значение узла, не зависящего от расписания (порог, значение ступени, точка ломаной, делитель): из данных."""
        if dependence(node) >= DEP_SCHEDULE:
            raise ValueError("ожидалась константа, а узел зависит от расписания (дерево не каноническое)")
        return self._env(scope).value(node)

    def _select(self, node: Mapping[str, Any], scope: Scope | None) -> list[Task]:
        return select_tasks(self._problem.tasks, node.get("tasks"), scope)

    def _on_time(self, task: int) -> Lit:
        return _norm_lit(self._leaves.on_time(task))

    def _late(self, task: int) -> Lit:
        return _norm_lit(self._leaves.late(task))

    def _h_points(self, node: Mapping[str, Any], scope: Scope | None, iv: Interval) -> Num:
        """`points` = Σ points(T)·credit(T): коэффициент на `on_time` и `late` (доля `late_percent`) в знаменателе узла."""
        den = iv.den
        items = [(task, Fraction(task.points)) for task in self._select(node, scope) if task.points]
        self._budget.spend(1 + len(items))
        const = 0
        terms: list[tuple[Lit, int]] = []
        for task, points in items:
            if task.status == "done":
                const += _whole(points * den, "баллы выполненной задачи")
                continue
            terms.append((self._on_time(task.num), _whole(points * den, "баллы задачи")))
            if task.late_percent:
                late = self._late(task.num)
                if late is not False:
                    terms.append((late, _whole(points * task.late_percent / 100 * den, "баллы опоздавшей задачи")))
        return self._mk(_weighted(terms, const), iv)

    def _h_count(self, node: Mapping[str, Any], scope: Scope | None, iv: Interval) -> Num:
        """`count` — задачи отбора с `credit = 1`: выполненные, в срок, а при `late_percent = 100` и опоздавшие."""
        tasks = self._select(node, scope)
        self._budget.spend(1 + len(tasks))
        const = 0
        terms: list[tuple[Lit, int]] = []
        for task in tasks:
            if task.status == "done":
                const += 1
                continue
            terms.append((self._on_time(task.num), 1))
            if task.late_percent == 100:
                terms.append((self._late(task.num), 1))
        return self._mk(_weighted(terms, const), iv)

    def _h_hours(self, node: Mapping[str, Any], scope: Scope | None, iv: Interval) -> Num:
        """`hours`: слоты от `Leaves.hours` × (минуты слота · знаменатель / 60) — целый коэффициент."""
        active = [task.num for task in self._select(node, scope) if task.status == "active"]
        self._budget.spend(1 + len(active))  # `active` не пуст: без активных задач границы `hours` — точка, узел уже свёрнут
        slots = self._leaves.hours(active, partial(day_ok, node))
        mult = _whole(Fraction(self._problem.grid_minutes * iv.den, 60), "множитель часов")
        return self._mk(slots * mult, iv)

    def _h_add(self, node: Mapping[str, Any], scope: Scope | None, iv: Interval) -> Num:
        args = node["args"]
        self._budget.spend(len(args))
        return self._mk(_sum([self._align(self._num(arg, scope), iv.den) for arg in args]), iv)

    def _h_sub(self, node: Mapping[str, Any], scope: Scope | None, iv: Interval) -> Num:
        left, right = node["args"]
        self._budget.spend(2)
        first, second = self._num(left, scope), self._num(right, scope)
        return self._mk(self._align(first, iv.den) - self._align(second, iv.den), iv)

    def _h_mul(self, node: Mapping[str, Any], scope: Scope | None, iv: Interval) -> Num:
        """`mul`: не больше одного множителя, зависящего от расписания; остальные — константы данных."""
        args = node["args"]
        self._budget.spend(len(args))
        dependent = [index for index, arg in enumerate(args) if dependence(arg) == DEP_SCHEDULE]
        if len(dependent) != 1:
            raise ValueError("произведение: ожидался ровно один множитель, зависящий от расписания")
        env = self._env(scope)
        factor = Fraction(1)
        for index, arg in enumerate(args):
            if index != dependent[0]:
                factor *= env.value(arg)
        return self._scaled(self._num(args[dependent[0]], scope), factor, iv)

    def _h_div(self, node: Mapping[str, Any], scope: Scope | None, iv: Interval) -> Num:
        left, right = node["args"]
        self._budget.spend(2)
        divisor = self._constant(right, scope)
        if divisor == 0:
            raise BoundsError("division_by_zero", "делитель равен нулю")
        return self._scaled(self._num(left, scope), 1 / divisor, iv)

    def _h_minmax(self, node: Mapping[str, Any], scope: Scope | None, iv: Interval, *, is_min: bool) -> Num:
        """`min` / `max` — равенство `add_min_equality` / `add_max_equality` над числителями общего знаменателя."""
        args = node["args"]
        self._budget.spend(len(args))
        pick = min if is_min else max
        nums = [self._num(arg, scope) for arg in args]
        const: int | None = None
        exprs: list[Any] = []
        spans: list[tuple[int, int]] = []
        seen: list[Num] = []
        for num in nums:
            expr = self._align(num, iv.den)
            if isinstance(expr, int):
                const = expr if const is None else pick(const, expr)
            elif not any(num is other for other in seen):  # тот же узел дважды — один аргумент
                seen.append(num)
                exprs.append(expr)
                spans.append((num.lo * (iv.den // num.den), num.hi * (iv.den // num.den)))
        if const is not None:
            exprs.append(const)
            spans.append((const, const))
        alive = list(range(len(exprs)))
        for index in range(len(exprs)):
            # аргумент, который заведомо не меньше (для `min`) другого, не влияет на результат
            for other in alive:
                if other != index and len(alive) > 1:
                    dominated = spans[other][1] <= spans[index][0] if is_min else spans[other][0] >= spans[index][1]
                    if dominated:
                        alive.remove(index)
                        break
        if len(alive) == 1:
            return self._mk(exprs[alive[0]], iv)
        target = self._int_var(iv.num_lo, iv.num_hi)
        (self._min_eq if is_min else self._max_eq)(target, [exprs[index] for index in alive])
        return self._mk(target, iv)

    def _h_round(self, node: Mapping[str, Any], scope: Scope | None, iv: Interval, *, how: str) -> Num:
        """`floor` / `ceil` / `round` (половины вверх, `floor(x + 1/2)`) — целая `k` и два неравенства по числителю."""
        self._budget.spend(1)
        child = self._num(node["arg"], scope)
        n, d = child.num, child.den
        if isinstance(n, int):
            if how == "floor":
                value = n // d
            elif how == "ceil":
                value = -(-n // d)
            else:
                value = (2 * n + d) // (2 * d)
            return self._mk(value, iv)
        if d == 1:
            return self._mk(n, iv)
        k = self._int_var(iv.num_lo, iv.num_hi)
        if how == "floor":  # d·k ≤ n ≤ d·k + d − 1
            self._constraint(self._model.add_linear_constraint(n - d * k, 0, d - 1))
        elif how == "ceil":  # d·k − d + 1 ≤ n ≤ d·k
            self._constraint(self._model.add_linear_constraint(n - d * k, -(d - 1), 0))
        else:  # 2d·k − d ≤ 2n ≤ 2d·k + d − 1
            self._constraint(self._model.add_linear_constraint(2 * n - 2 * d * k, -d, d - 1))
        return self._mk(k, iv)

    def _h_if(self, node: Mapping[str, Any], scope: Scope | None, iv: Interval) -> Num:
        """`if`: значение выбранной ветви, условие НЕ навязывается (свободный реифицированный литерал)."""
        self._budget.spend(3)
        cond = self._cond(node["cond"], scope)
        if isinstance(cond, bool):
            branch = self._num(node["then"] if cond else node["else"], scope)
            return self._mk(self._align(branch, iv.den), iv)
        then, other = self._num(node["then"], scope), self._num(node["else"], scope)
        then_expr, other_expr = self._align(then, iv.den), self._align(other, iv.den)
        if then is other:
            return self._mk(then_expr, iv)
        if isinstance(then_expr, int) and isinstance(other_expr, int):
            if then_expr == other_expr:
                return self._mk(then_expr, iv)
            return self._mk(other_expr + (then_expr - other_expr) * cond, iv)  # линейно: ни переменных, ни ограничений
        target = self._int_var(iv.num_lo, iv.num_hi)
        self._constraint(self._model.add(target == then_expr), cond)
        self._constraint(self._model.add(target == other_expr), ~cond)
        return self._mk(target, iv)

    def _h_step(self, node: Mapping[str, Any], scope: Scope | None, iv: Interval) -> Num:
        """`step` — сумма приращений по реифицированным порогам `[x ≥ порог]`; пороги вне границ `x` свёрнуты."""
        levels = sorted(
            ((self._constant(t, scope), self._constant(v, scope)) for t, v in node["levels"]), key=lambda pair: pair[0]
        )
        below = self._constant(node["below"], scope) if node.get("below") is not None else Fraction(0)
        self._budget.spend(1 + len(levels))
        x = self._num(node["x"], scope)
        if isinstance(x.num, int):
            return self._const(_step_value(levels, below, Fraction(x.num, x.den)), iv)
        x_key = self._operand_key(node["x"], scope, x)
        const = _whole(below * iv.den, "значение step ниже порогов")
        terms: list[tuple[Lit, int]] = []
        previous = below
        for threshold, value in levels:
            increment = _whole((value - previous) * iv.den, "приращение step")
            previous = value
            if increment == 0:
                continue
            at = Num(threshold.numerator, threshold.denominator, threshold.numerator, threshold.numerator)
            lit = self._compare("ge", x, x_key, at, ("c", threshold))
            if lit is True:
                const += increment
            elif lit is not False:
                terms.append((lit, increment))
        return self._mk(_weighted(terms, const), iv)

    def _h_piecewise(self, node: Mapping[str, Any], scope: Scope | None, iv: Interval) -> Num:
        """`piecewise` — `y₀ + Σ наклон · min(длина, max(0, x − начало))` по отрезкам; плоские отрезки опущены."""
        points = sorted(
            ((self._constant(px, scope), self._constant(py, scope)) for px, py in node["points"]), key=lambda pair: pair[0]
        )
        self._budget.spend(1 + len(points))
        x = self._num(node["x"], scope)
        if isinstance(x.num, int):
            return self._const(_piecewise_value(points, Fraction(x.num, x.den)), iv)
        parts: list[LinearExprT] = [_whole(points[0][1] * iv.den, "значение ломаной в первой точке")]
        for (x0, y0), (x1, y1) in itertools.pairwise(points):
            if y0 != y1:
                parts.append(self._segment(x, x0, x1, y1 - y0, iv.den))
        return self._mk(_sum(parts), iv)

    def _segment(self, x: Num, start: Fraction, end: Fraction, delta: Fraction, den: int) -> LinearExprT:
        """Вклад отрезка ломаной в числитель: `±min(cap, m · max(0, z))`, `z = (x − start) · base` целое.

        `m` — шаг числителя на единицу `z` (целый по построению знаменателя узла), `cap` — приращение отрезка
        в числителе. `z` сначала зажимается в `[0, ⌈cap / m⌉]`: при крутом наклоне и широком `x` произведение
        `m · z` иначе вышло бы за int64.
        """
        base = _lcm(x.den, start.denominator)
        kappa = (delta / (end - start)) * den / base
        m = abs(_whole(kappa, "шаг отрезка ломаной"))
        cap = abs(_whole(delta * den, "приращение отрезка ломаной"))
        sign = 1 if kappa > 0 else -1
        mult = base // x.den
        shift = start.numerator * (base // start.denominator)
        z = x.num * mult - shift
        low, high = x.lo * mult - shift, x.hi * mult - shift
        steps = -(-cap // m)
        if high <= 0:
            return 0
        if low >= steps:
            return sign * cap
        if low < 0:  # max(0, z)
            positive = self._int_var(0, high)
            self._max_eq(positive, [z, 0])
            z, low = positive, 0
        if high > steps:  # min(steps, z)
            clamped = self._int_var(low, steps)
            self._min_eq(clamped, [z, steps])
            z, high = clamped, steps
        if m * high <= cap:  # насыщения нет: отрезок линеен по `z`
            return sign * m * z
        if steps == 1:  # z ∈ {0, 1}, значения 0 и cap
            return sign * cap * z
        capped = self._int_var(m * low, cap)
        self._min_eq(capped, [m * z, cap])
        return sign * capped

    # условия

    def _cond(self, node: Any, scope: Scope | None) -> Lit:
        key = self._key(node, scope)
        if key in self._lits:
            return self._lits[key]
        handler = self._cond_ops.get(node.get("op")) if isinstance(node, Mapping) else None
        if handler is None:
            raise ValueError(f"ожидалось условие, получено {_op_name(node)}")
        result = handler(node, scope)
        self._lits[key] = result
        return result

    def _task_of(self, node: Mapping[str, Any]) -> tuple[int, Task | None]:
        (number,) = referenced_tasks(node)
        return number, self._tasks.get(number)

    def _c_scheduled(self, node: Mapping[str, Any], scope: Scope | None) -> Lit:
        """`scheduled(T)`: стоит в расписании; у выполненной и несуществующей задачи — ложь."""
        self._budget.spend(1)
        number, task = self._task_of(node)
        if task is None or task.status == "done":
            return False
        return _norm_lit(self._leaves.scheduled(number))

    def _c_done(self, node: Mapping[str, Any], scope: Scope | None) -> Lit:
        """`done(T)` ⇔ `credit(T) = 1`: выполнена, в срок, либо с опозданием при `late_percent = 100`."""
        self._budget.spend(1)
        number, task = self._task_of(node)
        if task is None:
            return False
        if task.status == "done":
            return True
        if task.late_percent == 100 and self._late(number) is not False:
            return _norm_lit(self._leaves.scheduled(number))  # on_time ∨ late = scheduled (инвариант листьев)
        return self._on_time(number)

    def _c_not(self, node: Mapping[str, Any], scope: Scope | None) -> Lit:
        self._budget.spend(1)
        return _negate(self._cond(node["arg"], scope))

    def _c_and_or(self, node: Mapping[str, Any], scope: Scope | None, *, is_and: bool) -> Lit:
        """`and` / `or`: константы и повторы свёрнуты; иначе новый литерал и оба направления (`r ⇔ ∧/∨ args`)."""
        args = node["args"]
        self._budget.spend(len(args))
        lits: list[Any] = []
        seen: set[int] = set()
        for arg in args:
            lit = self._cond(arg, scope)
            if isinstance(lit, bool):
                if lit != is_and:  # `and` с ложью, `or` с истиной
                    return lit
                continue
            if -lit.index - 1 in seen:  # x и не-x
                return not is_and
            if lit.index not in seen:
                seen.add(lit.index)
                lits.append(lit)
        if not lits:
            return is_and
        if len(lits) == 1:
            return lits[0]
        result = self._bool_var()
        if is_and:
            self._constraint(self._model.add_bool_and(lits), result)
            self._constraint(self._model.add_bool_or([result, *(~lit for lit in lits)]))
        else:
            self._constraint(self._model.add_bool_or(lits), result)
            self._constraint(self._model.add_bool_and([~lit for lit in lits]), ~result)
        return result

    def _c_cmp(self, node: Mapping[str, Any], scope: Scope | None) -> Lit:
        """Сравнение чисел: полностью реифицированный литерал (оба направления), общий у пары противоположных."""
        self._budget.spend(2)
        base, swap, negate = _CMP_BASE[node["op"]]
        left, right = node["args"]
        first, second = (right, left) if swap else (left, right)
        lit = self._compare_nodes(base, first, second, scope)
        return _negate(lit) if negate else lit

    def _operand_key(self, node: Any, scope: Scope | None, num: Num) -> Any:
        """Ключ операнда сравнения: константы — по значению (`x ≥ 5` и `x ≥ div(10, 2)` — один литерал), иначе — по узлу."""
        if isinstance(num.num, int):
            return ("c", Fraction(num.num, num.den))
        return self._key(node, scope)

    def _compare_nodes(self, base: str, first: Any, second: Any, scope: Scope | None) -> Lit:
        if self._key(first, scope) == self._key(second, scope):
            return True  # x ≥ x и x == x
        bounds = []
        for operand in (first, second):
            iv = self._interval(operand, scope)
            if iv is None:
                raise ValueError("сравнение: ожидалось число, получено условие или утверждение")
            bounds.append((iv.lo, iv.hi))
        decided = _decide(base, bounds[0], bounds[1])
        if decided is not None:  # решено границами: детей не компилируем
            return decided
        left, right = self._num(first, scope), self._num(second, scope)
        return self._compare(
            base, left, self._operand_key(first, scope, left), right, self._operand_key(second, scope, right)
        )

    def _compare(self, base: str, left: Num, left_key: Any, right: Num, right_key: Any) -> Lit:
        """Литерал `left ≥ right` (`ge`) или `left == right` (`eq`) над скомпилированными числами."""
        decided = _decide(base, _range(left), _range(right))
        if decided is not None:
            return decided
        keys = (left_key, right_key) if base == "ge" else tuple(sorted((left_key, right_key), key=repr))
        cache_key = (base, *keys)
        hit = self._cmps.get(cache_key)
        if hit is not None:
            return hit
        den = _lcm(left.den, right.den)
        diff = self._align(left, den) - self._align(right, den)
        lit = self._bool_var()
        if base == "ge":
            self._constraint(self._model.add(diff >= 0), lit)
            self._constraint(self._model.add(diff <= -1), ~lit)
        else:
            self._constraint(self._model.add(diff == 0), lit)
            self._constraint(self._model.add(diff != 0), ~lit)
        self._cmps[cache_key] = lit
        return lit
