"""
storage/indexeddb.py — IndexedDB для JS-страниц (бэкенд на sqlite3).

Контракт модуля (см. ARCHITECTURE.md): модуль ничего не знает про JS/QuickJS-NG, только про
databases / object stores / indexes / records. Партиционируется по origin, как и
storage/webstorage.py (scheme+host+port, RFC 6454): одноимённая database на разных origin
полностью изолирована. К JS-странице его подключает storage/bridge.py.

ЗНАЧЕНИЯ — JSON. Полный Structured Clone не реализован: JS-слой (js/storage_shim.py) сам кодирует
то, чего нет в JSON (Date, Map, Set, ArrayBuffer/TypedArray, undefined, NaN/Infinity), в
помеченные объекты и раскодирует при чтении, а здесь значение — непрозрачный JSON.
Исключение — извлечение ключей по keyPath: помеченные Date/binary значения в ключ превращаются
корректно.

КЛЮЧИ (спека IndexedDB §2.7): number < date < string < binary < array, естественный порядок
внутри типа. Реализовано через encode_key() -> сортируемую строку, чтобы sqlite3 ORDER BY на
key_encoded давал порядок спеки без custom collation. Числа кодируются побитово (IEEE-754 с
инверсией знака) — точно и без ограничения диапазона. Формат ключа вне Python (JSON):
число, {"$date": ms}, строка, {"$bin": base64}, список ключей.

ВЕРСИИ: у каждой database есть версия (таблица idb_databases); смену версии и схемы (upgrade)
координирует bridge.

ТРАНЗАКЦИИ: каждая операция коммитится сразу (durability), а атомарность транзакции JS даёт undo-лог:
методы записи принимают `undo: list | None` — в него кладутся обратные действия, а rollback(undo)
применяет их в обратном порядке (abort() транзакции / ошибка в upgrade). Изоляция — за счёт того,
что все операции исполняются последовательно в одном процессе. Это «ACID-lite»: честного MVCC нет.
"""

# Vibecoded with Claude Sonnet 5 on High effort, now with Sonnet 5.5 (you)

from __future__ import annotations

import base64
import json
import math
import sqlite3
import struct
import threading
from pathlib import Path
from typing import Any, NamedTuple

_FORMAT_VERSION = 1   # PRAGMA user_version: 0 — первый (неподключённый) формат ключей, 1 — текущий


class IndexedDBError(Exception):
    """Базовая ошибка; name — имя DOMException, в которое её превращает JS-слой."""

    name = "UnknownError"


class ConstraintError(IndexedDBError):
    name = "ConstraintError"


class NotFoundError(IndexedDBError):
    name = "NotFoundError"


class DataError(IndexedDBError):
    name = "DataError"


class VersionError(IndexedDBError):
    name = "VersionError"


class ObjectStoreSchema(NamedTuple):
    name: str
    key_path: str | list | None   # None = out-of-line keys; list = составной keyPath
    auto_increment: bool


class IndexSchema(NamedTuple):
    name: str
    store_name: str
    key_path: str | list          # путь внутри value, откуда берётся индексируемый ключ
    unique: bool
    multi_entry: bool             # True: key_path указывает на массив, каждый элемент — отдельная запись индекса


class Record(NamedTuple):
    key: Any                      # декодированный ключ (число/строка/{"$date"}/{"$bin"}/список)
    value: Any                    # декодированный value (после json.loads)


class Row(NamedTuple):
    """Строка результата query(): для запроса по индексу key — индексный ключ, primary_key — ключ записи."""

    key: Any
    primary_key: Any
    value: Any                    # None, если keys_only


_SCHEMA = """
CREATE TABLE IF NOT EXISTS idb_databases (
    origin          TEXT NOT NULL,
    db_name         TEXT NOT NULL,
    version         INTEGER NOT NULL,
    PRIMARY KEY (origin, db_name)
);

CREATE TABLE IF NOT EXISTS idb_object_stores (
    origin          TEXT NOT NULL,
    db_name         TEXT NOT NULL,
    store_name      TEXT NOT NULL,
    key_path        TEXT,               -- JSON: "a.b" / ["a","b"]; NULL = out-of-line keys
    auto_increment  INTEGER NOT NULL DEFAULT 0,
    next_auto_key   INTEGER NOT NULL DEFAULT 1,
    PRIMARY KEY (origin, db_name, store_name)
);

CREATE TABLE IF NOT EXISTS idb_indexes (
    origin          TEXT NOT NULL,
    db_name         TEXT NOT NULL,
    store_name      TEXT NOT NULL,
    index_name      TEXT NOT NULL,
    key_path        TEXT NOT NULL,      -- JSON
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

-- Вторичные индексы: одна строка на (индексируемый ключ, первичный ключ записи), с multi_entry
-- (несколько строк на одну запись, если key_path указывает на массив).
CREATE TABLE IF NOT EXISTS idb_index_entries (
    origin          TEXT NOT NULL,
    db_name         TEXT NOT NULL,
    store_name      TEXT NOT NULL,
    index_name      TEXT NOT NULL,
    index_key_encoded TEXT NOT NULL,
    index_key_json  TEXT NOT NULL DEFAULT '',
    primary_key_encoded TEXT NOT NULL
);
CREATE INDEX IF NOT EXISTS idx_idb_index_entries_lookup
    ON idb_index_entries(origin, db_name, store_name, index_name, index_key_encoded, primary_key_encoded);
CREATE INDEX IF NOT EXISTS idx_idb_index_entries_primary
    ON idb_index_entries(origin, db_name, store_name, primary_key_encoded);
"""

_SEP = "\x1f"   # конец элемента в закодированном массиве-ключе


# ---------------------------------------------------------------------------- #
# Ключи
# ---------------------------------------------------------------------------- #

def _encode_double(x: float) -> str:
    """Сортируемое 16-символьное hex-представление double (знак/порядок битов IEEE-754)."""
    if x == 0:
        x = 0.0   # -0 == 0 по спеке
    bits = struct.unpack(">Q", struct.pack(">d", float(x)))[0]
    bits = (~bits & 0xFFFFFFFFFFFFFFFF) if bits >> 63 else (bits | (1 << 63))
    return f"{bits:016x}"


def validate_key(key: Any) -> Any:
    """Проверяет, что key — допустимый ключ IndexedDB; иначе DataError. Возвращает key."""
    if isinstance(key, bool) or key is None:
        raise DataError("invalid key type")
    if isinstance(key, (int, float)):
        if isinstance(key, float) and math.isnan(key):
            raise DataError("NaN is not a valid key")
        return key
    if isinstance(key, str):
        return key
    if isinstance(key, dict):
        if set(key) == {"$date"} and isinstance(key["$date"], (int, float)) and not isinstance(key["$date"], bool):
            if isinstance(key["$date"], float) and math.isnan(key["$date"]):
                raise DataError("invalid date key")
            return key
        if set(key) == {"$bin"} and isinstance(key["$bin"], str):
            return key
        raise DataError("invalid key type")
    if isinstance(key, list):
        for element in key:
            validate_key(element)
        return key
    raise DataError("invalid key type")


def encode_key(key: Any) -> str:
    """Кодирует ключ в строку, сортируемую по правилам спеки (см. docstring модуля)."""
    validate_key(key)
    if isinstance(key, (int, float)):
        return "1:" + _encode_double(key)
    if isinstance(key, dict):
        if "$date" in key:
            return "2:" + _encode_double(key["$date"])
        return "4:" + base64.b64decode(key["$bin"]).hex()
    if isinstance(key, str):
        return "3:" + key
    parts = []
    for element in key:
        encoded = encode_key(element).replace("\x1e", "\x1e\x02").replace(_SEP, "\x1e\x01")
        parts.append(encoded + _SEP)
    return "5:" + "".join(parts)


def _as_key(value: Any) -> Any:
    """Значение из записи (с пометками JS-слоя) -> ключ или None, если оно не может быть ключом."""
    if isinstance(value, dict):
        if set(value) == {"$d"}:                       # Date
            value = {"$date": value["$d"]}
        elif "$bin" in value:                          # ArrayBuffer / TypedArray
            value = {"$bin": value["$bin"]}
    try:
        return validate_key(value)
    except DataError:
        return None


def _extract(value: Any, path: str) -> Any:
    """Значение по точечному пути ('a.b.c'); '' — само значение. Нет пути -> None."""
    if path == "":
        return value
    current = value
    for part in path.split("."):
        if not isinstance(current, dict) or part not in current:
            return None
        current = current[part]
    return current


def extract_key(value: Any, key_path: str | list) -> Any:
    """Ключ из value по keyPath (строка или список строк = составной ключ); None — нет/недопустим."""
    if isinstance(key_path, list):
        parts = [_as_key(_extract(value, p)) for p in key_path]
        return None if any(p is None for p in parts) else parts
    return _as_key(_extract(value, key_path))


def _set_by_path(value: Any, path: str, key: Any) -> None:
    """Вписывает сгенерированный ключ в value по keyPath (autoIncrement с in-line ключом)."""
    parts = path.split(".")
    current = value
    for part in parts[:-1]:
        nxt = current.get(part)
        if not isinstance(nxt, dict):
            nxt = current[part] = {}
        current = nxt
    current[parts[-1]] = key


def _path_json(key_path: str | list | None) -> str | None:
    return None if key_path is None else json.dumps(key_path)


def _path_from_json(raw: str | None) -> str | list | None:
    return None if raw is None else json.loads(raw)


class IndexedDB:
    """
    Один экземпляр на весь браузерный процесс (как LocalStorage) — storage/bridge.py обращается
    сюда для window.indexedDB каждой вкладки, передавая origin текущей страницы. Per-tab изоляции
    у IndexedDB нет (только per-origin, как у localStorage).
    """

    def __init__(self, db_path: str | Path = "chimera_indexeddb.sqlite3"):
        self._lock = threading.RLock()
        self._conn = sqlite3.connect(str(db_path), check_same_thread=False)
        self._conn.execute("PRAGMA journal_mode=WAL")
        self._conn.execute("PRAGMA synchronous=NORMAL")
        self._conn.execute("PRAGMA foreign_keys=ON")
        with self._lock:
            had_tables = self._conn.execute(
                "SELECT 1 FROM sqlite_master WHERE type='table' AND name='idb_records'").fetchone() is not None
            version = self._conn.execute("PRAGMA user_version").fetchone()[0]
            if had_tables and version < _FORMAT_VERSION:
                self._migrate_from_v0()
            self._conn.executescript(_SCHEMA)
            self._conn.execute(f"PRAGMA user_version = {_FORMAT_VERSION}")
            self._conn.commit()

    def close(self) -> None:
        with self._lock:
            self._conn.close()

    def _migrate_from_v0(self) -> None:
        """Формат 0 (до подключения к JS): числа кодировались десятичной строкой, key_path был голой
        строкой, не было версий БД и index_key_json. Перекодируем ключи и перестраиваем индексы."""
        c = self._conn
        try:
            c.execute("ALTER TABLE idb_index_entries ADD COLUMN index_key_json TEXT NOT NULL DEFAULT ''")
        except sqlite3.OperationalError:
            pass   # столбец уже есть
        c.executescript(_SCHEMA)
        for origin, db, store, kp in c.execute("SELECT origin, db_name, store_name, key_path FROM idb_object_stores").fetchall():
            if kp is not None and not kp.startswith(('"', "[")):
                c.execute("UPDATE idb_object_stores SET key_path=? WHERE origin=? AND db_name=? AND store_name=?",
                          (json.dumps(kp), origin, db, store))
        for origin, db, store, idx, kp in c.execute("SELECT origin, db_name, store_name, index_name, key_path FROM idb_indexes").fetchall():
            if not kp.startswith(('"', "[")):
                c.execute("UPDATE idb_indexes SET key_path=? WHERE origin=? AND db_name=? AND store_name=? AND index_name=?",
                          (json.dumps(kp), origin, db, store, idx))
        c.execute("DELETE FROM idb_index_entries")
        for row in c.execute("SELECT origin, db_name, store_name, key_encoded, key_json, value_json FROM idb_records").fetchall():
            origin, db, store, old_enc, key_json, value_json = row
            new_enc = encode_key(json.loads(key_json))
            c.execute("UPDATE idb_records SET key_encoded=? WHERE origin=? AND db_name=? AND store_name=? AND key_encoded=?",
                      (new_enc, origin, db, store, old_enc))
            self._reindex_record(origin, db, store, new_enc, json.loads(value_json))
        c.execute("INSERT OR IGNORE INTO idb_databases (origin, db_name, version) "
                  "SELECT DISTINCT origin, db_name, 1 FROM idb_object_stores")
        c.commit()

    # ------------------------------------------------------------------ #
    # Databases
    # ------------------------------------------------------------------ #

    def get_version(self, origin: str, db_name: str) -> int:
        """Версия database; 0 — базы нет."""
        with self._lock:
            row = self._conn.execute("SELECT version FROM idb_databases WHERE origin=? AND db_name=?",
                                     (origin, db_name)).fetchone()
        return row[0] if row else 0

    def set_version(self, origin: str, db_name: str, version: int, *, undo: list | None = None) -> None:
        with self._lock:
            if undo is not None:
                undo.append(("version", db_name, self.get_version(origin, db_name)))
            self._conn.execute(
                "INSERT INTO idb_databases (origin, db_name, version) VALUES (?, ?, ?) "
                "ON CONFLICT(origin, db_name) DO UPDATE SET version=excluded.version", (origin, db_name, version))
            self._conn.commit()

    def list_databases(self, origin: str) -> list[tuple[str, int]]:
        with self._lock:
            return list(self._conn.execute(
                "SELECT db_name, version FROM idb_databases WHERE origin=? ORDER BY db_name", (origin,)).fetchall())

    def delete_database(self, origin: str, db_name: str) -> None:
        with self._lock:
            for table in ("idb_records", "idb_index_entries", "idb_indexes", "idb_object_stores", "idb_databases"):
                self._conn.execute(f"DELETE FROM {table} WHERE origin=? AND db_name=?", (origin, db_name))
            self._conn.commit()

    # ------------------------------------------------------------------ #
    # Object stores / indexes (схема)
    # ------------------------------------------------------------------ #

    def create_object_store(
        self, origin: str, db_name: str, store_name: str,
        *, key_path: str | list | None = None, auto_increment: bool = False, undo: list | None = None,
    ) -> None:
        """Аналог db.createObjectStore(name, options) — вызывается из upgrade-транзакции.
        Существующий store -> ConstraintError (как в браузерах)."""
        with self._lock:
            if self._store_row(origin, db_name, store_name) is not None:
                raise ConstraintError(f"object store {store_name!r} already exists")
            if auto_increment and (key_path == "" or isinstance(key_path, list)):
                raise IndexedDBError("autoIncrement with empty or array keyPath is not allowed")
            self._conn.execute(
                "INSERT INTO idb_object_stores (origin, db_name, store_name, key_path, auto_increment, next_auto_key) "
                "VALUES (?, ?, ?, ?, ?, 1)", (origin, db_name, store_name, _path_json(key_path), int(auto_increment)))
            self._conn.commit()
            if undo is not None:
                undo.append(("drop_store", db_name, store_name))

    def delete_object_store(self, origin: str, db_name: str, store_name: str, *, undo: list | None = None) -> None:
        with self._lock:
            row = self._store_row(origin, db_name, store_name)
            if row is None:
                raise NotFoundError(f"object store {store_name!r} not found")
            if undo is not None:   # снимок схемы и данных: откат возвращает store целиком
                undo.append(("restore_store", db_name, store_name, row,
                             self._conn.execute("SELECT index_name, key_path, is_unique, multi_entry FROM idb_indexes "
                                                "WHERE origin=? AND db_name=? AND store_name=?",
                                                (origin, db_name, store_name)).fetchall(),
                             self._conn.execute("SELECT key_encoded, key_json, value_json FROM idb_records "
                                                "WHERE origin=? AND db_name=? AND store_name=?",
                                                (origin, db_name, store_name)).fetchall()))
            for table in ("idb_records", "idb_index_entries", "idb_indexes", "idb_object_stores"):
                self._conn.execute(f"DELETE FROM {table} WHERE origin=? AND db_name=? AND store_name=?",
                                   (origin, db_name, store_name))
            self._conn.commit()

    def _store_row(self, origin: str, db_name: str, store_name: str):
        return self._conn.execute(
            "SELECT key_path, auto_increment, next_auto_key FROM idb_object_stores "
            "WHERE origin=? AND db_name=? AND store_name=?", (origin, db_name, store_name)).fetchone()

    def list_object_stores(self, origin: str, db_name: str) -> list[ObjectStoreSchema]:
        with self._lock:
            rows = self._conn.execute(
                "SELECT store_name, key_path, auto_increment FROM idb_object_stores "
                "WHERE origin=? AND db_name=? ORDER BY store_name", (origin, db_name)).fetchall()
        return [ObjectStoreSchema(name=r[0], key_path=_path_from_json(r[1]), auto_increment=bool(r[2])) for r in rows]

    def list_indexes(self, origin: str, db_name: str, store_name: str | None = None) -> list[IndexSchema]:
        query = ("SELECT index_name, store_name, key_path, is_unique, multi_entry FROM idb_indexes "
                 "WHERE origin=? AND db_name=?")
        params: list = [origin, db_name]
        if store_name is not None:
            query += " AND store_name=?"
            params.append(store_name)
        with self._lock:
            rows = self._conn.execute(query + " ORDER BY index_name", params).fetchall()
        return [IndexSchema(r[0], r[1], _path_from_json(r[2]), bool(r[3]), bool(r[4])) for r in rows]

    def create_index(
        self, origin: str, db_name: str, store_name: str, index_name: str,
        key_path: str | list, *, unique: bool = False, multi_entry: bool = False, undo: list | None = None,
    ) -> None:
        """Аналог store.createIndex(name, keyPath, options). Существующие записи индексируются
        ретроактивно; если они нарушают unique — ConstraintError и индекс не создаётся."""
        with self._lock:
            if self._store_row(origin, db_name, store_name) is None:
                raise NotFoundError(f"object store {store_name!r} not found")
            exists = self._conn.execute(
                "SELECT 1 FROM idb_indexes WHERE origin=? AND db_name=? AND store_name=? AND index_name=?",
                (origin, db_name, store_name, index_name)).fetchone()
            if exists:
                raise ConstraintError(f"index {index_name!r} already exists")
            if multi_entry and isinstance(key_path, list):
                raise IndexedDBError("multiEntry is not allowed with an array keyPath")
            self._conn.execute(
                "INSERT INTO idb_indexes (origin, db_name, store_name, index_name, key_path, is_unique, multi_entry) "
                "VALUES (?, ?, ?, ?, ?, ?, ?)",
                (origin, db_name, store_name, index_name, json.dumps(key_path), int(unique), int(multi_entry)))
            try:
                for pk_enc, value_json in self._conn.execute(
                        "SELECT key_encoded, value_json FROM idb_records WHERE origin=? AND db_name=? AND store_name=?",
                        (origin, db_name, store_name)).fetchall():
                    for entry in self._index_entries(json.loads(value_json), key_path, multi_entry):
                        enc = encode_key(entry)
                        if unique and self._conn.execute(
                                "SELECT 1 FROM idb_index_entries WHERE origin=? AND db_name=? AND store_name=? "
                                "AND index_name=? AND index_key_encoded=? AND primary_key_encoded<>?",
                                (origin, db_name, store_name, index_name, enc, pk_enc)).fetchone():
                            raise ConstraintError(f"unique index {index_name!r}: existing records violate it")
                        self._conn.execute(
                            "INSERT INTO idb_index_entries (origin, db_name, store_name, index_name, index_key_encoded, "
                            "index_key_json, primary_key_encoded) VALUES (?, ?, ?, ?, ?, ?, ?)",
                            (origin, db_name, store_name, index_name, enc, json.dumps(entry), pk_enc))
            except Exception:
                self._conn.rollback()
                raise
            self._conn.commit()
            if undo is not None:
                undo.append(("drop_index", db_name, store_name, index_name))

    def delete_index(self, origin: str, db_name: str, store_name: str, index_name: str, *, undo: list | None = None) -> None:
        with self._lock:
            row = self._conn.execute(
                "SELECT key_path, is_unique, multi_entry FROM idb_indexes "
                "WHERE origin=? AND db_name=? AND store_name=? AND index_name=?",
                (origin, db_name, store_name, index_name)).fetchone()
            if row is None:
                raise NotFoundError(f"index {index_name!r} not found")
            if undo is not None:
                undo.append(("restore_index", db_name, store_name, index_name, row))
            for table in ("idb_indexes", "idb_index_entries"):
                self._conn.execute(f"DELETE FROM {table} WHERE origin=? AND db_name=? AND store_name=? AND index_name=?",
                                   (origin, db_name, store_name, index_name))
            self._conn.commit()

    @staticmethod
    def _index_entries(value: Any, key_path: str | list, multi_entry: bool) -> list:
        """Ключи индекса для value: [] (не индексируется), [k] или по элементу для multiEntry."""
        if multi_entry and not isinstance(key_path, list):
            raw = _extract(value, key_path)
            if isinstance(raw, list):
                seen, out = set(), []
                for element in raw:
                    k = _as_key(element)
                    if k is not None and encode_key(k) not in seen:
                        seen.add(encode_key(k))
                        out.append(k)
                return out
        k = extract_key(value, key_path)
        return [] if k is None else [k]

    def _reindex_record(self, origin: str, db_name: str, store_name: str, pk_enc: str, value: Any) -> None:
        """Пересобирает записи индексов для одной записи (вызывать под lock, без commit)."""
        self._conn.execute("DELETE FROM idb_index_entries WHERE origin=? AND db_name=? AND store_name=? "
                           "AND primary_key_encoded=?", (origin, db_name, store_name, pk_enc))
        for index_name, kp_json, multi in self._conn.execute(
                "SELECT index_name, key_path, multi_entry FROM idb_indexes WHERE origin=? AND db_name=? AND store_name=?",
                (origin, db_name, store_name)).fetchall():
            for entry in self._index_entries(value, json.loads(kp_json), bool(multi)):
                self._conn.execute(
                    "INSERT INTO idb_index_entries (origin, db_name, store_name, index_name, index_key_encoded, "
                    "index_key_json, primary_key_encoded) VALUES (?, ?, ?, ?, ?, ?, ?)",
                    (origin, db_name, store_name, index_name, encode_key(entry), json.dumps(entry), pk_enc))

    # ------------------------------------------------------------------ #
    # Record CRUD
    # ------------------------------------------------------------------ #

    def add(self, origin: str, db_name: str, store_name: str, value: Any, key: Any = None, *, undo: list | None = None) -> Any:
        """store.add(value, key?) — ConstraintError, если ключ уже существует. Возвращает ключ."""
        return self._write(origin, db_name, store_name, value, key, overwrite=False, undo=undo)

    def put(self, origin: str, db_name: str, store_name: str, value: Any, key: Any = None, *, undo: list | None = None) -> Any:
        """store.put(value, key?) — вставка или перезапись. Возвращает ключ."""
        return self._write(origin, db_name, store_name, value, key, overwrite=True, undo=undo)

    def _write(self, origin, db_name, store_name, value, explicit_key, *, overwrite: bool, undo: list | None):
        with self._lock:
            row = self._store_row(origin, db_name, store_name)
            if row is None:
                raise NotFoundError(f"object store {store_name!r} not found in database {db_name!r}")
            key_path, auto_inc, next_key = _path_from_json(row[0]), bool(row[1]), row[2]
            generated = False
            if key_path is not None:
                if explicit_key is not None:
                    raise DataError("an explicit key cannot be used with an in-line keyPath")
                key = extract_key(value, key_path)
                if key is None:
                    if not auto_inc or isinstance(key_path, list):
                        raise DataError(f"value has no valid key at keyPath {key_path!r}")
                    key, generated = next_key, True
                    if not isinstance(value, dict):
                        raise DataError("cannot inject a generated key into a non-object value")
                    _set_by_path(value, key_path, key)
            elif explicit_key is not None:
                key = validate_key(explicit_key)
            elif auto_inc:
                key, generated = next_key, True
            else:
                raise DataError("object store has no keyPath and no key generator: an explicit key is required")

            key_enc = encode_key(key)
            existing = self._conn.execute(
                "SELECT key_json, value_json FROM idb_records WHERE origin=? AND db_name=? AND store_name=? AND key_encoded=?",
                (origin, db_name, store_name, key_enc)).fetchone()
            if existing is not None and not overwrite:
                raise ConstraintError(f"key already exists in store {store_name!r}")
            self._check_unique(origin, db_name, store_name, key_enc, value)

            if undo is not None:
                if auto_inc and not any(u[0] == "autokey" and u[2] == store_name for u in undo):
                    undo.append(("autokey", db_name, store_name, next_key))
                undo.append(("restore_record", db_name, store_name, key_enc, existing))

            self._conn.execute(
                "INSERT INTO idb_records (origin, db_name, store_name, key_encoded, key_json, value_json) "
                "VALUES (?, ?, ?, ?, ?, ?) ON CONFLICT(origin, db_name, store_name, key_encoded) "
                "DO UPDATE SET value_json=excluded.value_json, key_json=excluded.key_json",
                (origin, db_name, store_name, key_enc, json.dumps(key), json.dumps(value)))
            self._reindex_record(origin, db_name, store_name, key_enc, value)
            if auto_inc and isinstance(key, (int, float)) and not isinstance(key, bool) and key >= next_key:
                # генератор ключей обгоняет любой явно записанный числовой ключ (спека §2.7.2)
                self._conn.execute("UPDATE idb_object_stores SET next_auto_key=? WHERE origin=? AND db_name=? AND store_name=?",
                                   (min(math.floor(key), 2 ** 53) + 1, origin, db_name, store_name))
            elif generated:
                self._conn.execute("UPDATE idb_object_stores SET next_auto_key=next_auto_key+1 "
                                   "WHERE origin=? AND db_name=? AND store_name=?", (origin, db_name, store_name))
            self._conn.commit()
        return key

    def _check_unique(self, origin, db_name, store_name, pk_enc, value) -> None:
        for index_name, kp_json, multi in self._conn.execute(
                "SELECT index_name, key_path, multi_entry FROM idb_indexes WHERE origin=? AND db_name=? AND store_name=? "
                "AND is_unique=1", (origin, db_name, store_name)).fetchall():
            for entry in self._index_entries(value, json.loads(kp_json), bool(multi)):
                clash = self._conn.execute(
                    "SELECT 1 FROM idb_index_entries WHERE origin=? AND db_name=? AND store_name=? AND index_name=? "
                    "AND index_key_encoded=? AND primary_key_encoded<>?",
                    (origin, db_name, store_name, index_name, encode_key(entry), pk_enc)).fetchone()
                if clash:
                    raise ConstraintError(f"unique index {index_name!r} violated")

    def get(self, origin: str, db_name: str, store_name: str, key: Any) -> Any | None:
        rows = self.query(origin, db_name, store_name, lower=key, upper=key, limit=1)
        return rows[0].value if rows else None

    def delete(self, origin: str, db_name: str, store_name: str, key: Any = None, *,
               lower: Any = None, upper: Any = None, lower_open: bool = False, upper_open: bool = False,
               undo: list | None = None) -> int:
        """store.delete(key | IDBKeyRange); без аргументов — все записи. Возвращает число удалённых."""
        if key is not None:
            lower = upper = key
            lower_open = upper_open = False
        conditions, params = self._range_conditions("key_encoded", lower, upper, lower_open, upper_open)
        with self._lock:
            self._require_store(origin, db_name, store_name)
            where = "origin=? AND db_name=? AND store_name=?" + "".join(f" AND {c}" for c in conditions)
            args = [origin, db_name, store_name] + params
            rows = self._conn.execute(f"SELECT key_encoded, key_json, value_json FROM idb_records WHERE {where}", args).fetchall()
            for key_enc, key_json, value_json in rows:
                if undo is not None:
                    undo.append(("restore_record", db_name, store_name, key_enc, (key_json, value_json)))
                self._conn.execute("DELETE FROM idb_records WHERE origin=? AND db_name=? AND store_name=? AND key_encoded=?",
                                   (origin, db_name, store_name, key_enc))
                self._conn.execute("DELETE FROM idb_index_entries WHERE origin=? AND db_name=? AND store_name=? "
                                   "AND primary_key_encoded=?", (origin, db_name, store_name, key_enc))
            self._conn.commit()
        return len(rows)

    def clear(self, origin: str, db_name: str, store_name: str, *, undo: list | None = None) -> None:
        self.delete(origin, db_name, store_name, undo=undo)

    def _require_store(self, origin: str, db_name: str, store_name: str) -> None:
        if self._store_row(origin, db_name, store_name) is None:
            raise NotFoundError(f"object store {store_name!r} not found in database {db_name!r}")

    # ------------------------------------------------------------------ #
    # Запросы: диапазоны, индексы, направление, пагинация (для курсоров)
    # ------------------------------------------------------------------ #

    @staticmethod
    def _range_conditions(column: str, lower, upper, lower_open, upper_open) -> tuple[list[str], list]:
        conditions, params = [], []
        if lower is not None:
            conditions.append(f"{column} {'>' if lower_open else '>='} ?")
            params.append(encode_key(lower))
        if upper is not None:
            conditions.append(f"{column} {'<' if upper_open else '<='} ?")
            params.append(encode_key(upper))
        return conditions, params

    def query(
        self, origin: str, db_name: str, store_name: str, *,
        index: str | None = None, lower: Any = None, upper: Any = None,
        lower_open: bool = False, upper_open: bool = False,
        direction: str = "next", limit: int | None = None, keys_only: bool = False,
        after: tuple[str, str] | None = None,
    ) -> list[Row]:
        """Выборка записей store (или индекса index) в диапазоне [lower, upper].

        direction: next | prev | nextunique | prevunique (unique — по одной записи на индексный ключ,
        с наименьшим первичным ключом). after=(key_encoded, primary_key_encoded) — продолжить
        ПОСЛЕ этой позиции (так JS-курсор докачивает следующую пачку); для store-запроса
        значим только первый элемент. limit — максимум строк."""
        descending = direction.startswith("prev")
        unique = direction.endswith("unique")
        order = "DESC" if descending else "ASC"
        with self._lock:
            self._require_store(origin, db_name, store_name)
            if index is None:
                conditions, params = self._range_conditions("key_encoded", lower, upper, lower_open, upper_open)
                if after is not None:
                    conditions.append("key_encoded < ?" if descending else "key_encoded > ?")
                    params.append(after[0])
                sql = (f"SELECT key_encoded, key_json, key_json, {'NULL' if keys_only else 'value_json'} FROM idb_records "
                       "WHERE origin=? AND db_name=? AND store_name=?" + "".join(f" AND {c}" for c in conditions) +
                       f" ORDER BY key_encoded {order}")
                args = [origin, db_name, store_name] + params
            else:
                if self._conn.execute("SELECT 1 FROM idb_indexes WHERE origin=? AND db_name=? AND store_name=? AND index_name=?",
                                      (origin, db_name, store_name, index)).fetchone() is None:
                    raise NotFoundError(f"index {index!r} not found")
                conditions, params = self._range_conditions("e.index_key_encoded", lower, upper, lower_open, upper_open)
                if after is not None:
                    cmp = "<" if descending else ">"
                    if unique:   # после последнего индексного ключа — любая запись следующего ключа
                        conditions.append(f"e.index_key_encoded {cmp} ?")
                        params.append(after[0])
                    else:
                        conditions.append(f"(e.index_key_encoded {cmp} ? OR (e.index_key_encoded = ? AND "
                                          f"e.primary_key_encoded {cmp} ?))")
                        params.extend([after[0], after[0], after[1]])
                if unique:
                    conditions.append("e.primary_key_encoded = (SELECT MIN(x.primary_key_encoded) FROM idb_index_entries x "
                                      "WHERE x.origin=e.origin AND x.db_name=e.db_name AND x.store_name=e.store_name "
                                      "AND x.index_name=e.index_name AND x.index_key_encoded=e.index_key_encoded)")
                sql = (f"SELECT e.index_key_encoded, e.index_key_json, r.key_json, "
                       f"{'NULL' if keys_only else 'r.value_json'}, e.primary_key_encoded FROM idb_index_entries e "
                       "JOIN idb_records r ON r.origin=e.origin AND r.db_name=e.db_name AND r.store_name=e.store_name "
                       "AND r.key_encoded=e.primary_key_encoded "
                       "WHERE e.origin=? AND e.db_name=? AND e.store_name=? AND e.index_name=?" +
                       "".join(f" AND {c}" for c in conditions) +
                       f" ORDER BY e.index_key_encoded {order}, e.primary_key_encoded {order}")
                args = [origin, db_name, store_name, index] + params
            if limit is not None:
                sql += " LIMIT ?"
                args.append(limit)
            rows = self._conn.execute(sql, args).fetchall()
        return [Row(key=json.loads(row[1]), primary_key=json.loads(row[2]),
                    value=None if row[3] is None else json.loads(row[3])) for row in rows]

    def position_of(self, origin: str, db_name: str, store_name: str, index: str | None,
                    key: Any, primary_key: Any) -> tuple[str, str]:
        """Позиция `after` для query(): кодированный (индексный|первичный) ключ и первичный ключ."""
        return (encode_key(key if index is not None else primary_key), encode_key(primary_key))

    def count(self, origin: str, db_name: str, store_name: str, *, index: str | None = None,
              lower: Any = None, upper: Any = None, lower_open: bool = False, upper_open: bool = False) -> int:
        with self._lock:
            self._require_store(origin, db_name, store_name)
            if index is None:
                conditions, params = self._range_conditions("key_encoded", lower, upper, lower_open, upper_open)
                sql = ("SELECT COUNT(*) FROM idb_records WHERE origin=? AND db_name=? AND store_name=?" +
                       "".join(f" AND {c}" for c in conditions))
                args = [origin, db_name, store_name] + params
            else:
                conditions, params = self._range_conditions("index_key_encoded", lower, upper, lower_open, upper_open)
                sql = ("SELECT COUNT(*) FROM idb_index_entries WHERE origin=? AND db_name=? AND store_name=? AND index_name=?" +
                       "".join(f" AND {c}" for c in conditions))
                args = [origin, db_name, store_name, index] + params
            return self._conn.execute(sql, args).fetchone()[0]

    # Совместимые тонкие обёртки (прежний API модуля) ---------------------
    def get_all(self, origin: str, db_name: str, store_name: str, *, limit: int | None = None) -> list[Record]:
        return [Record(r.primary_key, r.value) for r in self.query(origin, db_name, store_name, limit=limit)]

    def get_range(self, origin: str, db_name: str, store_name: str, *, lower: Any = None, upper: Any = None,
                  lower_open: bool = False, upper_open: bool = False) -> list[Record]:
        return [Record(r.primary_key, r.value) for r in self.query(
            origin, db_name, store_name, lower=lower, upper=upper, lower_open=lower_open, upper_open=upper_open)]

    def get_by_index(self, origin: str, db_name: str, store_name: str, index_name: str, index_key: Any) -> Record | None:
        rows = self.query(origin, db_name, store_name, index=index_name, lower=index_key, upper=index_key, limit=1)
        return Record(rows[0].primary_key, rows[0].value) if rows else None

    def get_all_by_index(self, origin: str, db_name: str, store_name: str, index_name: str, index_key: Any) -> list[Record]:
        return [Record(r.primary_key, r.value) for r in self.query(
            origin, db_name, store_name, index=index_name, lower=index_key, upper=index_key)]

    # ------------------------------------------------------------------ #
    # Откат
    # ------------------------------------------------------------------ #

    def rollback(self, origin: str, undo: list) -> None:
        """Применяет undo-лог (см. docstring модуля) в обратном порядке и очищает его."""
        with self._lock:
            for action in reversed(undo):
                kind = action[0]
                db = action[1]
                if kind == "restore_record":
                    _, _, store, key_enc, previous = action
                    self._conn.execute("DELETE FROM idb_records WHERE origin=? AND db_name=? AND store_name=? AND key_encoded=?",
                                       (origin, db, store, key_enc))
                    self._conn.execute("DELETE FROM idb_index_entries WHERE origin=? AND db_name=? AND store_name=? "
                                       "AND primary_key_encoded=?", (origin, db, store, key_enc))
                    if previous is not None:
                        self._conn.execute(
                            "INSERT INTO idb_records (origin, db_name, store_name, key_encoded, key_json, value_json) "
                            "VALUES (?, ?, ?, ?, ?, ?)", (origin, db, store, key_enc, previous[0], previous[1]))
                        self._reindex_record(origin, db, store, key_enc, json.loads(previous[1]))
                elif kind == "autokey":
                    self._conn.execute("UPDATE idb_object_stores SET next_auto_key=? WHERE origin=? AND db_name=? AND store_name=?",
                                       (action[3], origin, db, action[2]))
                elif kind == "drop_store":
                    for table in ("idb_records", "idb_index_entries", "idb_indexes", "idb_object_stores"):
                        self._conn.execute(f"DELETE FROM {table} WHERE origin=? AND db_name=? AND store_name=?",
                                           (origin, db, action[2]))
                elif kind == "restore_store":
                    _, _, store, row, indexes, records = action
                    self._conn.execute("INSERT OR REPLACE INTO idb_object_stores (origin, db_name, store_name, key_path, "
                                       "auto_increment, next_auto_key) VALUES (?, ?, ?, ?, ?, ?)",
                                       (origin, db, store, row[0], row[1], row[2]))
                    for name, kp, uniq, multi in indexes:
                        self._conn.execute("INSERT OR REPLACE INTO idb_indexes (origin, db_name, store_name, index_name, "
                                           "key_path, is_unique, multi_entry) VALUES (?, ?, ?, ?, ?, ?, ?)",
                                           (origin, db, store, name, kp, uniq, multi))
                    for key_enc, key_json, value_json in records:
                        self._conn.execute("INSERT OR REPLACE INTO idb_records (origin, db_name, store_name, key_encoded, "
                                           "key_json, value_json) VALUES (?, ?, ?, ?, ?, ?)",
                                           (origin, db, store, key_enc, key_json, value_json))
                        self._reindex_record(origin, db, store, key_enc, json.loads(value_json))
                elif kind == "drop_index":
                    for table in ("idb_indexes", "idb_index_entries"):
                        self._conn.execute(f"DELETE FROM {table} WHERE origin=? AND db_name=? AND store_name=? AND index_name=?",
                                           (origin, db, action[2], action[3]))
                elif kind == "restore_index":
                    _, _, store, name, row = action
                    self._conn.execute("INSERT OR REPLACE INTO idb_indexes (origin, db_name, store_name, index_name, key_path, "
                                       "is_unique, multi_entry) VALUES (?, ?, ?, ?, ?, ?, ?)",
                                       (origin, db, store, name, row[0], row[1], row[2]))
                    for pk_enc, value_json in self._conn.execute(
                            "SELECT key_encoded, value_json FROM idb_records WHERE origin=? AND db_name=? AND store_name=?",
                            (origin, db, store)).fetchall():
                        self._reindex_record(origin, db, store, pk_enc, json.loads(value_json))
                elif kind == "version":
                    if action[2] == 0:
                        for table in ("idb_records", "idb_index_entries", "idb_indexes", "idb_object_stores", "idb_databases"):
                            self._conn.execute(f"DELETE FROM {table} WHERE origin=? AND db_name=?", (origin, db))
                    else:
                        self._conn.execute("INSERT OR REPLACE INTO idb_databases (origin, db_name, version) VALUES (?, ?, ?)",
                                           (origin, db, action[2]))
            self._conn.commit()
        undo.clear()
