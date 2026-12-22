from __future__ import annotations

from decimal import Decimal
from typing import Final

# идентификаторы

ID_MAX: Final = 999_999  # T<n>, R<n>, E<n>: число от 1 до 999 999

# поля задачи

TITLE_MAX: Final = 120  # название задачи: 1…120 символов, одна строка
COURSE_MAX: Final = 40  # предмет
KIND_MAX: Final = 24  # вид работы
TASK_NOTE_MAX: Final = 2000  # заметка пользователя к задаче: 1…2000 символов (таблица task_notes, модели не видна)
EVENT_TITLE_MAX: Final = 80  # название занятого времени: 1…80 символов
TASK_DURATION_MIN: Final = 5  # duration_min: 5…12 000 минут
TASK_DURATION_MAX: Final = 12_000
LATE_PERCENT_MAX: Final = 100  # доля баллов при опоздании, 0…100
POINTS_MAX: Final = Decimal("9999999.99")  # numeric(9,2); минимум 0 (language-formulas/A5, security-resources/A6)
POINTS_DECIMALS: Final = 2
RULE_WEIGHT_MIN: Final = 1
RULE_WEIGHT_MAX: Final = 10
RULE_WEIGHT_DEFAULT: Final = 5
DEFAULT_MIN_SESSION_MIN: Final = 60  # границы одной сессии делимой задачи по умолчанию
DEFAULT_MAX_SESSION_MIN: Final = 180

PRIORITIES: Final = ("low", "normal", "high", "must")
TASK_STATUSES: Final = ("active", "done", "deleted")
WEEKDAYS: Final = (1, 2, 3, 4, 5, 6, 7)  # ISO: 1 — понедельник … 7 — воскресенье
EVENT_PRIORITY_MAX: Final = 20  # приоритет занятого времени 0…20: 20 — пропустить нельзя, 0 — время считается свободным
DELETED_KEEP_DAYS: Final = 30  # столько хранится мягко удалённая задача

# профиль

TIMEZONE_NAME_MAX: Final = 64
TIMEZONE_SOURCES: Final = ("default", "browser", "user")  # по возрастанию силы
STALE_REASONS: Final = ("rebuild_failed", "timezone_changed")

# календарь

DEFAULT_GRID_MINUTES: Final = 15
GRID_MINUTES_ALLOWED: Final = (5, 6, 10, 12, 15, 20, 30, 60)  # делители часа: слот не пересекает границу часа
DEFAULT_HORIZON_DAYS_MIN: Final = 14  # планирование — на две недели вперёд (сегодня и ещё 13 суток)
DEFAULT_HORIZON_DAYS_MAX: Final = 14
PAST_KEEP_DAYS: Final = 14  # столько суток хранятся прошедшие сессии и разовые события

# язык правил и формул (общие для lang/check.py и инструментов)

MAX_TREE_NODES: Final = 64  # узлов в одном дереве правила или формулы
MAX_TREE_DEPTH: Final = 6  # глубина дерева
MAX_LIST_ITEMS: Final = 64  # любой список в дереве: ids, dates, weekdays, levels, points, args, rules
NUMBER_LIMIT: Final = 2**50  # модуль числителя и знаменателя числа в формуле
OBJECTIVE_LIMIT: Final = 2**62  # потолок первичной цели решателя (solver-formulation/A5)
RULE_HOURS_DAY_MAX: Final = 24  # max_hours_per_day.hours: 0…24
RULE_HOURS_WEEK_MAX: Final = 168  # max_hours_per_week.hours: 0…168
RULE_LIMIT_MAX: Final = 300  # max_tasks_per_day.limit: 0…300

# решатель

# Больше стольких кандидатов (задачи × окна) — горизонт сокращается до минимального.
CANDIDATES_SHRINK: Final = 25_000
