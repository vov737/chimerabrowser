"""gui/tab_widget.py — реальный рендер-пайплайн одной вкладки: HTML bytes
-> DOM -> layout.box.layout_document -> paint.painter.DrawCommand -> QPainter.

ОБНОВЛЕНО (см. историю сессии): наивный block-only layout костыль,
существовавший здесь раньше, ПОЛНОСТЬЮ УДАЛЁН — теперь используется
настоящий block/inline layout algorithm из layout/box.pyx
(layout.box.layout_document), реализованный отдельной сессией: margin
collapsing (CSS2 §8.3.1), правильный width:auto resolution через
containing block, и базовый word-wrap текста с реальными метриками
шрифта через paint/text.pyx (не приближение по количеству символов, как
было в костыле)."""

# Vibecoded with Claude Sonnet 5 on High effort, now with Sonnet 5.5 (you)

from __future__ import annotations

import logging
import math
import re
import sys
import time
from collections import OrderedDict
from urllib.parse import urldefrag, urljoin, unquote
from typing import NamedTuple

from PySide6.QtCore import QRectF, Qt, QTimer, Signal
from PySide6.QtGui import QColor, QImage, QPainter, QPixmap
from PySide6.QtWidgets import QScrollArea, QSizePolicy, QWidget

from js import dom
from js import engine as engine_module
from js.webapi import WebGlobals
from layout import box, cascade
from paint import painter as painter_module
from paint import text as text_module
from parser import html as html_parser
from parser import css as css_parser
from network.styleloader import MAX_IMPORT_DEPTH
from parser.media import media_can_match, media_matches

_log = logging.getLogger("chimera")


class NetworkLogEntry(NamedTuple):
    """Одна запись в in-memory логе сетевых запросов вкладки (см.
    ARCHITECTURE.md: gui/devtools.py читает "список сетевых запросов этой
    вкладки — история fetch'ей за время жизни вкладки — отдельный
    in-memory лог, не то же самое, что персистентный
    network/pagecache.py"). Заполняется в gui/main_window.py._fetch_and_display
    (решено вести лог там, где реально происходит HttpClient.fetch, а не
    внутри TabWidget.load_html, которому на вход приходят уже готовые
    response bytes без доступа к метаданным запроса вроде elapsed/status
    до самого fetch)."""

    url: str
    method: str
    status: int
    elapsed: float           # секунды — то же поле, что уже даёт network.http_client.Response
    body_size: int           # байт — len(response.body), не Content-Length заголовок (тот
                                # может отсутствовать/быть неточным при chunked encoding)
    timestamp: float         # unix time — когда запрос был сделан (time.time() на момент фетча)
    error: str | None = None  # см. Response.error — не None, если запрос не удался


class SvgImage:
    """SVG страницы: QSvgRenderer (парсит документ один раз) + естественный размер. Рисуется под
    размер области на странице (_image_pixmap), поэтому остаётся чётким при любом масштабе."""

    __slots__ = ("renderer", "width", "height")

    # Размер по умолчанию для <img> с SVG без width/height/viewBox — как у браузеров (CSS replaced
    # element без естественных размеров и пропорций: 300x150).
    DEFAULT_SIZE = (300, 150)

    def __init__(self, renderer, width: int, height: int):
        self.renderer = renderer
        self.width = width
        self.height = height

    @classmethod
    def from_bytes(cls, data: bytes) -> "SvgImage | None":
        from PySide6.QtSvg import QSvgRenderer
        renderer = QSvgRenderer(data)
        if not renderer.isValid():
            return None
        size = renderer.defaultSize()
        w, h = size.width(), size.height()
        # Без width/height/viewBox на корневом <svg> Qt отдаёт размер СОДЕРЖИМОГО (напр. 10x10), а
        # браузеры — 300x150. Наличие атрибутов смотрим по тексту корневого тега (не XML-парсером:
        # untrusted-документ, entity-bomb'ы нам не нужны).
        root = re.search(rb"<svg\b[^>]*>", data[:8192], re.IGNORECASE | re.DOTALL)
        has_dims = bool(root and re.search(rb"\b(width|height|viewbox)\s*=", root.group(0), re.IGNORECASE))
        if not has_dims or w <= 0 or h <= 0:
            w, h = cls.DEFAULT_SIZE
        # KeepAspectRatio == preserveAspectRatio="xMidYMid meet" (значение по умолчанию в SVG):
        # при <img width height> с другими пропорциями картинка вписывается, а не растягивается.
        renderer.setAspectRatioMode(Qt.AspectRatioMode.KeepAspectRatio)
        return cls(renderer, int(w), int(h))


class PageImage(NamedTuple):
    """Метаданные одной картинки страницы (<img src>), загруженной main_window'ом в фоне
    (network/imageloader.py). ПИКСЕЛИ здесь НЕ хранятся: декодированные кадры занимают
    ~4 байта на пиксель и держатся в кэше ImageLoader (с лимитом по байтам); по url их можно
    получить повторно (ImageLoader.load отдаёт кэш мгновенно). Отрисовки картинок в
    layout/paint пока нет — это заготовка: размеры (width/height) нужны layout'у для
    replaced-элементов, а images_changed — сигнал для перерисовки по мере загрузки."""

    url: str
    error: str | None      # None — картинка загружена и декодирована
    width: int             # исходные размеры в пикселях (0 при ошибке)
    height: int
    source_format: str     # "PNG", "JPEG", "WEBP", "GIF", ... ("" при ошибке)
    is_animated: bool
    frame_count: int
    pixel_bytes: int       # память под декодированные кадры (в кэше ImageLoader)


# Картинки страницы. Лимит различных <img> на вкладку (защита от страниц с тысячами миниатюр), лимит
# памяти под декодированные RGBA-кадры вкладки (4 байта на пиксель) и под кэш масштабированных pixmap'ов.
MAX_IMAGES_PER_PAGE = 200
IMAGE_MEMORY_LIMIT = 384 * 1024 * 1024
PIXMAP_CACHE_MAX_BYTES = 160 * 1024 * 1024
MAX_SVG_RASTER_PIXELS = 64_000_000     # потолок растеризации SVG (вектор можно раздуть до любого размера)
_IMAGE_URL_SCHEMES = ("http://", "https://", "data:", "file://")

# Максимум записей в in-memory логе сети одной вкладки — защита от
# неограниченного роста при долгой жизни вкладки (старые вытесняются).
NETWORK_LOG_MAX_ENTRIES = 1000


class ConsoleEntry(NamedTuple):
    """Одна запись console-лога вкладки (js/webapi.py -> TabWidget -> DevTools).
    level: log/info/debug/warn/error (сообщения 'clear' очищают лог, а не
    попадают в него); text может быть многострочным (группы, stack trace)."""

    level: str
    text: str
    timestamp: float  # unix time — когда сообщение было выведено


# Как и сетевой лог — защита от неограниченного роста (шумные циклы console.log).
CONSOLE_LOG_MAX_ENTRIES = 2000

DEFAULT_FONT_PATH = "/usr/share/fonts/truetype/dejavu/DejaVuSans.ttf"

# QTimer-мост для QuickJS-NG microtask queue (Promise/async-await) — см.
# историю сессии: js/engine.pyx получил pump_jobs()/has_pending_jobs()
# через JS_ExecutePendingJob (QuickJS-NG API), после чего этот мост
# наконец получил что прокручивать (ранее был сознательно отложен из-за
# отсутствия этого API — см. память между сессиями). 16мс — примерно
# один кадр при 60 FPS (1000/60 ≈ 16.67мс), тот же ритм, что примерно
# ожидают браузерные API вроде requestAnimationFrame (хотя requestAnimationFrame
# сам по себе не реализован в этой сессии — это отдельная будущая
# задача, тик здесь используется ТОЛЬКО для microtask queue, не для rAF
# callback'ов). "±1-2мс" из формулировки задачи — Qt QTimer сам по себе
# не гарантирует точность лучше системного таймера ОС (обычно ~1-15мс
# джиттер в зависимости от платформы/нагрузки) — 16 здесь просто целевой
# интервал, а не жёсткая гарантия тайминга, которую сам Qt/ОС дать не
# может.
JS_EVENT_LOOP_TICK_MS = 16
DEFAULT_FONT_SIZE_PX = 16.0
LINE_HEIGHT_FACTOR = 1.2  # приближение line-height как множитель font-size —
                            # настоящий line-height (CSS 'normal' резолвится
                            # шрифтом-специфично через ascender+descender+line
                            # gap из самого файла шрифта) появится вместе с
                            # настоящим text layout, не в этом костыле


# ---------------------------------------------------------------------- #
# Конвертация parser.html.DOMNode (NamedTuple-снимок) -> js.dom.DOMNode
# (мутируемая структура, нужная cascade.compute_style/paint.painter,
# которые оба работают с js.dom.DOMNode, не с parser-снимком напрямую —
# см. ARCHITECTURE.md: "js/" — это DOM перестаёт быть NamedTuple-снимком
# из parser/html.py и становится мутируемой C-структурой).
# ---------------------------------------------------------------------- #

# НЕ используется load_html (см. dom.build_document): не заполняет Document.node_registry.
# Оставлен как эталон структуры дерева для сравнения/отладки.
def _convert_to_js_dom(parser_node: html_parser.DOMNode) -> dom.DOMNode:
    node = dom.DOMNode()
    node.node_id = parser_node.node_id
    node.tag = parser_node.tag
    node.attrs = dict(parser_node.attrs)

    if parser_node.text:
        # parser.html.DOMNode.text — непосредственный текстовый контент
        # УЗЛА (не потомков) как одна строка. js.dom различает элементы и
        # текстовые узлы как РАЗНЫЕ node_type — здесь элемент с текстом
        # получает СИНТЕТИЧЕСКОГО текстового child, а не текст в самом
        # element-узле (element-узлы в js.dom не хранят text_content
        # напрямую по контракту DOM — text_content принадлежит TEXT_NODE,
        # см. js/dom.pxd).
        text_node = dom.DOMNode()
        text_node.node_type = dom.NodeType.TEXT_NODE
        text_node.text_content = parser_node.text
        node.append_child(text_node)

    for child in parser_node.children:
        node.append_child(_convert_to_js_dom(child))

    return node


# ---------------------------------------------------------------------- #
# Растеризация RasterizedGlyph.buffer (8-bit grayscale alpha из FreeType,
# см. paint/text.pxd) в QImage — нужен один раз на глиф при рендере.
# ---------------------------------------------------------------------- #

# Кэш готовых QImage глифов: (id GlyphRaster, r, g, b) -> (GlyphRaster, QImage). GlyphRaster общие
# между словами (пул glyph_cache), поэтому одна и та же картинка переиспользуется на всей странице и
# между перерисовками. Сам GlyphRaster лежит в значении, чтобы его id не переиспользовался после
# освобождения (иначе по чужому id вернулась бы картинка другого глифа).
_GLYPH_IMAGE_CACHE: "OrderedDict[tuple, tuple]" = OrderedDict()
_GLYPH_IMAGE_CACHE_MAX = 8192
_LITTLE_ENDIAN = sys.byteorder == "little"


def _glyph_to_qimage(rasterized, color: QColor) -> QImage | None:
    """FreeType FT_RENDER_MODE_NORMAL отдаёт 8-bit grayscale, где значение
    пикселя — АЛЬФА покрытия глифа (0 = фон, 255 = полностью закрашено),
    не сам цвет. Nужно скомбинировать это с ЦВЕТОМ текста (color, из
    CSS color property) — используем QImage.Format_ARGB32 и вручную
    строим ARGB для каждого пикселя: RGB берём от color целиком, A —
    прямо из FreeType-буфера (тот самый alpha coverage)."""
    width = rasterized.width
    height = rasterized.height
    if width == 0 or height == 0:
        return None

    r, g, b = color.red(), color.green(), color.blue()
    key = (id(rasterized), r, g, b)
    hit = _GLYPH_IMAGE_CACHE.get(key)
    if hit is not None:
        _GLYPH_IMAGE_CACHE.move_to_end(key)
        return hit[1]

    img = _build_glyph_qimage(rasterized, width, height, r, g, b)
    _GLYPH_IMAGE_CACHE[key] = (rasterized, img)
    if len(_GLYPH_IMAGE_CACHE) > _GLYPH_IMAGE_CACHE_MAX:
        _GLYPH_IMAGE_CACHE.popitem(last=False)
    return img


def _build_glyph_qimage(rasterized, width: int, height: int, r: int, g: int, b: int) -> QImage:
    """Быстрый путь: ARGB32 собирается целиком из байтов (срезы с шагом 4 выполняются в C) и
    отдаётся в QImage одним вызовом — вместо width*height вызовов setPixel на Python."""
    pitch = rasterized.pitch
    buffer = rasterized.buffer
    if _LITTLE_ENDIAN:
        n = width * height
        try:
            alpha = buffer[:n] if pitch == width else b"".join(
                [buffer[row * pitch: row * pitch + width] for row in range(height)])
            data = bytearray(n * 4)
            data[0::4] = bytes((b,)) * n       # ARGB32 на little-endian лежит в памяти как B, G, R, A
            data[1::4] = bytes((g,)) * n
            data[2::4] = bytes((r,)) * n
            data[3::4] = alpha
            return QImage(bytes(data), width, height, width * 4, QImage.Format.Format_ARGB32).copy()
        except ValueError:
            pass  # буфер короче ожидаемого (битый глиф) — медленный путь ниже поведёт себя как раньше

    img = QImage(width, height, QImage.Format.Format_ARGB32)
    for row in range(height):
        row_start = row * pitch
        for col in range(width):
            alpha = buffer[row_start + col]
            # QImage.setPixel с ARGB32: 0xAARRGGBB упакован в один int.
            argb = (alpha << 24) | (r << 16) | (g << 8) | b
            img.setPixel(col, row, argb)

    return img


# ---------------------------------------------------------------------- #
# PageRenderWidget — реальный QWidget, рисующий DrawCommand через QPainter.
# ---------------------------------------------------------------------- #

def _hit_box(b: box.Box, parent_x: float, parent_y: float, px: float, py: float):
    """Самый глубокий box, чей border box содержит точку (px, py). Box.x/y заданы
    относительно родителя. Потомки проверяются первыми и с конца (позже в дереве — выше
    по z-порядку). Потомки могут выходить за рамки родителя, поэтому поддерево целиком
    не отсекается по прямоугольнику родителя.

    Возвращает ПУТЬ [самый глубокий box, его родитель, ..., корень] или None: Box.parent
    layout-проход не заполняет, а у текстовых DOMNode нет parent — цепочку предков
    приходится собирать здесь, по ходу рекурсии."""
    ax, ay = parent_x + b.x, parent_y + b.y
    if b.children:
        for child in reversed(b.children):
            path = _hit_box(child, ax, ay, px, py)
            if path is not None:
                path.append(b)
                return path
    if b.style is not None and b.style.display == box.DisplayType.DISPLAY_NONE:
        return None
    if ax <= px < ax + box.border_box_width(b) and ay <= py < ay + box.border_box_height(b):
        return [b]
    return None


def _link_href(path: list) -> str | None:
    """Ищет <a href=...> среди box'ов пути (от самого глубокого к корню)."""
    for b in path:
        node = b.dom_node
        if node is not None and node.tag == "a" and node.attrs:
            href = node.attrs.get("href")
            if href is not None and href.strip():
                return href.strip()
    return None


def _find_anchor_y(b: box.Box, parent_y: float, name: str) -> float | None:
    ay = parent_y + b.y
    node = b.dom_node
    if node is not None and node.attrs and (
            node.attrs.get("id") == name or (node.tag == "a" and node.attrs.get("name") == name)):
        return ay
    for child in (b.children or []):
        found = _find_anchor_y(child, ay, name)
        if found is not None:
            return found
    return None


def _canvas_color_for(root_box: box.Box) -> QColor:
    """Цвет холста: фон <html>, а если он прозрачный — фон <body> (CSS Backgrounds §2.11.2:
    фон корня «пробрасывается» на весь холст); иначе белый."""
    candidates = [root_box]
    for child in (root_box.children or []):
        if child.dom_node is not None and child.dom_node.tag == "body":
            candidates.append(child)
            break
    for b in candidates:
        css_color = b.style.background_color if b.style is not None else None
        if css_color and len(css_color) == 9 and css_color.startswith("#"):  # канонический #rrggbbaa
            r, g, bl, a = (int(css_color[i:i + 2], 16) for i in (1, 3, 5, 7))
            if a:
                return QColor(r, g, bl, 255)
    return QColor(255, 255, 255)


class PageRenderWidget(QWidget):
    """Виджет одной вкладки. Держит текущий box tree (root_box) и на
    каждый paintEvent заново вызывает paint.painter.paint_box_tree и
    рисует результат — НЕ кэширует QPixmap между вызовами в этой сессии
    (кэширование рендера — уместная будущая оптимизация, но добавляет
    инвалидацию-по-мутации сложность, которая не нужна для того, чтобы
    просто увидеть HTML на экране впервые).

    glyph_cache — опциональный paint.glyph_cache.GlyphCache (см. модуль
    для полного описания честного performance профиля). Если передан,
    default_font ДОЛЖЕН быть paint.glyph_cache.CachedFont, не сырой
    объект paint.text.load_font (см. те же требования в
    layout.box.layout_document/paint.painter.paint_box_tree)."""

    link_clicked = Signal(str, bool)   # (href как в атрибуте, открыть в новой вкладке?)
    link_hovered = Signal(str)         # href под курсором ("" — курсор ушёл со ссылки)

    def __init__(self, text_engine: object, default_font: object,
                 glyph_cache: object = None, parent: QWidget | None = None):
        super().__init__(parent)
        self._text_engine = text_engine
        self._default_font = default_font
        self._glyph_cache = glyph_cache
        self._root_box: box.Box | None = None
        self._canvas_color = QColor(255, 255, 255)  # холст по умолчанию БЕЛЫЙ, а не цвет темы ОС
        self._hover_href = ""
        self._last_hover_check = 0.0
        # Вызывается ДО перехода по ссылке: (node_id, x, y, button) -> False, если JS-обработчик
        # click вызвал preventDefault()/вернул false (тогда переход отменяется). Ставит TabWidget.
        self.click_filter = None
        # (url, width, height) -> QPixmap | None: пиксели картинки, уже масштабированные до размера
        # области на странице (ставит TabWidget, который хранит декодированные кадры).
        self.image_provider = None
        self.setMinimumSize(1, 1)  # виджет может быть выше видимой области — прокрутка через QScrollArea
        self.setMouseTracking(True)  # hover по ссылкам без зажатой кнопки

    def set_page(self, root_box: box.Box) -> None:
        self._root_box = root_box
        self._canvas_color = _canvas_color_for(root_box)
        self._hover_href = ""
        # Размер виджета должен покрывать ВСЮ страницу (включая то, что
        # ниже видимой области) — QScrollArea снаружи (см. TabWidget)
        # обеспечивает прокрутку, сам виджет просто должен быть большим
        # достаточно, чтобы вместить root_box.content_height целиком.
        self.setMinimumHeight(int(math.ceil(box.margin_box_height(root_box))))
        self.update()

    def paintEvent(self, event) -> None:  # noqa: N802 — Qt-контракт
        painter_qt = QPainter(self)
        painter_qt.setRenderHint(QPainter.RenderHint.Antialiasing, False)
        # Antialiasing выключен нарочно для прямоугольников/рамок (чёткие
        # границы важнее сглаживания для базовой вёрстки на этом этапе);
        # текст всё равно уже растеризован FreeType со своим собственным
        # антиалиасингом (FT_RENDER_MODE_NORMAL = 8-bit grayscale AA),
        # так что QPainter AA здесь ни на что не влияет для текста.

        try:
            # Холст заливается ВСЕГДА: без этого Qt рисует цветом темы окна (на Windows
            # в тёмной теме — чёрным), а страницы без своего background выглядели «чёрными».
            painter_qt.fillRect(event.rect(), self._canvas_color)
            if self._root_box is None:
                return

            # glyph_cache здесь ОСОБЕННО полезен: paintEvent может
            # вызываться многократно на ТОТ ЖЕ root_box (scroll, resize
            # соседних виджетов, window damage/expose события — обычная
            # Qt-механика перерисовки), а paint_box_tree каждый раз
            # заново вызывает shape_and_rasterize на весь видимый текст.
            # Без кэша — это N-й по счёту повторный шейпинг/растеризация
            # ТОГО ЖЕ текста тем же шрифтом (см. honest performance
            # profile в paint/glyph_cache.py — ИМЕННО повторное
            # использование уже посчитанного текста, что здесь ровно тот
            # случай).
            commands = painter_module.paint_box_tree(
                self._root_box, self._text_engine, self._default_font, 0.0, 0.0, self._glyph_cache
            )

            for cmd in commands:
                self._draw_command(painter_qt, cmd)
        finally:
            painter_qt.end()

    # -- ссылки: hit-test, клик, hover ------------------------------------ #

    def href_at(self, px: float, py: float) -> str | None:
        """Значение href ближайшей ссылки <a href> под точкой (координаты виджета) или None."""
        if self._root_box is None:
            return None
        path = _hit_box(self._root_box, 0.0, 0.0, px, py)
        if path is None:
            return None
        hit = path[0]
        # Блочный <a>/контейнер без текста под курсором — не ссылка: inline-раскладки пока
        # нет, и <a> растягивается на всю ширину строки. Ссылкой считается только то, что
        # реально «занято»: текст, картинка/листовой box.
        node = hit.dom_node
        if node is None or (node.node_type != dom.NodeType.TEXT_NODE and hit.children):
            return None
        return _link_href(path)

    def mouseMoveEvent(self, event) -> None:  # noqa: N802 — Qt-контракт
        now = time.monotonic()
        if now - self._last_hover_check >= 0.04:  # hit-test обходит всё дерево — не чаще 25 раз/с
            self._last_hover_check = now
            pos = event.position()
            href = self.href_at(pos.x(), pos.y()) or ""
            if href != self._hover_href:
                self._hover_href = href
                self.setCursor(Qt.CursorShape.PointingHandCursor if href else Qt.CursorShape.ArrowCursor)
                self.link_hovered.emit(href)
        super().mouseMoveEvent(event)

    def leaveEvent(self, event) -> None:  # noqa: N802 — Qt-контракт
        if self._hover_href:
            self._hover_href = ""
            self.unsetCursor()
            self.link_hovered.emit("")
        super().leaveEvent(event)

    def mouseReleaseEvent(self, event) -> None:  # noqa: N802 — Qt-контракт
        button = event.button()
        if button in (Qt.MouseButton.LeftButton, Qt.MouseButton.MiddleButton):
            pos = event.position()
            if self.click_filter is not None and self._root_box is not None:
                path = _hit_box(self._root_box, 0.0, 0.0, pos.x(), pos.y())
                target = None
                for b in (path or ()):
                    n = b.dom_node
                    if n is not None and n.node_type == dom.NodeType.ELEMENT_NODE:
                        target = n
                        break
                if target is not None and not self.click_filter(
                        target.node_id, pos.x(), pos.y(), 0 if button == Qt.MouseButton.LeftButton else 1):
                    event.accept()
                    return
            href = self.href_at(pos.x(), pos.y())
            if href:
                new_tab = (button == Qt.MouseButton.MiddleButton
                           or bool(event.modifiers() & Qt.KeyboardModifier.ControlModifier))
                self.link_clicked.emit(href, new_tab)
                event.accept()
                return
        super().mouseReleaseEvent(event)

    def find_anchor_y(self, name: str) -> float | None:
        """Абсолютная Y элемента с id=name (или <a name=name>) — для переходов по #якорю."""
        if self._root_box is None:
            return None
        return _find_anchor_y(self._root_box, 0.0, name)

    def _draw_command(self, painter_qt: QPainter, cmd) -> None:
        if cmd.command_type == painter_module.DrawCommandType.DRAW_RECT:
            color = cmd.color
            qcolor = QColor(color["r"], color["g"], color["b"], color["a"])
            painter_qt.fillRect(QRectF(cmd.x, cmd.y, cmd.width, cmd.height), qcolor)

        elif cmd.command_type == painter_module.DrawCommandType.DRAW_BORDER:
            color = cmd.color
            qcolor = QColor(color["r"], color["g"], color["b"], color["a"])
            pen = painter_qt.pen()
            pen.setColor(qcolor)
            pen.setWidthF(cmd.border_width)
            painter_qt.setPen(pen)
            # ПРЯМОУГОЛЬНАЯ рамка без скругления (border-radius вне
            # объёма и paint/painter.pyx, и этого костыля) — обводим
            # ровно по границе box, отступив на половину толщины линии
            # внутрь (стандартный QPainter pen-stroke центрируется на
            # линии геометрии, иначе рамка "вылезет" за пределы box на
            # половину своей толщины).
            half = cmd.border_width / 2.0
            painter_qt.drawRect(QRectF(
                cmd.x + half, cmd.y + half,
                cmd.width - cmd.border_width, cmd.height - cmd.border_width,
            ))

        elif cmd.command_type == painter_module.DrawCommandType.DRAW_IMAGE:
            if self.image_provider is not None:
                pixmap = self.image_provider(cmd.image_url, cmd.width, cmd.height)
                if pixmap is not None:
                    painter_qt.drawPixmap(int(round(cmd.x)), int(round(cmd.y)), pixmap)

        elif cmd.command_type == painter_module.DrawCommandType.DRAW_TEXT_RUN:
            text_color = cmd.text_color
            qcolor = QColor(text_color["r"], text_color["g"], text_color["b"], text_color["a"])

            pen_x = cmd.x
            pen_y = cmd.y + DEFAULT_FONT_SIZE_PX  # baseline приближённо на font-size от
                                                     # верха box — настоящий baseline расчёт
                                                     # (ascender из FT_FaceRec) появится вместе
                                                     # с настоящим text layout

            for positioned, rasterized in cmd.glyphs:
                glyph_img = _glyph_to_qimage(rasterized, qcolor)
                if glyph_img is not None:
                    draw_x = pen_x + positioned.x_offset + rasterized.bitmap_left
                    draw_y = pen_y + positioned.y_offset - rasterized.bitmap_top
                    painter_qt.drawImage(int(draw_x), int(draw_y), glyph_img)

                pen_x += positioned.x_advance
                pen_y += positioned.y_advance


# ---------------------------------------------------------------------- #
# TabWidget — публичный контейнер вкладки: QScrollArea + PageRenderWidget.
# ---------------------------------------------------------------------- #

class TabWidget(QScrollArea):
    """Заменяет gui.main_window.PlaceholderTabContent как реальное
    содержимое вкладки. Держит url (для совместимости с существующим
    интерфейсом MainWindow, который читает .url для адресной строки/
    заголовка вкладки — см. gui/main_window.py)."""

    title_changed = Signal(str)  # эмитится при обнаружении <title> — для
                                    # main_window.py, которое сейчас использует
                                    # URL как заголовок вкладки до получения
                                    # этого сигнала

    images_changed = Signal()         # в page_images появилась (или обновилась) картинка
    image_urls_requested = Signal(list)  # layout встретил <img> с ещё не запрошенным URL -> main_window грузит
    new_tab_requested = Signal(str)   # клик по ссылке с Ctrl / средней кнопкой -> URL для новой вкладки
    link_hovered = Signal(str)        # абсолютный URL ссылки под курсором ("" — нет)
    navigate_requested = Signal(str)  # JS запросил навигацию (location.href=,
                                         # assign/replace/reload) — абсолютный URL;
                                         # main_window грузит его В ЭТУ вкладку

    def __init__(self, url: str, text_engine: object, default_font: object,
                 glyph_cache: object = None, parent: QWidget | None = None, *, storage_hub=None):
        super().__init__(parent)
        self.url = url
        # storage.bridge.StorageHub процесса (localStorage/sessionStorage/IndexedDB) или None. На вкладку
        # заводится TabStorage: он знает origin страницы, транзакции и очередь событий от других вкладок.
        self._storage_hub = storage_hub
        self._tab_storage = storage_hub.tab() if storage_hub is not None else None
        self._text_engine = text_engine
        self._default_font = default_font
        self._glyph_cache = glyph_cache
        self._dom_root: dom.DOMNode | None = None
        self._all_rules: object = []        # RuleIndex (или [] до первой загрузки) ДЛЯ ТЕКУЩЕГО viewport (см. _rules_for_viewport)
        self._style_entries: list = []     # таблицы страницы в порядке каскада (_collect_style_entries)
        self._media_conditions: list[str] = []  # различные media-условия — подпись для кэша правил
        self._rules_cache: dict[tuple, list] = {}
        self._laid_out_viewport = (0.0, 0.0)
        self._relayout_timer = QTimer(self)    # debounce: resize приходит пачками при перетаскивании
        self._relayout_timer.setSingleShot(True)
        self._relayout_timer.setInterval(120)
        self._relayout_timer.timeout.connect(self._relayout)
        # JS изменил DOM (innerHTML, style, appendChild из таймера/обработчика) -> перерисовать.
        # Дебаунс, чтобы пачка мутаций за один тик не давала N раскладок подряд.
        self._seen_mutations = 0
        self._images_dirty = False
        self._mutation_timer = QTimer(self)
        self._mutation_timer.setSingleShot(True)
        self._mutation_timer.setInterval(40)
        self._mutation_timer.timeout.connect(self._apply_dom_mutations)
        self._network_log: list[NetworkLogEntry] = []
        self._console_log: list[ConsoleEntry] = []
        self._page_images: dict[str, PageImage] = {}
        self._decoded_images: dict[str, object] = {}     # url -> network.imageloader.DecodedImage
        self._decoded_bytes = 0
        self._claimed_image_urls: set[str] = set()        # уже запрошенные (или отклонённые лимитом) URL
        self._pending_image_urls: list[str] = []          # собраны layout'ом, ещё не отправлены main_window'у
        self._pixmap_cache: "OrderedDict[tuple, QPixmap]" = OrderedDict()
        self._pixmap_cache_bytes = 0
        self._nav_serial = 0  # см. begin_navigation(): отсекает устаревшие async-загрузки
        self._base_url = url   # база для относительных ссылок (<base href> учитывается в load_html)
        self._render_widget = PageRenderWidget(text_engine, default_font, glyph_cache, self)
        self._render_widget.link_clicked.connect(self._on_link_clicked)
        self._render_widget.link_hovered.connect(self._on_link_hovered)
        self._render_widget.click_filter = self._dispatch_js_click
        self._render_widget.image_provider = self._image_pixmap
        self.setWidget(self._render_widget)
        self.setWidgetResizable(True)
        self.setHorizontalScrollBarPolicy(Qt.ScrollBarPolicy.ScrollBarAsNeeded)
        self.setVerticalScrollBarPolicy(Qt.ScrollBarPolicy.ScrollBarAsNeeded)

        # --- JS execution: СВОЙ Engine + Document на КАЖДУЮ вкладку ---
        # (см. докstring js.engine.Engine: "Несколько вкладок — несколько
        # отдельных Engine (изоляция между вкладками того же процесса,
        # как и в настоящих браузерах)"). Более того, КАЖДАЯ загрузка
        # страницы (кроме первой, которая использует этот же runtime) получает
        # свежие Engine+Document+WebGlobals — см. _new_js_runtime: в браузере
        # у каждого документа свой global, а в одном переиспользуемом Engine
        # top-level const/let второй страницы падали бы с "redeclaration",
        # а таймеры/слушатели/переменные первой страницы утекали бы во вторую.
        self._new_js_runtime(url)  # пустой runtime для чистой вкладки; load_html всегда создаёт новый

        # QTimer-мост для microtask queue (Promise/async-await) — см.
        # JS_EVENT_LOOP_TICK_MS докstring выше. Крутится ВСЕГДА, пока
        # вкладка существует (не только во время активной загрузки
        # страницы) — JS-код может ставить job'ы в очередь в любой момент
        # (напр. setInterval, если/когда он появится — вне объёма этой
        # сессии, см. ARCHITECTURE.md, но инфраструктура тика уже готова
        # к этому), не только сразу после eval() основного скрипта.
        self._js_pump_timer = QTimer(self)
        self._js_pump_timer.timeout.connect(self._pump_js_jobs)
        self._js_pump_timer.start(JS_EVENT_LOOP_TICK_MS)

    def _new_js_runtime(self, page_url: str, document=None) -> None:
        """Создаёт Engine + веб-глобалы (console/window/таймеры/события, см.
        js/webapi.py) вокруг Document (готовый от dom.build_document или пустой
        для чистой вкладки). Старый runtime (если был) освобождается
        сборщиком: вместе с ним умирают его таймеры, слушатели и промисы.
        bind_to_engine вызывается ровно один раз на Engine (создаёт
        window.document на этом JSContext)."""
        if getattr(self, "_web", None) is not None:
            self._web.finalize_storage()      # дописать хвост очереди старой страницы и откатить её транзакции
        self._js_engine = engine_module.Engine()
        self._js_document = document if document is not None else dom.Document()
        dom.bind_to_engine(self._js_document, self._js_engine)
        # install ПОСЛЕ bind_to_engine: веб-глобалам нужен уже существующий
        # document, чтобы повесить на него addEventListener/location/readyState.
        self._web = WebGlobals(self._js_engine, on_console=self._on_js_console, storage=self._tab_storage)
        self._web.install(page_url)

    def _on_js_console(self, level: str, text: str, timestamp: float) -> None:
        if level == "clear":
            self._console_log.clear()
            self._console_log.append(ConsoleEntry("info", "Консоль очищена", timestamp))
            return
        self._console_log.append(ConsoleEntry(level, text, timestamp))
        overflow = len(self._console_log) - CONSOLE_LOG_MAX_ENTRIES
        if overflow > 0:
            del self._console_log[:overflow]
        if level in ("warn", "error"):
            import sys
            print(f"[console.{level}] {text}", file=sys.stderr)  # видно и без DevTools

    def _pump_js_jobs(self) -> None:
        """Вызывается QTimer каждые JS_EVENT_LOOP_TICK_MS: микрозадачи ->
        созревшие setTimeout/setInterval/rAF -> вывод console (см.
        WebGlobals.pump и docstring Engine.pump_jobs про max_jobs лимит и
        почему ошибки внутри job'ов не прерывают цикл) -> запрос навигации
        из JS, если он был."""
        self._web.pump()
        self._check_dom_mutations()
        self._emit_js_navigation()

    def _dom_mutation_count(self) -> int:
        return dom.document_mutation_count(self._dom_root) if self._dom_root is not None else 0

    def _check_dom_mutations(self) -> None:
        if self._dom_root is not None and self._dom_mutation_count() != self._seen_mutations \
                and not self._mutation_timer.isActive():
            self._mutation_timer.start()

    def _apply_dom_mutations(self) -> None:
        """Повторный layout того же DOM после мутаций из JS или загрузки картинок (viewport не менялся)."""
        self._images_dirty = False
        self._relayout(force=True)

    def _emit_js_navigation(self) -> None:
        request = self._web.take_navigation()
        if request is not None:
            self.navigate_requested.emit(request[0])

    # ------------------------------------------------------------------ #
    # Ссылки <a href>
    # ------------------------------------------------------------------ #

    _NAVIGABLE_SCHEMES = ("http://", "https://", "chimera://", "file://", "ftp://")

    def resolve_link(self, href: str) -> str | None:
        """href -> абсолютный URL относительно <base>/URL страницы. None — переходить некуда
        (mailto:, tel:, data: и т.п.). javascript: и #якоря обрабатывает _on_link_clicked."""
        href = href.strip()
        lowered = href.lower()
        if lowered.startswith(("javascript:", "mailto:", "tel:", "data:", "blob:", "about:")):
            return None
        absolute = urljoin(self._base_url or self.url, href)
        return absolute if absolute.lower().startswith(self._NAVIGABLE_SCHEMES) else None

    def _dispatch_js_click(self, node_id: int, x: float, y: float, button: int) -> bool:
        """Клик мышью -> событие click в DOM (всплытие, onclick-атрибуты/свойства, слушатели).
        False — обработчик отменил действие по умолчанию (переход по ссылке не выполняется)."""
        try:
            result = self._js_engine.eval(f"__chimeraClick({int(node_id)},{int(x)},{int(y)},{int(button)})",
                                          filename="<chimera:click>")
        except engine_module.JSEvalError as exc:
            self._web.report_error(f"Uncaught {exc}")
            result = True
        finally:
            self._web.flush_console()
        self._check_dom_mutations()
        return result is not False

    def _on_link_hovered(self, href: str) -> None:
        self.link_hovered.emit((self.resolve_link(href) or href) if href else "")

    def _on_link_clicked(self, href: str, new_tab: bool) -> None:
        lowered = href.lower()
        if lowered.startswith("javascript:"):
            code = unquote(href[len("javascript:"):])
            try:
                self._js_engine.eval(code, filename="javascript:")
            except engine_module.JSEvalError as exc:
                self._web.report_error(f"Uncaught {exc}")
            finally:
                self._web.flush_console()
            return

        target = self.resolve_link(href)
        if target is None:
            return

        # Переход внутри текущей страницы (#якорь или тот же URL с другим #фрагментом):
        # перезагрузка не нужна — просто прокрутка, как в браузерах.
        page_no_frag = urldefrag(self.url)[0]
        target_no_frag, fragment = urldefrag(target)
        if not new_tab and target_no_frag == page_no_frag and (fragment or href.startswith("#")):
            self.scroll_to_anchor(unquote(fragment))
            return

        (self.new_tab_requested if new_tab else self.navigate_requested).emit(target)

    def scroll_to_anchor(self, name: str) -> bool:
        """Прокручивает к элементу id=name / <a name=name>; пустое имя и «top» — к началу."""
        if not name or name.lower() == "top":
            self.verticalScrollBar().setValue(0)
            return True
        y = self._render_widget.find_anchor_y(name)
        if y is None:
            return False
        self.verticalScrollBar().setValue(int(y))
        return True

    @staticmethod
    def plan_scripts(scripts) -> tuple[list, list]:
        """Порядок выполнения <script> (ScriptRef из parser.html) -> (к выполнению, пропущенные
        модули). Правила (упрощённый HTML script processing model):
          1. classic БЕЗ async/defer — inline и внешние ВПЕРЕМЕШКУ, в порядке документа;
          2. затем defer-скрипты (только внешние) — в порядке документа;
          3. затем async-скрипты (только внешние) — в порядке документа (в браузере они
             выполняются по мере загрузки; все наши уже загружены, порядок документа
             детерминирован). async перекрывает defer. У inline-скриптов async/defer
             игнорируются (по спецификации).
        Блоки данных (application/json, importmap, text/template …) не выполняются.
        type=module пропускается (ES-модули не поддерживаются), а <script nomodule> —
        запасной вариант для старых браузеров — ВЫПОЛНЯЕТСЯ."""
        sync, deferred, asynchronous, skipped_modules = [], [], [], []
        for ref in scripts:
            kind = html_parser.script_kind(ref.script_type)
            if kind == "data":
                continue
            if kind == "module":
                skipped_modules.append(ref)
            elif ref.src is None:
                sync.append(ref)
            elif ref.is_async:
                asynchronous.append(ref)
            elif ref.is_defer:
                deferred.append(ref)
            else:
                sync.append(ref)
        return sync + deferred + asynchronous, skipped_modules

    def _run_scripts(self, scripts, page_url: str, external_scripts=None) -> None:
        """Выполняет <script> страницы (см. plan_scripts про порядок). external_scripts —
        {url: FetchedScript} от network/scriptloader.py (main_window догружает их ДО
        load_html; TabWidget сам в сеть не ходит). Ошибка в ОДНОМ скрипте (в т.ч. не
        загрузившемся) НЕ останавливает остальные — как в браузерах: SyntaxError/throw
        печатается в консоль, следующие теги всё равно выполняются.

        ОГРАНИЧЕНИЯ: нет ES-модулей (type=module пропускается с предупреждением), нет
        document.write() и динамически вставленных <script> (createElement + appendChild),
        нет событий load/error на самом <script>. Все скрипты выполняются ПОСЛЕ полного
        парсинга документа (DOM уже целиком), а не посреди него, как в настоящих
        браузерах — скрипты, рассчитывающие на частично построенный DOM, увидят больше."""
        ordered, skipped_modules = self.plan_scripts(scripts)
        for ref in skipped_modules:
            self._web.report("warn", f"Модульный скрипт пропущен (ES-модули не поддерживаются): "
                                     f"{ref.src or 'inline'}")
        for ref in ordered:
            self._run_script(ref, page_url, external_scripts)

    def _run_script(self, ref, page_url: str, external_scripts) -> None:
        if ref.src is None:
            source, filename = ref.text, page_url
        else:
            fetched = None if external_scripts is None else external_scripts.get(ref.src)
            if fetched is None:
                self._web.report_error(f"Не удалось загрузить скрипт {ref.src}: внешние скрипты не догружались")
                return
            if fetched.text is None:
                self._web.report_error(f"Не удалось загрузить скрипт {ref.src}: {fetched.error}")
                return
            source, filename = fetched.text, ref.src  # в стеке ошибок — запрошенный URL скрипта

        self._web.set_current_script({
            "src": ref.src, "type": ref.script_type, "async": ref.is_async, "defer": ref.is_defer,
            "nomodule": ref.nomodule, "text": ref.text,
        })
        # Диагностика нативных крашей (access violation): faulthandler видит только
        # Python-стек, а какой именно скрипт уронил QuickJS — нет. Строка пишется (и
        # сбрасывается на диск) ДО eval, так что последняя «JS: …» в chimera.log
        # перед крашем — виновник. Включается режимом отладки (DEBUG).
        _log.debug("JS: eval %s (%d симв.)", filename, len(source))
        try:
            self._js_engine.eval(source, filename=filename)
        except engine_module.JSEvalError as exc:
            # Ошибка идёт в console вкладки (DevTools -> «Консоль», плюс эхо в stderr для error —
            # см. _on_js_console), а не только в stderr.
            self._web.flush_console()  # сначала то, что скрипт успел вывести до throw
            self._web.report_error(f"Uncaught {exc}" + (f"\n{exc.stack}" if exc.stack else ""))
        else:
            self._web.flush_console()
        finally:
            self._web.set_current_script(None)

    # ------------------------------------------------------------------ #
    # Токен навигации (для async-загрузок в main_window)
    # ------------------------------------------------------------------ #

    def begin_navigation(self) -> int:
        """Новая навигация этой вкладки -> токен. main_window сверяет его после каждого
        await (загрузка документа, загрузка скриптов): если за это время запущена другая
        навигация или вкладка закрыта, результат устаревшей загрузки отбрасывается и не
        перезаписывает свежую страницу."""
        self._nav_serial += 1
        return self._nav_serial

    def is_current_navigation(self, token: int) -> bool:
        return token == self._nav_serial

    # ------------------------------------------------------------------ #
    # Таблицы стилей: порядок каскада, @import, @media, пересчёт при resize
    # ------------------------------------------------------------------ #

    def _prepare_styles(self, parsed, page_url: str, external_styles) -> None:
        """Строит упорядоченный список таблиц (_collect_style_entries) и набор различных
        media-условий (подпись для кэша правил). Ошибки загрузки/разбора таблиц идут в консоль
        вкладки как предупреждения и не мешают рендеру остального."""
        styles = parsed.styles
        if not styles and parsed.inline_stylesheets:  # ParsedDocument старого формата (без styles)
            styles = tuple(html_parser.StyleRef(None, text, "", i, page_url)
                           for i, text in enumerate(parsed.inline_stylesheets))
        self._style_entries = _collect_style_entries(
            styles, page_url, external_styles, lambda text: self._web.report("warn", text)
        )
        conditions: dict[str, None] = {}
        for entry in self._style_entries:
            if entry.media:
                conditions[entry.media] = None
            _collect_media_conditions(entry.stylesheet.rules, conditions)
        self._media_conditions = list(conditions)
        self._rules_cache = {}

    def _rules_for_viewport(self, width: float, height: float) -> list:
        """Правила каскада для данного viewport. Результат кэшируется по ПОДПИСИ — кортежу
        «какие media-условия сейчас истинны»: при перетаскивании границы окна внутри одного
        breakpoint'а правила не пересобираются (на большом CSS это сотни мс: parse_selector_list
        на каждое правило), а при пересечении breakpoint'а — собираются заново и тоже
        кэшируются (вернулись через границу — правила уже готовы)."""
        signature = tuple(media_matches(c, width, height) for c in self._media_conditions)
        rules = self._rules_cache.get(signature)
        if rules is None:
            if len(self._rules_cache) >= 16:  # 2^n комбинаций теоретически — держим кэш малым
                self._rules_cache.clear()
            rules = self._rules_cache[signature] = _build_rules(self._style_entries, width, height)
        return rules

    def _relayout(self, force: bool = False) -> None:
        """Повторный layout уже загруженной страницы под новый размер viewport (по debounce-таймеру
        из resizeEvent): тот же DOM, правила — под новый viewport (@media), без нового parse/сети.
        JS узнаёт о новом размере (window.innerWidth) и получает событие resize."""
        if self._dom_root is None:
            return
        width = max(1.0, float(self.viewport().width()))
        height = float(self.viewport().height())
        if not force and (width, height) == self._laid_out_viewport and \
                self._dom_mutation_count() == self._seen_mutations:
            return
        viewport_changed = (width, height) != self._laid_out_viewport
        self._seen_mutations = self._dom_mutation_count()
        if viewport_changed:
            # Индекс правил (id/class/тег) строится один раз на набор правил и живёт между раскладками:
            # на его serial завязан кэш ComputedStyle в узлах DOM (см. cascade.compute_style_cached).
            self._all_rules = cascade.build_rule_index(self._rules_for_viewport(width, height))
        root_box = box.layout_document(
            self._dom_root, self._all_rules, width, self._text_engine, self._default_font, self._glyph_cache,
            image_resolver=self._resolve_image,
        )
        self._laid_out_viewport = (width, height)
        self._render_widget.set_page(root_box)
        self._flush_image_requests()
        if viewport_changed:
            self._web.set_viewport(int(width), int(height))
            self._web.fire_event("resize")

    def load_html(self, html_bytes: bytes, page_url: str, *, parsed=None, external_scripts=None,
                  external_styles=None) -> None:
        """Полный синхронный pipeline: parse -> DOM конвертация -> layout
        -> сохранить в render widget -> выполнить <script> (inline и внешние, см.
        _run_scripts). parsed — уже готовый ParsedDocument (main_window парсит сам,
        чтобы узнать, какие внешние скрипты догружать, и не парсит дважды);
        external_scripts — {url: FetchedScript} догруженных скриптов; external_styles —
        {url: FetchedStylesheet} догруженных (и УЖЕ разобранных) таблиц стилей. НЕ async — сам парсинг/layout/JS
        eval CPU-bound; если это станет узким местом на реальных
        страницах, вынесение в фоновый поток — будущая оптимизация,
        отдельная от glyph_cache (см. paint/glyph_cache.py) — тот снижает
        СТОИМОСТЬ CPU для повторного шейпинга/растеризации между layout-
        и paint-проходами одного и того же текста, но не устраняет саму
        синхронность вызова из UI-потока. pump_jobs (микрозадачи от
        Promise/async-await, запущенных этими скриптами) продолжает
        крутиться АСИНХРОННО через QTimer уже ПОСЛЕ возврата из load_html
        — синхронная часть здесь только сам первоначальный eval()."""
        if parsed is None:
            parsed = html_parser.parse_html(html_bytes, page_url)
        self._reset_images()  # картинки прошлой страницы к новой не относятся

        # Источники стилей берём из ParsedDocument.styles (<link rel=stylesheet> и <style> В
        # ПОРЯДКЕ ДОКУМЕНТА — от порядка зависит каскад). Внешние таблицы (и их @import) уже
        # загружены и разобраны main_window'ом (network/styleloader.py) — external_styles
        # = {url: FetchedStylesheet}; TabWidget сам в сеть не ходит. Сами правила собираются
        # позже, в момент layout (_rules_for_viewport): от ширины viewport зависят @media.
        # <style> по-прежнему парсится здесь, а не в парсере HTML: parser/html.py отдаёт только
        # СЫРОЙ текст (см. StyleRef) — разбор CSS живёт в parser/css.py.

        # Document строим через dom.build_document, а НЕ присваиваем .root вручную: только она
        # регистрирует узлы в Document.node_registry и выдаёт уникальные node_id (в т.ч.
        # синтетическим текстовым узлам). Раньше здесь был собственный конвертер
        # (_convert_to_js_dom, ниже), который реестр не заполнял — из-за этого
        # document.getElementById() возвращал null для ЛЮБОГО элемента страницы, а все
        # текстовые узлы имели node_id 0. Layout/paint на 13 разных страницах
        # (flex, RTL, вложенность, кривой HTML…) совпадают побитово с обоими конвертерами.
        document = dom.build_document(parsed)
        dom_root = document.root

        # Привязываем dom_root к JS Document ДО выполнения скриптов — то
        # же дерево узлов видно и из JS (через window.document), и из
        # Python-layout ниже (см. docstring bind_to_engine в js/dom.pyx:
        # "работающий с ЭТИМ ЖЕ деревом узлов, которое видно из Python-
        # стороны"). Выполняем скрипты ПОСЛЕ этой привязки, но ДО
        # layout_document — DOM-мутации от скриптов (document.createElement/
        # appendChild, где они уже реализованы в js/dom.pyx) должны успеть
        # попасть в дерево, которое увидит layout, а не наоборот.
        self._new_js_runtime(page_url, document)  # свежий global для каждой страницы
        self._web.begin_page(page_url, (self.viewport().width(), self.viewport().height()))
        self._run_scripts(parsed.scripts, page_url, external_scripts)
        # DOMContentLoaded -> load: обработчики тоже могут мутировать DOM, поэтому
        # ДО layout. load стреляет сразу, не дожидаясь подресурсов (см. webapi).
        self._web.fire_load_events()

        self._prepare_styles(parsed, page_url, external_styles)
        viewport_width = max(1.0, float(self.viewport().width()))
        viewport_height = float(self.viewport().height())
        all_rules = self._rules_for_viewport(viewport_width, viewport_height)
        # box.layout_document — настоящий block/inline layout (margin
        # collapsing, width:auto через containing block, word-wrap с
        # реальными метриками шрифта) — заменяет наивный костыль, который
        # был здесь раньше (см. историю сессии). Сохраняем dom_root/
        # all_rules на self для повторного вызова при resize (см.
        # resizeEvent ниже) — теперь, когда re-layout не наивный, а
        # реальный word-wrap, разная ширина viewport реально меняет
        # разбиение текста на строки, так что кэшировать старый root_box
        # без пересчёта при существенном изменении ширины неверно.
        self._dom_root = dom_root
        self._all_rules = cascade.build_rule_index(all_rules)
        root_box = box.layout_document(
            dom_root, self._all_rules, viewport_width, self._text_engine, self._default_font, self._glyph_cache,
            image_resolver=self._resolve_image,
        )
        self._laid_out_viewport = (viewport_width, viewport_height)
        # Всё, что скрипты страницы изменят в DOM ПОСЛЕ этой раскладки, увеличит счётчик мутаций
        # документа, и _check_dom_mutations() (тик _pump_js_jobs) перерисует страницу.
        self._seen_mutations = self._dom_mutation_count()

        self.url = page_url
        self._base_url = getattr(parsed, "base_url", None) or page_url
        self._render_widget.set_page(root_box)
        self._flush_image_requests()

        if parsed.title:
            self.title_changed.emit(parsed.title)

    # ------------------------------------------------------------------ #
    # API для gui/devtools.py (см. ARCHITECTURE.md)
    # ------------------------------------------------------------------ #

    @property
    def dom_root(self) -> dom.DOMNode | None:
        """Корень js.dom текущей страницы (None до первой load_html).
        Живое дерево, не копия — DevTools читает его как есть."""
        return self._dom_root

    @property
    def network_log(self) -> list[NetworkLogEntry]:
        """Копия in-memory лога сетевых запросов вкладки (старые -> новые)."""
        return list(self._network_log)

    def log_network_request(self, entry: NetworkLogEntry) -> None:
        """Добавляет запись в лог (вызывается из main_window._fetch_and_display
        и в будущем — загрузчиками подресурсов). Лог живёт всё время жизни
        вкладки, при навигации НЕ очищается; сверх NETWORK_LOG_MAX_ENTRIES
        вытесняются самые старые записи."""
        self._network_log.append(entry)
        overflow = len(self._network_log) - NETWORK_LOG_MAX_ENTRIES
        if overflow > 0:
            del self._network_log[:overflow]

    @property
    def page_images(self) -> dict[str, PageImage]:
        """Копия {url: PageImage} картинок текущей страницы (по мере загрузки в фоне)."""
        return dict(self._page_images)

    @property
    def navigation_token(self) -> int:
        """Токен текущей навигации (см. begin_navigation) — им main_window помечает фоновые загрузки."""
        return self._nav_serial

    def claim_image_urls(self, urls) -> list[str]:
        """Оставляет из urls только те, что вкладка ещё не запрашивала, и помечает их запрошенными
        (в пределах MAX_IMAGES_PER_PAGE). Так картинки, найденные парсером, и картинки, найденные
        layout'ом, не загружаются дважды."""
        fresh = []
        for url in urls:
            if url in self._claimed_image_urls or len(self._claimed_image_urls) >= MAX_IMAGES_PER_PAGE:
                continue
            self._claimed_image_urls.add(url)
            fresh.append(url)
        return fresh

    def _reset_images(self) -> None:
        self._page_images.clear()
        self._decoded_images.clear()
        self._decoded_bytes = 0
        self._claimed_image_urls.clear()
        self._pending_image_urls.clear()
        self._pixmap_cache.clear()
        self._pixmap_cache_bytes = 0

    def _resolve_image(self, node) -> tuple:
        """image_resolver для layout_document: (абсолютный URL | None, естественная ширина, высота).
        Заодно запоминает URL, которые ещё не запрашивались — после раскладки они уйдут на загрузку
        (_flush_image_requests): так загружаются и картинки, появившиеся из JS (innerHTML, src=...),
        и не загружаются картинки из display:none, которых layout не касается."""
        try:
            src = (node.attrs.get("src") or "").strip()
            if not src:
                srcset = (node.attrs.get("srcset") or "").strip()
                if srcset:               # <img srcset> без src: берём первого кандидата
                    src = srcset.split(",")[0].strip().split(" ")[0]
            if not src:
                return (None, 0.0, 0.0)
            url = src if src[:5].lower() == "data:" else urljoin(self._base_url or self.url, src)
            if not url.lower().startswith(_IMAGE_URL_SCHEMES):
                return (None, 0.0, 0.0)
            for fresh in self.claim_image_urls((url,)):
                self._pending_image_urls.append(fresh)
            info = self._page_images.get(url)
            if info is not None and info.error is None and info.width > 0 and info.height > 0 \
                    and url in self._decoded_images:
                return (url, float(info.width), float(info.height))
            return (url, 0.0, 0.0)
        except Exception:  # noqa: BLE001 — layout не должен падать из-за одной картинки
            _log.debug("image resolver failed", exc_info=True)
            return (None, 0.0, 0.0)

    def _flush_image_requests(self) -> None:
        if self._pending_image_urls:
            urls, self._pending_image_urls = self._pending_image_urls, []
            self.image_urls_requested.emit(urls)

    def _image_pixmap(self, url: str, width: float, height: float):
        """QPixmap картинки, масштабированный до (width x height) области на странице; кэшируется
        (масштабирование большого фото на каждую перерисовку было бы слишком дорогим). Первый кадр:
        анимация (GIF/APNG/WebP) пока рисуется статичной."""
        w, h = int(round(width)), int(round(height))
        if w <= 0 or h <= 0:
            return None
        key = (url, w, h)
        cached = self._pixmap_cache.get(key)
        if cached is not None:
            self._pixmap_cache.move_to_end(key)
            return cached
        decoded = self._decoded_images.get(url)
        if decoded is None:
            return None
        if isinstance(decoded, SvgImage):
            if w * h > MAX_SVG_RASTER_PIXELS:
                return None
            pixmap = QPixmap(w, h)
            pixmap.fill(Qt.GlobalColor.transparent)
            svg_painter = QPainter(pixmap)
            svg_painter.setRenderHint(QPainter.RenderHint.Antialiasing)
            decoded.renderer.render(svg_painter, QRectF(0.0, 0.0, float(w), float(h)))
            svg_painter.end()
        else:
            if not decoded.frames:
                return None
            frame = decoded.frames[0]
            image = QImage(frame.rgba, frame.width, frame.height, frame.stride, QImage.Format.Format_RGBA8888)
            if (frame.width, frame.height) != (w, h):
                image = image.scaled(w, h, Qt.AspectRatioMode.IgnoreAspectRatio, Qt.TransformationMode.SmoothTransformation)
            pixmap = QPixmap.fromImage(image)    # копирует данные: ссылка на frame.rgba дальше не нужна
        self._pixmap_cache[key] = pixmap
        self._pixmap_cache_bytes += w * h * 4
        while self._pixmap_cache_bytes > PIXMAP_CACHE_MAX_BYTES and len(self._pixmap_cache) > 1:
            (_, ow, oh), _ = self._pixmap_cache.popitem(last=False)
            self._pixmap_cache_bytes -= ow * oh * 4
        return pixmap

    def set_page_image(self, info: PageImage, decoded=None) -> None:
        """Вызывается main_window'ом, когда очередная картинка загружена (или провалилась).
        decoded — network.imageloader.DecodedImage с пикселями (None при ошибке): вкладка держит
        на него ссылку для отрисовки, в пределах IMAGE_MEMORY_LIMIT (иначе картинка считается
        неудавшейся). После этого страница перераскладывается: размер <img> мог зависеть от картинки."""
        if decoded is not None and info.error is None and not hasattr(decoded, "frames"):
            # RawSvg (network.imageloader): разбираем здесь, QtSvg живёт только в GUI-слое
            svg = SvgImage.from_bytes(decoded.data)
            if svg is None:
                info = info._replace(error="не удалось разобрать SVG", width=0, height=0, pixel_bytes=0)
                decoded = None
            else:
                info = info._replace(width=svg.width, height=svg.height)
                decoded = svg
        if decoded is not None and info.error is None:
            cost = info.pixel_bytes
            if self._decoded_bytes + cost > IMAGE_MEMORY_LIMIT:
                info = info._replace(error="лимит памяти на картинки вкладки", width=0, height=0, pixel_bytes=0)
            else:
                old = self._decoded_images.get(info.url)
                if old is None:
                    self._decoded_bytes += cost
                self._decoded_images[info.url] = decoded
                self._pixmap_cache = OrderedDict((k, v) for k, v in self._pixmap_cache.items() if k[0] != info.url)
                self._pixmap_cache_bytes = sum(k[1] * k[2] * 4 for k in self._pixmap_cache)
        self._page_images[info.url] = info
        self.images_changed.emit()
        if self._dom_root is not None and not self._mutation_timer.isActive():
            self._mutation_timer.start()   # дебаунс: пачка картинок -> одна перераскладка
        self._images_dirty = True

    @property
    def console_log(self) -> list[ConsoleEntry]:
        """Копия console-лога вкладки (старые -> новые) для DevTools."""
        return list(self._console_log)

    def shutdown(self) -> None:
        """Останавливает QTimer JS event loop моста — ДОЛЖЕН вызываться
        перед тем, как эта вкладка перестаёт использоваться (см.
        gui/main_window.py:_on_tab_close_requested). QTabWidget.removeTab()
        сам по себе НЕ уничтожает виджет немедленно (Qt только убирает
        его из UI, объект остаётся жив, пока на него есть ссылки/родитель
        не вызвал deleteLater) — без явной остановки здесь self._js_pump_timer
        продолжил бы вызывать pump_jobs() на уже "закрытой" с точки зрения
        пользователя вкладке до тех пор, пока Python GC/Qt не доберутся до
        реального освобождения объекта, впустую расходуя CPU каждые
        JS_EVENT_LOOP_TICK_MS."""
        self._js_pump_timer.stop()
        if getattr(self, "_web", None) is not None:
            self._web.finalize_storage()
        if self._storage_hub is not None and self._tab_storage is not None:
            self._storage_hub.release(self._tab_storage)   # sessionStorage вкладки уничтожается вместе с ней
            self._tab_storage = None

    def resizeEvent(self, event) -> None:  # noqa: N802 — Qt-контракт
        super().resizeEvent(event)
        # События resize приходят пачками (перетаскивание границы окна), а layout_document не
        # бесплатен — поэтому пересчёт откладывается debounce-таймером (120 мс после последнего
        # события). Ширина реально влияет на результат: разбиение текста на строки и @media.
        if self._dom_root is not None:
            self._relayout_timer.start()

class _StyleEntry(NamedTuple):
    stylesheet: css_parser.Stylesheet
    media: str  # атрибут media у <link>/<style> (унаследован @import'ами) — "" = всегда


def _collect_style_entries(styles, page_url: str, external_styles, warn) -> list[_StyleEntry]:
    """ParsedDocument.styles (<link>/<style> в порядке документа) -> плоский список таблиц В ПОРЯДКЕ
    КАСКАДА. @import'ы идут ПЕРЕД собственными правилами импортирующей таблицы (так в CSS:
    @import обязан стоять в начале, и его правила «раньше»). Циклы и глубина (MAX_IMPORT_DEPTH)
    отсекаются; не загруженные таблицы — предупреждение, не ошибка. Дубликат одного и того же
    импорта в разных местах НЕ схлопывается: порядок влияет на каскад, и повторное
    применение может переопределить промежуточные правила, как в браузере."""
    external = external_styles or {}
    entries: list[_StyleEntry] = []

    def add_external(url: str, media: str, depth: int, chain: frozenset) -> None:
        fetched = external.get(url)
        if fetched is None:
            if media_can_match(media):  # media="print" и т.п. не качаются намеренно — не шумим
                warn(f"Таблица стилей {url} не загружена")
        elif fetched.stylesheet is None:
            warn(f"Не удалось загрузить таблицу стилей {url}: {fetched.error}")
        else:
            add_sheet(fetched.stylesheet, media, depth, chain | {url})

    def add_sheet(sheet: css_parser.Stylesheet, media: str, depth: int, chain: frozenset) -> None:
        for imported in sheet.import_urls:
            if imported in chain:
                continue  # цикл a.css -> b.css -> a.css
            if depth >= MAX_IMPORT_DEPTH:
                warn(f"@import {imported} пропущен: глубина вложенности больше {MAX_IMPORT_DEPTH}")
                continue
            add_external(imported, media, depth + 1, chain)
        entries.append(_StyleEntry(sheet, media))

    for ref in styles:
        if ref.href is None:
            base = ref.base_url or page_url
            try:
                sheet = css_parser.parse_css(ref.text, source_url=None, base_url=base)
            except Exception as exc:  # noqa: BLE001 — кривой <style> не должен ронять страницу
                warn(f"Не удалось разобрать <style>: {type(exc).__name__}: {exc}")
                continue
            add_sheet(sheet, ref.media, 0, frozenset())
        else:
            add_external(ref.href, ref.media, 0, frozenset())
    return entries


def _collect_media_conditions(css_rules, out: dict) -> None:
    for rule in css_rules:
        if isinstance(rule, css_parser.MediaRule):
            out[rule.condition] = None
            _collect_media_conditions(rule.rules, out)


def _append_rules(out: list, css_rules, order: int, width: float, height: float) -> int:
    """Конвертирует CSS-правила в list[cascade.MatchedRule] (cascade.compute_style ожидает именно
    их, а не сырые кортежи). MatchedRule.selector — уже РАЗОБРАННЫЙ ParsedSelector; сырой
    селектор может быть списком через запятую (".a, .b") — каждый получает свой MatchedRule с
    ОДНИМИ и теми же declarations. @media вычисляется против viewport (parser/media.py) и
    раскрывается на месте; @font-face пропускается (регистрация шрифтов вне объёма).
    order — сквозная нумерация source_order ПО ВСЕМ таблицам страницы: раньше она обнулялась на
    каждой таблице, и при нескольких таблицах правило из ПОЗДНЕЙ таблицы с равной специфичностью
    могло проиграть правилу из ранней. Возвращает следующий свободный order."""
    for rule in css_rules:
        if isinstance(rule, css_parser.MediaRule):
            if media_matches(rule.condition, width, height):
                order = _append_rules(out, rule.rules, order, width, height)
            continue
        if not isinstance(rule, css_parser.CSSRule):
            continue  # @font-face и прочее — не простое правило с селектором
        try:
            selectors = cascade.parse_selector_list(rule.selector)
        except Exception:
            continue  # невалидный/неподдерживаемый селектор — пропускаем это правило целиком,
                      # не роняем весь рендер страницы
        for selector in selectors:
            matched = cascade.MatchedRule()
            matched.selector = selector
            matched.declarations = rule.declarations
            matched.specificity = selector.specificity
            matched.source_order = order
            out.append(matched)
        order += 1
    return order


def _build_rules(entries, width: float, height: float) -> list:
    """Все правила страницы для данного viewport в порядке каскада (см. _append_rules)."""
    rules: list = []
    order = 0
    for entry in entries:
        if entry.media and not media_matches(entry.media, width, height):
            continue
        order = _append_rules(rules, entry.stylesheet.rules, order, width, height)
    return rules


def _stylesheet_to_rules(stylesheet: css_parser.Stylesheet, width: float = 1024.0, height: float = 768.0) -> list:
    """Правила одной таблицы (для отладки/тестов); load_html использует _build_rules по всем
    таблицам страницы."""
    return _build_rules([_StyleEntry(stylesheet, "")], width, height)