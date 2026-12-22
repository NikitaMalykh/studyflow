from __future__ import annotations

import os
from collections.abc import Mapping
from dataclasses import dataclass
from zoneinfo import ZoneInfo, ZoneInfoNotFoundError

from ..planner.limits import (
    DEFAULT_GRID_MINUTES,
    DEFAULT_HORIZON_DAYS_MAX,
    DEFAULT_HORIZON_DAYS_MIN,
    GRID_MINUTES_ALLOWED,
)

# Значения по умолчанию — только для разработки. Ключ ЛЛМ в коде — заглушка: настоящий
# задаётся переменной LLM_API_KEY (локально — в .env); в production заглушка не принимается.
DEV_LLM_API_KEY = "dev-llm-key-not-for-production"
DEV_INTERNAL_TOKEN = "dev-internal-token-not-for-production"
DEV_DATABASE_URL = "postgresql://studyflow:studyflow@127.0.0.1:5432/studyflow"

LOOPBACK_HOSTS = frozenset({"127.0.0.1", "::1", "localhost"})
REASONING_LEVELS = ("off", "low", "medium", "high")
LLM_PROFILES = ("auto", "native_openai", "gpt_oss", "qwen_vllm", "deepseek", "none")


class ConfigError(ValueError):
    """Настройки неверны; сообщение — для человека, который запускает сервис."""


@dataclass(frozen=True, slots=True)
class Settings:
    env: str = "dev"  # dev | production

    # сервер
    listen_host: str = "127.0.0.1"
    listen_port: int = 8100
    internal_token: str = DEV_INTERNAL_TOKEN
    database_url: str = DEV_DATABASE_URL
    migrations_dir: str | None = None  # None — папка migrations рядом с пакетом

    # сервер инференса
    llm_mode: str = "real"  # real | fake
    llm_base_url: str = "http://127.0.0.1:8000/v1"
    llm_api_key: str = DEV_LLM_API_KEY
    llm_model: str = "qwen3.8-flash-heretic"
    llm_profile: str = "qwen_vllm"
    llm_reasoning: str = "low"  # с планировщиком; load_settings при PLANNER_ENABLED=0 ставит "off", как на этапе «чат»
    llm_max_tokens: int = 32768  # на один ответ модели: текст, размышления и вызовы инструментов
    llm_continuation_max_attempts: int = 3  # попыток продолжения ответа после обрыва по лимиту длины
    llm_timeout: float = 300.0

    # ходы
    turn_timeout: float = 300.0  # с очередью
    cancel_grace: float = 10.0  # после «Стоп» — до принудительной отмены задачи
    shutdown_wait: float = 8.0  # сколько ждать сохранения частичных ответов при остановке
    llm_concurrency: int = 4
    queue_max: int = 16
    commit_attempts: int = 3
    commit_retry_delay: float = 0.5
    delta_interval: float = 0.04

    # сообщения и картинки
    max_text_chars: int = 16_000
    max_images: int = 5
    max_image_bytes: int = 10 * 1024 * 1024
    max_body_bytes: int = 52 * 1024 * 1024
    upload_timeout: float = 120.0  # на разбор тела и обработку картинок; слот пользователя занят всё это время
    max_pixels: int = 40_000_000
    max_aspect: float = 100.0
    image_max_side: int = 1568
    jpeg_quality: int = 85
    image_workers: int = 2

    # стримы и история
    max_streams_per_user: int = 8
    ping_interval: float = 15.0
    sub_max_frames: int = 2000
    sub_max_bytes: int = 1024 * 1024
    hello_messages: int = 30
    history_default: int = 30
    history_max: int = 100

    # сборка запроса к модели
    context_budget_bytes: int = 160_000
    context_resume_ratio: float = 0.6
    context_max_rows: int = 400
    message_overhead: int = 16
    keep_images: int = 8
    app_timezone: str = "Europe/Moscow"
    extra_control_tags: tuple[str, ...] = ()

    # Настройки планировщика читаются из одноимённых переменных в верхнем регистре.
    # При PLANNER_ENABLED=0 модель работает без инструментов.
    planner_enabled: bool = True

    # инструменты ассистента (llm.py: max_tool_rounds, tool_timeout, max_tool_output)
    tool_max_rounds: int = 8  # раундов вызовов инструментов на ход
    tool_timeout: float = 20.0  # секунд на обычный инструмент
    tool_build_timeout: float = 75.0  # секунд на инструмент, который перестраивает расписание
    tool_max_output: int = 8000  # символов результата одного вызова (длиннее llm.py режет из середины)
    tool_max_calls: int = 40  # вызовов инструментов на ход
    tool_output_budget: int = 60_000  # символов результатов всех чтений за ход

    # решатель
    solver_concurrency: int = 2  # одновременных решений (потоков пула)
    solver_workers: int = 1  # потоков одного решения CP-SAT; 1 — воспроизводимый результат
    solver_seed: int = 1
    solver_dtime_min: float = 1.0  # нижняя граница лимита первой фазы, детерминированные единицы
    solver_dtime_max: float = 8.0  # верхняя граница лимита первой фазы
    solver_wall_max: float = 30.0  # секунд на фазу по часам (страховка)
    solver_wait_max: float = 60.0  # секунд ждёт решение инструмент, вместе с очередью
    solver_gap: float = 0.01  # зазор остановки
    solver_max_terms: int = 1_000_000  # бюджет термов деревьев правил и формул
    max_model_size: int = 400_000  # ограничения и члены сумм в модели
    max_candidates: int = 30_000  # кандидаты «задача × окно» после сокращения горизонта

    # календарь
    grid_minutes: int = DEFAULT_GRID_MINUTES
    horizon_days_min: int = DEFAULT_HORIZON_DAYS_MIN
    horizon_days_max: int = DEFAULT_HORIZON_DAYS_MAX

    # лимиты данных пользователя
    max_tasks: int = 300  # активных задач
    max_tasks_total: int = 1000  # активных и выполненных вместе (удалённые не считаются)
    max_rules: int = 40
    max_events: int = 60
    max_courses: int = 30  # предметов с формулой БРС

    # подтверждения, хранение, справка
    confirm_delete_min: int = 2  # с какого числа удаляемых за ход задач, правил и событий (суммарно) просить подтверждение; 0 — никогда, 1 — всегда
    confirm_timeout: float = 120.0  # секунд на ответ пользователя
    schedule_keep_versions: int = 20  # хранимых версий расписания на пользователя
    digest_max_bytes: int = 8000  # предел справки о состоянии в запросе к модели

    @property
    def is_production(self) -> bool:
        return self.env == "production"

    def validate_consistency(self) -> None:
        """Согласованность значений между собой. Проверяет `load_settings`; `Settings(...)` в тестах — нет."""
        problems: list[str] = []
        if self.solver_wait_max + 5 > self.tool_build_timeout:
            problems.append(
                f"SOLVER_WAIT_MAX + 5 ({self.solver_wait_max + 5:g}) не должно превышать TOOL_BUILD_TIMEOUT "
                f"({self.tool_build_timeout:g}): инструмент должен успеть ответить «не успел» раньше таймаута llm.py"
            )
        if self.solver_dtime_min > self.solver_dtime_max:
            problems.append("SOLVER_DTIME_MIN не должно быть больше SOLVER_DTIME_MAX")
        if self.horizon_days_min > self.horizon_days_max:
            problems.append("HORIZON_DAYS_MIN не должно быть больше HORIZON_DAYS_MAX")
        if self.max_tasks_total < self.max_tasks:
            problems.append("MAX_TASKS_TOTAL (активные и выполненные) не должно быть меньше MAX_TASKS (только активные)")
        if self.tool_output_budget < self.tool_max_output:
            problems.append("TOOL_OUTPUT_BUDGET не должно быть меньше TOOL_MAX_OUTPUT")
        if problems:
            raise ConfigError("Настройки противоречат друг другу:\n  - " + "\n  - ".join(problems))

    def validate_production(self) -> None:
        problems: list[str] = []
        if self.internal_token == DEV_INTERNAL_TOKEN or len(self.internal_token) < 24:
            problems.append("INTERNAL_TOKEN: задайте свой секрет длиной не менее 24 символов")
        if self.llm_api_key == DEV_LLM_API_KEY:
            problems.append("LLM_API_KEY: заглушка из кода в production не допускается")
        if self.llm_mode != "real":
            problems.append("LLM_MODE: в production допустим только real")
        if self.listen_host not in LOOPBACK_HOSTS:
            problems.append("LISTEN_HOST: сервер должен слушать только loopback")
        if self.database_url == DEV_DATABASE_URL:
            problems.append("DATABASE_URL: задайте строку подключения к боевой БД")
        if problems:
            raise ConfigError("Настройки не подходят для production:\n  - " + "\n  - ".join(problems))


def _read(env: Mapping[str, str], name: str, default: str) -> str:
    value = env.get(name)
    return default if value is None or value.strip() == "" else value.strip()


def _number(env: Mapping[str, str], name: str, default: float, *, lo: float, hi: float, integer: bool):
    raw = _read(env, name, "")
    if raw == "":
        return default
    try:
        value = int(raw) if integer else float(raw)
    except ValueError:
        raise ConfigError(f"{name}: ожидалось число, получено {raw!r}") from None
    if not lo <= value <= hi:
        raise ConfigError(f"{name}: значение {value} вне диапазона {lo}…{hi}")
    return value


_TRUE = frozenset({"1", "true", "yes", "on"})
_FALSE = frozenset({"0", "false", "no", "off"})


def _flag(env: Mapping[str, str], name: str, default: bool) -> bool:
    raw = _read(env, name, "").lower()
    if raw == "":
        return default
    if raw in _TRUE:
        return True
    if raw in _FALSE:
        return False
    raise ConfigError(f"{name}: допустимо 1/0, true/false, yes/no, on/off; получено {raw!r}")


def load_settings(env: Mapping[str, str] | None = None) -> Settings:
    """Собрать настройки из окружения (или из переданного словаря) и проверить их."""
    env = os.environ if env is None else env
    defaults = Settings()

    def num(name: str, default, lo, hi, integer=True):
        return _number(env, name, default, lo=lo, hi=hi, integer=integer)

    mode = _read(env, "STUDYFLOW_ENV", defaults.env).lower()
    if mode not in ("dev", "production"):
        raise ConfigError(f"STUDYFLOW_ENV: допустимо dev или production, получено {mode!r}")

    llm_mode = _read(env, "LLM_MODE", defaults.llm_mode).lower()
    if llm_mode not in ("real", "fake"):
        raise ConfigError(f"LLM_MODE: допустимо real или fake, получено {llm_mode!r}")
    profile = _read(env, "LLM_PROFILE", defaults.llm_profile).lower()
    if profile not in LLM_PROFILES:
        raise ConfigError(f"LLM_PROFILE: допустимо одно из {', '.join(LLM_PROFILES)}")
    # Размышления: с планировщиком — `low` (проба P13: ожидаемое поведение на всех 14 сценариях против 12 без размышлений),
    # без него — `off`, как на этапе «чат» (PLANNER_ENABLED=0 возвращает прежнее поведение целиком); явная настройка главнее.
    planner_enabled = _flag(env, "PLANNER_ENABLED", defaults.planner_enabled)
    reasoning = _read(env, "LLM_REASONING", defaults.llm_reasoning if planner_enabled else "off").lower()
    if reasoning not in REASONING_LEVELS:
        raise ConfigError(f"LLM_REASONING: допустимо одно из {', '.join(REASONING_LEVELS)}")

    extra_tags = tuple(t.strip() for t in _read(env, "EXTRA_CONTROL_TAGS", "").split(",") if t.strip())

    settings = Settings(
        env=mode,
        listen_host=_read(env, "LISTEN_HOST", defaults.listen_host),
        listen_port=num("LISTEN_PORT", defaults.listen_port, 1, 65535),
        internal_token=_read(env, "INTERNAL_TOKEN", defaults.internal_token),
        database_url=_read(env, "DATABASE_URL", defaults.database_url),
        migrations_dir=_read(env, "MIGRATIONS_DIR", "") or None,
        llm_mode=llm_mode,
        llm_base_url=_read(env, "LLM_BASE_URL", defaults.llm_base_url),
        llm_api_key=_read(env, "LLM_API_KEY", defaults.llm_api_key),
        llm_model=_read(env, "LLM_MODEL", defaults.llm_model),
        llm_profile=profile,
        llm_reasoning=reasoning,
        llm_max_tokens=num("LLM_MAX_TOKENS", defaults.llm_max_tokens, 16, 131072),
        llm_continuation_max_attempts=num("LLM_CONTINUATION_MAX_ATTEMPTS", defaults.llm_continuation_max_attempts, 0, 10),
        llm_timeout=num("LLM_TIMEOUT", defaults.llm_timeout, 5, 3600, integer=False),
        turn_timeout=num("TURN_TIMEOUT", defaults.turn_timeout, 5, 3600, integer=False),
        cancel_grace=num("CANCEL_GRACE", defaults.cancel_grace, 0.1, 120, integer=False),
        shutdown_wait=num("SHUTDOWN_WAIT", defaults.shutdown_wait, 0, 120, integer=False),
        llm_concurrency=num("LLM_CONCURRENCY", defaults.llm_concurrency, 1, 64),
        queue_max=num("QUEUE_MAX", defaults.queue_max, 0, 1000),
        context_budget_bytes=num("CONTEXT_BUDGET_BYTES", defaults.context_budget_bytes, 4096, 4_000_000),
        keep_images=num("KEEP_IMAGES", defaults.keep_images, 0, 100),
        app_timezone=_read(env, "APP_TIMEZONE", defaults.app_timezone),
        extra_control_tags=extra_tags,
        planner_enabled=planner_enabled,
        tool_max_rounds=num("TOOL_MAX_ROUNDS", defaults.tool_max_rounds, 1, 32),
        tool_timeout=num("TOOL_TIMEOUT", defaults.tool_timeout, 1, 600, integer=False),
        tool_build_timeout=num("TOOL_BUILD_TIMEOUT", defaults.tool_build_timeout, 6, 900, integer=False),
        tool_max_output=num("TOOL_MAX_OUTPUT", defaults.tool_max_output, 4000, 100_000),
        tool_max_calls=num("TOOL_MAX_CALLS", defaults.tool_max_calls, 1, 500),
        tool_output_budget=num("TOOL_OUTPUT_BUDGET", defaults.tool_output_budget, 4000, 1_000_000),
        solver_concurrency=num("SOLVER_CONCURRENCY", defaults.solver_concurrency, 1, 16),
        solver_workers=num("SOLVER_WORKERS", defaults.solver_workers, 1, 16),
        solver_seed=num("SOLVER_SEED", defaults.solver_seed, 0, 2_147_483_647),
        solver_dtime_min=num("SOLVER_DTIME_MIN", defaults.solver_dtime_min, 0.1, 600, integer=False),
        solver_dtime_max=num("SOLVER_DTIME_MAX", defaults.solver_dtime_max, 0.1, 600, integer=False),
        solver_wall_max=num("SOLVER_WALL_MAX", defaults.solver_wall_max, 1, 600, integer=False),
        solver_wait_max=num("SOLVER_WAIT_MAX", defaults.solver_wait_max, 1, 895, integer=False),
        solver_gap=num("SOLVER_GAP", defaults.solver_gap, 0, 0.5, integer=False),
        solver_max_terms=num("SOLVER_MAX_TERMS", defaults.solver_max_terms, 10_000, 50_000_000),
        max_model_size=num("MAX_MODEL_SIZE", defaults.max_model_size, 10_000, 50_000_000),
        max_candidates=num("MAX_CANDIDATES", defaults.max_candidates, 1000, 1_000_000),
        grid_minutes=num("GRID_MINUTES", defaults.grid_minutes, min(GRID_MINUTES_ALLOWED), max(GRID_MINUTES_ALLOWED)),
        horizon_days_min=num("HORIZON_DAYS_MIN", defaults.horizon_days_min, 7, 120),
        horizon_days_max=num("HORIZON_DAYS_MAX", defaults.horizon_days_max, 7, 120),
        max_tasks=num("MAX_TASKS", defaults.max_tasks, 1, 5000),
        max_tasks_total=num("MAX_TASKS_TOTAL", defaults.max_tasks_total, 1, 50_000),
        max_rules=num("MAX_RULES", defaults.max_rules, 1, 1000),
        max_events=num("MAX_EVENTS", defaults.max_events, 1, 1000),
        max_courses=num("MAX_COURSES", defaults.max_courses, 1, 1000),
        confirm_delete_min=num("CONFIRM_DELETE_MIN", defaults.confirm_delete_min, 0, 1000),
        confirm_timeout=num("CONFIRM_TIMEOUT", defaults.confirm_timeout, 1, 3600, integer=False),
        schedule_keep_versions=num("SCHEDULE_KEEP_VERSIONS", defaults.schedule_keep_versions, 1, 1000),
        digest_max_bytes=num("DIGEST_MAX_BYTES", defaults.digest_max_bytes, 1000, 100_000),
    )

    try:  # неверный пояс лучше увидеть при старте, чем в первом же ходе
        ZoneInfo(settings.app_timezone)
    except (ZoneInfoNotFoundError, ValueError, OSError):
        raise ConfigError(f"APP_TIMEZONE: неизвестный часовой пояс {settings.app_timezone!r}") from None

    if settings.grid_minutes not in GRID_MINUTES_ALLOWED:
        allowed = ", ".join(map(str, GRID_MINUTES_ALLOWED))
        raise ConfigError(f"GRID_MINUTES: допустимо одно из {allowed} (делитель часа); получено {settings.grid_minutes}")
    settings.validate_consistency()
    if settings.is_production:
        settings.validate_production()
    return settings
