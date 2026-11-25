# layout/flex.pxd — C-декларации для Flexbox layout algorithm.
#
# Контракт модуля (см. ARCHITECTURE.md): реализует CSS Flexible Box Layout
# поверх ТЕХ ЖЕ C-структур, что и layout/box.pyx (layout.box.Box,
# layout.box.ComputedStyle) — отдельный АЛГОРИТМ заполнения geometry-полей
# (Box.x/y/content_width/content_height/main_axis_size/cross_axis_size)
# для поддерева, чей корень имеет style.display == DISPLAY_FLEX. Не строит
# сам Box tree (это уже сделано вызывающим кодом — box.pyx строит дерево
# из DOM+ComputedStyle, flex.pyx только заполняет геометрию для узлов
# display:flex и их прямых детей — flex-items).
#
# ОБЪЁМ ЭТОЙ СЕССИИ (см. историю сессии): single-line flex (БЕЗ
# flex-wrap), main/cross axis resolution, flex-grow/flex-shrink/flex-basis
# resolution по алгоритму CSS Flexible Box Layout §9.7 ("Resolving Flexible
# Lengths"). БЕЗ justify-content/align-items/align-self/align-content/gap —
# эти свойства пока не читаются (donastройка alignment в следующей сессии,
# см. ARCHITECTURE.md). Практическое следствие: flex-items текущей версии
# укладываются вплотную друг к другу от начала main axis (эквивалентно
# фиксированному justify-content: flex-start, align-items: stretch по
# cross axis) — это НЕ баг, а сознательно ограниченный первый проход.
# Vibecoded with Claude Sonnet 5.5 on High effort

from libc.stdint cimport int32_t
cimport layout.box as box


# ------------------------------------------------------------------ #
# Внутреннее представление одного flex-item в процессе resolve —
# промежуточное состояние алгоритма §9.7 (hypothetical main size,
# target main size после grow/shrink, frozen-флаг). Не часть публичного
# контракта наружу (paint/ и остальные модули видят только финальные
# Box.content_width/content_height/x/y, не эту структуру) — объявлено в
# .pxd, а не спрятано в .pyx, только чтобы cdef struct со всеми полями
# можно было использовать в cdef-функциях, объявленных ниже в этом же
# файле, без forward-declaration проблем.
# ------------------------------------------------------------------ #

ctypedef struct FlexItemState:
    double flex_base_size        # §9.2.3: резолв flex-basis (auto -> content/width/height)
    double hypothetical_main_size  # flex_base_size, зажатый в [min, max] (пока без min/max-*, см. ниже)
    double target_main_size      # РЕЗУЛЬТАТ после grow/shrink resolution (§9.7) — то, что реально
                                    # запишется в Box.content_width/height вдоль main axis
    double outer_main_margin     # сумма margin вдоль main axis (для occupied space / free space расчёта)
    double outer_cross_margin    # сумма margin вдоль cross axis
    bint frozen                  # §9.7 шаг 3 — item "заморожен" (больше не участвует в текущей
                                    # итерации grow/shrink loop), см. _resolve_flexible_lengths
    bint is_growing              # True — используем flex-grow в этой итерации, False — flex-shrink
                                   # (определяется один раз в начале §9.7 по знаку initial free space)


# ------------------------------------------------------------------ #
# Публичные функции модуля (реализация в flex.pyx)
# ------------------------------------------------------------------ #

# Главная точка входа: container — Box с уже вычисленным style
# (display == DISPLAY_FLEX обязателен, иначе UB на вызывающей стороне —
# проверка типа display это ответственность вызывающего кода, напр.
# будущего box.pyx layout-прохода, который решает, какой алгоритм вызвать
# для какого узла). container.children — уже построенные Box для каждого
# flex-item (по одному на видимого ребёнка исходного DOM-узла; anonymous
# box'ы для текстовых/inline-детей — та же логика, что и в block-layout,
# вне объёма этой функции, ожидается, что children уже подготовлены
# вызывающей стороной). available_main_size/available_cross_size —
# размер containing block вдоль main/cross осей (в px, уже резолвлен
# из % родителем — flex.pyx не резолвит % сам, получает готовые числа).
#
# После вызова: container.content_width/content_height заполнены (если
# были NAN/auto — теперь содержат sum занятого пространства по главной
# оси), и для КАЖДОГО ребёнка в container.children — x/y/content_width/
# content_height/main_axis_size/cross_axis_size.
cpdef void layout_flex_container(box.Box container, double available_main_size,
                                    double available_cross_size)

# Определяет, горизонтальна ли main axis для данного flex_direction —
# ROW/ROW_REVERSE -> True, COLUMN/COLUMN_REVERSE -> False. Вынесено в
# отдельную функцию, т.к. используется и в layout_flex_container, и в
# паре внутренних хелперов (резолв flex-basis смотрит на style.width для
# горизонтальной main axis, но на style.height для вертикальной).
cpdef bint is_main_axis_horizontal(box.FlexDirection direction) noexcept

# True для ROW_REVERSE/COLUMN_REVERSE — items укладываются с конца main
# axis, а не с начала.
cpdef bint is_main_axis_reversed(box.FlexDirection direction) noexcept
