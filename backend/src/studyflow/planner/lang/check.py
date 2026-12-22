from __future__ import annotations

import datetime as dt
import difflib
import math
from collections import deque
from collections.abc import Iterable, Iterator, Mapping
from dataclasses import dataclass
from fractions import Fraction
from typing import Any, Final

from ..limits import (
    DEFAULT_GRID_MINUTES,
    DEFAULT_HORIZON_DAYS_MAX,
    MAX_LIST_ITEMS,
    MAX_TREE_DEPTH,
    MAX_TREE_NODES,
    RULE_HOURS_DAY_MAX,
    RULE_HOURS_WEEK_MAX,
    RULE_LIMIT_MAX,
)
from ..values import get_zone
from .bounds import BoundsEnv, BoundsError, iv_const, tree_bounds
from .scalars import (
    ScalarError,
    clean_course,
    clean_kind,
    emit_number,
    format_fraction,
    format_stamp,
    format_task_id,
    format_time,
    parse_date,
    parse_int,
    parse_number,
    parse_stamp,
    parse_task_id,
    parse_time,
    parse_weekday,
    quote,
)
from .schema import (
    BOOL,
    DEP_LITERAL,
    F_BOOL,
    F_BOOLS,
    F_BRANCH,
    F_CONST,
    F_DATE,
    F_DATES,
    F_HOURS_DAY,
    F_HOURS_WEEK,
    F_LEVELS,
    F_LIMIT,
    F_NUM,
    F_NUMS,
    F_RULES,
    F_STAMP,
    F_TASK_ID,
    F_TASKS,
    F_TIME_FROM,
    F_TIME_TO,
    F_WEEKDAYS,
    F_XY,
    NUM,
    OPS,
    RULE,
    FieldSpec,
    Kind,
    OpAlias,
    OpSpec,
    Scope,
    TaskFacts,
    dependence,
    facts_of,
    has_time_of_day,
    lookup_ops,
    op_names,
    select_tasks,
    static_order_edges,
    walk,
)

_ERR: Final = object()  # значение поля не разобрано: ошибка уже записана
_LISTING_MAX: Final = 12  # сколько идентификаторов называть в тексте «задачи нет; есть: …»
_OP_NAME_MAX: Final = 40

# Подсказки к именам, которых нет в языке (только для текста ошибки; принимаются они не как синонимы).
_SUGGEST: Final = {
    "≥": ">=", "≤": "<=", "≠": "!=", "=": "==", "&&": "and", "||": "or", "!": "not", "×": "*", "÷": "div",
    "ge": ">=", "le": "<=", "gt": ">", "lt": "<", "eq": "==", "ne": "!=", "neg": "sub", "abs": "max",
    "sum": "add", "ceiling": "ceil", "none_of": "no_work", "forbid": "no_work", "only": "only_work",
}  # fmt: skip

_ITEMS: Final = {
    "args": ("аргумент", "аргумента", "аргументов"),
    "rules": ("правило", "правила", "правил"),
    "levels": ("ступень", "ступени", "ступеней"),
    "points": ("точка", "точки", "точек"),
    "ids": ("идентификатор", "идентификатора", "идентификаторов"),
    "weekdays": ("день", "дня", "дней"),
    "dates": ("дата", "даты", "дат"),
}


def _plural(count: int, forms: tuple[str, str, str]) -> str:
    """«1 аргумент», «2 аргумента», «5 аргументов»."""
    if count % 10 == 1 and count % 100 != 11:
        return forms[0]
    if 2 <= count % 10 <= 4 and not 12 <= count % 100 <= 14:
        return forms[1]
    return forms[2]


def _genitive(count: int, forms: tuple[str, str, str]) -> str:
    """После «не меньше N»: «не меньше 1 аргумента», «не меньше 2 аргументов»."""
    return forms[1] if count == 1 else forms[2]


# ошибки


@dataclass(frozen=True, slots=True)
class LangProblem:
    """Одна ошибка: путь до узла (`rules[1].tasks.kind`; пустой — корень), код и текст по-русски."""

    path: str
    code: str
    message: str

    def __str__(self) -> str:
        return f"{self.path or '(корень)'}: {self.message}"


class LangError(ValueError):
    """Дерево не принято: `problems` — все найденные ошибки; `text()` — вид для модели (`ToolError`)."""

    def __init__(self, problems: Iterable[LangProblem]) -> None:
        self.problems = tuple(problems)
        if not self.problems:
            raise ValueError("LangError без ошибок")
        super().__init__("; ".join(str(problem) for problem in self.problems))

    def __reduce__(self) -> tuple[Any, ...]:
        return (type(self), (self.problems,))

    def text(self, prefix: str = "", limit: int | None = 15) -> str:
        """По строке на ошибку: `путь: что не так, что допустимо`; `prefix` («rule», «formula») ставится перед путём.

        Не больше `limit` ошибок (результат инструмента ограничен `tool_max_output`); остальное — счётчиком.
        """
        lines = []
        for problem in self.problems[:limit]:
            where = f"{prefix}.{problem.path}" if prefix and problem.path else prefix or problem.path or "(корень)"
            lines.append(f"{where}: {problem.message}")
        if limit is not None and len(self.problems) > limit:
            lines.append(f"… и ещё {len(self.problems) - limit} ошибок: исправьте перечисленные и повторите вызов")
        return "\n".join(lines)


# контекст


@dataclass(frozen=True, slots=True)
class LangContext:
    """Данные для проверки: задачи, рёбра порядка, шаг сетки, пределы размера.

    * `tasks` — `TaskFacts` активных и выполненных задач (удалённых нет); `None` — данных нет, ссылки на
      задачи не проверяются;
    * `order_edges` — рёбра `(first, then)` жёстких включённых `order` верхнего уровня ДРУГИХ правил (для
      проверки цикла; рёбра `depends_on` берутся из `tasks`);
    * `grid_minutes` — шаг сетки (знаменатель `hours`);
    * `max_nodes`, `max_depth`, `max_list_items` — пределы дерева (по умолчанию `planner/limits.py`);
    * `horizon_days` — наибольший горизонт `Problem.horizon_days_max` (верхняя граница `hours` — `horizon_days · 24`);
    * `timezone` — пояс профиля: `pin` на несуществующее в нём местное время (перевод часов вперёд) отклоняется;
      `None` — не проверяется.
    """

    tasks: tuple[TaskFacts, ...] | None = ()
    order_edges: tuple[tuple[int, int], ...] = ()
    grid_minutes: int = DEFAULT_GRID_MINUTES
    max_nodes: int = MAX_TREE_NODES
    max_depth: int = MAX_TREE_DEPTH
    max_list_items: int = MAX_LIST_ITEMS
    horizon_days: int = DEFAULT_HORIZON_DAYS_MAX
    timezone: str | None = None

    def __post_init__(self) -> None:
        if self.tasks is not None:
            facts = tuple(sorted((TaskFacts.of(task) for task in self.tasks), key=lambda fact: fact.num))
            if len({fact.num for fact in facts}) != len(facts):
                raise ValueError("LangContext: номера задач повторяются")
            object.__setattr__(self, "tasks", facts)
        object.__setattr__(self, "order_edges", tuple((int(a), int(b)) for a, b in self.order_edges))

    @classmethod
    def from_tasks(
        cls,
        tasks: Iterable[Any],
        rules: Iterable[Any] = (),
        *,
        grid_minutes: int = DEFAULT_GRID_MINUTES,
        horizon_days: int = DEFAULT_HORIZON_DAYS_MAX,
        exclude_rule: int | None = None,
    ) -> LangContext:
        """Из задач (`planner.model.Task` или `TaskFacts`; удалённые пропускаются) и правил (`planner.model.Rule`).

        Рёбра порядка берутся из жёстких включённых правил, кроме `exclude_rule` (правка правила не должна
        сталкиваться с его же прежним видом).
        """
        facts = facts_of(tasks)
        edges: list[tuple[int, int]] = []
        for rule in rules:
            if rule.hard and rule.enabled and rule.num != exclude_rule:
                edges.extend(static_order_edges(rule.spec))
        return cls(tasks=facts, order_edges=tuple(edges), grid_minutes=grid_minutes, horizon_days=horizon_days)

    @classmethod
    def unchecked(cls) -> LangContext:
        """Без данных: структура проверяется, существование задач — нет."""
        return cls(tasks=None)


# обход


class _Abort(Exception):
    """Дерево слишком велико: дальше не обходим (ошибка уже записана)."""


@dataclass(slots=True)
class _Res:
    canon: Any
    kind: Kind


def _key(name: Any) -> str:
    return str(name).strip().lower()


def _name(key: Any) -> str:
    """Имя поля так, как его написала модель, — для путей и текстов ошибок: одна строка без невидимых символов, не длиннее 40."""
    return quote(str(key))[1:-1]  # `quote` оборачивает в «…»


def _at(path: str, name: str) -> str:
    return f"{path}.{name}" if path else name


def _describe(raw: Any) -> str:
    if isinstance(raw, bool):
        return "true/false"
    if raw is None:
        return "null"
    if isinstance(raw, (int, float)):
        return f"число {quote(raw)}"
    if isinstance(raw, str):
        return f"строка {quote(raw)}"
    if isinstance(raw, (list, tuple)):
        return "список"
    if isinstance(raw, Mapping):
        return "объект"
    return type(raw).__name__


def _node_words(expected: Kind) -> str:
    """Как выглядит узел этого типа: у числа есть и запись числом."""
    return 'число или объект с полем "op"' if expected is NUM else f'{expected.value}: объект с полем "op"'


_HINT_RULE: Final = (
    "в языке нет утверждения «требую, чтобы условие выполнялось» (иначе расписание могло бы стать неразрешимым): "
    "обязательность задачи задаётся приоритетом must, а «если условие, то правило» — через {\"op\":\"if\",\"cond\":…,\"then\":правило}"
)
_HINTS: Final = {
    (NUM, BOOL): 'чтобы превратить условие в число, используйте {"op":"if","cond":…,"then":1,"else":0}',
    (NUM, RULE): "правило не имеет числового значения",
    (BOOL, NUM): 'сравните число с чем-нибудь: {"op":">=","args":[…,…]}',
    (BOOL, RULE): "правило не бывает условием",
    (RULE, NUM): _HINT_RULE,
    (RULE, BOOL): _HINT_RULE,
}


class _Walker:
    def __init__(self, ctx: LangContext | None, scope: Scope | None) -> None:
        self.ctx = ctx if ctx is not None else LangContext.unchecked()
        self.scope = scope
        self.problems: list[LangProblem] = []
        self.count = 0
        facts = self.ctx.tasks
        self.known: dict[int, TaskFacts] | None = None if facts is None else {fact.num: fact for fact in facts}
        self.env = BoundsEnv(tasks=facts or (), scope=scope, grid_minutes=self.ctx.grid_minutes, horizon_days=self.ctx.horizon_days)

    # -- служебное

    def err(self, path: str, code: str, message: str) -> None:
        self.problems.append(LangProblem(path, code, message))

    def run(self, raw: Any, expected: Kind) -> _Res | None:
        try:
            return self.node(raw, "", expected, 1)
        except _Abort:
            return None

    def _listing(self) -> str:
        assert self.known is not None
        if not self.known:
            return "задач пока нет"
        numbers = sorted(self.known)
        shown = ", ".join(format_task_id(n) for n in numbers[:_LISTING_MAX])
        more = len(numbers) - _LISTING_MAX
        return f"есть: {shown}" + (f" и ещё {more}" if more > 0 else "")

    def _list(self, raw: Any, path: str, name: str, *, min_items: int, max_items: int | None) -> list[Any] | None:
        if not isinstance(raw, (list, tuple)):
            self.err(path, "bad_type", f"«{name}»: ожидался список, получено: {_describe(raw)}")
            return None
        limit = self.ctx.max_list_items if max_items is None else min(max_items, self.ctx.max_list_items)
        forms = _ITEMS.get(name, ("элемент", "элемента", "элементов"))
        exact = max_items is not None and max_items == min_items
        if exact and len(raw) != min_items:
            self.err(path, "too_few_items" if len(raw) < min_items else "too_many_items", f"в списке «{name}» нужно ровно {min_items} {_plural(min_items, forms)}, получено {len(raw)}")
            return None
        if len(raw) > limit:
            self.err(path, "too_many_items", f"в списке «{name}» {len(raw)} {_plural(len(raw), forms)}, допустимо не больше {limit}")
            return None
        if len(raw) < min_items:
            code = "empty_list" if not raw else "too_few_items"
            self.err(path, code, f"в списке «{name}» нужно не меньше {min_items} {_genitive(min_items, forms)}, получено {len(raw)}")
            return None
        return list(raw)

    # -- узел

    def node(self, raw: Any, path: str, expected: Kind, depth: int) -> _Res | None:
        self.count += 1
        if self.count > self.ctx.max_nodes:
            self.err(path, "too_many_nodes", f"в дереве больше {self.ctx.max_nodes} узлов (числа тоже узлы): упростите дерево или разбейте его на несколько правил")
            raise _Abort
        if depth > self.ctx.max_depth:
            self.err(path, "too_deep", f"дерево глубже {self.ctx.max_depth} уровней: упростите вложенность")
            return None
        start = len(self.problems)
        res = self._node(raw, path, expected, depth)
        return res if len(self.problems) == start else None

    def _node(self, raw: Any, path: str, expected: Kind, depth: int) -> _Res | None:
        if isinstance(raw, Mapping):
            return self._operation(raw, path, expected, depth)
        if isinstance(raw, bool) or not isinstance(raw, (int, float, str)):
            self.err(path, "bad_type", f"ожидался узел — {_node_words(expected)}, получено: {_describe(raw)}")
            return None
        try:
            value = parse_number(raw)
        except ScalarError as exc:
            if expected is NUM:
                self.err(path, "bad_number", str(exc))
            else:
                self.err(path, "bad_type", f"ожидался узел — {_node_words(expected)}, получено: {_describe(raw)}")
            return None
        if expected is not NUM:
            self._mismatch(path, expected, NUM, quote(raw))
            return None
        try:
            iv_const(value)  # защита 2^50 раньше записи в канонический вид
            return _Res(emit_number(value), NUM)
        except ScalarError as exc:
            self.err(path, "bad_number", str(exc))
        except BoundsError as exc:
            self.err(path, exc.code, exc.message)
        return None

    def _mismatch(self, path: str, expected: Kind, got: Kind, shown: str) -> None:
        self.err(path, "kind_mismatch", f"ожидалось {expected.value}, получено {got.value} {shown}; {_HINTS[expected, got]}")

    def _operation(self, raw: Mapping[str, Any], path: str, expected: Kind, depth: int) -> _Res | None:
        op_raw = next((value for key, value in raw.items() if _key(key) == "op"), None)
        if op_raw is None:
            tail = "; переменных (var) в языке нет" if any(_key(key) == "var" for key in raw) else ""
            self.err(path, "no_op", f'у узла нет поля "op"{tail}; узел — число или объект {{"op": …}}')
            return None
        name = _key(op_raw) if isinstance(op_raw, str) and len(op_raw) <= _OP_NAME_MAX else ""
        found = lookup_ops(name, expected) if name else None
        if found is None:
            self._unknown_op(path, op_raw, expected)
            return None
        spec, alias = found
        if spec.kind is not expected:
            self._mismatch(path, expected, spec.kind, f"«{spec.name}»")
        start = len(self.problems)
        canon = self._build(spec, alias, raw, path, depth)
        if canon is None or len(self.problems) > start or spec.kind is not expected:
            return None
        if spec.kind in (NUM, BOOL):
            try:
                tree_bounds(canon, self.env)
            except BoundsError as exc:
                self.err(_at(path, exc.path) if exc.path else path, exc.code, exc.message)
                return None
        return _Res(canon, spec.kind)

    def _unknown_op(self, path: str, op_raw: Any, expected: Kind) -> None:
        if not isinstance(op_raw, str):
            self.err(path, "bad_type", f"поле \"op\" — строка с именем операции, получено: {_describe(op_raw)}")
            return
        shown = (["число"] if expected is NUM else []) + list(dict.fromkeys(op_names(expected)))
        name = _key(op_raw)
        everything = list(dict.fromkeys(spec.name for spec in OPS))
        guess = _SUGGEST.get(name) or next(iter(difflib.get_close_matches(name, everything, n=1, cutoff=0.6)), None)
        tail = f"; возможно, имелось в виду «{guess}»" if guess else ""
        self.err(path, "unknown_op", f"неизвестная операция {quote(op_raw)}; на этом месте нужно {expected.value}, доступны: {', '.join(shown)}{tail}")

    # -- поля

    def _normalize(self, spec: OpSpec, alias: OpAlias | None, raw: Mapping[str, Any], path: str) -> tuple[dict[str, Any], dict[str, Any]]:
        """Сырые поля → (`{каноническое имя: сырое значение}`, `{каноническое имя: как написала модель}`).

        Синонимы приводятся, лишние и повторные поля — ошибки. Пути ошибок строятся по именам модели
        (`args[1]` у `AND`, `left` у `+`), а не по каноническим: так она находит своё место в вызове.
        """
        names: dict[str, str] = {}
        for field_spec in spec.fields:
            names[field_spec.name] = field_spec.name
            names.update({other: field_spec.name for other in field_spec.aliases})
        if alias is not None:
            names.update(alias.renames)
        out: dict[str, Any] = {}
        written: dict[str, Any] = {}
        unknown: list[str] = []
        sides: dict[str, Any] = {}
        nested: dict[str, tuple[str, str, Any]] = {}
        for key, value in raw.items():
            name = _key(key)
            if name == "op":
                continue
            if alias is not None and alias.only_fields is not None and name not in alias.only_fields:
                unknown.append(_name(key))
                continue
            if spec.binary_aliases and name in ("left", "right"):
                sides[name] = value
                continue
            if alias is not None and name in alias.nested:
                target, inner = alias.nested[name]
                nested[target] = (name, inner, value)
                continue
            canonical = names.get(name)
            if canonical is None:
                unknown.append(_name(key))
            elif canonical in out:
                self.err(path, "duplicate_field", f"поле «{canonical}» задано дважды (в том числе под другим именем)")
            else:
                out[canonical] = value
                written[canonical] = _name(key)
        if sides:
            if "args" in out:
                self.err(path, "conflict", "заданы и args, и left/right: оставьте одно — args: [левый, правый]")
            elif set(sides) != {"left", "right"}:
                self.err(path, "missing_field", "у left/right нужны оба поля; канонически — args: [левый, правый]")
            else:
                out["args"] = [sides["left"], sides["right"]]
                written["args"] = ("left", "right")
        for target, (draft_name, inner, value) in nested.items():
            base = out.get(target)
            if base is None:
                out[target] = {inner: value}
                written[target] = target
            elif isinstance(base, Mapping) and inner not in {_key(k) for k in base}:
                out[target] = {**base, inner: value}
            else:
                self.err(path, "conflict", f"поле «{draft_name}» конфликтует с «{target}.{inner}»: задайте отбор один раз")
        if alias is not None:
            for name, value in alias.presets.items():
                out.setdefault(name, value)
        if unknown:
            allowed = [f.name for f in spec.fields]
            hint = ""
            if "tasks" in allowed and {_key(k) for k in unknown} & {"kind", "course", "ids", "task_type"}:
                hint = '; отбор задач — объектом: "tasks": {"kind": …} (ids, course, kind)'
            if alias is not None and alias.only_fields is not None:
                allowed = list(alias.only_fields)
            self.err(path, "unknown_field", f"лишние поля у «{spec.name}»: {', '.join(unknown)}; допустимы: {', '.join(allowed)}{hint}")
        return out, written

    def _build(self, spec: OpSpec, alias: OpAlias | None, raw: Mapping[str, Any], path: str, depth: int) -> dict[str, Any]:
        fields, written = self._normalize(spec, alias, raw, path)
        canon: dict[str, Any] = {"op": spec.name}
        failed: set[str] = set()  # поля, значение которых не разобрано (ошибка уже записана)
        for field_spec in spec.fields:
            value = fields.get(field_spec.name)
            label = written.get(field_spec.name, field_spec.name)
            sides = label if isinstance(label, tuple) else None  # left / right вместо args: пути `left`, `right`
            where = _at(path, field_spec.name if sides else label)
            if value is None:
                if field_spec.required:
                    self.err(path, "missing_field", f"у «{spec.name}» нет обязательного поля «{field_spec.name}»")
                    failed.add(field_spec.name)
                continue
            parsed = self._field(spec, field_spec, value, where, depth, [_at(path, side) for side in sides] if sides else None)
            if parsed is _ERR:
                failed.add(field_spec.name)
            elif not (field_spec.type == F_TASKS and parsed == {}):
                canon[field_spec.name] = parsed
        self._post(spec, canon, path, failed)
        return canon

    def _field(self, spec: OpSpec, field_spec: FieldSpec, raw: Any, path: str, depth: int, item_paths: list[str] | None = None) -> Any:
        kind = field_spec.type
        if kind == F_TASKS:
            return self._tasks(raw, path)
        if kind == F_WEEKDAYS:
            return self._weekdays(raw, path)
        if kind == F_DATES:
            return self._dates(raw, path)
        if kind == F_DATE:
            return self._scalar(parse_date, raw, path, "bad_date", lambda day: day.isoformat())
        if kind in (F_TIME_FROM, F_TIME_TO):
            return self._scalar(lambda value: parse_time(value, end=kind == F_TIME_TO), raw, path, "bad_time", format_time)
        if kind in (F_HOURS_DAY, F_HOURS_WEEK):
            return self._hours(raw, path, RULE_HOURS_DAY_MAX if kind == F_HOURS_DAY else RULE_HOURS_WEEK_MAX)
        if kind == F_LIMIT:
            return self._limit(raw, path)
        if kind == F_TASK_ID:
            return self._task_id(raw, path)
        if kind == F_STAMP:
            return self._scalar(self._stamp, raw, path, "bad_date", lambda pair: format_stamp(*pair))
        if kind == F_NUM:
            return self._child(raw, path, NUM, depth)
        if kind == F_BOOL:
            return self._child(raw, path, BOOL, depth)
        if kind == F_BRANCH:
            return self._child(raw, path, spec.kind, depth)
        if kind in (F_NUMS, F_BOOLS, F_RULES):
            expected = {F_NUMS: NUM, F_BOOLS: BOOL, F_RULES: RULE}[kind]
            return self._children(raw, path, field_spec, expected, depth, item_paths)
        if kind == F_CONST:
            return self._constant(raw, path, depth)
        if kind in (F_LEVELS, F_XY):
            return self._pairs(raw, path, field_spec, depth)
        raise AssertionError(kind)  # pragma: no cover - реестр и проверка согласованы тестом

    def _child(self, raw: Any, path: str, expected: Kind, depth: int) -> Any:
        res = self.node(raw, path, expected, depth + 1)
        return _ERR if res is None else res.canon

    def _children(self, raw: Any, path: str, field_spec: FieldSpec, expected: Kind, depth: int, item_paths: list[str] | None) -> Any:
        items = self._list(raw, path, field_spec.name, min_items=field_spec.min_items, max_items=field_spec.max_items)
        if items is None:
            return _ERR
        out = [self.node(item, item_paths[index] if item_paths else f"{path}[{index}]", expected, depth + 1) for index, item in enumerate(items)]
        return _ERR if any(res is None for res in out) else [res.canon for res in out if res is not None]

    def _constant(self, raw: Any, path: str, depth: int) -> Any:
        """Узел-константа, не зависящая ни от расписания, ни от данных (порог, значение, точка, делитель)."""
        res = self.node(raw, path, NUM, depth + 1)
        if res is None:
            return _ERR
        if dependence(res.canon) != DEP_LITERAL:
            self.err(path, "not_constant", "здесь нужна константа: число или выражение над числами (без points, count, hours, total, total_points, scheduled, done)")
            return _ERR
        return res.canon

    def _pairs(self, raw: Any, path: str, field_spec: FieldSpec, depth: int) -> Any:
        """`step.levels` и `piecewise.points`: пары `[a, b]` констант; `a` попарно различны, канонический вид — по возрастанию `a`."""
        items = self._list(raw, path, field_spec.name, min_items=field_spec.min_items, max_items=field_spec.max_items)
        if items is None:
            return _ERR
        parsed: list[tuple[Fraction, Any, Any]] = []
        failed = False
        seen: dict[Fraction, int] = {}
        for index, item in enumerate(items):
            where = f"{path}[{index}]"
            if not isinstance(item, (list, tuple)) or len(item) != 2:
                what = "[порог, значение]" if field_spec.type == F_LEVELS else "[x, y]"
                self.err(where, "bad_type", f"ожидалась пара {what}, получено: {_describe(item)}")
                failed = True
                continue
            first = self._constant(item[0], f"{where}[0]", depth)
            second = self._constant(item[1], f"{where}[1]", depth)
            if first is _ERR or second is _ERR:
                failed = True
                continue
            value = self.env.value(first)
            if value in seen:
                self.err(f"{where}[0]", "duplicate_item", f"значение {format_fraction(value)} повторяется (уже есть в {path}[{seen[value]}]); " + (
                    "пороги различны" if field_spec.type == F_LEVELS else "x точек различны: скачок выражается через step, а не совпадающими x"))
                failed = True
                continue
            seen[value] = index
            parsed.append((value, first, second))
        if failed:
            return _ERR
        parsed.sort(key=lambda item: item[0])
        return [[first, second] for _, first, second in parsed]

    # -- скаляры

    def _scalar(self, parse: Any, raw: Any, path: str, code: str, fmt: Any) -> Any:
        try:
            return fmt(parse(raw))
        except ScalarError as exc:
            self.err(path, code, str(exc))
            return _ERR

    def _stamp(self, raw: Any) -> tuple[dt.date, int]:
        """Местное время `pin`; с поясом в контексте — ещё и существующее: в пропуске при переводе часов вперёд
        закрепить нельзя (решатель такого начала не найдёт никогда, `pin_unavailable`)."""
        day, minutes = parse_stamp(raw)
        if self.ctx.timezone is not None:
            zone = get_zone(self.ctx.timezone)
            wall = dt.datetime.combine(day, dt.time()) + dt.timedelta(minutes=minutes)
            if wall.replace(tzinfo=zone).astimezone(dt.UTC).astimezone(zone).replace(tzinfo=None) != wall:
                raise ScalarError(
                    f"{format_stamp(day, minutes)}: такого местного времени нет — в этот день часы переводят вперёд; "
                    "выберите время до или после перевода"
                )
        return day, minutes

    def _hours(self, raw: Any, path: str, high: int) -> Any:
        try:
            value = parse_number(raw)
        except ScalarError as exc:
            self.err(path, "bad_number", str(exc))
            return _ERR
        if not (0 <= value <= high):  # именно такая форма: для NaN прямое сравнение «вне диапазона» ложно
            self.err(path, "number_range", f"часов должно быть от 0 до {high}, получено {format_fraction(value)}")
            return _ERR
        return emit_number(value)

    def _limit(self, raw: Any, path: str) -> Any:
        try:
            value = parse_int(raw)
        except ScalarError as exc:
            self.err(path, "bad_number", str(exc))
            return _ERR
        if not (0 <= value <= RULE_LIMIT_MAX):
            self.err(path, "number_range", f"лимит должен быть целым от 0 до {RULE_LIMIT_MAX}, получено {value}")
            return _ERR
        return value

    def _task_id(self, raw: Any, path: str) -> Any:
        try:
            number = parse_task_id(raw)
        except ScalarError as exc:
            self.err(path, "bad_value", str(exc))
            return _ERR
        if self.known is not None and number not in self.known:
            self.err(path, "unknown_task", f"задачи {format_task_id(number)} нет; {self._listing()}")
            return _ERR
        return format_task_id(number)

    def _weekdays(self, raw: Any, path: str) -> Any:
        """Дни недели: список; элемент — число 1…7, название (`сб`), промежуток (`пн-пт`) или группа (`будни`)."""
        items = self._list(raw, path, "weekdays", min_items=1, max_items=None)
        if items is None:
            return _ERR
        days: set[int] = set()
        failed = False
        for index, item in enumerate(items):
            try:
                if isinstance(item, (list, tuple, Mapping)):
                    raise ScalarError(f"ожидался день недели 1 (пн) … 7 (вс), получено: {_describe(item)}")
                days.update(parse_weekday(item))
            except ScalarError as exc:
                numeric = isinstance(item, int) and not isinstance(item, bool) or isinstance(item, float) and math.isfinite(item) and item == int(item)
                self.err(f"{path}[{index}]", "number_range" if numeric else "bad_value", str(exc))
                failed = True
        return _ERR if failed else sorted(days)

    def _dates(self, raw: Any, path: str) -> Any:
        items = self._list(raw, path, "dates", min_items=1, max_items=None)
        if items is None:
            return _ERR
        found: set[str] = set()
        failed = False
        for index, item in enumerate(items):
            try:
                found.add(parse_date(item).isoformat())
            except ScalarError as exc:
                self.err(f"{path}[{index}]", "bad_date", str(exc))
                failed = True
        return _ERR if failed else sorted(found)

    def _tasks(self, raw: Any, path: str) -> Any:
        """Отбор `tasks`: `{ids, course, kind}` → канонический объект (пустой отбор — `{}`, поле отбрасывается)."""
        if not isinstance(raw, Mapping):
            self.err(path, "bad_type", f"отбор задач — объект с полями ids, course, kind, получено: {_describe(raw)}")
            return _ERR
        found: dict[str, Any] = {}
        unknown: list[str] = []
        for key, value in raw.items():
            name = _key(key)
            if name not in ("ids", "course", "kind"):
                unknown.append(str(key))
            elif name in found:
                self.err(path, "duplicate_field", f"поле отбора «{name}» задано дважды")
            elif value is not None:
                found[name] = value
        if unknown:
            self.err(path, "unknown_field", f"неизвестные поля отбора: {', '.join(quote(name) for name in unknown)}; допустимы: ids, course, kind")
        out: dict[str, Any] = {}
        failed = bool(unknown)
        if "ids" in found:
            ids = self._task_ids(found["ids"], f"{path}.ids")
            if ids is _ERR:
                failed = True
            else:
                out["ids"] = ids
        for name, cleaner in (("course", clean_course), ("kind", clean_kind)):
            if name in found:
                try:
                    out[name] = cleaner(found[name])
                except ScalarError as exc:
                    self.err(f"{path}.{name}", "bad_value", str(exc))
                    failed = True
        return _ERR if failed else out

    def _task_ids(self, raw: Any, path: str) -> Any:
        items = self._list(raw, path, "ids", min_items=1, max_items=None)
        if items is None:
            return _ERR
        numbers: set[int] = set()
        failed = False
        for index, item in enumerate(items):
            value = self._task_id(item, f"{path}[{index}]")
            if value is _ERR:
                failed = True
            else:
                numbers.add(int(value[1:]))
        return _ERR if failed else [format_task_id(n) for n in sorted(numbers)]

    # -- согласованность полей

    def _post(self, spec: OpSpec, canon: dict[str, Any], path: str, failed: set[str]) -> None:
        """Проверки, которым нужны несколько полей сразу; поля, не разобранные выше, они не затрагивают."""
        low, high = canon.get("date_from"), canon.get("date_to")
        if low is not None and high is not None and low > high:
            self.err(path, "date_order", f"date_from ({low}) позже date_to ({high})")
        if spec.name in ("no_work", "only_work"):
            self._time_window(spec, canon, path, failed)
        elif spec.name == "order":
            if "first" in canon and canon["first"] == canon.get("then"):
                self.err(path, "order_self", f"order: задача {canon['first']} не может идти после самой себя")
        elif spec.name == "pin":
            fact = None if "task" not in canon or self.known is None else self.known.get(int(canon["task"][1:]))
            if fact is not None and fact.splittable:
                self.err(
                    _at(path, "task"), "pin_splittable",
                    f"задача {canon['task']} делимая, а закрепить можно только неделимую: сначала сделайте её неделимой (update_task, splittable=false)",
                )  # fmt: skip
        elif spec.name == "div":
            args = canon.get("args", ())
            if len(args) == 2 and dependence(args[1]) != DEP_LITERAL:
                self.err(_at(path, "args[1]"), "not_constant", "делить можно только на константу: число или выражение над числами (без points, count, hours, total, total_points, scheduled, done); максимум баллов подставьте числом")

    def _time_window(self, spec: OpSpec, canon: dict[str, Any], path: str, failed: set[str]) -> None:
        """Время суток `[time_from, time_to)`: недостающий конец — 00:00 / 24:00, сутки целиком — без полей, пусто — ошибка."""
        time_error = False
        if {"time_from", "time_to"} & canon.keys() and not failed & {"time_from", "time_to"}:
            start = parse_time(canon.get("time_from", "00:00"))
            end = parse_time(canon.get("time_to", "24:00"), end=True)
            canon.pop("time_from", None)
            canon.pop("time_to", None)
            if start >= end:
                time_error = True
                self.err(
                    path, "time_order",
                    f"time_from ({format_time(start)}) должно быть строго меньше time_to ({format_time(end)}): интервал [с, до); "
                    "ночной интервал запишите двумя правилами (22:00–24:00 и 00:00–07:00)",
                )  # fmt: skip
            elif (start, end) != (0, 24 * 60):
                canon["time_from"], canon["time_to"] = format_time(start), format_time(end)
        filters = ("weekdays", "dates", "date_from", "date_to", "time_from", "time_to")
        if not time_error and not any(name in canon for name in filters) and not failed.intersection(filters):
            self.err(
                path, "needs_filter",
                f"у «{spec.name}» нужно хотя бы одно из полей: weekdays, dates, date_from, date_to, time_from/time_to "
                "(без них правило относилось бы ко всем дням и часам)",
            )  # fmt: skip


# порядок: граф и циклы


def find_order_cycle(edges: Iterable[tuple[int, int]], start: tuple[int, int]) -> list[int] | None:
    """Цепочка `a → b → … → a`, замыкающая ребро `start = (a, b)` в графе `edges`; `None`, если ребро цикла не создаёт."""
    graph: dict[int, list[int]] = {}
    for first, then in (*edges, start):
        graph.setdefault(first, []).append(then)
    first, then = start
    parents: dict[int, int | None] = {then: None}
    queue = deque([then])
    while queue:
        current = queue.popleft()
        if current == first:
            chain = [first]
            while chain[-1] != then:
                chain.append(parents[chain[-1]])  # type: ignore[arg-type]
            chain.reverse()
            return [first, *chain]
        for following in graph.get(current, ()):
            if following not in parents:
                parents[following] = current
                queue.append(following)
    return None


def _static_orders(spec: Mapping[str, Any], path: str = "") -> Iterator[tuple[str, Mapping[str, Any]]]:
    if spec.get("op") == "all_of":
        for index, item in enumerate(spec["rules"]):
            yield from _static_orders(item, f"{_at(path, 'rules')}[{index}]")
    elif spec.get("op") == "order":
        yield path, spec


def order_graph(ctx: LangContext) -> list[tuple[int, int]]:
    """Рёбра графа порядка: `depends_on` задач и жёсткие `order` других правил; рёбра выполненных задач отбрасываются."""
    done = {fact.num for fact in ctx.tasks or () if fact.done}
    edges = [(dep, fact.num) for fact in ctx.tasks or () for dep in fact.depends_on if fact.num not in done and dep not in done]
    edges.extend((a, b) for a, b in ctx.order_edges if a not in done and b not in done)
    return edges


def _cycle_problems(canon: Mapping[str, Any], ctx: LangContext) -> list[LangProblem]:
    new = [(path, int(node["first"][1:]), int(node["then"][1:])) for path, node in _static_orders(canon)]
    done = {fact.num for fact in ctx.tasks or () if fact.done}
    base = order_graph(ctx)
    problems: list[LangProblem] = []
    reported: set[frozenset[int]] = set()
    for index, (path, first, then) in enumerate(new):
        if first == then:
            continue  # об этом уже сказал `order_self`
        # Рёбра выполненных задач в граф не входят (зависимость от выполненной удовлетворена), поэтому цикл через них не найти.
        others = [*base, *((a, b) for i, (_, a, b) in enumerate(new) if i != index and a != b and a not in done and b not in done)]
        chain = find_order_cycle(others, (first, then))
        if chain is None or frozenset(chain) in reported:
            continue
        reported.add(frozenset(chain))
        text = " → ".join(format_task_id(n) for n in chain)
        problems.append(
            LangProblem(
                path, "order_cycle",
                f"порядок {format_task_id(first)} → {format_task_id(then)} замыкает цикл: {text}; зависимости задач (depends_on) и "
                "жёсткие правила order не должны образовывать цикл",
            )
        )  # fmt: skip
    return problems


# публичные функции


def _timed_paths(spec: Any) -> list[str]:
    return [path for path, node in walk(spec) if node.get("op") in ("no_work", "only_work") and ("time_from" in node or "time_to" in node)]


def _soft_problems(spec: Any) -> list[LangProblem]:
    return [
        LangProblem(
            path, "soft_time_of_day",
            "мягкое правило со временем суток (time_from/time_to) не поддерживается: сделайте правило жёстким (hard=true) "
            "или уберите время суток и оставьте дни",
        )
        for path in _timed_paths(spec)
    ]  # fmt: skip


def check_rule(node: Any, ctx: LangContext | None = None, *, hard: bool = True) -> dict[str, Any]:
    """Проверить правило целиком; вернуть каноническое дерево или бросить `LangError`.

    `hard=False` (мягкое правило) дополнительно запрещает время суток (`check_soft`); `hard=True` проверяет
    цикл жёстких `order` с `depends_on` задач и с другими правилами (`ctx.order_edges`).
    """
    walker = _Walker(ctx, None)
    res = walker.run(node, RULE)
    problems = list(walker.problems)
    if res is not None and not problems:
        problems += _cycle_problems(res.canon, walker.ctx) if hard else _soft_problems(res.canon)
    if problems:
        raise LangError(problems)
    assert res is not None
    return res.canon


def check_formula(node: Any, ctx: LangContext | None = None, *, scope: Scope | None = None) -> Any:
    """Проверить формулу (число-узел) целиком; вернуть каноническое дерево (число или объект) либо бросить `LangError`.

    `scope` — предмет формулы (`Scope.of("Физика")`; `Scope.of(None)` — задачи без предмета): границы считаются по
    задачам этого предмета.
    """
    walker = _Walker(ctx, scope)
    res = walker.run(node, NUM)
    if walker.problems or res is None:
        raise LangError(walker.problems or [LangProblem("", "bad_type", "формула не разобрана")])
    return res.canon


def check_soft(rule: Any) -> None:
    """Мягкое правило не может содержать время суток: `LangError` с путём до каждого такого узла.

    Принимает каноническое дерево (`dict`) мягкого правила либо объект правила (`planner.model.Rule`): у жёсткого
    правила проверять нечего.
    """
    if getattr(rule, "hard", False) is True:
        return
    problems = _soft_problems(getattr(rule, "spec", rule))
    if problems:
        raise LangError(problems)


def check_order_cycle(spec: Mapping[str, Any], ctx: LangContext) -> None:
    """Цикл графа порядка для уже проверенного правила (при `update_rule`: включение, ужесточение), без разбора дерева."""
    problems = _cycle_problems(spec, ctx)
    if problems:
        raise LangError(problems)


def selector_warnings(spec: Any, ctx: LangContext | None, *, scope: Scope | None = None) -> list[str]:
    """Предупреждения о пустом отборе (опечатка в предмете или виде молча превратила бы правило в холостое).

    Пустой отбор — не ошибка (задача может появиться позже): результат `add_rule` / `set_grading` просто несёт
    такой текст, например «tasks: отбор {kind: «лаба»} сейчас не совпадает ни с одной задачей; существующие
    виды: lab, test». `spec` — каноническое дерево, `scope` — предмет формулы.
    """
    if ctx is None or ctx.tasks is None:
        return []
    facts = ctx.tasks
    out = []
    for path, node in walk(spec):
        selector = node.get("tasks")
        if not isinstance(selector, Mapping) or not selector or select_tasks(facts, selector, scope):
            continue
        shown = ", ".join(f"{key}: {quote(value) if isinstance(value, str) else value}" for key, value in selector.items())
        parts = []
        if "kind" in selector:
            kinds = sorted({fact.kind for fact in facts if fact.kind}, key=str.casefold)
            parts.append("существующие виды: " + (", ".join(kinds[:10]) if kinds else "нет"))
        if "course" in selector:
            courses = sorted({fact.course for fact in facts if fact.course}, key=str.casefold)
            parts.append("существующие предметы: " + (", ".join(courses[:10]) if courses else "нет"))
        if scope is not None:
            parts.append("в формуле предмета отбор уже сужен этим предметом")
        tail = f"; {'; '.join(parts)}" if parts else ""
        out.append(f"{_at(path, 'tasks')}: отбор {{{shown}}} сейчас не совпадает ни с одной задачей{tail}")
    return out


__all__ = [
    "LangContext",
    "LangError",
    "LangProblem",
    "check_formula",
    "check_order_cycle",
    "check_rule",
    "check_soft",
    "find_order_cycle",
    "has_time_of_day",
    "order_graph",
    "selector_warnings",
]
