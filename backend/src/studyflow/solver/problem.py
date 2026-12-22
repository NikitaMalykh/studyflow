from __future__ import annotations

import datetime as dt
import hashlib
import re
from collections.abc import Iterable, Mapping
from dataclasses import dataclass, field
from fractions import Fraction
from typing import TYPE_CHECKING, Any, Final, Literal, Protocol, runtime_checkable

from studyflow.planner.checks import (
    ModelError,
    check_choice,
    check_float,
    check_int,
    check_opt_int,
    check_text,
    exact_keys,
    json_list,
    put,
)
from studyflow.planner.frozen import FrozenDict, freeze, thaw
from studyflow.planner.limits import (
    DEFAULT_GRID_MINUTES,
    DEFAULT_HORIZON_DAYS_MAX,
    DEFAULT_HORIZON_DAYS_MIN,
    DEFAULT_MAX_SESSION_MIN,
    DEFAULT_MIN_SESSION_MIN,
    GRID_MINUTES_ALLOWED,
    ID_MAX,
    PRIORITIES,
)
from studyflow.planner.model import (
    Event,
    Rule,
    ScheduleItem,
    Task,
    canonical_json,
    normalize_work_hours,
    parse_utc,
    require_utc,
    tuple_by_num,
    utc_iso,
    work_hours_to_json,
)

if TYPE_CHECKING:
    from studyflow.core.config import Settings

PROBLEM_FORMAT: Final = 1  # версия JSON-вида `Problem`; растёт при несовместимых изменениях

SOLUTION_STATUSES: Final = ("ok", "failed")

# Коды `Solution.failure`.
FAILURE_CODES: Final = (
    "no_solution",  # CP-SAT вернул UNKNOWN: за лимит решения нет
    "infeasible",  # INFEASIBLE: по построению невозможен, но если случился — это failed
    "model_invalid",  # MODEL_INVALID
    "verify_failed",  # независимая проверка отвергла итог
    "model_too_large",  # сборка прервана по размеру: кандидаты, бюджет термов, размер модели
    "invalid_problem",  # условие нарушает предпосылки компилятора: цикл зависимостей, активная задача без остатка, окна не по контракту
    "timeout",  # предел ожидания `SOLVER_WAIT_MAX`; ставит не решатель, а функция перестроения
    "cancelled",  # взведён флаг отмены
    "internal",  # любое неожиданное исключение внутри `plan`
)

# Причины, по которым задача вне расписания (`Unscheduled.reason`).
UNSCHEDULED_REASONS: Final = (
    "deadline_passed",
    "dependency",
    "pin_unavailable",
    "too_long_for_window",
    "rules_conflict",
    "no_time_before_deadline",
    "no_capacity",
    "chain_no_time",  # задача вместе с цепочкой предшественников не помещается до срока
    "session_limits",  # ограничения сессий не дают набрать остаток
)

_POINTS_TEXT: Final = re.compile(r"-?[0-9]+\.[0-9]{2}")  # только ASCII-цифры


# веса и параметры решения


def _default_priority_points() -> FrozenDict:
    return FrozenDict((("low", 1), ("normal", 3), ("high", 6), ("must", 6)))


@dataclass(frozen=True, slots=True)
class ObjectiveWeights:
    """Веса вторичной цели и «условные баллы» за важность."""

    soft_per_slot: int = 20  # мягкое правило: штраф за слот нарушения = вес правила × 20
    soft_flag: int = 80  # мягкое правило «нарушено / нет»: вес правила × 80
    late_per_slot_day: int = 40  # слот работы на N-й день после срока стоит 40·N
    moved_per_slot: int = 6  # слот прошлой сессии, ушедший из своего окна
    early_per_slot_day: int = 1  # слот работы в день d от начала горизонта стоит d
    left_per_slot: int = 1  # в сложном окне: слот простоя перед сессией
    skip_per_slot: int = 10  # слот работы поверх пропускаемого события стоит 10 × приоритет события (1…19)
    priority_points: Mapping[str, int] = field(default_factory=_default_priority_points)  # low 1, normal 3, high 6, must 6

    def __post_init__(self) -> None:
        values = {
            name: check_int(f"веса: {name}", getattr(self, name), 0)
            for name in ("soft_per_slot", "soft_flag", "late_per_slot_day", "moved_per_slot", "early_per_slot_day", "left_per_slot", "skip_per_slot")
        }
        points = self.priority_points
        if not isinstance(points, Mapping) or set(points) != set(PRIORITIES):
            raise ModelError(f"веса: priority_points должен содержать ключи {', '.join(PRIORITIES)}")
        put(
            self,
            **values,
            priority_points=FrozenDict((key, check_int(f"веса: priority_points.{key}", points[key], 0)) for key in PRIORITIES),
        )

    def to_json(self) -> dict[str, Any]:
        return {
            "soft_per_slot": self.soft_per_slot,
            "soft_flag": self.soft_flag,
            "late_per_slot_day": self.late_per_slot_day,
            "moved_per_slot": self.moved_per_slot,
            "early_per_slot_day": self.early_per_slot_day,
            "left_per_slot": self.left_per_slot,
            "skip_per_slot": self.skip_per_slot,
            "priority_points": dict(self.priority_points),
        }

    @classmethod
    def from_json(cls, data: Mapping[str, Any]) -> ObjectiveWeights:
        keys = ("soft_per_slot", "soft_flag", "late_per_slot_day", "moved_per_slot", "early_per_slot_day", "left_per_slot", "skip_per_slot", "priority_points")
        if isinstance(data, Mapping) and "skip_per_slot" not in data:  # условия, сохранённые до появления приоритета событий
            data = {**data, "skip_per_slot": 0}
        exact_keys("веса цели", data, keys)
        return cls(**{key: data[key] for key in keys})


@dataclass(frozen=True, slots=True)
class SolveParams:
    """Параметры решения: входят в `Problem` и в `input_hash`, поэтому исход воспроизводим.

    Лимиты времени — детерминированные единицы CP-SAT (`max_deterministic_time`), кроме `wall_max`
    (страховка по часам, секунды). `from_settings` берёт значения из `Settings`.
    """

    seed: int = 1
    workers: int = 1
    dtime_min: float = 1.0  # нижняя граница лимита первой фазы (ARCHITECTURE §5.8: clamp(0,5 + кандидатов/1200; min; max))
    dtime_max: float = 8.0  # верхняя граница лимита первой фазы; вторая фаза — половина лимита первой
    wall_max: float = 30.0  # секунд на фазу по часам; сработало — stats["time_capped"]
    gap: float = 0.01  # зазор остановки
    weights: ObjectiveWeights = field(default_factory=ObjectiveWeights)
    explain_limit: int = 12  # сколько невместившихся задач объяснять
    explain_dtime: float = 0.3  # лимит подзадачи объяснения (детерминированные единицы)
    max_terms: int = 1_000_000  # бюджет термов деревьев правил и формул
    max_model_size: int = 400_000  # предел размера модели: ограничения и члены сумм
    max_candidates: int = 30_000  # предел кандидатов «задача × окно» после сокращения горизонта

    def __post_init__(self) -> None:
        dtime_min = check_float("параметры: dtime_min", self.dtime_min, 0.0)
        dtime_max = check_float("параметры: dtime_max", self.dtime_max, 0.0)
        if dtime_min <= 0 or dtime_max < dtime_min:
            raise ModelError(f"параметры: нужно 0 < dtime_min ≤ dtime_max, получено {dtime_min} и {dtime_max}")
        wall_max = check_float("параметры: wall_max", self.wall_max, 0.0)
        if wall_max <= 0:
            raise ModelError("параметры: wall_max должен быть больше нуля")
        if not isinstance(self.weights, ObjectiveWeights):
            raise ModelError("параметры: weights должен быть ObjectiveWeights")
        put(
            self,
            seed=check_int("параметры: seed", self.seed, 0, 2_147_483_647),
            workers=check_int("параметры: workers", self.workers, 1, 64),
            dtime_min=dtime_min,
            dtime_max=dtime_max,
            wall_max=wall_max,
            gap=check_float("параметры: gap", self.gap, 0.0, 0.999),
            explain_limit=check_int("параметры: explain_limit", self.explain_limit, 0, 1000),
            explain_dtime=check_float("параметры: explain_dtime", self.explain_dtime, 0.0),
            max_terms=check_int("параметры: max_terms", self.max_terms, 1),
            max_model_size=check_int("параметры: max_model_size", self.max_model_size, 1),
            max_candidates=check_int("параметры: max_candidates", self.max_candidates, 1),
        )

    @classmethod
    def from_settings(cls, settings: Settings) -> SolveParams:
        """Параметры из `Settings`: `solver_*`, `max_model_size`, `max_candidates`; веса — по умолчанию."""
        return cls(
            seed=settings.solver_seed,
            workers=settings.solver_workers,
            dtime_min=settings.solver_dtime_min,
            dtime_max=settings.solver_dtime_max,
            wall_max=settings.solver_wall_max,
            gap=settings.solver_gap,
            max_terms=settings.solver_max_terms,
            max_model_size=settings.max_model_size,
            max_candidates=settings.max_candidates,
        )

    def to_json(self) -> dict[str, Any]:
        return {
            "seed": self.seed,
            "workers": self.workers,
            "dtime_min": self.dtime_min,
            "dtime_max": self.dtime_max,
            "wall_max": self.wall_max,
            "gap": self.gap,
            "weights": self.weights.to_json(),
            "explain_limit": self.explain_limit,
            "explain_dtime": self.explain_dtime,
            "max_terms": self.max_terms,
            "max_model_size": self.max_model_size,
            "max_candidates": self.max_candidates,
        }

    @classmethod
    def from_json(cls, data: Mapping[str, Any]) -> SolveParams:
        keys = (
            "seed", "workers", "dtime_min", "dtime_max", "wall_max", "gap", "weights", "explain_limit",
            "explain_dtime", "max_terms", "max_model_size", "max_candidates",
        )  # fmt: skip
        exact_keys("параметры решения", data, keys)
        values = {key: data[key] for key in keys if key != "weights"}
        return cls(weights=ObjectiveWeights.from_json(data["weights"]), **values)


# условие


@dataclass(frozen=True, slots=True)
class Problem:
    """Условие решателя: снимок данных на момент `now`.

    Состав и порядок, который обязана выдать `PlannerDraft.problem`:
    `tasks` — активные и выполненные (удалённых нет), остаток считает решатель; `rules` — только
    включённые; `events` — все; `previous` — сессии текущего расписания с `end > now` (обрезку по
    «сейчас» и пропуск сессий, чьих задач или окон больше нет, делает решатель). Сетку, горизонт
    (`calendar.horizon_days`) и окна решатель строит сам из `now`, `timezone`, `work_hours`, `events`.
    """

    now: dt.datetime
    timezone: str
    work_hours: Mapping[int, tuple[tuple[str, str], ...]]
    grid_minutes: int = DEFAULT_GRID_MINUTES
    horizon_days_min: int = DEFAULT_HORIZON_DAYS_MIN
    horizon_days_max: int = DEFAULT_HORIZON_DAYS_MAX
    events: tuple[Event, ...] = ()
    tasks: tuple[Task, ...] = ()
    rules: tuple[Rule, ...] = ()
    grading: Mapping[str, Mapping[str, Any]] = field(default_factory=FrozenDict)
    previous: tuple[ScheduleItem, ...] = ()
    params: SolveParams = field(default_factory=SolveParams)

    def __post_init__(self) -> None:
        grid = check_int("условие: grid_minutes", self.grid_minutes)
        if grid not in GRID_MINUTES_ALLOWED:
            raise ModelError(f"условие: шаг сетки {grid} мин; допустимо {', '.join(map(str, GRID_MINUTES_ALLOWED))}")
        horizon_min = check_int("условие: horizon_days_min", self.horizon_days_min, 1, 366)
        horizon_max = check_int("условие: horizon_days_max", self.horizon_days_max, 1, 366)
        if horizon_max < horizon_min:
            raise ModelError("условие: horizon_days_max меньше horizon_days_min")
        if not isinstance(self.grading, Mapping):
            raise ModelError("условие: grading должен быть объектом")
        if not isinstance(self.params, SolveParams):
            raise ModelError("условие: params должен быть SolveParams")
        tasks = tuple_by_num("условие: задачи", self.tasks, Task)
        for task in tasks:
            if task.status == "deleted":
                raise ModelError(f"условие: T{task.num} удалена, в условие входят только активные и выполненные")
        rules = tuple_by_num("условие: правила", self.rules, Rule)
        for rule in rules:
            if not rule.enabled:
                raise ModelError(f"условие: R{rule.num} выключено, в условие входят только включённые правила")
        previous = list(self.previous)
        for item in previous:
            if not isinstance(item, ScheduleItem):
                raise ModelError(f"условие: previous содержит не ScheduleItem: {item!r}")
        previous.sort(key=lambda item: (item.task, item.start, item.end))
        put(
            self,
            now=require_utc("условие: now", self.now),
            timezone=check_text("условие: пояс", self.timezone),
            work_hours=normalize_work_hours(self.work_hours),
            grid_minutes=grid,
            horizon_days_min=horizon_min,
            horizon_days_max=horizon_max,
            events=tuple_by_num("условие: события", self.events, Event),
            tasks=tasks,
            rules=rules,
            grading=freeze(self.grading, "условие.grading"),
            previous=tuple(previous),
        )

    def to_json(self) -> dict[str, Any]:
        """Канонический JSON-вид (обычные `dict` и `list`): ложится в `Schedule.problem`, от него хэш."""
        return {
            "v": PROBLEM_FORMAT,
            "now": utc_iso(self.now),
            "timezone": self.timezone,
            "grid_minutes": self.grid_minutes,
            "horizon_days_min": self.horizon_days_min,
            "horizon_days_max": self.horizon_days_max,
            "work_hours": work_hours_to_json(self.work_hours),
            "events": [event.to_json() for event in self.events],
            "tasks": [task.to_json() for task in self.tasks],
            "rules": [rule.to_json() for rule in self.rules],
            "grading": thaw(self.grading),
            "previous": [item.to_json() for item in self.previous],
            "params": self.params.to_json(),
        }

    @classmethod
    def from_json(cls, data: Mapping[str, Any]) -> Problem:
        keys = (
            "v", "now", "timezone", "grid_minutes", "horizon_days_min", "horizon_days_max", "work_hours", "events",
            "tasks", "rules", "grading", "previous", "params",
        )  # fmt: skip
        exact_keys("условие решателя", data, keys)
        if data["v"] != PROBLEM_FORMAT:
            raise ModelError(f"условие решателя: версия формата {data['v']!r}, поддерживается {PROBLEM_FORMAT}")
        return cls(
            now=parse_utc("now", data["now"]),
            timezone=data["timezone"],
            work_hours=data["work_hours"],
            grid_minutes=data["grid_minutes"],
            horizon_days_min=data["horizon_days_min"],
            horizon_days_max=data["horizon_days_max"],
            events=tuple(Event.from_json(item) for item in json_list("события", data["events"])),
            tasks=tuple(Task.from_json(item) for item in json_list("задачи", data["tasks"])),
            rules=tuple(Rule.from_json(item) for item in json_list("правила", data["rules"])),
            grading=data["grading"],
            previous=tuple(ScheduleItem.from_json(item) for item in json_list("previous", data["previous"])),
            params=SolveParams.from_json(data["params"]),
        )

    def input_hash(self) -> str:
        """SHA-256 канонического JSON условия (64 символа hex): идентификатор «входа» расписания."""
        return hashlib.sha256(canonical_json(self.to_json()).encode("utf-8")).hexdigest()


# результат


@dataclass(frozen=True, slots=True)
class Unscheduled:
    """Задача вне расписания и причина.

    Поля зависят от причины, остальные — `None` / пусто.
    `rules` и `tasks` — номера, в порядке значимости (его задаёт решатель).
    """

    task: int
    reason: str
    need_min: int | None = None
    free_min: int | None = None
    longest_min: int | None = None
    demand_min: int | None = None
    rules: tuple[int, ...] = ()
    tasks: tuple[int, ...] = ()

    def __post_init__(self) -> None:
        put(
            self,
            task=check_int("вне расписания: задача", self.task, 1, ID_MAX),
            reason=check_choice("вне расписания: причина", self.reason, UNSCHEDULED_REASONS),
            need_min=check_opt_int("вне расписания: need_min", self.need_min, 0),
            free_min=check_opt_int("вне расписания: free_min", self.free_min, 0),
            longest_min=check_opt_int("вне расписания: longest_min", self.longest_min, 0),
            demand_min=check_opt_int("вне расписания: demand_min", self.demand_min, 0),
            rules=tuple(check_int("вне расписания: rules[]", n, 1, ID_MAX) for n in self.rules),
            tasks=tuple(check_int("вне расписания: tasks[]", n, 1, ID_MAX) for n in self.tasks),
        )

    def to_json(self) -> dict[str, Any]:
        """Только заполненные поля; номера — числа (префиксы `T`/`R` добавляет `public.py`)."""
        out: dict[str, Any] = {"task": self.task, "reason": self.reason}
        for name in ("need_min", "free_min", "longest_min", "demand_min"):
            value = getattr(self, name)
            if value is not None:
                out[name] = value
        if self.rules:
            out["rules"] = list(self.rules)
        if self.tasks:
            out["tasks"] = list(self.tasks)
        return out

    @classmethod
    def from_json(cls, data: Mapping[str, Any]) -> Unscheduled:
        if not isinstance(data, Mapping) or not {"task", "reason"} <= set(data):
            raise ModelError(f"вне расписания: ожидался объект с task и reason, получено {data!r}")
        extra = set(data) - {"task", "reason", "need_min", "free_min", "longest_min", "demand_min", "rules", "tasks"}
        if extra:
            raise ModelError(f"вне расписания: лишние поля {sorted(extra)}")
        values = {key: data[key] for key in data if key not in ("rules", "tasks")}
        return cls(
            rules=json_list("rules", data.get("rules", ())),
            tasks=json_list("tasks", data.get("tasks", ())),
            **values,
        )


def _pairs(name: str, value: Any, *, second_optional: bool) -> tuple[tuple[int, int | None], ...]:
    out: list[tuple[int, int | None]] = []
    for item in value:
        if not isinstance(item, (tuple, list)) or len(item) != 2:
            raise ModelError(f"{name}: ожидалась пара чисел, получено {item!r}")
        first = check_int(f"{name}[]", item[0], 1, ID_MAX)
        second = check_opt_int(f"{name}[]", item[1], 0) if second_optional else check_int(f"{name}[]", item[1], 0)
        out.append((first, second))
    out.sort(key=lambda pair: pair[0])
    return tuple(out)


@dataclass(frozen=True, slots=True)
class Solution:
    """Результат `plan`: расписание (возможно частичное) или отказ с кодом.

    `ok` — сессии, задачи вне расписания, опоздания, нарушения мягких правил, баллы, горизонт
    (обязателен). `failed` — только `failure` и `stats`: прежнее расписание остаётся, новой версии нет.

    * `items` — по возрастанию `(start, task, end)`; все в UTC.
    * `late` — пары `(задача, late_min)`: минут от срока до конца последней сессии задачи.
    * `soft_violations` — пары `(правило, amount_min)`: минуты работы сверх нормы; `None` — у мер
      «число» и «нарушено / нет» величина не в минутах (клиенту показывают только текст правила).
    * `points` — десятичная строка с двумя знаками (`"55.50"`), `None`, если баллов нет ни у одной
      задачи. Решатель считает точной дробью и округляет один раз (`format_points`).
    * `stats` — JSON-статистика решателя без текстов пользователя (ключи — решение пакета B:
      размеры модели, статус и время фаз, `time_capped`, `gap_stopped`, `phase2`, `heavy_rules` и т. п.).
    """

    status: Literal["ok", "failed"]
    failure: str | None = None
    items: tuple[ScheduleItem, ...] = ()
    unscheduled: tuple[Unscheduled, ...] = ()
    late: tuple[tuple[int, int], ...] = ()
    soft_violations: tuple[tuple[int, int | None], ...] = ()
    points: str | None = None
    horizon_start: dt.datetime | None = None
    horizon_end: dt.datetime | None = None
    stats: Mapping[str, Any] = field(default_factory=FrozenDict)

    def __post_init__(self) -> None:
        status = check_choice("решение: status", self.status, SOLUTION_STATUSES)
        for item in self.items:
            if not isinstance(item, ScheduleItem):
                raise ModelError(f"решение: items содержит не ScheduleItem: {item!r}")
        items = tuple(sorted(self.items, key=ScheduleItem.sort_key))
        unscheduled = tuple(self.unscheduled)
        for entry in unscheduled:
            if not isinstance(entry, Unscheduled):
                raise ModelError(f"решение: unscheduled содержит не Unscheduled: {entry!r}")
        late = _pairs("решение: late", self.late, second_optional=False)
        soft = _pairs("решение: soft_violations", self.soft_violations, second_optional=True)
        points = self.points
        if points is not None and (not isinstance(points, str) or not _POINTS_TEXT.fullmatch(points) or points == "-0.00"):
            raise ModelError(f"решение: баллы — строка вида «55.50» (два знака, без дроби и экспоненты), получено {points!r}")
        start = None if self.horizon_start is None else require_utc("решение: horizon_start", self.horizon_start)
        end = None if self.horizon_end is None else require_utc("решение: horizon_end", self.horizon_end)
        if status == "ok":
            if self.failure is not None:
                raise ModelError("решение: у ok не бывает failure")
            if start is None or end is None or end <= start:
                raise ModelError("решение: у ok обязательны horizon_start и horizon_end (конец позже начала)")
        else:
            check_choice("решение: failure", self.failure, FAILURE_CODES)
            if items or unscheduled or late or soft or points is not None:
                raise ModelError("решение: у failed нет ни сессий, ни отчёта, ни баллов")
        put(
            self,
            status=status,
            items=items,
            unscheduled=unscheduled,
            late=late,
            soft_violations=soft,
            points=points,
            horizon_start=start,
            horizon_end=end,
            stats=freeze(self.stats, "решение.stats"),
        )

    @property
    def ok(self) -> bool:
        return self.status == "ok"

    def report(self) -> dict[str, Any]:
        """Основа `Schedule.report`: `unscheduled`, `late`, `soft_violations`, `points`.

        Номера — числа; поле `amount_min` опущено, если величина не в минутах. Пакет E1 вправе
        дополнять словарь своими ключами (например, `inactive_refs`); `public.py` (E2) переводит
        номера в `T7`/`R4`.
        """
        return {
            "unscheduled": [entry.to_json() for entry in self.unscheduled],
            "late": [{"task": task, "late_min": minutes} for task, minutes in self.late],
            "soft_violations": [
                {"rule": rule, **({} if amount is None else {"amount_min": amount})} for rule, amount in self.soft_violations
            ],
            "points": self.points,
        }


def format_points(value: Fraction | int | None) -> str | None:
    """Баллы строкой «55.50»: округление до сотых половиной от нуля, целыми числами, без `float`.

    `Fraction(111, 2)` → `"55.50"`, `100/3` → `"33.33"`, `1/8` → `"0.13"`, `-1/8` → `"-0.13"`,
    `-1/1000` → `"0.00"` (минус нуля не бывает); `None` (баллов нет) → `None`.
    """
    if value is None:
        return None
    number = Fraction(value)
    cents = (2 * 100 * abs(number.numerator) + number.denominator) // (2 * number.denominator)
    sign = "-" if number < 0 and cents else ""
    return f"{sign}{cents // 100}.{cents % 100:02d}"


def enabled_grading(grading: Mapping[str, Any], disabled: Iterable[Any]) -> dict[str, Any]:
    """Формулы БРС без отключённых решателем (`disabled` — индексы в `sorted(grading)`, `Solution.stats["disabled_formulas"]`).

    Баллы расписания считаются только по ним: предмет отключённой формулы — как предмет без формулы. Этим пользуются
    `solve` (итог `points`) и `verify` (V19).
    """
    skipped = set(disabled)
    return {key: grading[key] for index, key in enumerate(sorted(grading)) if index not in skipped}


# размер сессии


def remaining_slots(task: Task, grid_minutes: int = DEFAULT_GRID_MINUTES) -> int:
    """Остаток работы в слотах: `ceil((duration_min − done_min) / grid)`; 0 — делать нечего."""
    return -(-task.remaining_min // check_int("шаг сетки", grid_minutes, 1))


def effective_session_bounds(
    task: Task,
    remaining: int,
    longest_piece: int | None = None,
    *,
    grid_minutes: int = DEFAULT_GRID_MINUTES,
) -> tuple[int, int]:
    """Границы одной сессии задачи в слотах: `(smin, smax)`. И компилятор, и `verify` берут их отсюда.

    * Неделимая задача: `(remaining, remaining)` — одна сессия на весь остаток.
    * Делимая: из `min_session_min`/`max_session_min` (по умолчанию 60 и 180 минут; `smin` округляется
      вверх, `smax` вниз, не меньше слота), `smax` не больше `longest_piece` — самого длинного
      доступного куска кандидатов (`None` — без ограничения), а `smin` понижается так, чтобы остаток
      был представим: `smin = min(smin, ⌊remaining / ⌈remaining / smax⌉⌋)`. Остаток меньше `smin`
      даёт `smin = remaining`.

    Всегда `1 ≤ smin ≤ smax` и остаток раскладывается на `⌈remaining / smax⌉` сессий размера от
    `smin` до `smax`. Пример: остаток 5 слотов при `smin = smax = 4` даёт `(2, 4)`, то есть 3 + 2.
    `compiler` и `verify` обязаны передавать одинаковый `longest_piece`.
    """
    check_int("остаток, слотов", remaining, 1)
    check_int("шаг сетки", grid_minutes, 1)
    if longest_piece is not None:
        check_int("longest_piece", longest_piece, 1)
    if not task.splittable:
        return remaining, remaining
    smin = max(1, -(-(task.min_session_min or DEFAULT_MIN_SESSION_MIN) // grid_minutes))
    smax = max(1, (task.max_session_min or DEFAULT_MAX_SESSION_MIN) // grid_minutes)
    smin = min(smin, smax)
    if longest_piece is not None:
        smax = min(smax, longest_piece)
    parts = -(-remaining // smax)
    return min(smin, remaining // parts), smax


# интерфейс запуска


@runtime_checkable
class SolverRunner(Protocol):
    """То, что вызывает остальной сервис; настоящий — `solver.runner.ThreadRunner`, в тестах — `FakeRunner`."""

    async def solve(self, problem: Problem) -> Solution:
        """Решить; отмена — отменой ожидающей корутины (`CancelledError` доходит до решателя и останавливает его)."""
        ...

    def stats(self) -> dict[str, int]:
        """`{"running": n, "queued": n}` — для `GET /internal/health`."""
        ...

    async def close(self) -> None:
        """Остановить пул; вызывается при остановке сервиса."""
        ...
