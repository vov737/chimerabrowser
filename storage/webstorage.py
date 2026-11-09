"""
storage/webstorage.py — localStorage / sessionStorage (Web Storage API) для JS-страниц.

Контракт модуля (см. ARCHITECTURE.md): key-value хранилище, партиционированное
по origin (scheme+host+port — НЕ то же самое, что cookie domain-модель: у
cookies https://example.com и http://example.com могут делить cookie без
Secure-флага и поддомены видят cookie родителя; у Web Storage каждый origin
полностью изолирован, включая различие http/https и портов). Используется
из js/dom.pyx как backend для window.localStorage/window.sessionStorage —
сам этот модуль ничего не знает про JS/QuickJS-NG, только про ключи-значения.

localStorage — персистентно (переживает перезапуск браузера), sqlite3.
sessionStorage — живёт до закрытия вкладки: партиционируется дополнительно
по tab_id поверх origin, и в этой реализации хранится в памяти (не на диске)
— оно и не должно переживать перезапуск процесса по спеке, так что
персистентность тут не просто не нужна, а была бы семантической ошибкой.

Лимиты: спецификация Web Storage не задаёт точный лимит, но все крупные
браузеры сошлись на ~5-10 МБ на origin как практическую норму — здесь взят
5 МБ (см. _MAX_ORIGIN_BYTES), с проверкой ПЕРЕД записью (не постфактум),
чтобы JS-код получал QuotaExceededError-подобную ошибку синхронно на
setItem(), как и в настоящих браузерах.
"""

# Vibecoded with Claude Sonnet 5 on High effort, now with Sonnet 5.5 (you)

from __future__ import annotations

import sqlite3
import threading
from pathlib import Path
from typing import NamedTuple
from urllib.parse import urlsplit


class StorageQuotaExceededError(Exception):
    """Аналог DOMException 'QuotaExceededError' из спеки Web Storage —
    js/dom.pyx перехватывает это и транслирует в настоящее JS-исключение
    при вызове localStorage.setItem() из скрипта страницы."""


class StorageItem(NamedTuple):
    key: str
    value: str


def origin_from_url(url: str) -> str:
    """Origin по определению спеки (RFC 6454): scheme://host:port,
    БЕЗ пути и БЕЗ поддоменной видимости (в отличие от cookie domain-match —
    https://a.example.com и https://example.com это РАЗНЫЕ origins для
    Web Storage, хотя могли бы шарить cookie через Domain=example.com)."""
    parsed = urlsplit(url)
    host = parsed.hostname or ""
    port = parsed.port
    if port is None:
        # порт по умолчанию для схемы должен считаться частью канонического
        # origin так же, как явно указанный — иначе https://x.com и
        # https://x.com:443 ошибочно считались бы разными origin.
        port = 443 if parsed.scheme == "https" else 80 if parsed.scheme == "http" else 0
    return f"{parsed.scheme}://{host}:{port}"


_MAX_ORIGIN_BYTES = 8 * 1024 * 1024  # 8 МБ на origin — практическая норма крупных браузеров

_SCHEMA = """
CREATE TABLE IF NOT EXISTS local_storage (
    origin      TEXT NOT NULL,
    key         TEXT NOT NULL,
    value       TEXT NOT NULL,
    size_bytes  INTEGER NOT NULL,
    PRIMARY KEY (origin, key)
);
CREATE INDEX IF NOT EXISTS idx_local_storage_origin ON local_storage(origin);
"""


class LocalStorage:
    """
    Персистентный key-value store, партиционированный по origin.
    Один экземпляр на весь браузерный процесс (как HttpClient/HistoryStore) —
    js/dom.pyx обращается сюда для каждой вкладки, передавая origin текущей
    страницы в каждый вызов, а не создавая отдельный LocalStorage на вкладку.
    """

    def __init__(self, db_path: str | Path = "chimera_localstorage.sqlite3"):
        self._lock = threading.Lock()
        self._conn = sqlite3.connect(str(db_path), check_same_thread=False)
        self._conn.execute("PRAGMA journal_mode=WAL")
        self._conn.execute("PRAGMA synchronous=NORMAL")
        self._conn.executescript(_SCHEMA)
        self._conn.commit()

    def close(self) -> None:
        with self._lock:
            self._conn.close()

    def get_item(self, origin: str, key: str) -> str | None:
        with self._lock:
            row = self._conn.execute(
                "SELECT value FROM local_storage WHERE origin = ? AND key = ?", (origin, key)
            ).fetchone()
        return row[0] if row is not None else None

    def set_item(self, origin: str, key: str, value: str) -> None:
        """Бросает StorageQuotaExceededError, если запись превысит лимит
        origin — проверка ПЕРЕД записью, соответствует поведению
        localStorage.setItem() в настоящих браузерах (синхронная ошибка,
        не тихий silent-fail и не запись поверх лимита)."""
        new_item_size = len(key.encode("utf-8")) + len(value.encode("utf-8"))

        with self._lock:
            existing_size_row = self._conn.execute(
                "SELECT size_bytes FROM local_storage WHERE origin = ? AND key = ?", (origin, key)
            ).fetchone()
            existing_size = existing_size_row[0] if existing_size_row else 0

            total_row = self._conn.execute(
                "SELECT COALESCE(SUM(size_bytes), 0) FROM local_storage WHERE origin = ?", (origin,)
            ).fetchone()
            current_total = total_row[0]

            projected_total = current_total - existing_size + new_item_size
            if projected_total > _MAX_ORIGIN_BYTES:
                raise StorageQuotaExceededError(
                    f"localStorage quota exceeded for origin {origin}: "
                    f"{projected_total} > {_MAX_ORIGIN_BYTES} bytes"
                )

            self._conn.execute(
                """INSERT INTO local_storage (origin, key, value, size_bytes)
                   VALUES (?, ?, ?, ?)
                   ON CONFLICT(origin, key) DO UPDATE SET
                     value = excluded.value, size_bytes = excluded.size_bytes""",
                (origin, key, value, new_item_size),
            )
            self._conn.commit()

    def remove_item(self, origin: str, key: str) -> None:
        with self._lock:
            self._conn.execute(
                "DELETE FROM local_storage WHERE origin = ? AND key = ?", (origin, key)
            )
            self._conn.commit()

    def clear(self, origin: str) -> None:
        """Аналог localStorage.clear() — стирает ВСЕ ключи для origin."""
        with self._lock:
            self._conn.execute("DELETE FROM local_storage WHERE origin = ?", (origin,))
            self._conn.commit()

    def key(self, origin: str, index: int) -> str | None:
        """Аналог localStorage.key(n) — n-ный ключ в некотором стабильном
        порядке (спека не требует конкретного порядка, но требует, чтобы
        порядок был консистентен между вызовами, пока набор ключей не
        меняется — ORDER BY key даёт естественную стабильность без
        отдельного хранения порядка вставки)."""
        with self._lock:
            rows = self._conn.execute(
                "SELECT key FROM local_storage WHERE origin = ? ORDER BY key", (origin,)
            ).fetchall()
        return rows[index][0] if 0 <= index < len(rows) else None

    def length(self, origin: str) -> int:
        with self._lock:
            row = self._conn.execute(
                "SELECT COUNT(*) FROM local_storage WHERE origin = ?", (origin,)
            ).fetchone()
        return row[0]

    def all_items(self, origin: str) -> list[StorageItem]:
        with self._lock:
            rows = self._conn.execute(
                "SELECT key, value FROM local_storage WHERE origin = ? ORDER BY key", (origin,)
            ).fetchall()
        return [StorageItem(key=k, value=v) for k, v in rows]


class SessionStorage:
    """
    In-memory (НЕ sqlite3 — намеренно, см. docstring модуля) key-value store,
    партиционированный по (origin, tab_id) — sessionStorage изолирован не
    только по origin, но и по вкладке/окну (открыть тот же сайт в двух
    вкладках даёт два независимых sessionStorage по спеке), в отличие от
    localStorage, который общий для всех вкладок одного origin.

    Живёт на уровне браузерного процесса (как LocalStorage), но данные для
    конкретной вкладки должны стираться явно через clear_tab() при закрытии
    вкладки — сам SessionStorage не отслеживает жизненный цикл вкладок,
    это ответственность gui/tab_widget.py.
    """

    def __init__(self) -> None:
        self._lock = threading.Lock()
        self._data: dict[tuple[str, int], dict[str, str]] = {}

    def _bucket(self, origin: str, tab_id: int) -> dict[str, str]:
        key = (origin, tab_id)
        if key not in self._data:
            self._data[key] = {}
        return self._data[key]

    def get_item(self, origin: str, tab_id: int, key: str) -> str | None:
        with self._lock:
            return self._bucket(origin, tab_id).get(key)

    def set_item(self, origin: str, tab_id: int, key: str, value: str) -> None:
        with self._lock:
            bucket = self._bucket(origin, tab_id)
            projected_size = sum(len(k) + len(v) for k, v in bucket.items() if k != key)
            projected_size += len(key) + len(value)
            if projected_size > _MAX_ORIGIN_BYTES:
                raise StorageQuotaExceededError(
                    f"sessionStorage quota exceeded for origin {origin} (tab {tab_id})"
                )
            bucket[key] = value

    def remove_item(self, origin: str, tab_id: int, key: str) -> None:
        with self._lock:
            self._bucket(origin, tab_id).pop(key, None)

    def clear(self, origin: str, tab_id: int) -> None:
        with self._lock:
            self._data.pop((origin, tab_id), None)

    def clear_tab(self, tab_id: int) -> None:
        """Вызывается из gui/tab_widget.py при закрытии вкладки — стирает
        sessionStorage для ВСЕХ origin, посещённых в этой вкладке, не
        только для одного текущего (вкладка могла успеть побывать на
        нескольких origin за время жизни)."""
        with self._lock:
            keys_to_delete = [k for k in self._data if k[1] == tab_id]
            for k in keys_to_delete:
                del self._data[k]

    def key(self, origin: str, tab_id: int, index: int) -> str | None:
        with self._lock:
            keys = sorted(self._bucket(origin, tab_id).keys())
        return keys[index] if 0 <= index < len(keys) else None

    def length(self, origin: str, tab_id: int) -> int:
        with self._lock:
            return len(self._bucket(origin, tab_id))

    def all_items(self, origin: str, tab_id: int) -> list[StorageItem]:
        with self._lock:
            bucket = self._bucket(origin, tab_id)
            return [StorageItem(key=k, value=v) for k, v in sorted(bucket.items())]
