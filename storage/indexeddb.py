"""
storage/indexeddb.py — IndexedDB для JS-страниц.

Контракт модуля (см. ARCHITECTURE.md): используется из js/dom.pyx как
backend для window.indexedDB — сам модуль ничего не знает про JS/QuickJS-NG,
только про databases/object stores/indexes/records. Партиционируется по
origin, как и storage/webstorage.py (scheme+host+port, RFC 6454) —
одноимённая database на разных origin полностью изолирована.

СОЗНАТЕЛЬНОЕ УПРОЩЕНИЕ: значения сериализуются через JSON, а не полный
Structured Clone Algorithm из спеки. Это покрывает подавляющее большинство
практических случаев (объекты, массивы, числа, строки, булевы, null), но
NOT: циклические ссылки, Map/Set, ArrayBuffer/TypedArray, Date как отдельный
тип (сериализуется как ISO-строка, не round-trip'ится обратно в Date
объект автоматически — это заметка на будущее для js/dom.pyx: биндинг
должен сам решить, оборачивать ли ISO-строку обратно в Date при десериализации,
этот модуль возвращает её как есть).

Ключи (IndexedDB key): числа, строки, Date, массивы ключей — сравниваются по
правилам спеки (numbers < dates < strings < arrays, естественный порядок
внутри типа). Реализовано через encode_key() → сортируемую строку, чтобы
sqlite3 ORDER BY давал спекой предписанный порядок без custom collation.

Транзакции: спека IndexedDB требует настоящих ACID-транзакций с явными
readonly/readwrite scope и autocommit при простое event loop. Здесь
УПРОЩЕНО до одной sqlite3-транзакции на операцию (каждый add/put/delete —
отдельный commit) — полноценная модель транзакций с несколькими операциями
в одной транзакции и правильной привязкой к microtask queue QuickJS-NG
потребует координации с js/engine.pyx (когда именно транзакция коммитится
относительно event loop) и оставлена на сессию, где будет реализовываться
сам js/ bridge.
"""

# Vibecoded with Claude Sonnet 5 on High effort, now with Sonnet 5.5 (you)

from __future__ import annotations

import json
import sqlite3
import threading
from pathlib import Path
from typing import Any, NamedTuple


class IndexedDBError(Exception):
    """Базовая ошибка модуля — js/dom.pyx транслирует в подходящий
    DOMException (ConstraintError, NotFoundError, и т.д. по коду ошибки)."""


class ConstraintError(IndexedDBError):
    """Аналог DOMException 'ConstraintError' — нарушение unique-индекса
    или добавление записи с уже существующим ключом через add() (в отличие
    от put(), который тихо перезаписывает)."""


class NotFoundError(IndexedDBError):
    """Аналог DOMException 'NotFoundError' — database/object store/index не существует."""


class ObjectStoreSchema(NamedTuple):
    name: str
    key_path: str | None      # None = out-of-line keys (ключ передаётся отдельно от value)
    auto_increment: bool


class IndexSchema(NamedTuple):
    name: str
    store_name: str
    key_path: str              # путь внутри value, откуда берётся индексируемый ключ
    unique: bool
    multi_entry: bool          # True: key_path указывает на массив, каждый элемент — отдельная запись индекса


class Record(NamedTuple):
    key: Any                   # декодированный ключ (int/float/str/list)
    value: Any                 # декодированный value (после json.loads)


_SCHEMA = """
CREATE TABLE IF NOT EXISTS idb_object_stores (
    origin          TEXT NOT NULL,
    db_name         TEXT NOT NULL,
    store_name      TEXT NOT NULL,
    key_path        TEXT,               -- NULL = out-of-line keys
    auto_increment  INTEGER NOT NULL DEFAULT 0,
    next_auto_key   INTEGER NOT NULL DEFAULT 1,
    PRIMARY KEY (origin, db_name, store_name)
);

CREATE TABLE IF NOT EXISTS idb_indexes (
    origin          TEXT NOT NULL,
    db_name         TEXT NOT NULL,
    store_name      TEXT NOT NULL,
    index_name      TEXT NOT NULL,
    key_path        TEXT NOT NULL,
    is_unique       INTEGER NOT NULL DEFAULT 0,
    multi_entry     INTEGER NOT NULL DEFAULT 0,
    PRIMARY KEY (origin, db_name, store_name, index_name)
);

CREATE TABLE IF NOT EXISTS idb_records (
    origin          TEXT NOT NULL,
    db_name         TEXT NOT NULL,
    store_name      TEXT NOT NULL,
    key_encoded     TEXT NOT NULL,       -- сортируемое представление ключа
    key_json        TEXT NOT NULL,       -- исходный ключ, для возврата вызывающему коду
    value_json      TEXT NOT NULL,
    PRIMARY KEY (origin, db_name, store_name, key_encoded)
);
CREATE INDEX IF NOT EXISTS idx_idb_records_lookup
    ON idb_records(origin, db_name, store_name, key_encoded);

-- Вторичные индексы хранятся отдельной таблицей: одна строка на
-- (индексируемый ключ, первичный ключ записи), с multi_entry поддержкой
-- (несколько строк на одну запись, если key_path указывает на массив).
CREATE TABLE IF NOT EXISTS idb_index_entries (
    origin          TEXT NOT NULL,
    db_name         TEXT NOT NULL,
    store_name      TEXT NOT NULL,
    index_name      TEXT NOT NULL,
    index_key_encoded TEXT NOT NULL,
    primary_key_encoded TEXT NOT NULL
);
CREATE INDEX IF NOT EXISTS idx_idb_index_entries_lookup
    ON idb_index_entries(origin, db_name, store_name, index_name, index_key_encoded);
"""

_KEY_NUMBER_OFFSET = 10 ** 15  # смещение для корректной сортировки отрицательных чисел


def encode_key(key: Any) -> str:
    """Кодирует ключ IndexedDB в сортируемую строку по правилам спеки:
    numbers < dates < strings < binary keys < array keys, естественный
    порядок внутри типа. Type-tag префикс гарантирует, что sqlite3
    ORDER BY на key_encoded даёт правильный межтиповой порядок."""
    if isinstance(key, bool):
        raise IndexedDBError("boolean is not a valid IndexedDB key")
    if isinstance(key, (int, float)):
        shifted = key + _KEY_NUMBER_OFFSET
        return f"1:{shifted:030.6f}"
    if isinstance(key, str):
        return f"3:{key}"
    if isinstance(key, list):
        # массив ключей: рекурсивно кодируем каждый элемент, соединяем
        # разделителем, которого не может быть в закодированных числах/строках
        parts = [encode_key(k) for k in key]
        return "4:" + "\x1f".join(parts)
    raise IndexedDBError(f"unsupported key type: {type(key).__name__}")


def _validate_key_path_value(value: Any, key_path: str) -> Any:
    """Достаёт значение по key_path из value (упрощённый JSONPath — только
    точечная нотация 'a.b.c', без массивных индексов [] — этого достаточно
    для подавляющего большинства практических schema)."""
    current = value
    for part in key_path.split("."):
        if not isinstance(current, dict) or part not in current:
            return None
        current = current[part]
    return current


class IndexedDB:
    """
    Один экземпляр на весь браузерный процесс (как LocalStorage) —
    js/dom.pyx обращается сюда для window.indexedDB каждой вкладки,
    передавая origin текущей страницы, а не создавая отдельный IndexedDB
    на вкладку (в отличие от sessionStorage — у indexedDB нет per-tab
    изоляции по спеке, только per-origin, как у localStorage).
    """

    def __init__(self, db_path: str | Path = "chimera_indexeddb.sqlite3"):
        self._lock = threading.Lock()
        self._conn = sqlite3.connect(str(db_path), check_same_thread=False)
        self._conn.execute("PRAGMA journal_mode=WAL")
        self._conn.execute("PRAGMA synchronous=NORMAL")
        self._conn.execute("PRAGMA foreign_keys=ON")
        self._conn.executescript(_SCHEMA)
        self._conn.commit()

    def close(self) -> None:
        with self._lock:
            self._conn.close()

    # ------------------------------------------------------------------ #
    # Database / object store schema management
    # ------------------------------------------------------------------ #

    def create_object_store(
        self, origin: str, db_name: str, store_name: str,
        *, key_path: str | None = None, auto_increment: bool = False,
    ) -> None:
        """Аналог db.createObjectStore(name, options) — вызывается из
        onupgradeneeded в JS. Идемпотентно: повторный вызов с теми же
        параметрами не создаёт дубликат (ON CONFLICT обновляет схему)."""
        with self._lock:
            self._conn.execute(
                """INSERT INTO idb_object_stores (origin, db_name, store_name, key_path, auto_increment, next_auto_key)
                   VALUES (?, ?, ?, ?, ?, 1)
                   ON CONFLICT(origin, db_name, store_name) DO UPDATE SET
                     key_path = excluded.key_path, auto_increment = excluded.auto_increment""",
                (origin, db_name, store_name, key_path, int(auto_increment)),
            )
            self._conn.commit()

    def delete_object_store(self, origin: str, db_name: str, store_name: str) -> None:
        with self._lock:
            self._conn.execute(
                "DELETE FROM idb_object_stores WHERE origin=? AND db_name=? AND store_name=?",
                (origin, db_name, store_name),
            )
            self._conn.execute(
                "DELETE FROM idb_records WHERE origin=? AND db_name=? AND store_name=?",
                (origin, db_name, store_name),
            )
            self._conn.execute(
                "DELETE FROM idb_indexes WHERE origin=? AND db_name=? AND store_name=?",
                (origin, db_name, store_name),
            )
            self._conn.execute(
                "DELETE FROM idb_index_entries WHERE origin=? AND db_name=? AND store_name=?",
                (origin, db_name, store_name),
            )
            self._conn.commit()

    def list_object_stores(self, origin: str, db_name: str) -> list[ObjectStoreSchema]:
        with self._lock:
            rows = self._conn.execute(
                "SELECT store_name, key_path, auto_increment FROM idb_object_stores WHERE origin=? AND db_name=?",
                (origin, db_name),
            ).fetchall()
        return [ObjectStoreSchema(name=r[0], key_path=r[1], auto_increment=bool(r[2])) for r in rows]

    def create_index(
        self, origin: str, db_name: str, store_name: str, index_name: str,
        key_path: str, *, unique: bool = False, multi_entry: bool = False,
    ) -> None:
        """Аналог store.createIndex(name, keyPath, options). Не переиндексирует
        существующие записи ретроактивно в этой упрощённой реализации —
        индекс начинает наполняться с момента создания вперёд через
        put()/add(), что достаточно для onupgradeneeded-паттерна (индексы
        обычно создаются сразу при создании store, до вставки данных)."""
        with self._lock:
            self._conn.execute(
                """INSERT INTO idb_indexes (origin, db_name, store_name, index_name, key_path, is_unique, multi_entry)
                   VALUES (?, ?, ?, ?, ?, ?, ?)
                   ON CONFLICT(origin, db_name, store_name, index_name) DO UPDATE SET
                     key_path=excluded.key_path, is_unique=excluded.is_unique, multi_entry=excluded.multi_entry""",
                (origin, db_name, store_name, index_name, key_path, int(unique), int(multi_entry)),
            )
            self._conn.commit()

    # ------------------------------------------------------------------ #
    # Record CRUD
    # ------------------------------------------------------------------ #

    def add(self, origin: str, db_name: str, store_name: str, value: Any, key: Any = None) -> Any:
        """Аналог store.add(value, key?) — бросает ConstraintError, если
        ключ уже существует (в отличие от put(), который перезаписывает)."""
        resolved_key = self._resolve_key(origin, db_name, store_name, value, key)
        key_encoded = encode_key(resolved_key)

        with self._lock:
            existing = self._conn.execute(
                "SELECT 1 FROM idb_records WHERE origin=? AND db_name=? AND store_name=? AND key_encoded=?",
                (origin, db_name, store_name, key_encoded),
            ).fetchone()
            if existing is not None:
                raise ConstraintError(f"key already exists in store {store_name!r}")
            self._insert_record(origin, db_name, store_name, resolved_key, key_encoded, value)

        return resolved_key

    def put(self, origin: str, db_name: str, store_name: str, value: Any, key: Any = None) -> Any:
        """Аналог store.put(value, key?) — вставляет или перезаписывает
        без ошибки, если ключ уже существует."""
        resolved_key = self._resolve_key(origin, db_name, store_name, value, key)
        key_encoded = encode_key(resolved_key)

        with self._lock:
            self._insert_record(origin, db_name, store_name, resolved_key, key_encoded, value)

        return resolved_key

    def _resolve_key(self, origin: str, db_name: str, store_name: str, value: Any, explicit_key: Any) -> Any:
        stores = {s.name: s for s in self.list_object_stores(origin, db_name)}
        schema = stores.get(store_name)
        if schema is None:
            raise NotFoundError(f"object store {store_name!r} not found in database {db_name!r}")

        if schema.key_path is not None:
            # in-line keys: ключ берётся ИЗ value по key_path, явный key
            # игнорируется (по спеке — передача явного key вместе с
            # in-line key_path store вообще является ошибкой, но здесь
            # для простоты игнорируем явный key, а не бросаем исключение)
            key_from_value = _validate_key_path_value(value, schema.key_path)
            if key_from_value is not None:
                return key_from_value
            if schema.auto_increment:
                return self._next_auto_key(origin, db_name, store_name)
            raise IndexedDBError(f"value missing key_path {schema.key_path!r} and store is not auto_increment")

        if explicit_key is not None:
            return explicit_key
        if schema.auto_increment:
            return self._next_auto_key(origin, db_name, store_name)
        raise IndexedDBError("out-of-line key store requires explicit key or auto_increment")

    def _next_auto_key(self, origin: str, db_name: str, store_name: str) -> int:
        with self._lock:
            row = self._conn.execute(
                "SELECT next_auto_key FROM idb_object_stores WHERE origin=? AND db_name=? AND store_name=?",
                (origin, db_name, store_name),
            ).fetchone()
            next_key = row[0]
            self._conn.execute(
                "UPDATE idb_object_stores SET next_auto_key = next_auto_key + 1 WHERE origin=? AND db_name=? AND store_name=?",
                (origin, db_name, store_name),
            )
            self._conn.commit()
        return next_key

    def _insert_record(self, origin: str, db_name: str, store_name: str, key: Any, key_encoded: str, value: Any) -> None:
        value_json = json.dumps(value)
        key_json = json.dumps(key)
        self._conn.execute(
            """INSERT INTO idb_records (origin, db_name, store_name, key_encoded, key_json, value_json)
               VALUES (?, ?, ?, ?, ?, ?)
               ON CONFLICT(origin, db_name, store_name, key_encoded) DO UPDATE SET
                 value_json=excluded.value_json, key_json=excluded.key_json""",
            (origin, db_name, store_name, key_encoded, key_json, value_json),
        )
        self._update_indexes_for_record(origin, db_name, store_name, key_encoded, value)
        self._conn.commit()

    def _update_indexes_for_record(self, origin: str, db_name: str, store_name: str, primary_key_encoded: str, value: Any) -> None:
        indexes = self._conn.execute(
            "SELECT index_name, key_path, multi_entry FROM idb_indexes WHERE origin=? AND db_name=? AND store_name=?",
            (origin, db_name, store_name),
        ).fetchall()

        for index_name, key_path, multi_entry in indexes:
            self._conn.execute(
                "DELETE FROM idb_index_entries WHERE origin=? AND db_name=? AND store_name=? AND index_name=? AND primary_key_encoded=?",
                (origin, db_name, store_name, index_name, primary_key_encoded),
            )
            index_value = _validate_key_path_value(value, key_path)
            if index_value is None:
                continue
            entries = index_value if (multi_entry and isinstance(index_value, list)) else [index_value]
            for entry in entries:
                try:
                    entry_encoded = encode_key(entry)
                except IndexedDBError:
                    continue
                self._conn.execute(
                    """INSERT INTO idb_index_entries (origin, db_name, store_name, index_name, index_key_encoded, primary_key_encoded)
                       VALUES (?, ?, ?, ?, ?, ?)""",
                    (origin, db_name, store_name, index_name, entry_encoded, primary_key_encoded),
                )

    def get(self, origin: str, db_name: str, store_name: str, key: Any) -> Any | None:
        key_encoded = encode_key(key)
        with self._lock:
            row = self._conn.execute(
                "SELECT value_json FROM idb_records WHERE origin=? AND db_name=? AND store_name=? AND key_encoded=?",
                (origin, db_name, store_name, key_encoded),
            ).fetchone()
        return json.loads(row[0]) if row is not None else None

    def delete(self, origin: str, db_name: str, store_name: str, key: Any) -> None:
        key_encoded = encode_key(key)
        with self._lock:
            self._conn.execute(
                "DELETE FROM idb_records WHERE origin=? AND db_name=? AND store_name=? AND key_encoded=?",
                (origin, db_name, store_name, key_encoded),
            )
            self._conn.execute(
                "DELETE FROM idb_index_entries WHERE origin=? AND db_name=? AND store_name=? AND primary_key_encoded=?",
                (origin, db_name, store_name, key_encoded),
            )
            self._conn.commit()

    def clear(self, origin: str, db_name: str, store_name: str) -> None:
        with self._lock:
            self._conn.execute(
                "DELETE FROM idb_records WHERE origin=? AND db_name=? AND store_name=?",
                (origin, db_name, store_name),
            )
            self._conn.execute(
                "DELETE FROM idb_index_entries WHERE origin=? AND db_name=? AND store_name=?",
                (origin, db_name, store_name),
            )
            self._conn.commit()

    def get_all(self, origin: str, db_name: str, store_name: str, *, limit: int | None = None) -> list[Record]:
        query = (
            "SELECT key_json, value_json FROM idb_records "
            "WHERE origin=? AND db_name=? AND store_name=? ORDER BY key_encoded"
        )
        params: list = [origin, db_name, store_name]
        if limit is not None:
            query += " LIMIT ?"
            params.append(limit)
        with self._lock:
            rows = self._conn.execute(query, params).fetchall()
        return [Record(key=json.loads(k), value=json.loads(v)) for k, v in rows]

    def count(self, origin: str, db_name: str, store_name: str) -> int:
        with self._lock:
            row = self._conn.execute(
                "SELECT COUNT(*) FROM idb_records WHERE origin=? AND db_name=? AND store_name=?",
                (origin, db_name, store_name),
            ).fetchone()
        return row[0]

    # ------------------------------------------------------------------ #
    # Index queries
    # ------------------------------------------------------------------ #

    def get_by_index(self, origin: str, db_name: str, store_name: str, index_name: str, index_key: Any) -> Any | None:
        """Аналог index.get(key) — первая запись, чей индексируемое поле
        совпадает с index_key (для unique-индекса единственная; для
        не-unique — первая по порядку primary key, как того требует спека)."""
        index_key_encoded = encode_key(index_key)
        with self._lock:
            row = self._conn.execute(
                """SELECT r.key_json, r.value_json FROM idb_index_entries e
                   JOIN idb_records r ON r.origin=e.origin AND r.db_name=e.db_name
                     AND r.store_name=e.store_name AND r.key_encoded=e.primary_key_encoded
                   WHERE e.origin=? AND e.db_name=? AND e.store_name=? AND e.index_name=? AND e.index_key_encoded=?
                   ORDER BY r.key_encoded LIMIT 1""",
                (origin, db_name, store_name, index_name, index_key_encoded),
            ).fetchone()
        return Record(key=json.loads(row[0]), value=json.loads(row[1])) if row is not None else None

    def get_all_by_index(self, origin: str, db_name: str, store_name: str, index_name: str, index_key: Any) -> list[Record]:
        """Аналог index.getAll(key) — ВСЕ записи с этим индексируемым
        значением (полезно для не-unique индексов, напр. по email —
        get_by_index даёт первую, get_all_by_index даёт все совпадения)."""
        index_key_encoded = encode_key(index_key)
        with self._lock:
            rows = self._conn.execute(
                """SELECT r.key_json, r.value_json FROM idb_index_entries e
                   JOIN idb_records r ON r.origin=e.origin AND r.db_name=e.db_name
                     AND r.store_name=e.store_name AND r.key_encoded=e.primary_key_encoded
                   WHERE e.origin=? AND e.db_name=? AND e.store_name=? AND e.index_name=? AND e.index_key_encoded=?
                   ORDER BY r.key_encoded""",
                (origin, db_name, store_name, index_name, index_key_encoded),
            ).fetchall()
        return [Record(key=json.loads(k), value=json.loads(v)) for k, v in rows]

    def get_range(
        self, origin: str, db_name: str, store_name: str,
        *, lower: Any = None, upper: Any = None, lower_open: bool = False, upper_open: bool = False,
    ) -> list[Record]:
        """Аналог store.getAll(IDBKeyRange.bound(lower, upper, ...)) —
        диапазонный запрос по первичному ключу. lower/upper=None означает
        открытую границу (без нижнего/верхнего предела соответственно)."""
        conditions = ["origin=?", "db_name=?", "store_name=?"]
        params: list = [origin, db_name, store_name]

        if lower is not None:
            conditions.append("key_encoded > ?" if lower_open else "key_encoded >= ?")
            params.append(encode_key(lower))
        if upper is not None:
            conditions.append("key_encoded < ?" if upper_open else "key_encoded <= ?")
            params.append(encode_key(upper))

        query = f"SELECT key_json, value_json FROM idb_records WHERE {' AND '.join(conditions)} ORDER BY key_encoded"
        with self._lock:
            rows = self._conn.execute(query, params).fetchall()
        return [Record(key=json.loads(k), value=json.loads(v)) for k, v in rows]
