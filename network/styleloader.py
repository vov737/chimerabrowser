"""network/styleloader.py — догрузка внешних таблиц стилей (<link rel=stylesheet>) вместе с
рекурсивными @import ДО рендера страницы (CSS блокирует отрисовку и в настоящих браузерах).

Как это устроено (см. ARCHITECTURE.md, gui/main_window.py, gui/tab_widget.py):
  * parser/html.py даёт упорядоченный список ParsedDocument.styles (<link> и <style>);
    main_window отдаёт сюда hrefs внешних таблиц;
  * загрузка идёт УРОВНЯМИ: сначала сами таблицы со страницы (параллельно), затем @import'ы,
    найденные в них, затем @import'ы второго уровня и т.д. — @import может ссылаться на файл с
    ещё одним @import, и узнать об этом можно только разобрав предыдущий файл;
  * каждая таблица РАЗБИРАЕТСЯ ровно один раз — здесь (parse вынесен в executor, чтобы длинный
    CSS не держал event loop Qt), результат (Stylesheet) переиспользует TabWidget, а не
    парсит заново;
  * защита: дедупликация, циклы (a.css импортирует b.css, тот — a.css), глубина
    (MAX_IMPORT_DEPTH), общее число файлов (MAX_STYLESHEET_FILES), размер файла, ОДИН общий
    дедлайн на всю фазу (STYLE_PHASE_DEADLINE).

Сам модуль ничего не знает про CSS-парсер: функция parse(body_bytes, base_url) ->
объект с атрибутом import_urls передаётся снаружи (main_window подставляет parser.css.parse_css).
Это сохраняет слои: network/ не зависит от parser/ (так же, как parser/ не ходит в сеть).
"""

# Vibecoded with Claude Sonnet 5 on High effort, now with Sonnet 5.5 (you)

from __future__ import annotations

import asyncio
import time
from typing import Any, Callable, NamedTuple, Sequence

from network.resourceloader import FetchedResource, fetch_resources

STYLE_REQUEST_TIMEOUT = 300.0          # таймаут одного запроса, сек
STYLE_PHASE_DEADLINE = 120.0           # сколько ВСЕГО ждём пачку таблиц (со всеми @import), сек
MAX_STYLESHEET_BYTES = 16 * 1024 * 1024
MAX_IMPORT_DEPTH = 5                  # уровень 0 — таблицы со страницы; 5 — самые глубокие @import
MAX_STYLESHEET_FILES = 32             # потолок числа файлов за страницу (защита от «CSS-бомб»)


class FetchedStylesheet(NamedTuple):
    url: str                  # запрошенный абсолютный URL (ключ результата)
    stylesheet: Any | None    # результат parse(); None, если загрузка/разбор не удались
    status: int               # HTTP-статус (0 — сеть/таймаут/дедлайн)
    error: str | None         # причина неудачи для консоли; None при успехе
    elapsed: float            # секунды (для Network-панели DevTools)
    body_size: int            # размер тела в байтах
    started_at: float         # unix time начала запроса
    final_url: str            # после редиректов


def _from_failure(resource: FetchedResource, error: str | None = None) -> FetchedStylesheet:
    return FetchedStylesheet(
        url=resource.url, stylesheet=None, status=resource.status, error=error or resource.error,
        elapsed=resource.elapsed, body_size=resource.body_size, started_at=resource.started_at,
        final_url=resource.final_url,
    )


async def fetch_stylesheets(
    http_client,
    urls: Sequence[str],
    *,
    parse: Callable[[bytes, str], Any],
    request_timeout: float = STYLE_REQUEST_TIMEOUT,
    deadline: float = STYLE_PHASE_DEADLINE,
    max_bytes: int = MAX_STYLESHEET_BYTES,
    max_depth: int = MAX_IMPORT_DEPTH,
    max_files: int = MAX_STYLESHEET_FILES,
) -> dict[str, FetchedStylesheet]:
    """Загружает и разбирает таблицы стилей вместе с @import-цепочками. Возвращает
    {url: FetchedStylesheet} для каждого запрошенного/импортированного URL (неудачи — с error).
    @import глубже max_depth или сверх max_files в результат НЕ попадают (вызывающий код
    сообщает о них как о «не загруженных»)."""
    loop = asyncio.get_running_loop()
    started = time.monotonic()
    results: dict[str, FetchedStylesheet] = {}
    seen: set[str] = set()
    level = [url for url in dict.fromkeys(urls) if url]
    seen.update(level)
    depth = 0

    while level and depth <= max_depth and len(results) < max_files:
        batch = level[: max_files - len(results)]
        remaining = deadline - (time.monotonic() - started)
        raw = await fetch_resources(
            http_client, batch, request_timeout=request_timeout, deadline=max(remaining, 0.01),
            max_bytes=max_bytes, noun="файл стилей", phase_label="стилей",
        )

        # Разбор всех загруженных таблиц уровня — параллельно и вне event loop.
        ready = [(url, res) for url, res in raw.items() if res.body is not None]
        parsed = await asyncio.gather(
            *(loop.run_in_executor(None, parse, res.body, res.final_url or url) for url, res in ready),
            return_exceptions=True,
        )
        parsed_by_url = dict(zip((url for url, _ in ready), parsed))

        next_level: list[str] = []
        for url, resource in raw.items():
            if resource.body is None:
                results[url] = _from_failure(resource)
                continue
            outcome = parsed_by_url[url]
            if isinstance(outcome, BaseException):
                results[url] = _from_failure(resource, f"ошибка разбора CSS: {type(outcome).__name__}: {outcome}")
                continue
            results[url] = FetchedStylesheet(
                url=url, stylesheet=outcome, status=resource.status, error=None,
                elapsed=resource.elapsed, body_size=resource.body_size,
                started_at=resource.started_at, final_url=resource.final_url,
            )
            for imported in getattr(outcome, "import_urls", ()):
                if imported and imported not in seen:
                    seen.add(imported)
                    next_level.append(imported)
        level = next_level
        depth += 1
    return results
