# layout/box.pxd — C-структуры box model для layout/box.pyx и layout/flex.pyx.
#
# Контракт модуля (см. ARCHITECTURE.md): экспортирует Box (cdef class) как
# публичный C-совместимый интерфейс для paint/ — тот читает вычисленную
# геометрию напрямую через .pxd, без атрибутного Python-поиска. layout/box.pyx
# и layout/flex.pyx оба пишут в эту структуру (box.pyx для block/inline
# алгоритма, flex.pyx для display:flex) — общая C-структура, разные
# алгоритмы заполнения geometry-полей.
#
# Модель владения памятью: как и js/dom.pyx (решение зафиксировано в истории
# сессии), Box — cdef class с автоматическим Python refcounting, не сырой
# malloc/free. dom.py уже хранит layout_box_ptr как opaque void* на самом
# DOMNode — Box НЕ хранит обратную ссылку через тот же механизм (Box.dom_node
# — обычная cdef public ссылка, безопасная благодаря refcounting), а
# DOMNode.layout_box_ptr используется только с C-стороны для быстрой
# проверки "есть ли уже box у этого узла" без обхода Python-объекта.
# Vibecoded with Claude Sonnet 5.5 on High effort

from libc.stdint cimport int32_t
cimport js.dom as dom


# NAN используется как sentinel для "не задано"/"auto" в float-полях —
# стандартный приём в C-based layout движках (Facebook Yoga и др.): один
# бит-паттерн, естественно распространяющийся через арифметику (NaN + x ==
# NaN), что упрощает debugging незаполненной геометрии — просто проверить
# isnan(), а не городить отдельный bool "is_auto" рядом с каждым полем.
cdef extern from "math.h":
    double NAN
    bint isnan(double x)


cpdef enum DisplayType:
    DISPLAY_NONE = 0        # display: none — узел не участвует в layout вообще,
                              # box для него либо не создаётся, либо создаётся
                              # но пропускается на paint-проходе (решение —
                              # за box.pyx, здесь просто значение enum)
    DISPLAY_BLOCK = 1
    DISPLAY_INLINE = 2
    DISPLAY_INLINE_BLOCK = 3
    DISPLAY_FLEX = 4         # обрабатывается layout/flex.pyx, не box.pyx напрямую
    DISPLAY_ANONYMOUS = 5    # anonymous box — не соответствует ни одному DOM-узлу
                              # напрямую (CSS2 §9.2.1.1: inline-контент внутри
                              # block-родителя оборачивается в анонимный block box)


cpdef enum PositionType:
    POSITION_STATIC = 0
    POSITION_RELATIVE = 1
    POSITION_ABSOLUTE = 2
    POSITION_FIXED = 3


# flex-direction (CSS Flexible Box Layout §5.1) — задаёт main axis
# flex-контейнера. ROW/ROW_REVERSE — main axis горизонтальна (как обычный
# inline flow), COLUMN/COLUMN_REVERSE — main axis вертикальна. *_REVERSE
# варианты меняют порядок укладки flex-items вдоль main axis на обратный,
# НЕ меняют направление самой оси (row-reverse — всё ещё горизонтальная
# main axis, просто первый item справа, а не слева).
cpdef enum FlexDirection:
    FLEX_DIRECTION_ROW = 0             # initial value по спеке
    FLEX_DIRECTION_ROW_REVERSE = 1
    FLEX_DIRECTION_COLUMN = 2
    FLEX_DIRECTION_COLUMN_REVERSE = 3


# ------------------------------------------------------------------ #
# EdgeValues — четыре стороны (top/right/bottom/left), общая структура
# для margin/padding/border-width — экономит объявление трёх почти
# одинаковых наборов из 4 полей каждый.
# ------------------------------------------------------------------ #

ctypedef struct EdgeValues:
    double top
    double right
    double bottom
    double left

# ВАЖНО (найдено на этапе тестирования box.pyx): при доступе к полю типа
# EdgeValues из Python-кода (напр. computed_style.margin) Cython отдаёт
# СНИМОК структуры, а не мутируемую ссылку на C-память — то есть
# `style.margin.left = 10.0` пишет в промежуточную Python-копию (dict) и
# НЕ отражается на реальном поле структуры. Единственный рабочий способ
# из Python — присвоить всю структуру целиком:
#   style.margin = {"top": 0, "right": 10, "bottom": 0, "left": 10}
# Внутри .pyx/.pxd кода (cdef-уровень) прямая мутация полей работает как
# ожидается (box.style.margin.left = 10.0 меняет реальную C-память) — эта
# ловушка касается только доступа СНАРУЖИ Cython, через обычный Python-код.


cdef class ComputedStyle:
    """
    Итог cascade (см. layout/cascade.pyx) — конкретные разрешённые значения
    CSS-свойств для одного узла, ПОСЛЕ matching+specificity+inheritance.
    Не сырые CSSDeclaration из parser/css.py (те — текст + specificity
    правила, ещё не применённого ни к какому конкретному узлу).

    Единицы измерения на этом этапе: px уже приведены к double напрямую;
    % и другие относительные единицы (em, vh, vw, ...) остаются NaN здесь
    и резолвятся уже в box.pyx/flex.pyx на layout-проходе, т.к. их
    абсолютное значение зависит от геометрии родителя/viewport, которая
    ComputedStyle сам по себе не знает (ComputedStyle — per-node, layout —
    per-tree с контекстом).
    """

    cdef public DisplayType display
    cdef public PositionType position

    cdef public double width         # NAN = auto
    cdef public double height        # NAN = auto

    cdef public EdgeValues margin
    cdef public EdgeValues padding
    cdef public EdgeValues border_width

    cdef public double font_size      # px, для em-резолва и inline-текста в будущем paint/text.pyx
    cdef public str color              # CSS color как строка ("#rrggbb", "red", "rgb(...)") —
                                         # разбор в RGBA int тут не нужен, это забота paint/
    cdef public str background_color

    # -------------------------------------------------------------- #
    # Flexbox (CSS Flexible Box Layout) — свойства КОНТЕЙНЕРА
    # (display: flex) и свойства ITEM'а (детей flex-контейнера) хранятся
    # на одном и том же ComputedStyle, как и остальные CSS-свойства в
    # этой кодовой базе (ComputedStyle — per-node, не per-role) — flex.pyx
    # сам читает flex_direction с Box.style родителя-контейнера и
    # flex_grow/shrink/basis с Box.style каждого ребёнка-item'а.
    #
    # justify-content/align-items/align-self/align-content/gap/flex-wrap
    # ОТЛОЖЕНЫ на следующую сессию (донастройка alignment после базового
    # main/cross axis resolution + grow/shrink/basis, см. историю сессии) —
    # сознательно не добавлены здесь, чтобы не заводить неиспользуемые
    # поля раньше, чем появится код, который их читает/пишет.
    # -------------------------------------------------------------- #

    cdef public FlexDirection flex_direction   # свойство КОНТЕЙНЕРА, initial = ROW

    cdef public double flex_grow    # свойство ITEM'а, initial = 0 (не растёт по умолчанию)
    cdef public double flex_shrink  # свойство ITEM'а, initial = 1 (сжимается по умолчанию)
    cdef public double flex_basis   # свойство ITEM'а, px уже приведено, NAN = auto (initial value)
                                      # "auto" по спеке означает "смотри на width/height вдоль
                                      # main axis" — резолв auto->конкретное число это задача
                                      # flex.pyx на layout-проходе, не cascade (тот же паттерн,
                                      # что и NAN=auto у width/height в этом же классе)


cdef class Box:
    """
    Один узел box tree. НЕ всегда 1:1 с DOMNode — anonymous boxes (см.
    DisplayType.DISPLAY_ANONYMOUS) не имеют dom_node вообще (None).
    """

    cdef public dom.DOMNode dom_node    # None для anonymous box
    cdef public ComputedStyle style

    cdef public Box parent
    cdef public list children            # list[Box]

    # -------------------------------------------------------------- #
    # Вычисленная геометрия (результат layout-прохода, box.pyx/flex.pyx
    # заполняют эти поля) — четыре вложенных прямоугольника box model:
    # margin box ⊃ border box ⊃ padding box ⊃ content box.
    # x/y — координаты content box относительно ближайшего containing
    # block (не абсолютные экранные координаты — те вычисляет уже paint/,
    # аккумулируя смещения при обходе дерева на растеризации).
    # -------------------------------------------------------------- #

    cdef public double x
    cdef public double y
    cdef public double content_width
    cdef public double content_height

    # Заготовка под flex.pyx: на flex-контейнерах после flex-layout прохода
    # main_axis_size/cross_axis_size дают быстрый доступ к финальным
    # размерам вдоль осей без пересчёта из content_width/height + flex-direction
    # каждый раз, когда paint/ или дальнейшие проходы (напр. absolute
    # positioning резолв) обращаются к размеру flex-item.
    cdef public double main_axis_size
    cdef public double cross_axis_size

    # ---------------------------------------------------------------- #
    # text_glyph_runs — ТОЛЬКО для текстовых box'ов (dom_node.node_type
    # == TEXT_NODE), None для всех остальных. См. историю сессии: раньше
    # layout/box.pyx (word-wrap измерение) и paint/painter.pyx (реальный
    # рендер) оба вызывали text.shape_and_rasterize_run на текст ОДНОЙ и
    # той же строки, но РАЗНЫМИ кусками (layout измерял отдельные слова,
    # paint рендерил всю строку целиком через " ".join(words)) — из-за
    # этого несовпадения ключей они НИКОГДА не хитовали один и тот же
    # результат в paint/glyph_cache.py, даже с кэшем включённым. Решение:
    # layout САМ заполняет text_glyph_runs списком (word, glyphs) —
    # список [(str, list[tuple[dict, dict]])] пар (слово + его посчитанные
    # HarfBuzz/FreeType глифы, см. paint.text.shape_and_rasterize_run
    # контракт) для КАЖДОГО слова строки В ПОРЯДКЕ ПОЯВЛЕНИЯ — paint/
    # НАПРЯМУЮ использует эти уже готовые глифы, позиционируя каждое
    # слово по x_advance с добавлением межсловных пробелов, БЕЗ повторного
    # обращения к shape_and_rasterize_run/shape_and_rasterize_cached
    # вообще. Это устраняет двойную работу полностью (не просто "кэш
    # попадает быстрее" — второго вызова HarfBuzz/FreeType не происходит
    # вообще), в отличие от прежнего подхода "оба слоя кэшируют, но по
    # разным ключам".
    cdef public list text_glyph_runs

    # ---------------------------------------------------------------- #
    # Replaced-элемент <img> (см. box.pyx:_setup_image_box). image_url — абсолютный URL
    # картинки (по нему GUI достаёт пиксели), None у всех остальных box'ов. intrinsic_* —
    # естественный размер загруженной картинки в px, NAN — размер ещё неизвестен (не загрузилась
    # или ошибка): тогда painter ничего не рисует, а размер box'а берётся из width/height
    # (CSS или HTML-атрибуты) либо 0x0.
    # ---------------------------------------------------------------- #
    cdef public str image_url
    cdef public double intrinsic_width
    cdef public double intrinsic_height


# ------------------------------------------------------------------ #
# Module-level функции-конструкторы (реализация в box.pyx). Объявлены
# здесь, а не только в box.pyx — без .pxd-декларации cimport из других
# модулей (напр. layout/cascade.pyx) их не видит: cimport даёт доступ
# ТОЛЬКО к тому, что явно объявлено в .pxd, не ко всему содержимому .pyx
# (это тот же принцип разделения interface/implementation, что и для
# cdef-методов классов — см. историю сессии про js/dom.pxd).
# ------------------------------------------------------------------ #

cpdef ComputedStyle make_default_computed_style()
cpdef Box make_box(dom.DOMNode node, ComputedStyle style)
cpdef Box make_anonymous_box(ComputedStyle style)

# Box model арифметика (реализация в box.pyx) — используется и box.pyx, и
# layout/flex.pyx (для main/cross axis size resolution). Объявлены здесь
# по той же причине, что make_box/make_anonymous_box выше: без .pxd-записи
# cimport из flex.pyx не видит эти cpdef-функции ("cimported module has no
# attribute" — найдено при первой попытке компиляции flex.pyx).
cpdef double edge_horizontal(EdgeValues edges) noexcept
cpdef double edge_vertical(EdgeValues edges) noexcept
cpdef double border_box_width(Box box) noexcept
cpdef double border_box_height(Box box) noexcept
cpdef double margin_box_width(Box box) noexcept
cpdef double margin_box_height(Box box) noexcept
