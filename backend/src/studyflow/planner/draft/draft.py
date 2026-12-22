from __future__ import annotations

import datetime as dt
from collections.abc import Callable, Iterable, Mapping
from dataclasses import replace
from types import MappingProxyType
from typing import Any

from ...chat.sanitize import Neutralizer
from ...core.config import Settings
from ..checks import ModelError, check_int
from ..lang import (
    BoundsError,
    LangContext,
    Scope,
    TaskFacts,
    check_formula,
    find_order_cycle,
    grading_bounds,
    order_graph,
    referenced_tasks,
    rule_text,
    selector_warnings,
    static_order_edges,
)
from ..limits import ID_MAX
from ..model import Event, PlannerCommit, PlannerState, Profile, Rule, Schedule, Task, require_utc
from ..search import search_tasks
from ..values import ArgError, clean_course, course_key, local_date_of, parse_timezone
from .events import EventOperations
from .results import DraftError, GradingResult, ScheduleWindow, TimezoneResult
from .rules import RuleOperations
from .schedule import ScheduleOperations
from .state import MAX_AFTER, SCHEDULE_DEFAULT_DAYS, SCHEDULE_MAX_DAYS, STATUS_FILTERS, _Diff
from .tasks import TaskOperations
from .validation import _bad, _chain_text, _ids_text, _label, _tid

# рабочая копия


class PlannerDraft(TaskOperations, RuleOperations, EventOperations, ScheduleOperations):
    """Рабочая копия данных планировщика на один ход. Изменения собираются в commit() после завершения хода."""

    def __init__(self, state: PlannerState, settings: Settings) -> None:
        if not isinstance(state, PlannerState):
            raise TypeError("PlannerDraft строится из PlannerState")
        self._settings = settings
        self._base = state
        self._profile: Profile = state.profile
        self._tasks: dict[int, Task] = dict(state.tasks)  # активные и выполненные
        self._deleted: dict[int, Task] = {task.num: task for task in state.deleted}
        self._rules: dict[int, Rule] = dict(state.rules)
        self._events: dict[int, Event] = dict(state.events)
        self._schedule: Schedule | None = state.schedule
        self._new_schedule: Schedule | None = None  # версия, построенная в этом ходе
        self._dirty = False

    # чтение

    @property
    def settings(self) -> Settings:
        return self._settings

    @property
    def profile(self) -> Profile:
        return self._profile

    @property
    def tasks(self) -> Mapping[int, Task]:
        """Активные и выполненные задачи `{номер: Task}` (только чтение; живое представление)."""
        return MappingProxyType(self._tasks)

    @property
    def rules(self) -> Mapping[int, Rule]:
        return MappingProxyType(self._rules)

    @property
    def events(self) -> Mapping[int, Event]:
        return MappingProxyType(self._events)

    @property
    def schedule(self) -> Schedule | None:
        """Текущее расписание копии: прочитанное в начале хода либо построенное в этом ходе."""
        return self._schedule

    @property
    def loaded_schedule(self) -> Schedule | None:
        """Расписание, прочитанное в начале хода (до перестроений этого хода)."""
        return self._base.schedule

    def state(self) -> PlannerState:
        """Снимок текущих данных копии — неизменяемый `PlannerState` (для справки и проверок)."""
        return PlannerState(
            profile=self._profile,
            tasks=self._tasks,
            deleted=tuple(self._deleted.values()),
            rules=self._rules,
            events=self._events,
            schedule=self._schedule,
        )

    def task(self, num: int) -> Task | None:
        """Задача любого статуса (активная, выполненная, удалённая) или `None`."""
        return self._tasks.get(num) or self._deleted.get(num)

    def rule(self, num: int) -> Rule | None:
        return self._rules.get(num)

    def event(self, num: int) -> Event | None:
        return self._events.get(num)

    def active_count(self) -> int:
        return sum(1 for task in self._tasks.values() if task.status == "active")

    def find_tasks(self, *, status: str = "active", query: str | None = None, course: str | None = None) -> list[Task]:
        """Выборка для `list_tasks`: `status` — `active` | `done` | `deleted` | `all`; `course` — предмет без
        учёта регистра; `query` — поиск по названию (`search.search_tasks`: от лучших совпадений к худшим).

        Без `query` порядок — по сроку (без срока в конце), затем по номеру. Постраничность и размер ответа —
        забота `digest.task_rows`.
        """
        if status not in STATUS_FILTERS:
            raise _bad("status", f"допустимо одно из: {', '.join(STATUS_FILTERS)}; получено {status!r}")
        pool: list[Task] = []
        if status in ("active", "all"):
            pool += [task for task in self._tasks.values() if task.status == "active"]
        if status in ("done", "all"):
            pool += [task for task in self._tasks.values() if task.status == "done"]
        if status in ("deleted", "all"):
            pool += list(self._deleted.values())
        if course is not None:
            key = course_key(course)
            pool = [task for task in pool if course_key(task.course) == key]
        pool.sort(key=lambda task: task.num)
        if query is not None and query.strip():
            return search_tasks(
                pool, query, limit=max(len(pool), 1)
            )  # все совпадения: страницы режет `task_rows`, `total` честный
        far = dt.datetime.max.replace(tzinfo=dt.UTC)
        pool.sort(key=lambda task: (task.deadline is None, task.deadline or far, task.num))
        return pool

    def schedule_window(
        self,
        date_from: dt.date | None = None,
        date_to: dt.date | None = None,
        *,
        now: dt.datetime,
    ) -> ScheduleWindow:
        """Сессии текущего расписания за местные даты `date_from`…`date_to` включительно (для `get_schedule`).

        Без `date_from` — сегодня (по поясу профиля), без `date_to` — `SCHEDULE_DEFAULT_DAYS` суток от
        `date_from`. Не больше `SCHEDULE_MAX_DAYS` суток; `date_to` раньше `date_from` — ошибка.
        """
        now = require_utc("now", now)
        zone = self._profile.timezone
        for name, value in (("date_from", date_from), ("date_to", date_to)):
            if value is not None and (isinstance(value, dt.datetime) or not isinstance(value, dt.date)):
                raise ModelError(f"{name}: ожидалась дата без времени, получено {value!r}")
        start = date_from or local_date_of(now, zone)
        end = date_to or start + dt.timedelta(days=SCHEDULE_DEFAULT_DAYS - 1)
        if end < start:
            raise _bad("date_to", f"{end.isoformat()} раньше date_from {start.isoformat()}")
        if (end - start).days + 1 > SCHEDULE_MAX_DAYS:
            raise _bad(
                "date_to", f"за один вызов можно запросить не больше {SCHEDULE_MAX_DAYS} суток; запросите короче"
            )
        schedule = self._schedule
        active = {num for num, task in self._tasks.items() if task.status == "active"}
        sessions = ()
        if schedule is not None:
            sessions = tuple(
                item
                for item in schedule.items
                if item.task in active and start <= local_date_of(item.start, zone) <= end
            )
        return ScheduleWindow(
            date_from=start,
            date_to=end,
            timezone=zone,
            version=None if schedule is None else schedule.version,
            stale=self._dirty or self.outdated(now),
            sessions=sessions,
        )

    def missed_yesterday(self, now: dt.datetime) -> dict[int, int]:
        """Вчерашний план без отметки: `{задача: минуты}` по расписанию, **прочитанному в начале хода**.

        Берутся сессии, начавшиеся вчера по местному календарю, у задач, которые всё ещё активны: сделана
        работа или нет, копия не знает — пользователь отмечает прогресс (`log_progress`, `complete_task`).
        Перестроение этого хода вчерашних сессий уже не содержит, поэтому читается прежняя версия.
        """
        now = require_utc("now", now)
        schedule = self._base.schedule
        if schedule is None:
            return {}
        zone = self._profile.timezone
        today = local_date_of(now, zone)
        if schedule.turn_id is not None and local_date_of(schedule.built_at, zone) == today:
            return {}  # расписание сегодня уже перестраивал ход: о вчерашнем плане справка сказала тогда
        yesterday = today - dt.timedelta(days=1)
        minutes: dict[int, int] = {}
        for item in schedule.items:
            task = self._tasks.get(item.task)
            if task is None or task.status != "active" or local_date_of(item.start, zone) != yesterday:
                continue
            minutes[item.task] = minutes.get(item.task, 0) + int((item.end - item.start).total_seconds() // 60)
        return dict(sorted(minutes.items()))

    # признаки

    @property
    def rolled(self) -> bool:
        """Расписание начала хода построено сменой даты при открытии плана (`turn_id` пуст), а не ходом.

        Первый ход после этого перестраивает расписание сам: тогда вчерашний план без отметки попадёт в справку
        ровно один раз (см. `missed_yesterday`).
        """
        return self._base.schedule is not None and self._base.schedule.turn_id is None

    def day_changed(self, now: dt.datetime) -> bool:
        """Расписание построено в прошлые местные сутки и не помечено устаревшим: окно планирования пора сдвинуть."""
        schedule, zone = self._schedule, self._profile.timezone
        if schedule is None or self._profile.stale_reason is not None:
            return False
        return local_date_of(require_utc("now", now), zone) != local_date_of(schedule.built_at, zone)

    @property
    def dirty(self) -> bool:
        """После последней правки перестроения не было (`apply_solution` сбрасывает признак)."""
        return self._dirty

    @property
    def consistent(self) -> bool:
        """Копия согласована: после последней правки было завершённое перестроение."""
        return not self._dirty

    @property
    def changed(self) -> bool:
        """Что-то изменилось с начала хода: `commit()` вернёт не `None`."""
        return not self._diff().empty()

    def outdated(self, now: dt.datetime) -> bool:
        """Расписание устарело и в начале хода его надо перестроить.

        Да, если выставлен `stale_reason`; если расписание построено в других местных сутках (по поясу
        профиля) либо в другом поясе; если расписания нет, а активные задачи есть.
        """
        now = require_utc("now", now)
        profile, schedule = self._profile, self._schedule
        if profile.stale_reason is not None:
            return True
        if schedule is None:
            return any(task.status == "active" for task in self._tasks.values())
        if schedule.timezone != profile.timezone:
            return True
        return local_date_of(now, profile.timezone) != local_date_of(schedule.built_at, profile.timezone)

    def digest(
        self, now: dt.datetime, *, neutralize: Callable[[str], str] | None = None, max_bytes: int | None = None
    ) -> str:
        """Справка о состоянии для конца запроса (`digest.state_digest`) с вчерашним планом этой копии.

        Предел — `settings.digest_max_bytes`, нейтрализатор по умолчанию — `Neutralizer(settings.extra_control_tags)`
        (общий список служебных токенов плюс те, что задал оператор).
        """
        from .. import digest as _digest

        return _digest.state_digest(
            self.state(),
            now=now,
            max_bytes=self._settings.digest_max_bytes if max_bytes is None else max_bytes,
            neutralize=Neutralizer(self._settings.extra_control_tags) if neutralize is None else neutralize,
            missed_yesterday=self.missed_yesterday(now),
        )

    # внутренние проверки

    def _touch(self) -> None:
        """Правка, влияющая на решение: копия «грязная», если есть что перестраивать.

        Расписания нет и активных задач нет — перестраивать нечего (иначе первая же правка профиля нового
        пользователя создала бы пустую версию расписания).
        """
        if self._schedule is not None or any(task.status == "active" for task in self._tasks.values()):
            self._dirty = True

    def _listing(self, tasks: Mapping[int, Task] | None = None) -> str:
        pool = self._tasks if tasks is None else tasks
        return _ids_text(pool, "T") if pool else "задач пока нет"

    def _task_ref(self, num: Any, field: str = "id") -> Task:
        """Активная или выполненная задача; иначе — понятная ошибка с перечнем существующих."""
        check_int(field, num, 1)
        task = self._tasks.get(num)
        if task is not None:
            return task
        if num in self._deleted:
            raise DraftError(f"{_tid(num)} удалена; вернуть — restore_tasks", code="deleted_task", field=field)
        raise DraftError(f"задачи {_tid(num)} нет; есть: {self._listing()}", code="unknown_task", field=field)

    def _rule_ref(self, num: Any, field: str = "id") -> Rule:
        check_int(field, num, 1)
        rule = self._rules.get(num)
        if rule is None:
            have = _ids_text(self._rules, "R") if self._rules else "правил пока нет"
            raise DraftError(f"правила R{num} нет; есть: {have}", code="unknown_rule", field=field)
        return rule

    def _event_ref(self, num: Any, field: str = "id") -> Event:
        check_int(field, num, 1)
        event = self._events.get(num)
        if event is None:
            have = _ids_text(self._events, "E") if self._events else "занятого времени пока нет"
            raise DraftError(f"занятого времени E{num} нет; есть: {have}", code="unknown_event", field=field)
        return event

    def _next_id(self, counter: str, what: str) -> int:
        num = getattr(self._profile, counter)
        if num > ID_MAX:
            raise DraftError(
                f"исчерпан счётчик идентификаторов {what} (не больше {ID_MAX}); создать новое нельзя",
                code="id_exhausted",
            )
        return num

    def _check_capacity(self, *, active_add: int, total_add: int) -> None:
        """Лимиты числа задач: активных ≤ `max_tasks`, активных и выполненных вместе ≤ `max_tasks_total`."""
        limits = self._settings
        active = self.active_count()
        if active_add and active + active_add > limits.max_tasks:
            raise DraftError(
                f"достигнут предел {limits.max_tasks} активных задач: завершите (complete_task) или удалите "
                "(delete_tasks) ненужные",
                code="limit_tasks",
            )
        if total_add and len(self._tasks) + total_add > limits.max_tasks_total:
            raise DraftError(
                f"достигнут предел {limits.max_tasks_total} задач: предложите пользователю удалить старые "
                "выполненные (их баллы перестанут учитываться в формулах)",
                code="limit_tasks_total",
            )

    def _deps(self, after: Iterable[Any], *, owner: int | None, tasks: Mapping[int, Task]) -> tuple[int, ...]:
        """Предшественники: существующие активные или выполненные задачи, не сама задача, без повторов."""
        if isinstance(after, str | bytes) or not isinstance(after, Iterable):
            raise ModelError(f"after: ожидался список номеров, получено {after!r}")
        nums = sorted({check_int("after[]", item, 1, ID_MAX) for item in after})
        if len(nums) > MAX_AFTER:
            raise _bad("after", f"не больше {MAX_AFTER} предшественников, получено {len(nums)}")
        for dep in nums:
            if dep == owner:
                raise _bad("after", f"{_tid(dep)} не может зависеть от самой себя", "dependency_self")
            if dep not in tasks:
                if dep in self._deleted:
                    raise _bad(
                        "after",
                        f"{_tid(dep)} удалена; сначала верните её (restore_tasks) или уберите из after",
                        "deleted_task",
                    )
                raise _bad("after", f"задачи {_tid(dep)} нет; есть: {self._listing(tasks)}", "unknown_task")
        return tuple(nums)

    def _facts(self, task: Task, tasks: Mapping[int, Task]) -> TaskFacts:
        return TaskFacts(
            num=task.num,
            course=task.course,
            kind=task.kind,
            points=task.points,
            status=task.status,
            late_percent=task.late_percent,
            splittable=task.splittable,
            depends_on=tuple(dep for dep in task.depends_on if dep in tasks),  # ожидание неактивной задачи — не ребро
            remaining_min=task.remaining_min,
        )

    def _context(
        self,
        tasks: Mapping[int, Task] | None = None,
        rules: Mapping[int, Rule] | None = None,
        *,
        exclude_rule: int | None = None,
    ) -> LangContext:
        """Контекст проверки языка: активные и выполненные задачи; рёбра порядка — только между ними.

        Ребро, у которого хотя бы один конец неактивен (задача удалена или стёрта), в граф не входит: оно
        вернётся вместе с задачей при `restore_tasks`, и тогда цикл проверяется заново.
        """
        pool = self._tasks if tasks is None else tasks
        rule_pool = self._rules if rules is None else rules
        edges: list[tuple[int, int]] = []
        for rule in rule_pool.values():
            if rule.hard and rule.enabled and rule.num != exclude_rule:
                edges.extend(edge for edge in static_order_edges(rule.spec) if edge[0] in pool and edge[1] in pool)
        return LangContext(
            tasks=tuple(self._facts(task, pool) for task in pool.values()),
            order_edges=tuple(edges),
            grid_minutes=self._settings.grid_minutes,
            horizon_days=self._settings.horizon_days_max,  # от него зависит потолок `hours` в формулах
            timezone=self._profile.timezone,  # `pin` на несуществующее местное время (перевод часов) отклоняется
        )

    def _check_cycles(self, tasks: Mapping[int, Task], touching: set[int]) -> None:
        """Граф порядка (`depends_on` ∪ жёсткие включённые `order`) после правки не должен иметь цикла.

        `tasks` — задачи после правки; проверяются рёбра, касающиеся задач `touching`: прежнее состояние без
        циклов, значит цикл появиться может только через ребро, которое правка добавила или вернула в граф
        (новая зависимость, возврат в работу, восстановление). Ошибка называет цепочку.
        """
        edges = order_graph(self._context(tasks))
        for first, then in sorted({(a, b) for a, b in edges if a in touching or b in touching}):
            chain = find_order_cycle(edges, (first, then))
            if chain is not None:
                raise DraftError(
                    f"зависимость {_tid(first)} → {_tid(then)} замыкает цикл: {_chain_text(chain)}; зависимости задач "
                    "(after) и жёсткие правила order не должны образовывать цикл",
                    code="dependency_cycle",
                )

    def _titles(self) -> dict[int, str]:
        """Названия известных копии задач (в том числе удалённых) — для текста правил, который строит сервер."""
        return {num: task.title for num, task in {**self._deleted, **self._tasks}.items()}

    def _refresh_rule_texts(self, nums: set[int]) -> None:
        """Текст правил, ссылающихся на `nums`, строится заново: названия в нём не должны отставать от задач."""
        titles = self._titles()
        for number, rule in list(self._rules.items()):
            if referenced_tasks(rule.spec) & nums:
                text = rule_text(rule.spec, titles)
                if text != rule.text:
                    self._rules[number] = replace(rule, text=text)

    def _referencing(self, nums: set[int]) -> tuple[tuple[int, ...], tuple[str, ...]]:
        """Правила (все) и формулы БРС, ссылающиеся хотя бы на одну из `nums`."""
        rules = tuple(sorted(rule.num for rule in self._rules.values() if referenced_tasks(rule.spec) & nums))
        keys = tuple(
            key for key, entry in sorted(self._profile.grading.items()) if referenced_tasks(entry["formula"]) & nums
        )
        return rules, keys

    # профиль

    def set_timezone(self, timezone: str) -> TimezoneResult:
        """Пояс пользователя (источник `user` — сильнее всех). Сменился пояс при готовом расписании — оно
        устарело (`stale_reason = "timezone_changed"`), нужно перестроение; тот же пояс — только запоминается источник."""
        try:
            name = parse_timezone(timezone, "timezone")
        except ArgError as exc:
            raise DraftError(str(exc), code="bad_value", field=exc.field) from None
        profile = self._profile
        if name == profile.timezone and profile.timezone_source == "user":
            return TimezoneResult(timezone=name, changed=False)
        moved = name != profile.timezone
        stale = "timezone_changed" if moved and self._schedule is not None else profile.stale_reason
        self._profile = replace(profile, timezone=name, timezone_source="user", stale_reason=stale)
        if moved:
            self._touch()
        return TimezoneResult(timezone=name, changed=moved, source_changed=not moved)

    def set_grading(self, course: str | None, formula: Any = None, *, clear: bool = False) -> GradingResult:
        """Формула БРС предмета (`lang.check_formula` в границах предмета) либо её удаление (`clear=True`).

        `course=None` — формула для задач без предмета (ключ `""`). Формул не больше `max_courses`.
        """
        label = None if course is None else _label(clean_course, course, "course")
        key = course_key(label)
        grading = dict(self._profile.grading)
        warnings: tuple[str, ...] = ()
        if clear:
            if formula is not None:
                raise _bad("formula", "clear и formula вместе не передаются", "conflict")
            if key not in grading:
                raise DraftError(
                    f"формулы для предмета {label!r} нет; есть: {', '.join(entry['course'] or '(без предмета)' for entry in grading.values()) or 'формул нет'}",
                    code="unknown_formula",
                    field="course",
                )
            del grading[key]
        else:
            if formula is None:
                raise _bad("formula", "нужна формула (дерево БРС) либо clear=true", "missing")
            scope = Scope.of(label)
            ctx = self._context()
            canon = check_formula(formula, ctx, scope=scope)
            warnings = tuple(selector_warnings(canon, ctx, scope=scope))
            if key not in grading and len(grading) >= self._settings.max_courses:
                raise DraftError(
                    f"достигнут предел {self._settings.max_courses} предметов с формулами БРС: удалите ненужные (clear=true)",
                    code="limit_courses",
                )
            grading[key] = {"course": label or "", "formula": canon}
            try:  # сумма формул всех предметов тоже должна уместиться в 2^50 (поправка language-formulas/A2)
                grading_bounds(
                    grading,
                    self._tasks.values(),
                    grid_minutes=self._settings.grid_minutes,
                    horizon_days=self._settings.horizon_days_max,
                )
            except BoundsError as exc:
                where = f" ({exc.path})" if exc.path else ""
                raise DraftError(f"formula: {exc.message}{where}", code=exc.code, field="formula") from None
        updated = replace(self._profile, grading=grading)
        changed = updated.grading != self._profile.grading
        if changed:
            self._profile = updated
            self._touch()
        return GradingResult(key=key, course=label, changed=changed, cleared=clear, warnings=warnings)

    # фиксация

    def _diff(self) -> _Diff:
        base = self._base
        base_tasks = {**base.tasks, **{task.num: task for task in base.deleted}}
        tasks = tuple(
            task for num, task in sorted({**self._tasks, **self._deleted}.items()) if base_tasks.get(num) != task
        )
        base_rules = dict(base.rules)
        base_events = dict(base.events)
        return _Diff(
            tasks=tasks,
            rules_upsert=tuple(rule for num, rule in sorted(self._rules.items()) if base_rules.get(num) != rule),
            rules_delete=tuple(num for num in sorted(base_rules) if num not in self._rules),
            events_upsert=tuple(event for num, event in sorted(self._events.items()) if base_events.get(num) != event),
            events_delete=tuple(num for num in sorted(base_events) if num not in self._events),
            profile=self._profile != base.profile,
            schedule=self._new_schedule,
        )

    def commit(self) -> PlannerCommit | None:
        """Что записать вместе с ходом: ровно изменённое, либо `None`, если ничего не менялось.

        Строго по контракту хранилища: номера записываемых задач, правил, событий и версии
        меньше счётчиков профиля (счётчики растут вместе с созданием), у удалённой задачи есть `deleted_at`,
        версия расписания больше всех записанных. `base_revision` — ревизия, прочитанная в начале хода; хранилище
        само поднимет её на 1 (`profile.revision` оно игнорирует). Функция не меняет копию: можно звать повторно.
        """
        diff = self._diff()
        if diff.empty():
            return None
        return PlannerCommit(
            base_revision=self._base.profile.revision,
            profile=self._profile,
            tasks=diff.tasks,
            rules_upsert=diff.rules_upsert,
            rules_delete=diff.rules_delete,
            events_upsert=diff.events_upsert,
            events_delete=diff.events_delete,
            schedule=diff.schedule,
        )
