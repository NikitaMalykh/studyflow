from __future__ import annotations

import itertools
import math
from collections.abc import Iterable, Mapping, Sequence
from dataclasses import dataclass, field
from fractions import Fraction
from typing import Any, Final, NamedTuple

from ..checks import put
from ..limits import (
    DEFAULT_GRID_MINUTES,
    DEFAULT_HORIZON_DAYS_MAX,
    MAX_LIST_ITEMS,
    NUMBER_LIMIT,
    OBJECTIVE_LIMIT,
)
from .evaluate import EvalState, EvalTask, evaluate_num
from .scalars import ScalarError, parse_number, quote
from .schema import DEP_SCHEDULE, Scope, TaskFacts, dependence, facts_of, select_tasks


class BoundsError(ValueError):
    """Число не помещается в допустимые границы либо узел недопустим по значению; `code` и `path` — для `check`."""

    def __init__(self, code: str, message: str, path: str = "") -> None:
        super().__init__(message)
        self.code = code
        self.message = message
        self.path = path


# Аргумент `add` / `sub` / `min` / `max` / `if`, приведённый к знаменателю узла, обязан укладываться в 2^56: тогда сумма
# до `MAX_LIST_ITEMS` таких слагаемых в одном ограничении CP-SAT не выходит за 2^62. Сам узел при этом может быть мал
# (`min(большое, крошечное)`): без этой проверки формулу приняла бы проверка, а собрать модель было бы нельзя.
ARG_LIMIT: Final = OBJECTIVE_LIMIT // MAX_LIST_ITEMS


def _big(value: int) -> str:
    return str(value) if value < 10**18 else "больше 10^18"


def _too_big(den: int, top: int) -> BoundsError:
    parts = [f"знаменатель {_big(den)}"] if den > 1 else []
    if top:
        parts.append(f"числитель {_big(top)}")
    detail = f" ({', '.join(parts)}; допустимо не больше 2^50 ≈ 1,1·10^15)" if parts else ""
    return BoundsError(
        "number_too_big",
        f"числа слишком велики или дроби слишком мелки{detail}; округлите коэффициенты или упростите формулу",
    )


@dataclass(frozen=True, slots=True)
class Interval:
    """Значение = числитель / `den`; числитель — целое в `[lo·den, hi·den]`. Инварианты проверяются при создании."""

    lo: Fraction
    hi: Fraction
    den: int = 1

    def __post_init__(self) -> None:
        if self.den < 1 or self.lo > self.hi:
            raise ValueError(f"неверный интервал [{self.lo}, {self.hi}] со знаменателем {self.den}")
        if (self.lo * self.den).denominator != 1 or (self.hi * self.den).denominator != 1:
            raise ValueError(f"границы [{self.lo}, {self.hi}] не целые числители при знаменателе {self.den}")

    @property
    def num_lo(self) -> int:
        return int(self.lo * self.den)

    @property
    def num_hi(self) -> int:
        return int(self.hi * self.den)

    @property
    def top(self) -> int:
        """Наибольший модуль числителя."""
        return max(abs(self.num_lo), abs(self.num_hi))


def guard(interval: Interval) -> Interval:
    """Знаменатель и модуль числителя — не больше `NUMBER_LIMIT`."""
    if interval.den > NUMBER_LIMIT or interval.top > NUMBER_LIMIT:
        raise _too_big(interval.den, interval.top)
    return interval


def _scaled(parts: Sequence[Interval], result: Interval) -> Interval:
    """Каждый аргумент, приведённый к знаменателю узла, не больше `ARG_LIMIT` (узел-константа свёртывается — не проверяется)."""
    if result.lo != result.hi:
        for part in parts:
            scaled = part.top * (result.den // part.den)
            if scaled > ARG_LIMIT:
                raise _too_big(result.den, scaled)
    return result


def _lcm(dens: Iterable[int]) -> int:
    """НОК знаменателей; обрывается, как только превысил предел (до умножения числителей)."""
    result = 1
    for den in dens:
        result = result // math.gcd(result, den) * den
        if result > NUMBER_LIMIT:
            raise _too_big(result, 0)
    return result


def iv_const(value: Fraction) -> Interval:
    return guard(Interval(value, value, value.denominator))


def iv_add(parts: Sequence[Interval]) -> Interval:
    den = _lcm(part.den for part in parts)
    return _scaled(parts, guard(Interval(sum((part.lo for part in parts), Fraction(0)), sum((part.hi for part in parts), Fraction(0)), den)))


def iv_sub(left: Interval, right: Interval) -> Interval:
    return _scaled((left, right), guard(Interval(left.lo - right.hi, left.hi - right.lo, _lcm((left.den, right.den)))))


def iv_scale(value: Interval, factor: Fraction) -> Interval:
    """Умножение на константу `p/q`: `den' = q · den / НОД(den, p)` (числитель умножается на `p / НОД`)."""
    if factor == 0:
        return Interval(Fraction(0), Fraction(0), 1)
    shared = math.gcd(value.den, abs(factor.numerator))
    den = value.den // shared * factor.denominator
    if den > NUMBER_LIMIT:
        raise _too_big(den, 0)
    low, high = sorted((value.lo * factor, value.hi * factor))
    return guard(Interval(low, high, den))


def iv_min(parts: Sequence[Interval]) -> Interval:
    return _scaled(parts, guard(Interval(min(part.lo for part in parts), min(part.hi for part in parts), _lcm(part.den for part in parts))))


def iv_max(parts: Sequence[Interval]) -> Interval:
    return _scaled(parts, guard(Interval(max(part.lo for part in parts), max(part.hi for part in parts), _lcm(part.den for part in parts))))


def iv_if(then: Interval, otherwise: Interval) -> Interval:
    return _scaled((then, otherwise), guard(Interval(min(then.lo, otherwise.lo), max(then.hi, otherwise.hi), _lcm((then.den, otherwise.den)))))


def iv_floor(value: Interval) -> Interval:
    return guard(Interval(Fraction(value.lo.numerator // value.lo.denominator), Fraction(value.hi.numerator // value.hi.denominator), 1))


def iv_ceil(value: Interval) -> Interval:
    return guard(Interval(Fraction(-(-value.lo.numerator // value.lo.denominator)), Fraction(-(-value.hi.numerator // value.hi.denominator)), 1))


def iv_round(value: Interval) -> Interval:
    """`floor(x + 1/2)`: защита проверяется и на сдвинутом значении (знаменатель растёт до НОК с 2)."""
    return iv_floor(iv_add((value, iv_const(Fraction(1, 2)))))


def check_compare(left: Interval, right: Interval) -> None:
    """Защита сравнения: НОК знаменателей и числители обеих сторон и их разности — в пределах `NUMBER_LIMIT`."""
    den = _lcm((left.den, right.den))
    top = max(abs(left.lo), abs(left.hi), abs(right.lo), abs(right.hi), abs(left.lo - right.hi), abs(left.hi - right.lo)) * den
    if top > NUMBER_LIMIT:
        raise _too_big(den, int(top))


def _step_at(levels: Sequence[tuple[Fraction, Fraction]], below: Fraction, x: Fraction) -> Fraction:
    value = below
    for threshold, level in levels:
        if threshold <= x:
            value = level
        else:
            break
    return value


def iv_step(x: Interval, levels: Sequence[tuple[Fraction, Fraction]], below: Fraction = Fraction(0)) -> Interval:
    """Границы `step`: `levels` — пары `(порог, значение)` по возрастанию порога. Учитываются только достижимые ступени."""
    for threshold, _ in levels:
        check_compare(x, iv_const(threshold))
    den = _lcm((below.denominator, *(level.denominator for _, level in levels)))
    values = [_step_at(levels, below, x.lo)] + [level for threshold, level in levels if x.lo < threshold <= x.hi]
    return guard(Interval(min(values), max(values), den))


def _line_at(points: Sequence[tuple[Fraction, Fraction]], x: Fraction) -> Fraction:
    if x <= points[0][0]:
        return points[0][1]
    if x >= points[-1][0]:
        return points[-1][1]
    for (x0, y0), (x1, y1) in itertools.pairwise(points):
        if x0 <= x <= x1:
            return y0 + (y1 - y0) * (x - x0) / (x1 - x0)
    raise ValueError("точки ломаной не упорядочены")


def iv_piecewise(x: Interval, points: Sequence[tuple[Fraction, Fraction]]) -> Interval:
    """Границы `piecewise`: `points` — пары `(x, y)` по возрастанию x, не меньше двух, x различны.

    Знаменатель — НОК знаменателей `y` и слагаемых `наклон · (x − x_k)`; каждое слагаемое (отрезок ломаной)
    имеет размах `|Δy|`, поэтому `|Δy| · den` тоже в пределах защиты.
    """
    den = _lcm(y.denominator for _, y in points)
    for (x0, y0), (x1, y1) in itertools.pairwise(points):
        check_compare(x, iv_const(x0))
        slope = (y1 - y0) / (x1 - x0)
        if slope != 0:
            base = _lcm((x.den, x0.denominator))
            den = _lcm((den, slope.denominator * (base // math.gcd(slope.numerator, base))))
    for (_, y0), (_, y1) in itertools.pairwise(points):
        if abs(y1 - y0) * den > NUMBER_LIMIT:
            raise _too_big(den, int(abs(y1 - y0) * den))
    check_compare(x, iv_const(points[-1][0]))
    probes = [x.lo, x.hi, *(px for px, _ in points if x.lo < px < x.hi)]
    values = [_line_at(points, probe) for probe in probes]
    return guard(Interval(min(values), max(values), den))


# листья по данным


def iv_points(tasks: Iterable[TaskFacts]) -> Interval:
    """`points` по задачам отбора: [баллы выполненных, баллы всех]; знаменатель учитывает долю опоздавшей задачи."""
    low = high = Fraction(0)
    dens = [1]
    for task in tasks:
        points = task.points_value
        if points == 0:
            continue
        high += points
        dens.append(points.denominator)
        if task.status == "done":
            low += points
        elif 0 < task.late_percent < 100:
            dens.append((points * task.late_percent / 100).denominator)
    return guard(Interval(low, high, _lcm(dens)))


def iv_count(tasks: Iterable[TaskFacts]) -> Interval:
    chosen = list(tasks)
    return guard(Interval(Fraction(sum(1 for task in chosen if task.status == "done")), Fraction(len(chosen)), 1))


def iv_total(tasks: Iterable[TaskFacts]) -> Interval:
    return iv_const(Fraction(len(list(tasks))))


def iv_total_points(tasks: Iterable[TaskFacts]) -> Interval:
    return iv_const(sum((task.points_value for task in tasks), Fraction(0)))


def iv_hours(
    tasks: Iterable[TaskFacts],
    grid_minutes: int = DEFAULT_GRID_MINUTES,
    horizon_days: int = DEFAULT_HORIZON_DAYS_MAX,
) -> Interval:
    """Часы работы по отбору: от 0 до остатка активных задач (округлённого до слота), но не больше часов горизонта.

    `horizon_days` — наибольший горизонт условия (`Problem.horizon_days_max`): при настройке больше 56 дней потолок
    выше, иначе граница оказалась бы тесной и модель потеряла бы допустимые расписания.
    """
    den = 60 // math.gcd(60, grid_minutes)
    cap = Fraction(horizon_days * 24)
    high = Fraction(0)
    for task in tasks:
        if task.status == "done":
            continue
        if task.remaining_min is None:
            high = cap
            break
        slots = -(-task.remaining_min // grid_minutes)
        high += Fraction(slots * grid_minutes, 60)
    return guard(Interval(Fraction(0), min(high, cap), den))


# цель решателя


class ObjectiveScale(NamedTuple):
    """Масштабы лексикографической первичной цели (solver-formulation/A5): целые числа Python, без `float`."""

    den: int  # общий знаменатель формул: баллы в цели — целые числители при нём
    shift: int  # цель сдвигается на −shift (нижняя граница баллов в числителях), чтобы баллы были неотрицательны
    span: int  # размах уровня «баллы» в числителях, включая условные баллы за важность
    weight: int  # M = span + 1: обязательная задача дороже любого набора баллов
    top: int  # наибольшее значение цели: M · n_must + span


def objective_scale(points: Interval, n_must: int, conditional_max: int = 0) -> ObjectiveScale:
    """Проверка и масштабы первичной цели `M · n_must + (баллы − lo) + условные баллы · den`.

    `points` — границы суммы формул предметов и баллов задач без формулы (`grading_bounds`); `n_must` — число задач
    приоритета `must`; `conditional_max` — наибольшая сумма «условных баллов» за важность (в единицах баллов,
    они умножаются на общий знаменатель). `M = (hi − lo) + 1` по числителям, а не «больше максимума баллов»:
    формулы допускают вычитание, нижняя граница может быть отрицательной. Итог обязан быть меньше `2^62`, иначе
    `BoundsError("objective_too_big")` — «числа слишком велики» для формулы, а не `MODEL_INVALID` при сборке.
    """
    if n_must < 0 or conditional_max < 0:
        raise ValueError("n_must и conditional_max не могут быть отрицательными")
    span = points.num_hi - points.num_lo + conditional_max * points.den
    weight = span + 1
    top = weight * n_must + span
    if top >= OBJECTIVE_LIMIT:
        raise BoundsError(
            "objective_too_big",
            "числа слишком велики: итоговая цель расписания не помещается в 2^62; упростите формулы БРС, округлите "
            "коэффициенты или уменьшите число обязательных задач",
        )
    return ObjectiveScale(points.den, points.num_lo, span, weight, top)


# границы дерева


@dataclass(frozen=True, eq=False)
class BoundsEnv:
    """Данные для границ: задачи (`TaskFacts`; активные и выполненные), предмет формулы, шаг сетки."""

    tasks: tuple[TaskFacts, ...] = ()
    scope: Scope | None = None
    grid_minutes: int = DEFAULT_GRID_MINUTES
    horizon_days: int = DEFAULT_HORIZON_DAYS_MAX  # `Problem.horizon_days_max`: верхняя граница часов работы
    state: EvalState = field(init=False, repr=False)

    def __post_init__(self) -> None:
        tasks = tuple(self.tasks)
        put(self, tasks=tasks, state=EvalState(tasks=tuple(EvalTask.from_facts(fact) for fact in tasks)))

    @classmethod
    def from_tasks(
        cls,
        tasks: Iterable[Any],
        *,
        scope: Scope | None = None,
        grid_minutes: int = DEFAULT_GRID_MINUTES,
        horizon_days: int = DEFAULT_HORIZON_DAYS_MAX,
    ) -> BoundsEnv:
        """Из задач `planner.model.Task` (например, `Problem.tasks`) или `TaskFacts`; удалённые пропускаются.

        Решатель передаёт `grid_minutes=problem.grid_minutes` и `horizon_days=problem.horizon_days_max`.
        """
        return cls(tasks=facts_of(tasks), scope=scope, grid_minutes=grid_minutes, horizon_days=horizon_days)

    def value(self, node: Any) -> Fraction:
        """Точное значение узла, не зависящего от расписания (по данным `tasks`)."""
        return evaluate_num(node, self.state, scope=self.scope)


def _at(path: str, name: str) -> str:
    return f"{path}.{name}" if path else name


def _located(error: BoundsError, path: str) -> BoundsError:
    if not error.path:
        error.path = path
    return error


def tree_bounds(node: Any, env: BoundsEnv, path: str = "") -> Interval | None:
    """Границы канонического числового узла; у условий и утверждений — `None`.

    Обходит всё дерево под узлом (проверяя защиту в каждом узле, включая сравнения в условиях и правилах) и
    бросает `BoundsError` (с `path` — путём до узла, где число вышло за предел, относительно `path`).
    """
    if not isinstance(node, Mapping):
        try:
            return iv_const(parse_number(node))
        except ScalarError as exc:
            raise BoundsError("bad_number", str(exc), path) from None
        except BoundsError as exc:
            raise _located(exc, path) from None
    try:
        return _bounds_of(node, env, path)
    except BoundsError as exc:
        raise _located(exc, path) from None


def _children_bounds(items: Sequence[Any], env: BoundsEnv, path: str, name: str) -> list[Interval]:
    out = []
    for index, item in enumerate(items):
        interval = tree_bounds(item, env, f"{_at(path, name)}[{index}]")
        if interval is None:
            raise BoundsError("bad_type", f"{_at(path, name)}[{index}]: ожидалось число", f"{_at(path, name)}[{index}]")
        out.append(interval)
    return out


def _const_pairs(env: BoundsEnv, pairs: Sequence[Sequence[Any]], path: str, name: str) -> list[tuple[Fraction, Fraction]]:
    out = []
    for index, pair in enumerate(pairs):
        for side, item in enumerate(pair):
            tree_bounds(item, env, f"{_at(path, name)}[{index}][{side}]")
        out.append((env.value(pair[0]), env.value(pair[1])))
    return sorted(out, key=lambda pair: pair[0])


def _bounds_of(node: Mapping[str, Any], env: BoundsEnv, path: str) -> Interval | None:
    op = node.get("op")
    if op in ("points", "count", "total", "total_points", "hours"):
        chosen = select_tasks(env.tasks, node.get("tasks"), env.scope)
        if op == "hours":
            return iv_hours(chosen, env.grid_minutes, env.horizon_days)
        return {"points": iv_points, "count": iv_count, "total": iv_total, "total_points": iv_total_points}[op](chosen)
    if op in ("add", "min", "max"):
        parts = _children_bounds(node["args"], env, path, "args")
        return {"add": iv_add, "min": iv_min, "max": iv_max}[op](parts)
    if op == "sub":
        left, right = _children_bounds(node["args"], env, path, "args")
        return iv_sub(left, right)
    if op == "mul":
        args = node["args"]
        parts = _children_bounds(args, env, path, "args")
        scheduled = [index for index, arg in enumerate(args) if dependence(arg) == DEP_SCHEDULE]
        if len(scheduled) > 1:
            raise BoundsError(
                "product_of_expressions",
                "произведение двух выражений, зависящих от расписания, не поддерживается: один из множителей должен быть числом",
            )
        factor = Fraction(1)
        for index, arg in enumerate(args):
            if index not in scheduled:
                factor *= env.value(arg)
        return iv_scale(parts[scheduled[0]], factor) if scheduled else iv_const(factor)
    if op == "div":
        left, _ = _children_bounds(node["args"], env, path, "args")
        divisor = env.value(node["args"][1])
        if divisor == 0:
            raise BoundsError("division_by_zero", "делитель равен нулю", _at(path, "args[1]"))
        return iv_scale(left, 1 / divisor)
    if op in ("floor", "ceil", "round"):
        inner = tree_bounds(node["arg"], env, _at(path, "arg"))
        return {"floor": iv_floor, "ceil": iv_ceil, "round": iv_round}[op](inner)  # type: ignore[arg-type]
    if op == "if":
        tree_bounds(node["cond"], env, _at(path, "cond"))
        then = tree_bounds(node["then"], env, _at(path, "then"))
        if then is None:  # утверждение: ветви проверены обходом, границ нет
            if node.get("else") is not None:
                tree_bounds(node["else"], env, _at(path, "else"))
            return None
        return iv_if(then, tree_bounds(node["else"], env, _at(path, "else")))  # type: ignore[arg-type]
    if op == "step":
        x = tree_bounds(node["x"], env, _at(path, "x"))
        levels = _const_pairs(env, node["levels"], path, "levels")
        below = Fraction(0)
        if node.get("below") is not None:
            tree_bounds(node["below"], env, _at(path, "below"))
            below = env.value(node["below"])
        return iv_step(x, levels, below)  # type: ignore[arg-type]
    if op == "piecewise":
        x = tree_bounds(node["x"], env, _at(path, "x"))
        return iv_piecewise(x, _const_pairs(env, node["points"], path, "points"))  # type: ignore[arg-type]
    if op in (">=", "<=", ">", "<", "==", "!="):
        left, right = _children_bounds(node["args"], env, path, "args")
        check_compare(left, right)
        return None
    if op in ("and", "or"):
        for index, item in enumerate(node["args"]):
            tree_bounds(item, env, f"{_at(path, 'args')}[{index}]")
        return None
    if op == "not":
        tree_bounds(node["arg"], env, _at(path, "arg"))
        return None
    if op in ("all_of", "any_of"):
        for index, item in enumerate(node["rules"]):
            tree_bounds(item, env, f"{_at(path, 'rules')}[{index}]")
        return None
    return None  # правила без вложенных условий и узлы-листья без границ (scheduled, done, no_work, …)


# итоговые баллы


def grading_bounds(
    grading: Mapping[str, Mapping[str, Any]],
    tasks: Iterable[Any],
    *,
    grid_minutes: int = DEFAULT_GRID_MINUTES,
    horizon_days: int = DEFAULT_HORIZON_DAYS_MAX,
) -> Interval:
    """Границы итоговых баллов `Σ формул предметов + баллы зачтённых задач предметов без формулы` (аргумент `objective_scale`).

    Состав тот же, что у `evaluate.expected_points` (эталон): формула предмета считается в границах своего предмета
    (`Scope.of(ключ)`), задачи тех предметов, у которых формулы нет, вносят `Σ points · credit` (`iv_points`). Защита
    2^50 действует в каждом узле каждой формулы и в итоговой сумме (поправка language-formulas/A2): нарушение —
    `BoundsError` с путём `grading[«ключ»].formula…`. `grading` — `{ключ: {"course": …, "formula": дерево}}`; формулу,
    не прошедшую границы, решатель отключает ДО вызова (она не должна входить в `grading` здесь).
    """
    facts = facts_of(tasks)
    scopes = {Scope.of(key): (key, entry["formula"]) for key, entry in grading.items()}
    parts = []
    for scope, (key, formula) in scopes.items():
        where = f"grading[{quote(key)}].formula"
        interval = tree_bounds(formula, BoundsEnv(tasks=facts, scope=scope, grid_minutes=grid_minutes, horizon_days=horizon_days), where)
        if interval is None:
            raise BoundsError("bad_type", "формула предмета должна быть числом", where)
        parts.append(interval)
    parts.append(iv_points(fact for fact in facts if Scope.of(fact.course) not in scopes))
    return iv_add(parts)
