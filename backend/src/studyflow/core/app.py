from __future__ import annotations

import logging
from contextlib import asynccontextmanager
from typing import TYPE_CHECKING

from fastapi import FastAPI
from fastapi.exceptions import RequestValidationError
from starlette.exceptions import HTTPException as StarletteHTTPException
from starlette.types import ASGIApp, Message, Receive, Scope, Send

from ..api import api
from .config import Settings
from ..chat.images import ImageLimits, ImageProcessor
from ..llm.client import LlmClient, make_llm
from .migrate import migrate
from ..storage.store import PgStore, Store
from ..chat.turns import TurnManager

if TYPE_CHECKING:  # pragma: no cover
    from studyflow.solver.problem import SolverRunner

log = logging.getLogger(__name__)


class SecurityHeaders:
    """Чистый ASGI-middleware (без BaseHTTPMiddleware: тот мешает стримингу и обнаружению обрыва)."""

    def __init__(self, app: ASGIApp) -> None:
        self.app = app

    async def __call__(self, scope: Scope, receive: Receive, send: Send) -> None:
        if scope["type"] != "http":
            await self.app(scope, receive, send)
            return

        async def send_with_headers(message: Message) -> None:
            if message["type"] == "http.response.start":
                headers = message.setdefault("headers", [])
                present = {name.lower() for name, _ in headers}
                if b"cache-control" not in present:
                    headers.append((b"cache-control", b"no-store"))
                headers.append((b"x-content-type-options", b"nosniff"))
            await send(message)

        await self.app(scope, receive, send_with_headers)


def _make_solver(settings: Settings, runner: SolverRunner | None) -> SolverRunner | None:
    """Решатель сервиса: переданный снаружи, иначе `ThreadRunner` из настроек; без планировщика — `None`.

    Импорт `ThreadRunner` отложен в ветку: при `PLANNER_ENABLED=0` из `solver/` не загружается ничего, а
    `ortools` тем более (сервис ведёт себя ровно как на этапе «чат»). Переданный решатель при выключенном
    планировщике не используется.
    """
    if not settings.planner_enabled:
        return None
    if runner is not None:
        return runner
    from studyflow.solver.runner import ThreadRunner

    return ThreadRunner.from_settings(settings)


def _prewarm(solver: SolverRunner | None) -> None:
    """Фоновый прогрев решателя (импорт `ortools`, ≈0,6 с), чтобы первое решение не платило за него.

    Метод есть только у настоящего `ThreadRunner` (у `FakeRunner` его нет) и возвращается сразу: работает отдельный
    поток. Сбой прогрева не мешает старту: первое решение импортирует всё нужное само.
    """
    prewarm = getattr(solver, "prewarm", None)
    if prewarm is None:
        return
    try:
        prewarm()
    except Exception as exc:  # noqa: BLE001 — прогрев необязателен
        log.warning("прогрев решателя не запустился: %s", type(exc).__name__)


async def _close_solver(solver: SolverRunner) -> None:
    try:
        await solver.close()
    except Exception as exc:  # noqa: BLE001 — остановка сервиса должна дойти до конца
        log.warning("не удалось остановить решатель: %s", type(exc).__name__)


def create_app(
    settings: Settings,
    *,
    store: Store | None = None,
    llm: LlmClient | None = None,
    runner: SolverRunner | None = None,
) -> FastAPI:
    """`store`, `llm` и `runner` подставляются в тестах; в работе создаются из настроек при старте.

    Планировщик (`settings.planner_enabled`): создаётся `ThreadRunner` (если `runner` не передан), он прогревается в
    фоне, передаётся автомату ходов и лежит в `app.state.runner`. Хранилище получает те же `settings` — пояс и часы
    занятий по умолчанию, пределы. Остановка: сначала `manager.shutdown()` (активные ходы получают «Стоп», затем
    закрываются клиент ЛЛМ и хранилище), после него — решатель: он больше никому не нужен.
    """

    @asynccontextmanager
    async def lifespan(app: FastAPI):
        owned_store = store
        if owned_store is None:
            owned_store = await PgStore.connect(settings.database_url, settings=settings)
            applied = await migrate(owned_store.pool, settings.migrations_dir)
            if applied:
                log.info("применены миграции: %s", ", ".join(applied))
        solver = _make_solver(settings, runner)
        try:  # решатель закрывается при любом исходе: и после остановки, и если старт не удался
            manager = TurnManager(settings, owned_store, llm or make_llm(settings), runner=solver)
            app.state.manager = manager
            app.state.runner = solver
            app.state.images = ImageProcessor(
                ImageLimits(settings.max_pixels, settings.max_aspect, settings.image_max_side, settings.jpeg_quality),
                workers=settings.image_workers,
            )
            await manager.startup()
            _prewarm(solver)
            try:
                yield
            finally:
                await manager.shutdown()
        finally:
            if solver is not None:
                await _close_solver(solver)

    # Документация и схема отключены: сервис внутренний, лишних описаний наружу не отдаём.
    app = FastAPI(title="studyflow-llm", docs_url=None, redoc_url=None, openapi_url=None, lifespan=lifespan)
    app.state.settings = settings
    app.add_exception_handler(api.ApiError, api.handle_api_error)
    app.add_exception_handler(StarletteHTTPException, api.handle_http_error)
    app.add_exception_handler(RequestValidationError, api.handle_validation_error)
    app.add_exception_handler(Exception, api.handle_unexpected)
    app.add_middleware(SecurityHeaders)
    app.include_router(api.router)
    app.include_router(api.open_router)
    return app
