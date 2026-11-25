"""network/scriptloader.py — догрузка внешних <script src> перед выполнением страницы.

Контекст (см. ARCHITECTURE.md, gui/tab_widget.py): TabWidget.load_html синхронный
(parse -> scripts -> layout), поэтому ВСЕ внешние скрипты страницы загружаются
заранее, ПАРАЛЛЕЛЬНО (main_window._fetch_and_display), а TabWidget потом
выполняет их в правильном порядке (inline и внешние вперемешку — по позиции
в документе, затем defer, затем async; см. TabWidget._run_scripts).

Что делает модуль:
  * дедуплицирует URL (один и тот же скрипт, подключённый дважды, качается один раз);
  * качает через HttpClient.fetch параллельно (curl-multi внутри клиента);
  * ОБЩИЙ дедлайн фазы (SCRIPT_PHASE_DEADLINE): страница не рисуется, пока не
    дозагрузились скрипты, поэтому зависший трекер не должен держать её 30 секунд —
    не успевшие скрипты считаются проваленными (их запросы доигрывают в фоне,
    HttpClient безопасно выставляет результат в отменённый Future);
  * отвергает неуспешные HTTP-статусы (не 2xx) и слишком большие ответы;
  * декодирует тело: BOM -> атрибут charset -> charset из Content-Type -> UTF-8.

Сеть/дедлайн/статусы — в network/resourceloader.py (он же лениво импортирует Request),
здесь только декодирование JS — тестируется с подставным клиентом без pycurl.
"""

# Vibecoded with Claude Sonnet 5 on High effort, now with Sonnet 5.5 (you)

from __future__ import annotations

import codecs
import re
from typing import NamedTuple, Sequence

from network.resourceloader import fetch_resources

SCRIPT_REQUEST_TIMEOUT = 300.0        # таймаут одного запроса, сек
SCRIPT_PHASE_DEADLINE = 300.0         # сколько ВСЕГО ждём пачку скриптов, сек
MAX_SCRIPT_BYTES = 24 * 1024 * 1024  # больше — не исполняем (защита памяти/зависания JS)


class FetchedScript(NamedTuple):
    url: str                  # запрошенный абсолютный URL (ключ результата)
    text: str | None          # декодированный исходник; None, если загрузка не удалась
    status: int               # HTTP-статус (0 — сеть/таймаут/дедлайн)
    error: str | None         # причина неудачи для консоли; None при успехе
    elapsed: float            # секунды (для Network-панели DevTools)
    body_size: int            # размер тела в байтах (0 при неудаче до получения тела)
    started_at: float         # unix time начала запроса
    final_url: str            # после редиректов


_CHARSET_RE = re.compile(r"charset\s*=\s*[\"']?([A-Za-z0-9_.:\-]+)", re.IGNORECASE)


def decode_script_body(body: bytes, content_type: str | None = None, charset: str | None = None) -> str:
    """bytes -> str. Приоритет как у браузеров: BOM -> атрибут <script charset> ->
    charset из Content-Type -> UTF-8. Неизвестная кодировка/битые байты не бросают
    исключение (errors="replace") — лучше выполнить скрипт с парой «?», чем
    потерять его целиком."""
    if body.startswith(codecs.BOM_UTF8):
        return body[len(codecs.BOM_UTF8):].decode("utf-8", errors="replace")
    if body.startswith((codecs.BOM_UTF16_LE, codecs.BOM_UTF16_BE)):
        return body.decode("utf-16", errors="replace")  # codec сам снимает BOM и определяет порядок

    candidates = []
    if charset:
        candidates.append(charset)
    if content_type:
        match = _CHARSET_RE.search(content_type)
        if match:
            candidates.append(match.group(1))
    for name in candidates:
        try:
            return body.decode(name.strip(), errors="replace")
        except LookupError:
            continue  # неизвестная кодировка — пробуем следующий источник
    return body.decode("utf-8", errors="replace")


async def fetch_scripts(
    http_client,
    scripts: Sequence,
    *,
    request_timeout: float = SCRIPT_REQUEST_TIMEOUT,
    deadline: float = SCRIPT_PHASE_DEADLINE,
    max_bytes: int = MAX_SCRIPT_BYTES,
) -> dict[str, FetchedScript]:
    """Параллельно загружает внешние скрипты. scripts — последовательность ScriptRef
    (parser.html) или просто URL-строк; для ref берётся charset атрибута. Возвращает
    {url: FetchedScript} для КАЖДОГО уникального URL (и для неудачных — с error).
    Сеть/дедлайн/статусы — в network.resourceloader; здесь только декодирование JS."""
    charsets: dict[str, str | None] = {}  # url -> charset атрибута (у первого упоминания)
    for item in scripts:
        url = item if isinstance(item, str) else item.src
        if url and url not in charsets:
            charsets[url] = None if isinstance(item, str) else item.charset

    raw = await fetch_resources(
        http_client, list(charsets), request_timeout=request_timeout, deadline=deadline,
        max_bytes=max_bytes, noun="скрипт", phase_label="скриптов",
    )
    results: dict[str, FetchedScript] = {}
    for url, resource in raw.items():
        text = None
        if resource.body is not None:
            text = decode_script_body(resource.body, resource.content_type, charsets[url])
        results[url] = FetchedScript(
            url=url, text=text, status=resource.status, error=resource.error,
            elapsed=resource.elapsed, body_size=resource.body_size,
            started_at=resource.started_at, final_url=resource.final_url,
        )
    return results
