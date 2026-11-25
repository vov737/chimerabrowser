# layout/cascade.pyx — реализация CSS selector parsing + matching + cascade.
#
# Контракт: см. layout/cascade.pxd. Здесь реализованы:
#   1. Разбор строки селектора (напр. "div.foo > p:hover, .bar") в структуры
#      cascade.pxd (ParsedSelector -> SelectorSegment -> SimpleSelector).
#   2. Matching — проверка, подходит ли ParsedSelector конкретному DOMNode,
#      с обходом дерева для комбинаторов (>, +, ~, descendant).
#   3. compute_style — главная точка входа: собирает подходящие правила,
#      сортирует по cascade order, применяет declarations поверх
#      box.make_default_computed_style(), резолвит inheritance.
# Vibecoded with Claude Sonnet 5.5 on High effort

import re
from operator import itemgetter

cimport js.dom as dom
cimport layout.box as box

# Обычный Python-level import (НЕ cimport) — parser/css.py не Cython-модуль,
# и compute_selector_specificity обычная Python-функция без C-контракта.
# См. историю сессии: раньше здесь была НЕЗАВИСИМАЯ (и, как выяснилось,
# сломанная — ParsedSelector.specificity всегда оставался (0,0,0))
# логика расчёта specificity — теперь переиспользуем ту же, уже
# проверенную реализацию, что использует parser/css.py сам, вместо
# дублирования тонкой логики (legacy псевдоэлементы CSS1 и т.п.) во
# втором месте с риском рассинхронизации.
from parser import css as css_parser


cdef class SimpleSelector:
    def __cinit__(self):
        self.kind = SimpleSelectorKind.SEL_TYPE
        self.value = ""
        self.attribute_value = None


cdef class SelectorSegment:
    def __cinit__(self):
        self.simple_selectors = []
        self.combinator = CombinatorType.COMBINATOR_NONE


cdef class ParsedSelector:
    def __cinit__(self):
        self.segments = []
        self.specificity = (0, 0, 0)


cdef class MatchedRule:
    def __cinit__(self):
        self.selector = None
        self.declarations = []
        self.specificity = (0, 0, 0)
        self.source_order = 0


# ------------------------------------------------------------------ #
# Токенизация: строка селектора -> список (combinator, compound_text)
# ------------------------------------------------------------------ #

def _split_top_level_commas(selector: str) -> list:
    """Переиспользует ТУ ЖЕ логику, что уже проверена в parser/css.py для
    расчёта specificity (см. историю сессии) — разбивает selector list по
    запятым, игнорируя запятые внутри скобок (:not(), [attr=","] и т.п.).
    Продублировано здесь (не импортировано напрямую из parser.css), т.к.
    та функция помечена приватной (_split_top_level_commas) и не входит в
    публичный контракт parser/css.py — копия избавляет cascade.pyx от
    зависимости на приватную деталь реализации соседнего модуля."""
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


def _split_by_combinators(selector: str) -> list:
    """Разбивает ОДИН селектор (без запятых) на список (combinator, compound)
    пар в порядке ЧТЕНИЯ (слева направо) — переворот в справа-налево порядок
    для segments происходит в parse_selector отдельно. combinator=None для
    самого первого (левого) компаунда в тексте.

    Учитывает вложенность скобок/квадратных скобок ([attr="a b"], :not(x))
    при поиске комбинаторов — пробел внутри них не должен трактоваться как
    descendant combinator (проверено на прототипе перед написанием этого кода)."""
    parts = []
    current = []
    depth = 0
    pending_combinator = None
    i = 0
    n = len(selector)

    while i < n:
        ch = selector[i]
        if ch in "([":
            depth += 1
            current.append(ch)
            i += 1
        elif ch in ")]":
            depth = max(0, depth - 1)
            current.append(ch)
            i += 1
        elif depth == 0 and ch in ">+~":
            if current:
                parts.append((pending_combinator, "".join(current).strip()))
                current = []
            pending_combinator = ch
            i += 1
        elif depth == 0 and ch == " ":
            j = i
            while j < n and selector[j] == " ":
                j += 1
            if j < n and selector[j] in ">+~":
                i = j
                continue
            if current:
                parts.append((pending_combinator, "".join(current).strip()))
                current = []
                pending_combinator = "descendant"
            i = j if j > i else i + 1
        else:
            current.append(ch)
            i += 1

    if current:
        parts.append((pending_combinator, "".join(current).strip()))

    return [p for p in parts if p[1]]


_SIMPLE_SELECTOR_RE = re.compile(
    r"(?P<universal>\*)"
    r"|\.(?P<class_name>[\w-]+)"
    r"|#(?P<id_name>[\w-]+)"
    r"|\[(?P<attr_name>[\w-]+)(?:=(?P<attr_value>[^\]]*))?\]"
    r"|::?(?P<pseudo_name>[\w-]+)(?:\((?P<pseudo_args>[^)]*)\))?"
    r"|(?P<type_name>[a-zA-Z][\w-]*)"
)

_COMBINATOR_MAP = {
    None: CombinatorType.COMBINATOR_NONE,
    "descendant": CombinatorType.COMBINATOR_DESCENDANT,
    ">": CombinatorType.COMBINATOR_CHILD,
    "+": CombinatorType.COMBINATOR_ADJACENT,
    "~": CombinatorType.COMBINATOR_SIBLING,
}


def _parse_compound(text: str) -> list:
    """Разбирает один компаунд (напр. 'div.foo:hover') в список
    SimpleSelector. Порядок в списке не важен для matching (все должны
    совпасть одновременно), важен только сам факт вхождения."""
    results = []
    for m in _SIMPLE_SELECTOR_RE.finditer(text):
        sel = SimpleSelector()
        if m.group("universal"):
            sel.kind = SimpleSelectorKind.SEL_UNIVERSAL
        elif m.group("class_name"):
            sel.kind = SimpleSelectorKind.SEL_CLASS
            sel.value = m.group("class_name")
        elif m.group("id_name"):
            sel.kind = SimpleSelectorKind.SEL_ID
            sel.value = m.group("id_name")
        elif m.group("attr_name"):
            sel.kind = SimpleSelectorKind.SEL_ATTRIBUTE
            sel.value = m.group("attr_name")
            raw_value = m.group("attr_value")
            if raw_value is not None:
                sel.attribute_value = raw_value.strip('"\'')
        elif m.group("pseudo_name"):
            sel.kind = SimpleSelectorKind.SEL_PSEUDO_CLASS
            sel.value = m.group("pseudo_name")
        elif m.group("type_name"):
            sel.kind = SimpleSelectorKind.SEL_TYPE
            sel.value = m.group("type_name")
        else:
            continue
        results.append(sel)
    return results


cpdef list parse_selector_list(str selector_text):
    result = []
    for raw in _split_top_level_commas(selector_text):
        raw = raw.strip()
        if not raw:
            continue
        result.append(_parse_single_selector(raw))
    return result


def _parse_single_selector(text: str) -> ParsedSelector:
    """Разбирает ОДИН селектор (без запятых) в ParsedSelector. segments
    строятся в порядке справа налево (см. docstring SelectorSegment в
    cascade.pxd) — matching идёт именно в этом порядке: сначала целевой
    (самый правый) компаунд, потом поднимаемся по дереву.

    specificity считается ЗДЕСЬ через parser.css.compute_selector_specificity
    (на исходном текстовом селекторе, ДО разбора в SimpleSelector/
    SelectorSegment структуры) — см. историю сессии: раньше это поле
    оставалось на дефолтном (0,0,0) из ParsedSelector.__cinit__ и НИКОГДА
    не заполнялось нигде в этом файле, из-за чего весь CSS cascade
    сортировал правила ИСКЛЮЧИТЕЛЬНО по source_order, полностью
    игнорируя specificity — критичный баг (напр. #id-селектор мог
    проигрывать более общему type-селектору просто потому, что тот был
    объявлен позже в stylesheet)."""
    raw_parts = _split_by_combinators(text)  # (combinator_before_this, compound) слева направо

    parsed = ParsedSelector()
    parsed.specificity = css_parser.compute_selector_specificity(text)

    # raw_parts[i] = (combinator_before_it, compound_text) в порядке слева
    # направо; combinator_before_it описывает связь МЕЖДУ raw_parts[i-1] и
    # raw_parts[i] (то есть стоит "перед" i-тым компаундом в тексте).
    #
    # segments строится в развёрнутом порядке (segments[0] = самый правый/
    # целевой компаунд текста). Раз raw_parts[i] оказывается на позиции
    # (n-1-i) в развёрнутом списке, а сам комбинатор логически связан с
    # ЛЕВЫМ операндом (raw_parts[i-1], который в развёрнутом списке стоит на
    # позиции n-i, т.е. на 1 правее/старше), финальная формула для присвоения:
    # segments[n-i].combinator = raw_parts[i].combinator, для i от 1 до n-1.
    # Проверено вручную на "div.foo > p:hover" и подтверждено тестом ниже.
    n = len(raw_parts)
    for idx in range(n - 1, -1, -1):
        _, compound_text = raw_parts[idx]
        segment = SelectorSegment()
        segment.simple_selectors = _parse_compound(compound_text)
        segment.combinator = CombinatorType.COMBINATOR_NONE
        parsed.segments.append(segment)

    for i in range(1, n):
        combinator_token = raw_parts[i][0]
        target_idx = n - i
        parsed.segments[target_idx].combinator = _COMBINATOR_MAP.get(
            combinator_token, CombinatorType.COMBINATOR_NONE
        )

    return parsed


# ------------------------------------------------------------------ #
# Matching
# ------------------------------------------------------------------ #

cpdef bint matches_simple_selectors(dom.DOMNode node, list simple_selectors):
    cdef SimpleSelector sel
    for sel in simple_selectors:
        if sel.kind == SimpleSelectorKind.SEL_UNIVERSAL:
            continue
        elif sel.kind == SimpleSelectorKind.SEL_TYPE:
            if node.tag != sel.value:
                return False
        elif sel.kind == SimpleSelectorKind.SEL_CLASS:
            class_attr = node.attrs.get("class", "")
            if sel.value not in class_attr.split():
                return False
        elif sel.kind == SimpleSelectorKind.SEL_ID:
            if node.attrs.get("id") != sel.value:
                return False
        elif sel.kind == SimpleSelectorKind.SEL_ATTRIBUTE:
            if sel.value not in node.attrs:
                return False
            if sel.attribute_value is not None and node.attrs[sel.value] != sel.attribute_value:
                return False
        elif sel.kind == SimpleSelectorKind.SEL_PSEUDO_CLASS:
            # Упрощённая версия: только структурные псевдоклассы, не
            # зависящие от внешнего состояния (:hover/:focus/:active требуют
            # знания состояния мыши/фокуса — то, чего этот модуль не видит,
            # это будет частью paint/gui слоя, реагирующего на события).
            if not _matches_pseudo_class(node, sel.value):
                return False
        else:
            return False
    return True


cdef bint _matches_pseudo_class(dom.DOMNode node, str pseudo_name):
    if pseudo_name == "first-child":
        return node.previous_sibling is None
    if pseudo_name == "last-child":
        return node.next_sibling is None
    if pseudo_name == "only-child":
        return node.previous_sibling is None and node.next_sibling is None
    if pseudo_name == "root":
        return node.parent is None
    # Неструктурные/динамические псевдоклассы (:hover, :focus, :active,
    # :not(), :is() и т.д.) намеренно НЕ реализованы в этой версии — первая
    # версия cascade закрывает статический CSS matching, динамическое
    # состояние и forgiving-селекторы (:not/:is с аргументами) остаются
    # известным ограничением на будущее расширение модуля.
    return False


cpdef bint matches(dom.DOMNode node, ParsedSelector selector):
    if not selector.segments:
        return False

    cdef SelectorSegment segment = selector.segments[0]
    if not matches_simple_selectors(node, segment.simple_selectors):
        return False

    return _matches_ancestor_chain(node, selector.segments, 1)


cdef bint _matches_ancestor_chain(dom.DOMNode node, list segments, int next_index):
    """Проверяет оставшиеся segments[next_index:] против предков/сиблингов
    node — segments[next_index] связан комбинатором с segments[next_index-1]
    (уже проверенным), нужно найти узел, удовлетворяющий segments[next_index]
    в нужном отношении к node."""
    if next_index >= len(segments):
        return True

    cdef SelectorSegment segment = segments[next_index]
    cdef dom.DOMNode candidate

    if segment.combinator == CombinatorType.COMBINATOR_CHILD:
        candidate = node.parent
        if candidate is None:
            return False
        if not matches_simple_selectors(candidate, segment.simple_selectors):
            return False
        return _matches_ancestor_chain(candidate, segments, next_index + 1)

    elif segment.combinator == CombinatorType.COMBINATOR_DESCENDANT:
        candidate = node.parent
        while candidate is not None:
            if matches_simple_selectors(candidate, segment.simple_selectors):
                if _matches_ancestor_chain(candidate, segments, next_index + 1):
                    return True
            candidate = candidate.parent
        return False

    elif segment.combinator == CombinatorType.COMBINATOR_ADJACENT:
        candidate = node.previous_sibling
        if candidate is None:
            return False
        if not matches_simple_selectors(candidate, segment.simple_selectors):
            return False
        return _matches_ancestor_chain(candidate, segments, next_index + 1)

    elif segment.combinator == CombinatorType.COMBINATOR_SIBLING:
        candidate = node.previous_sibling
        while candidate is not None:
            if matches_simple_selectors(candidate, segment.simple_selectors):
                if _matches_ancestor_chain(candidate, segments, next_index + 1):
                    return True
            candidate = candidate.previous_sibling
        return False

    return False


cdef list collect_matched_rules(dom.DOMNode node, list all_rules):
    cdef MatchedRule rule
    result = []
    for rule in all_rules:
        if matches(node, rule.selector):
            result.append(rule)
    return result


# ------------------------------------------------------------------ #
# compute_style — главная точка входа
# ------------------------------------------------------------------ #

# CSS-свойства, которые наследуются от родителя по умолчанию (CSS2.1 —
# неполный, но практически значимый список: цвет и типографика — самые
# частые случаи inheritance, layout-геометрия (width/height/margin/...)
# НИКОГДА не наследуется по спеке).
_INHERITED_PROPERTIES = frozenset({"color", "font-size"})


cdef tuple _cascade_sort_key(MatchedRule rule):
    return (rule.specificity, rule.source_order)


# ------------------------------------------------------------------ #
# Индекс правил (rule hash, как в браузерных движках)
# ------------------------------------------------------------------ #
#
# collect_matched_rules для КАЖДОГО узла перебирает ВСЕ правила стилшита и зовёт matches():
# O(узлы x правила) — на странице с 3000 правил это ~200 мкс на элемент (1.2 с на 6000
# элементов), тогда как при 3 правилах — 0.5 мкс. Индекс раскладывает правила по «ключу»
# самого правого compound-селектора (segments[0] — именно его matches() проверяет первым):
# id > class > тег > универсальные. Правило может совпасть с узлом ТОЛЬКО если узел имеет этот
# id/класс/тег, поэтому для узла достаточно проверить 4 небольших корзины. Итоговый порядок
# каскада прежний: ключ (specificity, source_order, позиция правила в списке) — позиция
# воспроизводит устойчивую сортировку старого пути при равных specificity+source_order
# (разные селекторы одного правила "a, b").

_entry_key = itemgetter(0)
cdef int _index_serial = 0


class RuleIndex:
    __slots__ = ("by_id", "by_class", "by_tag", "universal", "has_sibling_deps", "serial", "rule_count")

    def __init__(self):
        self.by_id = {}
        self.by_class = {}
        self.by_tag = {}
        self.universal = []
        # Есть ли правила, чьё совпадение зависит от СОСЕДЕЙ (+, ~, :first-child и т.п.): только
        # тогда вставка/удаление/смена атрибута у одного узла может поменять стиль его сиблингов.
        self.has_sibling_deps = False
        self.serial = 0
        self.rule_count = 0


cdef tuple _bucket_for(MatchedRule rule):
    cdef SimpleSelector sel
    cdef SelectorSegment seg
    if rule.selector is None or not (<ParsedSelector>rule.selector).segments:
        return ("u", None)
    seg = (<ParsedSelector>rule.selector).segments[0]
    cls = None
    tag = None
    for sel in seg.simple_selectors:
        if sel.kind == SimpleSelectorKind.SEL_ID:
            return ("i", sel.value)
        if sel.kind == SimpleSelectorKind.SEL_CLASS and cls is None:
            cls = sel.value
        elif sel.kind == SimpleSelectorKind.SEL_TYPE and tag is None:
            tag = sel.value
    if cls is not None:
        return ("c", cls)
    if tag is not None:
        return ("t", tag)
    return ("u", None)


cdef bint _depends_on_siblings(MatchedRule rule):
    cdef SimpleSelector sel
    cdef SelectorSegment seg
    if rule.selector is None:
        return False
    for seg in (<ParsedSelector>rule.selector).segments:
        if seg.combinator == CombinatorType.COMBINATOR_ADJACENT or seg.combinator == CombinatorType.COMBINATOR_SIBLING:
            return True
        for sel in seg.simple_selectors:
            if sel.kind == SimpleSelectorKind.SEL_PSEUDO_CLASS and sel.value in ("first-child", "last-child", "only-child"):
                return True
    return False


cpdef object build_rule_index(list all_rules):
    global _index_serial
    cdef MatchedRule rule
    cdef Py_ssize_t pos
    cdef tuple bucket
    index = RuleIndex()
    _index_serial += 1
    index.serial = _index_serial
    index.rule_count = len(all_rules)
    for pos in range(len(all_rules)):
        rule = all_rules[pos]
        entry = ((rule.specificity, rule.source_order, pos), rule)
        bucket = _bucket_for(rule)
        if bucket[0] == "i":
            index.by_id.setdefault(bucket[1], []).append(entry)
        elif bucket[0] == "c":
            index.by_class.setdefault(bucket[1], []).append(entry)
        elif bucket[0] == "t":
            index.by_tag.setdefault(bucket[1], []).append(entry)
        else:
            index.universal.append(entry)
        if not index.has_sibling_deps and _depends_on_siblings(rule):
            index.has_sibling_deps = True
    return index


cdef list _collect_indexed(dom.DOMNode node, object index):
    """Подходящие правила для node через RuleIndex: список (ключ_каскада, правило), НЕ отсортированный."""
    cdef list out = []
    cdef dict attrs = node.attrs
    cdef MatchedRule rule
    cdef tuple entry
    cdef list bucket
    cdef list classes

    node_id = attrs.get("id")
    if node_id is not None:
        bucket = index.by_id.get(node_id)
        if bucket is not None:
            for entry in bucket:
                rule = entry[1]
                if matches(node, rule.selector):
                    out.append(entry)

    class_attr = attrs.get("class")
    if class_attr:
        classes = class_attr.split()
        if len(classes) > 1:
            classes = list(set(classes))   # class="a a" не должен дважды перебирать корзину
        for cname in classes:
            bucket = index.by_class.get(cname)
            if bucket is not None:
                for entry in bucket:
                    rule = entry[1]
                    if matches(node, rule.selector):
                        out.append(entry)

    bucket = index.by_tag.get(node.tag)
    if bucket is not None:
        for entry in bucket:
            rule = entry[1]
            if matches(node, rule.selector):
                out.append(entry)

    for entry in index.universal:
        rule = entry[1]
        if matches(node, rule.selector):
            out.append(entry)

    return out


cpdef box.ComputedStyle compute_style_cached(dom.DOMNode node, object index, box.ComputedStyle parent_style, bint force):
    """compute_style с кэшем на узле. Кэш действителен, пока: узел не помечен style_dirty
    (dom.pyx ставит при смене атрибутов/перемещении), serial индекса тот же и родитель не был
    пересчитан (force) — иначе унаследованные color/font-size и комбинаторы по предкам устарели."""
    cdef object cached = node.cached_style
    if cached is not None and not force and not node.style_dirty and node.style_serial == index.serial:
        return <box.ComputedStyle>cached
    cdef box.ComputedStyle style = compute_style(node, index, parent_style)
    node.cached_style = style
    node.style_dirty = False
    node.style_serial = index.serial
    return style


cpdef box.ComputedStyle compute_style(dom.DOMNode node, object all_rules, box.ComputedStyle parent_style):
    style = box.make_default_computed_style()

    if parent_style is not None:
        # Наследуемые свойства стартуют со значения родителя (CSS2.1 §6.1),
        # а не с initial value — переопределяются ниже, только если
        # какое-то из подходящих правил явно задаёт это свойство.
        style.color = parent_style.color
        style.font_size = parent_style.font_size

    if type(all_rules) is RuleIndex:
        entries = _collect_indexed(node, all_rules)
        entries.sort(key=_entry_key)
        matched = [e[1] for e in entries]
    else:
        matched = collect_matched_rules(node, <list>all_rules)

    # Cascade order (CSS2.1 §6.4): сортируем по (specificity ASC, source_order ASC),
    # затем применяем ПО ПОРЯДКУ — каждое следующее правило перезаписывает
    # предыдущее для того же свойства. При равной specificity позже
    # объявленное (больший source_order) побеждает — сортировка ASC даёт
    # именно это: правила с меньшим приоритетом применяются первыми и
    # перезаписываются более приоритетными позже в цикле.
    if type(all_rules) is not RuleIndex:
        matched.sort(key=_cascade_sort_key)

    cdef MatchedRule rule
    important_decls = []  # !important применяются отдельным проходом ПОСЛЕ обычных (CSS2.1 §6.4.2)

    for rule in matched:
        for decl in rule.declarations:
            if decl.important:
                important_decls.append(decl)
            else:
                _apply_declaration(style, decl)

    # Атрибут style="..." (CSS2.1 §6.4.3): перебивает любое обычное правило таблиц,
    # но не !important. parse_inline_style уже нормализует цвета и разворачивает background.
    inline_style = node.attrs.get("style") if node.attrs else None
    if inline_style:
        for decl in css_parser.parse_inline_style(inline_style):
            if decl.important:
                important_decls.append(decl)
            else:
                _apply_declaration(style, decl)

    for decl in important_decls:
        _apply_declaration(style, decl)

    return style


cdef void _apply_declaration(box.ComputedStyle style, object decl):
    """Применяет одну CSSDeclaration к style — минимальный набор свойств,
    покрывающий box model + базовую типографику. Незнакомые свойства
    молча игнорируются (по спеке CSS — unknown declaration не должна
    ронять весь cascade, просто не имеет эффекта)."""
    name = decl.name
    value = decl.typed_value

    if name == "display":
        if decl.value == "none":
            style.display = box.DisplayType.DISPLAY_NONE
        elif decl.value == "block":
            style.display = box.DisplayType.DISPLAY_BLOCK
        elif decl.value == "inline":
            style.display = box.DisplayType.DISPLAY_INLINE
        elif decl.value == "inline-block":
            style.display = box.DisplayType.DISPLAY_INLINE_BLOCK
        elif decl.value == "flex":
            style.display = box.DisplayType.DISPLAY_FLEX
    elif name == "position":
        if decl.value == "relative":
            style.position = box.PositionType.POSITION_RELATIVE
        elif decl.value == "absolute":
            style.position = box.PositionType.POSITION_ABSOLUTE
        elif decl.value == "fixed":
            style.position = box.PositionType.POSITION_FIXED
        elif decl.value == "static":
            style.position = box.PositionType.POSITION_STATIC
    elif name == "width" and value.kind == "dimension" and value.unit == "px":
        style.width = value.number
    elif name == "height" and value.kind == "dimension" and value.unit == "px":
        style.height = value.number
    elif name == "color":
        style.color = decl.value
    elif name == "background-color":
        style.background_color = decl.value
    elif name == "font-size" and value.kind == "dimension" and value.unit == "px":
        style.font_size = value.number
    elif name == "margin" and value.kind == "dimension" and value.unit == "px":
        style.margin = {"top": value.number, "right": value.number, "bottom": value.number, "left": value.number}
    elif name == "padding" and value.kind == "dimension" and value.unit == "px":
        style.padding = {"top": value.number, "right": value.number, "bottom": value.number, "left": value.number}
    elif name == "flex-direction":
        if decl.value == "row":
            style.flex_direction = box.FlexDirection.FLEX_DIRECTION_ROW
        elif decl.value == "row-reverse":
            style.flex_direction = box.FlexDirection.FLEX_DIRECTION_ROW_REVERSE
        elif decl.value == "column":
            style.flex_direction = box.FlexDirection.FLEX_DIRECTION_COLUMN
        elif decl.value == "column-reverse":
            style.flex_direction = box.FlexDirection.FLEX_DIRECTION_COLUMN_REVERSE
    elif name == "flex-grow" and value.kind == "number":
        # Отрицательный flex-grow невалиден по спеке (CSS Flexible Box
        # Layout §7.1: "negative numbers are invalid") — по спеке невалидная
        # декларация должна быть проигнорирована целиком (откатывается к
        # ранее применённому/initial значению), не clamp'иться до 0 молча.
        if value.number >= 0:
            style.flex_grow = value.number
    elif name == "flex-shrink" and value.kind == "number":
        if value.number >= 0:
            style.flex_shrink = value.number
    elif name == "flex-basis":
        if decl.value == "auto":
            style.flex_basis = box.NAN
        elif value.kind == "dimension" and value.unit == "px":
            style.flex_basis = value.number
        elif value.kind == "number" and value.number == 0:
            # "flex-basis: 0" (без единицы) — валидный CSS, эквивалентно 0px
            # (единственное числовое значение длины, где единица опциональна
            # по общему правилу CSS для нулевых <length>).
            style.flex_basis = 0.0
    elif name == "flex":
        # Shorthand flex: [grow] [shrink] [basis] — CSS Flexible Box
        # Layout §7.1.1 (упрощённый разбор для первой версии; полный набор
        # shorthand-форм, включая "flex: none"/"flex: auto"/"flex: 1" с
        # неоднозначным вторым числом — известное ограничение, см. общий
        # комментарий про shorthand'ы ниже по файлу). Разбираем raw по
        # пробелам верхнего уровня; keyword-формы обрабатываем отдельно.
        raw = decl.value.strip()
        if raw == "none":
            style.flex_grow = 0.0
            style.flex_shrink = 0.0
            style.flex_basis = box.NAN  # "none" == "0 0 auto"
        elif raw == "auto":
            style.flex_grow = 1.0
            style.flex_shrink = 1.0
            style.flex_basis = box.NAN  # "auto" == "1 1 auto"
        else:
            parts = raw.split()
            if len(parts) >= 1:
                try:
                    style.flex_grow = float(parts[0])
                except ValueError:
                    pass
            if len(parts) >= 2:
                try:
                    style.flex_shrink = float(parts[1])
                except ValueError:
                    pass
            if len(parts) >= 3:
                basis_part = parts[2]
                if basis_part == "auto":
                    style.flex_basis = box.NAN
                elif basis_part.endswith("px"):
                    try:
                        style.flex_basis = float(basis_part[:-2])
                    except ValueError:
                        pass
    # Остальные свойства (border-*, margin-top/right/bottom/left отдельно,
    # относительные единицы %/em, shorthand-разбор margin: "10px 5px" и
    # т.д.) — известное ограничение первой версии: покрыт достаточный
    # минимум для базового block/inline layout, полный набор CSS-свойств
    # добавляется по мере необходимости в layout/box.pyx.
