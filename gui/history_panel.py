"""gui/history_panel.py — отдельное окно просмотра/поиска истории (см.
ARCHITECTURE.md: "UI для history/db.py — просмотр/поиск истории").

Архитектурное решение этой сессии (см. историю сессии): history_panel.py
— ОТДЕЛЬНОЕ окно (QMainWindow, не QDockWidget) с вкладками по датам
(Сегодня/Вчера/На прошлой неделе/Ранее — стандартная группировка в
большинстве реальных браузеров), в отличие от bookmarks_panel.py
(QDockWidget, пристёгнутая панель — другое решение по той же сессии,
т.к. закладки обычно нужны под рукой постоянно, история — реже и
разово).
"""

# Vibecoded with Claude Sonnet 5 on High effort, now with Sonnet 5.5 (you)

from __future__ import annotations

import time
from datetime import datetime, timedelta

from PySide6.QtCore import Qt, QTimer, Signal
from PySide6.QtWidgets import (
    QAbstractItemView,
    QHBoxLayout,
    QLabel,
    QLineEdit,
    QListWidget,
    QListWidgetItem,
    QMainWindow,
    QMenu,
    QMessageBox,
    QPushButton,
    QTabWidget,
    QVBoxLayout,
    QWidget,
)

from history.db import HistoryEntry, HistoryStore


SEARCH_DEBOUNCE_MS = 150  # тот же компромисс, что и в gui/address_bar.py —
                            # не долбим FTS5 запросом на каждую нажатую клавишу


class _HistoryListWidget(QListWidget):
    """Список визитов одной вкладки (Сегодня/Вчера/...). Двойной клик
    или Enter на элементе — открыть URL (см. url_activated сигнал).
    Контекстное меню — удалить конкретную запись без закрытия всей
    вкладки/окна (частый UX для истории — "удали вот ЭТУ строку", не
    только "очисти всё")."""

    url_activated = Signal(str)  # url

    def __init__(self, history_store: HistoryStore, parent: QWidget | None = None):
        super().__init__(parent)
        self._history_store = history_store
        self.setSelectionMode(QAbstractItemView.SelectionMode.ExtendedSelection)
        self.setContextMenuPolicy(Qt.ContextMenuPolicy.CustomContextMenu)
        self.customContextMenuRequested.connect(self._show_context_menu)
        self.itemActivated.connect(self._on_item_activated)

    def set_entries(self, entries: list[HistoryEntry]) -> None:
        self.clear()
        for entry in entries:
            display = _format_entry(entry)
            item = QListWidgetItem(display)
            item.setData(Qt.ItemDataRole.UserRole, entry.url)
            self.addItem(item)

    def _on_item_activated(self, item: QListWidgetItem) -> None:
        url = item.data(Qt.ItemDataRole.UserRole)
        if url:
            self.url_activated.emit(url)

    def _show_context_menu(self, pos) -> None:
        item = self.itemAt(pos)
        if item is None:
            return

        menu = QMenu(self)
        open_action = menu.addAction("Открыть")
        delete_action = menu.addAction("Удалить из истории")

        chosen = menu.exec(self.mapToGlobal(pos))
        if chosen == open_action:
            self._on_item_activated(item)
        elif chosen == delete_action:
            self._delete_selected()

    def _delete_selected(self) -> None:
        # ExtendedSelection позволяет выделить и удалить сразу несколько
        # записей (Shift/Ctrl+клик, как в большинстве файловых менеджеров) —
        # не ограничиваемся одной строкой под курсором в контекстном меню.
        selected_items = self.selectedItems()
        for item in selected_items:
            url = item.data(Qt.ItemDataRole.UserRole)
            if url:
                self._history_store.delete_entry(url)
        for item in selected_items:
            self.takeItem(self.row(item))


def _format_entry(entry: HistoryEntry) -> str:
    visit_time = datetime.fromtimestamp(entry.last_visited_at).strftime("%H:%M")
    title = entry.title if entry.title else entry.url
    count_suffix = f" ({entry.visit_count}×)" if entry.visit_count > 1 else ""
    return f"{visit_time}  {title}{count_suffix}\n{entry.url}"


def _day_bounds(days_ago: int) -> tuple[float, float]:
    """Возвращает (since, until) unix timestamps для КАЛЕНДАРНОГО дня
    days_ago дней назад (0 = сегодня, 1 = вчера) — полночь-полночь по
    локальному времени, не "последние 24 часа" (визит в 23:59 вчера и
    визит в 00:01 сегодня — РАЗНЫЕ календарные дни, даже если между ними
    прошло всего 2 минуты; "последние 24 часа" сместило бы границу
    неестественным для пользователя образом)."""
    now = datetime.now()
    target_date = now - timedelta(days=days_ago)
    start_of_day = target_date.replace(hour=0, minute=0, second=0, microsecond=0)
    end_of_day = start_of_day + timedelta(days=1)
    return start_of_day.timestamp(), end_of_day.timestamp()


class HistoryPanel(QMainWindow):
    """Отдельное окно истории. url_activated — эмитится при выборе визита
    (двойной клик/Enter/контекстное меню "Открыть") — вызывающий код
    (gui/main_window.py) слушает этот сигнал и открывает URL в новой/
    текущей вкладке, та же роль, что MainWindow.load_requested играет
    для адресной строки."""

    url_activated = Signal(str)

    def __init__(self, history_store: HistoryStore, parent: QWidget | None = None):
        super().__init__(parent)
        self._history_store = history_store
        self.setWindowTitle("История — Chimera")
        self.resize(700, 500)

        central = QWidget(self)
        self.setCentralWidget(central)
        layout = QVBoxLayout(central)

        # --- Поисковая строка сверху ---
        search_row = QHBoxLayout()
        self._search_edit = QLineEdit(self)
        self._search_edit.setPlaceholderText("Поиск по истории…")
        self._search_edit.textEdited.connect(self._on_search_text_edited)
        search_row.addWidget(self._search_edit)

        clear_all_button = QPushButton("Очистить всё", self)
        clear_all_button.clicked.connect(self._on_clear_all_clicked)
        search_row.addWidget(clear_all_button)
        layout.addLayout(search_row)

        # --- Вкладки по датам ---
        self._tabs = QTabWidget(self)
        layout.addWidget(self._tabs)

        self._today_list = _HistoryListWidget(history_store, self)
        self._yesterday_list = _HistoryListWidget(history_store, self)
        self._last_week_list = _HistoryListWidget(history_store, self)
        self._earlier_list = _HistoryListWidget(history_store, self)

        for lst in (self._today_list, self._yesterday_list, self._last_week_list, self._earlier_list):
            lst.url_activated.connect(self.url_activated.emit)

        self._tabs.addTab(self._today_list, "Сегодня")
        self._tabs.addTab(self._yesterday_list, "Вчера")
        self._tabs.addTab(self._last_week_list, "На прошлой неделе")
        self._tabs.addTab(self._earlier_list, "Ранее")

        # --- Поисковый список (отдельная "виртуальная" вкладка, видна
        # только пока есть активный поисковый запрос — см. _on_search_text_edited) ---
        self._search_results_list = _HistoryListWidget(history_store, self)
        self._search_results_list.url_activated.connect(self.url_activated.emit)
        self._search_tab_index: int | None = None

        self._debounce_timer = QTimer(self)
        self._debounce_timer.setSingleShot(True)
        self._debounce_timer.timeout.connect(self._run_search)

        self._reload_all_tabs()

    # ------------------------------------------------------------------ #
    # Загрузка данных по датам
    # ------------------------------------------------------------------ #

    def _reload_all_tabs(self) -> None:
        today_since, today_until = _day_bounds(0)
        self._today_list.set_entries(self._history_store.entries_in_range(today_since, today_until))

        yesterday_since, yesterday_until = _day_bounds(1)
        self._yesterday_list.set_entries(
            self._history_store.entries_in_range(yesterday_since, yesterday_until)
        )

        # "На прошлой неделе" — от начала позавчера до 7 дней назад
        # (т.е. дни 2-7 включительно; день 0 = сегодня, день 1 = вчера
        # уже показаны в своих отдельных вкладках, не дублируются здесь).
        week_until, _ = _day_bounds(1)  # конец = начало "вчера" = граница со "вчера"
        week_since, _ = _day_bounds(7)
        self._last_week_list.set_entries(
            self._history_store.entries_in_range(week_since, week_until)
        )

        # "Ранее" — всё, что старше недели. since=0 (unix epoch) —
        # практический "минус бесконечность" для этой БД (история
        # браузера не может быть старше самого unix time).
        earlier_until, _ = _day_bounds(7)
        self._earlier_list.set_entries(
            self._history_store.entries_in_range(0.0, earlier_until, limit=2000)
        )

    # ------------------------------------------------------------------ #
    # Поиск
    # ------------------------------------------------------------------ #

    def _on_search_text_edited(self, text: str) -> None:
        self._debounce_timer.start(SEARCH_DEBOUNCE_MS)

    def _run_search(self) -> None:
        query = self._search_edit.text().strip()

        if not query:
            # Пустой запрос — убираем виртуальную вкладку поиска, если
            # она была добавлена, возвращаемся к обычным вкладкам по датам.
            if self._search_tab_index is not None:
                self._tabs.removeTab(self._search_tab_index)
                self._search_tab_index = None
            return

        results = self._history_store.search(query, limit=200)
        self._search_results_list.set_entries(results)

        if self._search_tab_index is None:
            self._search_tab_index = self._tabs.addTab(self._search_results_list, "Результаты поиска")
        else:
            self._tabs.setTabText(self._search_tab_index, "Результаты поиска")

        self._tabs.setCurrentIndex(self._search_tab_index)

    # ------------------------------------------------------------------ #
    # Очистка
    # ------------------------------------------------------------------ #

    def _on_clear_all_clicked(self) -> None:
        # Подтверждение перед необратимым действием — очистка ВСЕЙ
        # истории не должна быть случайным одним кликом без предупреждения
        # (тот же принцип, что и в большинстве браузеров: "очистить
        # данные о просмотрах" всегда идёт с диалогом подтверждения).
        confirm = QMessageBox.question(
            self,
            "Очистить историю",
            "Удалить ВСЮ историю посещений без возможности восстановления?",
            QMessageBox.StandardButton.Yes | QMessageBox.StandardButton.No,
            QMessageBox.StandardButton.No,
        )
        if confirm != QMessageBox.StandardButton.Yes:
            return

        self._history_store.clear_all()
        self._reload_all_tabs()
        if self._search_tab_index is not None:
            self._tabs.removeTab(self._search_tab_index)
            self._search_tab_index = None
        self._search_edit.clear()

    def showEvent(self, event) -> None:  # noqa: N802 — Qt-контракт
        # Перезагружаем данные при КАЖДОМ показе окна (не только при
        # создании) — история могла измениться (новые визиты) с момента,
        # когда окно было в последний раз открыто/скрыто, а НЕ пересоздано
        # заново (напр. MainWindow может переиспользовать один и тот же
        # HistoryPanel инстанс между открытиями через show(), см.
        # gui/main_window.py интеграцию).
        super().showEvent(event)
        self._reload_all_tabs()
