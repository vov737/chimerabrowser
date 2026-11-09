"""gui/devtools.py — DevTools Chimera на внутренней схеме
chimera://devtools?site=<url> (см. ARCHITECTURE.md, раздел gui/devtools.py).

Открывается как ОБЫЧНАЯ вкладка (DevToolsTab — QWidget с тем же минимальным
интерфейсом, что у TabWidget: .url / shutdown()), но вместо сетевой
загрузки показывает четыре панели по ВКЛАДКЕ-ИСТОЧНИКУ (TabWidget с этим url):

  1. DOM       — дерево js.dom.DOMNode (читает живые узлы через их публичные
                 Python-атрибуты tag/attrs/children, не копию). Дети
                 строятся ЛЕНИВО при раскрытии узла — на больших страницах
                 тысячи QTreeWidgetItem за раз заметно фризили бы UI.
  2. Консоль   — TabWidget.console_log: всё, что страница вывела через
                 console.* (js/webapi.py), и необработанные ошибки скриптов
                 /таймеров. Только чтение — вводить JS-выражения пока нельзя.
  3. Сеть      — TabWidget.network_log (in-memory лог за время жизни
                 вкладки; НЕ персистентный network/pagecache.py).
  4. HTML      — сериализация js.dom ПОСЛЕ скриптов (снимок на момент
                 открытия/обновления, не живой поток мутаций — для него
                 нужен observer-механизм в js/dom.pyx, вне объёма v0.0.1).

Модуль намеренно НЕ импортирует js/layout/paint/gui.tab_widget (только
PySide6): с источником он общается через структурный контракт
(_SourceTab: url / dom_root / network_log), а константы NodeType
продублированы ниже. Благодаря этому его можно тестировать без
собранных Cython-расширений.

Известные ограничения v0.0.1: содержимое <script>/<style> не попадает в
js.dom (так устроен parser/html.py — см. _convert_node), поэтому в
HTML-снимке эти теги пустые, а в сети виден только запрос самого
документа (подресурсы идут мимо лога — публичный хук
TabWidget.log_network_request готов для imageloader'а).
"""

# Vibecoded with Claude Sonnet 5 on High effort, now with Sonnet 5.5 (you)

from __future__ import annotations

import html
import time
from typing import TYPE_CHECKING, Protocol, Sequence
from urllib.parse import quote, unquote

from PySide6.QtCore import Qt
from PySide6.QtGui import QBrush, QColor, QFontDatabase, QPalette, QTextCharFormat, QTextCursor
from PySide6.QtWidgets import (
    QAbstractItemView,
    QHBoxLayout,
    QHeaderView,
    QLabel,
    QPlainTextEdit,
    QPushButton,
    QSplitter,
    QTableWidget,
    QTableWidgetItem,
    QTabWidget,
    QTreeWidget,
    QTreeWidgetItem,
    QVBoxLayout,
    QWidget,
)

if TYPE_CHECKING:
    from gui.tab_widget import ConsoleEntry, NetworkLogEntry


# ---------------------------------------------------------------------- #
# Схема chimera://devtools?site=<url>
# ---------------------------------------------------------------------- #

DEVTOOLS_SCHEME = "chimera"
DEVTOOLS_HOST = "devtools"


def is_devtools_url(url: str) -> bool:
    """True для любого chimera://devtools[...] (даже без ?site=)."""
    head = url.strip().partition("?")[0].lower().rstrip("/")
    return head == f"{DEVTOOLS_SCHEME}://{DEVTOOLS_HOST}"


def build_devtools_url(site: str) -> str:
    return f"{DEVTOOLS_SCHEME}://{DEVTOOLS_HOST}?site={quote(site, safe='')}"


def parse_devtools_url(url: str) -> str | None:
    """Возвращает site из chimera://devtools?site=<url> или None, если URL
    не devtools-схемы / site не указан. Query берётся СЫРОЙ строкой (после
    первого '?'), а не через urlsplit/parse_qs: пользователь может вписать
    site БЕЗ percent-encoding (…?site=https://a.com/p?x=1&y=2#frag), и
    стандартный парсер обрезал бы его по '&' и '#'."""
    if not is_devtools_url(url):
        return None
    _, _, raw_query = url.strip().partition("?")
    if not raw_query.startswith("site="):
        return None
    return unquote(raw_query[len("site="):]) or None


# ---------------------------------------------------------------------- #
# Сериализация js.dom -> HTML (для панели «HTML»)
# ---------------------------------------------------------------------- #

# Зеркало NodeType из js/dom.pxd (cpdef enum сравнивается с int напрямую) —
# см. модульный докstring про отсутствие импорта js.
_ELEMENT_NODE = 1
_TEXT_NODE = 3
_COMMENT_NODE = 8
_DOCUMENT_NODE = 9
_DOCUMENT_FRAGMENT_NODE = 11

VOID_ELEMENTS = frozenset({
    "area", "base", "br", "col", "embed", "hr", "img", "input",
    "link", "meta", "param", "source", "track", "wbr",
})
RAW_TEXT_ELEMENTS = frozenset({"script", "style"})  # текст не экранируется


def _is_blank_text(node) -> bool:
    return node.node_type == _TEXT_NODE and not (node.text_content or "").strip()


def _visible_children(node) -> list:
    """Дети без whitespace-only текстовых узлов (между тегами их полно, а
    в дереве/снимке это чистый шум)."""
    return [child for child in node.children if not _is_blank_text(child)]


def _open_tag(node) -> str:
    parts = [node.tag]
    for name, value in node.attrs.items():
        parts.append(f'{name}="{html.escape("" if value is None else str(value), quote=True)}"')
    return "<" + " ".join(parts) + ">"


def _text_lines(text: str | None, pad: str, raw: bool) -> list[str]:
    lines = []
    for line in (text or "").splitlines():
        stripped = line.strip()
        if stripped:
            lines.append(pad + (stripped if raw else html.escape(stripped, quote=False)))
    return lines


def serialize_dom(root, indent: str = "  ") -> str:
    """Человекочитаемый HTML-снимок поддерева js.dom. Это ВИД, а не
    байт-в-байт исходник: пробелы нормализуются, текст идёт построчно.
    Обход итеративный (явный стек) — глубокие DOM не упираются в лимит
    рекурсии Python."""
    if root is None:
        return ""

    lines: list[str] = []
    stack: list[tuple[object, int, bool]] = [(root, 0, False)]
    while stack:
        node, depth, closing = stack.pop()
        pad = indent * depth

        if closing:
            lines.append(f"{pad}</{node.tag}>")
            continue

        node_type = node.node_type
        if node_type == _TEXT_NODE:
            parent_tag = node.parent.tag if node.parent is not None else ""
            lines.extend(_text_lines(node.text_content, pad, parent_tag in RAW_TEXT_ELEMENTS))
            continue
        if node_type == _COMMENT_NODE:
            lines.append(f"{pad}<!--{node.text_content or ''}-->")
            continue

        children = _visible_children(node)
        if node_type in (_DOCUMENT_NODE, _DOCUMENT_FRAGMENT_NODE):
            for child in reversed(children):  # у документа нет собственного тега
                stack.append((child, depth, False))
            continue

        tag = node.tag
        open_tag = _open_tag(node)
        if not children:
            lines.append(f"{pad}{open_tag}" if tag in VOID_ELEMENTS else f"{pad}{open_tag}</{tag}>")
            continue

        only = children[0]
        if len(children) == 1 and only.node_type == _TEXT_NODE:
            text = (only.text_content or "").strip()
            if "\n" not in text:
                shown = text if tag in RAW_TEXT_ELEMENTS else html.escape(text, quote=False)
                lines.append(f"{pad}{open_tag}{shown}</{tag}>")
                continue

        lines.append(f"{pad}{open_tag}")
        stack.append((node, depth, True))
        for child in reversed(children):
            stack.append((child, depth + 1, False))

    return "\n".join(lines)


# ---------------------------------------------------------------------- #
# Контракт вкладки-источника (реализует gui.tab_widget.TabWidget)
# ---------------------------------------------------------------------- #

class _SourceTab(Protocol):
    @property
    def url(self) -> str: ...
    @property
    def dom_root(self): ...
    @property
    def network_log(self) -> "list[NetworkLogEntry]": ...
    @property
    def console_log(self) -> "list[ConsoleEntry]": ...


def _ellipsize(text: str, limit: int) -> str:
    return text if len(text) <= limit else text[: limit - 1] + "…"


def _fixed_font():
    return QFontDatabase.systemFont(QFontDatabase.SystemFont.FixedFont)


# ---------------------------------------------------------------------- #
# Панель DOM
# ---------------------------------------------------------------------- #

LABEL_LIMIT = 160  # длина подписи узла в дереве; полный вид — в панели деталей
TEXT_DETAIL_LIMIT = 4000


class _NodeItem(QTreeWidgetItem):
    """Элемент дерева с прямой Python-ссылкой на DOMNode. lazy=True — у узла
    есть непостроенные дети (в дереве лежит один «заглушечный» ребёнок,
    чтобы Qt нарисовал стрелку раскрытия)."""

    def __init__(self, parent, node, label: str, lazy: bool):
        super().__init__(parent, [label])
        self.dom_node = node
        self.lazy = lazy


class _ElementsPanel(QWidget):
    def __init__(self, parent: QWidget | None = None):
        super().__init__(parent)
        self._tree = QTreeWidget(self)
        self._tree.setHeaderHidden(True)
        self._tree.setUniformRowHeights(True)
        self._tree.setFont(_fixed_font())
        self._tree.itemExpanded.connect(self._on_item_expanded)
        self._tree.currentItemChanged.connect(self._on_current_item_changed)

        self._details = QPlainTextEdit(self)
        self._details.setReadOnly(True)
        self._details.setFont(_fixed_font())
        self._details.setPlaceholderText("Выберите узел, чтобы увидеть атрибуты")

        splitter = QSplitter(Qt.Orientation.Vertical, self)
        splitter.addWidget(self._tree)
        splitter.addWidget(self._details)
        splitter.setStretchFactor(0, 4)
        splitter.setStretchFactor(1, 1)

        layout = QVBoxLayout(self)
        layout.setContentsMargins(0, 0, 0, 0)
        layout.addWidget(splitter)

    def set_root(self, root) -> None:
        self._tree.clear()
        self._details.clear()
        if root is None:
            QTreeWidgetItem(self._tree, ["Страница ещё не загружена"])
            return
        top = self._add_node_item(self._tree, root)
        # Раскрываем 2 уровня (html -> head/body) — обычный стартовый вид.
        self._tree.expandItem(top)
        for index in range(top.childCount()):
            child = top.child(index)
            if isinstance(child, _NodeItem):
                self._tree.expandItem(child)

    # -- построение -------------------------------------------------- #

    def _add_node_item(self, parent, node) -> QTreeWidgetItem:
        muted = self.palette().brush(QPalette.ColorRole.PlaceholderText)
        node_type = node.node_type

        if node_type == _TEXT_NODE:
            text = " ".join((node.text_content or "").split())
            item = _NodeItem(parent, node, f'"{_ellipsize(text, LABEL_LIMIT)}"', False)
            item.setForeground(0, muted)
            return item
        if node_type == _COMMENT_NODE:
            text = " ".join((node.text_content or "").split())
            item = _NodeItem(parent, node, _ellipsize(f"<!-- {text} -->", LABEL_LIMIT), False)
            item.setForeground(0, muted)
            return item

        children = _visible_children(node)
        label, inline_text = self._element_label(node, children)
        lazy = bool(children) and not inline_text
        item = _NodeItem(parent, node, label, lazy)
        if lazy:
            QTreeWidgetItem(item, ["…"])
        return item

    @staticmethod
    def _element_label(node, children: list) -> tuple[str, bool]:
        if node.node_type in (_DOCUMENT_NODE, _DOCUMENT_FRAGMENT_NODE):
            return "#document", False
        open_tag = _open_tag(node)
        if not children:
            return (open_tag if node.tag in VOID_ELEMENTS else f"{open_tag}</{node.tag}>"), True
        only = children[0]
        if len(children) == 1 and only.node_type == _TEXT_NODE:
            text = " ".join((only.text_content or "").split())
            return _ellipsize(f"{open_tag}{text}</{node.tag}>", LABEL_LIMIT), True
        return _ellipsize(open_tag, LABEL_LIMIT), False

    def _on_item_expanded(self, item: QTreeWidgetItem) -> None:
        if not isinstance(item, _NodeItem) or not item.lazy:
            return
        item.lazy = False
        item.takeChildren()  # убираем заглушку «…»
        for child in _visible_children(item.dom_node):
            self._add_node_item(item, child)

    # -- детали ------------------------------------------------------ #

    def _on_current_item_changed(self, current, _previous) -> None:
        if not isinstance(current, _NodeItem):
            self._details.clear()
            return
        node = current.dom_node
        node_type = node.node_type
        if node_type == _TEXT_NODE:
            self._details.setPlainText("#text\n\n" + _ellipsize(node.text_content or "", TEXT_DETAIL_LIMIT))
            return
        if node_type == _COMMENT_NODE:
            self._details.setPlainText("#comment\n\n" + _ellipsize(node.text_content or "", TEXT_DETAIL_LIMIT))
            return

        lines = [f"<{node.tag}>   node_id={node.node_id}"]
        if node.attrs:
            lines.append("")
            lines.append("Атрибуты:")
            lines.extend(f"  {name} = {value}" for name, value in node.attrs.items())
        lines.append("")
        lines.append(f"Дочерних узлов: {len(node.children)}")
        self._details.setPlainText("\n".join(lines))


# ---------------------------------------------------------------------- #
# Панель «Сеть»
# ---------------------------------------------------------------------- #

_COLOR_ERROR = QColor("#d9534f")
_COLOR_REDIRECT = QColor("#d79a2b")
_NETWORK_COLUMNS = ("#", "Метод", "Статус", "URL", "Время, мс", "Размер", "Начало", "Ошибка")
_COL_URL = 3


def _format_size(size: int) -> str:
    if size < 1024:
        return f"{size} Б"
    if size < 1024 * 1024:
        return f"{size / 1024:.1f} КБ"
    return f"{size / (1024 * 1024):.2f} МБ"


def _format_timestamp(timestamp: float) -> str:
    local = time.localtime(timestamp)
    return time.strftime("%H:%M:%S", local) + f".{int(timestamp * 1000) % 1000:03d}"


class _NetworkPanel(QWidget):
    def __init__(self, parent: QWidget | None = None):
        super().__init__(parent)
        self._table = QTableWidget(0, len(_NETWORK_COLUMNS), self)
        self._table.setHorizontalHeaderLabels(list(_NETWORK_COLUMNS))
        self._table.verticalHeader().setVisible(False)
        self._table.setEditTriggers(QAbstractItemView.EditTrigger.NoEditTriggers)
        self._table.setSelectionBehavior(QAbstractItemView.SelectionBehavior.SelectRows)
        self._table.setAlternatingRowColors(True)
        header = self._table.horizontalHeader()
        for column in range(len(_NETWORK_COLUMNS)):
            mode = (QHeaderView.ResizeMode.Stretch if column == _COL_URL
                    else QHeaderView.ResizeMode.ResizeToContents)
            header.setSectionResizeMode(column, mode)

        self._summary = QLabel(self)

        layout = QVBoxLayout(self)
        layout.setContentsMargins(0, 0, 0, 0)
        layout.addWidget(self._table)
        layout.addWidget(self._summary)

    def set_entries(self, entries: "Sequence[NetworkLogEntry]") -> None:
        self._table.setRowCount(0)
        self._table.setRowCount(len(entries))
        right = Qt.AlignmentFlag.AlignRight | Qt.AlignmentFlag.AlignVCenter

        for row, entry in enumerate(entries):
            status_text = str(entry.status) if entry.status else "—"
            cells = (
                (str(row + 1), right),
                (entry.method, None),
                (status_text, None),
                (entry.url, None),
                (f"{entry.elapsed * 1000:.0f}", right),
                (_format_size(entry.body_size), right),
                (_format_timestamp(entry.timestamp), None),
                (entry.error or "", None),
            )
            color = self._status_color(entry)
            for column, (text, align) in enumerate(cells):
                item = QTableWidgetItem(text)
                if align is not None:
                    item.setTextAlignment(align)
                if column == _COL_URL:
                    item.setToolTip(entry.url)
                if color is not None and column in (2, 7):
                    item.setForeground(QBrush(color))
                self._table.setItem(row, column, item)

        total = sum(entry.body_size for entry in entries)
        errors = sum(1 for entry in entries if entry.error)
        if entries:
            self._summary.setText(
                f"Запросов: {len(entries)} · передано: {_format_size(total)} · ошибок: {errors}"
            )
        else:
            self._summary.setText("Запросов пока нет.")

    @staticmethod
    def _status_color(entry) -> QColor | None:
        if entry.error or entry.status >= 400:
            return _COLOR_ERROR
        if 300 <= entry.status < 400:
            return _COLOR_REDIRECT
        return None


# ---------------------------------------------------------------------- #
# Панель «Консоль»
# ---------------------------------------------------------------------- #

_LEVEL_PREFIX = {"error": "\u2716 ", "warn": "\u26a0 "}


class _ConsolePanel(QPlainTextEdit):
    """Лог console.* страницы. QPlainTextEdit, а не список: текст можно
    выделять и копировать, а многострочные сообщения (группы, stack trace)
    сохраняют отступы. Цвет — по уровню; уровни дублируются префиксом
    (✖/⚠), чтобы ошибки читались и без цвета."""

    def __init__(self, parent: QWidget | None = None):
        super().__init__(parent)
        self.setReadOnly(True)
        self.setFont(_fixed_font())
        self.setLineWrapMode(QPlainTextEdit.LineWrapMode.WidgetWidth)
        self.setPlaceholderText("Консоль пуста")

    def set_entries(self, entries: "Sequence[ConsoleEntry]") -> None:
        self.clear()
        muted = self.palette().brush(QPalette.ColorRole.PlaceholderText)
        cursor = QTextCursor(self.document())
        for entry in entries:
            fmt = QTextCharFormat()
            if entry.level == "error":
                fmt.setForeground(QBrush(_COLOR_ERROR))
            elif entry.level == "warn":
                fmt.setForeground(QBrush(_COLOR_REDIRECT))
            elif entry.level == "debug":
                fmt.setForeground(muted)
            cursor.movePosition(QTextCursor.MoveOperation.End)
            cursor.insertText(_LEVEL_PREFIX.get(entry.level, "") + entry.text + "\n", fmt)
        self.verticalScrollBar().setValue(self.verticalScrollBar().maximum())


# ---------------------------------------------------------------------- #
# Панель «HTML»
# ---------------------------------------------------------------------- #

class _SourcePanel(QPlainTextEdit):
    def __init__(self, parent: QWidget | None = None):
        super().__init__(parent)
        self.setReadOnly(True)
        self.setLineWrapMode(QPlainTextEdit.LineWrapMode.NoWrap)
        self.setFont(_fixed_font())
        self.setPlaceholderText("Страница ещё не загружена")


# ---------------------------------------------------------------------- #
# Вкладка DevTools
# ---------------------------------------------------------------------- #

class DevToolsTab(QWidget):
    """Содержимое вкладки chimera://devtools?site=<url>. Снимок берётся при
    создании и при каждом refresh() (кнопка «Обновить» / «Обновить» в
    тулбаре окна) — НЕ живой поток, см. модульный докstring."""

    def __init__(self, source: _SourceTab, parent: QWidget | None = None):
        super().__init__(parent)
        self._source: _SourceTab | None = source

        self._site_label = QLabel(self)
        self._site_label.setTextInteractionFlags(Qt.TextInteractionFlag.TextSelectableByMouse)
        self._time_label = QLabel(self)
        self._refresh_button = QPushButton("Обновить", self)
        self._refresh_button.clicked.connect(self.refresh)

        header = QHBoxLayout()
        header.addWidget(self._site_label, 1)
        header.addWidget(self._time_label)
        header.addWidget(self._refresh_button)

        self._elements = _ElementsPanel(self)
        self._console = _ConsolePanel(self)
        self._network = _NetworkPanel(self)
        self._source_panel = _SourcePanel(self)
        self._tabs = QTabWidget(self)
        self._tabs.addTab(self._elements, "DOM")
        self._tabs.addTab(self._console, "Консоль")
        self._tabs.addTab(self._network, "Сеть")
        self._tabs.addTab(self._source_panel, "HTML")

        layout = QVBoxLayout(self)
        layout.addLayout(header)
        layout.addWidget(self._tabs)

        self.refresh()

    @property
    def url(self) -> str:
        """Совместимо с интерфейсом TabWidget.url (адресная строка)."""
        return build_devtools_url(self._source.url if self._source is not None else "")

    @property
    def source_tab(self) -> _SourceTab | None:
        return self._source

    def refresh(self) -> None:
        source = self._source
        if source is None:
            return
        root = source.dom_root
        entries = source.network_log
        console = source.console_log

        self._site_label.setText(f"DevTools — {source.url}")
        self._elements.set_root(root)
        self._console.set_entries(console)
        self._network.set_entries(entries)
        self._source_panel.setPlainText(serialize_dom(root))
        errors = sum(1 for entry in console if entry.level == "error")
        console_title = f"Консоль ({len(console)}" + (f" · \u2716{errors})" if errors else ")")
        self._tabs.setTabText(self._tabs.indexOf(self._console), console_title)
        self._tabs.setTabText(self._tabs.indexOf(self._network), f"Сеть ({len(entries)})")
        self._time_label.setText("Снимок: " + time.strftime("%H:%M:%S"))

    def shutdown(self) -> None:
        """Отпускает ссылку на вкладку-источник (и через неё на её DOM) —
        вызывается при закрытии вкладки DevTools, см. main_window."""
        self._source = None
        self._elements.set_root(None)
        self._console.set_entries([])
        self._network.set_entries([])
        self._source_panel.clear()
