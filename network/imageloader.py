"""
network/imageloader.py — загрузка и декодирование изображений через Pillow.

Контракт модуля (см. ARCHITECTURE.md): изолирован от parser/history, знает
только про network.http_client (откуда брать байты) и отдаёт наружу декодированные
кадры в формате, который painter-слой (QPainter, будущая сессия) может напрямую
завернуть в QImage — плоский RGBA-буфер + размеры + stride.

Почему декодирование — в отдельном треде, а не в event loop:
Pillow — синхронная C-библиотека, decode() блокирует GIL на время работы.
Крупный JPEG/PNG декодируется десятки-сотни миллисекунд — этого достаточно,
чтобы подвесить весь asyncio event loop (а значит и сеть, и UI, если он на
том же loop). Поэтому декодирование гоняется через
loop.run_in_executor(ThreadPoolExecutor), а сам ImageLoader только оркестрирует
fetch (через HttpClient) + decode (в пуле потоков).

Анимация (GIF/APNG/animated WebP) — через универсальный Pillow multi-frame API
(is_animated/n_frames/seek), одинаковый для всех трёх форматов, без специфичного
кода на каждый.
"""

# Vibecoded with Claude Sonnet 5 on High effort, now with Sonnet 5.5 (you)

from __future__ import annotations

import asyncio
import base64
import io
from concurrent.futures import ThreadPoolExecutor
from typing import NamedTuple
from urllib.parse import unquote_to_bytes

from PIL import Image, ImageOps, UnidentifiedImageError

from network.http_client import HttpClient, Request


class DecodedFrame(NamedTuple):
    """Один кадр изображения, готовый к заворачиванию в QImage.

    QImage(data, width, height, bytes_per_line, QImage.Format_RGBA8888)
    ожидает именно такой плоский RGBA-буфер с заданным stride.
    """

    rgba: bytes          # плоский буфер, len == height * stride
    width: int
    height: int
    stride: int           # bytes per line (может быть > width*4 из-за padding)
    duration_ms: int      # для анимации — сколько показывать кадр; 0 для статики


class DecodedImage(NamedTuple):
    frames: list[DecodedFrame]
    is_animated: bool
    loop_count: int        # 0 = бесконечно, как в GIF-конвенции
    source_format: str     # "JPEG", "PNG", "WEBP", "GIF", "AVIF", ...
    original_size: tuple[int, int]


class RawSvg(NamedTuple):
    """SVG — векторная графика: растеризовать её можно только под конкретный размер на экране,
    поэтому loader (он без Qt) отдаёт исходные байты, а GUI-слой (gui/tab_widget.py, QtSvg)
    сам определяет естественный размер и рисует в нужном масштабе — чётко при любом размере."""

    data: bytes
    source_format: str = "SVG"


class ImageLoadError(NamedTuple):
    url: str
    reason: str


# Защита от совсем неадекватных изображений (например, "PNG-бомба" 40000x40000,
# которая раздует память при декодировании) — Pillow сам такое иногда пропускает.
_MAX_PIXELS = 64_000_000       # ~64 МП, с запасом выше любого разумного веб-изображения
_MAX_DOWNLOAD_BYTES = 64 * 1024 * 1024  # 64 МБ — по факту веб-картинки редко больше единиц МБ
_MAX_SVG_BYTES = 12 * 1024 * 1024        # SVG парсится в GUI-потоке (QtSvg): режем заведомо тяжёлые


def _looks_like_svg(body: bytes, content_type: str) -> bool:
    """SVG определяем по Content-Type / mediatype data:-URL, а если сервер отдал text/plain или
    octet-stream — по содержимому (корневой элемент <svg>). Pillow SVG не открывает."""
    if "svg" in content_type:
        return True
    head = body[:2048].lstrip(b"\xef\xbb\xbf \t\r\n").lower()
    return head.startswith((b"<svg", b"<?xml", b"<!doctype svg", b"<!--")) and b"<svg" in body[:4096].lower()


def _short_url(url: str) -> str:
    """Для сообщений об ошибках: data: URL может весить сотни КБ — обрезаем, обычные URL не трогаем."""
    return url[:80] if url[:5].lower() == "data:" else url


def _decode_data_url(url: str) -> bytes | None:
    """data:[<mediatype>][;base64],<данные> -> байты; None — URL битый. Встраиваемые картинки
    (иконки, плейсхолдеры, превью) очень распространены, а в сеть за ними ходить не нужно."""
    try:
        header, sep, payload = url[5:].partition(",")
        if not sep:
            return None
        raw = unquote_to_bytes(payload)
        if header.lower().endswith(";base64"):
            raw = raw.strip()
            raw += b"=" * (-len(raw) % 4)          # часть генераторов опускает padding
            return base64.b64decode(raw, validate=False)
        return raw
    except (ValueError, TypeError):
        return None


class ImageLoader:
    """
    Держит собственный ThreadPoolExecutor для декодирования (CPU-bound работа,
    не должна крутиться в основном asyncio loop). HttpClient передаётся снаружи —
    ImageLoader его не создаёт и не закрывает, чтобы соединения переиспользовались
    с остальной сетевой активностью страницы (HTML, CSS качаются через тот же клиент).
    """

    def __init__(self, http_client: HttpClient, *, decode_workers: int = 4):
        self._http = http_client
        self._executor = ThreadPoolExecutor(
            max_workers=decode_workers, thread_name_prefix="chimera-imgdecode"
        )
        # in-memory LRU кэш декодированных изображений по URL. Дисковый/persist
        # кэш сырых байт — забота pagecache.py, здесь кэшируется именно результат
        # декодирования (дороже пересчитывать, чем HTTP-байты).
        self._decoded_cache: dict[str, DecodedImage | RawSvg] = {}
        self._cache_order: list[str] = []
        self._cache_limit = 128
        # Лимит по ЧИСЛУ записей сам по себе не защищает память: декодированный кадр — это
        # плоский RGBA (4 байта на пиксель), одно фото 2000x1500 = 12 МБ, и 128 таких —
        # полтора гигабайта. Поэтому кэш ограничен ещё и суммой байтов.
        self._cache_bytes = 0
        self._cache_bytes_limit = 192 * 1024 * 1024

    def close(self) -> None:
        self._executor.shutdown(wait=False, cancel_futures=True)

    # ------------------------------------------------------------------ #
    # Публичный API
    # ------------------------------------------------------------------ #

    async def load(self, url: str) -> DecodedImage | RawSvg | ImageLoadError:
        """Скачивает и декодирует одно изображение."""
        if url in self._decoded_cache:
            self._touch_cache(url)
            return self._decoded_cache[url]

        if url[:5].lower() == "data:":
            body = _decode_data_url(url)
            content_type = url[5:].partition(",")[0].lower()
            if body is None:
                return ImageLoadError(url=_short_url(url), reason="битый data: URL")
        else:
            response = await self._http.fetch(Request(url=url))
            if response.error is not None:
                return ImageLoadError(url=url, reason=response.error)
            if response.status >= 400:
                return ImageLoadError(url=url, reason=f"HTTP {response.status}")
            body = response.body
            content_type = next((str(v).lower() for k, v in response.headers.items() if k.lower() == "content-type"), "")
        if len(body) > _MAX_DOWNLOAD_BYTES:
            return ImageLoadError(url=_short_url(url), reason=f"тело превышает лимит {_MAX_DOWNLOAD_BYTES} байт")
        if not body:
            return ImageLoadError(url=_short_url(url), reason="пустое тело ответа")

        if _looks_like_svg(body, content_type):
            if len(body) > _MAX_SVG_BYTES:
                return ImageLoadError(url=_short_url(url), reason=f"SVG превышает лимит {_MAX_SVG_BYTES} байт")
            result = RawSvg(data=body)
            self._store_cache(url, result)
            return result

        loop = asyncio.get_running_loop()
        try:
            result = await loop.run_in_executor(self._executor, _decode_bytes, body)
        except (UnidentifiedImageError, OSError, ValueError) as exc:
            return ImageLoadError(url=_short_url(url), reason=f"decode failed: {exc}")

        self._store_cache(url, result)
        return result

    async def load_many(self, urls: list[str]) -> list[DecodedImage | RawSvg | ImageLoadError]:
        """Параллельная загрузка+декодирование пачки картинок со страницы
        (типичный кейс: все <img> сразу после парсинга DOM)."""
        return await asyncio.gather(*(self.load(u) for u in urls))

    # ------------------------------------------------------------------ #
    # Кэш декодированных изображений (простой LRU по вставке)
    # ------------------------------------------------------------------ #

    def _touch_cache(self, url: str) -> None:
        if url in self._cache_order:
            self._cache_order.remove(url)
        self._cache_order.append(url)

    def _store_cache(self, url: str, image: DecodedImage | RawSvg) -> None:
        previous = self._decoded_cache.get(url)
        if previous is not None:
            self._cache_bytes -= _image_bytes(previous)
        self._decoded_cache[url] = image
        self._cache_bytes += _image_bytes(image)
        self._touch_cache(url)
        # Вытесняем самые старые, пока превышен лимит числа ИЛИ байтов; самую свежую запись
        # оставляем всегда (даже если она одна больше бюджета) — вызывающий код её только что
        # получил и может сразу запросить повторно.
        while len(self._cache_order) > 1 and (
            len(self._cache_order) > self._cache_limit or self._cache_bytes > self._cache_bytes_limit
        ):
            oldest = self._cache_order.pop(0)
            evicted = self._decoded_cache.pop(oldest, None)
            if evicted is not None:
                self._cache_bytes -= _image_bytes(evicted)


def _image_bytes(image: DecodedImage | RawSvg) -> int:
    """Сколько памяти занимают пиксели изображения (сумма RGBA-буферов всех кадров; у SVG — его байты)."""
    if isinstance(image, RawSvg):
        return len(image.data)
    return sum(len(frame.rgba) for frame in image.frames)


def _decode_bytes(raw: bytes) -> DecodedImage:
    """Выполняется в воркер-треде. Синхронная функция — без await внутри."""
    im = Image.open(io.BytesIO(raw))

    # Всё, что относится к самому файлу (а не к трансформированной копии),
    # нужно прочитать СРАЗУ: и convert(), и ImageOps.exif_transpose() возвращают
    # новый объект, который теряет .format, .is_animated, .n_frames — эти
    # атрибуты принадлежат конкретному классу-плагину (PngImageFile,
    # WebPImageFile...), а не базовому Image.Image.
    source_format = (im.format or "UNKNOWN").upper()
    is_animated = bool(getattr(im, "is_animated", False))
    n_frames = getattr(im, "n_frames", 1) if is_animated else 1
    loop_count = int(im.info.get("loop", 0)) if is_animated else 0

    width, height = im.size
    if width * height > _MAX_PIXELS:
        raise ValueError(f"изображение слишком большое: {width}x{height}")

    frames: list[DecodedFrame] = []

    if is_animated:
        # EXIF-транспонирование намеренно НЕ применяется к анимации: оно
        # оперирует одним кадром и не имеет смысла для GIF/APNG/WebP с
        # несколькими кадрами (да и EXIF-ориентация в анимированных форматах
        # практически не встречается). Перематываем оригинальный im, а не
        # трансформированную копию — seek() определён только на нём.
        for frame_idx in range(n_frames):
            im.seek(frame_idx)
            duration_ms = int(im.info.get("duration", 100))
            frame = im.convert("RGBA")
            frames.append(_to_decoded_frame(frame, duration_ms))
    else:
        # Статичное изображение: тут EXIF-поворот уместен (частый баг
        # браузеров-самоделок — фото с телефона показывается повёрнутым,
        # потому что EXIF Orientation игнорируется).
        im = ImageOps.exif_transpose(im)
        frame = im.convert("RGBA")
        frames.append(_to_decoded_frame(frame, duration_ms=0))

    return DecodedImage(
        frames=frames,
        is_animated=is_animated,
        loop_count=loop_count,
        source_format=source_format,
        original_size=(width, height),
    )


def _to_decoded_frame(frame: Image.Image, duration_ms: int) -> DecodedFrame:
    width, height = frame.size
    # tobytes("raw", "RGBA") гарантирует stride == width * 4 (без padding) —
    # Pillow сам не добавляет выравнивание для RGBA, но фиксируем это явно,
    # чтобы painter-слой не гадал.
    stride = width * 4
    rgba = frame.tobytes("raw", "RGBA")
    return DecodedFrame(rgba=rgba, width=width, height=height, stride=stride, duration_ms=duration_ms)
