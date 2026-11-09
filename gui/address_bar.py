"""gui/address_bar.py — адресная строка с автокомплитом из history/ и
закладок (см. ARCHITECTURE.md: "address_bar.py — адресная строка: ввод
URL, автокомплит из history/"; решено в этой сессии дополнительно
подмешивать BookmarkStore — стандартное поведение omnibox в большинстве
реальных браузеров, не только буквально history/).

Заменяет голый QLineEdit, который жил в gui/main_window.py как временная
заглушка (см. историю сессии создания main_window.py) — публичный
интерфейс (`text()`, `setText()`, сигнал по Enter) намеренно совместим,
чтобы MainWindow могла заменить QLineEdit на AddressBar без переписывания
остальной логики загрузки страниц.
"""

# Vibecoded with Claude Sonnet 5 on High effort, now with Sonnet 5.5 (you)

from __future__ import annotations

from PySide6.QtCore import QPoint, Qt, QTimer, Signal
from PySide6.QtGui import QColor, QPalette
from PySide6.QtWidgets import (
    QLineEdit,
    QListWidget,
    QListWidgetItem,
    QSizePolicy,
    QVBoxLayout,
    QWidget,
)

from history.db import HistoryStore
from history.bookmarks import BookmarkStore


# Debounce перед запросом к SQLite — печатающий пользователь генерирует
# keystroke на каждую букву; без задержки каждая буква дала бы отдельный
# FTS5 MATCH запрос (см. HistoryStore.search докstring — FTS5 + LIKE
# fallback, оба реальные SQL-запросы, не бесплатные при печати вслепую
# быстрой печати). 150мс — компромисс между отзывчивостью (не должно
# ощущаться как лаг) и реальным снижением числа запросов (большинство
# людей печатают быстрее, чем раз в 150мс между нажатиями на соседние
# буквы одного слова).
SEARCH_DEBOUNCE_MS = 150

MAX_SUGGESTIONS_PER_SOURCE = 6  # history + bookmarks отдельно — при
                                  # совмещении может быть до 2x этого числа
                                  # видно одновременно, что уже разумный
                                  # верхний предел для выпадающего списка
                                  # (не десятки строк, требующие скролла)


class _SuggestionItem(QListWidgetItem):
    """Один элемент выпадающего списка — хранит URL, который реально
    нужно открыть при выборе (текст элемента для отображения может
    отличаться от чистого URL — включает title и источник-маркер)."""

    def __init__(self, url: str, title: str, source: str):
        # source: "history" | "bookmark" — визуальный маркер, см.
        # _format_display_text ниже. Не enum ради простоты (используется
        # только здесь, внутри одного файла, для двух строковых констант).
        display = _format_display_text(url, title, source)
        super().__init__(display)
        self.url = url
        self.source = source

        if source == "bookmark":
            # Лёгкое визуальное отличие закладок от истории — звёздочка
            # в тексте уже это делает (см. _format_display_text), но
            # дополнительно чуть тонируем текст, чтобы разница считывалась
            # даже при беглом взгляде на список, не только при чтении
            # текста целиком.
            self.setForeground(QColor(80, 120, 200))


def _format_display_text(url: str, title: str, source: str) -> str:
    marker = "★ " if source == "bookmark" else ""
    if title:
        return f"{marker}{title} — {url}"
    return f"{marker}{url}"


class AddressBar(QWidget):
    """Публичный интерфейс, совместимый с тем, как gui/main_window.py
    использовало голый QLineEdit (см. модульный докstring):
    - .text() / .setText(url) — как у QLineEdit
    - .returnPressed сигнал — эмитится при Enter (как у QLineEdit) ИЛИ
      при выборе элемента из выпадающего списка (Enter/клик/Tab) — оба
      пути ведут к одному и тому же сигналу, вызывающему коду
      (MainWindow._on_address_bar_enter) не нужно знать, как именно
      пользователь выбрал URL.
    """

    returnPressed = Signal()

    def __init__(self, history_store: HistoryStore, bookmark_store: BookmarkStore,
                 parent: QWidget | None = None):
        super().__init__(parent)
        self._history_store = history_store
        self._bookmark_store = bookmark_store

        self.setSizePolicy(QSizePolicy.Policy.Expanding, QSizePolicy.Policy.Fixed)

        layout = QVBoxLayout(self)
        layout.setContentsMargins(0, 0, 0, 0)
        layout.setSpacing(0)

        self._line_edit = QLineEdit(self)
        self._line_edit.setPlaceholderText("Введите адрес…")
        layout.addWidget(self._line_edit)

        # Popup — отдельное top-level окно БЕЗ рамки (Qt.Popup flag),
        # позиционируется вручную под QLineEdit при показе (см.
        # _show_popup) — не встроенный дочерний виджет в layout, т.к.
        # выпадающий список должен рисоваться ПОВЕРХ остального UI
        # (тулбара, вкладок), а не сдвигать их вниз, раздвигая layout.
        self._popup = QListWidget()
        self._popup.setWindowFlags(Qt.WindowType.Popup)
        self._popup.setFocusPolicy(Qt.FocusPolicy.NoFocus)
        self._popup.itemClicked.connect(self._on_suggestion_chosen)

        self._debounce_timer = QTimer(self)
        self._debounce_timer.setSingleShot(True)
        self._debounce_timer.timeout.connect(self._update_suggestions)

        self._line_edit.textEdited.connect(self._on_text_edited)
        self._line_edit.returnPressed.connect(self._on_line_edit_return)

        # Клавиатурная навигация (Up/Down/Escape) — QLineEdit сам эти
        # события не обрабатывает нужным нам образом (Up/Down по
        # умолчанию ничего не делают в QLineEdit, Escape ничего не
        # закрывает) — перехватываем через eventFilter, не подкласс
        # QLineEdit, чтобы не приходилось переопределять keyPressEvent
        # на самом QLineEdit (композиция вместо наследования — раз уж
        # AddressBar и так оборачивает QLineEdit, а не расширяет его).
        self._line_edit.installEventFilter(self)

    # ------------------------------------------------------------------ #
    # Публичный интерфейс, совместимый с QLineEdit (см. докstring класса)
    # ------------------------------------------------------------------ #

    def text(self) -> str:
        return self._line_edit.text()

    def setText(self, text: str) -> None:
        self._line_edit.setText(text)

    def setPlaceholderText(self, text: str) -> None:
        self._line_edit.setPlaceholderText(text)

    # ------------------------------------------------------------------ #
    # Автокомплит
    # ------------------------------------------------------------------ #

    def _on_text_edited(self, text: str) -> None:
        """textEdited (не textChanged) — эмитится ТОЛЬКО на реальный ввод
        пользователя, не на программный setText() (см. .setText() выше,
        которое MainWindow вызывает при переключении вкладок — это НЕ
        должно триггерить автокомплит, показ popup при простом
        переключении вкладки был бы неожиданным и раздражающим)."""
        self._debounce_timer.start(SEARCH_DEBOUNCE_MS)

    def _update_suggestions(self) -> None:
        query = self._line_edit.text().strip()
        if not query:
            self._hide_popup()
            return

        history_results = self._history_store.search(query, limit=MAX_SUGGESTIONS_PER_SOURCE)
        bookmark_results = self._bookmark_store.search(query, limit=MAX_SUGGESTIONS_PER_SOURCE)

        # Дедупликация по URL — один и тот же URL может быть и в истории
        # (посещался), и в закладках (сохранён явно) одновременно; в
        # этом случае показываем ОДИН раз как закладку (более осознанное
        # пользовательское действие, чем просто визит) — не два похожих
        # на вид элемента с одним и тем же URL подряд в списке.
        bookmarked_urls = {b.url for b in bookmark_results}

        self._popup.clear()
        for bookmark in bookmark_results:
            self._popup.addItem(_SuggestionItem(bookmark.url, bookmark.title, "bookmark"))
        for entry in history_results:
            if entry.url in bookmarked_urls:
                continue
            self._popup.addItem(_SuggestionItem(entry.url, entry.title, "history"))

        if self._popup.count() > 0:
            self._show_popup()
        else:
            self._hide_popup()

    def _show_popup(self) -> None:
        # Позиционируем popup ПОД QLineEdit, той же ширины — mapToGlobal
        # нужен, т.к. Qt.Popup окна позиционируются в глобальных
        # экранных координатах, не в координатах родителя.
        pos = self._line_edit.mapToGlobal(QPoint(0, self._line_edit.height()))
        self._popup.move(pos)
        self._popup.resize(self._line_edit.width(), self._popup.sizeHintForRow(0) * min(self._popup.count(), 10) + 4)
        self._popup.show()

    def _hide_popup(self) -> None:
        self._popup.hide()

    def _on_suggestion_chosen(self, item: QListWidgetItem) -> None:
        if isinstance(item, _SuggestionItem):
            self._line_edit.setText(item.url)
        self._hide_popup()
        self.returnPressed.emit()

    def _on_line_edit_return(self) -> None:
        """Enter в QLineEdit — если popup открыт и в нём есть
        подсвеченный (currentItem) элемент, выбираем ЕГО (тот же UX, что
        в браузерных omnibox: стрелками подсветил вариант, Enter его
        подтверждает) — иначе просто используем то, что пользователь
        напечатал буквально, без изменений."""
        current = self._popup.currentItem()
        if self._popup.isVisible() and current is not None:
            self._on_suggestion_chosen(current)
            return

        self._hide_popup()
        self.returnPressed.emit()

    def eventFilter(self, watched, event):  # noqa: N802 — Qt-контракт
        if watched is self._line_edit and event.type() == event.Type.KeyPress:
            key = event.key()

            if key == Qt.Key.Key_Escape:
                if self._popup.isVisible():
                    self._hide_popup()
                    return True  # поглощаем — не даём Escape очистить/закрыть что-то ещё
                return False

            if key == Qt.Key.Key_Down and self._popup.isVisible():
                self._move_selection(1)
                return True

            if key == Qt.Key.Key_Up and self._popup.isVisible():
                self._move_selection(-1)
                return True

        return super().eventFilter(watched, event)

    def _move_selection(self, delta: int) -> None:
        count = self._popup.count()
        if count == 0:
            return
        current_row = self._popup.currentRow()
        new_row = (current_row + delta) % count  # зацикливание — Down на последнем элементе
                                                     # переходит на первый, Up на первом — на
                                                     # последний (то же поведение, что у большинства
                                                     # реальных omnibox-реализаций)
        self._popup.setCurrentRow(new_row)
