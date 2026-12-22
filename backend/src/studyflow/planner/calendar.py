from __future__ import annotations

import bisect
import functools
from collections.abc import Iterable, Mapping, Sequence
from dataclasses import dataclass, field
from datetime import UTC, date, datetime, timedelta
from typing import Any, Final
from zoneinfo import ZoneInfo

from .limits import DEFAULT_GRID_MINUTES, EVENT_PRIORITY_MAX, GRID_MINUTES_ALLOWED
from .values import ArgError, get_zone, hhmm_to_minutes

__all__ = [
    "MAX_GRID_DAYS",
    "CalendarError",
    "Grid",
    "Window",
    "check_windows",
    "day_start_moment",
    "free_windows",
    "split_by_cost",
    "horizon_days",
    "make_grid",
    "moment",
    "slot_ceil",
    "slot_floor",
    "wall_moment",
]

MAX_GRID_DAYS: Final = 366  # горизонт длиннее года не нужен: пределы настроек — 7…120 дней


class CalendarError(ValueError):
    """Календарю дали недопустимые данные: время без пояса, неизвестный пояс, неверный шаг сетки, неверное окно."""


# вход: проверки


def _utc(moment: Any, what: str) -> datetime:
    """Момент с поясом → UTC. Время без пояса — `CalendarError` (ошибка черновика № 11)."""
    if not isinstance(moment, datetime):
        raise CalendarError(f"{what}: нужен момент времени (datetime), получено {type(moment).__name__}")
    if moment.tzinfo is None or moment.utcoffset() is None:
        raise CalendarError(f"{what}: время без пояса недопустимо — нужен момент с поясом (внутри календаря только UTC)")
    try:
        return moment.astimezone(UTC)
    except OverflowError:
        raise CalendarError(f"{what}: момент вне допустимых дат") from None


def _zone(tz: str | ZoneInfo) -> ZoneInfo:
    if isinstance(tz, ZoneInfo):
        return tz
    if not isinstance(tz, str):
        raise CalendarError(f"часовой пояс: нужно имя пояса IANA или ZoneInfo, получено {type(tz).__name__}")
    try:
        return get_zone(tz)
    except ArgError as exc:
        raise CalendarError(f"часовой пояс: {exc.message}") from None


def _minutes(text: Any, what: str, *, end: bool) -> int:
    try:
        return hhmm_to_minutes(text, what, end=end)
    except ArgError as exc:
        raise CalendarError(str(exc)) from None


# перевод местного времени в момент


def _transition(zone: ZoneInfo, before: datetime, after: datetime) -> datetime:
    """Момент перехода зоны между `before` (смещение «до») и `after` (уже другое смещение); секундная точность."""
    off_before = before.astimezone(zone).utcoffset()
    low, high = 0, int((after - before).total_seconds())
    while low + 1 < high:
        middle = (low + high) // 2
        if (before + timedelta(seconds=middle)).astimezone(zone).utcoffset() == off_before:
            low = middle
        else:
            high = middle
    return before + timedelta(seconds=high)


@functools.lru_cache(maxsize=16384)
def _wall(zone: ZoneInfo, day: date, minutes: int, later: bool) -> datetime:
    if minutes >= 1440:
        return _wall(zone, day + timedelta(days=1), 0, False)  # 24:00 — начало следующих суток
    first = datetime(day.year, day.month, day.day, minutes // 60, minutes % 60, tzinfo=zone, fold=0).astimezone(UTC)
    second = datetime(day.year, day.month, day.day, minutes // 60, minutes % 60, tzinfo=zone, fold=1).astimezone(UTC)
    if first == second:
        return first
    if minutes == 0:  # начало суток — самый ранний момент этой даты (повтор полуночи, пропуск полуночи)
        return first if first < second else _transition(zone, second, first)
    if first < second:  # повторяющееся время: два вхождения
        return second if later else first
    return _transition(zone, second, first)  # несуществующее время: момент перехода


def wall_moment(tz: str | ZoneInfo, day: date, minutes: int, *, later: bool = False) -> datetime:
    """Местное «дата, минуты от полуночи» → момент UTC по правилам календаря.

    `minutes` — 0…1440 (1440 — полночь следующих суток). Несуществующее время (пропуск при переводе
    вперёд) → момент перехода. Повторяющееся время (перевод назад): `later=False` — первое вхождение,
    `later=True` — второе. Начало суток (`minutes == 0`) — всегда самый ранний момент этой даты.
    """
    if isinstance(minutes, bool) or not isinstance(minutes, int) or not (0 <= minutes <= 1440):
        raise CalendarError(f"минуты суток должны быть целым числом 0…1440, получено {minutes!r}")
    if not isinstance(day, date) or isinstance(day, datetime):
        raise CalendarError(f"нужна дата, получено {type(day).__name__}")
    try:
        return _wall(_zone(tz), day, minutes, bool(later))
    except OverflowError:
        raise CalendarError(f"дата {day} вне допустимых дат") from None


def day_start_moment(tz: str | ZoneInfo, day: date) -> datetime:
    """Начало местных суток `day` (самый ранний момент этой даты) в UTC."""
    return wall_moment(tz, day, 0)


# окно и сетка


@dataclass(frozen=True, slots=True)
class Window:
    """Свободное окно: непрерывный промежуток слотов `[lo, hi)` внутри одних местных суток.

    `idx` — порядковый номер окна (0, 1, 2 …) по возрастанию времени; `day` — номер суток в сетке
    (`Grid.dates[day]` — местная дата). Окно не пусто: `hi > lo`. `cost` — 0 у свободного времени; у времени
    под событием с приоритетом 1…19 — этот приоритет: задачу сюда поставить можно, но событие будет пропущено.
    """

    idx: int
    day: int
    lo: int
    hi: int
    cost: int = 0

    def __post_init__(self) -> None:
        for name in ("idx", "day", "lo", "hi", "cost"):
            value = getattr(self, name)
            if isinstance(value, bool) or not isinstance(value, int):
                raise CalendarError(f"окно: {name} должно быть целым числом, получено {value!r}")
        if self.idx < 0 or self.day < 0:
            raise CalendarError(f"окно {self.idx}: номер окна и суток не могут быть отрицательными")
        if self.hi <= self.lo:
            raise CalendarError(f"окно {self.idx}: пустое или перевёрнутое окно [{self.lo}, {self.hi})")

    @property
    def length(self) -> int:
        """Длина окна в слотах."""
        return self.hi - self.lo


@dataclass(frozen=True, slots=True)
class Grid:
    """Календарная сетка: слоты, границы суток, «сейчас».

    Строится `make_grid`. Поля: `tz` — часовой пояс (`ZoneInfo`); `step_min` — шаг слота в минутах; `origin` —
    местная полночь первых суток в UTC (слот 0); `now` — «сейчас» в UTC; `now_slot` — первый слот,
    начинающийся не раньше «сейчас»; `dates` — местные даты суток; `day_start` — слот начала каждых
    суток и, последним элементом, конец горизонта (`len(day_start) == len(dates) + 1`, не убывает).
    """

    tz: ZoneInfo
    step_min: int
    origin: datetime
    now: datetime
    now_slot: int
    dates: tuple[date, ...] = field(repr=False)
    day_start: tuple[int, ...] = field(repr=False)

    def __post_init__(self) -> None:
        if len(self.day_start) != len(self.dates) + 1 or any(b < a for a, b in zip(self.day_start, self.day_start[1:])):
            raise CalendarError("сетка: day_start должен иметь на один элемент больше, чем dates, и не убывать")

    # размеры
    @property
    def tz_name(self) -> str:
        return self.tz.key

    @property
    def days(self) -> int:
        """Сколько суток в горизонте."""
        return len(self.dates)

    @property
    def horizon(self) -> int:
        """Слот сразу за горизонтом (число слотов горизонта)."""
        return self.day_start[-1]

    @property
    def step(self) -> timedelta:
        return timedelta(minutes=self.step_min)

    @property
    def start(self) -> datetime:
        """Начало горизонта: местная полночь сегодняшнего дня, UTC (то же, что `moment(0)`)."""
        return self.origin

    @property
    def end(self) -> datetime:
        """Конец горизонта, UTC (то же, что `moment(horizon)`)."""
        return self.moment(self.horizon)

    # слоты ↔ моменты
    def slot_floor(self, moment: datetime) -> int:
        """Слот, в котором лежит момент (округление вниз): сроки."""
        return (_utc(moment, "момент") - self.origin) // self.step

    def slot_ceil(self, moment: datetime) -> int:
        """Первый слот, начинающийся не раньше момента (округление вверх): «не раньше», «сейчас», начала окон."""
        return -((self.origin - _utc(moment, "момент")) // self.step)

    def moment(self, slot: int) -> datetime:
        """Начало слота, UTC."""
        if isinstance(slot, bool) or not isinstance(slot, int):
            raise CalendarError(f"слот должен быть целым числом, получено {slot!r}")
        try:
            return self.origin + slot * self.step
        except OverflowError:
            raise CalendarError(f"слот {slot} вне допустимых дат") from None

    # сутки
    def day_of(self, slot: int, *, clamp: bool = False) -> int:
        """Номер суток слота по `day_start` (бинарный поиск); вне горизонта — `CalendarError` или (`clamp=True`) крайние сутки.

        Для срока: `day_of(slot_floor(deadline) - 1)` — сутки последнего слота работы «в срок».
        """
        if isinstance(slot, bool) or not isinstance(slot, int):
            raise CalendarError(f"слот должен быть целым числом, получено {slot!r}")
        if not clamp and not (0 <= slot < self.horizon):
            raise CalendarError(f"слот {slot} вне горизонта [0, {self.horizon})")
        day = bisect.bisect_right(self.day_start, slot) - 1
        return min(max(day, 0), self.days - 1)

    def weekday(self, day: int) -> int:
        """День недели ISO (1 — понедельник … 7 — воскресенье) суток `day` по календарю в поясе пользователя."""
        if isinstance(day, bool) or not isinstance(day, int) or not (0 <= day < self.days):
            raise CalendarError(f"сутки {day!r} вне горизонта 0…{self.days - 1}")
        return self.dates[day].isoweekday()

    def span_slots(self, day: int, start_min: int, end_min: int, *, inward: bool = True) -> tuple[int, int]:
        """Слоты `[lo, hi)` местного промежутка `[start_min, end_min)` суток `day` (минуты от полуночи, конец до 1440).

        `inward=True` — разрешённый промежуток (окно часов занятий, `only_work`): начало вверх, конец
        вниз; `inward=False` — запрещённый (занятое время, `no_work`): начало вниз, конец вверх.
        Результат обрезан по суткам; пустой промежуток — `lo == hi`. По «сейчас» не обрезается.
        Границы задаются в местном времени, в том числе в дни перевода часов.
        """
        if isinstance(day, bool) or not isinstance(day, int) or not (0 <= day < self.days):
            raise CalendarError(f"сутки {day!r} вне горизонта 0…{self.days - 1}")
        for name, value in (("начало", start_min), ("конец", end_min)):
            if isinstance(value, bool) or not isinstance(value, int) or not (0 <= value <= 1440):
                raise CalendarError(f"{name} промежутка должно быть целым числом минут 0…1440, получено {value!r}")
        local_day = self.dates[day]
        start = _wall(self.tz, local_day, start_min, inward)  # начало окна — позднее вхождение, начало занятого — раннее
        end = _wall(self.tz, local_day, end_min, not inward)  # конец окна — раннее вхождение, конец занятого — позднее
        if inward:
            lo, hi = self.slot_ceil(start), self.slot_floor(end)
        else:
            lo, hi = self.slot_floor(start), self.slot_ceil(end)
        lo = max(lo, self.day_start[day])
        hi = min(hi, self.day_start[day + 1])
        return lo, max(lo, hi)


def slot_floor(grid: Grid, moment: datetime) -> int:
    """То же, что `grid.slot_floor(moment)`: слот, в котором лежит момент (вниз) — для сроков."""
    return grid.slot_floor(moment)


def slot_ceil(grid: Grid, moment: datetime) -> int:
    """То же, что `grid.slot_ceil(moment)`: первый слот не раньше момента (вверх) — для «не раньше» и «сейчас»."""
    return grid.slot_ceil(moment)


def moment(grid: Grid, slot: int) -> datetime:
    """То же, что `grid.moment(slot)`: начало слота, UTC."""
    return grid.moment(slot)


def make_grid(now: datetime, tz_name: str | ZoneInfo, days: int, step_min: int = DEFAULT_GRID_MINUTES) -> Grid:
    """Сетка на `days` суток от местной полуночи сегодняшнего дня (в поясе `tz_name`).

    «Сейчас» без пояса — `CalendarError` (ошибка № 11). Шаг — один из `GRID_MINUTES_ALLOWED`
    (делитель часа). Сутки считаются по `zoneinfo`, поэтому при переводе часов в них 23 или 25 часов.
    """
    now_utc = _utc(now, "«сейчас»")
    zone = _zone(tz_name)
    if isinstance(days, bool) or not isinstance(days, int) or not (1 <= days <= MAX_GRID_DAYS):
        raise CalendarError(f"число суток горизонта — целое 1…{MAX_GRID_DAYS}, получено {days!r}")
    if isinstance(step_min, bool) or not isinstance(step_min, int) or step_min not in GRID_MINUTES_ALLOWED:  # 15.0 == 15, но шаг — целое
        allowed = ", ".join(map(str, GRID_MINUTES_ALLOWED))
        raise CalendarError(f"шаг сетки {step_min!r} мин недопустим; допустимо одно из {allowed} (делитель часа)")
    try:
        today = now_utc.astimezone(zone).date()
        dates = tuple(today + timedelta(days=offset) for offset in range(days))
        bounds = [_wall(zone, day, 0, False) for day in (*dates, today + timedelta(days=days))]
    except OverflowError:
        raise CalendarError("«сейчас» слишком близко к границе допустимых дат") from None
    origin = bounds[0]
    step = timedelta(minutes=step_min)
    day_start = tuple((bound - origin) // step for bound in bounds)  # округление вниз: границы суток не заходят в окна
    now_slot = -((origin - now_utc) // step)
    return Grid(tz=zone, step_min=step_min, origin=origin, now=now_utc, now_slot=now_slot, dates=dates, day_start=day_start)


# свободные окна


@dataclass(frozen=True, slots=True)
class _Busy:
    """Занятое время в удобном для обхода виде."""

    weekdays: frozenset[int] | None
    day: date | None
    start: int
    end: int
    valid_from: date | None
    valid_to: date | None
    cost: int = EVENT_PRIORITY_MAX  # приоритет события
    skip: frozenset[date] = frozenset()  # даты, когда еженедельное событие не действует

    def applies(self, local_day: date) -> bool:
        if self.day is not None:
            return local_day == self.day
        if local_day in self.skip:
            return False
        if self.valid_from is not None and local_day < self.valid_from:
            return False
        if self.valid_to is not None and local_day > self.valid_to:
            return False
        return self.weekdays is not None and local_day.isoweekday() in self.weekdays


def _busy(event: Any) -> _Busy:
    weekdays = getattr(event, "weekdays", None)
    once = getattr(event, "date", None)
    if (weekdays is None) == (once is None):
        raise CalendarError("занятое время: нужно задать ровно одно из weekdays и date")
    start = _minutes(getattr(event, "time_from", None), "занятое время: начало", end=False)
    end = _minutes(getattr(event, "time_to", None), "занятое время: конец", end=True)
    if end <= start:
        raise CalendarError(f"занятое время: конец {getattr(event, 'time_to', None)!r} не позже начала {getattr(event, 'time_from', None)!r}")
    return _Busy(
        weekdays=None if weekdays is None else frozenset(weekdays),
        day=once,
        start=start,
        end=end,
        valid_from=getattr(event, "valid_from", None),
        valid_to=getattr(event, "valid_to", None),
        cost=getattr(event, "priority", EVENT_PRIORITY_MAX),
        skip=frozenset(getattr(event, "skip_dates", ())),
    )


def _weekday_key(key: Any) -> int:
    if isinstance(key, bool) or not (isinstance(key, int) or (isinstance(key, str) and key.isascii() and key.isdigit())):
        raise CalendarError(f"часы занятий: день недели {key!r} — не число 1…7")
    weekday = int(key)
    if not (1 <= weekday <= 7):
        raise CalendarError(f"часы занятий: день недели должен быть 1…7, получено {key!r}")
    return weekday


def _template(work_hours: Any) -> dict[int, tuple[tuple[int, int], ...]]:
    """Недельный шаблон → `{день ISO: ((с, до), …)}` в минутах суток; промежутки отсортированы, пересекающиеся и соприкасающиеся слиты."""
    if isinstance(work_hours, Mapping):
        pairs = list(work_hours.items())
    elif isinstance(work_hours, list | tuple) and all(isinstance(pair, list | tuple) and len(pair) == 2 for pair in work_hours):
        pairs = [(pair[0], pair[1]) for pair in work_hours]  # ((день, промежутки), …)
    else:
        raise CalendarError(f"часы занятий: ожидался словарь «день недели → промежутки», получено {type(work_hours).__name__}")
    result: dict[int, tuple[tuple[int, int], ...]] = {}
    for key, intervals in pairs:
        weekday = _weekday_key(key)
        if weekday in result:
            raise CalendarError(f"часы занятий: день {weekday} указан дважды")
        spans: list[tuple[int, int]] = []
        for item in intervals:
            if isinstance(item, str) or not isinstance(item, Sequence) or len(item) != 2:
                raise CalendarError(f"часы занятий, день {weekday}: ожидалась пара [с, до], получено {item!r}")
            start = _minutes(item[0], f"часы занятий, день {weekday}", end=False)
            end = _minutes(item[1], f"часы занятий, день {weekday}", end=True)
            if end <= start:
                raise CalendarError(f"часы занятий, день {weekday}: промежуток {item[0]}–{item[1]} пуст или перевёрнут")
            spans.append((start, end))
        merged: list[tuple[int, int]] = []
        for start, end in sorted(spans):
            if merged and start <= merged[-1][1]:
                merged[-1] = (merged[-1][0], max(merged[-1][1], end))
            else:
                merged.append((start, end))
        result[weekday] = tuple(merged)
    return result


def _subtract(pieces: Iterable[tuple[int, int]], busy: Iterable[tuple[int, int]]) -> list[tuple[int, int]]:
    """Вычесть занятые промежутки из кусков окон (оба — пары слотов `[lo, hi)`)."""
    blocked = sorted(span for span in busy if span[1] > span[0])
    result: list[tuple[int, int]] = []
    for lo, hi in pieces:
        cursor = lo
        for b_lo, b_hi in blocked:
            if b_hi <= cursor:
                continue
            if b_lo >= hi:
                break
            if b_lo > cursor:
                result.append((cursor, b_lo))
            cursor = max(cursor, b_hi)
            if cursor >= hi:
                break
        if cursor < hi:
            result.append((cursor, hi))
    return result


def _merge(pieces: Iterable[tuple[int, int]]) -> list[tuple[int, int]]:
    """Слить пересекающиеся и соприкасающиеся куски; пустые отбросить."""
    merged: list[tuple[int, int]] = []
    for lo, hi in sorted(piece for piece in pieces if piece[1] > piece[0]):
        if merged and lo <= merged[-1][1]:
            merged[-1] = (merged[-1][0], max(merged[-1][1], hi))
        else:
            merged.append((lo, hi))
    return merged


def split_by_cost(lo: int, hi: int, soft: Iterable[tuple[int, int, int]]) -> list[tuple[int, int, int]]:
    """Разрезать `[lo, hi)` по границам промежутков `(с, до, цена)`: куски `(с, до, цена)` по порядку.

    Цена куска — наибольшая среди покрывающих его промежутков, 0 — никто не покрывает; соседние куски с равной
    ценой слиты. Годится для любых сравнимых границ (слоты у календаря, моменты у `verify`).
    """
    spans = [(max(a, lo), min(b, hi), cost) for a, b, cost in soft if cost > 0 and min(b, hi) > max(a, lo)]
    points = sorted({lo, hi, *(a for a, _, _ in spans), *(b for _, b, _ in spans)})
    out: list[tuple[int, int, int]] = []
    for a, b in zip(points, points[1:]):
        cost = max((c for x, y, c in spans if x <= a and b <= y), default=0)
        if out and out[-1][2] == cost:
            out[-1] = (out[-1][0], b, cost)
        else:
            out.append((a, b, cost))
    return out


def free_windows(grid: Grid, work_hours: Mapping[Any, Any] | Sequence[Any], events: Iterable[Any] = ()) -> list[Window]:
    """Свободные окна горизонта: недельный шаблон часов занятий минус занятое время, обрезанные по «сейчас».

    * `work_hours` — `{день ISO 1…7: ((«ЧЧ:ММ», «ЧЧ:ММ»), …)}` (как `Problem.work_hours`; ключи — числа или
      строки `"1"`…`"7"`, допустим и список пар `((день, промежутки), …)`);
      конец — до `24:00`; недостающие дни — пустые;
    * `events` — объекты с полями `Event`: `weekdays` (еженедельно) либо `date` (разово), `time_from`,
      `time_to`, необязательные `valid_from`, `valid_to` (включительно; только у еженедельных).

    Окна —: по возрастанию, `idx` по порядку, `hi > lo`, без
    пересечений, соприкасающиеся в пределах суток слиты, пустые отброшены. Округление: окна внутрь,
    занятое время наружу, обрезка по `grid.now_slot` (вверх). Событие с приоритетом 20 вырезается; с приоритетом
    1…19 — остаётся отдельным окном с `cost` (соприкасается с соседними: цена у них разная); с приоритетом 0
    не учитывается.
    """
    template = _template(work_hours)
    busy = [_busy(event) for event in events]
    windows: list[Window] = []
    for day, local_day in enumerate(grid.dates):
        spans = template.get(local_day.isoweekday())
        if not spans:
            continue
        pieces = []
        for start, end in spans:
            lo, hi = grid.span_slots(day, start, end, inward=True)
            lo = max(lo, grid.now_slot)
            if hi > lo:
                pieces.append((lo, hi))
        if not pieces:
            continue
        today = [(*grid.span_slots(day, item.start, item.end, inward=False), item.cost) for item in busy if item.applies(local_day)]
        blocked = [(a, b) for a, b, cost in today if cost >= EVENT_PRIORITY_MAX]
        for lo, hi in _merge(_subtract(pieces, blocked)):
            for a, b, cost in split_by_cost(lo, hi, today):  # время под пропускаемым событием — отдельное окно с ценой
                windows.append(Window(len(windows), day, a, b, cost))
    return windows


def check_windows(windows: Sequence[Window], grid: Grid | None = None) -> None:
    """Проверить контракт окон; нарушение — `CalendarError` с номером окна.

    Без `grid`: порядок, нумерация, непустота, отсутствие пересечений и касаний в пределах суток.
    С `grid` дополнительно: окно лежит в своих сутках `[day_start[day], day_start[day + 1])` и не
    начинается раньше «сейчас».
    """
    previous: Window | None = None
    for position, window in enumerate(windows):
        if not isinstance(window, Window):
            raise CalendarError(f"окно {position}: ожидался Window, получено {type(window).__name__}")
        if window.idx != position:
            raise CalendarError(f"окно {position}: idx равен {window.idx}, окна нумеруются подряд с нуля")
        if window.hi <= window.lo:
            raise CalendarError(f"окно {position}: пустое окно [{window.lo}, {window.hi})")
        if previous is not None:
            if window.day < previous.day:
                raise CalendarError(f"окно {position}: сутки {window.day} раньше суток {previous.day} предыдущего окна")
            if window.lo < previous.hi:
                raise CalendarError(f"окно {position}: [{window.lo}, {window.hi}) пересекает предыдущее [{previous.lo}, {previous.hi}) или идёт раньше него")
            if window.lo == previous.hi and window.day == previous.day and window.cost == previous.cost:
                raise CalendarError(f"окно {position}: соприкасается с предыдущим в одних сутках ({window.lo}) при той же цене; такие окна должны быть слиты")
        if grid is not None:
            if not (0 <= window.day < grid.days):
                raise CalendarError(f"окно {position}: сутки {window.day} вне горизонта 0…{grid.days - 1}")
            if window.lo < grid.day_start[window.day] or window.hi > grid.day_start[window.day + 1]:
                raise CalendarError(f"окно {position}: [{window.lo}, {window.hi}) выходит за свои сутки [{grid.day_start[window.day]}, {grid.day_start[window.day + 1]})")
            if window.lo < grid.now_slot:
                raise CalendarError(f"окно {position}: начинается в слоте {window.lo}, раньше «сейчас» (слот {grid.now_slot})")
        previous = window


# горизонт


def horizon_days(tasks: Iterable[Any], now: datetime, tz: str | ZoneInfo, days_min: int, days_max: int) -> int:
    """Сколько суток планировать: `max(days_min, дней до самого дальнего срока + 1)`, но не больше `days_max`.

    «Дней до срока» — по местным датам в поясе `tz`: срок завтра в 18:00 даёт 2 суток, срок сегодня —
    1. Срок ровно в местную полночь (конец суток, «до 30 ноября») относится к следующей дате, так что
    добавляет ещё одни сутки запаса. Учитываются только активные задачи со сроком (`status == "active"`
    либо поля `status` нет); прошедшие сроки ничего не добавляют. Задача со сроком за горизонтом
    планируется решателем как задача без срока.
    """
    now_utc = _utc(now, "«сейчас»")
    zone = _zone(tz)
    for name, value in (("минимум", days_min), ("максимум", days_max)):
        if isinstance(value, bool) or not isinstance(value, int) or value < 1:
            raise CalendarError(f"горизонт: {name} суток — целое число не меньше 1, получено {value!r}")
    if days_max < days_min:
        raise CalendarError(f"горизонт: максимум {days_max} меньше минимума {days_min}")
    today = now_utc.astimezone(zone).date()
    needed = 0
    for task in tasks:
        if getattr(task, "status", "active") != "active":
            continue
        deadline = getattr(task, "deadline", None)
        if deadline is None:
            continue
        needed = max(needed, (_utc(deadline, "срок").astimezone(zone).date() - today).days + 1)
    return min(days_max, max(days_min, needed))
