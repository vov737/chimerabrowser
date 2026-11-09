"""
parser/html.py — HTML-парсинг через selectolax.lexbor (движок Lexbor).

Контракт модуля (см. ARCHITECTURE.md): вход — сырые байты HTML, выход —
ParsedDocument с деревом узлов и списком URL внешних ресурсов, которые нужно
догрузить через network (стили, поначалу без картинок — картинки достаёт
из DOM уже вызывающий код на этапе построения render-дерева, это не забота
парсера). Parser НЕ резолвит внешние ресурсы сам — только собирает список.

Почему Lexbor, а не lxml.html или html.parser из stdlib: HTML5 parsing
algorithm (спецификация WHATWG) требует конкретных правил восстановления от
некорректной разметки — незакрытые теги, неправильная вложенность,
отсутствующие кавычки в атрибутах. Lexbor реализует этот алгоритм и
работает на C, что критично для больших страниц. lxml.html восстанавливается
иначе (через libxml2's HTML parser, который старее и менее строго следует
современной спецификации) — оставлен для XML/RSS в отдельном модуле, где
формат в принципе другой (см. ARCHITECTURE.md, раздел про два движка).
"""

# Vibecoded with Claude Sonnet 5 on High effort, now with Sonnet 5.5 (you)

from __future__ import annotations

from urllib.parse import urljoin
from typing import NamedTuple

from selectolax.lexbor import LexborHTMLParser, LexborNode


class DOMNode(NamedTuple):
    """Лёгкая проекция LexborNode в независимую структуру.

    node_id — стабильный идентификатор узла в пределах документа. Заложен
    специально под будущий переход на Cython DOM L0/1/2 (см. ARCHITECTURE.md):
    когда DOM станет мутable C-структурой с поддержкой JS-мутаций через
    QuickJS-NG, layout и остальные потребители будут ссылаться на узлы по
    этому id, а не пересобирать дерево при каждой мутации.
    """
    node_id: int
    tag: str
    attrs: dict[str, str]
    text: str | None          # непосредственный текст узла (без учёта детей), None для не-текстовых без контента
    children: list["DOMNode"]


class ScriptRef(NamedTuple):
    """Один <script> из документа, в ПОРЯДКЕ появления (ParsedDocument.scripts).
    Объединяет inline и внешние: порядок выполнения classic-скриптов определяется
    позицией в документе независимо от того, есть ли у тега src."""

    src: str | None        # абсолютный URL (с учётом <base href>) или None для inline-скрипта
    text: str              # текст inline-скрипта; для внешнего — ""
    script_type: str       # атрибут type в нижнем регистре без пробелов ("" если не задан)
    is_async: bool         # атрибут async (учитывается только у внешних)
    is_defer: bool         # атрибут defer (только у внешних; async перекрывает defer)
    nomodule: bool         # атрибут nomodule
    charset: str | None    # атрибут charset (кодировка внешнего файла)
    index: int             # порядковый номер <script> в документе (для сообщений/отладки)


class StyleRef(NamedTuple):
    """Один источник стилей из документа, в ПОРЯДКЕ появления (ParsedDocument.styles):
    внешняя таблица (<link rel=stylesheet>) или <style>. Порядок важен для каскада —
    при равной специфичности побеждает правило, которое в документе ПОЗЖЕ, поэтому
    <link> и <style> нельзя держать в двух раздельных списках (stylesheet_urls/
    inline_stylesheets), как было раньше."""

    href: str | None   # абсолютный URL внешней таблицы (с учётом <base href>) или None для <style>
    text: str          # текст <style>; для внешней таблицы — ""
    media: str         # атрибут media ("" = для всех; вычисляется parser/media.py)
    index: int         # порядковый номер <link>/<style> в документе (для сообщений/отладки)
    base_url: str = ""  # документный base (<base href> или URL страницы): от него резолвятся
                        # относительные @import и url() внутри <style>


# MIME-типы, при которых <script> — исполняемый classic JavaScript (список из HTML Standard,
# "JavaScript MIME type essence match"). Пустой/отсутствующий type — тоже classic.
_JS_MIME_TYPES = frozenset({
    "application/ecmascript", "application/javascript", "application/x-ecmascript",
    "application/x-javascript", "text/ecmascript", "text/javascript", "text/javascript1.0",
    "text/javascript1.1", "text/javascript1.2", "text/javascript1.3", "text/javascript1.4",
    "text/javascript1.5", "text/jscript", "text/livescript", "text/x-ecmascript", "text/x-javascript",
})


def script_kind(script_type: str) -> str:
    """'classic' — выполнить как обычный скрипт; 'module' — type=module (полноценные ES-модули
    с import/export Chimera пока НЕ поддерживает — вызывающий код пропускает их с предупреждением,
    а <script nomodule>-запасной вариант выполняется); 'data' — блок данных, НЕ исполняется
    (application/json, application/ld+json, importmap, text/template и т.п.)."""
    kind = script_type.strip().lower().split(";")[0].strip()
    if not kind or kind in _JS_MIME_TYPES:
        return "classic"
    if kind == "module":
        return "module"
    return "data"


class ParsedDocument(NamedTuple):
    root: DOMNode
    title: str
    base_url: str              # эффективный base URL с учётом <base href>, для резолва относительных ссылок
    stylesheet_urls: list[str]  # абсолютные URL из <link rel=stylesheet>, для догрузки через network
    inline_stylesheets: list[str]  # сырой CSS-текст из <style> тегов, уже готовый для parser/css.py
    inline_scripts: list[str]  # сырой JS-текст из <script> тегов БЕЗ атрибута src (инлайновые
                                  # скрипты) — внешние скрипты (<script src=...>) НЕ резолвятся
                                  # здесь — их URL и порядок среди inline-скриптов см. в scripts (ScriptRef);
                                  # parser не резолвит сетевые ресурсы сам, только собирает
                                  # список того, что нужно загрузить
    image_urls: list[str]      # абсолютные URL из <img src>, для network/imageloader.py
    styles: tuple = ()         # tuple[StyleRef, ...] — <link rel=stylesheet> и <style> в порядке
                               # документа (источник правды для каскада; stylesheet_urls и
                               # inline_stylesheets выше оставлены для совместимости)
    scripts: tuple = ()        # tuple[ScriptRef, ...] — ВСЕ <script> (inline и внешние) в порядке
                               # документа; именно по нему TabWidget выполняет скрипты и
                               # main_window решает, какие внешние файлы догружать
                               # (network/scriptloader.py). inline_scripts выше оставлен для
                               # совместимости и содержит только текст inline-скриптов.


def parse_html(raw: bytes | str, page_url: str) -> ParsedDocument:
    """
    page_url — URL, с которого была загружена страница (нужен для резолва
    относительных ссылок, если <base> отсутствует).
    """
    tree = LexborHTMLParser(raw)

    base_url = _resolve_base_url(tree, page_url)

    title_node = tree.css_first("title")
    title = title_node.text(strip=True) if title_node is not None else ""

    stylesheet_urls = _extract_stylesheet_urls(tree, base_url)
    inline_stylesheets = _extract_inline_stylesheets(tree)
    inline_scripts = _extract_inline_scripts(tree)
    scripts = _extract_scripts(tree, base_url)
    styles = _extract_styles(tree, base_url)
    image_urls = _extract_image_urls(tree, base_url)

    node_id_counter = _Counter()
    root_lexbor = tree.root if tree.root is not None else tree.html
    root = _convert_node(root_lexbor, node_id_counter) if root_lexbor is not None else _empty_node(node_id_counter)

    return ParsedDocument(
        root=root,
        title=title,
        base_url=base_url,
        stylesheet_urls=stylesheet_urls,
        inline_stylesheets=inline_stylesheets,
        inline_scripts=inline_scripts,
        image_urls=image_urls,
        scripts=scripts,
        styles=styles,
    )


class _Counter:
    """Простой инкрементный счётчик для node_id — свой объект вместо
    itertools.count(), чтобы не тащить лишний импорт ради одной вещи."""
    __slots__ = ("value",)

    def __init__(self) -> None:
        self.value = 0

    def next(self) -> int:
        self.value += 1
        return self.value


def _empty_node(counter: _Counter) -> DOMNode:
    return DOMNode(node_id=counter.next(), tag="html", attrs={}, text=None, children=[])


def _convert_node(node: LexborNode, counter: _Counter) -> DOMNode:
    """Рекурсивно строит независимое DOMNode-дерево поверх LexborNode.

    Копирование в отдельную структуру (а не хранение LexborNode напрямую в
    контракте) намеренное: LexborNode привязан к времени жизни родительского
    LexborHTMLParser/буфера памяти в C, а ParsedDocument по контракту должен
    спокойно жить и передаваться между модулями (network -> parser -> layout)
    без риска use-after-free, если C-парсер решит освободить буфер.
    """
    node_id = counter.next()
    tag = node.tag or ""
    attrs = {k: (v if v is not None else "") for k, v in (node.attributes or {}).items()}

    # text=None означает "нет непосредственного текстового содержимого у
    # этого узла" (типично для контейнерных тегов вроде div/section) —
    # отличается от text="" (тег есть, но текст внутри пустая строка).
    own_text = node.text(deep=False, strip=False) if tag not in ("script", "style") else ""
    text = own_text if own_text else None

    children = [_convert_node(child, counter) for child in node.iter() if child.tag is not None]

    return DOMNode(node_id=node_id, tag=tag, attrs=attrs, text=text, children=children)


def _resolve_base_url(tree: LexborHTMLParser, page_url: str) -> str:
    base_node = tree.css_first("base[href]")
    if base_node is not None:
        href = base_node.attributes.get("href")
        if href:
            # <base href> сам может быть относительным (редко, но допустимо
            # по спеке) — резолвим его тоже относительно исходного page_url.
            return urljoin(page_url, href)
    return page_url


def _extract_stylesheet_urls(tree: LexborHTMLParser, base_url: str) -> list[str]:
    urls = []
    for link in tree.css('link[rel="stylesheet"]'):
        href = link.attributes.get("href")
        if href:
            urls.append(urljoin(base_url, href))
    return urls


def _extract_inline_stylesheets(tree: LexborHTMLParser) -> list[str]:
    return [style.text(strip=False) for style in tree.css("style") if style.text(strip=False)]


def _extract_inline_scripts(tree: LexborHTMLParser) -> list[str]:
    """Собирает текст ИНЛАЙНОВЫХ <script> тегов (без атрибута src) — тот
    же принцип, что _extract_inline_stylesheets, но с дополнительным
    фильтром на src: <script src="..."> и <script>код</script> — два
    принципиально разных случая (внешний файл для догрузки vs код уже
    здесь), в отличие от <style>, у которого атрибута-аналога src не
    бывает вообще. type="module"/type="text/javascript" и т.п. атрибуты
    НЕ фильтруются (полноценная поддержка module scripts — с их особой
    семантикой top-level await, статических import/export — вне объёма;
    выполняются как обычный classic script, что может дать неверный
    результат для реального ESM-кода, но не падает)."""
    result = []
    for script in tree.css("script"):
        if script.attributes.get("src") is not None:
            continue  # внешний скрипт — не наша забота здесь (см. docstring
                        # inline_scripts в ParsedDocument про script_urls
                        # как будущее расширение)
        text = script.text(strip=False)
        if text:
            result.append(text)
    return result


def _in_inert_container(script: LexborNode) -> bool:
    """<script> внутри <noscript> (парсер выполняется без scripting) или <template>
    браузером НЕ исполняется — пропускаем, иначе мы выполнили бы лишнее.
    ОГРАНИЧЕНИЕ: <script> внутри <noscript> в <head> по алгоритму HTML5 (scripting
    выключен, как у lexbor) закрывает noscript ДО себя и становится обычным
    потомком head — отличить такой тег от настоящего нельзя; в <body> работает."""
    parent = script.parent
    while parent is not None:
        if parent.tag in ("noscript", "template"):
            return True
        parent = parent.parent
    return False


def _extract_scripts(tree: LexborHTMLParser, base_url: str) -> tuple:
    """Все исполняемые кандидаты <script> в порядке документа (inline и src вперемешку)."""
    result = []
    for index, script in enumerate(tree.css("script")):
        if _in_inert_container(script):
            continue
        attrs = script.attributes
        src_attr = attrs.get("src")
        src = urljoin(base_url, src_attr.strip()) if src_attr and src_attr.strip() else None
        text = "" if src is not None else script.text(strip=False)
        if src is None and not text.strip():
            continue  # пустой inline-скрипт (и <script src=""> без текста) — делать нечего
        result.append(ScriptRef(
            src=src,
            text=text,
            script_type=(attrs.get("type") or "").strip().lower(),
            is_async="async" in attrs,
            is_defer="defer" in attrs,
            nomodule="nomodule" in attrs,
            charset=(attrs.get("charset") or "").strip() or None,
            index=index,
        ))
    return tuple(result)


def _extract_styles(tree: LexborHTMLParser, base_url: str) -> tuple:
    """<link rel=stylesheet> и <style> в порядке документа. Не применяются (как в браузерах):
    rel=alternate stylesheet, атрибут disabled, type не text/css, содержимое <noscript>/
    <template>, пустые <style> и <link> без href. rel=preload/prefetch — НЕ стили (приём
    «асинхронный CSS» через onload="this.rel='stylesheet'" требует JS-события, которых у
    <link> у нас нет)."""
    result = []
    for index, node in enumerate(tree.css("link, style")):
        if _in_inert_container(node):
            continue
        attrs = node.attributes
        if (attrs.get("type") or "").strip().lower() not in ("", "text/css"):
            continue
        media = (attrs.get("media") or "").strip()
        if node.tag == "style":
            text = node.text(strip=False)
            if text.strip():
                result.append(StyleRef(href=None, text=text, media=media, index=index, base_url=base_url))
            continue
        rel = (attrs.get("rel") or "").lower().split()
        if "stylesheet" not in rel or "alternate" in rel or "disabled" in attrs:
            continue
        href = (attrs.get("href") or "").strip()
        if href:
            result.append(StyleRef(href=urljoin(base_url, href), text="", media=media, index=index, base_url=base_url))
    return tuple(result)


def _extract_image_urls(tree: LexborHTMLParser, base_url: str) -> list[str]:
    urls = []
    for img in tree.css("img[src]"):
        src = img.attributes.get("src")
        if src:
            urls.append(urljoin(base_url, src))
    return urls
