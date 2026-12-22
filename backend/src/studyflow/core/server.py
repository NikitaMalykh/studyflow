from __future__ import annotations

import logging
import sys

import uvicorn

from .app import create_app
from .config import ConfigError, Settings, load_settings


class StudyflowServer(uvicorn.Server):
    """Перед обычной остановкой uvicorn останавливает ходы и закрывает стримы.

    uvicorn перед выходом ждёт закрытия всех соединений, а стрим событий сам не закончится, поэтому
    без этого SIGTERM зависал бы до таймаута, а частичные ответы терялись. Здесь сначала ходы
    получают «стоп» и записывают то, что успели, подписчики получают `turn_end` и `bye`, и только
    после этого uvicorn закрывает соединения.
    """

    async def shutdown(self, sockets=None) -> None:  # noqa: ANN001
        manager = getattr(self.config.app.state, "manager", None)
        if manager is not None:
            await manager.drain()
        await super().shutdown(sockets)


def build_server(settings: Settings, app=None, *, port: int | None = None) -> StudyflowServer:
    app = app or create_app(settings)
    config = uvicorn.Config(
        app,
        host=settings.listen_host,
        port=settings.listen_port if port is None else port,
        # Состояние ходов живёт в памяти процесса, поэтому процесс один: несколько воркеров
        # не увидели бы чужие ходы и отмены. Второй экземпляр не запустится — порт занят.
        timeout_graceful_shutdown=5,
        timeout_keep_alive=30,
        proxy_headers=False,  # за сервисом нет прокси: заголовкам X-Forwarded-* доверять некому
        server_header=False,
        access_log=False,
        log_level="info",
        lifespan="on",
    )
    return StudyflowServer(config)


def main() -> None:
    try:
        settings = load_settings()
    except ConfigError as exc:
        print(f"Ошибка настроек: {exc}", file=sys.stderr)
        raise SystemExit(2) from None
    logging.basicConfig(level=logging.INFO, format="%(asctime)s %(levelname)s %(name)s: %(message)s")
    server = build_server(settings)
    server.run()
    if not server.started:  # не удалось занять порт или упал lifespan
        raise SystemExit(1)
