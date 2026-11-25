"""
parser/xml_rss.py — XML/RSS/Atom-парсинг через lxml + cssselect.

Контракт модуля (см. ARCHITECTURE.md): вход — сырые байты XML/RSS/Atom,
выход — FeedDocument: структурированная лента постов (заголовок, автор,
дата, содержимое, картинка), а не сырое XML-дерево — цель модуля дать
gui/paint то же самое, что дают RSS-читалки (Feedly и т.п.): читаемый
список статей, а не голый XML для ручного обхода.

Почему lxml, а не Lexbor (как в parser/html.py): XML обязан быть
well-formed — никакого восстановления от битой разметки, зато есть
пространства имён (критично для RSS/Atom-расширений: <media:content>,
<dc:creator>) и полноценный XPath. cssselect транслирует CSS-селекторы в
XPath для случаев, когда понадобится доставать произвольные элементы по
CSS-подобному синтаксису (напр. будущие настраиваемые RSS-фильтры) — сам
модуль его использует для добычи <link rel="alternate" type="application/rss+xml">
из HTML (автообнаружение фида на странице, см. discover_feed_links).

Картинки (media:content/enclosure) — модуль только СОБИРАЕТ их URL
(FeedItem.image_url), как и parser/html.py с <img src> — не резолвит и не
декодирует сам (это сделает вызывающий код через network/imageloader.py,
парсер не занимается сетевыми ресурсами, см. ARCHITECTURE.md).
"""

# Vibecoded with Claude Sonnet 5 on High effort, now with Sonnet 5.5 (you)

from __future__ import annotations

from datetime import datetime, timezone
from email.utils import parsedate_to_datetime
from typing import Literal, NamedTuple
from urllib.parse import urljoin

from lxml import etree
import cssselect


_NS = {
    "atom": "http://www.w3.org/2005/Atom",
    "media": "http://search.yahoo.com/mrss/",
    "dc": "http://purl.org/dc/elements/1.1/",
    "content": "http://purl.org/rss/1.0/modules/content/",
}

FeedKind = Literal["rss", "atom", "unknown"]


class FeedItem(NamedTuple):
    title: str
    link: str                    # абсолютный URL самой статьи
    summary: str                 # краткое описание/excerpt
    content_html: str | None     # полный HTML контента, если фид его даёт (Atom <content>,
                                   # RSS <content:encoded>) — None, если фид даёт только summary
    author: str | None
    published_at: datetime | None
    image_url: str | None         # из media:content/enclosure, для network/imageloader.py


class FeedDocument(NamedTuple):
    kind: FeedKind
    title: str                    # заголовок самого фида/блога
    link: str                      # URL сайта фида
    description: str
    items: list[FeedItem]          # посты, в порядке как в самом фиде (обычно новые первыми)


def parse_feed(raw: bytes, *, base_url: str = "") -> FeedDocument:
    """
    base_url — URL, откуда был загружен фид, для резолва относительных
    ссылок внутри item'ов (относительные <link>/media url — редкость, но
    спека их не запрещает).

    Бросает XMLSyntaxError при неразобираемом XML — в отличие от
    parser/html.py (который восстанавливается от чего угодно через
    Lexbor), XML обязан быть well-formed, это часть контракта формата, не
    что-то, что парсер должен молча чинить.
    """
    root = etree.fromstring(raw)

    if root.tag == "rss" or root.tag.endswith("}rss"):
        return _parse_rss(root, base_url)
    if root.tag == f"{{{_NS['atom']}}}feed":
        return _parse_atom(root, base_url)

    # RDF-based RSS 1.0 — редкий, но встречается у части технических блогов
    if root.tag.endswith("}RDF"):
        return _parse_rss(root, base_url)

    raise ValueError(f"unrecognized feed root element: {root.tag!r}")


def _parse_rss(root, base_url: str) -> FeedDocument:
    channel = root.find("channel")
    if channel is None:
        channel = root  # RSS 1.0/RDF иногда без явного <channel> обёртки для верхнего уровня

    feed_title = _text(channel, "title")
    feed_link = urljoin(base_url, _text(channel, "link"))
    feed_description = _text(channel, "description")

    items = []
    for item_el in channel.findall("item") or root.findall(".//item"):
        items.append(_parse_rss_item(item_el, base_url))

    return FeedDocument(kind="rss", title=feed_title, link=feed_link, description=feed_description, items=items)


def _parse_rss_item(item_el, base_url: str) -> FeedItem:
    title = _text(item_el, "title")
    link = urljoin(base_url, _text(item_el, "link"))
    summary = _text(item_el, "description")

    content_encoded = item_el.find("content:encoded", _NS)
    content_html = content_encoded.text if content_encoded is not None else None

    author = _text(item_el, "dc:creator", ns=_NS) or _text(item_el, "author") or None

    pub_date_raw = _text(item_el, "pubDate")
    published_at = _parse_rfc822_date(pub_date_raw) if pub_date_raw else None

    image_url = _extract_rss_image(item_el, base_url)

    return FeedItem(
        title=title, link=link, summary=summary, content_html=content_html,
        author=author, published_at=published_at, image_url=image_url,
    )


def _parse_atom(root, base_url: str) -> FeedDocument:
    feed_title = _text(root, "atom:title", ns=_NS)
    feed_link = _atom_link(root, base_url)
    feed_description = _text(root, "atom:subtitle", ns=_NS)

    items = [_parse_atom_entry(entry_el, base_url) for entry_el in root.findall("atom:entry", _NS)]

    return FeedDocument(kind="atom", title=feed_title, link=feed_link, description=feed_description, items=items)


def _parse_atom_entry(entry_el, base_url: str) -> FeedItem:
    title = _text(entry_el, "atom:title", ns=_NS)
    link = _atom_link(entry_el, base_url)
    summary = _text(entry_el, "atom:summary", ns=_NS)

    content_el = entry_el.find("atom:content", _NS)
    content_html = content_el.text if content_el is not None else None

    author = _text(entry_el, "atom:author/atom:name", ns=_NS) or None

    updated_raw = _text(entry_el, "atom:updated", ns=_NS) or _text(entry_el, "atom:published", ns=_NS)
    published_at = _parse_iso_date(updated_raw) if updated_raw else None

    image_url = _extract_rss_image(entry_el, base_url)  # media:content работает и в Atom-расширениях

    return FeedItem(
        title=title, link=link, summary=summary, content_html=content_html,
        author=author, published_at=published_at, image_url=image_url,
    )


def _atom_link(el, base_url: str) -> str:
    """Atom <link> — это САМОСТОЯТЕЛЬНЫЙ элемент с href-атрибутом (не текстовым
    содержимым, как в RSS), и таких <link> может быть несколько с разными
    rel (alternate/self/enclosure) — берём rel="alternate" (или без rel,
    т.к. alternate — implicit default по спеке Atom), это и есть человеко-читаемая
    страница поста/фида, остальные rel (self и т.п.) не то, что нужно
    показать пользователю."""
    for link_el in el.findall("atom:link", _NS):
        rel = link_el.get("rel", "alternate")
        if rel == "alternate":
            href = link_el.get("href")
            if href:
                return urljoin(base_url, href)
    return base_url


def _extract_rss_image(el, base_url: str) -> str | None:
    """Собирает URL картинки поста из media:content ИЛИ enclosure (type
    начинается с image/) — media:content приоритетнее (это специально
    designed для этого расширение), enclosure — фоллбэк (спека RSS 2.0
    допускает любой enclosure, не только картинки, поэтому проверяем type)."""
    media_content = el.find("media:content", _NS)
    if media_content is not None:
        url = media_content.get("url")
        if url:
            return urljoin(base_url, url)

    media_thumbnail = el.find("media:thumbnail", _NS)
    if media_thumbnail is not None:
        url = media_thumbnail.get("url")
        if url:
            return urljoin(base_url, url)

    for enclosure_el in el.findall("enclosure"):
        enc_type = enclosure_el.get("type", "")
        if enc_type.startswith("image/"):
            url = enclosure_el.get("url")
            if url:
                return urljoin(base_url, url)

    return None


def _text(el, path: str, *, ns: dict | None = None) -> str:
    found = el.find(path, ns) if ns else el.find(path)
    if found is None or found.text is None:
        return ""
    return found.text.strip()


def _parse_rfc822_date(raw: str) -> datetime | None:
    """RSS <pubDate> использует RFC 822 формат (тот же, что HTTP-заголовки
    даты, см. network/http_client.py — но тут через email.utils, не
    собственный парсер: формат совпадает 1-в-1 с email-заголовками, для
    которых stdlib уже даёт готовый корректный парсер)."""
    try:
        return parsedate_to_datetime(raw)
    except (ValueError, TypeError):
        return None


def _parse_iso_date(raw: str) -> datetime | None:
    """Atom <updated>/<published> используют RFC 3339 (ISO 8601 подмножество)."""
    try:
        return datetime.fromisoformat(raw.replace("Z", "+00:00"))
    except ValueError:
        return None


# ------------------------------------------------------------------ #
# Автообнаружение RSS/Atom фида на обычной HTML-странице — через
# cssselect, единственное использование этой зависимости в модуле:
# транслирует CSS-селектор в XPath для lxml.html-дерева (не для XML-фида
# самого по себе — это отдельная операция над уже распарсенной HTML-страницей).
# ------------------------------------------------------------------ #

_FEED_LINK_SELECTOR = 'link[rel="alternate"][type="application/rss+xml"], link[rel="alternate"][type="application/atom+xml"]'


def discover_feed_links(html_raw: bytes, page_url: str) -> list[str]:
    """Ищет <link rel="alternate" type="application/rss+xml|atom+xml"> в
    HTML-странице — стандартный способ, которым сайты объявляют свой RSS/Atom
    фид (то, что современные браузеры без RSS-панели больше не показывают
    явно, но многие блоги/техно-СМИ всё ещё публикуют). Использует lxml.html
    (не Lexbor из parser/html.py — здесь не нужна устойчивость к битому HTML
    ценой производительности на весь документ, это точечный XPath-запрос по
    <head>, а cssselect даёт короткий CSS-синтаксис вместо ручного XPath)."""
    from lxml import html as lxml_html

    translator = cssselect.GenericTranslator()
    xpath = translator.css_to_xpath(_FEED_LINK_SELECTOR)

    tree = lxml_html.fromstring(html_raw)
    urls = []
    for link_el in tree.xpath(xpath):
        href = link_el.get("href")
        if href:
            urls.append(urljoin(page_url, href))
    return urls
