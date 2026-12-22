from __future__ import annotations

import math
import re
import time
from collections.abc import Iterable, Iterator, Mapping
from datetime import datetime, timezone
from decimal import Decimal
from typing import TYPE_CHECKING, Any, Final

from ..storage.models import ImageRef, NewImage, StoredMessage, StoredTurn, content_text
from ..planner.draft import PlannerDraft
from ..planner.lang import formula_text
from ..planner.limits import ID_MAX
from ..planner.model import Event, PlanInfo, PlannerState, Rule, Schedule, Task, require_utc

if TYPE_CHECKING:  # pragma: no cover
    from ..core.config import Settings
    from ..chat.turns import Turn

# Допустимые значения; всё остальное в публичный ответ не попадает.
TURN_END_STATUSES = frozenset({"done", "length", "cancelled", "error"})
ERROR_CODES = frozenset(
    {
        "llm_unavailable",
        "llm_rejected",
        "empty_answer",
        "timeout",
        "storage_failed",
        "interrupted",
        "internal",
    }
)


def iso(moment: datetime) -> str:
    if moment.tzinfo is None:
        moment = moment.replace(tzinfo=timezone.utc)
    return moment.astimezone(timezone.utc).isoformat(timespec="milliseconds").replace("+00:00", "Z")


def image(ref: ImageRef | NewImage) -> dict[str, Any]:
    if isinstance(ref, NewImage):
        return {"id": ref.id, "w": ref.width, "h": ref.height}
    return {"id": ref.id, "w": ref.w, "h": ref.h}


def message(stored: StoredMessage) -> dict[str, Any]:
    """Публичное сообщение чата."""
    out: dict[str, Any] = {
        "id": stored.id,
        "turn_id": stored.turn_id,
        "role": stored.role,
        "text": content_text(stored.content),
        "images": [image(ref) for ref in stored.images],
        "created_at": iso(stored.created_at),
    }
    if stored.role == "user":
        out["client_msg_id"] = stored.client_msg_id
    else:
        out["status"] = stored.status if stored.status in ("done", "cancelled", "length") else "done"
    return out


def page(messages: list[StoredMessage]) -> list[dict[str, Any]]:
    """В историю клиента попадают только реплики пользователя и ассистента."""
    return [message(m) for m in messages if m.role in ("user", "assistant")]


def _user_message(text: str, images: tuple[ImageRef, ...] | list[NewImage]) -> dict[str, Any]:
    return {"text": text, "images": [image(i) for i in images]}


def turn_info(turn: Turn) -> dict[str, Any]:
    """TurnInfo: ответ на отправку и payload `turn_start`."""
    return {
        "turn_id": turn.id,
        "client_msg_id": turn.client_msg_id,
        "state": turn.state,
        "user_message": _user_message(turn.text_in, turn.images),
    }


def stored_turn_info(stored: StoredTurn) -> dict[str, Any]:
    """TurnInfo уже сохранённого хода — для повтора запроса."""
    return {
        "turn_id": stored.turn_id,
        "client_msg_id": stored.client_msg_id,
        "state": stored.status,
        "user_message": _user_message(stored.user_text, stored.images),
    }


def active_turn(turn: Turn, *, planner: bool | None = None, now: float | None = None) -> dict[str, Any]:
    """Снимок текущего хода для hello. При включённом планировщике добавляем
    activity и confirm. В expires_in передаём остаток времени по монотонным часам."""
    out: dict[str, Any] = {
        "turn_id": turn.id,
        "client_msg_id": turn.client_msg_id,
        "state": turn.state,
        "user_message": _user_message(turn.text_in, turn.images),
        "text": turn.text,
    }
    if planner is None:
        planner = hasattr(turn, "activity") or hasattr(turn, "confirm")
    if planner:
        tool = getattr(turn, "activity", None)
        out["activity"] = None if tool is None else activity(tool)
        out["confirm"] = _pending_confirm(turn, time.monotonic() if now is None else now)
    return out


def _pending_confirm(turn: Turn, now: float) -> dict[str, Any] | None:
    pending = getattr(turn, "confirm", None)
    if pending is None:
        return None
    return confirm(turn.id, pending.confirm_id, pending.kind, pending.items, pending.deadline - now)


def turn_end(
    turn_id: str, status: str, messages: list[StoredMessage], error_code: str | None = None
) -> dict[str, Any]:
    out: dict[str, Any] = {
        "turn_id": turn_id,
        "status": status if status in TURN_END_STATUSES else "error",
        "messages": page(messages),
    }
    if status == "error":
        out["error_code"] = error_code if error_code in ERROR_CODES else "internal"
    return out


def error_body(code: str) -> dict[str, Any]:
    return {"error": {"code": code}}


# планировщик: Plan, PlanInfo, activity, Confirm

# Подтверждение: что можно показать пользователю целиком. Клиент берёт из `items` не больше ста строк
# (`state.js`), поэтому больший перечень сервер не строит: иначе пользователь нажал бы «Удалить», видя
# часть того, что удаляется.
CONFIRM_KINDS: Final = ("delete_tasks", "delete_rules", "delete_events")
CONFIRM_ITEMS_MAX: Final = 100
CONFIRM_TITLE_MAX: Final = 200  # название или текст правила в строке плашки; длиннее — обрезается с «…»
CONFIRM_EXPIRES_MAX: Final = 3600  # секунд; столько же допускает настройка `CONFIRM_TIMEOUT`

_ITEM_ID = re.compile(r"[TRE][1-9][0-9]{0,5}")  # то же, что клиент проверяет перед выводом
_UUID = re.compile(r"[0-9a-f]{8}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{12}")  # `turn_id`, `confirm_id`
_TOOL_NAME = re.compile(r"[a-z][a-z0-9_]{0,39}")
_POINTS_TEXT = re.compile(r"-?[0-9]+\.[0-9]{2}")  # баллы расписания: строка с двумя знаками (`"55.50"`)
_FORMULA_FALLBACK = "формула задана"  # если дерево формулы не удалось описать: план всё равно показывается


def plan_info(info: PlanInfo) -> dict[str, Any]:
    """PlanInfo для `hello.plan` и события `plan`: `{"revision": 41, "version": 12}` (версия — `None` без расписания)."""
    return {"revision": info.revision, "version": info.version}


def activity(tool: str) -> dict[str, str]:
    """`ActiveTurn.activity`: инструмент, который выполняется сейчас. Имя — строчный идентификатор до 40 знаков.

    Имена задаёт код реестра инструментов, не модель; всё остальное — ошибка кода, а не данные, которые
    можно молча отдать клиенту. Неизвестное клиенту (но правильное по виду) имя он показывает общей подписью.
    """
    if not isinstance(tool, str) or not _TOOL_NAME.fullmatch(tool):
        raise ValueError(f"activity: имя инструмента — строчный идентификатор до 40 знаков, получено {tool!r}")
    return {"tool": tool}


def confirm(
    turn_id: str, confirm_id: str, kind: str, items: Iterable[tuple[str, str]], expires_in: float
) -> dict[str, Any]:
    """Подготовить запрос подтверждения. Формат UUID должен совпадать с проверкой шлюза.
    Вызывающий код нейтрализует названия. Срок округляем вверх до целых секунд,
    просроченный запрос получает ноль."""
    if not isinstance(turn_id, str) or not _UUID.fullmatch(turn_id):
        raise ValueError(f"confirm: turn_id — UUID в нижнем регистре, получено {turn_id!r}")
    if not isinstance(confirm_id, str) or not _UUID.fullmatch(confirm_id):
        raise ValueError(f"confirm: confirm_id — UUID в нижнем регистре, получено {confirm_id!r}")
    if kind not in CONFIRM_KINDS:
        raise ValueError(f"confirm: kind — одно из {', '.join(CONFIRM_KINDS)}, получено {kind!r}")
    rows: list[dict[str, str]] = []
    for ident, title in items:
        if not isinstance(ident, str) or not _ITEM_ID.fullmatch(ident):
            raise ValueError(f"confirm: id вида T7, R4 или E2, получено {ident!r}")
        if not isinstance(title, str):
            raise TypeError(f"confirm: название — строка, получено {type(title).__name__}")
        rows.append({"id": ident, "title": _one_line(title, CONFIRM_TITLE_MAX)})
    if not rows:
        raise ValueError("confirm: перечень пуст — подтверждать нечего")
    if len(rows) > CONFIRM_ITEMS_MAX:
        raise ValueError(f"confirm: в перечне {len(rows)} строк, клиент показывает не больше {CONFIRM_ITEMS_MAX}")
    return {
        "turn_id": turn_id,
        "confirm_id": confirm_id,
        "kind": kind,
        "items": rows,
        "expires_in": _seconds_left(expires_in),
    }


def plan_view(
    state: PlannerState, *, now: datetime, settings: Settings, notes: Mapping[int, str] | None = None
) -> dict[str, Any]:
    """Собрать публичный план без изменения состояния.

    Удалённые задачи и ссылки на них исключаем. Для правил публикуем текст без AST.
    Заметки загружаются отдельно. Актуальность расписания определяет PlannerDraft.
    Баллы задачи передаются числом, итог расписания — строкой с двумя знаками."""
    now = require_utc("now", now)
    profile = state.profile
    schedule = state.schedule
    placement = _placement(schedule)
    shown = state.tasks
    return {
        "revision": profile.revision,
        "now": iso(now),
        "timezone": profile.timezone,
        "timezone_source": profile.timezone_source,
        "tasks": [_task_view(task, placement, shown, notes or {}) for task in sorted(shown.values(), key=_by_num)],
        "rules": [_rule_view(rule) for rule in sorted(state.rules.values(), key=_by_num)],
        "events": [_event_view(event) for event in sorted(state.events.values(), key=_by_num)],
        "grading": _grading_view(profile.grading),
        "schedule": None if schedule is None else _schedule_view(schedule, stale=PlannerDraft(state, settings).outdated(now)),
    }


def _by_num(item: Task | Rule | Event) -> int:
    return item.num


def _one_line(text: str, limit: int) -> str:
    line = " ".join(text.split())
    return line if len(line) <= limit else line[: limit - 1] + "…"


def _seconds_left(value: float) -> int:
    if isinstance(value, bool) or not isinstance(value, (int, float)) or not math.isfinite(value):
        raise ValueError(f"confirm: expires_in — конечное число секунд, получено {value!r}")
    seconds = max(0, math.ceil(value))
    if seconds > CONFIRM_EXPIRES_MAX:
        raise ValueError(f"confirm: expires_in не больше {CONFIRM_EXPIRES_MAX} секунд, получено {value!r}")
    return seconds


def _ref(prefix: str, value: Any) -> str | None:
    """`T7` из номера 7; всё, что не номер планировщика, — `None` (запись пропускается, а не роняет ответ)."""
    if isinstance(value, int) and not isinstance(value, bool) and 1 <= value <= ID_MAX:
        return f"{prefix}{value}"
    return None


def _refs(prefix: str, values: Any) -> list[str]:
    if not isinstance(values, (list, tuple)):
        return []
    return [ref for ref in (_ref(prefix, value) for value in values) if ref is not None]


def _count(value: Any) -> int | None:
    """Минуты и прочие целые меры: неотрицательное целое, не `bool`."""
    return value if isinstance(value, int) and not isinstance(value, bool) and value >= 0 else None


def _entries(value: Any) -> Iterator[Mapping[str, Any]]:
    if isinstance(value, (list, tuple)):
        for entry in value:
            if isinstance(entry, Mapping):
                yield entry


def points_number(points: Decimal | None) -> int | float | None:
    """`Task.points`: JSON-число не более чем с двумя знаками (`10`, `7.5`), а не строка и не `Decimal`."""
    if points is None:
        return None
    return int(points) if points == points.to_integral_value() else float(points)


def _placement(schedule: Schedule | None) -> dict[int, str]:
    """Где задача в расписании: `{номер: scheduled | late | unscheduled}`. Позднее перекрывает раннее:
    «не поместилась» сильнее «с опозданием», оно сильнее «стоит»; задачи, которой нет нигде, в словаре нет."""
    if schedule is None:
        return {}
    out = {item.task: "scheduled" for item in schedule.items}
    for entry in _entries(schedule.report.get("late")):
        if _ref("T", entry.get("task")) is not None:
            out[entry["task"]] = "late"
    for entry in _entries(schedule.report.get("unscheduled")):
        if _ref("T", entry.get("task")) is not None:
            out[entry["task"]] = "unscheduled"
    return out


def _task_view(
    task: Task, placement: Mapping[int, str], known: Mapping[int, Task], notes: Mapping[int, str]
) -> dict[str, Any]:
    return {
        "id": f"T{task.num}",
        "title": task.title,
        "course": task.course,
        "kind": task.kind,
        "duration_min": task.duration_min,
        "done_min": task.done_min,
        "deadline": None if task.deadline is None else iso(task.deadline),
        "late_allowed": task.late_allowed,
        "not_before": None if task.not_before is None else iso(task.not_before),
        "points": points_number(task.points),
        "priority": task.priority,
        "splittable": task.splittable,
        "after": [f"T{num}" for num in task.depends_on if num in known],
        "status": task.status,
        "plan": placement.get(task.num, "none") if task.status == "active" else "none",
        "note": notes.get(task.num),
    }


def _rule_view(rule: Rule) -> dict[str, Any]:
    return {"id": f"R{rule.num}", "text": rule.text, "hard": rule.hard, "weight": rule.weight, "enabled": rule.enabled}


def _event_view(event: Event) -> dict[str, Any]:
    return {
        "id": f"E{event.num}",
        "title": event.title,
        "weekdays": None if event.weekdays is None else list(event.weekdays),
        "date": None if event.date is None else event.date.isoformat(),
        "time_from": event.time_from,
        "time_to": event.time_to,
        "valid_from": None if event.valid_from is None else event.valid_from.isoformat(),
        "valid_to": None if event.valid_to is None else event.valid_to.isoformat(),
        "priority": event.priority,
        "skip_dates": [day.isoformat() for day in event.skip_dates],
    }


def _formula_text(formula: Any) -> str:
    """Текст формулы (`lang.formula_text`); дерево, которое описать нельзя, — общий текст, а не отказ всего плана."""
    if isinstance(formula, bool) or not isinstance(formula, Mapping | int | float):
        return _FORMULA_FALLBACK  # формула — объект с `op` либо константа-число
    try:
        return formula_text(formula)
    except (KeyError, TypeError, ValueError, AttributeError, IndexError):
        return _FORMULA_FALLBACK  # запись из другой версии кода: план показывается, формула — общим текстом


def _grading_view(grading: Mapping[str, Any]) -> list[dict[str, Any]]:
    """Формулы БРС по предметам, по порядку ключей. Предмет — `None` у формулы для задач без предмета."""
    out: list[dict[str, Any]] = []
    for _key, entry in sorted(grading.items()):
        if not isinstance(entry, Mapping):
            continue
        course = entry.get("course")
        out.append(
            {
                "course": course if isinstance(course, str) and course else None,
                "text": _formula_text(entry.get("formula")),
            }
        )
    return out


def _schedule_view(schedule: Schedule, *, stale: bool) -> dict[str, Any]:
    report = schedule.report
    points = report.get("points")
    return {
        "version": schedule.version,
        "built_at": iso(schedule.built_at),
        "stale": stale,
        "horizon": {"from": iso(schedule.horizon_start), "to": iso(schedule.horizon_end)},
        "items": [{"task": f"T{item.task}", "start": iso(item.start), "end": iso(item.end)} for item in schedule.items],
        "unscheduled": [view for view in map(_unscheduled_view, _entries(report.get("unscheduled"))) if view is not None],
        "late": [view for view in map(_late_view, _entries(report.get("late"))) if view is not None],
        "soft_violations": [view for view in map(_violation_view, _entries(report.get("soft_violations"))) if view is not None],
        "points": points if isinstance(points, str) and _POINTS_TEXT.fullmatch(points) else None,
    }


def _unscheduled_view(entry: Mapping[str, Any]) -> dict[str, Any] | None:
    """Задача вне расписания: `task`, `reason` и только заполненные поля."""
    task, reason = _ref("T", entry.get("task")), entry.get("reason")
    if task is None or not isinstance(reason, str):
        return None
    out: dict[str, Any] = {"task": task, "reason": reason}
    for name in ("need_min", "free_min", "longest_min", "demand_min"):
        value = _count(entry.get(name))
        if value is not None:
            out[name] = value
    if rules := _refs("R", entry.get("rules")):
        out["rules"] = rules
    if tasks := _refs("T", entry.get("tasks")):
        out["tasks"] = tasks
    return out


def _late_view(entry: Mapping[str, Any]) -> dict[str, Any] | None:
    task, minutes = _ref("T", entry.get("task")), _count(entry.get("late_min"))
    return None if task is None or minutes is None else {"task": task, "late_min": minutes}


def _violation_view(entry: Mapping[str, Any]) -> dict[str, Any] | None:
    """Нарушено мягкое правило; `amount_min` — минуты сверх нормы, у мер «число» и «нарушено / нет» его нет."""
    rule = _ref("R", entry.get("rule"))
    if rule is None:
        return None
    out: dict[str, Any] = {"rule": rule}
    amount = _count(entry.get("amount_min"))
    if amount is not None:
        out["amount_min"] = amount
    return out
