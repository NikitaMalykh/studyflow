from __future__ import annotations

import datetime as dt
import enum
from collections.abc import Iterable, Iterator, Mapping
from dataclasses import dataclass, field
from decimal import Decimal
from fractions import Fraction
from typing import Any, Final

from ..checks import ModelError, check_choice, check_int, check_opt_int, put
from ..limits import LATE_PERCENT_MAX
from .scalars import (
    ScalarError,
    normalize_label,
    parse_number,
    parse_task_id,
    parse_time,
)


class Kind(enum.Enum):
    """Тип узла."""

    NUM = "число"
    BOOL = "условие"
    RULE = "утверждение"


NUM: Final = Kind.NUM
BOOL: Final = Kind.BOOL
RULE: Final = Kind.RULE

# Типы значений полей (их разбирает check.py).
F_TASKS: Final = "tasks"  # объект отбора {ids, course, kind}
F_WEEKDAYS: Final = "weekdays"  # список дней недели 1…7
F_DATES: Final = "dates"  # список дат ГГГГ-ММ-ДД
F_DATE: Final = "date"  # одна дата
F_TIME_FROM: Final = "time_from"  # ЧЧ:ММ, начало интервала
F_TIME_TO: Final = "time_to"  # ЧЧ:ММ, конец интервала (допускает 24:00)
F_HOURS_DAY: Final = "hours_day"  # число часов 0…24
F_HOURS_WEEK: Final = "hours_week"  # число часов 0…168
F_LIMIT: Final = "limit"  # целое 0…300
F_TASK_ID: Final = "task_id"  # идентификатор задачи
F_STAMP: Final = "stamp"  # местное время ГГГГ-ММ-ДД ЧЧ:ММ
F_NUM: Final = "num"  # узел-число
F_NUMS: Final = "nums"  # список узлов-чисел
F_BOOL: Final = "bool"  # узел-условие
F_BOOLS: Final = "bools"  # список узлов-условий (при ожидаемом утверждении — список утверждений)
F_RULES: Final = "rules"  # список узлов-утверждений
F_BRANCH: Final = "branch"  # ветвь if: тип по типу самого if
F_LEVELS: Final = "levels"  # step: пары [порог, значение], константы
F_XY: Final = "xy"  # piecewise: пары [x, y], константы
F_CONST: Final = "const"  # узел-константа (без points, count, hours, total, scheduled, done)


@dataclass(frozen=True, slots=True)
class FieldSpec:
    name: str
    type: str
    required: bool = False
    aliases: tuple[str, ...] = ()  # другие имена того же поля (только из таблицы черновика)
    min_items: int = 0  # для списков
    max_items: int | None = None  # None — `MAX_LIST_ITEMS`; точное число — `min_items == max_items`


@dataclass(frozen=True, slots=True)
class OpSpec:
    name: str  # каноническое имя
    kind: Kind
    fields: tuple[FieldSpec, ...]
    summary: str  # одна строка по-русски: смысл (для таблиц и сообщений)
    example: Mapping[str, Any]  # канонический пример: проходит `check`, возвращается без изменений
    binary_aliases: bool = False  # допустимы поля черновика `left` / `right` вместо `args: [left, right]`

    @property
    def key(self) -> str:
        return f"{self.name}/{self.kind.name.lower()}"

    def field(self, name: str) -> FieldSpec | None:
        return next((spec for spec in self.fields if spec.name == name), None)


def _f(name: str, ftype: str, **kwargs: Any) -> FieldSpec:
    return FieldSpec(name, ftype, **kwargs)


_SEL = _f(F_TASKS, F_TASKS)
_DAYS = (_f("weekdays", F_WEEKDAYS), _f("dates", F_DATES), _f("date_from", F_DATE), _f("date_to", F_DATE))
_TIME = (_f("time_from", F_TIME_FROM), _f("time_to", F_TIME_TO))
_NARGS = _f("args", F_NUMS, required=True, min_items=2)
_PAIR = _f("args", F_NUMS, required=True, min_items=2, max_items=2)
_RULES = _f("rules", F_RULES, required=True, min_items=2)

RULE_OPS: Final = (
    OpSpec("no_work", RULE, (_SEL, *_DAYS, *_TIME), "не ставить отобранные задачи в указанные дни и часы", {"op": "no_work", "weekdays": [6, 7]}),
    OpSpec(
        "only_work", RULE, (_SEL, *_DAYS, *_TIME), "ставить отобранные задачи только в указанные дни и часы",
        {"op": "only_work", "tasks": {"course": "Матан"}, "time_from": "08:00", "time_to": "12:00"},
    ),
    OpSpec(
        "max_hours_per_day", RULE, (_f("hours", F_HOURS_DAY, required=True, aliases=("limit",)), _SEL, *_DAYS),
        "не больше стольких часов работы в день", {"op": "max_hours_per_day", "hours": 4},
    ),
    OpSpec(
        "max_tasks_per_day", RULE, (_f("limit", F_LIMIT, required=True), _SEL, *_DAYS),
        "не больше стольких разных задач в день", {"op": "max_tasks_per_day", "limit": 3},
    ),
    OpSpec(
        "max_hours_per_week", RULE, (_f("hours", F_HOURS_WEEK, required=True), _SEL),
        "не больше стольких часов работы за календарную неделю (пн–вс)", {"op": "max_hours_per_week", "hours": 20},
    ),
    OpSpec(
        "order", RULE, (_f("first", F_TASK_ID, required=True), _f("then", F_TASK_ID, required=True)),
        "если стоят обе задачи, вторая начинается после конца первой", {"op": "order", "first": "T1", "then": "T2"},
    ),
    OpSpec(
        "pin", RULE, (_f("task", F_TASK_ID, required=True), _f("start", F_STAMP, required=True)),
        "неделимая задача, если стоит, начинается ровно в это местное время",
        {"op": "pin", "task": "T3", "start": "2026-11-20 18:00"},
    ),
    OpSpec(
        "all_of", RULE, (_RULES,), "должны выполняться все правила",
        {"op": "all_of", "rules": [{"op": "no_work", "weekdays": [6, 7]}, {"op": "max_hours_per_day", "hours": 4}]},
    ),
    OpSpec(
        "any_of", RULE, (_RULES,), "должно выполняться хотя бы одно правило (одна ветвь на всё расписание)",
        {"op": "any_of", "rules": [{"op": "no_work", "weekdays": [6]}, {"op": "no_work", "weekdays": [7]}]},
    ),
    OpSpec(
        "if", RULE,
        (_f("cond", F_BOOL, required=True, aliases=("condition",)), _f("then", F_BRANCH, required=True), _f("else", F_BRANCH)),
        "если условие истинно — первое правило, иначе второе (необязательно)",
        {"op": "if", "cond": {"op": ">=", "args": [{"op": "points", "tasks": {"kind": "lab"}}, 30]}, "then": {"op": "max_hours_per_day", "hours": 2}},
    ),
)  # fmt: skip

NUM_OPS: Final = (
    OpSpec("points", NUM, (_SEL,), "сумма баллов зачтённых задач отбора", {"op": "points", "tasks": {"kind": "lab"}}),
    OpSpec("count", NUM, (_SEL,), "число задач отбора с полным зачётом", {"op": "count", "tasks": {"kind": "lab"}}),
    OpSpec("total", NUM, (_SEL,), "число активных и выполненных задач отбора независимо от расписания", {"op": "total", "tasks": {"kind": "lab"}}),
    OpSpec("total_points", NUM, (_SEL,), "сумма баллов тех же задач независимо от расписания", {"op": "total_points", "tasks": {"kind": "lab"}}),
    OpSpec("hours", NUM, (_SEL, *_DAYS), "запланированные часы работы", {"op": "hours", "tasks": {"kind": "lab"}, "weekdays": [6, 7]}),
    OpSpec("add", NUM, (_NARGS,), "сумма", {"op": "add", "args": [{"op": "points", "tasks": {"kind": "lab"}}, 5]}, binary_aliases=True),
    OpSpec("sub", NUM, (_PAIR,), "разность первого и второго", {"op": "sub", "args": [100, {"op": "points", "tasks": {"kind": "lab"}}]}, binary_aliases=True),
    OpSpec("mul", NUM, (_NARGS,), "произведение; от расписания зависит не больше одного множителя", {"op": "mul", "args": [0.4, {"op": "points", "tasks": {"kind": "lab"}}]}, binary_aliases=True),
    OpSpec("div", NUM, (_PAIR,), "деление на ненулевую константу", {"op": "div", "args": [{"op": "points", "tasks": {"kind": "lab"}}, 4]}),
    OpSpec("min", NUM, (_NARGS,), "наименьшее", {"op": "min", "args": [{"op": "points", "tasks": {"kind": "lab"}}, 40]}, binary_aliases=True),
    OpSpec("max", NUM, (_NARGS,), "наибольшее", {"op": "max", "args": [{"op": "points", "tasks": {"kind": "lab"}}, {"op": "points", "tasks": {"kind": "test"}}]}, binary_aliases=True),
    OpSpec("floor", NUM, (_f("arg", F_NUM, required=True),), "округление вниз", {"op": "floor", "arg": {"op": "div", "args": [{"op": "points"}, 3]}}),
    OpSpec("ceil", NUM, (_f("arg", F_NUM, required=True),), "округление вверх", {"op": "ceil", "arg": {"op": "div", "args": [{"op": "points"}, 3]}}),
    OpSpec("round", NUM, (_f("arg", F_NUM, required=True),), "округление до ближайшего целого, половины вверх", {"op": "round", "arg": {"op": "div", "args": [{"op": "points"}, 3]}}),
    OpSpec(
        "if", NUM,
        (_f("cond", F_BOOL, required=True, aliases=("condition",)), _f("then", F_BRANCH, required=True), _f("else", F_BRANCH, required=True)),
        "значение выбранной ветви; условие не навязывается",
        {"op": "if", "cond": {"op": ">=", "args": [{"op": "points", "tasks": {"kind": "lab"}}, 30]}, "then": 5, "else": 0},
    ),
    OpSpec(
        "step", NUM, (_f("x", F_NUM, required=True), _f("levels", F_LEVELS, required=True, min_items=1), _f("below", F_CONST)),
        "значение наибольшего порога, не превышающего x; ниже наименьшего — below (по умолчанию 0)",
        {"op": "step", "x": {"op": "points"}, "levels": [[50, 3], [70, 4], [90, 5]], "below": 2},
    ),
    OpSpec(
        "piecewise", NUM, (_f("x", F_NUM, required=True), _f("points", F_XY, required=True, min_items=2)),
        "ломаная по точкам излома; вне крайних точек постоянна",
        {"op": "piecewise", "x": {"op": "points"}, "points": [[0, 0], [50, 60], [100, 100]]},
    ),
)  # fmt: skip

_CMP_EXAMPLE = {"op": ">=", "args": [{"op": "points", "tasks": {"kind": "lab"}}, 30]}
BOOL_OPS: Final = (
    *(
        OpSpec(name, BOOL, (_PAIR,), f"сравнение чисел: {name}", {"op": name, "args": [{"op": "points", "tasks": {"kind": "lab"}}, 30]}, binary_aliases=name in ("<=", ">=", "=="))
        for name in (">=", "<=", ">", "<", "==", "!=")
    ),
    OpSpec("and", BOOL, (_f("args", F_BOOLS, required=True, min_items=2),), "все условия истинны", {"op": "and", "args": [_CMP_EXAMPLE, {"op": "done", "task": "T1"}]}),
    OpSpec("or", BOOL, (_f("args", F_BOOLS, required=True, min_items=2),), "истинно хотя бы одно условие", {"op": "or", "args": [_CMP_EXAMPLE, {"op": "done", "task": "T1"}]}),
    OpSpec("not", BOOL, (_f("arg", F_BOOL, required=True),), "отрицание", {"op": "not", "arg": _CMP_EXAMPLE}),
    OpSpec("scheduled", BOOL, (_f("task", F_TASK_ID, required=True),), "задача стоит в расписании (в срок или с опозданием)", {"op": "scheduled", "task": "T1"}),
    OpSpec("done", BOOL, (_f("task", F_TASK_ID, required=True),), "задача зачтена полностью", {"op": "done", "task": "T1"}),
)  # fmt: skip

OPS: Final = (*RULE_OPS, *NUM_OPS, *BOOL_OPS)


# синонимы черновика


@dataclass(frozen=True, slots=True)
class OpAlias:
    """Имя операции из черновика владельца (регистр не важен) → канонический вид.

    * `renames` — переименование полей этой спеллинга (`days` → `weekdays`);
    * `nested` — поле → (поле, ключ внутри объекта): `task_type` → `tasks.kind`;
    * `presets` — поля, которые операция задаёт сама (`NO_WEEKENDS` → `weekdays: [6, 7]`);
    * `only_fields` — какие ещё поля допустимы у такого спеллинга (`None` — любые поля цели);
    * `when` — спеллинг действует только на месте узла этого типа (`AND` над утверждениями — `all_of`).
    """

    name: str
    target: str
    renames: Mapping[str, str] = field(default_factory=dict)
    nested: Mapping[str, tuple[str, str]] = field(default_factory=dict)
    presets: Mapping[str, Any] = field(default_factory=dict)
    only_fields: tuple[str, ...] | None = None
    when: Kind | None = None


DRAFT_ALIASES: Final = (
    OpAlias("restrict_days", "no_work", renames={"days": "weekdays"}),
    OpAlias("no_weekends", "no_work", presets={"weekdays": [6, 7]}, only_fields=("tasks",)),
    OpAlias("precedence", "order", renames={"task_a_id": "first", "task_b_id": "then"}),
    OpAlias("sum_tasks_type", "points", nested={"task_type": ("tasks", "kind")}),
    OpAlias("+", "add"),
    OpAlias("-", "sub"),
    OpAlias("*", "mul"),
    OpAlias("and", "all_of", renames={"args": "rules"}, when=RULE),
    OpAlias("or", "any_of", renames={"args": "rules"}, when=RULE),
)
# Остальные имена черновика (`MAX_HOURS_PER_DAY`, `MAX_TASKS_PER_DAY`, `IF`, `MIN`, `MAX`, `<=`, `>=`, `==`,
# `AND`, `OR` над условиями) отличаются от канонических только регистром; поля `limit` → `hours` (только у
# `max_hours_per_day`), `condition` → `cond`, `left`/`right` → `args` заданы в самих операциях.

_BY_NAME: Final[dict[str, tuple[OpSpec, ...]]] = {}
for _spec in OPS:
    _BY_NAME[_spec.name] = (*_BY_NAME.get(_spec.name, ()), _spec)
_SPEC_OF: Final = {(spec.name, spec.kind): spec for spec in OPS}


def spec_of(name: str, kind: Kind) -> OpSpec:
    return _SPEC_OF[name, kind]


def op_names(kind: Kind) -> tuple[str, ...]:
    """Канонические имена операций этого типа (в порядке реестра)."""
    return tuple(spec.name for spec in OPS if spec.kind is kind)


def lookup_ops(name: str, expected: Kind) -> tuple[OpSpec, OpAlias | None] | None:
    """Операция по имени (`name` уже в нижнем регистре) с учётом ожидаемого типа места.

    Возвращает (спецификация, синоним черновика или `None`) либо `None`, если такого имени нет.
    Имя, подходящее нескольким типам, разрешается по месту: `if` на месте числа — число, на месте
    утверждения — утверждение; `and` / `or` на месте утверждения — `all_of` / `any_of` (`AND` над правилами
    из `db.py`), иначе — условие.
    """
    for alias in DRAFT_ALIASES:
        if alias.name == name and (alias.when is None or alias.when is expected):
            return spec_of(alias.target, _target_kind(alias.target)), alias
    specs = _BY_NAME.get(name)
    if not specs:
        return None
    for spec in specs:
        if spec.kind is expected:
            return spec, None
    return specs[0], None


def _target_kind(name: str) -> Kind:
    return _BY_NAME[name][0].kind


# что язык знает о задачах


def points_to_fraction(value: Any) -> Fraction | None:
    """Баллы дробью: `Fraction`, `Decimal`, `int`, `float` или числовая строка; `None` — баллов нет."""
    if value is None:
        return None
    if isinstance(value, bool):
        raise ModelError(f"баллы: ожидалось число, получено {value!r}")
    try:
        number = value if isinstance(value, Fraction) else Fraction(value) if isinstance(value, (Decimal, int)) else parse_number(value)
    except (ScalarError, ValueError, OverflowError):
        raise ModelError(f"баллы: ожидалось конечное число, получено {value!r}") from None
    if not number >= 0:
        raise ModelError(f"баллы не могут быть отрицательными: {value!r}")
    return number


@dataclass(frozen=True, slots=True)
class TaskFacts:
    """Что нужно языку от задачи (проверка, границы, вычислитель). В `ctx` — активные и выполненные, удалённых нет.

    * `points` — баллы дробью; `None` — у задачи нет баллов (в формулах вносит 0);
    * `status` — `active` или `done` (выполненная: зачёт всегда полный, в расписании не стоит);
    * `late_percent` — доля баллов при опоздании, 0…100;
    * `splittable` — делимая ли (`None` — неизвестно); нужно для `pin`;
    * `depends_on` — номера предшественников (рёбра графа порядка);
    * `remaining_min` — остаток работы в минутах (`None` — неизвестен); верхняя граница `hours`.
    """

    num: int
    course: str | None = None
    kind: str | None = None
    points: Fraction | None = None
    status: str = "active"
    late_percent: int = 0
    splittable: bool | None = None
    depends_on: tuple[int, ...] = ()
    remaining_min: int | None = None

    def __post_init__(self) -> None:
        put(
            self,
            num=check_int("задача: номер", self.num, 1),
            points=points_to_fraction(self.points),
            status=check_choice("задача: статус", self.status, ("active", "done")),
            late_percent=check_int("задача: late_percent", self.late_percent, 0, LATE_PERCENT_MAX),
            depends_on=tuple(sorted({check_int("задача: зависимость", n, 1) for n in self.depends_on})),
            remaining_min=check_opt_int("задача: остаток", self.remaining_min, 0),
        )

    @classmethod
    def of(cls, task: Any) -> TaskFacts:
        """Из `planner.model.Task` (или любого объекта с теми же полями) либо `TaskFacts` как есть."""
        if isinstance(task, cls):
            return task
        return cls(
            num=task.num, course=task.course, kind=task.kind, points=task.points, status=task.status,
            late_percent=task.late_percent, splittable=getattr(task, "splittable", None),
            depends_on=tuple(task.depends_on), remaining_min=getattr(task, "remaining_min", None),
        )  # fmt: skip

    @property
    def done(self) -> bool:
        return self.status == "done"

    @property
    def points_value(self) -> Fraction:
        return Fraction(0) if self.points is None else self.points


def facts_of(tasks: Iterable[Any]) -> tuple[TaskFacts, ...]:
    """Факты о задачах по возрастанию номера; удалённые (`status = deleted`) пропускаются."""
    return tuple(sorted((TaskFacts.of(task) for task in tasks if getattr(task, "status", "active") != "deleted"), key=lambda fact: fact.num))


def course_key(task: Any) -> str:
    """Ключ предмета задачи для сравнения: без регистра и пробелов; пустая строка — предмета нет."""
    return normalize_label(getattr(task, "course", None))


@dataclass(frozen=True, slots=True)
class Scope:
    """Неявное сужение отбора формулой предмета: задачи только этого предмета.

    `Scope.of("Физика")` — задачи предмета «Физика» (без учёта регистра); `Scope.of(None)` — задачи без предмета
    (формула с ключом `""`). Отсутствие `Scope` (параметр `None`) — без сужения: так работают правила.
    """

    course: str = ""  # нормализованный ключ; пустая строка — «без предмета»

    @classmethod
    def of(cls, course: str | None) -> Scope:
        return cls(normalize_label(course))

    def matches(self, task: Any) -> bool:
        return course_key(task) == self.course


@dataclass(frozen=True, slots=True)
class Selector:
    """Отбор задач `tasks: {ids, course, kind}`: все заданные условия вместе; без условий — все задачи."""

    ids: frozenset[int] | None = None
    course: str | None = None  # нормализованный ключ
    kind: str | None = None

    @classmethod
    def of(cls, canon: Mapping[str, Any] | None) -> Selector:
        """Из канонического объекта `tasks` (или `None`). Идентификаторы читаются терпимо, подписи нормализуются."""
        if not canon:
            return cls()
        ids = canon.get("ids")
        course = canon.get("course")
        kind = canon.get("kind")
        return cls(
            ids=None if ids is None else frozenset(parse_task_id(item) for item in ids),
            course=None if course is None else normalize_label(course),
            kind=None if kind is None else normalize_label(kind),
        )

    def matches(self, task: Any, scope: Scope | None = None) -> bool:
        if scope is not None and not scope.matches(task):
            return False
        if self.ids is not None and task.num not in self.ids:
            return False
        if self.course is not None and course_key(task) != self.course:
            return False
        return self.kind is None or normalize_label(getattr(task, "kind", None)) == self.kind


def select_tasks(tasks: Iterable[Any], canon: Mapping[str, Any] | None, scope: Scope | None = None) -> list[Any]:
    """Задачи, подходящие под канонический отбор `tasks` (может быть `None`) и под предмет формулы."""
    selector = Selector.of(canon)
    return [task for task in tasks if selector.matches(task, scope)]


# обход канонических деревьев

# Поля узла, в которых лежат дочерние узлы (по порядку обхода).
_CHILD_FIELDS: Final = ("args", "arg", "x", "cond", "then", "else", "below", "rules")


def children(node: Mapping[str, Any], path: str = "") -> Iterator[tuple[str, Any]]:
    """Дочерние узлы канонического узла: (путь, узел). Пары `levels` и `points` у `step` / `piecewise` раскрываются."""

    def at(name: str) -> str:
        return f"{path}.{name}" if path else name

    for name in _CHILD_FIELDS:
        value = node.get(name)
        if value is None:
            continue
        if isinstance(value, (list, tuple)):
            for index, item in enumerate(value):
                yield f"{at(name)}[{index}]", item
        else:
            yield at(name), value
    pairs = node.get("levels") if node.get("op") == "step" else node.get("points") if node.get("op") == "piecewise" else None
    name = "levels" if node.get("op") == "step" else "points"
    for index, pair in enumerate(pairs or ()):
        for side, item in enumerate(pair):
            yield f"{at(name)}[{index}][{side}]", item


def walk(node: Any, path: str = "") -> Iterator[tuple[str, Mapping[str, Any]]]:
    """Все узлы-объекты канонического дерева (в порядке «сначала узел, потом дети»): (путь, узел)."""
    if isinstance(node, Mapping):
        yield path, node
        for child_path, child in children(node, path):
            yield from walk(child, child_path)


DEP_LITERAL: Final = 0  # число, не зависящее ни от данных, ни от расписания
DEP_DATA: Final = 1  # зависит от данных на момент построения (`total`, `total_points`), но не от расписания
DEP_SCHEDULE: Final = 2  # зависит от расписания (`points`, `count`, `hours`, `scheduled`, `done`)

_SCHEDULE_OPS: Final = frozenset({"points", "count", "hours", "scheduled", "done"})
_DATA_OPS: Final = frozenset({"total", "total_points"})


def dependence(node: Any) -> int:
    """От чего зависит значение канонического узла: `DEP_LITERAL` < `DEP_DATA` < `DEP_SCHEDULE`.

    Признак определяется формой дерева, а не данными (language-formulas/A7): `points` по пустой выборке —
    всё равно зависящий от расписания узел. «Константа» для `mul` — не выше `DEP_DATA`; для `div`, порогов и
    точек `step` / `piecewise` — только `DEP_LITERAL`.
    """
    if not isinstance(node, Mapping):
        return DEP_LITERAL
    op = node.get("op")
    if op in _SCHEDULE_OPS:
        return DEP_SCHEDULE
    level = DEP_DATA if op in _DATA_OPS else DEP_LITERAL
    for _, child in children(node):
        level = max(level, dependence(child))
        if level == DEP_SCHEDULE:
            break
    return level


def referenced_tasks(node: Any) -> frozenset[int]:
    """Номера задач, на которые ссылается каноническое дерево (`ids`, `order`, `pin`, `scheduled`, `done`)."""
    found: set[int] = set()
    for _, item in walk(node):
        op = item.get("op")
        selector = item.get("tasks")
        if isinstance(selector, Mapping) and selector.get("ids"):
            found.update(parse_task_id(value) for value in selector["ids"])
        if op == "order":
            found.update(parse_task_id(item[key]) for key in ("first", "then") if key in item)
        elif op in ("pin", "scheduled", "done") and "task" in item:
            found.add(parse_task_id(item["task"]))
    return frozenset(found)


def day_ok(node: Mapping[str, Any], day: dt.date) -> bool:
    """День проходит ВСЕ заданные фильтры дней узла (`weekdays`, `dates`, `date_from`, `date_to`) — пересечение.

    Без фильтров подходит любой день. Единое определение для вычислителя, проверки и компилятора: `no_work`,
    `only_work`, `max_hours_per_day`, `max_tasks_per_day` и `hours` называют дни одинаково. `day` — местная дата.
    """
    weekdays = node.get("weekdays")
    if weekdays is not None and day.isoweekday() not in weekdays:
        return False
    dates = node.get("dates")
    iso = day.isoformat()
    if dates is not None and iso not in dates:
        return False
    low, high = node.get("date_from"), node.get("date_to")
    return not ((low is not None and iso < low) or (high is not None and iso > high))


def time_window(node: Mapping[str, Any]) -> tuple[int, int] | None:
    """Время суток `[time_from, time_to)` канонического `no_work` / `only_work` в минутах от полуночи.

    `None` — полей нет (весь день). В каноническом виде поля идут парой; конец суток — 1440.
    """
    if "time_from" in node or "time_to" in node:
        return parse_time(node.get("time_from", "00:00")), parse_time(node.get("time_to", "24:00"), end=True)
    return None


def has_time_of_day(node: Any) -> bool:
    """Есть ли в каноническом дереве `no_work` / `only_work` со временем суток (`time_from` / `time_to`)."""
    return any(item.get("op") in ("no_work", "only_work") and ("time_from" in item or "time_to" in item) for _, item in walk(node))


def iter_static_rules(spec: Mapping[str, Any]) -> Iterator[Mapping[str, Any]]:
    """Правила «верхнего уровня» канонического жёсткого правила: `all_of` раскрывается, остальное отдаётся как есть.

    Именно их компилятор применяет статически (отсев и обрезка кандидатов, рёбра графа порядка, §5.3);
    всё под `any_of` / `if` — под литералом.
    """
    if spec.get("op") == "all_of":
        for item in spec["rules"]:
            yield from iter_static_rules(item)
    else:
        yield spec


def static_order_edges(spec: Mapping[str, Any]) -> list[tuple[int, int]]:
    """Рёбра `(first, then)` жёстких `order` верхнего уровня канонического правила (для графа порядка и поиска циклов)."""
    return [
        (parse_task_id(item["first"]), parse_task_id(item["then"]))
        for item in iter_static_rules(spec)
        if item.get("op") == "order"
    ]


# справка для модели

RULE_DOC: Final = """A rule is a JSON object with an "op" field. Simple rules:
  {"op":"no_work","weekdays":[6,7]} — no work on these weekdays (1 = Monday … 7 = Sunday); instead of or together with weekdays: "dates":["2026-11-21"], "date_from"/"date_to" (inclusive), time of day "time_from":"21:00","time_to":"24:00" ([from, to); 24:00 only in time_to; a night interval takes two rules). All given filters apply together (intersection). Tasks — "tasks".
  {"op":"only_work","tasks":{"course":"Матан"},"time_from":"08:00","time_to":"12:00"} — schedule these tasks only on the given days and hours (same fields)
  {"op":"max_hours_per_day","hours":4} — at most this many hours of work per day ("weekdays", "dates", "tasks" allowed)
  {"op":"max_tasks_per_day","limit":3} — at most this many different tasks per day (0 — none)
  {"op":"max_hours_per_week","hours":20} — at most this many per calendar week Mon–Sun (a week that started before today counts only its remaining days)
  {"op":"order","first":"T1","then":"T2"} — T2 starts after T1 ends, if both are scheduled
  {"op":"pin","task":"T3","start":"2026-11-20 18:00"} — a non-splittable task, if scheduled, starts exactly at this local time
Selector "tasks": {"ids":["T1","T2"]}, {"course":"Физика"}, {"kind":"lab"} or a combination (all conditions together); without it the rule applies to all tasks.
Compound: {"op":"all_of","rules":[…]} — all rules; {"op":"any_of","rules":[…]} — at least one, ONE branch for the whole schedule (to allow each session any of the options, forbid the complement with no_work); {"op":"if","cond":condition,"then":rule,"else":rule} — the condition is written as in grading formulas (else is optional).
A rule with a time of day can only be hard. A condition alone is not a rule: "the task is mandatory" is priority must."""

FORMULA_DOC: Final = """A formula is a number or a JSON object with an "op" field. Fractions are exact (0.4 = 2/5).
Credit: a task that is done or scheduled on time is credited in full; one finished late brings points with the factor late_percent/100 (credited in full only when late_percent = 100); one left out of the schedule brings 0.
Numbers:
  {"op":"points","tasks":{"kind":"lab"}} — sum of points of the selected tasks with credit applied (selector tasks: ids, course, kind; in a subject formula the selection is already narrowed to that subject; a task without points counts as 0)
  {"op":"count","tasks":{"kind":"lab"}} — number of selected tasks credited in full
  {"op":"total","tasks":{"kind":"lab"}}, {"op":"total_points","tasks":{"kind":"lab"}} — number of selected tasks and the sum of their points regardless of the schedule (as of the build)
  {"op":"hours","tasks":{"kind":"lab"},"weekdays":[6,7]} — scheduled hours of work (filters weekdays, dates, date_from, date_to)
  {"op":"add","args":[{"op":"points"},5]} — sum; likewise min and max (2 or more arguments), sub — exactly 2
  {"op":"mul","args":[0.4,{"op":"points"}]} — product: at most one factor may depend on the schedule; {"op":"div","args":[{"op":"points"},4]} — division by a constant ≠ 0
  {"op":"floor","arg":{"op":"points"}} — rounding to an integer; likewise ceil and round (round: halves up)
  {"op":"if","cond":{"op":">=","args":[{"op":"points"},30]},"then":5,"else":0} — value of the chosen branch
  {"op":"step","x":{"op":"points"},"levels":[[50,3],[70,4],[90,5]],"below":2} — value of the highest threshold not above x; below the lowest — below (default 0); thresholds and values are numbers
  {"op":"piecewise","x":{"op":"points"},"points":[[0,0],[50,60],[100,100]]} — polyline through the points (at least two, distinct x), constant outside the end points
Conditions: {"op":">=","args":[{"op":"points"},30]} (also "<=", ">", "<", "==", "!="); {"op":"and","args":[{"op":"done","task":"T1"},{"op":"scheduled","task":"T2"}]} (and "or"); {"op":"not","arg":{"op":"done","task":"T1"}}; scheduled — the task is in the schedule, done — credited in full.
A condition cannot be added or multiplied: use {"op":"if","cond":…,"then":1,"else":0}. Take the number of tasks and the maximum points from total and total_points, but they cannot be divisors: a divisor is only a number (put the maximum points in as a number). Bring the subject total to a 100-point scale. "All labs on time": {"op":"and","args":[{"op":">=","args":[{"op":"total","tasks":{"kind":"lab"}},1]},{"op":"==","args":[{"op":"count","tasks":{"kind":"lab"}},{"op":"total","tasks":{"kind":"lab"}}]}]}."""
