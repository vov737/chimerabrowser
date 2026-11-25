# layout/cascade.pxd — C-декларации для CSS selector matching + cascade.
#
# Контракт модуля (см. ARCHITECTURE.md): берёт parser.css.Stylesheet (сырые
# правила, selector как строка + specificity уже посчитана в parser/css.py —
# повторно не считаем) и js.dom.DOMNode дерево, отдаёт заполненный
# layout.box.ComputedStyle для каждого узла. НЕ вызывается напрямую из
# paint/ или gui/ — это внутренний шаг layout/box.pyx перед построением
# box tree (сначала cascade резолвит стили, потом box.pyx строит геометрию
# по уже вычисленным ComputedStyle).
#
# Ключевое отличие от parser/css.py: там selector — просто строка (парсинг
# структуры селектора сознательно отложен, см. ARCHITECTURE.md и историю
# сессии, где обсуждалось разделение HTML/XML/CSS парсеров). Здесь,
# наоборот, selector ОБЯЗАН быть разобран на компоненты — matching против
# дерева требует знать: комбинаторы (потомок/прямой ребёнок/сосед),
# простые селекторы (tag/class/id/attribute/pseudo-class) в каждом звене
# цепочки, чтобы проверять их по одному, поднимаясь/оглядываясь по дереву.
# Vibecoded with Claude Sonnet 5.5 on High effort

from libc.stdint cimport int32_t
cimport js.dom as dom
cimport layout.box as box


# ------------------------------------------------------------------ #
# Разобранный селектор — CSSRule.selector (строка) превращается в это
# представление ОДИН РАЗ при загрузке стиля (не при каждом matching), т.к.
# парсинг селектора синтаксически не зависит от того, к какому узлу его
# потом будут применять.
# ------------------------------------------------------------------ #

cpdef enum CombinatorType:
    COMBINATOR_NONE = 0        # первое (самое правое) звено цепочки, комбинатора перед ним нет
    COMBINATOR_DESCENDANT = 1  # "a b" — b это потомок a (любой глубины)
    COMBINATOR_CHILD = 2       # "a > b" — b это ПРЯМОЙ ребёнок a
    COMBINATOR_ADJACENT = 3    # "a + b" — b идёт СРАЗУ после a (тот же родитель)
    COMBINATOR_SIBLING = 4     # "a ~ b" — b идёт ПОСЛЕ a где-то среди сиблингов (тот же родитель)


cpdef enum SimpleSelectorKind:
    SEL_TYPE = 0          # "div" — совпадение по tag
    SEL_CLASS = 1          # ".foo" — совпадение по вхождению в class атрибут
    SEL_ID = 2              # "#foo" — совпадение по id атрибуту
    SEL_ATTRIBUTE = 3       # "[href]", "[href=x]" — совпадение по наличию/значению атрибута
    SEL_PSEUDO_CLASS = 4    # ":hover", ":first-child" и т.д.
    SEL_UNIVERSAL = 5       # "*" — совпадает с любым узлом


cdef class SimpleSelector:
    """Один простой селектор — часть compound selector (напр. в "div.foo"
    это ДВА SimpleSelector: SEL_TYPE("div") и SEL_CLASS("foo")), которые
    должны совпасть ОДНОВРЕМЕННО с одним и тем же узлом."""

    cdef public SimpleSelectorKind kind
    cdef public str value            # tag name / class name / id / attribute name / pseudo-class name
    cdef public str attribute_value   # для SEL_ATTRIBUTE со значением ("[href=x]" -> "x"); None если нет
                                        # или для SEL_ATTRIBUTE без значения ("[href]")


cdef class SelectorSegment:
    """Одно звено цепочки компаундов, СВЯЗАННОЕ комбинатором со звеном
    СЛЕВА от себя (в порядке чтения селектора). Пример: "div.foo > p:hover"
    разбирается в ДВА SelectorSegment:
      1. simple_selectors=[TYPE(div), CLASS(foo)], combinator=NONE (это
         самое правое/целевое звено — с него и начинается matching)
      2. simple_selectors=[TYPE(p), PSEUDO_CLASS(hover)], combinator=CHILD
         (это звено combinator связывает С ПРЕДЫДУЩИМ, т.е. "родитель
         результата первого звена должен совпасть со вторым звеном")

    Matching идёт справа налево (как и полагается по спеке CSS Selectors —
    это стандартный и самый эффективный порядок: сначала проверяем
    последний компаунд против самого узла, только при совпадении поднимаемся
    выше по дереву проверять оставшиеся звенья, а не наоборот)."""

    cdef public list simple_selectors   # list[SimpleSelector], все должны совпасть одновременно
    cdef public CombinatorType combinator  # как это звено связано со звеном ПЕРЕД собой (левее в тексте)


cdef class ParsedSelector:
    """Полная цепочка SelectorSegment для одного селектора (без учёта
    selector list через запятую — та уже разбита на отдельные ParsedSelector
    на уровне выше, см. parse_selector_list). segments[0] — самое правое/
    целевое звено (то, что должно совпасть с проверяемым узлом
    непосредственно), segments[-1] — самое левое (корневое) звено."""

    cdef public list segments            # list[SelectorSegment], упорядочены справа налево
    cdef public tuple specificity        # (id, class, type) — переиспользуется из CSSRule.specificity,
                                           # не пересчитывается здесь заново


# ------------------------------------------------------------------ #
# Правило после разбора селектора + всё ещё сырые (текстовые) declarations —
# конвертация declarations в ComputedStyle происходит уже на этапе
# apply_cascade, не здесь (тут только структура селектора).
# ------------------------------------------------------------------ #

cdef class MatchedRule:
    """Одно CSS-правило, привязанное к разобранному селектору — то, что
    реально участвует в matching. declarations хранятся как есть (сырые
    parser.css.CSSDeclaration) — их резолв в конкретные числа/enum-значения
    ComputedStyle делает apply_declarations, зависящий от контекста узла
    (родительские значения для inheritance, containing block для %)."""

    cdef public ParsedSelector selector
    cdef public list declarations         # list[parser.css.CSSDeclaration]
    cdef public tuple specificity
    cdef public int32_t source_order      # порядковый номер правила в исходном stylesheet —
                                            # используется как последний tie-breaker при равной
                                            # specificity (CSS каскад: позже объявленное побеждает)


# ------------------------------------------------------------------ #
# Публичные функции модуля (реализация в cascade.pyx)
# ------------------------------------------------------------------ #

# Разбирает сырую строку селектора (может быть selector list через запятую,
# напр. ".foo, .bar > span") в list[ParsedSelector] — по одному ParsedSelector
# на каждый top-level селектор до запятой. Учитывает вложенные скобки
# (:not(), :is() и т.д.) при разбиении по запятым — та же логика, что уже
# проверена и работает в parser/css.py для specificity (_split_top_level_commas),
# но здесь она должна дать полноценные структуры, не просто посчитать числа.
cpdef list parse_selector_list(str selector_text)

# Проверяет, совпадает ли node с selector — обходит segments справа налево,
# поднимаясь по dom.DOMNode.parent для COMBINATOR_DESCENDANT/CHILD и по
# dom.DOMNode.previous_sibling для COMBINATOR_ADJACENT/SIBLING.
cpdef bint matches(dom.DOMNode node, ParsedSelector selector)

# Проверяет, совпадают ли ВСЕ simple_selectors одновременно с одним node
# (без учёта комбинаторов/дерева — это внутренний шаг matches()).
cpdef bint matches_simple_selectors(dom.DOMNode node, list simple_selectors)

# Проходит all_rules (list[MatchedRule], все правила стилшита) и
# возвращает те, чей selector matches(node) — НЕ отсортированные, сортировка
# по cascade order (specificity, потом source_order) — задача
# apply_cascade, использующего этот список.
cdef list collect_matched_rules(dom.DOMNode node, list all_rules)

# Главная точка входа модуля — для одного узла: находит подходящие
# правила (collect_matched_rules), сортирует по cascade order (specificity
# DESC, source_order DESC — последнее правило с равной specificity
# побеждает), применяет declarations поверх box.make_default_computed_style(),
# резолвит inherited-свойства из parent_style там, где сам узел ничего не
# задал явно (напр. color наследуется по спеке, если не переопределён).
# parent_style=None для корневого узла документа (наследовать не от кого,
# берутся initial values).
# all_rules — либо list[MatchedRule] (полный перебор, как раньше), либо RuleIndex
# (build_rule_index): индекс правил по id/class/тегу самого правого compound-селектора.
cpdef box.ComputedStyle compute_style(dom.DOMNode node, object all_rules, box.ComputedStyle parent_style)

# compute_style с кэшем в node.cached_style: стиль пересчитывается, только если узел помечен
# style_dirty, сменился RuleIndex (serial) или force=True (родитель/сиблинги изменились).
cpdef box.ComputedStyle compute_style_cached(dom.DOMNode node, object index, box.ComputedStyle parent_style, bint force)

# Строит RuleIndex по списку MatchedRule (O(число правил)); результат нужно хранить и
# переиспользовать между раскладками — на его serial завязан кэш стилей узлов.
cpdef object build_rule_index(list all_rules)
