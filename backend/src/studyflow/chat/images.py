from __future__ import annotations

import asyncio
import io
import uuid
import warnings
from dataclasses import dataclass

from PIL import Image, ImageOps

from ..storage.models import NewImage

_FORMATS = ("JPEG", "PNG", "WEBP")

# Размеры между лимитом Pillow и нашим мы всё равно проверяем сами, предупреждение лишнее.
warnings.filterwarnings("ignore", category=Image.DecompressionBombWarning)


class InvalidImage(ValueError):
    """Файл нельзя принять как картинку; `reason` — для логов, клиенту уходит `invalid_image`."""

    def __init__(self, reason: str) -> None:
        super().__init__(reason)
        self.reason = reason


@dataclass(frozen=True, slots=True)
class ImageLimits:
    max_pixels: int = 40_000_000
    max_aspect: float = 100.0
    max_side: int = 1568
    jpeg_quality: int = 85


def _check_dimensions(width: int, height: int, limits: ImageLimits) -> None:
    if width < 1 or height < 1:
        raise InvalidImage("empty")
    if width * height > limits.max_pixels:
        raise InvalidImage("too_many_pixels")
    if max(width, height) / min(width, height) > limits.max_aspect:
        raise InvalidImage("extreme_aspect")


def _to_rgb(image: Image.Image) -> Image.Image:
    """Привести к RGB; прозрачность заливается белым."""
    if image.mode in ("I;16", "I;16L", "I;16B", "I;16N", "I"):
        try:  # 16-битные серые PNG: стандартное преобразование обрезало бы значения до белого
            return image.point(lambda value: value * (1 / 256)).convert("L").convert("RGB")
        except Exception:
            return image.convert("RGB")
    if image.mode in ("RGBA", "LA", "PA") or (image.mode == "P" and "transparency" in image.info):
        rgba = image.convert("RGBA")
        canvas = Image.new("RGB", rgba.size, (255, 255, 255))
        canvas.paste(rgba, mask=rgba.getchannel("A"))
        return canvas
    return image.convert("RGB")


def _configure_pillow(limits: ImageLimits) -> None:
    # Pillow бросает DecompressionBombError при размере больше 2×MAX_IMAGE_PIXELS уже в Image.open,
    # до выделения памяти (WebP выделяет холст при создании декодера). Подгоняем порог под наш лимит.
    Image.MAX_IMAGE_PIXELS = max(1, limits.max_pixels // 2)


def process_image(raw: bytes, limits: ImageLimits | None = None) -> NewImage:
    """Принять файл как картинку или отклонить. Синхронная и тяжёлая: вызывать в потоке."""
    limits = limits or ImageLimits()
    _configure_pillow(limits)
    try:
        with Image.open(io.BytesIO(raw), formats=_FORMATS) as source:
            width, height = source.size  # из заголовка, без распаковки
            _check_dimensions(width, height, limits)
            if getattr(source, "n_frames", 1) > 1:
                source.seek(0)  # анимация → первый кадр
            if source.format == "JPEG":
                # Декодер сразу отдаёт уменьшенную версию: быстрее и дешевле по памяти.
                source.draft("RGB", (limits.max_side, limits.max_side))
            source.load()
            image = ImageOps.exif_transpose(source)
            image = _to_rgb(image)
    except InvalidImage:
        raise
    except Image.DecompressionBombError:
        raise InvalidImage("too_many_pixels") from None
    except Exception as exc:  # битый файл, неподдерживаемый формат…
        raise InvalidImage(f"unreadable:{type(exc).__name__}") from None

    image.thumbnail((limits.max_side, limits.max_side), Image.Resampling.LANCZOS)
    out = io.BytesIO()
    # Без exif/icc: метаданные не сохраняются. 4:4:4 — чтобы не мылился мелкий цветной текст.
    image.save(out, "JPEG", quality=limits.jpeg_quality, subsampling=0, optimize=True)
    return NewImage(
        id=str(uuid.uuid4()),
        mime="image/jpeg",
        width=image.width,
        height=image.height,
        data=out.getvalue(),
    )


class ImageProcessor:
    """Обработка в потоках с ограничением параллелизма: декодирование 40 Мп занимает сотни МБ."""

    def __init__(self, limits: ImageLimits, workers: int = 2) -> None:
        self._limits = limits
        self._semaphore = asyncio.Semaphore(max(1, workers))

    async def process(self, raw: bytes) -> NewImage:
        """Место в семафоре отпускает сам поток, когда закончил: поток не прервать, и отмена ожидания (таймаут
        загрузки) не должна открывать дорогу новому декодированию, пока старое ещё держит память."""
        loop = asyncio.get_running_loop()
        await self._semaphore.acquire()

        def work() -> NewImage:
            try:
                return process_image(raw, self._limits)
            finally:
                loop.call_soon_threadsafe(self._semaphore.release)

        try:
            job = loop.run_in_executor(None, work)
        except BaseException:
            self._semaphore.release()
            raise
        job.add_done_callback(lambda done: done.cancelled() or done.exception())  # без «exception was never retrieved»
        return await asyncio.shield(job)  # отмена не снимает задание, ещё стоящее в очереди пула: место вернёт только оно
