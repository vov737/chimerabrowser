"""
history/bookmarks.py — закладки браузера поверх sqlite3.

Контракт модуля (см. ARCHITECTURE.md): независим от db.py (история) и от
parser/network. Общая идея с history/db.py (тоже sqlite3, тоже WAL), но
намеренно отдельный файл и отдельная БД по умолчанию — закладки живут
дольше истории (история может очищаться регулярно, закладки — нет) и
семантически это разные сущности с разным жизненным циклом.

Папки реализованы как self-referencing дерево (parent_id), а не плоский
folder-string — это позволяет вложенные папки (Работа/Проекты/Chimera) и
переименование папки без переписывания всех закладок внутри неё.
"""

# Vibecoded with Claude Sonnet 5 on High effort, now with Sonnet 5.5 (you)

from __future__ import annotations

import sqlite3
import threading
import time
from pathlib import Path
from typing import NamedTuple


class Folder(NamedTuple):
    folder_id: int
    name: str
    parent_id: int | None    # None = папка верхнего уровня


class Bookmark(NamedTuple):
    bookmark_id: int
    url: str
    title: str
    folder_id: int | None    # None = вне папок, "прочее"
    created_at: float
    position: int             # порядок внутри папки для ручной сортировки


_SCHEMA = """
CREATE TABLE IF NOT EXISTS bookmark_folders (
    folder_id   INTEGER PRIMARY KEY AUTOINCREMENT,
    name        TEXT NOT NULL,
    parent_id   INTEGER REFERENCES bookmark_folders(folder_id) ON DELETE CASCADE,
    created_at  REAL NOT NULL
);
CREATE INDEX IF NOT EXISTS idx_folder_parent ON bookmark_folders(parent_id);

CREATE TABLE IF NOT EXISTS bookmarks (
    bookmark_id INTEGER PRIMARY KEY AUTOINCREMENT,
    url         TEXT NOT NULL,
    title       TEXT NOT NULL DEFAULT '',
    folder_id   INTEGER REFERENCES bookmark_folders(folder_id) ON DELETE SET NULL,
    created_at  REAL NOT NULL,
    position    INTEGER NOT NULL DEFAULT 0
);
-- Примечание: намеренно НЕТ UNIQUE(url, folder_id) constraint — SQL считает
-- NULL != NULL даже внутри UNIQUE, так что для folder_id IS NULL такой
-- constraint не защитил бы от дублей и создавал бы ложное чувство защиты.
-- Дедупликация делается явной проверкой в BookmarkStore.add_bookmark().
CREATE INDEX IF NOT EXISTS idx_bookmark_folder ON bookmarks(folder_id);
"""


class BookmarkStore:
    def __init__(self, db_path: str | Path = "chimera_bookmarks.sqlite3"):
        self._lock = threading.Lock()
        self._conn = sqlite3.connect(str(db_path), check_same_thread=False)
        self._conn.execute("PRAGMA journal_mode=WAL")
        self._conn.execute("PRAGMA synchronous=NORMAL")
        self._conn.execute("PRAGMA foreign_keys=ON")  # нужно для ON DELETE CASCADE/SET NULL
        self._conn.executescript(_SCHEMA)
        self._conn.commit()

    def close(self) -> None:
        with self._lock:
            self._conn.close()

    # ------------------------------------------------------------------ #
    # Папки
    # ------------------------------------------------------------------ #

    def create_folder(self, name: str, parent_id: int | None = None) -> int:
        with self._lock:
            cur = self._conn.execute(
                "INSERT INTO bookmark_folders (name, parent_id, created_at) VALUES (?, ?, ?)",
                (name, parent_id, time.time()),
            )
            self._conn.commit()
            return cur.lastrowid

    def rename_folder(self, folder_id: int, new_name: str) -> None:
        with self._lock:
            self._conn.execute(
                "UPDATE bookmark_folders SET name = ? WHERE folder_id = ?", (new_name, folder_id)
            )
            self._conn.commit()

    def delete_folder(self, folder_id: int, *, move_bookmarks_to: int | None = None) -> None:
        """Удаляет папку. Дочерние папки удаляются каскадно (ON DELETE CASCADE).
        Закладки внутри папки переносятся в move_bookmarks_to (по умолчанию
        None — становятся закладками верхнего уровня, а не удаляются вместе
        с папкой: потеря закладок при случайном удалении папки — плохой UX)."""
        with self._lock:
            if move_bookmarks_to is not None:
                self._conn.execute(
                    "UPDATE bookmarks SET folder_id = ? WHERE folder_id = ?",
                    (move_bookmarks_to, folder_id),
                )
            else:
                self._conn.execute(
                    "UPDATE bookmarks SET folder_id = NULL WHERE folder_id = ?", (folder_id,)
                )
            self._conn.execute("DELETE FROM bookmark_folders WHERE folder_id = ?", (folder_id,))
            self._conn.commit()

    def list_folders(self, parent_id: int | None = None) -> list[Folder]:
        """Список папок на одном уровне вложенности (parent_id=None — папки
        верхнего уровня). Для полного дерева вызывающий код обходит рекурсивно."""
        with self._lock:
            if parent_id is None:
                rows = self._conn.execute(
                    "SELECT folder_id, name, parent_id FROM bookmark_folders WHERE parent_id IS NULL ORDER BY name"
                ).fetchall()
            else:
                rows = self._conn.execute(
                    "SELECT folder_id, name, parent_id FROM bookmark_folders WHERE parent_id = ? ORDER BY name",
                    (parent_id,),
                ).fetchall()
        return [Folder(*row) for row in rows]

    # ------------------------------------------------------------------ #
    # Закладки
    # ------------------------------------------------------------------ #

    def add_bookmark(self, url: str, title: str = "", folder_id: int | None = None) -> int:
        """Добавляет закладку. Допускает одну и ту же страницу в разных
        папках одновременно, но не дублирование в одной и той же папке —
        повторный вызов для того же (url, folder_id) обновит существующую
        запись (title) вместо дубликата.

        Проверка существования делается вручную (SELECT перед INSERT), а не
        через ON CONFLICT(url, folder_id): SQL по стандарту считает
        NULL != NULL даже внутри UNIQUE-констрейнта, так что для закладок
        без папки (folder_id IS NULL) ON CONFLICT никогда бы не сработал и
        плодил бы дубликаты при повторном добавлении одного и того же URL."""
        with self._lock:
            existing = self._conn.execute(
                "SELECT bookmark_id FROM bookmarks WHERE url = ? AND folder_id IS ?",
                (url, folder_id),
            ).fetchone()
            if existing is not None:
                self._conn.execute(
                    "UPDATE bookmarks SET title = ? WHERE bookmark_id = ?", (title, existing[0])
                )
                self._conn.commit()
                return existing[0]

            position = self._conn.execute(
                "SELECT COALESCE(MAX(position), -1) + 1 FROM bookmarks WHERE folder_id IS ?",
                (folder_id,),
            ).fetchone()[0]
            cur = self._conn.execute(
                """INSERT INTO bookmarks (url, title, folder_id, created_at, position)
                   VALUES (?, ?, ?, ?, ?)""",
                (url, title, folder_id, time.time(), position),
            )
            self._conn.commit()
            return cur.lastrowid

    def remove_bookmark(self, bookmark_id: int) -> None:
        with self._lock:
            self._conn.execute("DELETE FROM bookmarks WHERE bookmark_id = ?", (bookmark_id,))
            self._conn.commit()

    def is_bookmarked(self, url: str) -> bool:
        """Для UI — заполнена ли звёздочка в адресной строке для текущего URL
        (в любой папке, не только 'без папки')."""
        with self._lock:
            row = self._conn.execute(
                "SELECT 1 FROM bookmarks WHERE url = ? LIMIT 1", (url,)
            ).fetchone()
        return row is not None

    def list_bookmarks(self, folder_id: int | None = None) -> list[Bookmark]:
        """folder_id=None означает закладки БЕЗ папки (верхний уровень), а
        не 'все закладки' — для 'всех' есть list_all_bookmarks()."""
        with self._lock:
            rows = self._conn.execute(
                """SELECT bookmark_id, url, title, folder_id, created_at, position
                   FROM bookmarks WHERE folder_id IS ? ORDER BY position""",
                (folder_id,),
            ).fetchall()
        return [Bookmark(*row) for row in rows]

    def list_all_bookmarks(self) -> list[Bookmark]:
        with self._lock:
            rows = self._conn.execute(
                """SELECT bookmark_id, url, title, folder_id, created_at, position
                   FROM bookmarks ORDER BY created_at DESC"""
            ).fetchall()
        return [Bookmark(*row) for row in rows]

    def search(self, query: str, limit: int = 20) -> list[Bookmark]:
        """Простой LIKE-поиск — объём закладок обычно на 1-2 порядка меньше
        истории посещений, полнотекстовый индекс (как в history/db.py)
        избыточен для этого масштаба данных."""
        like_pattern = f"%{query}%"
        with self._lock:
            rows = self._conn.execute(
                """SELECT bookmark_id, url, title, folder_id, created_at, position
                   FROM bookmarks WHERE url LIKE ? OR title LIKE ?
                   ORDER BY created_at DESC LIMIT ?""",
                (like_pattern, like_pattern, limit),
            ).fetchall()
        return [Bookmark(*row) for row in rows]

    def move_bookmark(self, bookmark_id: int, new_folder_id: int | None) -> None:
        with self._lock:
            position = self._conn.execute(
                "SELECT COALESCE(MAX(position), -1) + 1 FROM bookmarks WHERE folder_id IS ?",
                (new_folder_id,),
            ).fetchone()[0]
            self._conn.execute(
                "UPDATE bookmarks SET folder_id = ?, position = ? WHERE bookmark_id = ?",
                (new_folder_id, position, bookmark_id),
            )
            self._conn.commit()
