from __future__ import annotations

import asyncio
import hmac
import logging
import re
import traceback
from typing import Any

from fastapi import APIRouter, Depends, Request
from fastapi.responses import JSONResponse, Response, StreamingResponse
from starlette.datastructures import UploadFile
from starlette.exceptions import HTTPException as StarletteHTTPException
from starlette.requests import ClientDisconnect

from . import public
from ..core.config import Settings
from ..chat.images import ImageProcessor, InvalidImage
from ..storage.models import NewImage
from ..planner.limits import TASK_NOTE_MAX
from ..planner.values import ArgError, parse_timezone
from ..chat.sanitize import clean_text
from ..storage.store import describe_error
from ..chat.turns import Busy, Replay, TurnInProgress, TurnManager, Unavailable

log = logging.getLogger(__name__)

_USER_ID = re.compile(r"^[A-Za-z0-9._:@-]{1,128}$")
_UUID = re.compile(r"^[0-9a-f]{8}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{12}$")
_MAX_ID = 2**63 - 1
_TASK_ID = re.compile(r"^T[1-9][0-9]{0,5}$")
_UNSTORABLE_NOTE = re.compile("[\x00\ud800-\udfff]")  # NUL и одиночный суррогат в text не записать: 422, а не 503
_PART_LIMIT = 256 * 1024  # потолок для нетекстовых частей формы; текст до 16 000 символов — не больше 64 КиБ


class ApiError(Exception):
    def __init__(self, status: int, code: str, headers: dict[str, str] | None = None) -> None:
        super().__init__(f"{status} {code}")
        self.status = status
        self.code = code
        self.headers = headers


# обработчики ошибок: во всех случаях тело — {"error":{"code":…}}, ничего лишнего


async def handle_api_error(_request: Request, exc: ApiError) -> JSONResponse:
    return JSONResponse(public.error_body(exc.code), status_code=exc.status, headers=exc.headers)


async def handle_http_error(_request: Request, exc: StarletteHTTPException) -> JSONResponse:
    # Неизвестный маршрут и неверный метод выглядят одинаково: ни подсказок, ни текста от фреймворка.
    return JSONResponse(public.error_body("not_found"), status_code=404)


async def handle_validation_error(_request: Request, _exc: Exception) -> JSONResponse:
    return JSONResponse(public.error_body("bad_request"), status_code=400)  # FastAPI эхом вернул бы вход


async def handle_unexpected(_request: Request, exc: Exception) -> JSONResponse:
    log.error("необработанное исключение в запросе", exc_info=exc)
    return JSONResponse(public.error_body("internal"), status_code=500)


# зависимости


def manager_of(request: Request) -> TurnManager:
    return request.app.state.manager


def settings_of(request: Request) -> Settings:
    return request.app.state.settings


def require_internal(request: Request) -> None:
    expected = settings_of(request).internal_token.encode()
    given = request.headers.get("x-internal-token", "").encode()
    if not hmac.compare_digest(given, expected):  # за постоянное время
        raise ApiError(401, "unauthorized")


def current_user(request: Request) -> str:
    user_id = request.headers.get("x-user-id", "")
    if not _USER_ID.match(user_id):
        raise ApiError(400, "bad_request")
    return user_id


def _uuid(value: object) -> str:
    if not isinstance(value, str) or not _UUID.match(value):
        raise ApiError(400, "bad_request")
    return value


async def _drain(request: Request, limit: int) -> None:
    """Дочитать и выбросить тело, чтобы клиент, передающий загрузку потоком, не получил разрыв соединения.

    Клиент, который прислал `Expect: 100-continue`, тело ещё не отправлял: ему достаточно окончательного
    ответа (так шлюз и отказывается от лишней передачи). Читать нечего, а первый же `receive()` сам
    отправил бы «100 Continue» и заставил передавать мегабайты, которые мы сразу выбросим.
    """
    if request.headers.get("expect", "").lower() == "100-continue":
        return
    total = 0
    try:
        async for chunk in request.stream():
            total += len(chunk)
            if total > limit:
                return
    except Exception:  # noqa: BLE001 — клиент ушёл или тело оборвано: отвечать уже некому
        return


router = APIRouter(prefix="/internal", dependencies=[Depends(require_internal)])
open_router = APIRouter(prefix="/internal")


# POST /internal/chat/turns


@router.post("/chat/turns")
async def create_turn(request: Request, user_id: str = Depends(current_user)) -> Response:
    s, manager = settings_of(request), manager_of(request)
    client_msg_id = _uuid(request.headers.get("x-client-msg-id"))
    if not request.headers.get("content-type", "").lower().startswith("multipart/form-data"):
        await _drain(request, s.max_body_bytes)
        raise ApiError(415, "unsupported_media_type")
    length = request.headers.get("content-length")
    if length is None:
        raise ApiError(411, "length_required")
    if not length.isdigit():
        raise ApiError(400, "bad_request")
    if int(length) > s.max_body_bytes:
        raise ApiError(413, "payload_too_large")

    try:
        reservation = await manager.reserve(user_id, client_msg_id)
    except (TurnInProgress, Busy, Unavailable) as exc:
        await _drain(request, s.max_body_bytes)
        if isinstance(exc, TurnInProgress):
            raise ApiError(409, "turn_in_progress") from None
        raise ApiError(503, "busy" if isinstance(exc, Busy) else "service_unavailable") from None
    except Exception:
        log.exception("не удалось занять слот хода")
        await _drain(request, s.max_body_bytes)
        raise ApiError(503, "service_unavailable") from None
    if isinstance(reservation, Replay):
        await _drain(request, s.max_body_bytes)
        return JSONResponse(reservation.info, status_code=200)

    started = False
    form = None
    try:
        async with asyncio.timeout(s.upload_timeout):
            form, text, uploads = await _read_form(request, s)
            images = await _process_images(request.app.state.images, uploads, s)
        try:
            info = manager.begin(reservation, text, images)
        except Busy:
            raise ApiError(503, "busy") from None
        except Unavailable:
            raise ApiError(503, "service_unavailable") from None
        started = True
        return JSONResponse(info, status_code=202)
    except ClientDisconnect:
        return Response(status_code=204)  # клиент ушёл; слот освободит `finally`
    except TimeoutError:
        raise ApiError(400, "bad_request") from None
    finally:
        if not started:
            manager.release(reservation)  # в том числе при отмене задачи: слот пользователя не зависнет
        if form is not None:
            await form.close()


async def _read_form(request: Request, s: Settings) -> tuple[Any, str, list[UploadFile]]:
    try:
        form = await request.form(max_files=s.max_images + 1, max_fields=3, max_part_size=_PART_LIMIT)
    except StarletteHTTPException as exc:  # превышены лимиты разбора multipart
        detail = str(exc.detail)
        if "files" in detail:
            raise ApiError(422, "too_many_images") from None
        if "fields" in detail:
            raise ApiError(422, "invalid_request") from None
        if "size" in detail:
            raise ApiError(422, "text_too_long") from None
        raise ApiError(400, "bad_request") from None

    texts: list[str] = []
    uploads: list[UploadFile] = []
    for name, value in form.multi_items():
        if name == "text" and isinstance(value, str):
            texts.append(value)
        elif name == "images" and isinstance(value, UploadFile):
            if value.size == 0 and not value.filename:
                continue  # браузер присылает пустую часть, если файл не выбран
            uploads.append(value)
        elif name == "images" and value == "":
            continue  # то же самое, но разобранное как пустое строковое поле
        else:
            await form.close()
            raise ApiError(422, "invalid_request")  # лишние поля, `text` файлом, `images` строкой

    try:
        if len(texts) > 1:
            raise ApiError(422, "invalid_request")
        text = clean_text(texts[0]).strip() if texts else ""
        if len(text) > s.max_text_chars:
            raise ApiError(422, "text_too_long")
        if len(uploads) > s.max_images:
            raise ApiError(422, "too_many_images")
        if not text and not uploads:
            raise ApiError(422, "empty_message")
    except ApiError:
        await form.close()
        raise
    return form, text, uploads


async def _process_images(processor: ImageProcessor, uploads: list[UploadFile], s: Settings) -> list[NewImage]:
    images: list[NewImage] = []
    for upload in uploads:
        if upload.size is not None and upload.size > s.max_image_bytes:
            raise ApiError(413, "payload_too_large")
        raw = await upload.read()
        if len(raw) > s.max_image_bytes:
            raise ApiError(413, "payload_too_large")
        try:
            images.append(await processor.process(raw))
        except InvalidImage as exc:
            log.info("картинка отклонена: %s", exc.reason)
            raise ApiError(422, "invalid_image") from None
    return images


# остальные операции


@router.post("/chat/cancel")
async def cancel_turn(request: Request, user_id: str = Depends(current_user)) -> JSONResponse:
    try:
        body = await request.json()
    except Exception:  # noqa: BLE001 — любое нечитаемое тело — 400
        raise ApiError(400, "bad_request") from None
    turn_id = _uuid(body.get("turn_id") if isinstance(body, dict) else None)
    manager_of(request).cancel(user_id, turn_id)  # всегда успех: итог сообщит turn_end
    return JSONResponse({"ok": True})


@router.post("/chat/clear")
async def clear_chat(request: Request, user_id: str = Depends(current_user)) -> JSONResponse:
    """Очистить переписку с моделью; план и профиль остаются. Идёт ход — `409 turn_in_progress`."""
    try:
        await manager_of(request).clear_chat(user_id)
    except TurnInProgress:
        raise ApiError(409, "turn_in_progress") from None
    except Unavailable:
        raise ApiError(503, "service_unavailable") from None
    except Exception as exc:  # noqa: BLE001 — любой сбой хранилища для клиента одинаков: 503
        _log_failure("не удалось очистить чат", exc)
        raise ApiError(503, "service_unavailable") from None
    return JSONResponse({"ok": True})


@router.get("/chat/events")
async def chat_events(request: Request, user_id: str = Depends(current_user)) -> StreamingResponse:
    try:
        subscriber = await manager_of(request).subscribe(user_id)  # снимок строится до начала ответа: сбой БД → 503
    except Unavailable:
        raise ApiError(503, "service_unavailable") from None
    except Exception:
        log.exception("не удалось открыть стрим")
        raise ApiError(503, "service_unavailable") from None
    return StreamingResponse(
        subscriber.stream(),
        media_type="text/event-stream",
        headers={"Cache-Control": "no-store, no-transform", "X-Accel-Buffering": "no"},
    )


def _int_param(request: Request, name: str, *, default: int | None = None) -> int:
    raw = request.query_params.get(name)
    if raw is None:
        if default is None:
            raise ApiError(400, "bad_request")
        return default
    if not raw.isascii() or not raw.isdigit() or len(raw) > 19 or int(raw) > _MAX_ID:
        raise ApiError(400, "bad_request")
    return int(raw)


@router.get("/chat/history")
async def chat_history(request: Request, user_id: str = Depends(current_user)) -> JSONResponse:
    s = settings_of(request)
    before = _int_param(request, "before")
    limit = _int_param(request, "limit", default=s.history_default)
    try:
        page = await manager_of(request).history(user_id, before, limit)
    except Exception:
        log.exception("не удалось прочитать историю")
        raise ApiError(503, "service_unavailable") from None
    return JSONResponse({"messages": public.page(page.messages), "has_more": page.has_more})


@router.get("/chat/attachments/{attachment_id}")
async def chat_attachment(request: Request, attachment_id: str, user_id: str = Depends(current_user)) -> Response:
    if not _UUID.match(attachment_id):
        raise ApiError(404, "not_found")
    try:
        blob = await manager_of(request).get_attachment(user_id, attachment_id)
    except Exception:
        log.exception("не удалось прочитать картинку")
        raise ApiError(503, "service_unavailable") from None
    if blob is None:
        raise ApiError(404, "not_found")
    return Response(
        blob.data,
        media_type=blob.mime,
        headers={
            "Cache-Control": "private, max-age=31536000, immutable",
            "Content-Disposition": "inline",
            "Cross-Origin-Resource-Policy": "same-origin",
        },
    )


# GET /internal/plan


def _log_failure(what: str, exc: BaseException) -> None:
    """В журнал — тип исключения, `sqlstate` и кадры стека, без текста: asyncpg кладёт в него данные пользователя."""
    log.error("%s: %s\n%s", what, describe_error(exc), "".join(traceback.format_tb(exc.__traceback__)))


@router.get("/plan")
async def get_plan(request: Request, user_id: str = Depends(current_user)) -> JSONResponse:
    """Plan: сохранённое состояние планировщика пользователя, все 9 полей верхнего уровня.

    Рабочая копия идущего хода сюда не попадает: читается только хранилище, правки хода появятся после его
    `turn_end` (событие `plan`). Ответ не кэшируется (`Cache-Control: no-store` ставит middleware). Планировщик
    выключен — маршрута как будто нет: `404 not_found`, как на этапе «чат».
    """
    s, manager = settings_of(request), manager_of(request)
    if not s.planner_enabled:
        raise ApiError(404, "not_found")
    try:
        await manager.roll_day(user_id)  # дата сменилась — окно планирования сдвигается при первом открытии
    except Exception as exc:  # noqa: BLE001 — план всё равно отдаётся: его перестроит ближайший ход
        _log_failure("не удалось сдвинуть окно планирования", exc)
    try:
        state = await manager.store.load_planner(user_id)
        notes = await manager.store.task_notes(user_id)  # отдельное чтение: заметки вне данных планировщика
    except Exception as exc:  # noqa: BLE001 — любой сбой хранилища для клиента одинаков: 503
        _log_failure("не удалось прочитать план", exc)
        raise ApiError(503, "service_unavailable") from None
    return JSONResponse(public.plan_view(state, now=manager.clock(), settings=s, notes=notes))


# PUT /internal/plan/timezone


@router.put("/plan/timezone")
async def put_timezone(request: Request, user_id: str = Depends(current_user)) -> JSONResponse:
    """Применить пояс браузера, если пользователь не задал его вручную.
    Повторная запись возвращает applied=false. Во время хода запрос отклоняется с 409."""
    s, manager = settings_of(request), manager_of(request)
    if not s.planner_enabled:
        raise ApiError(404, "not_found")
    try:
        body = await request.json()
    except Exception:  # noqa: BLE001 — любое нечитаемое тело — 400
        raise ApiError(400, "bad_request") from None
    if not isinstance(body, dict) or "timezone" not in body:
        raise ApiError(400, "bad_request")
    try:
        name = parse_timezone(body["timezone"])
    except ArgError:
        raise ApiError(422, "invalid_request") from None
    try:
        change = await manager.set_timezone(user_id, name)
    except TurnInProgress:
        raise ApiError(409, "turn_in_progress") from None
    except Unavailable:
        raise ApiError(503, "service_unavailable") from None
    except ValueError:
        raise ApiError(422, "invalid_request") from None
    except Exception as exc:  # noqa: BLE001 — любой сбой хранилища для клиента одинаков: 503
        _log_failure("не удалось записать часовой пояс", exc)
        raise ApiError(503, "service_unavailable") from None
    return JSONResponse({"ok": True, "timezone": change.timezone, "applied": change.applied})


# PUT /internal/plan/task-note


@router.put("/plan/task-note")
async def put_task_note(request: Request, user_id: str = Depends(current_user)) -> JSONResponse:
    """Сохранить заметку отдельно от плана, без смены ревизии и события SSE.
    Пробельный текст удаляет заметку. Текст заметки нельзя писать в журнал."""
    s, manager = settings_of(request), manager_of(request)
    if not s.planner_enabled:
        raise ApiError(404, "not_found")
    try:
        body = await request.json()
    except Exception:  # noqa: BLE001 — любое нечитаемое тело — 400
        raise ApiError(400, "bad_request") from None
    if not isinstance(body, dict) or not isinstance(body.get("task"), str) or not isinstance(body.get("note"), str):
        raise ApiError(400, "bad_request")
    task, note = body["task"], body["note"]
    if not _TASK_ID.fullmatch(task) or _UNSTORABLE_NOTE.search(note) or len(note) > TASK_NOTE_MAX:
        raise ApiError(422, "invalid_request")
    stored = note if note.strip() else None
    try:
        found = await manager.store.set_task_note(user_id, int(task[1:]), stored)
    except Exception as exc:  # noqa: BLE001 — любой сбой хранилища для клиента одинаков: 503
        _log_failure("не удалось записать заметку задачи", exc)
        raise ApiError(503, "service_unavailable") from None
    if not found:
        raise ApiError(404, "not_found")
    return JSONResponse({"ok": True, "task": task, "note": stored or ""})


# POST /internal/chat/confirm


@router.post("/chat/confirm")
async def confirm_answer(request: Request, user_id: str = Depends(current_user)) -> JSONResponse:
    """Принять ответ на подтверждение. Итог приходит в событии confirm_end.
    Для корректного тела всегда возвращаем 200, чтобы не раскрыть наличие чужого запроса."""
    try:
        body = await request.json()
    except Exception:  # noqa: BLE001 — любое нечитаемое тело — 400
        raise ApiError(400, "bad_request") from None
    if not isinstance(body, dict) or not isinstance(body.get("accept"), bool):
        raise ApiError(400, "bad_request")
    turn_id, confirm_id = _uuid(body.get("turn_id")), _uuid(body.get("confirm_id"))
    try:
        manager_of(request).answer_confirm(user_id, turn_id, confirm_id, body["accept"])
    except Exception as exc:  # noqa: BLE001 — ответ не должен выдавать состояние запроса
        _log_failure("ответ на подтверждение не обработан", exc)
    return JSONResponse({"ok": True})


# GET /internal/health


def _solver_stats(request: Request) -> dict[str, int] | None:
    """`{"running", "queued"}` решателя; `None`, если решателя нет или он не ответил (здоровье не должно падать)."""
    runner = getattr(request.app.state, "runner", None)
    if runner is None:
        return None
    try:
        stats = runner.stats()
        return {"running": int(stats["running"]), "queued": int(stats["queued"])}
    except Exception as exc:  # noqa: BLE001 — проба здоровья отвечает всегда
        log.warning("не удалось получить состояние решателя: %s", type(exc).__name__)
        return None


@open_router.get("/health")
async def health(request: Request) -> JSONResponse:
    """`{"ok", "db"}`; при включённом планировщике ещё `planner: true` и `solver: {running, queued}`.

    При выключенном планировщике этих двух полей нет: ответ тот же, что на этапе «чат». Шлюз и клиент их не читают.
    """
    ok = await manager_of(request).healthy()
    body: dict[str, Any] = {"ok": ok, "db": ok}
    if settings_of(request).planner_enabled:
        body["planner"] = True
        body["solver"] = _solver_stats(request)
    return JSONResponse(body, status_code=200 if ok else 503)
