"""
network/pagecache.py — персистентный HTTP-кэш поверх sqlite3.

Контракт модуля (см. ARCHITECTURE.md): прозрачная обёртка над HttpClient.fetch —
знает только про сырые байты и HTTP-заголовки, ничего не знает про
DOM/CSS/изображения (в отличие от imageloader.py, у которого свой ОТДЕЛЬНЫЙ
in-memory кэш декодированных картинок — эти два кэша разного уровня и
специально не объединены: pagecache кэширует байты с диска, imageloader —
дорогой результат декодирования в памяти).

Стратегия валидации: HTTP conditional requests (If-None-Match /
If-Modified-Since). При повторном fetch того же URL кэш добавляет эти
заголовки в запрос; сервер отвечает 304, если контент не изменился — тогда
отдаём сохранённое тело без повторной закачки. Если сервер не поддерживает
условные запросы (нет ETag/Last-Modified в оригинальном ответе), просто
доверяем Cache-Control max-age как TTL.

Кэшируемость по методам (RFC 9110 §9.3):
  GET/HEAD — кэшируются как обычно, с conditional-ревалидацией.
  POST     — кэшируется, только если ответ явно помечен сервером как
             кэшируемый (Cache-Control: public/max-age или Expires).
             Ключ кэша — url + sha256(body), чтобы разные тела формы на
             один и тот же endpoint не путались друг с другом.
  PUT/DELETE/PATCH/... — никогда не кэшируются; успешный (2xx) такой запрос
             инвалидирует весь существующий кэш для этого URL, т.к. состояние
             ресурса могло измениться.

Почему кэш синхронный (sqlite3, не aiosqlite): sqlite3 в Python уже
достаточно быстрый для локальных операций (доли миллисекунды), а долгая
работа тут — сетевой fetch, который остаётся async. Оборачивать быстрый
локальный disk I/O в асинхронщину добавило бы сложности без реальной пользы;
единственный риск — блокировка event loop на время диска, что при SSD и
маленьких записях пренебрежимо мало по сравнению с сетевым RTT.
"""

# Vibecoded with Claude Sonnet 5 on High effort, now with Sonnet 5.5 (you)

from __future__ import annotations

import re
import sqlite3
import threading
import time
from pathlib import Path
from typing import NamedTuple

from network.http_client import HttpClient, Request, Response


class CachedResponse(NamedTuple):
    status: int
    headers: dict[str, str]
    body: bytes
    final_url: str
    elapsed: float
    error: str | None
    from_cache: bool  # True если тело отдано из кэша (revalidated или fresh)


_SCHEMA = """
CREATE TABLE IF NOT EXISTS cache_entries (
    url            TEXT NOT NULL,
    body_hash      TEXT NOT NULL,   -- sha256(request body) для POST; '' для GET/HEAD
    status         INTEGER NOT NULL,
    headers_json   TEXT NOT NULL,
    body           BLOB NOT NULL,
    etag           TEXT,
    last_modified  TEXT,
    cached_at      REAL NOT NULL,
    expires_at     REAL,
    accessed_at    REAL NOT NULL,
    size_bytes     INTEGER NOT NULL,
    PRIMARY KEY (url, body_hash)
);
CREATE INDEX IF NOT EXISTS idx_accessed_at ON cache_entries(accessed_at);
"""

# Не кэшируем ответы больше этого размера — большие видео/архивы кэшировать
# на диск как страницы браузера бессмысленно, это забота отдельного
# download-manager'а (вне рамок этого модуля).
_MAX_CACHEABLE_BYTES = 32 * 1024 * 1024
# Общий бюджет кэша на диске; при превышении вытесняем самые старые по
# accessed_at (LRU), пока не впишемся обратно в лимит.
_DEFAULT_MAX_CACHE_BYTES = 512 * 1024 * 1024

_CACHE_CONTROL_MAX_AGE_RE = re.compile(r"max-age=(\d+)")


class PageCache:
    """
    Держит одно sqlite3-соединение на весь сеанс работы приложения (как и
    HttpClient держит один Multi handle) — пересоздание соединения на каждый
    запрос было бы лишними затратами на открытие файла и WAL-checkpoint.

    Использует WAL journal mode: позволяет параллельно читать кэш из UI-треда
    (например, для показа истории с превью) пока в другом месте идёт запись.
    """

    def __init__(
        self,
        http_client: HttpClient,
        db_path: str | Path = "chimera_cache.sqlite3",
        *,
        max_cache_bytes: int = _DEFAULT_MAX_CACHE_BYTES,
    ):
        self._http = http_client
        self._max_cache_bytes = max_cache_bytes
        self._lock = threading.Lock()  # sqlite3-соединение не потокобезопасно между тредами

        self._conn = sqlite3.connect(str(db_path), check_same_thread=False)
        self._conn.execute("PRAGMA journal_mode=WAL")
        self._conn.execute("PRAGMA synchronous=NORMAL")  # WAL + NORMAL — стандартная связка,
        # даёт устойчивость к падению процесса без цены fsync на каждую запись
        self._conn.executescript(_SCHEMA)
        self._conn.commit()

    def close(self) -> None:
        with self._lock:
            self._conn.close()

    # ------------------------------------------------------------------ #
    # Публичный API
    # ------------------------------------------------------------------ #

    async def fetch(self, req: Request) -> CachedResponse:
        """
        Как HttpClient.fetch, но прозрачно кэширует ответы согласно HTTP-семантике:

        - GET/HEAD: кэшируются как обычно, с ETag/Last-Modified ревалидацией.
        - POST: кэшируется, ТОЛЬКО если ответ явно помечен сервером как
          кэшируемый (Cache-Control: max-age/public — RFC 9110 §9.3.3
          допускает кэш POST именно при таком условии). Ключ кэша —
          url + hash(body), а не просто url: разные тела формы на один и
          тот же endpoint не должны путаться друг с другом в кэше.
        - PUT/DELETE/PATCH/...: НИКОГДА не кэшируются (не читающие запросы —
          вызывают изменение состояния на сервере). Более того, успешный
          такой запрос ИНВАЛИДИРУЕТ существующий кэш для этого URL — ресурс
          мог измениться, старая закэшированная GET-копия больше не валидна.
        """
        method = req.method.upper()

        if method in ("GET", "HEAD"):
            return await self._fetch_cacheable(req, body_hash="")

        if method == "POST":
            return await self._fetch_post(req)

        # PUT/DELETE/PATCH/... — не кэшируем, и инвалидируем всё, что было
        # закэшировано для этого URL (под любым body_hash, т.к. GET-кэш
        # для этого ресурса мог зависеть от старого состояния).
        resp = await self._http.fetch(req)
        if resp.error is None and 200 <= resp.status < 300:
            self._invalidate_all_for_url(req.url)
        return _to_cached_response(resp, from_cache=False)

    async def _fetch_cacheable(self, req: Request, *, body_hash: str) -> CachedResponse:
        """Общая логика для GET/HEAD с conditional-ревалидацией."""
        cached = self._read_entry(req.url, body_hash)

        if cached is not None and not self._is_stale(cached):
            self._touch(req.url, body_hash)
            return CachedResponse(
                status=cached["status"], headers=cached["headers"], body=cached["body"],
                final_url=req.url, elapsed=0.0, error=None, from_cache=True,
            )

        conditional_headers = dict(req.headers or {})
        if cached is not None:
            if cached["etag"]:
                conditional_headers["If-None-Match"] = cached["etag"]
            if cached["last_modified"]:
                conditional_headers["If-Modified-Since"] = cached["last_modified"]

        net_req = Request(
            url=req.url, method=req.method, headers=conditional_headers, timeout=req.timeout
        )
        resp = await self._http.fetch(net_req)

        if resp.error is not None:
            if cached is not None:
                self._touch(req.url, body_hash)
                return CachedResponse(
                    status=cached["status"], headers=cached["headers"], body=cached["body"],
                    final_url=req.url, elapsed=resp.elapsed, error=None, from_cache=True,
                )
            return _to_cached_response(resp, from_cache=False)

        if resp.status == 304 and cached is not None:
            self._refresh_freshness(req.url, body_hash, resp.headers)
            self._touch(req.url, body_hash)
            return CachedResponse(
                status=cached["status"], headers=cached["headers"], body=cached["body"],
                final_url=req.url, elapsed=resp.elapsed, error=None, from_cache=True,
            )

        if resp.status == 200 and len(resp.body) <= _MAX_CACHEABLE_BYTES:
            self._store_entry(req.url, body_hash, resp)

        return _to_cached_response(resp, from_cache=False)

    async def _fetch_post(self, req: Request) -> CachedResponse:
        """
        POST кэшируется только если сервер явно разрешил через Cache-Control
        (public/max-age) — без этого разрешения POST по умолчанию НЕ
        кэшируем, т.к. POST обычно меняет состояние сервера и кэш по
        умолчанию не должен маскировать это побочное действие при повторном
        вызове. Ключ кэша учитывает тело запроса, поэтому одинаковый URL с
        разными данными формы не путается в кэше.
        """
        body_hash = _hash_body(req.body)
        cached = self._read_entry(req.url, body_hash)

        if cached is not None and not self._is_stale(cached):
            self._touch(req.url, body_hash)
            return CachedResponse(
                status=cached["status"], headers=cached["headers"], body=cached["body"],
                final_url=req.url, elapsed=0.0, error=None, from_cache=True,
            )

        resp = await self._http.fetch(req)

        if resp.error is not None:
            return _to_cached_response(resp, from_cache=False)

        # Успешный POST по умолчанию инвалидирует кэш GET для того же URL —
        # он мог изменить состояние ресурса (напр. POST /cart добавил товар,
        # закэшированный GET /cart больше не актуален).
        if 200 <= resp.status < 300:
            self._invalidate_all_for_url(req.url, except_body_hash=None)

        if resp.status == 200 and _is_explicitly_cacheable(resp.headers) and len(resp.body) <= _MAX_CACHEABLE_BYTES:
            self._store_entry(req.url, body_hash, resp)

        return _to_cached_response(resp, from_cache=False)

    def invalidate(self, url: str) -> None:
        """Принудительно вышибить URL из кэша целиком, под любым body_hash
        (напр. после reload по Ctrl+F5 — hard refresh должен игнорировать
        кэш полностью)."""
        self._invalidate_all_for_url(url)

    def _invalidate_all_for_url(self, url: str, *, except_body_hash: str | None = None) -> None:
        with self._lock:
            if except_body_hash is None:
                self._conn.execute("DELETE FROM cache_entries WHERE url = ?", (url,))
            else:
                self._conn.execute(
                    "DELETE FROM cache_entries WHERE url = ? AND body_hash != ?",
                    (url, except_body_hash),
                )
            self._conn.commit()

    def clear(self) -> None:
        with self._lock:
            self._conn.execute("DELETE FROM cache_entries")
            self._conn.commit()

    def stats(self) -> dict:
        with self._lock:
            row = self._conn.execute(
                "SELECT COUNT(*), COALESCE(SUM(size_bytes), 0) FROM cache_entries"
            ).fetchone()
        return {"entry_count": row[0], "total_bytes": row[1]}

    # ------------------------------------------------------------------ #
    # Внутреннее
    # ------------------------------------------------------------------ #

    def _read_entry(self, url: str, body_hash: str) -> dict | None:
        with self._lock:
            row = self._conn.execute(
                "SELECT status, headers_json, body, etag, last_modified, expires_at "
                "FROM cache_entries WHERE url = ? AND body_hash = ?",
                (url, body_hash),
            ).fetchone()
        if row is None:
            return None
        import json

        status, headers_json, body, etag, last_modified, expires_at = row
        return {
            "status": status,
            "headers": json.loads(headers_json),
            "body": body,
            "etag": etag,
            "last_modified": last_modified,
            "expires_at": expires_at,
        }

    def _is_stale(self, cached: dict) -> bool:
        expires_at = cached["expires_at"]
        if expires_at is None:
            # Нет max-age и нет ETag/Last-Modified — считаем стухшим сразу,
            # чтобы не отдавать неопределённо старый контент молча.
            return cached["etag"] is None and cached["last_modified"] is None
        return time.time() >= expires_at

    def _touch(self, url: str, body_hash: str) -> None:
        with self._lock:
            self._conn.execute(
                "UPDATE cache_entries SET accessed_at = ? WHERE url = ? AND body_hash = ?",
                (time.time(), url, body_hash),
            )
            self._conn.commit()

    def _refresh_freshness(self, url: str, body_hash: str, headers: dict[str, str]) -> None:
        expires_at = _compute_expires_at(headers)
        with self._lock:
            self._conn.execute(
                "UPDATE cache_entries SET expires_at = ?, cached_at = ? WHERE url = ? AND body_hash = ?",
                (expires_at, time.time(), url, body_hash),
            )
            self._conn.commit()

    def _store_entry(self, url: str, body_hash: str, resp: Response) -> None:
        import json

        etag = resp.headers.get("etag")
        last_modified = resp.headers.get("last-modified")
        expires_at = _compute_expires_at(resp.headers)
        now = time.time()

        with self._lock:
            self._conn.execute(
                """INSERT INTO cache_entries
                   (url, body_hash, status, headers_json, body, etag, last_modified,
                    cached_at, expires_at, accessed_at, size_bytes)
                   VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                   ON CONFLICT(url, body_hash) DO UPDATE SET
                     status=excluded.status, headers_json=excluded.headers_json,
                     body=excluded.body, etag=excluded.etag,
                     last_modified=excluded.last_modified, cached_at=excluded.cached_at,
                     expires_at=excluded.expires_at, accessed_at=excluded.accessed_at,
                     size_bytes=excluded.size_bytes""",
                (
                    url, body_hash, resp.status, json.dumps(resp.headers), resp.body,
                    etag, last_modified, now, expires_at, now, len(resp.body),
                ),
            )
            self._conn.commit()

        self._evict_if_over_budget()

    def _evict_if_over_budget(self) -> None:
        with self._lock:
            total = self._conn.execute(
                "SELECT COALESCE(SUM(size_bytes), 0) FROM cache_entries"
            ).fetchone()[0]
            if total <= self._max_cache_bytes:
                return
            # Вытесняем самые давно не запрашиваемые записи, пока не впишемся
            # обратно в бюджет — классический LRU по accessed_at.
            to_free = total - self._max_cache_bytes
            freed = 0
            rows = self._conn.execute(
                "SELECT url, body_hash, size_bytes FROM cache_entries ORDER BY accessed_at ASC"
            ).fetchall()
            keys_to_delete = []
            for url, body_hash, size in rows:
                if freed >= to_free:
                    break
                keys_to_delete.append((url, body_hash))
                freed += size
            if keys_to_delete:
                self._conn.executemany(
                    "DELETE FROM cache_entries WHERE url = ? AND body_hash = ?", keys_to_delete
                )
                self._conn.commit()


def _hash_body(body: bytes | None) -> str:
    """Ключ кэша для POST учитывает тело запроса: одинаковый URL с разными
    данными формы (напр. поиск с разным query) не должен путаться в кэше."""
    import hashlib

    if not body:
        return hashlib.sha256(b"").hexdigest()
    return hashlib.sha256(body).hexdigest()


def _is_explicitly_cacheable(headers: dict[str, str]) -> bool:
    """POST кэшируется только при явном разрешении сервера — RFC 9110 §9.3.3:
    ответ на POST кэшируем, если содержит freshness-информацию (max-age
    в Cache-Control, Expires) ИЛИ явную метку public/must-revalidate.
    По умолчанию (нет этих заголовков) — НЕ кэшируем, т.к. POST обычно
    выполняет побочное действие и молчаливое кэширование могло бы скрыть
    повторное выполнение этого действия от пользователя/страницы."""
    cache_control = headers.get("cache-control", "")
    if "no-store" in cache_control or "private" in cache_control:
        return False
    if "public" in cache_control:
        return True
    if _CACHE_CONTROL_MAX_AGE_RE.search(cache_control):
        return True
    if "expires" in headers:
        return True
    return False


def _compute_expires_at(headers: dict[str, str]) -> float | None:
    cache_control = headers.get("cache-control", "")
    if "no-store" in cache_control or "no-cache" in cache_control:
        return time.time()  # уже протухшее — заставит немедленно ревалидировать
    match = _CACHE_CONTROL_MAX_AGE_RE.search(cache_control)
    if match:
        return time.time() + int(match.group(1))
    return None  # нет max-age — будем полагаться на ETag/Last-Modified при чтении


def _to_cached_response(resp: Response, *, from_cache: bool) -> CachedResponse:
    return CachedResponse(
        status=resp.status, headers=resp.headers, body=resp.body,
        final_url=resp.final_url, elapsed=resp.elapsed, error=resp.error,
        from_cache=from_cache,
    )
