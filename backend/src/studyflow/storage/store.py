from __future__ import annotations

import json
import logging
import math
import re
from collections.abc import Callable, Mapping, Sequence
from dataclasses import replace
from datetime import UTC, datetime, timedelta
from typing import Any, Protocol
from zoneinfo import ZoneInfo, ZoneInfoNotFoundError

import asyncpg

from ..core.config import Settings
from .models import (
    AttachmentData,
    Context,
    CtxRow,
    ImageRef,
    Page,
    StoredMessage,
    StoredTurn,
    TurnRecord,
    content_image_ids,
    content_text,
)
from ..planner.limits import DELETED_KEEP_DAYS, TIMEZONE_NAME_MAX, TIMEZONE_SOURCES
from ..planner.model import (
    Event,
    PlanInfo,
    PlannerCommit,
    PlannerState,
    Profile,
    Rule,
    Schedule,
    ScheduleItem,
    Task,
    default_profile,
)

log = logging.getLogger(__name__)


# исключения


class PlannerConflict(Exception):
    """Данные планировщика изменились после чтения: `base_revision` фиксации не равна текущей `revision`.

    Ход сохранить нельзя, и повторять запись бессмысленно (ревизия сама не вернётся): ход завершается
    `error` + `storage_failed`. Текст сообщения — только числа, без данных пользователя.
    """

    def __init__(self, expected: int, actual: int) -> None:
        super().__init__(f"ревизия данных планировщика изменилась: ожидалась {expected}, в хранилище {actual}")
        self.expected = expected
        self.actual = actual


class PlannerCommitError(ValueError):
    """Фиксация не принята до записи: нарушены инварианты данных. Повторять её бессмысленно.

    Примеры: счётчик идентификаторов уменьшился или номер не выдан счётчиком (идентификаторы не
    переиспользуются), удалённая задача без момента удаления, трасса не из JSON-значений. В тексте — номера
    и названия полей, но не значения из данных пользователя.
    """


# контракт


class Store(Protocol):
    async def latest_page(self, user_id: str, limit: int) -> Page: ...
    async def history_page(self, user_id: str, before_id: int, limit: int) -> Page: ...
    async def commit_turn(self, record: TurnRecord) -> list[StoredMessage]: ...
    async def find_turn_by_client_id(self, user_id: str, client_msg_id: str) -> StoredTurn | None: ...
    async def get_attachment(self, user_id: str, attachment_id: str) -> AttachmentData | None: ...
    async def load_context(self, user_id: str, max_rows: int) -> Context: ...
    async def set_window_start(self, user_id: str, message_id: int) -> None: ...
    async def clear_chat(self, user_id: str) -> None: ...
    async def load_images(self, user_id: str, ids: list[str]) -> dict[str, AttachmentData]: ...
    async def load_planner(self, user_id: str, *, with_problem: bool = False) -> PlannerState: ...
    async def commit_planner(self, user_id: str, commit: PlannerCommit) -> None: ...
    async def plan_info(self, user_id: str) -> PlanInfo: ...
    async def set_timezone(self, user_id: str, tz: str, source: str) -> bool: ...
    async def task_notes(self, user_id: str) -> dict[int, str]: ...
    async def set_task_note(self, user_id: str, num: int, note: str | None) -> bool: ...
    async def ping(self) -> bool: ...
    async def close(self) -> None: ...


def describe_error(exc: BaseException) -> str:
    """Тип исключения и `sqlstate` (у ошибок БД) — для журнала вместо текста исключения.

    Текст исключения несёт значения (`KeyError: 'Физика'`, у asyncpg — строку, нарушившую ограничение).
    Кадры стека к этому добавляет вызывающий: `traceback.format_tb(exc.__traceback__)`.
    """
    state = getattr(exc, "sqlstate", None)
    return f"{type(exc).__name__} sqlstate={state}" if state else type(exc).__name__


def _redact(exc: asyncpg.PostgresError) -> None:
    """Убрать из ошибки БД всё, кроме сообщения: DETAIL и CONTEXT содержат данные пользователя."""
    for name in ("detail", "hint", "context", "internal_query"):
        if getattr(exc, name, None) is not None:
            setattr(exc, name, None)


# очистка строк и проверка фиксации (общие для обеих реализаций)

# Символы, которые не записать: NUL не принимают ни jsonb, ни text; одиночный суррогат не кодируется в UTF-8.
_UNSTORABLE = re.compile("[\x00\ud800-\udfff]")


class _Scrubber:
    """Обходит строки и JSON-значения, убирает NUL и одиночные суррогаты; считает изменённые строки.

    Возвращает тот же объект, если менять нечего, поэтому большие деревья (условие решателя, трасса)
    не копируются зря. Не-JSON-значение (не строка, не число, не контейнер) — `PlannerCommitError`.
    """

    def __init__(self) -> None:
        self.changed = 0

    def text(self, value: str) -> str:
        if _UNSTORABLE.search(value) is None:
            return value
        self.changed += 1
        return _UNSTORABLE.sub("", value)

    def opt(self, value: str | None) -> str | None:
        return None if value is None else self.text(value)

    def json(self, value: Any) -> Any:
        if isinstance(value, str):
            return self.text(value)
        if value is None or isinstance(value, bool | int):
            return value
        if isinstance(value, float):
            if not math.isfinite(value):
                raise PlannerCommitError("в JSON недопустимы NaN и бесконечности")
            return value
        if isinstance(value, Mapping):
            items = []
            same = True
            for key, item in value.items():
                if not isinstance(key, str):
                    raise PlannerCommitError("ключ JSON-объекта должен быть строкой")
                new_key, new_item = self.text(key), self.json(item)
                same = same and new_key is key and new_item is item
                items.append((new_key, new_item))
            return value if same else dict(items)
        if isinstance(value, list | tuple):
            out = [self.json(item) for item in value]
            same = all(new is old for new, old in zip(out, value, strict=True))
            return value if same and isinstance(value, list) else out
        raise PlannerCommitError(f"значение типа {type(value).__name__} не является JSON-значением")


def scrub_trace(trace: Sequence[Mapping[str, Any]] | None) -> tuple[list[Any] | None, int]:
    """Трасса хода для записи: `(список сообщений | None, число очищенных строк)`.

    Пустая трасса хранится как `NULL`: «инструментов не было». Все строки на любой глубине (значения и
    ключи) очищаются от NUL и одиночных суррогатов; элементы — JSON-объекты.
    """
    if trace is None:
        return None, 0
    if isinstance(trace, str | bytes | Mapping) or not isinstance(trace, Sequence):
        raise PlannerCommitError("трасса должна быть списком сообщений")
    if len(trace) == 0:
        return None, 0
    scrubber = _Scrubber()
    out = scrubber.json(list(trace))
    if not all(isinstance(message, Mapping) for message in out):
        raise PlannerCommitError("каждое сообщение трассы должно быть JSON-объектом")
    return out, scrubber.changed


def _scrub_task(task: Task, s: _Scrubber) -> Task:
    title, course, kind = s.text(task.title), s.opt(task.course), s.opt(task.kind)
    if title is task.title and course is task.course and kind is task.kind:
        return task
    if not title.strip():
        raise PlannerCommitError(f"T{task.num}: название пусто после очистки недопустимых символов")
    return replace(task, title=title, course=course, kind=kind)


def _scrub_event(event: Event, s: _Scrubber) -> Event:
    title = s.text(event.title)
    if title is event.title:
        return event
    if not title.strip():
        raise PlannerCommitError(f"E{event.num}: название пусто после очистки недопустимых символов")
    return replace(event, title=title)


def _scrub_rule(rule: Rule, s: _Scrubber) -> Rule:
    spec, text = s.json(rule.spec), s.text(rule.text)
    return rule if spec is rule.spec and text is rule.text else replace(rule, spec=spec, text=text)


def _scrub_profile(profile: Profile, s: _Scrubber) -> Profile:
    timezone, grading = s.text(profile.timezone), s.json(profile.grading)
    if timezone is profile.timezone and grading is profile.grading:
        return profile
    if not timezone.strip():
        raise PlannerCommitError("пояс пуст после очистки недопустимых символов")
    return replace(profile, timezone=timezone, grading=grading)


def _scrub_schedule(schedule: Schedule, s: _Scrubber) -> Schedule:
    timezone, input_hash, turn_id = s.text(schedule.timezone), s.text(schedule.input_hash), s.opt(schedule.turn_id)
    report, solver = s.json(schedule.report), s.json(schedule.solver)
    problem = None if schedule.problem is None else s.json(schedule.problem)
    if (
        timezone is schedule.timezone
        and input_hash is schedule.input_hash
        and turn_id is schedule.turn_id
        and report is schedule.report
        and solver is schedule.solver
        and problem is schedule.problem
    ):
        return schedule
    return replace(
        schedule, timezone=timezone, input_hash=input_hash, turn_id=turn_id, report=report, solver=solver, problem=problem
    )


def scrub_commit(commit: PlannerCommit) -> tuple[PlannerCommit, int]:
    """Правки планировщика для записи: `(правки без недопустимых символов, число очищенных строк)`.

    Объекты неизменяемы, поэтому изменённые строятся заново (и заново проходят проверку формы);
    если строка после очистки стала пустой там, где пустой быть не может, — `PlannerCommitError`.
    """
    s = _Scrubber()
    profile = _scrub_profile(commit.profile, s)
    tasks = tuple(_scrub_task(task, s) for task in commit.tasks)
    rules = tuple(_scrub_rule(rule, s) for rule in commit.rules_upsert)
    events = tuple(_scrub_event(event, s) for event in commit.events_upsert)
    schedule = None if commit.schedule is None else _scrub_schedule(commit.schedule, s)
    if s.changed == 0:
        return commit, 0
    return replace(commit, profile=profile, tasks=tasks, rules_upsert=rules, events_upsert=events, schedule=schedule), s.changed


# Счётчики идентификаторов профиля: «следующий номер»; только растут.
COUNTERS = ("next_task", "next_rule", "next_event", "next_version")


def prepare_commit(commit: PlannerCommit) -> tuple[PlannerCommit, int]:
    """Правки к записи: очистка строк и проверки, которым не нужны данные из хранилища.

    Возвращает `(правки, число очищенных строк)`; нарушение — `PlannerCommitError`, до начала записи.
    Номер всего, что записывается (задача, правило, событие, версия расписания), должен быть выдан счётчиком
    нового профиля (`номер < next_*`): так номер удалённой задачи не достаётся новой. Имя пояса профиля —
    существующее: непригодное отравило бы каждый следующий ход пользователя, его читают все расчёты.
    """
    commit, cleaned = scrub_commit(commit)
    profile = commit.profile
    try:
        validate_timezone(profile.timezone, profile.timezone_source)
    except ValueError:
        raise PlannerCommitError("пояс профиля — не имя часового пояса IANA") from None
    for task in commit.tasks:
        if task.num >= profile.next_task:
            raise PlannerCommitError(f"T{task.num}: номер не выдан счётчиком next_task={profile.next_task}")
        if task.status == "deleted" and task.deleted_at is None:
            raise PlannerCommitError(f"T{task.num}: у удалённой задачи нет момента удаления")
    for rule in commit.rules_upsert:
        if rule.num >= profile.next_rule:
            raise PlannerCommitError(f"R{rule.num}: номер не выдан счётчиком next_rule={profile.next_rule}")
    for event in commit.events_upsert:
        if event.num >= profile.next_event:
            raise PlannerCommitError(f"E{event.num}: номер не выдан счётчиком next_event={profile.next_event}")
    if commit.schedule is not None and commit.schedule.version >= profile.next_version:
        raise PlannerCommitError(
            f"версия {commit.schedule.version}: номер не выдан счётчиком next_version={profile.next_version}"
        )
    return commit, cleaned


def check_commit(counters: Mapping[str, int], commit: PlannerCommit, *, last_version: int | None) -> None:
    """Проверки против записанного (после `prepare_commit`): счётчики не уменьшаются, версия расписания растёт.

    `counters` — счётчики, записанные сейчас у пользователя; `last_version` — наибольшая записанная версия
    расписания (`None` — версий нет). Нарушение — `PlannerCommitError` (ошибка рабочей копии, а не данных).
    """
    for name in COUNTERS:
        if getattr(commit.profile, name) < counters[name]:
            raise PlannerCommitError(f"счётчик {name} уменьшился: идентификаторы не переиспользуются")
    if commit.schedule is not None and last_version is not None and commit.schedule.version <= last_version:
        raise PlannerCommitError(f"версия {commit.schedule.version} не больше записанной {last_version}")


# часовой пояс

_SOURCE_RANK = {name: rank for rank, name in enumerate(TIMEZONE_SOURCES)}  # default < browser < user


def validate_timezone(tz: str, source: str) -> None:
    """Имя пояса — существующее имя IANA не длиннее 64 символов, источник — известный; иначе `ValueError`."""
    if source not in _SOURCE_RANK:
        raise ValueError(f"неизвестный источник пояса; допустимо одно из {', '.join(TIMEZONE_SOURCES)}")
    if not isinstance(tz, str) or not 0 < len(tz) <= TIMEZONE_NAME_MAX:
        raise ValueError(f"имя пояса должно быть строкой длиной 1…{TIMEZONE_NAME_MAX}")
    try:
        ZoneInfo(tz)
    except (ZoneInfoNotFoundError, ValueError, OSError):
        raise ValueError("неизвестный часовой пояс") from None


def timezone_decision(current_tz: str, current_source: str, tz: str, source: str) -> tuple[bool, bool]:
    """`(записывать ли, изменился ли сам пояс)`.

    Более слабый источник не перезаписывает более сильный (default < browser < user); тот же пояс с тем же
    источником — ничего не меняется. Тот же пояс от более сильного источника записывается (запоминаем
    источник), но пояс при этом не изменился, и расписание устаревшим не становится.
    """
    if _SOURCE_RANK[source] < _SOURCE_RANK[current_source]:
        return False, False
    if tz == current_tz and source == current_source:
        return False, False
    return True, tz != current_tz


def _utc_now() -> datetime:
    return datetime.now(UTC)


def deleted_cutoff(now: datetime) -> datetime:
    """Граница хранения мягко удалённых задач: удалённые раньше неё не возвращаются и стираются."""
    return now - timedelta(days=DELETED_KEEP_DAYS)


# отображение «БД ↔ модель»

_TASK_COLUMNS = (
    "num", "title", "course", "kind", "duration_min", "done_min", "deadline", "late_allowed", "late_percent",
    "not_before", "points", "priority", "splittable", "min_session_min", "max_session_min", "depends_on",
    "status", "completed_at", "deleted_at", "created_at",
)  # fmt: skip
_RULE_COLUMNS = ("num", "spec", "hard", "weight", "enabled", "text")
_EVENT_COLUMNS = ("num", "title", "time_from", "time_to", "weekdays", "date", "valid_from", "valid_to", "priority", "skip_dates")
_PROFILE_COLUMNS = (
    "revision", "timezone", "timezone_source", "grading",
    "next_task", "next_rule", "next_event", "next_version", "stale_reason",
)  # fmt: skip
_SCHEDULE_COLUMNS = (
    "version", "turn_id", "built_at", "timezone", "horizon_start", "horizon_end", "items", "report", "solver",
    "problem", "input_hash",
)  # fmt: skip


def _upsert_sql(table: str, columns: Sequence[str]) -> str:
    """`INSERT … ON CONFLICT (user_id, num) DO UPDATE`: строка меняется, только если что-то изменилось."""
    names = ", ".join(columns)
    marks = ", ".join(f"${i}" for i in range(2, len(columns) + 2))
    sets = ", ".join(f"{c} = EXCLUDED.{c}" for c in columns[1:])
    old = ", ".join(f"{table}.{c}" for c in columns[1:])
    new = ", ".join(f"EXCLUDED.{c}" for c in columns[1:])
    return (
        f"INSERT INTO {table} (user_id, {names}) VALUES ($1, {marks}) "
        f"ON CONFLICT (user_id, num) DO UPDATE SET {sets} WHERE ({old}) IS DISTINCT FROM ({new})"
    )


_UPSERT_TASK = _upsert_sql("tasks", _TASK_COLUMNS)
_UPSERT_RULE = _upsert_sql("rules", _RULE_COLUMNS)
_UPSERT_EVENT = _upsert_sql("events", _EVENT_COLUMNS)
_SELECT_TASKS = f"SELECT {', '.join(_TASK_COLUMNS)} FROM tasks"
_SELECT_PROFILE = f"SELECT {', '.join(_PROFILE_COLUMNS)} FROM planners WHERE user_id = $1"


def _task_args(user_id: str, t: Task) -> tuple[Any, ...]:
    return (
        user_id, t.num, t.title, t.course, t.kind, t.duration_min, t.done_min, t.deadline, t.late_allowed,
        t.late_percent, t.not_before, t.points, t.priority, t.splittable, t.min_session_min, t.max_session_min,
        list(t.depends_on), t.status, t.completed_at, t.deleted_at, t.created_at,
    )  # fmt: skip


def _task_from_row(r: Mapping[str, Any]) -> Task:
    return Task(**{c: (tuple(r[c]) if c == "depends_on" else r[c]) for c in _TASK_COLUMNS})


def _rule_args(user_id: str, r: Rule) -> tuple[Any, ...]:
    return (user_id, r.num, r.spec, r.hard, r.weight, r.enabled, r.text)


def _rule_from_row(r: Mapping[str, Any]) -> Rule:
    return Rule(**{c: r[c] for c in _RULE_COLUMNS})


def _event_args(user_id: str, e: Event) -> tuple[Any, ...]:
    weekdays = None if e.weekdays is None else list(e.weekdays)
    return (user_id, e.num, e.title, e.time_from, e.time_to, weekdays, e.date, e.valid_from, e.valid_to, e.priority, list(e.skip_dates))


def _event_from_row(r: Mapping[str, Any]) -> Event:
    fields = {c: r[c] for c in _EVENT_COLUMNS}
    fields["weekdays"] = None if fields["weekdays"] is None else tuple(fields["weekdays"])
    fields["skip_dates"] = tuple(fields["skip_dates"])
    return Event(**fields)


def _profile_from_row(r: Mapping[str, Any]) -> Profile:
    return Profile(**{c: r[c] for c in _PROFILE_COLUMNS})


def _schedule_from_row(r: Mapping[str, Any]) -> Schedule:
    fields = {c: r[c] for c in _SCHEDULE_COLUMNS}
    fields["items"] = tuple(ScheduleItem.from_json(item) for item in fields["items"])
    return Schedule(**fields)


def _schedule_args(user_id: str, s: Schedule) -> tuple[Any, ...]:
    return (
        user_id, s.version, s.turn_id, s.built_at, s.timezone, s.horizon_start, s.horizon_end,
        [item.to_json() for item in s.items], s.report, s.solver, s.problem, s.input_hash,
    )  # fmt: skip


def _dumps(value) -> str:
    return json.dumps(value, ensure_ascii=False)


async def _init_connection(conn: asyncpg.Connection) -> None:
    # asyncpg отдаёт json/jsonb строками, пока не зарегистрирован кодек.
    for kind in ("jsonb", "json"):
        await conn.set_type_codec(kind, encoder=_dumps, decoder=json.loads, schema="pg_catalog")


_MESSAGES = """
SELECT m.id, m.turn_id, m.role, m.content, m.created_at, t.client_msg_id, t.status
FROM messages m
JOIN turns t ON t.id = m.turn_id
JOIN chats c ON c.id = m.chat_id
"""


class PgStore:
    """`settings` даёт планировщику пояс по умолчанию (`app_timezone`),
    число хранимых версий расписания (`schedule_keep_versions`) и предел удалённых задач в
    `load_planner` (`max_tasks`); без него — `Settings()`. `clock` — источник «сейчас» для срока хранения
    удалённых задач (подменяется в тестах)."""

    def __init__(
        self,
        pool: asyncpg.Pool,
        *,
        settings: Settings | None = None,
        clock: Callable[[], datetime] | None = None,
    ) -> None:
        self.pool = pool
        cfg = settings or Settings()
        self._default_timezone = cfg.app_timezone
        self._keep_versions = cfg.schedule_keep_versions
        self._max_deleted = cfg.max_tasks
        self._clock = clock or _utc_now

    @classmethod
    async def connect(
        cls,
        dsn: str,
        *,
        max_size: int = 6,
        settings: Settings | None = None,
        clock: Callable[[], datetime] | None = None,
    ) -> PgStore:
        pool = await asyncpg.create_pool(
            dsn, min_size=1, max_size=max_size, command_timeout=15, init=_init_connection
        )
        return cls(pool, settings=settings, clock=clock)

    async def close(self) -> None:
        await self.pool.close()

    async def ping(self) -> bool:
        try:
            async with self.pool.acquire(timeout=3) as conn:
                return await conn.fetchval("SELECT 1") == 1
        except Exception:
            return False

    # чтение истории

    async def latest_page(self, user_id: str, limit: int) -> Page:
        async with self.pool.acquire() as conn:
            rows = await conn.fetch(
                _MESSAGES
                + " WHERE c.user_id = $1 AND c.archived_at IS NULL AND m.role IN ('user', 'assistant')"
                " ORDER BY m.id DESC LIMIT $2",
                user_id,
                limit + 1,
            )
            return await self._page(conn, rows, limit)

    async def history_page(self, user_id: str, before_id: int, limit: int) -> Page:
        async with self.pool.acquire() as conn:
            rows = await conn.fetch(
                _MESSAGES
                + " WHERE c.user_id = $1 AND c.archived_at IS NULL AND m.role IN ('user', 'assistant')"
                " AND m.id < $2 ORDER BY m.id DESC LIMIT $3",
                user_id,
                before_id,
                limit + 1,
            )
            return await self._page(conn, rows, limit)

    async def _page(self, conn: asyncpg.Connection, rows: list[asyncpg.Record], limit: int) -> Page:
        has_more = len(rows) > limit
        return Page(await self._messages(conn, list(reversed(rows[:limit]))), has_more)

    @staticmethod
    async def _messages(conn: asyncpg.Connection, rows: list[asyncpg.Record]) -> list[StoredMessage]:
        wanted = sorted({i for r in rows if r["role"] == "user" for i in content_image_ids(r["content"])})
        sizes: dict[str, ImageRef] = {}
        if wanted:
            found = await conn.fetch("SELECT id, width, height FROM attachments WHERE id = ANY($1::uuid[])", wanted)
            sizes = {str(f["id"]): ImageRef(str(f["id"]), f["width"], f["height"]) for f in found}
        out: list[StoredMessage] = []
        for r in rows:
            is_user = r["role"] == "user"
            out.append(
                StoredMessage(
                    id=r["id"],
                    turn_id=str(r["turn_id"]),
                    role=r["role"],
                    content=r["content"],
                    created_at=r["created_at"],
                    client_msg_id=str(r["client_msg_id"]) if is_user else None,
                    status=None if is_user else r["status"],
                    images=tuple(sizes[i] for i in content_image_ids(r["content"]) if i in sizes) if is_user else (),
                )
            )
        return out

    # запись хода

    async def commit_turn(self, record: TurnRecord) -> list[StoredMessage]:
        """Записать ход одной транзакцией. Повторная запись того же `turn_id` возвращает записанное.

        Порядок: чат → ход (вместе с трассой; конфликт по `turn_id` — повтор, возвращается записанное, ревизия
        не сравнивается и правки не применяются) → правки планировщика (`SELECT … FOR UPDATE`, сравнение с
        `base_revision`, `PlannerConflict`) → картинки → сообщения. Любое исключение откатывает всё.
        """
        trace, cleaned = scrub_trace(record.trace)
        commit, cleaned_commit = (None, 0) if record.planner is None else prepare_commit(record.planner)
        if cleaned or cleaned_commit:
            log.warning("ход %s: из трассы и правок убрано недопустимых строк: %d", record.turn_id, cleaned + cleaned_commit)
        try:
            return await self._commit_turn(record, trace, commit)
        except asyncpg.PostgresError as exc:
            _redact(exc)
            raise

    async def _commit_turn(
        self, record: TurnRecord, trace: list[Any] | None, commit: PlannerCommit | None
    ) -> list[StoredMessage]:
        async with self.pool.acquire() as conn, conn.transaction():
            chat_id = await conn.fetchval(
                "INSERT INTO chats (user_id) VALUES ($1) "
                "ON CONFLICT (user_id) WHERE archived_at IS NULL DO UPDATE SET user_id = EXCLUDED.user_id "
                "RETURNING id",
                record.user_id,
            )
            created = await conn.fetchval(
                "INSERT INTO turns (id, chat_id, client_msg_id, status, model, usage, trace) "
                "VALUES ($1, $2, $3, $4, $5, $6, $7) ON CONFLICT (id) DO NOTHING RETURNING id",
                record.turn_id,
                chat_id,
                record.client_msg_id,
                record.status,
                record.model,
                record.usage,
                trace,
            )
            if created is None:  # этот ход уже записан раньше
                rows = await conn.fetch(_MESSAGES + " WHERE m.turn_id = $1 ORDER BY m.id", record.turn_id)
                return await self._messages(conn, rows)
            if commit is not None:
                await self._apply_planner(conn, record.user_id, commit)
            for image in record.images:
                await conn.execute(
                    "INSERT INTO attachments (id, chat_id, turn_id, mime, width, height, data) "
                    "VALUES ($1, $2, $3, $4, $5, $6, $7)",
                    image.id,
                    chat_id,
                    record.turn_id,
                    image.mime,
                    image.width,
                    image.height,
                    image.data,
                )
            ids = []
            for role, content in (("user", record.user_content), ("assistant", record.assistant_text)):
                ids.append(
                    await conn.fetchrow(
                        "INSERT INTO messages (chat_id, turn_id, role, content) VALUES ($1, $2, $3, $4) "
                        "RETURNING id, created_at",
                        chat_id,
                        record.turn_id,
                        role,
                        content,
                    )
                )
        user_row, assistant_row = ids
        return [
            StoredMessage(
                id=user_row["id"],
                turn_id=record.turn_id,
                role="user",
                content=record.user_content,
                created_at=user_row["created_at"],
                client_msg_id=record.client_msg_id,
                images=tuple(i.ref() for i in record.images),
            ),
            StoredMessage(
                id=assistant_row["id"],
                turn_id=record.turn_id,
                role="assistant",
                content=record.assistant_text,
                created_at=assistant_row["created_at"],
                status=record.status,
            ),
        ]

    async def commit_planner(self, user_id: str, commit: PlannerCommit) -> None:
        """Записать правки планировщика вне хода (смена даты при открытии плана); проверки — как в ходе."""
        commit, _ = prepare_commit(commit)
        try:
            async with self.pool.acquire() as conn, conn.transaction():
                await self._apply_planner(conn, user_id, commit)
        except asyncpg.PostgresError as exc:
            _redact(exc)
            raise

    async def _apply_planner(self, conn: asyncpg.Connection, user_id: str, commit: PlannerCommit) -> None:
        """Правки планировщика в транзакции хода: проверка ревизии, запись, срок хранения, `revision + 1`."""
        profile = commit.profile
        # Строка профиля есть всегда: у нового пользователя она появляется здесь (ревизия 0), а ниже
        # получает значения из `commit.profile` и `revision = base_revision + 1`.
        await conn.execute(
            "INSERT INTO planners (user_id, timezone, timezone_source) VALUES ($1, $2, $3) "
            "ON CONFLICT (user_id) DO NOTHING",
            user_id,
            profile.timezone,
            profile.timezone_source,
        )
        current = await conn.fetchrow(
            "SELECT revision, next_task, next_rule, next_event, next_version FROM planners "
            "WHERE user_id = $1 FOR UPDATE",
            user_id,
        )
        if current["revision"] != commit.base_revision:
            raise PlannerConflict(commit.base_revision, current["revision"])
        last_version = await conn.fetchval("SELECT max(version) FROM schedules WHERE user_id = $1", user_id)
        check_commit(current, commit, last_version=last_version)

        if commit.tasks:
            await conn.executemany(_UPSERT_TASK, [_task_args(user_id, t) for t in commit.tasks])
        if commit.rules_upsert:
            await conn.executemany(_UPSERT_RULE, [_rule_args(user_id, r) for r in commit.rules_upsert])
        if commit.rules_delete:
            await conn.execute(
                "DELETE FROM rules WHERE user_id = $1 AND num = ANY($2::int[])", user_id, list(commit.rules_delete)
            )
        if commit.events_upsert:
            await conn.executemany(_UPSERT_EVENT, [_event_args(user_id, e) for e in commit.events_upsert])
        if commit.events_delete:
            await conn.execute(
                "DELETE FROM events WHERE user_id = $1 AND num = ANY($2::int[])", user_id, list(commit.events_delete)
            )
        if commit.schedule is not None:
            await conn.execute(
                "INSERT INTO schedules (user_id, version, turn_id, built_at, timezone, horizon_start, horizon_end, "
                "items, report, solver, problem, input_hash) VALUES ($1, $2, $3, $4, $5, $6, $7, $8, $9, $10, $11, $12)",
                *_schedule_args(user_id, commit.schedule),
            )
            await conn.execute(
                "DELETE FROM schedules WHERE user_id = $1 AND version NOT IN "
                "(SELECT version FROM schedules WHERE user_id = $1 ORDER BY version DESC LIMIT $2)",
                user_id,
                self._keep_versions,
            )
        # окончательно стираются задачи, удалённые больше 30 дней назад (в том числе записанные этой же фиксацией)
        await conn.execute(
            "DELETE FROM tasks WHERE user_id = $1 AND status = 'deleted' AND deleted_at < $2",
            user_id,
            deleted_cutoff(self._clock()),
        )
        await conn.execute(
            "UPDATE planners SET revision = $2, timezone = $3, timezone_source = $4, "
            "grading = $5, next_task = $6, next_rule = $7, next_event = $8, "
            "next_version = $9, stale_reason = $10 WHERE user_id = $1",
            user_id,
            commit.base_revision + 1,
            profile.timezone,
            profile.timezone_source,
            profile.grading,
            profile.next_task,
            profile.next_rule,
            profile.next_event,
            profile.next_version,
            profile.stale_reason,
        )

    async def find_turn_by_client_id(self, user_id: str, client_msg_id: str) -> StoredTurn | None:
        async with self.pool.acquire() as conn:
            row = await conn.fetchrow(
                "SELECT t.id, t.client_msg_id, t.status, m.content FROM turns t "
                "JOIN chats c ON c.id = t.chat_id "
                "JOIN messages m ON m.turn_id = t.id AND m.role = 'user' "
                "WHERE c.user_id = $1 AND c.archived_at IS NULL AND t.client_msg_id = $2",
                user_id,
                client_msg_id,
            )
            if row is None:
                return None
            wanted = content_image_ids(row["content"])
            sizes: dict[str, ImageRef] = {}
            if wanted:
                found = await conn.fetch(
                    "SELECT id, width, height FROM attachments WHERE id = ANY($1::uuid[])", wanted
                )
                sizes = {str(f["id"]): ImageRef(str(f["id"]), f["width"], f["height"]) for f in found}
            return StoredTurn(
                turn_id=str(row["id"]),
                client_msg_id=str(row["client_msg_id"]),
                status=row["status"],
                user_text=content_text(row["content"]),
                images=tuple(sizes[i] for i in wanted if i in sizes),
            )

    # вложения

    async def get_attachment(self, user_id: str, attachment_id: str) -> AttachmentData | None:
        async with self.pool.acquire() as conn:
            row = await conn.fetchrow(
                "SELECT a.mime, a.data FROM attachments a JOIN chats c ON c.id = a.chat_id "
                "WHERE a.id = $1 AND c.user_id = $2",
                attachment_id,
                user_id,
            )
        return AttachmentData(row["mime"], bytes(row["data"])) if row else None

    async def load_images(self, user_id: str, ids: list[str]) -> dict[str, AttachmentData]:
        if not ids:
            return {}
        async with self.pool.acquire() as conn:
            rows = await conn.fetch(
                "SELECT a.id, a.mime, a.data FROM attachments a JOIN chats c ON c.id = a.chat_id "
                "WHERE c.user_id = $1 AND a.id = ANY($2::uuid[])",
                user_id,
                ids,
            )
        return {str(r["id"]): AttachmentData(r["mime"], bytes(r["data"])) for r in rows}

    # контекст для модели

    async def load_context(self, user_id: str, max_rows: int) -> Context:
        async with self.pool.acquire() as conn:
            chat = await conn.fetchrow(
                "SELECT id, window_start FROM chats WHERE user_id = $1 AND archived_at IS NULL", user_id
            )
            if chat is None:
                return Context(None, [])
            # Трасса хода нужна только строке ассистента: у строки пользователя того же хода она была бы дублем.
            rows = await conn.fetch(
                "SELECT m.id, m.role, m.content, CASE WHEN m.role = 'assistant' THEN t.trace END AS trace "
                "FROM messages m JOIN turns t ON t.id = m.turn_id "
                "WHERE m.chat_id = $1 AND m.id >= $2 ORDER BY m.id DESC LIMIT $3",
                chat["id"],
                chat["window_start"] or 0,
                max_rows,
            )
        return Context(
            chat["window_start"], [CtxRow(r["id"], r["role"], r["content"], r["trace"]) for r in reversed(rows)]
        )

    async def set_window_start(self, user_id: str, message_id: int) -> None:
        async with self.pool.acquire() as conn:
            await conn.execute(
                "UPDATE chats SET window_start = $2 WHERE user_id = $1 AND archived_at IS NULL",
                user_id,
                message_id,
            )

    async def clear_chat(self, user_id: str) -> None:
        """Удалить активный чат: ходы, сообщения и вложения уходят каскадом. Данные планировщика не трогаются
        (`schedules.turn_id` без внешнего ключа: версия расписания переживает чат)."""
        async with self.pool.acquire() as conn:
            await conn.execute("DELETE FROM chats WHERE user_id = $1 AND archived_at IS NULL", user_id)

    # планировщик

    def _default_profile(self) -> Profile:
        return default_profile(self._default_timezone)

    async def load_planner(self, user_id: str, *, with_problem: bool = False) -> PlannerState:
        """Состояние планировщика пользователя одним согласованным чтением (`REPEATABLE READ, READ ONLY`).

        Задачи — активные и выполненные; удалённые — не старше 30 дней, не больше `max_tasks` последних,
        по убыванию `(deleted_at, num)`; расписание — последняя версия, **без** `problem` (оно до сотен КиБ и нужно
        только для воспроизведения; `with_problem=True` читает и его). Пользователь без строки получает
        состояние по умолчанию.
        """
        cutoff = deleted_cutoff(self._clock())
        async with self.pool.acquire() as conn, conn.transaction(isolation="repeatable_read", readonly=True):
            profile_row = await conn.fetchrow(_SELECT_PROFILE, user_id)
            if profile_row is None:
                return PlannerState(profile=self._default_profile())
            task_rows = await conn.fetch(f"{_SELECT_TASKS} WHERE user_id = $1 AND status <> 'deleted' ORDER BY num", user_id)
            deleted_rows = await conn.fetch(
                f"{_SELECT_TASKS} WHERE user_id = $1 AND status = 'deleted' AND deleted_at >= $2 "
                "ORDER BY deleted_at DESC, num DESC LIMIT $3",
                user_id,
                cutoff,
                self._max_deleted,
            )
            rule_rows = await conn.fetch(
                f"SELECT {', '.join(_RULE_COLUMNS)} FROM rules WHERE user_id = $1 ORDER BY num", user_id
            )
            event_rows = await conn.fetch(
                f"SELECT {', '.join(_EVENT_COLUMNS)} FROM events WHERE user_id = $1 ORDER BY num", user_id
            )
            columns = ", ".join(
                "NULL::jsonb AS problem" if column == "problem" and not with_problem else column
                for column in _SCHEDULE_COLUMNS
            )
            schedule_row = await conn.fetchrow(
                f"SELECT {columns} FROM schedules WHERE user_id = $1 ORDER BY version DESC LIMIT 1", user_id
            )
        return PlannerState(
            profile=_profile_from_row(profile_row),
            tasks=[_task_from_row(r) for r in task_rows],
            deleted=tuple(_task_from_row(r) for r in deleted_rows),
            rules=[_rule_from_row(r) for r in rule_rows],
            events=[_event_from_row(r) for r in event_rows],
            schedule=None if schedule_row is None else _schedule_from_row(schedule_row),
        )

    async def plan_info(self, user_id: str) -> PlanInfo:
        """`revision` и номер текущей версии расписания — одним запросом, без загрузки данных."""
        async with self.pool.acquire() as conn:
            row = await conn.fetchrow(
                "SELECT p.revision, (SELECT max(s.version) FROM schedules s WHERE s.user_id = p.user_id) AS version "
                "FROM planners p WHERE p.user_id = $1",
                user_id,
            )
        return PlanInfo() if row is None else PlanInfo(revision=row["revision"], version=row["version"])

    async def set_timezone(self, user_id: str, tz: str, source: str) -> bool:
        """Записать пояс, если источник не слабее записанного (default < browser < user) и что-то меняется.

        Единственная запись данных планировщика вне хода. Меняет `revision` (+1); если пояс сменился и расписание
        уже есть, помечает его устаревшим (`stale_reason = timezone_changed`). `True` — записано, `False` —
        ничего не изменилось. Неизвестный пояс или источник — `ValueError`.
        """
        validate_timezone(tz, source)
        try:
            async with self.pool.acquire() as conn, conn.transaction():
                row = await conn.fetchrow(
                    "SELECT timezone, timezone_source FROM planners WHERE user_id = $1 FOR UPDATE", user_id
                )
                if row is None:
                    # Строки нет: сравниваем с состоянием по умолчанию и создаём её сразу с новым поясом.
                    if not timezone_decision(self._default_timezone, "default", tz, source)[0]:
                        return False
                    inserted = await conn.fetchval(
                        "INSERT INTO planners (user_id, revision, timezone, timezone_source) "
                        "VALUES ($1, 1, $2, $3) ON CONFLICT (user_id) DO NOTHING RETURNING revision",
                        user_id,
                        tz,
                        source,
                    )
                    if inserted is not None:
                        return True
                    row = await conn.fetchrow(  # строку успели создать: решаем по ней
                        "SELECT timezone, timezone_source FROM planners WHERE user_id = $1 FOR UPDATE", user_id
                    )
                write, changed = timezone_decision(row["timezone"], row["timezone_source"], tz, source)
                if not write:
                    return False
                await conn.execute(
                    "UPDATE planners SET timezone = $2, timezone_source = $3, revision = revision + 1, "
                    "stale_reason = CASE WHEN $4 AND EXISTS (SELECT 1 FROM schedules WHERE user_id = $1) "
                    "THEN 'timezone_changed' ELSE stale_reason END WHERE user_id = $1",
                    user_id,
                    tz,
                    source,
                    changed,
                )
                return True
        except asyncpg.PostgresError as exc:
            _redact(exc)
            raise

    async def task_notes(self, user_id: str) -> dict[int, str]:
        """Заметки задач пользователя: номер задачи → текст (в том числе у мягко удалённых)."""
        try:
            async with self.pool.acquire() as conn:
                rows = await conn.fetch("SELECT num, note FROM task_notes WHERE user_id = $1", user_id)
        except asyncpg.PostgresError as exc:
            _redact(exc)
            raise
        return {row["num"]: row["note"] for row in rows}

    async def set_task_note(self, user_id: str, num: int, note: str | None) -> bool:
        """Записать заметку задачи (`None` — удалить). `False` — задачи нет или она удалена, ничего не записано.

        Вне данных планировщика: `revision` не меняется, ход не блокируется. Пустой текст и длину проверяет
        вызывающий (CHECK в схеме — последний рубеж).
        """
        try:
            async with self.pool.acquire() as conn, conn.transaction():
                exists = await conn.fetchval(
                    "SELECT true FROM tasks WHERE user_id = $1 AND num = $2 AND status <> 'deleted' FOR SHARE",
                    user_id,
                    num,
                )
                if not exists:
                    return False
                if note is None:
                    await conn.execute("DELETE FROM task_notes WHERE user_id = $1 AND num = $2", user_id, num)
                else:
                    await conn.execute(
                        "INSERT INTO task_notes (user_id, num, note, updated_at) VALUES ($1, $2, $3, $4) "
                        "ON CONFLICT (user_id, num) DO UPDATE SET note = EXCLUDED.note, updated_at = EXCLUDED.updated_at",
                        user_id,
                        num,
                        note,
                        self._clock(),
                    )
                return True
        except asyncpg.ForeignKeyViolationError:
            return False  # задачу успели стереть окончательно
        except asyncpg.PostgresError as exc:
            _redact(exc)
            raise
