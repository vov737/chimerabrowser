"""
history/db.py — история посещений браузера поверх sqlite3.

Контракт модуля (см. ARCHITECTURE.md): полностью независим от parser/network —
просто CRUD с одним входом (record_visit при загрузке страницы) и одним
выходом для UI (search/recent). Не знает о DOM, HTTP-кэше или чём-либо ещё.

Полнотекстовый поиск сделан через FTS5 (contentless-синхронизированная
таблица поверх history_entries) — это даёт поиск по подстрокам в title и url
без ручного LIKE '%...%' (который не может использовать индекс и линейно
сканирует всю таблицу при росте истории до десятков тысяч записей).
"""

# Vibecoded with Claude Sonnet 5 on High effort, now with Sonnet 5.5 (you)

from __future__ import annotations

import sqlite3
import threading
import time
from pathlib import Path
from typing import NamedTuple


class HistoryEntry(NamedTuple):
    entry_id: int
    url: str
    title: str
    last_visited_at: float   # unix timestamp
    visit_count: int


_SCHEMA = """
CREATE TABLE IF NOT EXISTS history_entries (
    entry_id        INTEGER PRIMARY KEY AUTOINCREMENT,
    url             TEXT NOT NULL UNIQUE,
    title           TEXT NOT NULL DEFAULT '',
    first_visited_at REAL NOT NULL,
    last_visited_at REAL NOT NULL,
    visit_count     INTEGER NOT NULL DEFAULT 1
);
CREATE INDEX IF NOT EXISTS idx_last_visited ON history_entries(last_visited_at);

-- FTS5 внешнее содержимое (external content table): не дублирует данные,
-- индексирует title/url из history_entries по entry_id как rowid.
CREATE VIRTUAL TABLE IF NOT EXISTS history_fts USING fts5(
    title, url,
    content='history_entries',
    content_rowid='entry_id'
);

-- Триггеры держат FTS-индекс синхронизированным с основной таблицей
-- автоматически — вызывающему коду не нужно помнить об обновлении индекса.
CREATE TRIGGER IF NOT EXISTS history_ai AFTER INSERT ON history_entries BEGIN
    INSERT INTO history_fts(rowid, title, url) VALUES (new.entry_id, new.title, new.url);
END;
CREATE TRIGGER IF NOT EXISTS history_ad AFTER DELETE ON history_entries BEGIN
    INSERT INTO history_fts(history_fts, rowid, title, url) VALUES ('delete', old.entry_id, old.title, old.url);
END;
CREATE TRIGGER IF NOT EXISTS history_au AFTER UPDATE ON history_entries BEGIN
    INSERT INTO history_fts(history_fts, rowid, title, url) VALUES ('delete', old.entry_id, old.title, old.url);
    INSERT INTO history_fts(rowid, title, url) VALUES (new.entry_id, new.title, new.url);
END;
"""


class HistoryStore:
    """
    Одно sqlite3-соединение на весь сеанс приложения, WAL для параллельного
    чтения (UI может отрисовывать историю, пока идёт запись нового визита).
    """

    def __init__(self, db_path: str | Path = "chimera_history.sqlite3"):
        self._lock = threading.Lock()
        self._conn = sqlite3.connect(str(db_path), check_same_thread=False)
        self._conn.execute("PRAGMA journal_mode=WAL")
        self._conn.execute("PRAGMA synchronous=NORMAL")
        self._conn.executescript(_SCHEMA)
        self._conn.commit()

    def close(self) -> None:
        with self._lock:
            self._conn.close()

    # ------------------------------------------------------------------ #
    # Публичный API
    # ------------------------------------------------------------------ #

    def record_visit(self, url: str, title: str = "") -> None:
        """Вызывается при каждой загрузке страницы. Если URL уже есть в
        истории — увеличивает visit_count и обновляет title/timestamp
        (title может подъехать позже, чем сам URL — страница сначала
        начинает грузиться, потом парсится <title>)."""
        now = time.time()
        with self._lock:
            self._conn.execute(
                """INSERT INTO history_entries (url, title, first_visited_at, last_visited_at, visit_count)
                   VALUES (?, ?, ?, ?, 1)
                   ON CONFLICT(url) DO UPDATE SET
                     title = CASE WHEN excluded.title != '' THEN excluded.title ELSE history_entries.title END,
                     last_visited_at = excluded.last_visited_at,
                     visit_count = history_entries.visit_count + 1""",
                (url, title, now, now),
            )
            self._conn.commit()

    def update_title(self, url: str, title: str) -> None:
        """Отдельный метод для случая, когда <title> страницы становится
        известен уже после того, как record_visit был вызван (типичный
        порядок: network отдал байты -> record_visit -> parser нашёл title)."""
        with self._lock:
            self._conn.execute(
                "UPDATE history_entries SET title = ? WHERE url = ?", (title, url)
            )
            self._conn.commit()

    def recent(self, limit: int = 20) -> list[HistoryEntry]:
        with self._lock:
            rows = self._conn.execute(
                """SELECT entry_id, url, title, last_visited_at, visit_count
                   FROM history_entries ORDER BY last_visited_at DESC LIMIT ?""",
                (limit,),
            ).fetchall()
        return [HistoryEntry(*row) for row in rows]

    def search(self, query: str, limit: int = 20) -> list[HistoryEntry]:
        """Полнотекстовый поиск по title+url через FTS5. query может быть
        обычным текстом — FTS5 сам токенизирует по словам. Для точного
        поиска подстроки без токенизации (например URL-фрагмента с
        спецсимволами) FTS5 MATCH менее подходит, поэтому дополнительно
        подмешиваем LIKE-фоллбэк на пересечении, если FTS ничего не нашёл."""
        if not query.strip():
            return self.recent(limit)

        fts_query = _sanitize_fts_query(query)
        with self._lock:
            rows = self._conn.execute(
                """SELECT e.entry_id, e.url, e.title, e.last_visited_at, e.visit_count
                   FROM history_fts f
                   JOIN history_entries e ON e.entry_id = f.rowid
                   WHERE history_fts MATCH ?
                   ORDER BY e.last_visited_at DESC LIMIT ?""",
                (fts_query, limit),
            ).fetchall()

        if rows:
            return [HistoryEntry(*row) for row in rows]

        # Фоллбэк: FTS5 токенизирует по словам и может не найти совпадение
        # для запроса вроде "ap.py" или части домена без словных границ —
        # в этом случае используем LIKE по подстроке как более снисходительный поиск.
        with self._lock:
            like_pattern = f"%{query}%"
            rows = self._conn.execute(
                """SELECT entry_id, url, title, last_visited_at, visit_count
                   FROM history_entries
                   WHERE url LIKE ? OR title LIKE ?
                   ORDER BY last_visited_at DESC LIMIT ?""",
                (like_pattern, like_pattern, limit),
            ).fetchall()
        return [HistoryEntry(*row) for row in rows]

    def entries_in_range(self, since: float, until: float | None = None, limit: int = 500) -> list[HistoryEntry]:
        """Читает записи в диапазоне времени — симметрично clear_range
        (тот удаляет по диапазону, этот читает). Нужен для UI-группировки
        по датам (см. gui/history_panel.py: вкладки Сегодня/Вчера/На
        прошлой неделе/Ранее) — recent()/search() дают только "последние
        N записей" без учёта конкретной даты, что не подходит для вкладки
        конкретного дня (напр. "Вчера" — это не последние N записей, а
        именно записи ВЧЕРАШНЕГО дня, каким бы ни было их количество и
        сколько новых записей появилось СЕГОДНЯ)."""
        until = until if until is not None else time.time()
        with self._lock:
            rows = self._conn.execute(
                """SELECT entry_id, url, title, last_visited_at, visit_count
                   FROM history_entries
                   WHERE last_visited_at BETWEEN ? AND ?
                   ORDER BY last_visited_at DESC LIMIT ?""",
                (since, until, limit),
            ).fetchall()
        return [HistoryEntry(*row) for row in rows]

    def delete_entry(self, url: str) -> None:
        with self._lock:
            self._conn.execute("DELETE FROM history_entries WHERE url = ?", (url,))
            self._conn.commit()

    def clear_range(self, since: float, until: float | None = None) -> int:
        """Удаляет записи в диапазоне времени (для UI 'очистить историю за
        последний час/день/всё время'). Возвращает число удалённых записей."""
        until = until if until is not None else time.time()
        with self._lock:
            cur = self._conn.execute(
                "DELETE FROM history_entries WHERE last_visited_at BETWEEN ? AND ?",
                (since, until),
            )
            self._conn.commit()
            return cur.rowcount

    def clear_all(self) -> None:
        with self._lock:
            self._conn.execute("DELETE FROM history_entries")
            self._conn.commit()


def _sanitize_fts_query(query: str) -> str:
    """FTS5 MATCH-синтаксис интерпретирует некоторые символы специально
    (двойные кавычки, звёздочки, минус, скобки). Пользовательский ввод
    адресной строки может содержать что угодно (URL с ':' '/' '?' '&') —
    оборачиваем каждое слово в кавычки и экранируем внутренние кавычки,
    чтобы трактовать запрос как набор литеральных термов, а не FTS5-выражение."""
    words = query.split()
    escaped = [w.replace('"', '""') for w in words]
    return " ".join(f'"{w}"' for w in escaped) if escaped else '""'
