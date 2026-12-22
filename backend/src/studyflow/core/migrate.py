from __future__ import annotations

import logging
from pathlib import Path

import asyncpg

log = logging.getLogger(__name__)

_LOCK_KEY = 0x53545544  # «STUD»
ORDER = ("chat.sql", "plan.sql", "no_work_hours.sql", "event_priority.sql", "event_skip_dates.sql", "task_notes.sql")  # порядок применения; новая миграция — новый файл и имя в конце списка
# Прежние имена в журнале уже развёрнутых баз: без переименования файлы применились бы повторно.
_RENAMED = {"0001_init.sql": "chat.sql", "0002_planner.sql": "plan.sql"}


def default_migrations_dir() -> Path:
    # studyflow/core/migrate.py → studyflow/migrations (папка ставится вместе с пакетом)
    return Path(__file__).resolve().parents[1] / "migrations"


async def migrate(pool: asyncpg.Pool, directory: str | Path | None = None) -> list[str]:
    """Применить новые миграции; вернуть имена применённых."""
    folder = Path(directory) if directory else default_migrations_dir()
    files = [folder / name for name in ORDER]
    for path in files:
        if not path.is_file():
            raise FileNotFoundError(f"нет миграции {path}")

    applied: list[str] = []
    async with pool.acquire() as conn:
        await conn.execute("SELECT pg_advisory_lock($1)", _LOCK_KEY)
        try:
            await conn.execute(
                "CREATE TABLE IF NOT EXISTS schema_migrations ("
                " version text PRIMARY KEY, applied_at timestamptz NOT NULL DEFAULT now())"
            )
            for old, new in _RENAMED.items():
                await conn.execute("UPDATE schema_migrations SET version = $2 WHERE version = $1", old, new)
            done = {row["version"] for row in await conn.fetch("SELECT version FROM schema_migrations")}
            for path in files:
                if path.name in done:
                    continue
                log.info("применяю миграцию %s", path.name)
                async with conn.transaction():
                    await conn.execute(path.read_text(encoding="utf-8"))
                    await conn.execute("INSERT INTO schema_migrations (version) VALUES ($1)", path.name)
                applied.append(path.name)
        finally:
            await conn.execute("SELECT pg_advisory_unlock($1)", _LOCK_KEY)
    return applied
