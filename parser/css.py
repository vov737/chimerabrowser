"""
parser/css.py — CSS-парсинг через tinycss2.

Контракт модуля (см. ARCHITECTURE.md): вход — сырые байты/строка CSS, выход —
Stylesheet со списком CSSRule (сырой селектор + declarations), БЕЗ matching
и БЕЗ каскада — вычисление, какое правило к какому DOM-узлу применяется, это
задача будущего layout-модуля. Здесь только: распарсить синтаксис CSS в
структурированные правила и посчитать specificity селектора (это чисто
синтаксическая операция над самим селектором, не требует DOM — поэтому
уместно сделать её тут, а не заставлять layout параллельно знать про формат
селекторов).

@media-правила сохраняются как условие + вложенный список правил (рекурсивно),
а не разворачиваются в плоский список — какие @media активны, зависит от
текущего viewport, а это состояние знает только layout/UI, не parser.

@import url(...) не резолвится тут — как и <link rel=stylesheet> в html.py,
parser только извлекает абсолютные URL для догрузки через network; сам факт
"это @import" отражён отдельным списком, чтобы вызывающий код мог обработать
рекурсивную догрузку стилей (@import может ссылаться на файл с ещё одним
@import) без того, чтобы parser знал о network вообще.

Дополнительно используется tinycss2.ast напрямую (не только высокоуровневые
parse_stylesheet/parse_declaration_list):
  - tinycss2.parse_stylesheet_bytes — для raw: bytes определяет кодировку
    по алгоритму CSS Syntax Module Level 3 (BOM -> @charset -> UTF-8
    fallback), а не наивный .decode('utf-8'), который сломался бы на
    страницах в cp1251/latin-1.
  - DimensionToken/NumberToken/PercentageToken/HashToken/URLToken/
    StringToken/IdentToken/FunctionBlock — для типизации значения каждой
    декларации (CSSValue.kind), чтобы layout-модуль получал сразу
    структурированное значение (число+единица) вместо строки "14px",
    которую пришлось бы парсить заново своим regex.
  - parse_declaration_list также переиспользуется для inline style="..."
    HTML-атрибутов через отдельную публичную parse_inline_style().
"""

# Vibecoded with Claude Sonnet 5 on High effort, now with Sonnet 5.5 (you)

from __future__ import annotations

import re
from urllib.parse import urljoin
from typing import Literal, NamedTuple

import tinycss2
import tinycss2.ast as ast
from tinycss2 import color4


class CSSValue(NamedTuple):
    """Типизированное значение декларации — построено поверх токенов
    tinycss2.ast (DimensionToken/NumberToken/PercentageToken/HashToken/
    URLToken), чтобы layout-модуль не парсил строку "14px" заново через
    собственный regex. raw хранит полную сериализованную строку значения
    для составных значений (напр. margin: 0 auto 5% 10px — несколько
    компонентов сразу), для которых типизация одним kind неприменима.

    kind='mixed' означает "значение состоит из нескольких разнотипных
    токенов, используйте raw и разбирайте вручную" — типичный случай для
    shorthand-свойств (margin, padding, background, font).
    """
    raw: str                          # полная сериализованная строка, всегда доступна
    kind: Literal["dimension", "number", "percentage", "color", "url", "keyword", "string", "mixed"]
    number: float | None = None       # для dimension/number/percentage
    unit: str | None = None           # для dimension, напр. "px", "em", "%"(нет, % отдельный kind)


class CSSDeclaration(NamedTuple):
    name: str
    value: str          # сериализованная строка — оставлена для обратной совместимости и простых случаев
    important: bool
    typed_value: CSSValue  # структурированная версия того же значения


class CSSRule(NamedTuple):
    selector: str                    # сырой селектор, напр. ".foo, .bar > span" — МОЖЕТ быть
                                        # grouped selector list через запятую; specificity для
                                        # НЕГО НЕ считается здесь (см. историю сессии: раньше
                                        # было единое specificity на весь текст селектора, что
                                        # семантически неверно для группы — ".foo, #bar" должно
                                        # давать РАЗНУЮ specificity для каждой ветки, не одно
                                        # число на двоих). Разбор на отдельные селекторы и расчёт
                                        # specificity ДЛЯ КАЖДОГО — задача вызывающего кода через
                                        # layout.cascade.parse_selector_list(rule.selector), см.
                                        # gui/tab_widget.py:_stylesheet_to_rules за примером.
    declarations: list[CSSDeclaration]


class MediaRule(NamedTuple):
    condition: str                   # сырое media-условие, напр. "(max-width: 600px)"
    rules: list["CSSRule | MediaRule"]  # вложенные правила; @media может содержать другие @media


class FontFaceRule(NamedTuple):
    declarations: list[CSSDeclaration]  # содержит font-family, src, font-weight и т.д.


class Stylesheet(NamedTuple):
    rules: list["CSSRule | MediaRule | FontFaceRule"]
    import_urls: list[str]           # абсолютные URL из @import, для догрузки через network
    source_url: str | None           # None для inline <style>


def parse_css(raw: bytes | str, *, source_url: str | None = None, base_url: str | None = None) -> Stylesheet:
    """
    base_url нужен для резолва относительных @import url(...) в абсолютные —
    по умолчанию равен source_url (стили импортируют друг друга относительно
    своего же расположения), но может быть передан отдельно для inline
    <style> (там относительные URL резолвятся от URL страницы, не от "себя").

    Для raw: bytes используется tinycss2.parse_stylesheet_bytes, которая
    определяет кодировку по алгоритму спеки CSS Syntax Module Level 3
    (§ 3.2 "Determine the fallback encoding"): BOM -> @charset в первых
    байтах -> HTTP Content-Type charset -> UTF-8 fallback. Ручной
    raw.decode('utf-8') сломался бы на страницах в других кодировках
    (cp1251, latin-1) — не такая уж редкость для старых/региональных сайтов.
    """
    effective_base = base_url if base_url is not None else (source_url or "")

    if isinstance(raw, bytes):
        parsed_rules, _encoding = tinycss2.parse_stylesheet_bytes(
            raw, skip_comments=True
        )
        # parse_stylesheet_bytes не принимает skip_whitespace, поэтому
        # whitespace-узлы верхнего уровня отфильтровываем вручную.
        parsed_rules = [r for r in parsed_rules if r.type != "whitespace"]
    else:
        parsed_rules = tinycss2.parse_stylesheet(raw, skip_comments=True, skip_whitespace=True)

    rules: list = []
    import_urls: list[str] = []

    for rule in parsed_rules:
        if rule.type == "qualified-rule":
            rules.append(_convert_qualified_rule(rule))
        elif rule.type == "at-rule":
            converted = _convert_at_rule(rule, effective_base, import_urls)
            if converted is not None:
                rules.append(converted)
        # rule.type == 'error' — синтаксическая ошибка в конкретном правиле;
        # tinycss2 по спеке CSS обязан просто игнорировать некорректное
        # правило и продолжить парсинг остальных (error recovery — часть
        # самого CSS-синтаксиса, не баг парсера), поэтому здесь намеренно
        # ничего не делаем и не прерываем разбор остальных правил.

    return Stylesheet(rules=rules, import_urls=import_urls, source_url=source_url)


def parse_inline_style(raw: str) -> list[CSSDeclaration]:
    """Парсит содержимое HTML-атрибута style="..." — синтаксически это
    просто список деклараций без селектора и без блока { }, поэтому
    отдельная функция поверх tinycss2.parse_declaration_list, а не
    parse_stylesheet (тот ожидает qualified-rule/at-rule верхнего уровня,
    inline style — не то и не другое)."""
    return _parse_declarations(raw)


def _convert_qualified_rule(rule) -> CSSRule:
    selector = tinycss2.serialize(rule.prelude).strip()
    declarations = _parse_declarations(rule.content)
    return CSSRule(selector=selector, declarations=declarations)


def _convert_at_rule(rule, base_url: str, import_urls: list[str]):
    keyword = (rule.at_keyword or "").lower()

    if keyword == "import":
        url = _extract_import_url(rule.prelude)
        if url:
            import_urls.append(urljoin(base_url, url))
        return None  # @import сам по себе не правило со стилями — не добавляем в rules

    if keyword == "media":
        condition = tinycss2.serialize(rule.prelude).strip()
        if rule.content is None:
            return MediaRule(condition=condition, rules=[])
        nested_raw = tinycss2.serialize(rule.content)
        nested_stylesheet = parse_css(nested_raw, source_url=None, base_url=base_url)
        # import_urls вложенного @media стилей поднимаем на верхний уровень —
        # редкий кейс (@import внутри @media технически невалиден по спеке,
        # но некоторые препроцессоры такое генерируют), лучше не терять их молча.
        import_urls.extend(nested_stylesheet.import_urls)
        return MediaRule(condition=condition, rules=nested_stylesheet.rules)

    if keyword == "font-face":
        declarations = _parse_declarations(rule.content) if rule.content else []
        return FontFaceRule(declarations=declarations)

    # Другие at-rules (@keyframes, @supports, @page, ...) — пока не нужны
    # этой сессии (см. ARCHITECTURE.md, roadmap). Не роняем парсинг молча
    # отбрасываем неизвестное, чтобы не блокировать остальной CSS.
    return None


def _parse_declarations(content) -> list[CSSDeclaration]:
    if content is None:
        return []
    declarations = tinycss2.parse_declaration_list(content, skip_comments=True, skip_whitespace=True)
    result = []
    for decl in declarations:
        if decl.type == "declaration":
            value_str = tinycss2.serialize(decl.value).strip()
            name = decl.lower_name
            if name in _COLOR_PROPERTIES:
                # Цвет приводим к каноническому #rrggbbaa (painter понимает только его,
                # 17 базовых имён и rgb()). Нераспознанное значение по CSS — невалидная
                # декларация и ОТБРАСЫВАЕТСЯ (раньше painter красил её в чёрный -> чёрные страницы).
                value_str = normalize_color(value_str)
                if value_str is None:
                    continue
            elif name == "background":
                bg = _background_color_from_shorthand(decl.value)
                if bg is not None:
                    result.append(CSSDeclaration(
                        name="background-color", value=bg, important=decl.important,
                        typed_value=CSSValue(raw=bg, kind="color")))
                continue  # саму shorthand cascade не понимает — longhand уже добавлен
            typed_value = _classify_value(decl.value, value_str)
            result.append(CSSDeclaration(
                name=name, value=value_str, important=decl.important, typed_value=typed_value
            ))
        # decl.type == 'error' — та же логика error recovery, что и для
        # qualified-rule выше: одна битая декларация не должна ронять
        # разбор остальных объявлений в этом же правиле.
    return result


_COLOR_PROPERTIES = frozenset({"color", "background-color"})


def normalize_color(raw: str) -> str | None:
    """CSS-цвет -> '#rrggbbaa'. Поддержаны все 148 именованных цветов, #rgb/#rrggbb[aa],
    rgb()/rgba()/hsl()/hsla()/hwb() в старом (через запятую) и новом (через пробел, '/ alpha')
    синтаксисе, transparent. Возвращает None для того, что нельзя сразу превратить в
    конкретный цвет: inherit/initial/unset/currentcolor (для color это и так поведение по
    умолчанию), var(), lab/lch/oklab/oklch, мусор — вызывающий отбрасывает декларацию."""
    value = raw.strip()
    if not value or value.lower() in ("inherit", "initial", "unset", "revert", "currentcolor"):
        return None
    try:
        color = color4.parse_color(value)
        if color is None or isinstance(color, str):  # None / 'currentcolor'
            return None
        if color.space != "srgb":
            color = color.to("srgb")
        r, g, b = (max(0, min(255, round(c * 255))) for c in color.coordinates[:3])
        a = max(0, min(255, round(color.alpha * 255)))
    except (NotImplementedError, ValueError, TypeError, AttributeError, IndexError):
        return None
    return f"#{r:02x}{g:02x}{b:02x}{a:02x}"


def _background_color_from_shorthand(tokens: list) -> str | None:
    """Цвет из shorthand background: цвет бывает только в ПОСЛЕДНЕМ слое (после последней
    запятой верхнего уровня). Слоя без цвета -> transparent (shorthand сбрасывает
    background-color). Не распознали вообще (var() и т.п.) -> None (ничего не меняем)."""
    layers, current = [], []
    for tok in tokens:
        if tok.type == "literal" and tok.value == ",":
            layers.append(current)
            current = []
        else:
            current.append(tok)
    layers.append(current)
    last = [t for t in layers[-1] if t.type not in ("whitespace", "comment")]
    if any(t.type == "function" and t.lower_name == "var" for t in last):
        return None
    for tok in last:
        if tok.type in ("ident", "hash", "function"):
            candidate = normalize_color(tinycss2.serialize([tok]))
            if candidate is not None:
                return candidate
    return "#00000000"


def _classify_value(tokens: list, raw: str) -> CSSValue:
    """Строит типизированное CSSValue поверх токенов tinycss2.ast.

    Значение считается однозначно типизируемым, только если после
    отбрасывания whitespace-токенов остаётся РОВНО один содержательный
    токен — иначе (несколько токенов подряд, как в margin: 0 auto, или
    смесь identifier+function) это shorthand/составное значение, для
    которого нет одного "правильного" типа, и мы честно возвращаем
    kind='mixed' вместо того, чтобы гадать по первому токену."""
    significant = [t for t in tokens if t.type not in ("whitespace", "comment")]

    if len(significant) != 1:
        return CSSValue(raw=raw, kind="mixed")

    token = significant[0]

    if isinstance(token, ast.DimensionToken):
        return CSSValue(raw=raw, kind="dimension", number=token.value, unit=token.unit)
    if isinstance(token, ast.PercentageToken):
        return CSSValue(raw=raw, kind="percentage", number=token.value)
    if isinstance(token, ast.NumberToken):
        return CSSValue(raw=raw, kind="number", number=token.value)
    if isinstance(token, ast.HashToken):
        # HashToken — это #rrggbb / #rgb цвет ИЛИ произвольный id-подобный
        # хэш в неожиданном контексте; в контексте CSS-значения (не
        # селектора) хэш-токен практически всегда цвет.
        return CSSValue(raw=raw, kind="color")
    if isinstance(token, ast.URLToken):
        return CSSValue(raw=raw, kind="url")
    if isinstance(token, ast.StringToken):
        return CSSValue(raw=raw, kind="string")
    if isinstance(token, ast.IdentToken):
        # identifier-значение: либо именованный цвет (red, blue, ...), либо
        # keyword (auto, none, inherit, ...). Различать их здесь нельзя без
        # словаря CSS named colors — эта классификация уместнее в
        # layout-модуле, у которого будет полный список свойств и их
        # допустимых keyword-значений. Здесь просто keyword.
        return CSSValue(raw=raw, kind="keyword")
    if isinstance(token, ast.FunctionBlock) and token.lower_name in ("rgb", "rgba", "hsl", "hsla", "color"):
        return CSSValue(raw=raw, kind="color")

    # Любой другой одиночный токен (calc(), var(), другие функции,
    # unicode-range и т.д.) — тоже честно mixed, не пытаемся угадать.
    return CSSValue(raw=raw, kind="mixed")


def _extract_import_url(prelude) -> str | None:
    """prelude у @import — это либо url(...) функция, либо голая строка:
    @import url("fonts.css");  ИЛИ  @import "fonts.css";
    Оба варианта валидны по спеке CSS."""
    for token in prelude:
        if token.type == "url":
            return token.value
        if token.type == "string":
            return token.value
        if token.type == "function" and token.lower_name == "url":
            for arg in token.arguments:
                if arg.type == "string":
                    return arg.value
    return None


# --- specificity ---------------------------------------------------------
#
# Считается по стандартному алгоритму CSS Selectors Level 3/4:
#   (a, b, c) где a = число ID-селекторов, b = число class/attribute/pseudo-class
#   селекторов, c = число type-селекторов и псевдоэлементов.
# Это чисто синтаксический разбор селектора как строки токенов — полноценный
# CSS selector parser (с комбинаторами >  +  ~, псевдоклассами :not() и т.д.)
# не нужен для одной только specificity: она считается компонентно, без
# учёта структуры комбинаторов между простыми селекторами.
#
# Особый случай — :not()/:is()/:has(): по CSS Selectors Level 4 их
# specificity НЕ аддитивна (это не "ещё один pseudo-class"), а ЗАМЕНЯЕТСЯ
# специфичностью самого сложного селектора-аргумента внутри скобок:
#   #id:not(.foo)  ->  specificity аргумента (.foo = (0,1,0)) ЗАМЕНЯЕТ вклад
#   самого :not(), поэтому #id:not(.foo) = (1,0,0) + (0,1,0) = (1,1,0), а НЕ
#   (1,0,0) + (0,1,0 за class) + (0,1,0 за сам :not) = (1,2,0).
# :where() — единственное исключение из четырёх: всегда даёт (0,0,0),
# независимо от содержимого скобок, даже если внутри сложный селектор.
# См. https://www.w3.org/TR/selectors-4/#specificity-rules

_ID_RE = re.compile(r"#[\w-]+")
_PSEUDO_ELEMENT_RE = re.compile(r"::[\w-]+")

# Легаси псевдоэлементы CSS1/CSS2 с ОДИНАРНЫМ двоеточием — :: нотация
# появилась только в CSS3 (Selectors Level 3, 2001), чтобы визуально
# отличать псевдоэлементы от псевдоклассов; ДО этого (CSS1, 1996 — сам
# предмет беспокойства в этой сессии) единственным синтаксисом было одно
# двоеточие: :first-line, :first-letter (оба — в оригинальном CSS1),
# :before, :after (добавлены в CSS2, но тоже с одинарным двоеточием).
# Все современные браузеры ДО СИХ ПОР принимают одинарную форму для ЭТИХ
# ЧЕТЫРЁХ КОНКРЕТНЫХ имён (обратная совместимость) — :hover/:focus/и т.д.
# с одинарным двоеточием остаются псевдоклассами, это не общее правило
# "одинарное двоеточие = псевдоэлемент", а исключение именно для этих 4
# исторических имён. Без отдельного учёта здесь :first-line совпадал бы
# под _CLASS_OR_ATTR_OR_PSEUDO_CLASS_RE ниже и ошибочно добавлял бы к b
# (классы/псевдоклассы) вместо c (типы/псевдоэлементы) — реальный баг,
# найденный в этой сессии: p:first-line давало (0,1,1) вместо правильного
# (0,0,2), совпадающего с p::first-line.
_LEGACY_PSEUDO_ELEMENT_RE = re.compile(
    r":(?!:)(first-line|first-letter|before|after)\b", re.IGNORECASE
)
_TYPE_SELECTOR_RE = re.compile(r"(?<![.\#\w-])(?!:)[a-zA-Z][\w-]*")
_FORGIVING_PSEUDO_RE = re.compile(r":(not|is|has|where)\(([^()]*)\)", re.IGNORECASE)
_CLASS_OR_ATTR_OR_PSEUDO_CLASS_RE = re.compile(r"\.[\w-]+|\[[^\]]*\]|:(?!:)[\w-]+(?:\([^)]*\))?")


def compute_selector_specificity(selector: str) -> tuple[int, int, int]:
    """Считает specificity ОДНОГО селектора (CSS Selectors — специфичность,
    (id_count, class_count_and_pseudo_class_and_attribute, type_count_and_pseudo_element)).

    ВАЖНО: принимает ОДИН селектор БЕЗ запятых (compound + combinators,
    напр. "div.foo > p:hover"), НЕ grouped selector list ("а, б, в") —
    для группы через запятую нужно сначала разбить через
    _split_top_level_commas (или, что чаще нужно вызывающему коду,
    layout.cascade.parse_selector_list, который уже это делает и даёт
    готовые ParsedSelector объекты) и посчитать specificity ДЛЯ КАЖДОГО
    отдельно — специфичность группы НЕ единое число (см. историю сессии:
    раньше в CSSRule.specificity сохранялся max по группе, что
    семантически неверно и было убрано из контракта CSSRule).

    Публичная (без ведущего "_") специально для layout/cascade.pyx —
    единый источник правды для этой логики вместо дублирования (см.
    историю сессии: расчёт specificity достаточно тонкий — есть
    исторические тонкости вроде legacy single-colon псевдоэлементов
    :first-line/:first-letter/:before/:after из CSS1 — чтобы поддерживать
    вторую независимую копию без риска рассинхронизации при будущих
    правках одной из них)."""
    return _compute_specificity_single(selector)


def _compute_specificity(selector: str) -> tuple[int, int, int]:
    if not selector or selector.strip() == "*":
        return (0, 0, 0)

    max_spec = (0, 0, 0)
    for part in _split_top_level_commas(selector):
        part = part.strip()
        if not part:
            continue
        spec = _compute_specificity_single(part)
        if spec > max_spec:
            max_spec = spec
    return max_spec


def _split_top_level_commas(selector: str) -> list[str]:
    """Разбивает selector list по запятым, но НЕ по запятым внутри скобок —
    наивный selector.split(',') сломал бы 'a:is(.b, #c)' пополам на
    'a:is(.b' и '#c)', оба синтаксически некорректные фрагменты."""
    parts = []
    depth = 0
    current = []
    for ch in selector:
        if ch == "(":
            depth += 1
            current.append(ch)
        elif ch == ")":
            depth = max(0, depth - 1)
            current.append(ch)
        elif ch == "," and depth == 0:
            parts.append("".join(current))
            current = []
        else:
            current.append(ch)
    parts.append("".join(current))
    return parts


def _compute_specificity_single(part: str) -> tuple[int, int, int]:
    # Сначала обрабатываем :not()/:is()/:has()/:where() — их вклад в
    # specificity считается отдельно (аргумент, не сам псевдокласс), а сам
    # текст скобок вырезаем из part, чтобы дальнейшие regex'ы (ID/class/type)
    # не задели содержимое скобок повторно.
    forgiving_total = (0, 0, 0)
    for match in _FORGIVING_PSEUDO_RE.finditer(part):
        pseudo_name = match.group(1).lower()
        argument = match.group(2)
        if pseudo_name == "where":
            continue  # :where() всегда (0,0,0) по спеке, вклад аргумента игнорируется
        arg_spec = _compute_specificity(argument) if argument.strip() else (0, 0, 0)
        forgiving_total = _add_specificity(forgiving_total, arg_spec)
    part_without_forgiving = _FORGIVING_PSEUDO_RE.sub(" ", part)

    a = len(_ID_RE.findall(part_without_forgiving))

    # ВАЖНО: pseudo-элементы (::before) нужно вырезать ПЕРЕД поиском
    # pseudo-классов (:hover) — иначе "::before" ошибочно матчится как
    # ":" + pseudo-class ":before" из-за перекрытия синтаксиса ':' и '::'.
    pseudo_elements = len(_PSEUDO_ELEMENT_RE.findall(part_without_forgiving))
    without_pseudo_elements = _PSEUDO_ELEMENT_RE.sub(" ", part_without_forgiving)

    # Legacy single-colon псевдоэлементы (:first-line/:first-letter/
    # :before/:after — см. _LEGACY_PSEUDO_ELEMENT_RE докstring про то,
    # почему именно эти 4 имени, не общее правило) — та же логика, что и
    # для ::-нотации выше: посчитать отдельно и вырезать ДО того, как
    # общий _CLASS_OR_ATTR_OR_PSEUDO_CLASS_RE regex успеет ошибочно
    # засчитать их как псевдокласс.
    legacy_pseudo_elements = len(_LEGACY_PSEUDO_ELEMENT_RE.findall(without_pseudo_elements))
    without_pseudo_elements = _LEGACY_PSEUDO_ELEMENT_RE.sub(" ", without_pseudo_elements)
    pseudo_elements += legacy_pseudo_elements

    b = len(_CLASS_OR_ATTR_OR_PSEUDO_CLASS_RE.findall(without_pseudo_elements))

    stripped = _ID_RE.sub(" ", without_pseudo_elements)
    stripped = _CLASS_OR_ATTR_OR_PSEUDO_CLASS_RE.sub(" ", stripped)
    c = len(_TYPE_SELECTOR_RE.findall(stripped)) + pseudo_elements

    own_spec = (a, b, c)
    return _add_specificity(own_spec, forgiving_total)


def _add_specificity(x: tuple[int, int, int], y: tuple[int, int, int]) -> tuple[int, int, int]:
    return (x[0] + y[0], x[1] + y[1], x[2] + y[2])
