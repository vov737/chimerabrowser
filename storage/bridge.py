"""
storage/bridge.py — мост между JS-слоем (js/storage_shim.py) и бэкендами webstorage.py / indexeddb.py.

МОДЕЛЬ ОБМЕНА. В движке нет синхронного вызова JS -> Python, зато есть тик (WebGlobals.pump):
  * localStorage/sessionStorage читаются синхронно из СНИМКА (snapshot), который Python отдаёт
    странице при загрузке; записи JS складывает в очередь, а мост применяет их к sqlite на ближайшем
    тике (<= 16 мс) либо при flush_storage()/закрытии страницы;
  * IndexedDB асинхронен по самой спеке: JS кладёт операции в очередь, мост исполняет их и
    возвращает результаты сообщениями; после доставки результатов JS-колбэки могут породить новые
    операции — pump повторяет раунды в том же тике, так что цепочка зависимых запросов не стоит
    по 16 мс на каждый.

МЕЖВКЛАДОЧНОСТЬ. localStorage общий для всех вкладок одного origin: запись в одной вкладке меняет
снимки остальных и порождает у них событие `storage`. Открытые IndexedDB-соединения других вкладок
получают `versionchange` при upgrade/deleteDatabase. В отличие от спеки, upgrade НЕ ждёт закрытия
чужих соединений (нет блокировки/`blocked`) — это упрощение, а не баг: сайты на versionchange
закрывают соединение сами.

Модуль не знает про QuickJS: только dict'ы/списки, сериализуемые в JSON.
"""

# Vibecoded with Claude Sonnet 5 on High effort, now with Sonnet 5.5 (you)

from __future__ import annotations

import logging
from typing import Any
from urllib.parse import urlsplit

from storage.indexeddb import IndexedDB, IndexedDBError, VersionError
from storage.webstorage import LocalStorage, SessionStorage, StorageQuotaExceededError, origin_from_url

_log = logging.getLogger("chimera")

_PERSISTENT_SCHEMES = ("http", "https", "file", "chimera")
QUOTA_BYTES = 8 * 1024 * 1024        # как _MAX_ORIGIN_BYTES в webstorage.py; JS проверяет его до отправки
_WRITE_METHODS = {"add", "put", "delete", "clear"}


def _clean(text: Any) -> str:
    """Одиночные суррогаты JS-строк в UTF-8/sqlite не записать — заменяем на U+FFFD."""
    return text.encode("utf-8", "replace").decode("utf-8") if isinstance(text, str) else str(text)


def _ok(op: dict, result: Any = None) -> dict:
    return {"id": op["id"], "ok": True, "r": result}


def _err(op: dict, name: str, message: str) -> dict:
    return {"id": op["id"], "err": {"name": name, "message": message}}


class _Tx:
    __slots__ = ("db", "rw", "upgrade", "undo")

    def __init__(self, db: str, rw: bool, upgrade: bool = False):
        self.db = db
        self.rw = rw
        self.upgrade = upgrade
        self.undo: list = []


class StorageHub:
    """Один на процесс: общие бэкенды + реестр вкладок (для межвкладочных событий)."""

    def __init__(self, local: LocalStorage | None, session: SessionStorage | None, idb: IndexedDB | None):
        self.local = local
        self.session = session
        self.idb = idb
        self._tabs: dict[int, TabStorage] = {}
        self._next_tab = 1
        self._next_conn = 1

    def tab(self) -> "TabStorage":
        tab_id = self._next_tab
        self._next_tab += 1
        tab = TabStorage(self, tab_id)
        self._tabs[tab_id] = tab
        return tab

    def release(self, tab: "TabStorage") -> None:
        tab.detach()
        self._tabs.pop(tab.tab_id, None)
        if self.session is not None:
            self.session.clear_tab(tab.tab_id)

    def new_conn_id(self) -> int:
        self._next_conn += 1
        return self._next_conn

    def peers(self, origin: str, exclude: "TabStorage"):
        return [t for t in self._tabs.values() if t is not exclude and t.origin == origin and t.persistent]

    def close(self) -> None:
        for tab in list(self._tabs.values()):
            tab.detach()
        for backend in (self.local, self.idb):
            if backend is not None:
                backend.close()


class TabStorage:
    """Состояние хранилищ ОДНОЙ вкладки (одной загруженной в ней страницы за раз)."""

    def __init__(self, hub: StorageHub, tab_id: int):
        self._hub = hub
        self.tab_id = tab_id
        self.origin: str | None = None
        self.url = ""
        self.persistent = False
        self.inbox: list[dict] = []          # сообщения для JS от других вкладок (storage, versionchange)
        self._txs: dict[int, _Tx] = {}
        self._conns: dict[int, str] = {}     # id соединения -> имя БД

    # ------------------------------------------------------------------ #
    # Жизненный цикл страницы
    # ------------------------------------------------------------------ #

    def attach(self, url: str) -> dict:
        """Новая страница вкладки: закрывает хвосты предыдущей и отдаёт снимок для JS."""
        self.detach()
        self.url = url
        scheme = urlsplit(url).scheme.lower()
        self.persistent = scheme in _PERSISTENT_SCHEMES
        self.origin = None
        if self.persistent:
            try:
                self.origin = origin_from_url(url)
            except ValueError:           # битый порт и т.п. — считаем origin непостоянным
                self.persistent = False
        snapshot: dict[str, Any] = {
            "origin": self.origin, "persistent": self.persistent, "quota": QUOTA_BYTES,
            "local": {}, "session": {}, "idb": self._hub.idb is not None and self.persistent,
        }
        if self.persistent:
            if self._hub.local is not None:
                snapshot["local"] = {i.key: i.value for i in self._hub.local.all_items(self.origin)}
            if self._hub.session is not None:
                snapshot["session"] = {i.key: i.value for i in self._hub.session.all_items(self.origin, self.tab_id)}
        return snapshot

    def detach(self) -> None:
        """Страница выгружается: незавершённые IndexedDB-транзакции откатываются (как в браузере)."""
        idb = self._hub.idb
        if idb is not None and self.origin is not None:
            for tx in self._txs.values():
                if tx.undo:
                    try:
                        idb.rollback(self.origin, tx.undo)
                    except Exception:  # noqa: BLE001
                        _log.exception("откат IndexedDB-транзакции при выгрузке страницы")
        self._txs.clear()
        self._conns.clear()
        self.inbox.clear()

    def take_inbox(self) -> list[dict]:
        out, self.inbox = self.inbox, []
        return out

    # ------------------------------------------------------------------ #
    # Обработка операций из JS
    # ------------------------------------------------------------------ #

    def process(self, ops: list[dict]) -> list[dict]:
        """Исполняет очередь операций JS, возвращает сообщения для доставки обратно в JS."""
        out: list[dict] = []
        if not self.persistent:
            for op in ops:     # страница с непостоянным origin (about:, data:): писать некуда
                if "id" in op:
                    out.append(_err(op, "SecurityError", "storage is not available for this origin"))
            return out
        for op in ops:
            try:
                kind = op.get("t")
                if kind in ("ls", "ss"):
                    self._web_storage(kind, op)
                elif kind == "idb":
                    self._idb(op, out)
            except IndexedDBError as exc:
                if "id" in op:
                    out.append(_err(op, exc.name, str(exc)))
            except StorageQuotaExceededError as exc:
                _log.warning("localStorage: %s", exc)
            except Exception as exc:  # noqa: BLE001 — одна кривая операция не должна ронять тик
                _log.exception("ошибка обработки операции хранилища %r", op.get("a"))
                if "id" in op:
                    out.append(_err(op, "UnknownError", f"{type(exc).__name__}: {exc}"))
        return out

    # -- Web Storage ------------------------------------------------------ #

    def _web_storage(self, kind: str, op: dict) -> None:
        action = op["a"]
        hub = self._hub
        if kind == "ls":
            backend, args = hub.local, (self.origin,)
        else:
            backend, args = hub.session, (self.origin, self.tab_id)
        if backend is None:
            return
        old = None
        if action == "set":
            old = backend.get_item(*args, op["k"])
            backend.set_item(*args, _clean(op["k"]), _clean(op["v"]))
        elif action == "remove":
            old = backend.get_item(*args, op["k"])
            backend.remove_item(*args, op["k"])
            if old is None:
                return
        elif action == "clear":
            backend.clear(*args)
        else:
            return
        if kind == "ls":   # localStorage виден другим вкладкам того же origin
            for peer in hub.peers(self.origin, self):
                peer.inbox.append({"t": "ls", "k": op.get("k"), "o": old,
                                   "n": op.get("v") if action == "set" else None, "url": self.url,
                                   "clear": action == "clear"})

    # -- IndexedDB -------------------------------------------------------- #

    def _schema(self, db: str) -> list[dict]:
        idb = self._hub.idb
        stores = []
        indexes = idb.list_indexes(self.origin, db)
        for s in idb.list_object_stores(self.origin, db):
            stores.append({
                "name": s.name, "keyPath": s.key_path, "autoIncrement": s.auto_increment,
                "indexes": [{"name": i.name, "keyPath": i.key_path, "unique": i.unique, "multiEntry": i.multi_entry}
                            for i in indexes if i.store_name == s.name],
            })
        return stores

    def _idb(self, op: dict, out: list) -> None:
        idb = self._hub.idb
        if idb is None:
            if "id" in op:
                out.append(_err(op, "NotSupportedError", "IndexedDB is not available"))
            return
        origin = self.origin
        action = op["a"]

        if action == "open":
            name, version = op["name"], op.get("version")
            current = idb.get_version(origin, name)
            if version is None:
                version = current or 1
            if version < current:
                raise VersionError(f"The requested version ({version}) is less than the existing version ({current}).")
            conn = self._hub.new_conn_id()
            self._conns[conn] = name
            out.append(_ok(op, {"conn": conn, "oldVersion": current, "version": version,
                                "upgrade": version > current, "stores": self._schema(name) if current else []}))

        elif action == "upgradeBegin":
            tx = self._txs[op["tx"]] = _Tx(op["db"], True, upgrade=True)
            old = idb.get_version(origin, op["db"])
            idb.set_version(origin, op["db"], op["newVersion"], undo=tx.undo)
            for peer in self._hub.peers(origin, self):
                if op["db"] in peer._conns.values():
                    peer.inbox.append({"t": "vc", "db": op["db"], "old": old, "new": op["newVersion"]})

        elif action == "req":
            self._idb_request(op, out)

        elif action == "schema":
            self._idb_schema(op, out)

        elif action == "txEnd":
            tx = self._txs.pop(op["tx"], None)
            if tx is not None and not op.get("commit", True) and tx.undo:
                idb.rollback(origin, tx.undo)
            if "id" in op:
                out.append(_ok(op))

        elif action == "closeConn":
            self._conns.pop(op.get("conn"), None)

        elif action == "deleteDatabase":
            name = op["name"]
            old = idb.get_version(origin, name)
            if old:
                for peer in self._hub.peers(origin, self):
                    if name in peer._conns.values():
                        peer.inbox.append({"t": "vc", "db": name, "old": old, "new": None})
                idb.delete_database(origin, name)
            out.append(_ok(op, {"oldVersion": old}))

        elif action == "databases":
            out.append(_ok(op, [{"name": n, "version": v} for n, v in idb.list_databases(origin)]))

        else:
            raise IndexedDBError(f"unknown IndexedDB action {action!r}")

    def _tx_for(self, op: dict, *, write: bool) -> _Tx:
        tx = self._txs.get(op["tx"])
        if tx is None:
            tx = self._txs[op["tx"]] = _Tx(op["db"], bool(op.get("rw")))
        if write and not tx.rw:
            raise IndexedDBError("ReadOnlyError: the transaction is read-only")
        return tx

    def _idb_schema(self, op: dict, out: list) -> None:
        """Изменения схемы — только в upgrade-транзакции (versionchange)."""
        idb, origin = self._hub.idb, self.origin
        tx = self._txs.get(op["tx"])
        if tx is None or not tx.upgrade:
            raise IndexedDBError("InvalidStateError: schema changes are only allowed in an upgrade transaction")
        db, what = tx.db, op["what"]
        if what == "createStore":
            idb.create_object_store(origin, db, op["name"], key_path=op.get("keyPath"),
                                    auto_increment=bool(op.get("autoIncrement")), undo=tx.undo)
        elif what == "deleteStore":
            idb.delete_object_store(origin, db, op["name"], undo=tx.undo)
        elif what == "createIndex":
            idb.create_index(origin, db, op["store"], op["name"], op["keyPath"], unique=bool(op.get("unique")),
                             multi_entry=bool(op.get("multiEntry")), undo=tx.undo)
        elif what == "deleteIndex":
            idb.delete_index(origin, db, op["store"], op["name"], undo=tx.undo)
        if "id" in op:
            out.append(_ok(op))

    def _idb_request(self, op: dict, out: list) -> None:
        idb, origin = self._hub.idb, self.origin
        method, store, args = op["m"], op["store"], op.get("args") or {}
        tx = self._tx_for(op, write=method in _WRITE_METHODS)
        db = tx.db
        undo = tx.undo if tx.rw else None
        rng = args.get("range") or {}
        bounds = {"lower": rng.get("lower"), "upper": rng.get("upper"),
                  "lower_open": bool(rng.get("lowerOpen")), "upper_open": bool(rng.get("upperOpen"))}
        index = args.get("index")

        if method in ("add", "put"):
            fn = idb.add if method == "add" else idb.put
            result: Any = fn(origin, db, store, args["value"], args.get("key"), undo=undo)
        elif method in ("get", "getKey"):
            rows = idb.query(origin, db, store, index=index, limit=1, keys_only=method == "getKey", **bounds)
            if not rows:
                result = {"found": False}
            else:
                result = {"found": True, "v": rows[0].primary_key if method == "getKey" else rows[0].value}
        elif method in ("getAll", "getAllKeys"):
            rows = idb.query(origin, db, store, index=index, limit=args.get("count"),
                             keys_only=method == "getAllKeys", **bounds)
            result = [r.primary_key for r in rows] if method == "getAllKeys" else [r.value for r in rows]
        elif method == "count":
            result = idb.count(origin, db, store, index=index, **bounds)
        elif method == "delete":
            idb.delete(origin, db, store, undo=undo, **bounds)
            result = None
        elif method == "clear":
            idb.clear(origin, db, store, undo=undo)
            result = None
        elif method == "cursor":
            after = args.get("after")
            rows = idb.query(origin, db, store, index=index, direction=args.get("direction", "next"),
                             limit=args.get("limit", 64), keys_only=bool(args.get("keysOnly")),
                             after=tuple(after) if after else None, **bounds)
            result = [{"k": r.key, "pk": r.primary_key, "v": r.value,
                       "pos": list(idb.position_of(origin, db, store, index, r.key, r.primary_key))} for r in rows]
        else:
            raise IndexedDBError(f"unknown request method {method!r}")
        out.append(_ok(op, result))
