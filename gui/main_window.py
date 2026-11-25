"""gui/main_window.py — каркас Chimera: QMainWindow с тулбаром, вкладками
и статус-баром + qasync-интеграция для async network (network/http_client.py).

Контракт модуля (см. ARCHITECTURE.md): gui/ — единственный модуль, которому
позволено знать про все остальные сразу (network, parser, js, layout, paint,
history). Ничего из них не должно импортировать gui обратно — зависимость
строго однонаправленная.

ОБЪЁМ ЭТОЙ СЕССИИ (см. историю сессии): каркас приложения — окно, тулбар,
вкладки как контейнер, статус-бар, qasync-мост для network. РЕАЛЬНЫЙ
рендер страницы через paint/painter.pyx (DrawCommand -> QPainter),
address_bar.py с автокомплитом из history/, devtools.py, history_panel.py,
bookmarks_panel.py — вне объёма, следующие сессии (см. ARCHITECTURE.md
порядок разработки, пункт 8).

QuickJS EVENT LOOP ИНТЕГРАЦИЯ (QTimer ~16мс тик для JS setTimeout/Promise
microtask queue) СОЗНАТЕЛЬНО ОТЛОЖЕНА — js/engine.pyx пока не реализует
JS_ExecutePendingJob/microtask API (см. историю сессии) — мост нечего
было бы прокручивать. Добавится отдельным шагом, когда в js/ появится
эта поддержка.

GLYPH CACHE: run_app создаёт один paint.glyph_cache.GlyphCache на
процесс (тот же принцип, что text_engine/default_font/HttpClient —
дорогой в создании ресурс, переиспользуемый всеми вкладками) и передаёт
его в каждый TabWidget. См. paint/glyph_cache.py про честный performance
профиль — кэш ускоряет повторное использование уже посчитанного текста
(layout измерение -> paint рендер того же текста, повторная перерисовка
при scroll/resize, общие слова между страницами), поэтому подключен
здесь по умолчанию для всего приложения.
"""

# Vibecoded with Claude Sonnet 5 on High effort, now with Sonnet 5.5 (you)

from __future__ import annotations

import asyncio
import logging
import sys
import time
from collections.abc import Sequence
from pathlib import Path

import qasync
from PySide6.QtCore import Qt, QTimer, Signal, Slot
from PySide6.QtGui import QAction, QKeySequence
from PySide6.QtWidgets import (
    QApplication,
    QMainWindow,
    QStatusBar,
    QTabWidget,
    QToolBar,
    QWidget,
)

from history.db import HistoryStore
from history.bookmarks import BookmarkStore
from network.http_client import HttpClient, Request
from storage.bridge import StorageHub
from storage.indexeddb import IndexedDB
from storage.webstorage import LocalStorage, SessionStorage
from network.resourceloader import RecordingHttpClient
from network.scriptloader import fetch_scripts
from network.styleloader import fetch_stylesheets
from parser import css as css_parser
from parser import html as html_parser
from parser.media import media_can_match
from paint import text as text_module
from paint import glyph_cache as glyph_cache_module
from gui.address_bar import AddressBar
from gui.bookmarks_panel import BookmarksPanel
from gui.devtools import DevToolsTab, build_devtools_url, is_devtools_url, parse_devtools_url
from gui.history_panel import HistoryPanel
from gui.tab_widget import NetworkLogEntry, PageImage, TabWidget
from gui.urlutil import normalize_url

# DEFAULT_FONT_PATH — платформо-зависимый дефолтный системный шрифт (см.
# историю сессии: раньше был жёстко зашит на Windows-путь
# "C:\Windows\Fonts\times.ttf" из предыдущей сессии разработки на
# конкретной Windows-машине — работало ТОЛЬКО там, падало бы при запуске
# на Linux/macOS, где такого пути не существует). Times New Roman
# (times.ttf) — стандартный предустановленный шрифт Windows с самой
# первой версии, гарантированно присутствует; DejaVu Sans — де-факто
# стандартный предустановленный TTF на большинстве Linux-дистрибутивов
# (использовался как тестовый шрифт во всех предыдущих сессиях paint/
# text.pyx/tab_widget.py). Полноценный font matching/fallback (по
# font-family из CSS, с реальным перебором доступных системных шрифтов)
# — вне объёма, будущая задача; здесь только "какой-то валидный шрифт
# гарантированно есть на этой ОС для дефолтного рендера".
if sys.platform == "win32":
    DEFAULT_FONT_PATH = r"C:\Windows\Fonts\times.ttf"
else:
    DEFAULT_FONT_PATH = "/usr/share/fonts/truetype/dejavu/DejaVuSans.ttf"
DEFAULT_FONT_SIZE_PX = 16.0

# Картинки страницы (<img src>) грузятся В ФОНЕ после рендера — в отличие от CSS/JS они не
# блокируют отрисовку. Потолки защищают сеть/CPU/память: декодированные кадры — плоский RGBA.
MAX_PAGE_IMAGES = 48     # сколько различных картинок одной страницы грузим
IMAGE_CONCURRENCY = 6    # сколько одновременно (HttpClient сам ограничивает соединения)


# Дефолтная домашняя страница вкладки. Реальный контент для этого URL
# (вместо пустой TabWidget-заготовки) — вне объёма текущей сессии,
# отдельная задача на будущее (chimera://newtab как настоящая служебная
# страница с быстрыми ссылками и т.п., по аналогии с chimera://devtools
# из ARCHITECTURE.md).
NEW_TAB_URL = "chimera://newtab"


class MainWindow(QMainWindow):
    """Главное окно браузера. Держит по одному экземпляру на приложение:
    HttpClient (сеть, живёт весь сеанс — см. docstring HttpClient про
    переиспользование Multi handle), HistoryStore, BookmarkStore.

    load_requested — сигнал, эмитится при вводе URL в тулбаре (пока
    единственный способ инициировать загрузку — полноценная адресная
    строка с автокомплитом это address_bar.py, следующая сессия).
    """

    load_requested = Signal(str)  # url

    def __init__(
        self,
        http_client: HttpClient,
        history_store: HistoryStore,
        bookmark_store: BookmarkStore,
        text_engine: object,
        default_font: object,
        glyph_cache: object = None,
        parent: QWidget | None = None,
        *,
        load_images: bool = True,
        storage_hub=None,
    ):
        super().__init__(parent)
        self._storage_hub = storage_hub   # storage.bridge.StorageHub или None (тогда без персистентных хранилищ)
        self._http_client = http_client
        self._history_store = history_store
        self._bookmark_store = bookmark_store
        self._text_engine = text_engine
        self._default_font = default_font
        self._glyph_cache = glyph_cache
        self._history_panel: HistoryPanel | None = None
        # Картинки идут через ImageLoader (Pillow, пул декодеров, кэш с лимитом по байтам).
        # RecordingHttpClient запоминает Response, чтобы Network-панель показала статус/размер
        # (сам ImageLoader.load возвращает только DecodedImage/ImageLoadError).
        self._image_recorder: RecordingHttpClient | None = None
        self._image_loader = None
        if load_images:
            try:
                from network.imageloader import ImageLoader  # тянет Pillow — не обязателен для остального
            except ImportError as exc:
                logging.getLogger("chimera").warning("Картинки не будут загружаться: %s", exc)
            else:
                self._image_recorder = RecordingHttpClient(http_client)
                self._image_loader = ImageLoader(self._image_recorder)

        self.setWindowTitle("Chimera")
        self.resize(1280, 800)

        self._build_toolbar()
        self._build_tabs()
        self._build_bookmarks_dock()
        self._build_status_bar()

        self.load_requested.connect(self._on_load_requested)

        # Первая вкладка при старте — та же логика, что "новое окно
        # браузера открывается с одной пустой вкладкой", стандартное
        # поведение любого браузера.
        self.add_new_tab(NEW_TAB_URL)

    # ------------------------------------------------------------------ #
    # Построение UI
    # ------------------------------------------------------------------ #

    def _build_toolbar(self) -> None:
        toolbar = QToolBar("Навигация", self)
        toolbar.setMovable(False)
        self.addToolBar(toolbar)

        self._back_action = QAction("←", self)
        self._back_action.setShortcut(QKeySequence.StandardKey.Back)
        self._back_action.setToolTip("Назад")
        self._back_action.setEnabled(False)  # включится, когда появится реальная история переходов
        toolbar.addAction(self._back_action)

        self._forward_action = QAction("→", self)
        self._forward_action.setShortcut(QKeySequence.StandardKey.Forward)
        self._forward_action.setToolTip("Вперёд")
        self._forward_action.setEnabled(False)
        toolbar.addAction(self._forward_action)

        self._reload_action = QAction("⟳", self)
        self._reload_action.setShortcut(QKeySequence.StandardKey.Refresh)
        self._reload_action.setToolTip("Обновить")
        self._reload_action.triggered.connect(self._on_reload_clicked)
        toolbar.addAction(self._reload_action)

        self._new_tab_action = QAction("+", self)
        self._new_tab_action.setShortcut(QKeySequence.StandardKey.AddTab)
        self._new_tab_action.setToolTip("Новая вкладка")
        self._new_tab_action.triggered.connect(lambda: self.add_new_tab(NEW_TAB_URL))
        toolbar.addAction(self._new_tab_action)

        # AddressBar — автокомплит из history/ + закладок (см.
        # gui/address_bar.py, заменяет временный голый QLineEdit —
        # интерфейс намеренно совместим: text()/setText()/returnPressed,
        # остальной код MainWindow не требует изменений).
        self._address_bar = AddressBar(self._history_store, self._bookmark_store, self)
        self._address_bar.setPlaceholderText("Введите адрес…")
        self._address_bar.returnPressed.connect(self._on_address_bar_enter)
        toolbar.addWidget(self._address_bar)

        self._history_action = QAction("🕐", self)
        self._history_action.setShortcut(QKeySequence("Ctrl+H"))
        self._history_action.setToolTip("История")
        self._history_action.triggered.connect(self._on_history_clicked)
        toolbar.addAction(self._history_action)

        # Bookmarks action создаётся ПОСЛЕ _build_bookmarks_dock (которая
        # вызывается позже в __init__, см. порядок вызовов) — но toggle
        # action на toggleViewAction() самого QDockWidget можно получить
        # только после того, как self._bookmarks_panel существует, а
        # тулбар строится РАНЬШЕ dock widget в текущем порядке __init__.
        # Решение: создаём action здесь как обычный QAction (не через
        # toggleViewAction), связываем с _bookmarks_panel в
        # _build_bookmarks_dock ниже вместо этого.
        self._bookmarks_action = QAction("★", self)
        self._bookmarks_action.setShortcut(QKeySequence("Ctrl+Shift+O"))
        self._bookmarks_action.setToolTip("Закладки")
        self._bookmarks_action.setCheckable(True)
        toolbar.addAction(self._bookmarks_action)

        self._devtools_action = QAction("🛠", self)
        self._devtools_action.setShortcuts([QKeySequence("F12"), QKeySequence("Ctrl+Shift+I")])
        self._devtools_action.setToolTip("Инструменты разработчика (F12)")
        self._devtools_action.triggered.connect(self._on_devtools_clicked)
        toolbar.addAction(self._devtools_action)

    def _build_tabs(self) -> None:
        self._tabs = QTabWidget(self)
        self._tabs.setTabsClosable(True)
        self._tabs.setMovable(True)
        self._tabs.tabCloseRequested.connect(self._on_tab_close_requested)
        self._tabs.currentChanged.connect(self._on_current_tab_changed)
        self.setCentralWidget(self._tabs)

    def _build_bookmarks_dock(self) -> None:
        # QDockWidget создаётся СРАЗУ при старте окна (в отличие от
        # HistoryPanel, которая лениво создаётся при первом клике на
        # действие в тулбаре) — стандартный Qt-паттерн: dock widgets
        # часть постоянной структуры окна (addDockWidget регистрирует
        # его позицию/возможность docking/undocking), просто изначально
        # скрыт через setVisible(False), показывается по клику на action
        # выше (self._bookmarks_action, см. _build_toolbar).
        self._bookmarks_panel = BookmarksPanel(self._bookmark_store, self)
        self._bookmarks_panel.url_activated.connect(self.load_requested.emit)
        self.addDockWidget(Qt.DockWidgetArea.LeftDockWidgetArea, self._bookmarks_panel)
        self._bookmarks_panel.setVisible(False)

        # Двусторонняя синхронизация: клик по action показывает/скрывает
        # dock, а закрытие dock КРЕСТИКОМ (не через action, а через
        # стандартный close-button самого QDockWidget) должно снять
        # checked-состояние с action — иначе после закрытия крестиком
        # action остался бы "нажатым", а сам dock скрытым, что визуально
        # рассинхронизировано и запутывает (следующий клик на "нажатую"
        # кнопку интуитивно ожидался бы как "скрыть", а на деле показал бы).
        self._bookmarks_action.toggled.connect(self._bookmarks_panel.setVisible)
        self._bookmarks_panel.visibilityChanged.connect(self._bookmarks_action.setChecked)

    def _build_status_bar(self) -> None:
        self._status_bar = QStatusBar(self)
        self.setStatusBar(self._status_bar)
        self._status_bar.showMessage("Готово")

    # ------------------------------------------------------------------ #
    # Управление вкладками
    # ------------------------------------------------------------------ #

    def add_new_tab(self, url: str) -> TabWidget:
        content = TabWidget(url, self._text_engine, self._default_font,
                              glyph_cache=self._glyph_cache, parent=self, storage_hub=self._storage_hub)
        content.title_changed.connect(lambda title, c=content: self._on_tab_title_changed(c, title))
        content.navigate_requested.connect(lambda target, c=content: self._on_tab_navigate_requested(c, target))
        content.new_tab_requested.connect(self._on_tab_new_tab_requested)
        content.image_urls_requested.connect(lambda urls, c=content: self._on_image_urls_requested(c, urls))
        content.link_hovered.connect(lambda target, c=content: self._on_tab_link_hovered(c, target))
        # Заголовок вкладки — сам URL, пока title_changed не придёт с
        # реальным <title> страницы (см. _on_tab_title_changed ниже) —
        # для chimera://newtab и других служебных страниц без HTML это
        # так и останется URL, что нормально.
        index = self._tabs.addTab(content, self._short_title(url))
        self._tabs.setCurrentIndex(index)
        return content

    def _on_tab_title_changed(self, content: TabWidget, title: str) -> None:
        index = self._tabs.indexOf(content)
        if index >= 0:
            self._tabs.setTabText(index, self._short_title(title))

    def _short_title(self, url: str, max_len: int = 30) -> str:
        return url if len(url) <= max_len else url[: max_len - 1] + "…"

    @Slot(int)
    def _on_tab_close_requested(self, index: int) -> None:
        # Не даём закрыть последнюю вкладку — иначе окно останется без
        # центрального виджета вообще (стандартное поведение большинства
        # браузеров: закрытие последней вкладки закрывает окно, но это
        # решение — задача main.py/приложения в целом, не этого метода;
        # здесь просто не позволяем дойти до 0 вкладок без явного решения
        # о судьбе окна).
        if self._tabs.count() <= 1:
            self.add_new_tab(NEW_TAB_URL)

        closing_tab = self._tabs.widget(index)
        if isinstance(closing_tab, (TabWidget, DevToolsTab)):
            # См. TabWidget.shutdown() докstring — QTabWidget.removeTab()
            # ниже не уничтожает виджет немедленно, поэтому JS event loop
            # QTimer этой вкладки продолжил бы тикать впустую без явной
            # остановки здесь.
            closing_tab.shutdown()

        self._tabs.removeTab(index)

    @Slot(int)
    def _on_current_tab_changed(self, index: int) -> None:
        if index < 0:
            return
        content = self._tabs.widget(index)
        if isinstance(content, (TabWidget, DevToolsTab)):
            self._address_bar.setText(content.url)

    # ------------------------------------------------------------------ #
    # Навигация / загрузка
    # ------------------------------------------------------------------ #

    @Slot()
    def _on_address_bar_enter(self) -> None:
        typed = self._address_bar.text().strip()
        url = normalize_url(typed)  # example.com -> https://example.com
        if url:
            if url != typed:
                self._address_bar.setText(url)
            self.load_requested.emit(url)

    @Slot()
    def _on_reload_clicked(self) -> None:
        content = self._tabs.currentWidget()
        if isinstance(content, DevToolsTab):
            content.refresh()  # у DevTools «обновить» = новый снимок, не сетевой запрос
        elif isinstance(content, TabWidget):
            self.load_requested.emit(content.url)

    @Slot()
    def _on_history_clicked(self) -> None:
        """Лениво создаёт HistoryPanel при ПЕРВОМ клике (не сразу в
        __init__ — не всякий пользователь вообще откроет историю за
        сеанс, создавать окно заранее означало бы тратить память/CPU на
        то, что может не понадобиться) и переиспользует тот же инстанс
        при последующих кликах (см. HistoryPanel.showEvent, которое само
        перезагружает данные при каждом показе — единственный инстанс,
        не пересоздание, достаточно для актуальности данных)."""
        if self._history_panel is None:
            self._history_panel = HistoryPanel(self._history_store, self)
            self._history_panel.url_activated.connect(self.load_requested.emit)
        self._history_panel.show()
        self._history_panel.raise_()
        self._history_panel.activateWindow()

    @Slot(str)
    def _on_load_requested(self, url: str) -> None:
        """Точка входа для загрузки URL в текущей вкладке. Создаёт
        asyncio-задачу через qasync (см. модульный docstring про
        qasync-интеграцию) — HttpClient.fetch САМ async, здесь просто
        планируем корутину на event loop, которым в этой сессии
        управляет qasync.QEventLoop (см. run_app ниже)."""
        if is_devtools_url(url):
            self._open_devtools_from_url(url)
            return

        content = self._tabs.currentWidget()
        if not isinstance(content, TabWidget):
            # Текущая вкладка — DevTools (нет html-рендера): грузим в новую.
            content = self.add_new_tab(url)

        self._status_bar.showMessage(f"Загрузка {url}…")
        asyncio.ensure_future(self._fetch_and_display(url, content))

    def _on_tab_navigate_requested(self, content: TabWidget, url: str) -> None:
        """JS страницы запросил навигацию (location.href=/assign/replace/reload).
        Грузим в ТУ ЖЕ вкладку, которая запросила — не в текущую: таймер
        фоновой вкладки может сработать, пока открыта другая."""
        self._status_bar.showMessage(f"Загрузка {url}…")
        asyncio.ensure_future(self._fetch_and_display(url, content))

    def _on_tab_new_tab_requested(self, url: str) -> None:
        """Клик по ссылке с Ctrl / средней кнопкой: грузим в НОВОЙ вкладке."""
        content = self.add_new_tab(url)
        self._status_bar.showMessage(f"Загрузка {url}…")
        asyncio.ensure_future(self._fetch_and_display(url, content))

    def _on_tab_link_hovered(self, content: TabWidget, url: str) -> None:
        """Адрес ссылки под курсором — в строку состояния (только для активной вкладки)."""
        if content is self._tabs.currentWidget():
            self._status_bar.showMessage(url if url else "Готово")

    def _report_render_error(self, url: str, exc: Exception) -> None:
        logging.getLogger("chimera").error("Не удалось отобразить %s", url, exc_info=True)
        self._status_bar.showMessage(f"Ошибка отображения {url}: {exc}")

    @staticmethod
    def _log_fetch(content: TabWidget, fetched) -> None:
        """Запись о подресурсе (скрипт/таблица стилей) в Network-панель DevTools вкладки."""
        content.log_network_request(NetworkLogEntry(
            url=fetched.url, method="GET", status=fetched.status, elapsed=fetched.elapsed,
            body_size=fetched.body_size, timestamp=fetched.started_at, error=fetched.error,
        ))

    async def _fetch_page_resources(self, content: TabWidget, parsed) -> tuple[dict, dict]:
        """Параллельно догружает внешние скрипты и таблицы стилей страницы — обе фазы блокируют
        рендер, поэтому ждём их ОДНОВРЕМЕННО (суммарная задержка = самая медленная, а не сумма).
        Возвращает ({url: FetchedScript}, {url: FetchedStylesheet})."""
        scripts = [ref for ref in parsed.scripts
                   if ref.src is not None and html_parser.script_kind(ref.script_type) == "classic"]
        # media="print" и т.п. не качаем (никогда не применятся); media="(max-width: 600px)" качаем:
        # окно можно сузить, и таблица понадобится (TabWidget пересчитает правила при ресайзе).
        style_urls = [ref.href for ref in parsed.styles
                      if ref.href is not None and media_can_match(ref.media)]
        if not scripts and not style_urls:
            return {}, {}
        n_scripts, n_styles = len({r.src for r in scripts}), len(set(style_urls))
        self._status_bar.showMessage(
            "Загрузка ресурсов: " + ", ".join(
                part for part in (f"скриптов {n_scripts}" if n_scripts else "", f"стилей {n_styles}" if n_styles else "") if part
            ) + "…"
        )

        def parse_stylesheet(body: bytes, url: str):
            return css_parser.parse_css(body, source_url=url, base_url=url)

        script_results, style_results = await asyncio.gather(
            fetch_scripts(self._http_client, scripts),
            fetch_stylesheets(self._http_client, style_urls, parse=parse_stylesheet),
        )
        for fetched in (*script_results.values(), *style_results.values()):
            self._log_fetch(content, fetched)

        parts = []
        if script_results:
            failed = sum(1 for f in script_results.values() if f.text is None)
            parts.append(f"Скриптов загружено: {len(script_results) - failed} из {len(script_results)}"
                         + (f", ошибок: {failed}" if failed else ""))
        if style_results:
            failed = sum(1 for f in style_results.values() if f.stylesheet is None)
            parts.append(f"Таблиц стилей загружено: {len(style_results) - failed} из {len(style_results)}"
                         + (f", ошибок: {failed}" if failed else ""))
        self._status_bar.showMessage("; ".join(parts))
        return script_results, style_results

    # ------------------------------------------------------------------ #
    # Картинки (в фоне, после рендера)
    # ------------------------------------------------------------------ #

    def _start_page_images(self, content: TabWidget, parsed, token: int) -> None:
        """Запускает фоновую загрузку <img src> страницы (до MAX_PAGE_IMAGES различных). Рендер
        страницы её НЕ ждёт: картинки не блокируют отрисовку, а layout/paint их пока не рисуют —
        это заготовка (метаданные и сетевые записи уже доступны вкладке/DevTools)."""
        if self._image_loader is None:
            return
        # claim_image_urls отсеивает уже запрошенное: картинки, которые layout нашёл сам
        # (TabWidget.image_urls_requested), второй раз не качаются.
        urls = content.claim_image_urls(list(dict.fromkeys(parsed.image_urls))[:MAX_PAGE_IMAGES])
        if urls:
            asyncio.ensure_future(self._load_page_images(content, urls, token))

    def _on_image_urls_requested(self, content: TabWidget, urls: list) -> None:
        """layout (или JS-изменение DOM) встретил <img> с ещё не загруженным URL."""
        if self._image_loader is not None and urls:
            asyncio.ensure_future(self._load_page_images(content, list(urls), content.navigation_token))

    async def _load_page_images(self, content: TabWidget, urls: list[str], token: int) -> None:
        from network.imageloader import RawSvg  # loader уже создан => Pillow есть, импорт безопасен
        semaphore = asyncio.Semaphore(IMAGE_CONCURRENCY)

        async def load_one(url: str) -> None:
            async with semaphore:
                if not content.is_current_navigation(token):
                    return  # страницу уже сменили — не тратим сеть на её картинки
                started_at = time.time()
                result = await self._image_loader.load(url)
                if not content.is_current_navigation(token) or self._tabs.indexOf(content) < 0:
                    return
                error = getattr(result, "reason", None)
                recorded = self._image_recorder.take(url) if self._image_recorder is not None else None
                if recorded is not None:  # None — ImageLoader отдал картинку из своего кэша: запроса не было
                    content.log_network_request(NetworkLogEntry(
                        url=url, method="GET", status=recorded.status, elapsed=recorded.elapsed,
                        body_size=len(recorded.body), timestamp=started_at,
                        error=error or recorded.error,
                    ))
                if error is not None:
                    info = PageImage(url, error, 0, 0, "", False, 0, 0)
                elif isinstance(result, RawSvg):
                    # SVG: естественный размер определит вкладка (QtSvg) — здесь он ещё неизвестен
                    info = PageImage(url, None, 0, 0, "SVG", False, 1, len(result.data))
                else:
                    info = PageImage(
                        url, None, result.original_size[0], result.original_size[1], result.source_format,
                        result.is_animated, len(result.frames), sum(len(f.rgba) for f in result.frames),
                    )
                content.set_page_image(info, None if error is not None else result)

        try:
            await asyncio.gather(*(load_one(url) for url in urls))
        except Exception:  # noqa: BLE001 — фоновая задача: не должна ронять UI, ошибку — в журнал
            logging.getLogger("chimera").error("Сбой фоновой загрузки картинок", exc_info=True)

    async def _fetch_and_display(self, url: str, content: TabWidget) -> None:
        """Реальный HTTP-запрос через network/http_client.py, за которым
        следует полный рендер через content.load_html (parser -> cascade
        -> наивный layout -> paint -> QPainter, см. gui/tab_widget.py)."""
        token = content.begin_navigation()  # более новая навигация этой вкладки обесценит нашу
        started_at = time.time()
        started_perf = time.perf_counter()
        try:
            response = await self._http_client.fetch(Request(url=url))
        except Exception as exc:  # noqa: BLE001 — сетевые сбои разнообразны
                                     # (DNS, TLS, timeout, ...), а UI должен
                                     # показать хоть что-то вместо падения
                                     # приложения на любой из этих ошибок
            content.log_network_request(NetworkLogEntry(
                url=url, method="GET", status=0,
                elapsed=time.perf_counter() - started_perf, body_size=0,
                timestamp=started_at, error=str(exc),
            ))
            if content.is_current_navigation(token):
                self._status_bar.showMessage(f"Ошибка: {exc}")
            return

        # Лог ведём ЗДЕСЬ, где реально происходит fetch (см. docstring
        # NetworkLogEntry) — и для успешных, и для неудачных ответов.
        content.log_network_request(NetworkLogEntry(
            url=url, method="GET", status=response.status,
            elapsed=response.elapsed, body_size=len(response.body),
            timestamp=started_at, error=response.error,
        ))

        if not content.is_current_navigation(token):
            return  # пока грузился документ, в этой вкладке началась другая навигация

        if response.error:
            self._status_bar.showMessage(f"Ошибка: {response.error}")
            return

        self._status_bar.showMessage(f"Готово ({response.status}) — {len(response.body)} байт")

        # load_html сама парсит/раскладывает/рендерит — единственное, что
        # ей нужно, это сырые байты тела ответа и итоговый URL (после
        # редиректов, для правильного резолва относительных ссылок/
        # <base href> внутри parser.html.parse_html).
        # Внешние <script src>: разбираем документ (один раз — load_html получит parsed) и
        # догружаем скрипты ПАРАЛЛЕЛЬНО до рендера (TabWidget синхронный и сам в сеть не ходит).
        try:
            parsed = html_parser.parse_html(response.body, response.final_url)
        except Exception as exc:  # noqa: BLE001
            self._report_render_error(response.final_url, exc)
            return
        external_scripts, external_styles = await self._fetch_page_resources(content, parsed)
        if self._tabs.indexOf(content) < 0 or not content.is_current_navigation(token):
            return  # вкладку закрыли или в ней началась другая навигация, пока качались скрипты

        # Заголовок вкладки — итоговый URL ДО load_html: если у страницы есть
        # <title>, load_html эмитит title_changed и он перекроет URL. (Раньше
        # присваивание стояло ПОСЛЕ load_html и всегда затирало <title> адресом.)
        index = self._tabs.indexOf(content)
        if index >= 0:
            self._tabs.setTabText(index, self._short_title(response.final_url))

        try:
            content.load_html(response.body, response.final_url, parsed=parsed,
                              external_scripts=external_scripts, external_styles=external_styles)
        except Exception as exc:  # noqa: BLE001 — layout/paint теперь бросают исключения (раньше noexcept глотал)
            self._report_render_error(response.final_url, exc)
            return

        self._history_store.record_visit(response.final_url)
        self._start_page_images(content, parsed, token)  # в фоне, рендер не ждёт

    def open_urls(self, urls: Sequence[str]) -> None:
        """Открывает адреса из командной строки: первый — в стартовой пустой
        вкладке, каждый следующий — в новой; активной остаётся первая.
        Вызывается ПОСЛЕ show() окна (см. run_app): layout страницы берёт
        ширину viewport, а у ещё не показанного окна она не настоящая."""
        if not urls:
            return
        first_index = self._tabs.currentIndex()
        first_url = urls[0]
        self._tabs.setTabText(first_index, self._short_title(first_url))
        self._address_bar.setText(first_url)
        self.load_requested.emit(first_url)  # грузится в текущую (стартовую) вкладку
        for url in urls[1:]:
            content = self.add_new_tab(url)
            self._on_tab_navigate_requested(content, url)
        self._tabs.setCurrentIndex(first_index)
        self._address_bar.setText(first_url)  # setCurrentIndex мог подставить chimera://newtab

    # ------------------------------------------------------------------ #
    # DevTools (chimera://devtools?site=<url>)
    # ------------------------------------------------------------------ #

    @Slot()
    def _on_devtools_clicked(self) -> None:
        content = self._tabs.currentWidget()
        if isinstance(content, DevToolsTab):
            content.refresh()
        elif isinstance(content, TabWidget):
            self.open_devtools_for(content)

    def open_devtools_for(self, source: TabWidget) -> DevToolsTab:
        """Открывает DevTools для вкладки как обычную вкладку; если для
        этого источника DevTools уже открыт — переключается на него и
        обновляет снимок (не плодит дубликаты)."""
        for index in range(self._tabs.count()):
            existing = self._tabs.widget(index)
            if isinstance(existing, DevToolsTab) and existing.source_tab is source:
                existing.refresh()
                self._tabs.setCurrentIndex(index)
                return existing

        devtools = DevToolsTab(source, parent=self)
        index = self._tabs.addTab(devtools, self._short_title(f"DevTools: {source.url}"))
        self._tabs.setCurrentIndex(index)
        return devtools

    def _open_devtools_from_url(self, url: str) -> None:
        site = parse_devtools_url(url)
        if site is None:
            self._status_bar.showMessage(
                f"DevTools: укажите страницу — {build_devtools_url('<url>')}"
            )
            return

        # Предпочитаем текущую вкладку, если она открыта на этом site.
        candidates = [self._tabs.currentWidget()] + [
            self._tabs.widget(i) for i in range(self._tabs.count())
        ]
        for candidate in candidates:
            if isinstance(candidate, TabWidget) and candidate.url == site:
                self.open_devtools_for(candidate)
                return
        self._status_bar.showMessage(f"DevTools: нет открытой вкладки с адресом {site}")

    # ------------------------------------------------------------------ #
    # Завершение работы
    # ------------------------------------------------------------------ #

    def closeEvent(self, event) -> None:  # noqa: N802 — переопределение Qt-метода,
                                             # camelCase обязателен по контракту Qt
        # Останавливаем JS event loop QTimer каждой ещё открытой вкладки
        # (см. TabWidget.shutdown() докstring) — при закрытии ВСЕГО окна
        # ни одна вкладка не проходит через _on_tab_close_requested по
        # отдельности, так что без этого цикла все их таймеры продолжили
        # бы тикать впустую до сборки мусора процесса.
        for i in range(self._tabs.count()):
            tab = self._tabs.widget(i)
            if isinstance(tab, (TabWidget, DevToolsTab)):
                tab.shutdown()

        if self._image_loader is not None:
            self._image_loader.close()  # останавливает пул декодеров
        self._http_client.close()
        self._history_store.close()
        self._bookmark_store.close()
        if self._glyph_cache is not None:
            self._glyph_cache.close()
        if self._storage_hub is not None:
            self._storage_hub.close()   # закрывает sqlite localStorage и IndexedDB
        if self._history_panel is not None:
            self._history_panel.close()
        super().closeEvent(event)


def _open_storage_hub(local_db_path, indexeddb_db_path):
    """StorageHub для localStorage/sessionStorage/IndexedDB. Каждое хранилище включается только если
    передан путь к его базе; любая ошибка открытия базы отключает хранилище (в журнал), но не браузер."""
    if local_db_path is None and indexeddb_db_path is None:
        return None
    log = logging.getLogger("chimera")
    local = idb = None
    try:
        if local_db_path is not None:
            local = LocalStorage(local_db_path)
        if indexeddb_db_path is not None:
            idb = IndexedDB(indexeddb_db_path)
    except Exception:  # noqa: BLE001
        log.exception("Хранилища страниц (localStorage/IndexedDB) отключены: не удалось открыть базу")
        return None
    return StorageHub(local, SessionStorage(), idb)


def run_app(
    history_db_path: str | Path = "chimera_history.sqlite3",
    bookmarks_db_path: str | Path = "chimera_bookmarks.sqlite3",
    glyph_cache_db_path: str | Path = "chimera_glyph_cache.sqlite3",
    start_urls: Sequence[str] = (),
    qt_args: Sequence[str] | None = None,
    load_images: bool = True,
    local_storage_db_path: str | Path | None = None,
    indexeddb_db_path: str | Path | None = None,
) -> int:
    """Точка входа приложения — создаёт QApplication, интегрирует asyncio
    event loop через qasync (см. модульный docstring), инициализирует
    HttpClient/HistoryStore/BookmarkStore/GlyphCache один раз на весь
    сеанс (см. docstring HttpClient/HistoryStore про то, почему их нельзя
    создавать заново на каждый запрос/вкладку — тот же принцип
    распространяется и на GlyphCache), и запускает главный цикл.

    history_db_path, bookmarks_db_path, glyph_cache_db_path — ТРИ РАЗНЫХ
    файла по умолчанию (history/db.py, history/bookmarks.py,
    paint/glyph_cache.py используют разные дефолтные имена файлов сами
    по себе, т.к. это независимые sqlite3-базы с разными схемами — см.
    историю сессии: раньше здесь была ошибка, где один и тот же путь
    передавался в HistoryStore И BookmarkStore одновременно).

    start_urls — уже НОРМАЛИЗОВАННЫЕ адреса (gui.urlutil.normalize_url) для
    открытия при старте; пусто -> одна пустая вкладка. qt_args — аргументы
    для QApplication БЕЗ argv[0] (main.py отдаёт сюда незнакомые ему
    однодефисные опции Qt); None -> sys.argv[1:], как было раньше.
    Вызывается из main.py (см. ARCHITECTURE.md: main.py — единственная
    точка входа, создающая QApplication и MainWindow из gui/)."""
    app = QApplication([sys.argv[0], *(sys.argv[1:] if qt_args is None else qt_args)])
    app.setApplicationName("Chimera")

    # qasync.QEventLoop делает asyncio event loop и Qt event loop ОДНИМ —
    # после этого asyncio.ensure_future/await работают внутри Qt-приложения
    # без отдельного треда или ручной прокрутки loop.run_until_complete
    # в QTimer (тот класс ручного моста, который мы сознательно выбрали
    # НЕ писать для сети — см. историю сессии: для сети предпочли готовую
    # библиотеку qasync, а не свой мост, в отличие от решения по будущей
    # QuickJS-интеграции, где выбран именно свой QTimer-мост).
    loop = qasync.QEventLoop(app)
    asyncio.set_event_loop(loop)
    # Исключения в фоновых задачах (напр. упавший _fetch_and_display) — в журнал,
    # а не «Task exception was never retrieved» в терминал, которого может не быть.
    loop.set_exception_handler(
        lambda _loop, context: logging.getLogger("chimera").error(
            "asyncio: %s", context.get("message"), exc_info=context.get("exception"))
    )

    http_client = HttpClient()
    history_store = HistoryStore(history_db_path)
    bookmark_store = BookmarkStore(bookmarks_db_path)
    glyph_cache = glyph_cache_module.GlyphCache(glyph_cache_db_path)
    storage_hub = _open_storage_hub(local_storage_db_path, indexeddb_db_path)

    # text_engine/default_font — один на весь процесс, не на вкладку/
    # страницу (см. docstring paint/text.pyx про FT_Library lifecycle;
    # тот же принцип, что и у HttpClient выше). DEFAULT_FONT_PATH — по
    # соглашению этой сессии зашит на системный DejaVu Sans (см. также
    # gui/tab_widget.py, где то же значение продублировано как дефолт
    # для сценариев, где TabWidget создаётся не через run_app — прямое
    # использование в тестах). Настоящий font matching/fallback (разные
    # шрифты для разных font-family/скриптов) — вне объёма, будущая сессия.
    #
    # load_font_cached (НЕ text_module.load_font напрямую) — ОБЯЗАТЕЛЬНО,
    # раз default_font дальше передаётся в MainWindow/TabWidget вместе с
    # glyph_cache: GlyphCache.shape_and_rasterize_cached ожидает
    # CachedFont (с font_path/font_size_px атрибутами), не сырой объект
    # paint.text.load_font (см. paint/glyph_cache.py и предупреждения в
    # layout/box.pyx:layout_document/paint/painter.pyx:paint_box_tree про
    # это же требование).
    text_engine = text_module.init_text_engine()
    default_font = glyph_cache_module.load_font_cached(text_engine, DEFAULT_FONT_PATH, DEFAULT_FONT_SIZE_PX)

    window = MainWindow(http_client, history_store, bookmark_store, text_engine, default_font, glyph_cache,
                        load_images=load_images, storage_hub=storage_hub)
    window.show()
    if start_urls:
        # singleShot(0): открываем, когда уже крутится event loop и окно показано.
        QTimer.singleShot(0, lambda: window.open_urls(list(start_urls)))

    with loop:
        return loop.run_forever()


if __name__ == "__main__":
    sys.exit(run_app())
