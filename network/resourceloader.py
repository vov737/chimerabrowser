"""network/resourceloader.py — общее ядро параллельной загрузки подресурсов страницы
(скрипты, таблицы стилей): дедупликация URL, один дедлайн на всю пачку, проверка
HTTP-статуса и размера. Тело возвращается СЫРЫМИ байтами — декодировать/разбирать его
должен вызывающий код (кодировки у JS и CSS определяются по разным правилам; см.
network/scriptloader.py и network/styleloader.py).

Дедлайн фазы: страница не рисуется, пока подресурсы не загрузились, поэтому один
зависший сервер не должен держать её 30 секунд — не успевшие считаются проваленными,
а их запросы доигрывают в фоне (HttpClient безопасно выставляет результат в уже
отменённый Future — см. _set_result_safe).

Модуль не импортирует network.http_client на уровне модуля (только Request внутри
fetch_resources) — тестируется с подставным клиентом без pycurl.
"""

# Vibecoded with Claude Sonnet 5 on High effort, now with Sonnet 5.5 (you)

from __future__ import annotations

import asyncio
import time
from collections import OrderedDict
from typing import NamedTuple, Sequence


class FetchedResource(NamedTuple):
    url: str                  # запрошенный абсолютный URL (ключ результата)
    body: bytes | None        # сырое тело; None, если загрузка не удалась
    content_type: str | None  # заголовок Content-Type (нижний регистр имени) или None
    status: int               # HTTP-статус (0 — сеть/таймаут/дедлайн)
    error: str | None         # причина неудачи для консоли; None при успехе
    elapsed: float            # секунды (для Network-панели DevTools)
    body_size: int            # размер тела в байтах (0 при неудаче до получения тела)
    started_at: float         # unix time начала запроса
    final_url: str            # после редиректов


def _failed(url: str, error: str, started_at: float, *, status: int = 0, size: int = 0,
            final_url: str | None = None) -> FetchedResource:
    return FetchedResource(url=url, body=None, content_type=None, status=status, error=error,
                           elapsed=time.time() - started_at, body_size=size,
                           started_at=started_at, final_url=final_url or url)


def _to_resource(url: str, response, started_at: float, max_bytes: int, noun: str) -> FetchedResource:
    if response.error:
        return _failed(url, response.error, started_at, final_url=response.final_url)
    size = len(response.body)
    if not 200 <= response.status < 300:
        return _failed(url, f"HTTP {response.status}", started_at, status=response.status,
                       size=size, final_url=response.final_url)
    if size > max_bytes:
        return _failed(url, f"{noun} слишком большой ({size} байт, предел {max_bytes})", started_at,
                       status=response.status, size=size, final_url=response.final_url)
    return FetchedResource(url=url, body=response.body,
                           content_type=(response.headers or {}).get("content-type"),
                           status=response.status, error=None, elapsed=response.elapsed,
                           body_size=size, started_at=started_at, final_url=response.final_url)


async def fetch_resources(
    http_client,
    urls: Sequence[str],
    *,
    request_timeout: float,
    deadline: float,
    max_bytes: int,
    noun: str = "ресурс",
    phase_label: str = "ресурсов",
) -> dict[str, FetchedResource]:
    """Параллельно загружает уникальные URL; возвращает {url: FetchedResource} для КАЖДОГО
    (и для неудачных — с error). noun/phase_label — слова для сообщений об ошибках
    («скрипт слишком большой», «таймаут фазы загрузки скриптов»)."""
    from network.http_client import Request  # лениво: см. докstring модуля

    unique = list(dict.fromkeys(url for url in urls if url))
    if not unique:
        return {}

    started_at = time.time()
    tasks = {
        url: asyncio.ensure_future(http_client.fetch(Request(url=url, timeout=request_timeout)))
        for url in unique
    }
    done, pending = await asyncio.wait(tasks.values(), timeout=deadline)

    results: dict[str, FetchedResource] = {}
    for url, task in tasks.items():
        if task in pending:
            task.cancel()
            results[url] = _failed(url, f"не загружен за {deadline:g} с (таймаут фазы загрузки {phase_label})", started_at)
            continue
        try:
            response = task.result()
        except Exception as exc:  # noqa: BLE001 — сетевой слой может бросить что угодно
            results[url] = _failed(url, f"{type(exc).__name__}: {exc}", started_at)
            continue
        results[url] = _to_resource(url, response, started_at, max_bytes, noun)
    return results


class RecordingHttpClient:
    """Прозрачная обёртка над HttpClient: запоминает ПОСЛЕДНИЙ Response на каждый URL.
    Нужна, чтобы для запросов, идущих через чужой код (network/imageloader.ImageLoader.load
    возвращает только DecodedImage/ImageLoadError) всё равно знать HTTP-статус, размер и
    время — для Network-панели DevTools — не меняя этот код. Остальные атрибуты клиента
    (fetch_many, close …) проксируются как есть; записи ограничены по числу (limit)."""

    def __init__(self, inner, limit: int = 512):
        self._inner = inner
        self._limit = limit
        self._records: OrderedDict[str, object] = OrderedDict()

    async def fetch(self, request):
        response = await self._inner.fetch(request)
        self._records[request.url] = response
        self._records.move_to_end(request.url)
        while len(self._records) > self._limit:
            self._records.popitem(last=False)
        return response

    def take(self, url: str):
        """Забирает (и удаляет) запомненный Response для URL; None — запроса не было
        (например, ImageLoader отдал картинку из своего кэша)."""
        return self._records.pop(url, None)

    def __getattr__(self, name: str):
        return getattr(self._inner, name)
