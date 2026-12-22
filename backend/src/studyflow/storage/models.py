from __future__ import annotations

from collections.abc import Mapping, Sequence
from dataclasses import dataclass
from datetime import datetime
from typing import Any

from ..planner.model import PlannerCommit

# Трасса хода — сообщения в формате API (assistant с tool_calls, tool, …, итоговый assistant), без
# размышлений; `None` — инструментов не было.
Trace = Sequence[Mapping[str, Any]]


@dataclass(frozen=True, slots=True)
class ImageRef:
    """Картинка сообщения, как её видит клиент: id и размеры хранимого файла."""

    id: str
    w: int
    h: int


@dataclass(frozen=True, slots=True)
class NewImage:
    """Обработанная картинка, готовая к записи (уже перекодирована в JPEG)."""

    id: str
    mime: str
    width: int
    height: int
    data: bytes

    def ref(self) -> ImageRef:
        return ImageRef(self.id, self.width, self.height)


@dataclass(frozen=True, slots=True)
class StoredMessage:
    """Сообщение из БД. `content` — поле `content` сообщения в формате OpenAI."""

    id: int
    turn_id: str
    role: str
    content: Any
    created_at: datetime
    client_msg_id: str | None = None  # у user
    status: str | None = None  # у assistant: done | cancelled | length
    images: tuple[ImageRef, ...] = ()


@dataclass(frozen=True, slots=True)
class Page:
    messages: list[StoredMessage]  # по возрастанию id
    has_more: bool


@dataclass(frozen=True, slots=True)
class TurnRecord:
    """Всё, что записывается одной транзакцией по завершении хода."""

    turn_id: str
    user_id: str
    client_msg_id: str
    status: str  # done | cancelled | length
    user_content: Any  # str | list[part]; картинки — как attachment://<id>
    images: tuple[NewImage, ...]
    assistant_text: str
    model: str | None
    usage: dict[str, Any] | None
    trace: Trace | None = None  # трасса инструментов хода; пишется в turns.trace (jsonb)
    planner: PlannerCommit | None = None  # правки планировщика: той же транзакцией, что и ход


@dataclass(frozen=True, slots=True)
class StoredTurn:
    """Сохранённый ход — для ответа на повтор запроса."""

    turn_id: str
    client_msg_id: str
    status: str
    user_text: str
    images: tuple[ImageRef, ...]


@dataclass(frozen=True, slots=True)
class CtxRow:
    """Строка истории для сборки запроса к модели."""

    id: int
    role: str
    content: Any
    trace: Trace | None = None  # у строк ассистента — трасса хода, если инструменты вызывались


@dataclass(frozen=True, slots=True)
class Context:
    window_start: int | None
    rows: list[CtxRow]  # по возрастанию id


@dataclass(frozen=True, slots=True)
class AttachmentData:
    mime: str
    data: bytes


ATTACHMENT_PREFIX = "attachment://"


def content_text(content: Any) -> str:
    """Текст сообщения: строка как есть либо склейка текстовых частей."""
    if isinstance(content, str):
        return content
    if isinstance(content, list):
        return "".join(
            part.get("text", "")
            for part in content
            if isinstance(part, dict) and part.get("type") == "text"
        )
    return ""


def content_image_ids(content: Any) -> list[str]:
    """Идентификаторы картинок сообщения в порядке частей."""
    ids: list[str] = []
    if isinstance(content, list):
        for part in content:
            if isinstance(part, dict) and part.get("type") == "image_url":
                url = (part.get("image_url") or {}).get("url", "")
                if isinstance(url, str) and url.startswith(ATTACHMENT_PREFIX):
                    ids.append(url[len(ATTACHMENT_PREFIX):])
    return ids


def user_content(text: str, images: tuple[NewImage, ...] | list[NewImage]) -> Any:
    """Содержимое сообщения пользователя для хранения: строка либо части OpenAI."""
    if not images:
        return text
    parts: list[dict[str, Any]] = []
    if text:
        parts.append({"type": "text", "text": text})
    for image in images:
        parts.append({"type": "image_url", "image_url": {"url": f"{ATTACHMENT_PREFIX}{image.id}"}})
    return parts
