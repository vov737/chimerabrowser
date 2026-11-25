# layout/box.pyx — реализация Box/ComputedStyle поверх C-структур box.pxd.
#
# В этой сессии — фундамент: конструкторы, базовые геометрические хелперы
# (edge sums, box model арифметика margin/border/padding). Сам layout
# algorithm (block/inline flow, resolving % и auto) — следующий шаг,
# намеренно отделённый: сначала стабильная структура данных, потом логика
# над ней.
# Vibecoded with Claude Sonnet 5.5 on High effort

from libc.math cimport isnan
cimport js.dom as dom


cdef class ComputedStyle:
    """Реализация тела класса, объявленного в box.pxd. Без явного тела
    cdef class в .pyx (даже минимального, с одним __cinit__) Cython не
    генерирует property-геттеры/сеттеры для полей — декларация в .pxd
    только резервирует layout структуры в памяти и делает поля видимыми
    для C-уровня cimport из других модулей, но не создаёт Python-доступные
    атрибуты сама по себе. Это ловушка первого прохода: код скомпилировался
    и импортировался без ошибок, но каждое обращение к style.display
    кидало AttributeError — потому что не было property-обёртки вообще."""

    def __cinit__(self):
        self.display = DisplayType.DISPLAY_INLINE
        self.position = PositionType.POSITION_STATIC
        self.width = NAN
        self.height = NAN
        self.margin = EdgeValues(top=0, right=0, bottom=0, left=0)
        self.padding = EdgeValues(top=0, right=0, bottom=0, left=0)
        self.border_width = EdgeValues(top=0, right=0, bottom=0, left=0)
        self.font_size = 16.0
        self.color = "black"
        self.background_color = "transparent"
        self.flex_direction = FlexDirection.FLEX_DIRECTION_ROW
        self.flex_grow = 0.0
        self.flex_shrink = 1.0
        self.flex_basis = NAN


cdef class Box:
    """Реализация тела класса Box — см. комментарий в ComputedStyle.__cinit__
    про необходимость явного тела cdef class в .pyx."""

    def __cinit__(self):
        self.dom_node = None
        self.style = None
        self.parent = None
        self.children = []
        self.x = 0.0
        self.y = 0.0
        self.content_width = 0.0
        self.content_height = 0.0
        self.main_axis_size = 0.0
        self.cross_axis_size = 0.0


cpdef ComputedStyle make_default_computed_style():
    """Начальные (initial) значения CSS-свойств по спеке — то, с чего
    cascade стартует ПЕРЕД применением любых правил и до inheritance.
    display=INLINE и position=STATIC — реальные CSS initial values;
    остальные geometry-поля NAN (auto), margin/padding/border 0 (initial
    для них действительно 0, в отличие от width/height).

    С учётом того, что __cinit__ теперь уже расставляет ровно эти же
    default-значения, эта функция технически эквивалентна ComputedStyle() —
    оставлена отдельной функцией для явного, самодокументирующегося имени
    в вызывающем коде (cascade.pyx) и на случай будущей расходимости между
    "объектным default" и "CSS initial value", если тут появится разница."""
    style = ComputedStyle()
    style.display = DisplayType.DISPLAY_INLINE

    style.position = PositionType.POSITION_STATIC
    style.width = NAN
    style.height = NAN
    style.margin = EdgeValues(top=0, right=0, bottom=0, left=0)
    style.padding = EdgeValues(top=0, right=0, bottom=0, left=0)
    style.border_width = EdgeValues(top=0, right=0, bottom=0, left=0)
    style.font_size = 16.0  # CSS initial value для font-size на верхнем уровне (browser default)
    style.color = "black"
    style.background_color = "transparent"
    style.flex_direction = FlexDirection.FLEX_DIRECTION_ROW
    style.flex_grow = 0.0
    style.flex_shrink = 1.0
    style.flex_basis = NAN
    return style


cpdef Box make_box(dom.DOMNode node, ComputedStyle style):
    """Создаёт Box для конкретного DOM-узла с уже вычисленным стилем
    (вычисление стиля — задача cascade.pyx, сюда приходит готовый
    результат). Не связывает с parent/children сама — это делает
    вызывающий код при построении дерева (box.pyx, следующий шаг),
    т.к. порядок построения (сверху вниз или наоборот) — решение
    самого layout-алгоритма, не конструктора Box."""
    box = Box()
    box.dom_node = node
    box.style = style
    box.parent = None
    box.children = []
    box.x = 0.0
    box.y = 0.0
    box.content_width = 0.0
    box.content_height = 0.0
    box.main_axis_size = 0.0
    box.cross_axis_size = 0.0
    box.text_glyph_runs = None
    box.image_url = None
    box.intrinsic_width = NAN
    box.intrinsic_height = NAN
    return box


cpdef Box make_anonymous_box(ComputedStyle style):
    """Anonymous box (CSS2 §9.2.1.1) — не привязан ни к какому DOM-узлу
    (dom_node=None). Нужен, когда inline-контент оказывается вперемешку
    с block-контентом внутри одного родителя — спека требует обернуть
    последовательности inline-контента в анонимные block box'ы, чтобы
    сохранить консистентность block formatting context."""
    box = Box()
    box.dom_node = None
    box.style = style
    box.parent = None
    box.children = []
    box.x = 0.0
    box.y = 0.0
    box.content_width = 0.0
    box.content_height = 0.0
    box.main_axis_size = 0.0
    box.cross_axis_size = 0.0
    box.text_glyph_runs = None
    box.image_url = None
    box.intrinsic_width = NAN
    box.intrinsic_height = NAN
    return box


# ------------------------------------------------------------------ #
# Box model арифметика (CSS2 §8 box model): переводы между content/
# padding/border/margin box размерами. Используется и box.pyx (block/
# inline layout), и flex.pyx (для main/cross axis size resolution) —
# отсюда вынесено в общий box.pyx, а не продублировано в обоих местах.
# ------------------------------------------------------------------ #

cpdef double edge_horizontal(EdgeValues edges) noexcept:
    return edges.left + edges.right


cpdef double edge_vertical(EdgeValues edges) noexcept:
    return edges.top + edges.bottom


cpdef double border_box_width(Box box) noexcept:
    """content + padding + border, по горизонтали. NAN content_width
    (не должно происходить после layout-прохода, но проверяем явно —
    NAN арифметика распространяется молча, лучше явный сигнал в отладке,
    чем тихо неверная geometry дальше по дереву) пропускается как 0."""
    cdef double content = 0.0 if isnan(box.content_width) else box.content_width
    return (
        content
        + edge_horizontal(box.style.padding)
        + edge_horizontal(box.style.border_width)
    )


cpdef double border_box_height(Box box) noexcept:
    cdef double content = 0.0 if isnan(box.content_height) else box.content_height
    return (
        content
        + edge_vertical(box.style.padding)
        + edge_vertical(box.style.border_width)
    )


cpdef double margin_box_width(Box box) noexcept:
    return border_box_width(box) + edge_horizontal(box.style.margin)


cpdef double margin_box_height(Box box) noexcept:
    return border_box_height(box) + edge_vertical(box.style.margin)


# ---------------------------------------------------------------------- #
# Block/inline layout algorithm (CSS2.1 §9, упрощённо — см. ограничения
# ниже). Реализовано ПОСЛЕ структуры данных (Box/ComputedStyle) намеренно
# отдельным шагом (см. историю предыдущей сессии) — сначала стабильный
# контракт, потом логика над ним.
#
# ОБЪЁМ ЭТОЙ СЕССИИ (см. историю сессии):
#   - Block formatting context: вертикальный stacking блочных боксов,
#     ПРАВИЛЬНЫЙ (не наивный, как временный костыль в gui/tab_widget.py,
#     который этот код должен заменить) width:auto resolution через
#     containing block, margin collapsing по CSS2 §8.3.1.
#   - Inline formatting context: базовый word-wrap текста — слова
#     переносятся на новую строку, когда не помещаются по ширине,
#     измерение ширины через paint.text.shape_and_rasterize_run (реальные
#     метрики шрифта, не приближение по количеству символов).
#
# НЕ В ОБЪЁМЕ (осознанные ограничения, не баги):
#   - Percentage units (%) для width/height — ComputedStyle хранит их как
#     NAN (см. box.pxd), нет отдельного "это % или auto" различения на
#     уровне cascade в этой кодовой базе ещё — добавится вместе с %-
#     резолвом как отдельная будущая доработка cascade+layout совместно.
#   - display:inline-block — трактуется как DISPLAY_BLOCK (тот же код
#     path), т.к. настоящий inline-block (участвует в inline flow
#     родителя, но сам formatting context блочный внутри) требует более
#     сложного взаимодействия block/inline алгоритмов, чем оправдано для
#     первого прохода.
#   - text-align, line-height как настоящее CSS-свойство (сейчас
#     приближение font_size * 1.2, как и в костыле) — донастройка
#     типографики отдельным шагом.
#   - Bidi/RTL текст в word-wrap: shape_and_rasterize_run вызывается с
#     is_rtl=False всегда (см. _measure_word ниже) — соответствует уже
#     заявленному объёму "базовый RTL" в paint/text.pyx, не полный
#     Unicode Bidi Algorithm.
# ---------------------------------------------------------------------- #

_SKIP_TAGS = frozenset({"script", "style", "head", "meta", "link", "title"})
# Служебные/невизуальные теги — их поддерево не участвует в layout вообще
# (тот же список, что был в gui/tab_widget.py костыле — теперь живёт
# здесь, единственный источник истины для layout-уровня решения "что
# вообще рендерится на странице").

_LINE_HEIGHT_FACTOR = 1.2  # приближение line-height: normal (см. ограничения выше)


cpdef Box layout_document(dom.DOMNode dom_root, object all_rules, double viewport_width,
                             object text_engine, object default_font, object glyph_cache = None,
                             object image_resolver = None):
    """Главная точка входа. Строит cascade + box tree + вычисляет
    геометрию за один проход (единственный публичный вызов, который
    нужен вызывающему коду — gui/tab_widget.py вызывает ТОЛЬКО эту
    функцию).

    text_engine/default_font — уже инициализированные объекты из
    paint.text.init_text_engine()/load_font() (та же передаточная
    конвенция, что paint.painter.paint_box_tree уже использует — layout
    НЕ создаёт свой text engine, т.к. тот один на процесс, не на один
    вызов layout, см. docstring в paint/text.pyx).

    glyph_cache — опциональный duck-typed объект с методом
    shape_and_rasterize_cached(font, text, is_rtl, script) — см.
    paint/glyph_cache.py:GlyphCache. НЕ типизирован как конкретный класс
    (сознательно object, не cimport paint.glyph_cache — тот вообще не
    Cython-модуль, обычный .py файл, cimport для него не имеет смысла) —
    просто вызывается его метод, если объект передан. None (дефолт) —
    используется paint.text.shape_and_rasterize_run напрямую БЕЗ кэша
    (обратная совместимость и для случаев, где кэш не нужен/не создан —
    см. paint/glyph_cache.py docstring про честный performance профиль:
    кэш выгоден не всегда, вызывающий код explicit решает, передавать
    его или нет).

    image_resolver — опциональный callable `(node: DOMNode) -> (url: str | None, natural_width: float,
    natural_height: float)` для <img> (replaced-элементы): TabWidget по src определяет абсолютный URL
    и, если картинка уже загружена, её естественный размер (0.0, 0.0 — неизвестен). Layout сам в
    сеть/декодеры не ходит — тот же принцип, что у glyph_cache: зависимость приходит снаружи. Без
    resolver'а <img> раскладывается как обычный пустой блок (прежнее поведение).

    ВАЖНО: если glyph_cache передан (не None), default_font ОБЯЗАН быть
    paint.glyph_cache.CachedFont (результат load_font_cached), НЕ сырой
    объект из paint.text.load_font напрямую — GlyphCache.
    shape_and_rasterize_cached читает font.font_path/font.font_size_px
    для построения ключа кэша, которых нет на сыром объекте шрифта (см.
    paint/glyph_cache.py docstring про то, почему они не извлекаются из
    самого объекта). Если glyph_cache=None — default_font наоборот
    должен быть сырым объектом paint.text.load_font (CachedFont в этом
    случае просто не нужен, но и не подходит напрямую в
    text_mod.shape_and_rasterize_run, который ожидает сырой font)."""
    # Ленивый import (не cimport) paint.text — см. историю сессии:
    # cimport потребовал бы линковки FreeType/HarfBuzz в Extension
    # layout.box в setup.py, что усложнило бы сборку ради функции,
    # которая и так не в горячем пути (word-wrap измерение — забота
    # редкая относительно объёма остального layout-кода).
    from paint import text as text_mod

    # cascade импортируется здесь, а не на уровне модуля — layout/cascade.pyx
    # сам cimport'ит layout.box (см. cascade.pxd), поэтому обратный cimport
    # box -> cascade на уровне модуля дал бы циклическую зависимость при
    # компиляции. Обычный Python-level import внутри функции читает уже
    # полностью инициализированный модуль cascade к моменту первого
    # вызова layout_document (import происходит один раз, при первом
    # вызове, не на каждый вызов — стандартное поведение Python import
    # system с кэшированием sys.modules).
    from layout import cascade as cascade_mod

    # all_rules: либо готовый RuleIndex (так вызывает TabWidget — индекс живёт между раскладками,
    # и на него завязан кэш стилей узлов), либо list[MatchedRule] — тогда строим индекс здесь.
    if type(all_rules) is not cascade_mod.RuleIndex:
        all_rules = cascade_mod.build_rule_index(<list>all_rules)

    cdef object prev_root_style = dom_root.cached_style
    cdef ComputedStyle root_style = <ComputedStyle>cascade_mod.compute_style_cached(
        dom_root, all_rules, make_default_computed_style(), False
    )
    cdef bint root_force = (root_style is not prev_root_style) or (dom_root.kids_dirty and all_rules.has_sibling_deps)
    dom_root.kids_dirty = False
    root_box = make_box(dom_root, root_style)
    root_box.x = 0.0
    root_box.y = 0.0
    root_box.content_width = viewport_width
    root_box.children = []

    cursor_y = _layout_block_children(
        dom_root, root_style, all_rules, viewport_width, root_box, cascade_mod, text_mod,
        text_engine, default_font, glyph_cache, root_force, image_resolver,
    )
    root_box.content_height = cursor_y
    return root_box


cdef double _resolve_width(ComputedStyle style, double containing_block_width) noexcept:
    """CSS2.1 §10.3.3 (block-level, non-replaced elements): если width не
    auto — используем его напрямую (уже px, см. ComputedStyle contract).
    Если auto — width заполняет containing block ЗА ВЫЧЕТОМ margin/
    border/padding по горизонтали (spec: margin-left + border-left-width
    + padding-left + width + padding-right + border-right-width +
    margin-right = containing block width, при auto width — оно "тянет"
    оставшееся пространство)."""
    if not isnan(style.width):
        return style.width

    cdef double non_content = (
        edge_horizontal(style.margin)
        + edge_horizontal(style.border_width)
        + edge_horizontal(style.padding)
    )
    cdef double result = containing_block_width - non_content
    return result if result > 0.0 else 0.0


cdef double _attr_px(dom.DOMNode node, str name):
    """HTML-атрибут width/height как px ("120" или "120px"); NAN — нет атрибута или это не число
    (проценты и т.п. не поддержаны: % в layout пока нигде не резолвятся)."""
    raw = node.attrs.get(name)
    if raw is None:
        return NAN
    raw = raw.strip().lower()
    if raw.endswith("px"):
        raw = raw[:-2].strip()
    if not raw or not raw.replace(".", "", 1).isdigit():
        return NAN
    return float(raw)


cdef void _setup_image_box(dom.DOMNode node, ComputedStyle style, Box b, double available_width,
                              object image_resolver):
    """Размер replaced-элемента <img> (CSS 2.1 §10.3.2 / §10.6.2, упрощённо):
      * width/height берутся из CSS, а если их нет — из HTML-атрибутов (презентационные подсказки
        имеют самый низкий приоритет);
      * заданы оба — используются как есть (так страница резервирует место ДО загрузки картинки);
      * задан один — второй по пропорциям картинки (естественным, а без них — по атрибутам);
      * не задан ни один — естественный размер, а если картинка ещё не загружена — 0x0;
      * итоговая ширина не больше доступной: имитация вездесущего `img { max-width: 100% }` —
        проценты cascade пока не понимает, а без ограничения широкие фото вылезали бы за экран.
        Высота при этом масштабируется пропорционально."""
    cdef double nat_w = 0.0
    cdef double nat_h = 0.0
    cdef double w
    cdef double h
    cdef double ratio = NAN
    cdef double max_w
    cdef double f
    cdef bint known

    url = None
    try:
        url, nat_w, nat_h = image_resolver(node)
    except Exception:  # noqa: BLE001 — resolver не должен ронять layout (вызывается из noexcept-цепочки)
        url, nat_w, nat_h = None, 0.0, 0.0
    b.image_url = url
    known = nat_w > 0.0 and nat_h > 0.0
    if known:
        b.intrinsic_width = nat_w
        b.intrinsic_height = nat_h

    w = style.width if not isnan(style.width) else _attr_px(node, "width")
    h = style.height if not isnan(style.height) else _attr_px(node, "height")

    if known:
        ratio = nat_w / nat_h
    elif not isnan(w) and not isnan(h) and h > 0.0:
        ratio = w / h

    if isnan(w) and isnan(h):
        if known:
            w = nat_w
            h = nat_h
        else:
            w = 0.0
            h = 0.0
    elif isnan(h):
        h = w / ratio if (not isnan(ratio) and ratio > 0.0) else 0.0
    elif isnan(w):
        w = h * ratio if (not isnan(ratio) and ratio > 0.0) else 0.0

    max_w = available_width - (
        edge_horizontal(style.margin) + edge_horizontal(style.border_width) + edge_horizontal(style.padding)
    )
    if max_w < 0.0:
        max_w = 0.0
    if w > max_w and w > 0.0:
        f = max_w / w
        w = max_w
        h = h * f

    b.content_width = w
    b.content_height = h


cdef tuple _collapse_margins(double prev_margin_bottom, double next_margin_top):
    """CSS2.1 §8.3.1 margin collapsing (упрощённый случай — adjoining
    siblings ТОЛЬКО, без collapsing через parent/child boundaries или
    empty block edge cases, которые спека тоже описывает, но которые
    редко влияют на практическую вёрстку настолько, чтобы оправдать
    сложность первого прохода). Оба margin неотрицательны в этой
    кодовой базе (CSS парсер/cascade не поддерживают отрицательные
    margin в этой версии) — collapsed = max(a, b), не sum(a, b), что и
    отличает это от наивного costylя, где margin просто суммировались.
    Возвращает (collapsed_margin, effective_prev_margin_bottom) — второе
    значение НЕ используется сейчас (оставлено для будущего, если
    понадобится знать, "сколько из margin съедено collapsing" отдельно),
    первое — то, что реально нужно применить между двумя соседними
    блоками."""
    return (max(prev_margin_bottom, next_margin_top), prev_margin_bottom)


cdef bint _is_text_node(dom.DOMNode node) noexcept:
    return node.node_type == dom.NodeType.TEXT_NODE


cdef object _measure_word(str word, object text_mod, object default_font, object glyph_cache):
    """Возвращает paint.text.ShapedRun (тот же тип, что shape_and_rasterize_run отдаёт
    напрямую; .width — готовая ширина слова, .glyphs — пары (GlyphPos, GlyphRaster)) для
    ОДНОГО слова — вызывается и для измерения ширины здесь, и повторно из
    paint/painter.pyx для реального рендера того же текста. Если
    glyph_cache передан (см. paint/glyph_cache.py) — идёт через него
    (потенциальный cache hit на повторный вызов ТОГО ЖЕ слова тем же
    шрифтом, включая между layout и paint проходами одной страницы);
    иначе — прямой вызов text_mod.shape_and_rasterize_run без кэша (см.
    docstring layout_document про то, когда кэш стоит передавать, а
    когда нет — честный performance профиль в paint/glyph_cache.py).
    is_rtl=False, script="Latn" всегда — см. ограничения объёма модуля."""
    if glyph_cache is not None:
        return glyph_cache.shape_and_rasterize_cached(default_font, word, False, "Latn")
    return text_mod.shape_and_rasterize_run(default_font, word, False, "Latn")


cdef double _layout_inline_text(
    str text_content,
    ComputedStyle style,
    double available_width,
    Box parent_box,
    double start_y,
    object text_mod,
    object default_font,
    object glyph_cache,
) noexcept:
    """Word-wrap: разбивает text_content на слова по пробелам (упрощённо —
    настоящий UAX#14 line breaking algorithm с учётом языковых особенностей
    восточноазиатских скриптов, дефисов, неразрывных пробелов и т.п. — вне
    объёма), измеряет каждое слово через _measure_word (glyph_cache-aware,
    см. docstring _measure_word), и создаёт ОДИН anonymous text Box НА
    КАЖДУЮ СТРОКУ (не на каждое слово — иначе paint/painter.pyx пришлось
    бы отдельно позиционировать множество крошечных box'ов по X внутри
    строки, что не соответствует контракту paint.painter, ожидающему один
    DRAW_TEXT_RUN на текстовый Box). Пробел между словами не растеризуется
    как отдельный глиф — его ширина приближена как доля font_size (грубое
    приближение пробела, настоящий замер через shape_and_rasterize_run(" ")
    было бы точнее, но не критично для видимого результата на этом этапе)."""
    words = text_content.split()
    if not words:
        return start_y

    cdef double space_width = style.font_size * 0.28   # приближение ширины пробела
                                                          # относительно font_size (типичное
                                                          # соотношение для большинства
                                                          # пропорциональных латинских шрифтов)
    cdef double line_height = style.font_size * _LINE_HEIGHT_FACTOR
    cdef double cursor_y = start_y

    cdef list current_line_words = []
    cdef double current_line_width = 0.0
    cdef list current_line_glyph_runs = []

    cdef object word_glyphs   # ShapedRun
    cdef double word_width

    for word in words:
        word_glyphs = _measure_word(word, text_mod, default_font, glyph_cache)
        word_width = word_glyphs.width   # посчитана один раз при шейпинге/кэшировании, не суммируем по глифам

        # Проверка переполнения ПЕРЕД добавлением слова — если строка уже
        # не пуста и новое слово не помещается, сначала фиксируем текущую
        # строку как готовый Box, потом начинаем новую с этого слова.
        if current_line_words and (current_line_width + space_width + word_width) > available_width:
            cursor_y = _flush_text_line(
                current_line_words, current_line_glyph_runs, style, parent_box, cursor_y, line_height
            )
            current_line_words = []
            current_line_glyph_runs = []
            current_line_width = 0.0

        if current_line_words:
            current_line_width += space_width
        current_line_words.append(word)
        current_line_glyph_runs.append(word_glyphs)
        current_line_width += word_width

    if current_line_words:
        cursor_y = _flush_text_line(
            current_line_words, current_line_glyph_runs, style, parent_box, cursor_y, line_height
        )

    return cursor_y


cdef double _flush_text_line(list line_words, list line_glyph_runs, ComputedStyle style,
                                Box parent_box, double y, double line_height) noexcept:
    """Создаёт один anonymous TEXT_NODE Box для готовой строки. line_text
    (join через пробел) хранится в dom_node.text_content для совместимости
    (напр. будущий текстовый поиск на странице, accessibility — код,
    которому нужен ПРОСТО текст, не глифы), НО реальный рендер в
    paint/painter.pyx ИДЁТ ЧЕРЕЗ line_box.text_glyph_runs (см. box.pxd
    докstring про то, почему это устраняет повторный шейпинг — раньше
    здесь стоял комментарий "paint вызывает shape_and_rasterize_run заново
    на этот текст целиком", это и было источником архитектурного бага
    двойного несовпадающего кэш-ключа, теперь исправлено).

    Anonymous ЗДЕСЬ означает dom_node — СИНТЕТИЧЕСКИЙ TEXT_NODE с текстом
    строки (не None, как обычно у anonymous box) — paint.painter._is_text_box
    проверяет именно dom_node.node_type == TEXT_NODE, поэтому синтетический
    TEXT_NODE необходим, чтобы paint/ вообще распознал этот Box как
    текстовый и вызвал текстовый рендер путь."""
    line_text = " ".join(line_words)

    line_dom_node = dom.DOMNode()
    line_dom_node.node_type = dom.NodeType.TEXT_NODE
    line_dom_node.text_content = line_text

    line_box = make_box(line_dom_node, style)
    line_box.x = 0.0
    line_box.y = y
    line_box.content_width = _word_width_total(line_glyph_runs, style)
    line_box.content_height = line_height
    # (word, glyphs) пары в ПОРЯДКЕ ПОЯВЛЕНИЯ — line_words и line_glyph_runs
    # параллельные списки той же длины (см. _layout_inline_text, где оба
    # append'ятся синхронно на каждой итерации цикла по словам).
    line_box.text_glyph_runs = list(zip(line_words, line_glyph_runs))
    parent_box.children.append(line_box)

    return y + line_height


cdef double _word_width_total(list line_glyph_runs, ComputedStyle style) noexcept:
    cdef double total = 0.0
    cdef bint first = True
    cdef double space_width = style.font_size * 0.28
    for run in line_glyph_runs:
        if not first:
            total += space_width
        total += run.width
        first = False
    return total


cdef double _layout_block_children(
    dom.DOMNode parent_dom,
    ComputedStyle parent_style,
    object all_rules,
    double available_width,
    Box parent_box,
    object cascade_mod,
    object text_mod,
    object text_engine,
    object default_font,
    object glyph_cache,
    bint force_children,
    object image_resolver,
) noexcept:
    """Раскладывает детей parent_dom вертикально (block formatting
    context) внутри parent_box, с margin collapsing между
    последовательными siblings (CSS2 §8.3.1) и правильным width:auto
    resolution (см. _resolve_width). Текстовые дети идут через
    _layout_inline_text (word-wrap), элементы — рекурсивно через этот же
    метод для ИХ детей. glyph_cache — см. docstring layout_document,
    прокидывается без изменений через всю рекурсию до _measure_word."""
    cdef double cursor_y = 0.0
    cdef double prev_margin_bottom = 0.0
    cdef bint prev_was_block = False
    cdef ComputedStyle child_style
    cdef Box child_box
    cdef double inner_height
    cdef object prev_style
    cdef bint child_force
    cdef bint is_image

    for child_dom in parent_dom.children:
        if child_dom.node_type == dom.NodeType.ELEMENT_NODE and child_dom.tag in _SKIP_TAGS:
            continue

        if child_dom.node_type != dom.NodeType.ELEMENT_NODE and not _is_text_node(child_dom):
            continue  # комментарии (createComment) и прочие не-элементы в раскладке не участвуют

        if _is_text_node(child_dom):
            if not child_dom.text_content or not child_dom.text_content.strip():
                continue  # пустой/whitespace-only текстовый узел — не создаёт строк вообще
            cursor_y = _layout_inline_text(
                child_dom.text_content, parent_style, available_width, parent_box, cursor_y,
                text_mod, default_font, glyph_cache,
            )
            prev_was_block = False
            prev_margin_bottom = 0.0
            continue

        # Кэш стиля (cascade.compute_style_cached): пересчёт только у «грязных» узлов или если
        # пересчитан родитель/изменился состав сиблингов. Объект ComputedStyle после вычисления
        # никем не мутируется, поэтому его безопасно переиспользовать в следующей раскладке.
        prev_style = child_dom.cached_style
        child_style = <ComputedStyle>cascade_mod.compute_style_cached(child_dom, all_rules, parent_style, force_children)
        child_force = (child_style is not prev_style) or (child_dom.kids_dirty and all_rules.has_sibling_deps)
        child_dom.kids_dirty = False
        if child_style.display == DisplayType.DISPLAY_NONE:
            continue

        child_box = make_box(child_dom, child_style)
        child_box.children = []
        is_image = False
        if image_resolver is not None and child_dom.tag == "img":
            _setup_image_box(child_dom, child_style, child_box, available_width, image_resolver)
            is_image = True
        else:
            child_box.content_width = _resolve_width(child_style, available_width)

        # --- Margin collapsing между ЭТИМ блоком и предыдущим siblings ---
        if prev_was_block:
            collapsed, _ = _collapse_margins(prev_margin_bottom, child_style.margin.top)
            cursor_y += collapsed
        else:
            # Первый блочный child — его margin-top НЕ схлопывается с
            # margin предыдущего элемента (такового просто нет), но по
            # CSS2 §8.3.1 может схлопнуться с margin-top РОДИТЕЛЯ, если
            # у родителя нет border/padding — этот случай (parent/first-child
            # collapsing) сознательно ОПУЩЕН как более редкий и более
            # рискованный для визуальной регрессии, чем adjoining-siblings
            # collapsing выше, который покрывает подавляющее большинство
            # реальной вёрстки (параграфы, заголовки друг за другом).
            cursor_y += child_style.margin.top

        child_box.x = child_style.margin.left
        child_box.y = cursor_y

        if is_image:
            inner_height = child_box.content_height     # replaced-элемент: высота уже посчитана, детей нет
        else:
            inner_height = _layout_block_children(
                child_dom, child_style, all_rules, child_box.content_width, child_box,
                cascade_mod, text_mod, text_engine, default_font, glyph_cache, child_force,
                image_resolver,
            )
        child_box.content_height = inner_height

        cursor_y += border_box_height(child_box)
        prev_margin_bottom = child_style.margin.bottom
        prev_was_block = True

        parent_box.children.append(child_box)

    return cursor_y
