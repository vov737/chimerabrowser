# layout/flex.pyx — реализация Flexbox layout algorithm поверх layout/box.pxd
# C-структур. См. layout/flex.pxd для контракта и объёма этой версии
# (single-line, grow/shrink/basis resolution, БЕЗ wrap/justify-content/
# align-items/align-self/gap).
#
# Реализует CSS Flexible Box Layout Module Level 1, §9 "Flex Layout
# Algorithm", шаги, релевантные объёму этой сессии:
#   §9.2  "Line Length Determination" (шаги 1-3: base size, hypothetical
#          size — БЕЗ шага про разбиение на flex lines, single-line here)
#   §9.7  "Resolving Flexible Lengths" — сам grow/shrink алгоритм
#   §9.4  "Cross Size Determination" — упрощённо: только stretch (initial
#          value align-items, единственное доведённое до конца поведение
#          без donastройки alignment)
#
# https://www.w3.org/TR/css-flexbox-1/#layout-algorithm — нумерация шагов
# в комментариях ниже соответствует этому документу.
# Vibecoded with Claude Sonnet 5.5 on High effort

from libc.math cimport isnan
cimport layout.box as box


cpdef bint is_main_axis_horizontal(box.FlexDirection direction) noexcept:
    return (
        direction == box.FlexDirection.FLEX_DIRECTION_ROW
        or direction == box.FlexDirection.FLEX_DIRECTION_ROW_REVERSE
    )


cpdef bint is_main_axis_reversed(box.FlexDirection direction) noexcept:
    return (
        direction == box.FlexDirection.FLEX_DIRECTION_ROW_REVERSE
        or direction == box.FlexDirection.FLEX_DIRECTION_COLUMN_REVERSE
    )


cdef double _resolve_flex_base_size(box.Box item, bint main_is_horizontal,
                                       double available_main_size) noexcept:
    """CSS Flexible Box Layout §9.2.3 "Determine the flex base size":
    если flex-basis не auto — используем его напрямую (шаг A). Если auto —
    смотрим на width (main_is_horizontal) или height (иначе) самого item'а
    (упрощённая версия шага B/C — полный алгоритм там учитывает ещё
    aspect-ratio и content-based sizing через intrinsic sizing алгоритм,
    что требует знания intrinsic content size — вне объёма этой сессии,
    т.к. текстовый layout/intrinsic sizing ещё не реализован в box.pyx).
    Если и width/height тоже auto (NAN) — как временное упрощение
    (окончательный резолв content-based size — задача следующей сессии,
    когда появится text/intrinsic sizing) базовый размер считается 0 —
    это НЕ по спеке (спека предписывает content size), но безопасный
    консервативный дефолт: 0 не даёт flex-item отъедать пространство,
    которое ему не принадлежит, и не ломает арифметику free space ниже
    (в отличие от, скажем, NAN, который молча испортил бы всю сумму)."""
    if not isnan(item.style.flex_basis):
        return item.style.flex_basis

    cdef double intrinsic = item.style.width if main_is_horizontal else item.style.height
    if not isnan(intrinsic):
        return intrinsic

    return 0.0


cdef double _outer_main_margin(box.Box item, bint main_is_horizontal) noexcept:
    if main_is_horizontal:
        return box.edge_horizontal(item.style.margin)
    return box.edge_vertical(item.style.margin)


cdef double _outer_cross_margin(box.Box item, bint main_is_horizontal) noexcept:
    # cross axis margin — просто margin вдоль ОСТАВШЕЙСЯ оси (если main
    # горизонтальна, cross вертикальна, и наоборот).
    if main_is_horizontal:
        return box.edge_vertical(item.style.margin)
    return box.edge_horizontal(item.style.margin)


cdef void _resolve_flexible_lengths(list items, list states, double available_main_size) noexcept:
    """CSS Flexible Box Layout §9.7 "Resolving Flexible Lengths" —
    итеративный алгоритм заморозки flex-item'ов, пока не распределится
    весь free space (или не кончатся незамороженные items с ненулевым
    flex factor). items — list[box.Box], states — list[FlexItemState]
    того же порядка и длины (параллельные массивы, не одна структура с
    вложенным Box — Box уже cdef class со своими полями, добавлять туда
    ещё и промежуточное состояние алгоритма means раздувать публичный
    контракт box.pxd временными полями, которые не нужны никому кроме
    этой функции — состояние живёт в FlexItemState, объявленной в
    flex.pxd специально для этого).

    Реализованы шаги 1-6 спеки (базовая заморозка + распределение
    remaining free space по grow/shrink factor); шаг про min/max
    violations (§9.7 шаги 4b/4c, clamp по min-width/max-width) ОПУЩЕН —
    min-width/max-width пока не читаются из CSS (ComputedStyle их не
    содержит, см. box.pxd) — известное ограничение, безопасное, т.к. без
    min/max constraints просто нет нарушений, которые страница могла бы
    зарезолвить."""
    cdef int32_t n = len(items)
    cdef int32_t i
    cdef double used_space = 0.0
    cdef box.Box item
    cdef FlexItemState state

    # --- Шаг 1: инициализация hypothetical_main_size = flex_base_size ---
    # (без min/max clamp, см. docstring выше про опущенный шаг).
    for i in range(n):
        state = states[i]
        state.hypothetical_main_size = state.flex_base_size
        used_space += state.hypothetical_main_size + state.outer_main_margin

    # --- Шаг 2: initial free space, выбор growing vs shrinking ---
    cdef double initial_free_space = available_main_size - used_space
    cdef bint growing = initial_free_space > 0

    for i in range(n):
        state = states[i]
        state.target_main_size = state.hypothetical_main_size
        state.is_growing = growing
        # §9.7 шаг 3: item замораживается СРАЗУ, если у него нулевой
        # релевантный flex factor (flex-grow==0 при growing, flex-shrink==0
        # при shrinking) — такой item просто не участвует в перераспределении.
        item = items[i]
        if growing:
            state.frozen = (item.style.flex_grow == 0.0)
        else:
            state.frozen = (item.style.flex_shrink == 0.0)
        states[i] = state

    # --- Шаги 4-6: итеративное распределение remaining free space ---
    # Цикл продолжается, пока остаётся И remaining free space (не 0), И
    # хотя бы один незамороженный item — иначе делить нечего/некому.
    cdef double remaining_free_space
    cdef double sum_flex_factor
    cdef bint any_unfrozen
    cdef double share
    cdef double new_size
    cdef int32_t max_iterations = n + 1  # по спеке цикл гарантированно завершается
                                            # не более чем за n итераций (на каждой
                                            # итерации замораживается минимум 1 item,
                                            # либо цикл завершается раньше) — +1 как
                                            # защитный запас от off-by-one, не более.
    cdef int32_t iteration = 0

    while iteration < max_iterations:
        iteration += 1

        # Пересчитываем remaining free space относительно ТЕКУЩИХ
        # target_main_size (замороженные items уже сохранили финальный
        # размер, незамороженные всё ещё на hypothetical_main_size).
        used_space = 0.0
        for i in range(n):
            state = states[i]
            used_space += state.target_main_size + state.outer_main_margin
        remaining_free_space = available_main_size - used_space

        if remaining_free_space == 0.0:
            break

        # Сумма flex factor только у НЕЗАМОРОЖЕННЫХ items.
        sum_flex_factor = 0.0
        any_unfrozen = False
        for i in range(n):
            state = states[i]
            if state.frozen:
                continue
            any_unfrozen = True
            item = items[i]
            if growing:
                sum_flex_factor += item.style.flex_grow
            else:
                # §9.7 шаг 6c: при shrinking вес — flex_shrink * base_size
                # ("scaled flex shrink factor"), не голый flex_shrink —
                # так больший по базовому размеру item отдаёт
                # пропорционально больше пространства при сжатии.
                sum_flex_factor += item.style.flex_shrink * state.flex_base_size

        if not any_unfrozen or sum_flex_factor == 0.0:
            break

        # Распределяем remaining_free_space пропорционально flex factor
        # каждого незамороженного item'а, замораживая любой, что перешёл
        # бы через 0 (§9.7 шаг 6d: "clamp target main size... freeze
        # items whose flex factor was floored/clamped").
        for i in range(n):
            state = states[i]
            if state.frozen:
                continue
            item = items[i]

            if growing:
                if sum_flex_factor > 0:
                    share = (item.style.flex_grow / sum_flex_factor) * remaining_free_space
                else:
                    share = 0.0
                new_size = state.hypothetical_main_size + share
            else:
                if sum_flex_factor > 0:
                    scaled_factor = item.style.flex_shrink * state.flex_base_size
                    share = (scaled_factor / sum_flex_factor) * remaining_free_space
                else:
                    share = 0.0
                new_size = state.hypothetical_main_size + share  # remaining_free_space отрицателен при shrink

            if new_size < 0.0:
                new_size = 0.0
                state.frozen = True

            state.target_main_size = new_size
            states[i] = state

        # Если ни один item не заморозился в этом проходе, но
        # remaining_free_space всё ещё не 0 — значит распределение уже
        # точное (сумма долей ровно покрывает free space), выходим, чтобы
        # не крутить лишние итерации без изменений.
        break


cpdef void layout_flex_container(box.Box container, double available_main_size,
                                    double available_cross_size):
    """Точка входа — см. полный контракт в flex.pxd. Заполняет геометрию
    container и всех его прямых детей (flex-items) для одной flex-строки
    (single-line, БЕЗ flex-wrap в этой сессии — см. ограничения объёма)."""
    cdef bint main_is_horizontal = is_main_axis_horizontal(container.style.flex_direction)
    cdef bint reversed_axis = is_main_axis_reversed(container.style.flex_direction)

    cdef list items = container.children
    cdef int32_t n = len(items)

    if n == 0:
        # Пустой flex-контейнер — контейнер сам ужимается до 0 по main axis
        # (если у него не задан явный width/height — тот случай обрабатывает
        # вызывающий код/box.pyx до вызова этой функции; здесь просто
        # ничего не делаем с детьми, т.к. их нет).
        return

    cdef box.Box item
    cdef list states = []
    cdef FlexItemState state
    cdef int32_t i

    # --- §9.2: base size + hypothetical size для каждого item ---
    for i in range(n):
        item = items[i]
        state.flex_base_size = _resolve_flex_base_size(item, main_is_horizontal, available_main_size)
        state.hypothetical_main_size = state.flex_base_size  # уточняется в _resolve_flexible_lengths
        state.target_main_size = state.flex_base_size
        state.outer_main_margin = _outer_main_margin(item, main_is_horizontal)
        state.outer_cross_margin = _outer_cross_margin(item, main_is_horizontal)
        state.frozen = False
        state.is_growing = False
        states.append(state)

    # --- §9.7: резолв flex-grow/flex-shrink ---
    _resolve_flexible_lengths(items, states, available_main_size)

    # --- Расстановка вдоль main axis + запись финальной геометрии ---
    # Без justify-content (объём следующей сессии) — items укладываются
    # вплотную друг к другу от начала main axis ("flex-start" — initial
    # value justify-content, единственное реализованное поведение сейчас).
    cdef double cursor = 0.0
    cdef double item_main_size
    cdef double item_cross_size
    cdef double total_main_size = 0.0

    # reversed_axis (row-reverse/column-reverse) обрабатывается через
    # обход items в обратном порядке при расстановке позиций — сама
    # geometry (main_axis_size) не зависит от направления, только x/y.
    cdef list iteration_order = list(range(n - 1, -1, -1)) if reversed_axis else list(range(n))

    for idx in iteration_order:
        item = items[idx]
        state = states[idx]
        item_main_size = state.target_main_size

        # --- Cross size: stretch (initial value align-items) ---
        # §9.4: без align-items != stretch (объём следующей сессии) item
        # растягивается на весь available_cross_size за вычетом своих
        # margin вдоль cross axis — единственное реализованное поведение.
        item_cross_size = available_cross_size - state.outer_cross_margin
        if item_cross_size < 0.0:
            item_cross_size = 0.0

        if main_is_horizontal:
            item.x = cursor + _leading_main_margin(item.style, main_is_horizontal)
            item.y = _leading_cross_margin(item.style, main_is_horizontal)
            item.content_width = item_main_size
            item.content_height = item_cross_size
        else:
            item.y = cursor + _leading_main_margin(item.style, main_is_horizontal)
            item.x = _leading_cross_margin(item.style, main_is_horizontal)
            item.content_height = item_main_size
            item.content_width = item_cross_size

        item.main_axis_size = item_main_size
        item.cross_axis_size = item_cross_size

        cursor += item_main_size + state.outer_main_margin
        total_main_size += item_main_size + state.outer_main_margin

    # --- Геометрия самого контейнера ---
    if main_is_horizontal:
        container.content_width = total_main_size if isnan(container.style.width) else container.style.width
        container.content_height = available_cross_size if isnan(container.style.height) else container.style.height
    else:
        container.content_height = total_main_size if isnan(container.style.height) else container.style.height
        container.content_width = available_cross_size if isnan(container.style.width) else container.style.width

    container.main_axis_size = total_main_size
    container.cross_axis_size = available_cross_size


cdef double _leading_main_margin(box.ComputedStyle style, bint main_is_horizontal) noexcept:
    """margin на НАЧАЛЕ main axis (left для row, top для column) — нужен
    отдельно от edge_horizontal/edge_vertical (которые дают СУММУ обеих
    сторон), т.к. позиционирование item'а (item.x/item.y) должно сдвинуться
    только на leading margin, не на сумму leading+trailing."""
    if main_is_horizontal:
        return style.margin.left
    return style.margin.top


cdef double _leading_cross_margin(box.ComputedStyle style, bint main_is_horizontal) noexcept:
    if main_is_horizontal:
        return style.margin.top
    return style.margin.left
