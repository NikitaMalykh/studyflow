from __future__ import annotations

import datetime as dt
from collections import defaultdict
from collections.abc import Iterable, Mapping
from dataclasses import dataclass
from typing import Final

_NO_DEADLINE: Final = dt.datetime.max.replace(tzinfo=dt.UTC)


@dataclass(frozen=True, slots=True)
class Placed:
    """Сессия, выбранная решателем: слот начала либо `None`, если окно простое и время назначает укладка."""

    task: int
    window: int
    size: int
    start: int | None = None

    def __post_init__(self) -> None:
        if self.size < 1:
            raise ValueError(f"сессия T{self.task}: размер {self.size} слотов — нужен хотя бы один")


def normalize(
    placed: Iterable[Placed],
    window_lo: Mapping[int, int],
    window_hi: Mapping[int, int],
    rank: Mapping[int, int],
    deadline: Mapping[int, dt.datetime | None],
) -> list[tuple[int, int, int]]:
    """Сессии `(задача, начало, конец)` в слотах по возрастанию начала.

    `window_lo`, `window_hi` — границы окон по их номерам; `rank` — глубина задачи в графе порядка (нет в словаре —
    0); `deadline` — срок задачи (нет в словаре или `None` — без срока). Окно либо целиком простое (у всех сессий
    `start is None`), либо целиком сложное (у всех время задано) — смесь означает ошибку сборки (`ValueError`), как и
    сессии, не помещающиеся в окно.
    """
    by_window: dict[int, list[Placed]] = defaultdict(list)
    for session in placed:
        by_window[session.window].append(session)
    out: list[tuple[int, int, int]] = []
    for window in sorted(by_window):
        sessions = by_window[window]
        lo, hi = window_lo[window], window_hi[window]
        timed = [session.start is not None for session in sessions]
        if all(timed):
            out.extend((session.task, session.start, session.start + session.size) for session in sessions)  # type: ignore[operator]
            continue
        if any(timed):
            raise ValueError(f"окно {window}: время задано не у всех сессий")
        sessions.sort(key=lambda s: (rank.get(s.task, 0), deadline.get(s.task) or _NO_DEADLINE, s.task))
        cursor = lo
        for session in sessions:
            out.append((session.task, cursor, cursor + session.size))
            cursor += session.size
        if cursor > hi:
            raise ValueError(f"окно {window}: сессии занимают {cursor - lo} слотов при длине {hi - lo}")
    out.sort(key=lambda item: (item[1], item[0], item[2]))
    return out
