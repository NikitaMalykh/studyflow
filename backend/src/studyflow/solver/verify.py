from __future__ import annotations

import bisect
import datetime as dt
import logging
import traceback
from collections import defaultdict
from collections.abc import Callable, Iterable, Mapping, Sequence
from dataclasses import dataclass
from types import MappingProxyType
from typing import Any, Final
from zoneinfo import ZoneInfo

from studyflow.planner.calendar import horizon_days, split_by_cost, wall_moment
from studyflow.planner.limits import EVENT_PRIORITY_MAX
from studyflow.planner.lang import (
    EvalError,
    EvalState,
    day_ok,
    expected_points,
    has_points,
    iter_static_rules,
    measure_rule,
    parse_stamp,
    select_tasks,
    time_window,
    walk,
)
from studyflow.planner.model import Event, ScheduleItem, Task
from studyflow.planner.values import get_zone, parse_id
from .problem import (
    Problem,
    Solution,
    Unscheduled,
    effective_session_bounds,
    enabled_grading,
    format_points,
    remaining_slots,
)

__all__ = ["CODES", "Piece", "WorkWindow", "candidate_pieces", "longest_piece", "verify", "work_windows"]

log = logging.getLogger(__name__)

LIMIT_DEFAULT: Final = 50  # сколько строк нарушений возвращает `verify` по умолчанию

CODES: Final = MappingProxyType({
    "V00": "внутренняя ошибка проверки",
    "V01": "горизонт не согласован с календарём и «сейчас»",
    "V02": "границы сессии не на сетке",
    "V03": "сессия начинается раньше «сейчас»",
    "V04": "сессия не лежит целиком в одном окне часов занятий",
    "V05": "сессия пересекает занятое время",
    "V06": "сессия кончается позже горизонта",
    "V07": "сессии пересекаются",
    "V08": "сессия задачи, которой не должно быть в расписании",
    "V09": "сумма сессий не равна остатку",
    "V10": "задача одновременно в расписании и вне него, либо нигде",
    "V11": "размер сессии вне границ",
    "V12": "неделимая задача разбита на сессии",
    "V13": "две сессии задачи в одном куске окна",
    "V14": "срок или «не раньше» нарушены",
    "V15": "опоздания указаны неверно",
    "V16": "зависимость нарушена",
    "V17": "жёсткое правило нарушено",
    "V18": "нарушения мягких правил указаны неверно",
    "V19": "баллы указаны неверно",
    "V20": "запись «вне расписания» неверна",
})

Span = tuple[dt.datetime, dt.datetime]

_MINUTE: Final = dt.timedelta(minutes=1)
_ZERO: Final = dt.timedelta(0)


# публичные типы


@dataclass(frozen=True, slots=True)
class WorkWindow:
    """Окно часов занятий: непрерывный промежуток `[start, end)` внутри одних местных суток `day`, границы на сетке."""

    idx: int
    day: dt.date
    start: dt.datetime
    end: dt.datetime

    @property
    def minutes(self) -> int:
        return int((self.end - self.start) // _MINUTE)


@dataclass(frozen=True, slots=True)
class Piece:
    """Кусок окна, доступный задаче; границы на сетке."""

    day: dt.date
    start: dt.datetime
    end: dt.datetime


# календарь: независимо от `Grid`


@dataclass(frozen=True, slots=True)
class _Clock:
    """Сетка и местные моменты в абсолютном времени: `origin + k · шаг`, `origin` — местная полночь дня «сейчас»."""

    zone: ZoneInfo
    origin: dt.datetime
    step_min: int
    today: dt.date

    @property
    def step(self) -> dt.timedelta:
        return dt.timedelta(minutes=self.step_min)

    def ceil(self, moment: dt.datetime) -> dt.datetime:
        """Ближайшая граница сетки не раньше момента."""
        return self.origin + self.step * (-((self.origin - moment) // self.step))

    def floor(self, moment: dt.datetime) -> dt.datetime:
        """Ближайшая граница сетки не позже момента."""
        return self.origin + self.step * ((moment - self.origin) // self.step)

    def aligned(self, moment: dt.datetime) -> bool:
        return (moment - self.origin) % self.step == _ZERO

    def wall(self, day: dt.date, minutes: int, *, later: bool = False) -> dt.datetime:
        return wall_moment(self.zone, day, minutes, later=later)

    # подписи: местное время; повторяющийся при переводе назад час различается смещением
    def time_text(self, moment: dt.datetime) -> str:
        local = moment.astimezone(self.zone)
        text = local.strftime("%H:%M")
        if local.second or local.microsecond:
            text += local.strftime(":%S")
        naive = local.replace(tzinfo=None)
        if naive.replace(tzinfo=self.zone, fold=0).utcoffset() != naive.replace(tzinfo=self.zone, fold=1).utcoffset():
            text += local.strftime(" (%z)")
        return text

    def text(self, moment: dt.datetime) -> str:
        return f"{moment.astimezone(self.zone).date().isoformat()} {self.time_text(moment)}"

    def span_text(self, start: dt.datetime, end: dt.datetime) -> str:
        if start.astimezone(self.zone).date() == end.astimezone(self.zone).date():
            return f"{self.text(start)}–{self.time_text(end)}"
        return f"{self.text(start)}–{self.text(end)}"


def _hhmm(text: str) -> int:
    """`«ЧЧ:ММ»` (в том числе «24:00») → минуты от полуночи; формат уже проверен `Event` и `normalize_work_hours`."""
    return int(text[:2]) * 60 + int(text[3:5])


def _template(work_hours: Any) -> dict[int, list[tuple[int, int]]]:
    """Недельный шаблон: `{день ISO: [(с, до), …]}` в минутах суток; пересекающиеся и соприкасающиеся слиты."""
    result: dict[int, list[tuple[int, int]]] = {}
    for day, spans in work_hours.items():
        merged: list[tuple[int, int]] = []
        for start, end in sorted((_hhmm(a), _hhmm(b)) for a, b in spans):
            if merged and start <= merged[-1][1]:
                merged[-1] = (merged[-1][0], max(merged[-1][1], end))
            else:
                merged.append((start, end))
        result[int(day)] = merged
    return result


def _merge(spans: Iterable[Span]) -> list[Span]:
    """Слить пересекающиеся и соприкасающиеся промежутки; пустые отбросить."""
    merged: list[Span] = []
    for lo, hi in sorted(span for span in spans if span[1] > span[0]):
        if merged and lo <= merged[-1][1]:
            merged[-1] = (merged[-1][0], max(merged[-1][1], hi))
        else:
            merged.append((lo, hi))
    return merged


def _subtract(pieces: Iterable[Span], blocked: Iterable[Span]) -> list[Span]:
    """Куски минус запретные промежутки."""
    cuts = sorted(span for span in blocked if span[1] > span[0])
    result: list[Span] = []
    for lo, hi in pieces:
        cursor = lo
        for cut_lo, cut_hi in cuts:
            if cut_hi <= cursor:
                continue
            if cut_lo >= hi:
                break
            if cut_lo > cursor:
                result.append((cursor, cut_lo))
            cursor = max(cursor, cut_hi)
            if cursor >= hi:
                break
        if cursor < hi:
            result.append((cursor, hi))
    return result


def _clip(pieces: Iterable[Span], lo: dt.datetime, hi: dt.datetime) -> list[Span]:
    """Куски, обрезанные промежутком `[lo, hi)`."""
    return [(max(a, lo), min(b, hi)) for a, b in pieces if min(b, hi) > max(a, lo)]


def _applies(event: Event, day: dt.date) -> bool:
    """Действует ли занятое время в местные сутки `day`: разовое — в свою дату, еженедельное — по дням и `valid_*`."""
    if event.date is not None:
        return event.date == day
    if day in event.skip_dates:  # пользователь пропускает событие в этот день
        return False
    if event.valid_from is not None and day < event.valid_from:
        return False
    if event.valid_to is not None and day > event.valid_to:
        return False
    return event.weekdays is not None and day.isoweekday() in event.weekdays


@dataclass(frozen=True, slots=True)
class _Static:
    """Жёсткое правило верхнего уровня, режущее куски: `no_work`, `only_work`, `pin`."""

    rule: int
    op: str
    node: Any
    selected: frozenset[int]  # номера задач, на которые оно действует
    pin_at: dt.datetime | None = None  # pin: момент закрепления (первое вхождение); None — местного времени нет


class _Frame:
    """Календарь условия: часы, сетка, окна, занятое время, срезы правил. Строится из `Problem`, без `Grid`."""

    def __init__(self, problem: Problem) -> None:
        zone = get_zone(problem.timezone)
        today = problem.now.astimezone(zone).date()
        self.problem = problem
        self.clock = _Clock(zone, wall_moment(zone, today, 0), problem.grid_minutes, today)
        self.now_ceil = self.clock.ceil(problem.now)
        self.full_days = horizon_days(problem.tasks, problem.now, zone, problem.horizon_days_min, problem.horizon_days_max)
        self.days = self.full_days
        self.end = self.end_of(self.days)
        self.hours: list[WorkWindow] = []  # часы занятий, до вычитания событий и «сейчас»
        self.windows: list[WorkWindow] = []  # часы минус занятое время, до обрезки по «сейчас»
        self.busy: list[tuple[dt.datetime, dt.datetime, int]] = []  # занятое время `(с, до, номер события)` по возрастанию
        self._statics: list[_Static] | None = None
        self._slices: list[tuple[str, Any, tuple[int, int], frozenset[int]]] | None = None
        self._hours_starts: list[dt.datetime] = []
        self._window_starts: list[dt.datetime] = []

    def end_of(self, days: int) -> dt.datetime:
        """Конец горизонта из `days` суток: местная полночь после них, вниз на сетку."""
        return self.clock.floor(self.clock.wall(self.clock.today + dt.timedelta(days=days), 0))

    def build(self, days: int) -> None:
        """Построить окна на `days` суток."""
        clock, problem = self.clock, self.problem
        self.days = days
        self.end = self.end_of(days)
        template = _template(problem.work_hours)
        hours: list[tuple[dt.date, dt.datetime, dt.datetime]] = []
        windows: list[tuple[dt.date, dt.datetime, dt.datetime]] = []
        busy: list[tuple[dt.datetime, dt.datetime, int]] = []
        for offset in range(days):
            day = clock.today + dt.timedelta(days=offset)
            pieces = _merge(
                (clock.ceil(clock.wall(day, start, later=True)), clock.floor(clock.wall(day, end, later=False)))
                for start, end in template.get(day.isoweekday(), ())
            )
            if not pieces:
                continue
            hours.extend((day, lo, hi) for lo, hi in pieces)
            blocked: list[Span] = []
            soft: list[tuple[dt.datetime, dt.datetime, int]] = []  # пропускаемые события: окна режутся по их границам
            for event in problem.events:
                if not _applies(event, day) or event.priority <= 0:  # приоритет 0 — время свободно
                    continue
                lo = clock.floor(clock.wall(day, _hhmm(event.time_from), later=False))
                hi = clock.ceil(clock.wall(day, _hhmm(event.time_to), later=True))
                if hi <= lo:
                    continue
                if event.priority >= EVENT_PRIORITY_MAX:
                    blocked.append((lo, hi))
                    busy.append((lo, hi, event.num))
                else:
                    soft.append((lo, hi, event.priority))
            for lo, hi in _merge(_subtract(pieces, blocked)):
                windows.extend((day, a, b) for a, b, _ in split_by_cost(lo, hi, soft))
        self.hours = [WorkWindow(i, day, lo, hi) for i, (day, lo, hi) in enumerate(hours)]
        self.windows = [WorkWindow(i, day, lo, hi) for i, (day, lo, hi) in enumerate(windows)]
        self.busy = sorted(busy)
        self._hours_starts = [w.start for w in self.hours]
        self._window_starts = [w.start for w in self.windows]

    # окна
    @staticmethod
    def _find(windows: list[WorkWindow], starts: list[dt.datetime], start: dt.datetime, end: dt.datetime) -> WorkWindow | None:
        index = bisect.bisect_right(starts, start) - 1
        if index >= 0 and windows[index].start <= start and end <= windows[index].end:
            return windows[index]
        return None

    def window_of(self, start: dt.datetime, end: dt.datetime) -> WorkWindow | None:
        """Окно (часы минус занятое время), целиком содержащее `[start, end)`, либо `None`."""
        return self._find(self.windows, self._window_starts, start, end)

    def hours_of(self, start: dt.datetime, end: dt.datetime) -> WorkWindow | None:
        """Окно часов занятий (без вычитания занятого времени), целиком содержащее `[start, end)`, либо `None`."""
        return self._find(self.hours, self._hours_starts, start, end)

    def busy_overlapping(self, start: dt.datetime, end: dt.datetime) -> list[int]:
        """Номера событий, чьё занятое время пересекает `[start, end)`."""
        return sorted({num for lo, hi, num in self.busy if lo < end and hi > start})

    def work_windows(self) -> list[WorkWindow]:
        """Окна, обрезанные по «сейчас», с номерами подряд (то, что вернул бы календарь)."""
        out: list[WorkWindow] = []
        for window in self.windows:
            lo = max(window.start, self.now_ceil)
            if window.end > lo:
                out.append(WorkWindow(len(out), window.day, lo, window.end))
        return out

    # срезы жёстких правил
    def statics(self) -> list[_Static]:
        """Жёсткие правила верхнего уровня, режущие куски (в порядке номеров правил)."""
        if self._statics is None:
            found: list[_Static] = []
            for rule in self.problem.rules:
                if not rule.hard:
                    continue
                for node in iter_static_rules(rule.spec):
                    op = node.get("op")
                    if op in ("no_work", "only_work"):
                        chosen = frozenset(task.num for task in select_tasks(self.problem.tasks, node.get("tasks")))
                        found.append(_Static(rule.num, op, node, chosen))
                    elif op == "pin":
                        day, minutes = parse_stamp(node["start"])
                        found.append(_Static(rule.num, op, node, frozenset({parse_id(node["task"], "T", "task")}), self._pin_moment(day, minutes)))
            self._statics = found
        return self._statics

    def _pin_moment(self, day: dt.date, minutes: int) -> dt.datetime | None:
        """Момент местного времени закрепления (первое вхождение); `None`, если такого местного времени нет (пропуск)."""
        moment = self.clock.wall(day, minutes)
        local = moment.astimezone(self.clock.zone)
        if local.date() != day or local.hour * 60 + local.minute != minutes:
            return None
        return moment

    def _cut(self, pieces: list[Span], static: _Static, day: dt.date) -> list[Span]:
        clock, node = self.clock, static.node
        if static.op == "pin":
            at = static.pin_at
            if at is None or not clock.aligned(at):
                return []
            return [(max(lo, at), hi) for lo, hi in pieces if lo <= at < hi]
        window = time_window(node)
        if static.op == "no_work":
            if not day_ok(node, day):
                return pieces
            if window is None:
                return []
            lo = clock.floor(clock.wall(day, window[0], later=False))
            hi = clock.ceil(clock.wall(day, window[1], later=True))
            return _subtract(pieces, [(lo, hi)])
        if not day_ok(node, day):  # only_work
            return []
        if window is None:
            return pieces
        lo = clock.ceil(clock.wall(day, window[0], later=True))
        hi = clock.floor(clock.wall(day, window[1], later=False))
        return _clip(pieces, lo, hi)

    def pieces(self, task: Task) -> list[Piece]:
        """Куски окон, доступные задаче; по возрастанию времени."""
        clock = self.clock
        lower = self.now_ceil if task.not_before is None else max(self.now_ceil, clock.ceil(task.not_before))
        upper = self.end
        if task.deadline is not None and not task.late_allowed:
            upper = min(upper, clock.floor(task.deadline))
        cutters = [static for static in self.statics() if task.num in static.selected]
        found: list[Piece] = []
        for window in self.windows:
            lo, hi = max(window.start, lower), min(window.end, upper)
            if hi <= lo:
                continue
            parts: list[Span] = [(lo, hi)]
            for static in cutters:
                parts = self._cut(parts, static, window.day)
                if not parts:
                    break
            if task.splittable:
                parts = self._split(parts, task.num, window.day)
            found.extend(Piece(window.day, a, b) for a, b in parts)
        return found

    def slices(self) -> list[tuple[str, Any, tuple[int, int], frozenset[int]]]:
        """Все срезы времени суток правил на любой глубине: `(op, узел, время, отобранные задачи)`."""
        if self._slices is None:
            self._slices = []
            for rule in self.problem.rules:
                for _, node in walk(rule.spec):
                    if node.get("op") in ("no_work", "only_work") and (window := time_window(node)) is not None:
                        chosen = frozenset(task.num for task in select_tasks(self.problem.tasks, node.get("tasks")))
                        self._slices.append((node["op"], node, window, chosen))
        return self._slices

    def _split(self, parts: list[Span], num: int, day: dt.date) -> list[Span]:
        """Куски делимой задачи, разрезанные по границам срезов времени суток."""
        clock = self.clock
        points: set[dt.datetime] = set()
        for op, node, window, selected in self.slices():
            if num not in selected or not day_ok(node, day):
                continue
            if op == "no_work":
                lo = clock.floor(clock.wall(day, window[0], later=False))
                hi = clock.ceil(clock.wall(day, window[1], later=True))
            else:
                lo = clock.ceil(clock.wall(day, window[0], later=True))
                hi = clock.floor(clock.wall(day, window[1], later=False))
            if hi > lo:
                points.update((lo, hi))
        out: list[Span] = []
        for lo, hi in parts:
            for point in sorted(p for p in points if lo < p < hi):
                out.append((lo, point))
                lo = point
            out.append((lo, hi))
        return out

    def longest(self, task: Task, pieces: Sequence[Piece] | None = None) -> int | None:
        """Длина самого длинного куска задачи в слотах; `None` — кусков нет."""
        items = self.pieces(task) if pieces is None else pieces
        return max(((piece.end - piece.start) // self.clock.step for piece in items), default=None)


# публичные помощники (для тестов решателя и объяснений)


def work_windows(problem: Problem, *, days: int | None = None) -> list[WorkWindow]:
    """Окна часов занятий условия, как их строит проверка.

    По возрастанию, `idx` подряд с нуля, `end > start`, границы на сетке, обрезаны по «сейчас», окна разных суток
    не склеены. `days` — число суток горизонта (по умолчанию `calendar.horizon_days`). Календарь решателя
    (`free_windows`) обязан давать те же промежутки: на этом построены тесты проверки.
    """
    frame = _Frame(problem)
    frame.build(frame.full_days if days is None else days)
    return frame.work_windows()


def candidate_pieces(problem: Problem, task: Task, *, days: int | None = None) -> list[Piece]:
    """Куски окон, доступные задаче (кандидаты), по возрастанию времени."""
    frame = _Frame(problem)
    frame.build(frame.full_days if days is None else days)
    return frame.pieces(task)


def longest_piece(problem: Problem, task: Task, *, days: int | None = None) -> int | None:
    """Длина самого длинного куска задачи в слотах (`None` — кусков нет): аргумент `effective_session_bounds`."""
    frame = _Frame(problem)
    frame.build(frame.full_days if days is None else days)
    return frame.longest(task)


# сбор нарушений


class _Collector:
    def __init__(self, limit: int | None) -> None:
        self.limit = limit
        self.lines: list[str] = []
        self.total = 0

    def add(self, code: str, text: str) -> None:
        self.total += 1
        if self.limit is None or len(self.lines) < self.limit:
            self.lines.append(f"[{code}] {text}")

    def result(self) -> list[str]:
        lines = list(self.lines)
        if self.limit is not None and self.total > self.limit:
            lines.append(f"… и ещё {self.total - self.limit} (показаны первые {self.limit})")
        return lines


def _frames(exc: BaseException) -> str:
    """Кадры стека без текста исключения: в нём могут быть данные пользователя."""
    return "\n".join(f"  {frame.filename.rsplit('/', 1)[-1]}:{frame.lineno} {frame.name}" for frame in traceback.extract_tb(exc.__traceback__))


# Для каждой причины исключения задачи задаём пару списков
# (обязательные поля, остальные допустимые). Поле, которого нет ни там, ни там, у причины должно быть пустым.
_NUMERIC: Final = ("need_min", "free_min", "longest_min", "demand_min")
_LISTS: Final = ("rules", "tasks")
_FIELDS: Final[Mapping[str, tuple[tuple[str, ...], tuple[str, ...]]]] = MappingProxyType({
    "deadline_passed": ((), ()),
    "dependency": (("tasks",), ()),
    "pin_unavailable": (("rules",), ()),
    "too_long_for_window": (("need_min", "longest_min"), ()),
    "rules_conflict": (("rules",), ()),
    "no_time_before_deadline": (("need_min", "free_min"), ()),
    "no_capacity": (("need_min", "free_min", "demand_min"), ("tasks",)),
    "chain_no_time": (("need_min", "free_min"), ("tasks",)),  # цепочка предшественников — решение: допускаем `tasks`
    # Для session_limits проверяем только ссылки.
})


class _Checker:
    def __init__(self, problem: Problem, solution: Solution, limit: int | None) -> None:
        self.problem = problem
        self.solution = solution
        self.out = _Collector(limit)
        self.tasks: dict[int, Task] = {task.num: task for task in problem.tasks}
        self.by_task: dict[int, list[ScheduleItem]] = defaultdict(list)
        for item in solution.items:
            self.by_task[item.task].append(item)
        self.frame: _Frame | None = None
        self._state: EvalState | None = None

    # запуск
    def run(self) -> list[str]:
        if self.solution.status != "ok":
            return []  # решение: у `failed` нет расписания, проверять нечего
        self._guard("календарь", self._stage_frame)
        if self.frame is None:
            return self.out.result()
        for name, stage in (
            ("сессии", self._stage_sessions),
            ("пересечения", self._stage_overlaps),
            ("состав", self._stage_composition),
            ("опоздания", self._stage_late),
            ("зависимости", self._stage_dependencies),
            ("правила", self._stage_rules),
            ("баллы", self._stage_points),
            ("вне расписания", self._stage_unscheduled),
        ):
            self._guard(name, stage)
        return self.out.result()

    def _guard(self, name: str, stage: Callable[[], None]) -> None:
        try:
            stage()
        except Exception as exc:  # noqa: BLE001 — любое неожиданное исключение становится строкой нарушения
            self.out.add("V00", f"внутренняя ошибка проверки на этапе «{name}»: {type(exc).__name__}")
            try:
                digest = self.problem.input_hash()
            except Exception:  # noqa: BLE001
                digest = "?"
            log.error("проверка расписания: необработанное исключение %s на этапе %s; input_hash=%s\n%s", type(exc).__name__, name, digest, _frames(exc))

    @property
    def clock(self) -> _Clock:
        assert self.frame is not None
        return self.frame.clock

    def _slots(self, task: Task) -> int:
        """Остаток работы в слотах; у выполненной задачи и у задачи без остатка — 0 (в расписании её быть не должно)."""
        return remaining_slots(task, self.problem.grid_minutes) if task.status == "active" else 0

    @property
    def state(self) -> EvalState:
        if self._state is None:
            self._state = EvalState.from_model(self.problem.tasks, self.solution.items, self.clock.zone)
        return self._state

    def add(self, code: str, text: str) -> None:
        self.out.add(code, text)

    # календарь и заголовок
    def _stage_frame(self) -> None:
        problem, solution = self.problem, self.solution
        frame = _Frame(problem)
        clock = frame.clock
        candidates = {frame.full_days, problem.horizon_days_min}
        by_end = {frame.end_of(days): days for days in sorted(candidates, reverse=True)}
        days = by_end.get(solution.horizon_end) if solution.horizon_end is not None else None
        if solution.horizon_start != clock.origin:
            self.add(
                "V01",
                f"горизонт начинается {clock.text(solution.horizon_start)}, а должен — в местную полночь дня «сейчас» {clock.text(clock.origin)}",
            )
        if days is None:
            allowed = ", ".join(f"{clock.text(end)} ({n} сут.)" for end, n in sorted(by_end.items()))
            self.add("V01", f"горизонт кончается {clock.text(solution.horizon_end)}; допустимо {allowed}")
            days = frame.full_days
        frame.build(days)
        self.frame = frame

    # сессии: сетка, «сейчас», окна, занятое время
    def _stage_sessions(self) -> None:
        frame, clock = self.frame, self.clock
        assert frame is not None
        for item in self.solution.items:
            label, when = f"T{item.task}", clock.span_text(item.start, item.end)
            if not (clock.aligned(item.start) and clock.aligned(item.end)):
                self.add("V02", f"{label}: сессия {when} не на сетке {clock.step_min} мин от местной полуночи {clock.text(clock.origin)}")
            if item.start < self.problem.now:
                self.add("V03", f"{label}: сессия {when} начинается раньше «сейчас» ({clock.text(self.problem.now)})")
            if item.end > frame.end:
                self.add("V06", f"{label}: сессия {when} кончается позже конца горизонта {clock.text(frame.end)}")
            if frame.window_of(item.start, item.end) is not None:
                continue
            if frame.hours_of(item.start, item.end) is None:
                crosses = item.start.astimezone(clock.zone).date() != (item.end - _MINUTE).astimezone(clock.zone).date()
                why = "пересекает местную полночь" if crosses else "вне часов занятий"
                self.add("V04", f"{label}: сессия {when} не лежит целиком в одном окне часов занятий ({why})")
                continue
            events = frame.busy_overlapping(item.start, item.end)
            if events:
                self.add("V05", f"{label}: сессия {when} пересекает занятое время {', '.join(f'E{n}' for n in events)}")
            else:  # страховка: при согласованных окнах недостижимо (внутри часов, не в окне — значит, мешает занятое время)
                self.add("V04", f"{label}: сессия {when} не лежит целиком в одном окне часов занятий")

    # пересечения
    def _stage_overlaps(self) -> None:
        clock = self.clock
        front: ScheduleItem | None = None
        for item in sorted(self.solution.items, key=lambda it: (it.start, it.end, it.task)):
            if front is not None and item.start < front.end:
                self.add(
                    "V07",
                    f"T{front.task} ({clock.span_text(front.start, front.end)}) и T{item.task} ({clock.span_text(item.start, item.end)}) пересекаются",
                )
            if front is None or item.end > front.end:
                front = item

    # состав, размеры, сроки
    def _stage_composition(self) -> None:
        frame, clock = self.frame, self.clock
        assert frame is not None
        problem = self.problem
        listed: dict[int, list[Unscheduled]] = defaultdict(list)
        for entry in self.solution.unscheduled:
            listed[entry.task].append(entry)
        for num in sorted(self.by_task):
            if num not in self.tasks:
                self.add("V08", f"T{num}: такой задачи нет в условии (или она удалена), но в расписании {len(self.by_task[num])} её сессий")
        for task in problem.tasks:
            sessions = self.by_task.get(task.num, [])
            label = f"T{task.num}"
            slots = self._slots(task)
            if slots == 0:
                if sessions:
                    why = "задача выполнена" if task.status == "done" else "остаток работы нулевой"
                    self.add("V08", f"{label}: {why}, но в расписании {len(sessions)} её сессий")
                continue  # запись в `unscheduled` у такой задачи разбирает этап «вне расписания»
            if sessions and listed.get(task.num):
                self.add("V10", f"{label}: стоит в расписании и одновременно названа вне расписания (причина {listed[task.num][0].reason})")
            if not sessions and not listed.get(task.num):
                self.add("V10", f"{label}: не стоит в расписании и не названа вне расписания")
            if not sessions:
                continue
            self._check_task(frame, clock, task, slots, sessions)

    def _check_task(self, frame: _Frame, clock: _Clock, task: Task, slots: int, sessions: list[ScheduleItem]) -> None:
        label = f"T{task.num}"
        total = sum((item.end - item.start for item in sessions), _ZERO)
        want = clock.step * slots
        if total != want:
            self.add("V09", f"{label}: сумма сессий {total // _MINUTE} мин, а остаток {slots} слотов по {clock.step_min} мин = {want // _MINUTE} мин")
        if not task.splittable and len(sessions) > 1:
            self.add("V12", f"{label}: неделимая задача разбита на {len(sessions)} сессий")
        pieces = frame.pieces(task) if task.splittable else []
        longest = frame.longest(task, pieces) if task.splittable else None
        smin, smax = effective_session_bounds(task, slots, longest, grid_minutes=clock.step_min)
        for item in sessions:
            length = item.end - item.start
            if not clock.step * smin <= length <= clock.step * smax:
                self.add(
                    "V11",
                    f"{label}: сессия {clock.span_text(item.start, item.end)} длится {length // _MINUTE} мин, допустимо от {smin * clock.step_min} до {smax * clock.step_min} мин"
                    f" (остаток {slots} слотов, самый длинный доступный кусок {'нет' if longest is None else f'{longest} слотов'})",
                )
        if task.splittable and len(sessions) > 1:
            self._check_pieces(clock, label, pieces, sessions)
        first, last = min(item.start for item in sessions), max(item.end for item in sessions)
        if task.not_before is not None and first < task.not_before:
            self.add("V14", f"{label}: первая сессия начинается {clock.text(first)}, раньше «не раньше» {clock.text(task.not_before)}")
        if task.deadline is not None and not task.late_allowed and last > task.deadline:
            self.add("V14", f"{label}: последняя сессия кончается {clock.text(last)}, позже срока {clock.text(task.deadline)}")

    def _check_pieces(self, clock: _Clock, label: str, pieces: list[Piece], sessions: list[ScheduleItem]) -> None:
        owner: dict[int, list[ScheduleItem]] = defaultdict(list)
        for item in sessions:
            for index, piece in enumerate(pieces):
                if piece.start <= item.start and item.end <= piece.end:
                    owner[index].append(item)
                    break
        for index in sorted(owner):
            if len(owner[index]) > 1:
                first, second = owner[index][0], owner[index][1]
                self.add(
                    "V13",
                    f"{label}: сессии {clock.span_text(first.start, first.end)} и {clock.span_text(second.start, second.end)} лежат в одном куске окна",
                )

    # опоздания
    def _stage_late(self) -> None:
        clock = self.clock
        expected: dict[int, int] = {}
        for task in self.problem.tasks:
            sessions = self.by_task.get(task.num)
            if not sessions or not self._slots(task) or task.deadline is None or not task.late_allowed:
                continue
            last = max(item.end for item in sessions)
            if last > task.deadline:
                expected[task.num] = -((task.deadline - last) // _MINUTE)  # вверх до целой минуты
        given: dict[int, list[int]] = defaultdict(list)
        for num, minutes in self.solution.late:
            given[num].append(minutes)
        for num in sorted(given):
            task = self.tasks.get(num)
            if len(given[num]) > 1:
                self.add("V15", f"T{num}: в late указана {len(given[num])} раза")
            if task is None:
                self.add("V15", f"T{num}: в late указана задача, которой нет в условии")
            elif not self.by_task.get(num):
                self.add("V15", f"T{num}: в late указана задача, не стоящая в расписании")
            elif not self._slots(task):
                self.add("V15", f"T{num}: в late указана задача, у которой не осталось работы")
            elif task.deadline is None:
                self.add("V15", f"T{num}: в late указана задача без срока")
            elif not task.late_allowed:
                self.add("V15", f"T{num}: в late указана задача, которой опаздывать нельзя (late_allowed = false)")
            elif num not in expected:
                self.add("V15", f"T{num}: в late указана задача, которая закончена в срок ({clock.text(max(i.end for i in self.by_task[num]))} не позже {clock.text(task.deadline)})")
            elif given[num][0] != expected[num]:
                self.add("V15", f"T{num}: в late указано {given[num][0]} мин, а от срока до конца последней сессии {expected[num]} мин")
        for num in sorted(expected):
            if num not in given:
                self.add("V15", f"T{num}: опоздала на {expected[num]} мин, но в late её нет")

    # зависимости
    def _stage_dependencies(self) -> None:
        clock = self.clock
        for task in self.problem.tasks:
            sessions = self.by_task.get(task.num)
            if not sessions or not self._slots(task):
                continue
            start = min(item.start for item in sessions)
            for dep in task.depends_on:
                parent = self.tasks.get(dep)
                if parent is None or parent.status == "done":
                    continue  # удалённый предшественник исключается молча; выполненный — условие выполнено (A8, A13)
                done = self.by_task.get(dep)
                if not done:
                    self.add("V16", f"T{task.num}: стоит в расписании, а предшественник T{dep} не стоит и не выполнен")
                    continue
                end = max(item.end for item in done)
                if end > start:
                    self.add("V16", f"T{task.num}: начинается {clock.text(start)}, раньше конца предшественника T{dep} ({clock.text(end)})")

    # правила
    def _stage_rules(self) -> None:
        expected: dict[int, int | None] = {}
        by_num = {rule.num: rule for rule in self.problem.rules}
        claimed = self.solution.stats.get("disabled_rules") or ()
        off = {num for num in claimed if num in by_num and any(node.get("op") == "if" for _, node in walk(by_num[num].spec))}
        for rule in self.problem.rules:
            op = rule.spec.get("op")
            try:
                measure = measure_rule(rule.spec, self.state, grid_minutes=self.problem.grid_minutes)
            except EvalError:
                self.add("V00", f"внутренняя ошибка проверки на этапе «правила»: R{rule.num} ({op}) не вычисляется")
                continue
            if rule.hard:
                if measure.violated and rule.num not in off:  # отключённое сборкой правило с условием модель не соблюдала
                    how = {"min": f", сверх нормы {measure.amount} мин", "count": f", лишних задач {measure.amount}"}.get(measure.unit, "")
                    self.add("V17", f"R{rule.num}: жёсткое правило ({op}) нарушено{how}")
            elif measure.violated:
                expected[rule.num] = measure.amount if measure.unit == "min" else None
        given: dict[int, list[int | None]] = defaultdict(list)
        for num, amount in self.solution.soft_violations:
            given[num].append(amount)
        for num in sorted(given):
            rule = by_num.get(num)
            if rule is None:
                self.add("V18", f"R{num}: в soft_violations указано правило, которого нет среди включённых")
            elif rule.hard:
                self.add("V18", f"R{num}: в soft_violations указано жёсткое правило")
            elif len(given[num]) > 1:
                self.add("V18", f"R{num}: в soft_violations указано {len(given[num])} раза")
            elif num not in expected:
                self.add("V18", f"R{num}: в soft_violations указано нарушение, а правило выполнено")
            elif given[num][0] != expected[num]:
                self.add("V18", f"R{num}: мера нарушения {given[num][0]!r}, а по расписанию {expected[num]!r}")
        for num in sorted(expected):
            if num not in given:
                self.add("V18", f"R{num}: мягкое правило нарушено (мера {expected[num]!r}), но в soft_violations его нет")

    # баллы
    def _stage_points(self) -> None:
        # нет ни формул, ни баллов у задач — итог не определён (`None`), а не «0.00»: одно определение — `lang.has_points`;
        # отключённые сборкой формулы (`stats.disabled_formulas`) не учитываются: их предмет — как предмет без формулы
        grading = enabled_grading(self.problem.grading, self.solution.stats.get("disabled_formulas") or ())
        want = format_points(expected_points(grading, self.state)) if has_points(grading, self.state) else None
        if self.solution.points != want:
            self.add("V19", f"баллы указаны {self.solution.points!r}, а по расписанию {want!r}")

    # вне расписания
    def _stage_unscheduled(self) -> None:
        clock, problem = self.clock, self.problem
        assert self.frame is not None
        now_ceil = self.frame.now_ceil
        rules = {rule.num for rule in problem.rules}
        seen: set[int] = set()
        for entry in self.solution.unscheduled:
            label = f"T{entry.task}"
            if entry.task in seen:
                self.add("V20", f"{label}: названа вне расписания больше одного раза")
                continue
            seen.add(entry.task)
            task = self.tasks.get(entry.task)
            if task is None:
                self.add("V20", f"{label}: названа вне расписания, а такой задачи нет в условии")
            elif self._slots(task) == 0:
                self.add("V20", f"{label}: названа вне расписания, а работы по ней не осталось")
            self._check_entry(entry, task, rules, clock, now_ceil)

    def _check_entry(self, entry: Unscheduled, task: Task | None, rules: set[int], clock: _Clock, now_ceil: dt.datetime) -> None:
        label = f"T{entry.task} ({entry.reason})"
        required, optional = _FIELDS.get(entry.reason, ((), _NUMERIC + _LISTS))
        for name in _NUMERIC + _LISTS:
            value = getattr(entry, name)
            filled = bool(value) if name in _LISTS else value is not None
            if name in required and not filled:
                self.add("V20", f"{label}: не заполнено поле {name}")
            elif filled and name not in required and name not in optional:
                self.add("V20", f"{label}: поле {name} при этой причине не заполняется")
        for num in entry.rules:
            if num not in rules:
                self.add("V20", f"{label}: правило R{num} не найдено среди включённых")
        for num in entry.tasks:
            if num not in self.tasks:
                self.add("V20", f"{label}: задача T{num} не найдена в условии")
        if task is None:
            return
        if entry.reason == "deadline_passed":
            if task.deadline is None or task.late_allowed or clock.floor(task.deadline) > now_ceil:
                self.add("V20", f"{label}: срок не прошёл или задаче разрешено опаздывать")
        elif entry.reason == "too_long_for_window" and task.splittable:
            self.add("V20", f"{label}: причина «неделимая задача длиннее окна», а задача делимая")
        elif entry.reason == "dependency":
            ancestors = self._ancestors(task)
            for num in entry.tasks:
                parent = self.tasks.get(num)
                if num not in ancestors:
                    self.add("V20", f"{label}: T{num} не предшественник задачи")
                elif parent is not None and (parent.status == "done" or self.by_task.get(num)):
                    self.add("V20", f"{label}: предшественник T{num} выполнен или стоит в расписании")

    def _ancestors(self, task: Task) -> set[int]:
        found: set[int] = set()
        stack = list(task.depends_on)
        while stack:
            num = stack.pop()
            if num in found or num not in self.tasks:
                continue
            found.add(num)
            stack.extend(self.tasks[num].depends_on)
        return found


# точка входа


def verify(problem: Problem, solution: Solution, *, limit: int | None = LIMIT_DEFAULT) -> list[str]:
    """Проверить расписание независимо от модели: пустой список — допустимо, иначе строки `[Vnn] …` по нарушению.

    Не бросает исключений; `failed` проверять нечего (`[]`).
    """
    try:
        return _Checker(problem, solution, limit).run()
    except Exception as exc:  # noqa: BLE001 — страховка: проверка не должна ронять `plan`
        log.error("проверка расписания: необработанное исключение %s\n%s", type(exc).__name__, _frames(exc))
        return [f"[V00] внутренняя ошибка проверки: {type(exc).__name__}"]
