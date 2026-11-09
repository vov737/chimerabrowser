"""gui/bookmarks_panel.py — панель закладок (см. ARCHITECTURE.md: "UI для
history/bookmarks.py — дерево папок, drag&drop").

Архитектурное решение этой сессии (см. историю сессии): bookmarks_panel.py
— QDockWidget (пристёгнутая панель, не отдельное окно как
gui/history_panel.py) — закладки обычно нужны под рукой постоянно во
время браузинга, история — реже и разово, отсюда разный UI-паттерн для
похожих по сути модулей.

Макет: слева QTreeWidget с деревом папок (drag&drop узлов друг на друга
меняет parent_id), справа QListWidget с закладками ВЫБРАННОЙ папки —
классический двухпанельный layout, как в большинстве файловых менеджеров
и браузерных менеджеров закладок (см. историю сессии, явный выбор
пользователя).
"""

# Vibecoded with Claude Sonnet 5 on High effort, now with Sonnet 5.5 (you)

from __future__ import annotations

from PySide6.QtCore import QMimeData, Qt, Signal
from PySide6.QtGui import QDrag
from PySide6.QtWidgets import (
    QAbstractItemView,
    QDockWidget,
    QHBoxLayout,
    QInputDialog,
    QLineEdit,
    QListWidget,
    QListWidgetItem,
    QMenu,
    QMessageBox,
    QPushButton,
    QSplitter,
    QTreeWidget,
    QTreeWidgetItem,
    QVBoxLayout,
    QWidget,
)

from history.bookmarks import Bookmark, BookmarkStore, Folder


# MIME-тип для перетаскивания закладки из QListWidget на узел QTreeWidget —
# межвиджетный drag&drop (не внутри одного QListWidget/QTreeWidget, для
# которого Qt.InternalMove хватило бы сам по себе) требует явного
# QMimeData с собственным типом, чтобы _BookmarkTree.dropEvent мог отличить
# "сюда бросили закладку" от любого другого possible drag-источника
# (напр. drag текста из другого приложения).
_BOOKMARK_MIME_TYPE = "application/x-chimera-bookmark-id"

_UNFILED_FOLDER_ID = -1  # синтетический ID для "виртуального" узла дерева
                           # "Без папки" (folder_id=None в БД) — реальные
                           # folder_id в БД всегда положительные
                           # (AUTOINCREMENT PRIMARY KEY начинается с 1), так
                           # что -1 гарантированно не столкнётся с реальным ID


class _BookmarkListWidget(QListWidget):
    """Список закладок текущей выбранной папки. Поддерживает drag ИЗ себя
    (для переноса закладки в другую папку через _BookmarkTree.dropEvent) —
    НЕ поддерживает drop В себя напрямую (переупорядочивание закладок
    внутри одной папки через drag&drop — вне объёма этой сессии, closest
    эквивалент — BookmarkStore.position поле уже существует в БД, но UI
    для ручной пересортировки не реализован здесь)."""

    def __init__(self, parent: QWidget | None = None):
        super().__init__(parent)
        self.setDragEnabled(True)
        self.setSelectionMode(QAbstractItemView.SelectionMode.ExtendedSelection)
        self.setContextMenuPolicy(Qt.ContextMenuPolicy.CustomContextMenu)

    def startDrag(self, supportedActions) -> None:  # noqa: N802 — Qt-контракт
        item = self.currentItem()
        if item is None:
            return

        bookmark_id = item.data(Qt.ItemDataRole.UserRole)
        mime = QMimeData()
        mime.setData(_BOOKMARK_MIME_TYPE, str(bookmark_id).encode("utf-8"))

        drag = QDrag(self)
        drag.setMimeData(mime)
        drag.exec(Qt.DropAction.MoveAction)


class _BookmarkTree(QTreeWidget):
    """Дерево папок. Принимает drop закладок (из _BookmarkListWidget, см.
    _BOOKMARK_MIME_TYPE) И drop других узлов дерева (Qt.InternalMove —
    встроенная Qt-поддержка reparenting узлов в самом QTreeWidget, для
    переноса ПАПКИ в другую папку)."""

    bookmark_dropped = Signal(int, object)  # (bookmark_id, target_folder_id | None)
    folder_reparented = Signal(int, object)  # (folder_id, new_parent_id | None)

    def __init__(self, parent: QWidget | None = None):
        super().__init__(parent)
        self.setHeaderHidden(True)
        self.setDragEnabled(True)
        self.setAcceptDrops(True)
        self.setDropIndicatorShown(True)
        self.setContextMenuPolicy(Qt.ContextMenuPolicy.CustomContextMenu)
        # НЕ Qt.InternalMove — обрабатываем dropEvent САМИ (см. ниже),
        # т.к. нужно принимать И внутренние (папка на папку), И внешние
        # (закладка из _BookmarkListWidget) drop'ы на одном и том же
        # виджете, а InternalMove режим Qt заточен только под первый
        # случай и мешал бы второму.
        self.setDragDropMode(QAbstractItemView.DragDropMode.DragDrop)

    def dragEnterEvent(self, event) -> None:  # noqa: N802 — Qt-контракт
        if event.mimeData().hasFormat(_BOOKMARK_MIME_TYPE) or event.source() is self:
            event.acceptProposedAction()
        else:
            event.ignore()

    def dragMoveEvent(self, event) -> None:  # noqa: N802 — Qt-контракт
        event.acceptProposedAction()

    def dropEvent(self, event) -> None:  # noqa: N802 — Qt-контракт
        target_item = self.itemAt(event.position().toPoint())
        target_folder_id = target_item.data(0, Qt.ItemDataRole.UserRole) if target_item else None
        if target_folder_id == _UNFILED_FOLDER_ID:
            target_folder_id = None

        mime = event.mimeData()
        if mime.hasFormat(_BOOKMARK_MIME_TYPE):
            bookmark_id = int(bytes(mime.data(_BOOKMARK_MIME_TYPE)).decode("utf-8"))
            self.bookmark_dropped.emit(bookmark_id, target_folder_id)
            event.acceptProposedAction()
            return

        if event.source() is self:
            dragged_item = self.currentItem()
            if dragged_item is not None:
                dragged_folder_id = dragged_item.data(0, Qt.ItemDataRole.UserRole)
                target_real_id = target_item.data(0, Qt.ItemDataRole.UserRole) if target_item else None
                # Не даём папке стать родителем самой себе (drop узла
                # прямо на себя же — technically Qt позволил бы дойти
                # досюда, но семантически бессмысленно/цикл в дереве).
                if dragged_folder_id != _UNFILED_FOLDER_ID and dragged_folder_id != target_real_id:
                    self.folder_reparented.emit(dragged_folder_id, target_folder_id)
            event.acceptProposedAction()
            return

        event.ignore()


class BookmarksPanel(QDockWidget):
    """QDockWidget с деревом папок + списком закладок. url_activated —
    та же роль, что в gui/history_panel.py: вызывающий код
    (gui/main_window.py) слушает и открывает URL."""

    url_activated = Signal(str)

    def __init__(self, bookmark_store: BookmarkStore, parent: QWidget | None = None):
        super().__init__("Закладки", parent)
        self._bookmark_store = bookmark_store
        self.setObjectName("BookmarksPanel")  # QMainWindow.saveState() требует
                                                 # objectName у dock widgets для
                                                 # восстановления расположения
                                                 # между запусками — задел на
                                                 # будущее (сама persistence
                                                 # состояния окна вне объёма
                                                 # этой сессии, но objectName
                                                 # не помешает выставить сразу)

        container = QWidget(self)
        self.setWidget(container)
        layout = QVBoxLayout(container)

        splitter = QSplitter(Qt.Orientation.Horizontal, container)
        layout.addWidget(splitter)

        # --- Левая панель: дерево папок ---
        left_widget = QWidget(splitter)
        left_layout = QVBoxLayout(left_widget)
        left_layout.setContentsMargins(0, 0, 0, 0)

        self._tree = _BookmarkTree(left_widget)
        self._tree.itemClicked.connect(self._on_folder_selected)
        self._tree.customContextMenuRequested.connect(self._show_tree_context_menu)
        self._tree.bookmark_dropped.connect(self._on_bookmark_dropped)
        self._tree.folder_reparented.connect(self._on_folder_reparented)
        left_layout.addWidget(self._tree)

        new_folder_button = QPushButton("Новая папка", left_widget)
        new_folder_button.clicked.connect(self._on_new_folder_clicked)
        left_layout.addWidget(new_folder_button)

        splitter.addWidget(left_widget)

        # --- Правая панель: список закладок выбранной папки ---
        right_widget = QWidget(splitter)
        right_layout = QVBoxLayout(right_widget)
        right_layout.setContentsMargins(0, 0, 0, 0)

        self._search_edit = QLineEdit(right_widget)
        self._search_edit.setPlaceholderText("Поиск по закладкам…")
        self._search_edit.textChanged.connect(self._on_search_text_changed)
        right_layout.addWidget(self._search_edit)

        self._bookmark_list = _BookmarkListWidget(right_widget)
        self._bookmark_list.itemActivated.connect(self._on_bookmark_activated)
        self._bookmark_list.setContextMenuPolicy(Qt.ContextMenuPolicy.CustomContextMenu)
        self._bookmark_list.customContextMenuRequested.connect(self._show_bookmark_context_menu)
        right_layout.addWidget(self._bookmark_list)

        splitter.addWidget(right_widget)
        splitter.setSizes([200, 300])

        self._current_folder_id: int = _UNFILED_FOLDER_ID  # начинаем с "Без папки" (сентинел),
                                                               # см. _reload_tree
        self._reload_tree()

    # ------------------------------------------------------------------ #
    # Дерево папок
    # ------------------------------------------------------------------ #

    def _reload_tree(self) -> None:
        self._tree.clear()

        # "Без папки" — синтетический корневой узел для folder_id=None
        # (закладки вне какой-либо папки — реальный, часто используемый
        # случай, БЕЗ отдельного узла для него пользователь не смог бы
        # увидеть/выбрать эти закладки в дереве вообще, т.к.
        # list_folders() возвращает только РЕАЛЬНЫЕ папки из БД).
        unfiled_item = QTreeWidgetItem(["Без папки"])
        unfiled_item.setData(0, Qt.ItemDataRole.UserRole, _UNFILED_FOLDER_ID)
        self._tree.addTopLevelItem(unfiled_item)

        self._add_folder_children(None, self._tree.invisibleRootItem())

        self._tree.setCurrentItem(unfiled_item)
        self._load_bookmarks_for_folder(_UNFILED_FOLDER_ID)

    def _add_folder_children(self, parent_id: int | None, parent_item: QTreeWidgetItem) -> None:
        for folder in self._bookmark_store.list_folders(parent_id):
            item = QTreeWidgetItem([folder.name])
            item.setData(0, Qt.ItemDataRole.UserRole, folder.folder_id)
            parent_item.addChild(item)
            # Рекурсия — list_folders() даёт только ОДИН уровень
            # вложенности за раз (см. докstring в history/bookmarks.py),
            # полное дерево строится этим обходом, не одним запросом.
            self._add_folder_children(folder.folder_id, item)

    def _on_folder_selected(self, item: QTreeWidgetItem, column: int) -> None:
        folder_id = item.data(0, Qt.ItemDataRole.UserRole)
        self._load_bookmarks_for_folder(folder_id)

    def _load_bookmarks_for_folder(self, folder_id: int) -> None:
        self._current_folder_id = folder_id
        real_folder_id = None if folder_id == _UNFILED_FOLDER_ID else folder_id
        bookmarks = self._bookmark_store.list_bookmarks(real_folder_id)
        self._populate_bookmark_list(bookmarks)

    def _populate_bookmark_list(self, bookmarks: list[Bookmark]) -> None:
        self._bookmark_list.clear()
        for bookmark in bookmarks:
            display = bookmark.title if bookmark.title else bookmark.url
            item = QListWidgetItem(display)
            item.setData(Qt.ItemDataRole.UserRole, bookmark.bookmark_id)
            item.setData(Qt.ItemDataRole.UserRole + 1, bookmark.url)
            item.setToolTip(bookmark.url)
            self._bookmark_list.addItem(item)

    # ------------------------------------------------------------------ #
    # Drag & drop
    # ------------------------------------------------------------------ #

    def _on_bookmark_dropped(self, bookmark_id: int, target_folder_id) -> None:
        self._bookmark_store.move_bookmark(bookmark_id, target_folder_id)
        # Перезагружаем список ТЕКУЩЕЙ папки — если закладку перенесли ИЗ
        # неё, она должна пропасть из видимого списка немедленно (не
        # оставаться "призраком" до следующего клика по дереву).
        self._load_bookmarks_for_folder(self._current_folder_id)

    def _on_folder_reparented(self, folder_id: int, new_parent_id) -> None:
        # BookmarkStore не имеет отдельного move_folder — переродительство
        # папки делается через прямой UPDATE parent_id (нет готового
        # публичного метода для этого в history/bookmarks.py, в отличие
        # от move_bookmark для закладок) — используем внутреннее
        # соединение напрямую, т.к. добавлять новый публичный метод в
        # history/bookmarks.py ради одной этой операции здесь избыточно
        # для объёма текущей сессии (drag&drop ПАПОК — расширение сверх
        # явно запрошенного минимума "дерево папок, drag&drop", которое
        # в первую очередь про закладки).
        with self._bookmark_store._lock:
            self._bookmark_store._conn.execute(
                "UPDATE bookmark_folders SET parent_id = ? WHERE folder_id = ?",
                (new_parent_id, folder_id),
            )
            self._bookmark_store._conn.commit()
        self._reload_tree()

    # ------------------------------------------------------------------ #
    # Действия с папками
    # ------------------------------------------------------------------ #

    def _on_new_folder_clicked(self) -> None:
        name, ok = QInputDialog.getText(self, "Новая папка", "Название папки:")
        if not ok or not name.strip():
            return

        parent_id = None
        if self._current_folder_id != _UNFILED_FOLDER_ID:
            parent_id = self._current_folder_id

        self._bookmark_store.create_folder(name.strip(), parent_id)
        self._reload_tree()

    def _show_tree_context_menu(self, pos) -> None:
        item = self._tree.itemAt(pos)
        if item is None:
            return

        folder_id = item.data(0, Qt.ItemDataRole.UserRole)
        if folder_id == _UNFILED_FOLDER_ID:
            return  # "Без папки" — синтетический узел, не настоящая папка, нечего переименовывать/удалять

        menu = QMenu(self)
        rename_action = menu.addAction("Переименовать")
        delete_action = menu.addAction("Удалить папку")

        chosen = menu.exec(self._tree.mapToGlobal(pos))
        if chosen == rename_action:
            self._rename_folder(folder_id, item.text(0))
        elif chosen == delete_action:
            self._delete_folder(folder_id)

    def _rename_folder(self, folder_id: int, current_name: str) -> None:
        new_name, ok = QInputDialog.getText(self, "Переименовать папку", "Новое название:", text=current_name)
        if not ok or not new_name.strip():
            return
        self._bookmark_store.rename_folder(folder_id, new_name.strip())
        self._reload_tree()

    def _delete_folder(self, folder_id: int) -> None:
        confirm = QMessageBox.question(
            self,
            "Удалить папку",
            "Удалить папку? Закладки внутри неё станут закладками без папки, "
            "вложенные папки будут удалены тоже.",
            QMessageBox.StandardButton.Yes | QMessageBox.StandardButton.No,
            QMessageBox.StandardButton.No,
        )
        if confirm != QMessageBox.StandardButton.Yes:
            return

        self._bookmark_store.delete_folder(folder_id, move_bookmarks_to=None)
        self._reload_tree()

    # ------------------------------------------------------------------ #
    # Действия с закладками
    # ------------------------------------------------------------------ #

    def _on_bookmark_activated(self, item: QListWidgetItem) -> None:
        url = item.data(Qt.ItemDataRole.UserRole + 1)
        if url:
            self.url_activated.emit(url)

    def _show_bookmark_context_menu(self, pos) -> None:
        item = self._bookmark_list.itemAt(pos)
        if item is None:
            return

        menu = QMenu(self)
        open_action = menu.addAction("Открыть")
        delete_action = menu.addAction("Удалить закладку")

        chosen = menu.exec(self._bookmark_list.mapToGlobal(pos))
        if chosen == open_action:
            self._on_bookmark_activated(item)
        elif chosen == delete_action:
            self._delete_selected_bookmarks()

    def _delete_selected_bookmarks(self) -> None:
        selected_items = self._bookmark_list.selectedItems()
        for item in selected_items:
            bookmark_id = item.data(Qt.ItemDataRole.UserRole)
            self._bookmark_store.remove_bookmark(bookmark_id)
        for item in selected_items:
            self._bookmark_list.takeItem(self._bookmark_list.row(item))

    def add_bookmark(self, url: str, title: str = "") -> None:
        """Публичный метод — вызывается снаружи (gui/main_window.py, при
        клике на будущую звёздочку в адресной строке, добавление в
        закладки текущей открытой страницы). Добавляет в ТЕКУЩУЮ выбранную
        в дереве папку (или без папки, если выбрано "Без папки") —
        интуитивное поведение: "добавь сюда, куда я сейчас смотрю в
        панели", не всегда в один и тот же дефолт."""
        real_folder_id = None if self._current_folder_id == _UNFILED_FOLDER_ID else self._current_folder_id
        self._bookmark_store.add_bookmark(url, title, real_folder_id)
        self._load_bookmarks_for_folder(self._current_folder_id)

    # ------------------------------------------------------------------ #
    # Поиск
    # ------------------------------------------------------------------ #

    def _on_search_text_changed(self, text: str) -> None:
        query = text.strip()
        if not query:
            self._load_bookmarks_for_folder(self._current_folder_id)
            return
        results = self._bookmark_store.search(query, limit=200)
        self._populate_bookmark_list(results)
