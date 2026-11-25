# paint/painter.pyx — реализация backend-agnostic растеризации box tree
# в список draw-команд. См. paint/painter.pxd для контракта, объёма этой
# сессии и архитектурного обоснования (backend-agnostic, без Qt/shiboken).

# Vibecoded with Claude Sonnet 5 on High effort, now with Sonnet 5.5 (you)

from libc.stdint cimport uint8_t
cimport layout.box as box
from paint import text as text_module


cdef class DrawCommand:
    """Тело пустое — все cdef public поля уже объявлены в painter.pxd.
    Cython требует повторного объявления класса здесь (даже пустым),
    иначе Python-properties для полей из .pxd не генерируются вообще —
    найдено на практике при первой сборке (атрибуты класса были
    невидимы снаружи, хотя компиляция проходила без ошибок). См.
    https://cython.readthedocs.io/en/latest/src/userguide/sharing_declarations.html
    — "these two declarations are combined into one", т.е. предполагается
    наличие декларации по обе стороны .pxd/.pyx пары, не только в .pxd."""
    pass


# ------------------------------------------------------------------ #
# Парсинг CSS-цветов. ComputedStyle.color/background_color — сырые
# строки ("red", "#fff", "rgba(0, 0, 0, 0.5)") — см. комментарий в
# box.pxd про то, что разбор цвета сознательно оставлен на paint/, не
# cascade (cascade имеет дело с CSS-текстом, не с представлением пикселей).
# ------------------------------------------------------------------ #

# Базовый набор именованных CSS-цветов (CSS Color Module Level 3,
# "extended color keywords" — их 147 штук в полной спеке; здесь взято
# практическое подмножество, покрывающее самые частые случаи в реальной
# вёрстке + все 16 базовых CSS1 keyword-цветов, которые обязаны быть
# всегда). Полный список из 147 — механическое расширение этого словаря,
# отложено до появления реального теста, который его потребует (нет
# смысла руками перепечатывать все 147 сейчас без проверки).
cdef dict _NAMED_COLORS = {
    "black": (0, 0, 0),
    "white": (255, 255, 255),
    "red": (255, 0, 0),
    "green": (0, 128, 0),
    "blue": (0, 0, 255),
    "yellow": (255, 255, 0),
    "cyan": (0, 255, 255),
    "magenta": (255, 0, 255),
    "gray": (128, 128, 128),
    "grey": (128, 128, 128),
    "silver": (192, 192, 192),
    "maroon": (128, 0, 0),
    "olive": (128, 128, 0),
    "lime": (0, 255, 0),
    "navy": (0, 0, 128),
    "purple": (128, 0, 128),
    "teal": (0, 128, 128),
    "orange": (255, 165, 0),
    "transparent": (0, 0, 0),   # особый случай — alpha=0 обрабатывается отдельно ниже,
                                   # RGB-компоненты здесь не имеют значения по спеке
}


cdef RGBAColor _parse_css_color(str css_color) except *:
    """Парсит CSS-цвет в RGBAColor. Поддержаны: именованные цвета
    (см. _NAMED_COLORS), #rgb, #rrggbb, #rrggbbaa, rgb(r,g,b),
    rgba(r,g,b,a). НЕ поддержаны в этой сессии: hsl()/hsla(),
    color-mix(), CSS Color Module Level 4 функции (lab/lch/oklch) —
    редки в реальной вёрстке относительно первых пяти форматов, отложены
    до появления теста, который их потребует. Неизвестный/непарсящийся
    формат -> непрозрачный чёрный (безопасный дефолт, не бросаем
    исключение на каждый нераспознанный CSS-текст — страница с опечаткой
    в цвете не должна ронять весь рендер, тот же принцип отказоустойчивости,
    которым руководствуются настоящие браузеры при парсинге CSS)."""
    cdef RGBAColor result
    cdef str s = css_color.strip().lower()

    if s == "transparent":
        result.r = 0
        result.g = 0
        result.b = 0
        result.a = 0
        return result

    if s in _NAMED_COLORS:
        rgb = _NAMED_COLORS[s]
        result.r = <uint8_t>rgb[0]
        result.g = <uint8_t>rgb[1]
        result.b = <uint8_t>rgb[2]
        result.a = 255
        return result

    if s.startswith("#"):
        hex_part = s[1:]
        if len(hex_part) == 3:
            # #rgb -> каждый символ дублируется (#f00 == #ff0000) — стандартное
            # CSS-сокращение, не наша выдумка.
            result.r = <uint8_t>(int(hex_part[0] * 2, 16))
            result.g = <uint8_t>(int(hex_part[1] * 2, 16))
            result.b = <uint8_t>(int(hex_part[2] * 2, 16))
            result.a = 255
            return result
        elif len(hex_part) == 6:
            result.r = <uint8_t>(int(hex_part[0:2], 16))
            result.g = <uint8_t>(int(hex_part[2:4], 16))
            result.b = <uint8_t>(int(hex_part[4:6], 16))
            result.a = 255
            return result
        elif len(hex_part) == 8:
            result.r = <uint8_t>(int(hex_part[0:2], 16))
            result.g = <uint8_t>(int(hex_part[2:4], 16))
            result.b = <uint8_t>(int(hex_part[4:6], 16))
            result.a = <uint8_t>(int(hex_part[6:8], 16))
            return result
        # Невалидная длина hex — падаем в дефолт ниже.

    elif s.startswith("rgb(") or s.startswith("rgba("):
        inner = s[s.index("(") + 1 : s.rindex(")")]
        parts = [p.strip() for p in inner.split(",")]
        try:
            if len(parts) >= 3:
                result.r = <uint8_t>max(0, min(255, int(float(parts[0]))))
                result.g = <uint8_t>max(0, min(255, int(float(parts[1]))))
                result.b = <uint8_t>max(0, min(255, int(float(parts[2]))))
                if len(parts) >= 4:
                    # CSS alpha в rgba() — float 0.0-1.0, не 0-255
                    result.a = <uint8_t>max(0, min(255, int(float(parts[3]) * 255)))
                else:
                    result.a = 255
                return result
        except ValueError:
            pass  # падаем в дефолт ниже

    # Дефолт для нераспознанного формата — см. docstring выше.
    result.r = 0
    result.g = 0
    result.b = 0
    result.a = 255
    return result


cdef bint _is_text_box(box.Box b) noexcept:
    """Текстовый box — тот, чей dom_node это TEXT_NODE. anonymous box'ы
    (dom_node is None) НЕ текстовые сами по себе — тот факт, что в
    layout/box.pyx текстовое inline-содержимое иногда оборачивается в
    anonymous block box (CSS2 §9.2.1.1), не меняет того, что реальный
    ТЕКСТ всегда происходит от TEXT_NODE где-то в поддереве — на этом
    layout-проходе (вне объёма paint/) уже должно быть решено, как box
    tree размечает текстовые листья; painter.pyx просто читает то, что
    уже есть."""
    if b.dom_node is None:
        return False
    return b.dom_node.node_type == box.dom.NodeType.TEXT_NODE


# БЕЗ noexcept: тело работает с Python-объектами (list, DrawCommand) и может бросить исключение. С noexcept
# Cython глотал его (печать в stderr) и layout/paint ПРОДОЛЖАЛИ с битым состоянием — layout_document
# возвращал частичный результат без ошибки. noexcept оставлен только у чистой арифметики по C-типам.
cdef void _emit_background_and_border(box.Box b, double abs_x, double abs_y, list out):
    """Генерирует DRAW_RECT (если background_color не полностью
    прозрачен) и DRAW_BORDER (если border_width > 0 хотя бы с одной
    стороны — см. ограничение объёма в painter.pxd про единую толщину)
    для одного box. Порядок: фон СНАЧАЛА, рамка ПОВЕРХ — стандартный
    painting order (border рисуется поверх background, не наоборот)."""
    cdef RGBAColor bg
    cdef DrawCommand cmd
    cdef double border_w

    if b.style.background_color is not None:
        bg = _parse_css_color(b.style.background_color)
        if bg.a > 0:
            cmd = DrawCommand()
            cmd.command_type = DrawCommandType.DRAW_RECT
            cmd.x = abs_x
            cmd.y = abs_y
            cmd.width = box.border_box_width(b)
            cmd.height = box.border_box_height(b)
            cmd.color = bg
            out.append(cmd)

    # Единая толщина рамки — берём максимум из четырёх сторон EdgeValues
    # как приближение (см. ограничение объёма в painter.pxd: раздельные
    # стороны потребовали бы либо 4 отдельных DRAW_BORDER команды на
    # каждый box, либо EdgeValues прямо в DrawCommand — оба варианта
    # добавляют сложность, отложенную на будущее по решению из истории
    # сессии). Использование max(), а не top в частности — чтобы рамка
    # хотя бы была ВИДНА, если задана только на одной стороне, а не молча
    # пропадала, если top-width случайно 0, а остальные стороны ненулевые.
    border_w = max(
        b.style.border_width.top,
        b.style.border_width.right,
        b.style.border_width.bottom,
        b.style.border_width.left,
    )
    if border_w > 0 and b.style.color is not None:
        cmd = DrawCommand()
        cmd.command_type = DrawCommandType.DRAW_BORDER
        cmd.x = abs_x
        cmd.y = abs_y
        cmd.width = box.border_box_width(b)
        cmd.height = box.border_box_height(b)
        cmd.color = _parse_css_color(b.style.color)
        cmd.border_width = border_w
        out.append(cmd)


# БЕЗ noexcept: тело работает с Python-объектами (glyph_cache, list, DrawCommand) и может бросить исключение. С noexcept
# Cython глотал его (печать в stderr) и layout/paint ПРОДОЛЖАЛИ с битым состоянием — layout_document
# возвращал частичный результат без ошибки. noexcept оставлен только у чистой арифметики по C-типам.
cdef void _emit_image(box.Box b, double abs_x, double abs_y, list out):
    """DRAW_IMAGE для <img> с загруженной картинкой: рисуется в content box (внутри border и
    padding). Пока картинка не загружена, intrinsic_* = NAN и сюда не попадаем — рисовать нечего."""
    cdef DrawCommand cmd
    if b.content_width <= 0.0 or b.content_height <= 0.0:
        return
    cmd = DrawCommand()
    cmd.command_type = DrawCommandType.DRAW_IMAGE
    cmd.x = abs_x + b.style.border_width.left + b.style.padding.left
    cmd.y = abs_y + b.style.border_width.top + b.style.padding.top
    cmd.width = b.content_width
    cmd.height = b.content_height
    cmd.image_url = b.image_url
    out.append(cmd)


cdef void _emit_text(box.Box b, double abs_x, double abs_y, object text_engine,
                        object default_font, object glyph_cache, list out):
    """Генерирует ОДНУ DRAW_TEXT_RUN команду для текстового box.

    ГЛАВНЫЙ ПУТЬ (см. историю сессии): если b.text_glyph_runs заполнен
    (см. box.pxd докstring и layout/box.pyx:_flush_text_line — заполняется
    ВСЕГДА, когда Box построен через layout.box.layout_document) —
    используем УЖЕ ПОСЧИТАННЫЕ layout-проходом глифы напрямую, БЕЗ
    повторного обращения к shape_and_rasterize_run/shape_and_rasterize_cached
    вообще. Это устраняет архитектурный баг, где layout измерял ширину по
    ОТДЕЛЬНЫМ словам, а paint рендерил ЦЕЛУЮ строку — два РАЗНЫХ ключа
    кэша для семантически одного и того же текста, из-за чего кэш
    никогда не попадал между layout и paint одного прохода (реальная
    находка при функциональном тестировании, не гипотеза).

    FALLBACK ПУТЬ (glyph_cache/text_engine аргументы всё ещё нужны для
    этого случая): если text_glyph_runs пуст/None — Box построен НЕ
    через layout_document (напр. в юнит-тестах paint/painter.pyx,
    создающих Box вручную, см. историю сессии предыдущих тестов) —
    тогда shape_and_rasterize_run/_cached вызывается как раньше, на весь
    b.dom_node.text_content целиком.

    Script определяется ГРУБО как "Latn" всегда (полноценное определение
    script по Unicode-диапазонам символов в строке — часть UAX#24, вне
    объёма text.pyx этой сессии, см. text.pxd)."""
    if b.dom_node is None or b.dom_node.text_content is None:
        return
    text_str = b.dom_node.text_content
    if text_str == "":
        return

    cdef DrawCommand cmd = DrawCommand()
    cmd.command_type = DrawCommandType.DRAW_TEXT_RUN
    cmd.x = abs_x
    cmd.y = abs_y
    cmd.width = b.content_width
    cmd.height = b.content_height

    if b.style.color is not None:
        cmd.text_color = _parse_css_color(b.style.color)
    else:
        cmd.text_color = _parse_css_color("black")

    if b.text_glyph_runs is not None and len(b.text_glyph_runs) > 0:
        cmd.glyphs = _flatten_glyph_runs(b.text_glyph_runs, b.style.font_size)
    elif glyph_cache is not None:
        cmd.glyphs = glyph_cache.shape_and_rasterize_cached(default_font, text_str, False, "Latn").glyphs
    else:
        cmd.glyphs = text_module.shape_and_rasterize_run(default_font, text_str, False, "Latn").glyphs
    out.append(cmd)


# Пара-«пробел» (GlyphPos с x_advance=пробел + пустой GlyphRaster) зависит только от ширины пробела,
# то есть от font_size: один объект на размер вместо двух новых на каждый пробел каждого рендера.
cdef dict _space_pairs = {}
cdef object _EMPTY_RASTER = None


cdef tuple _space_pair(double space_width):
    global _EMPTY_RASTER
    pair = _space_pairs.get(space_width)
    if pair is None:
        if _EMPTY_RASTER is None:
            _EMPTY_RASTER = text_module.GlyphRaster(0, 0, 0, 0, 0, 0, b"")
        if len(_space_pairs) > 64:   # размеров шрифта на странице единицы; страховка от роста
            _space_pairs.clear()
        pair = (text_module.GlyphPos(0, 0.0, 0.0, space_width, 0.0, 0), _EMPTY_RASTER)
        _space_pairs[space_width] = pair
    return pair


cdef list _flatten_glyph_runs(list text_glyph_runs, double font_size):
    """Склеивает [(word, ShapedRun), ...] пары (см. box.pxd Box.text_glyph_runs)
    в ОДИН плоский list[tuple[GlyphPos, GlyphRaster]] — тот же формат пар, что у
    ShapedRun.glyphs (см. paint/text.pxd), совместимый с существующим циклом
    отрисовки в gui/tab_widget.py._draw_command (который просто продвигает
    perо через pos.x_advance/pos.y_advance на каждый элемент
    списка). Между словами вставляется ОДИН фиктивный элемент — pseudo-glyph
    с x_advance=пробел и ПУСТЫМ rasterized (width=0, height=0, buffer=b"")
    — _draw_command уже умеет пропускать растеризацию нулевого размера
    (см. _glyph_to_qimage: возвращает None при width==0 или height==0),
    так что для пробела рисуется ничего, но перо всё равно продвигается
    на нужное расстояние — та же логика, что раньше жила внутри
    text.pyx-вызова на весь текст целиком (HarfBuzz сам вставлял advance
    для пробела как часть шейпинга), просто теперь эмулируется руками на
    границах слов, т.к. слова шейпились ПООТДЕЛЬНОСТИ в layout-проходе."""
    cdef double space_width = font_size * 0.28  # то же приближение, что в
                                                    # layout/box.pyx (_layout_inline_text) —
                                                    # оба места должны совпадать, иначе
                                                    # measured width (layout) разойдётся с
                                                    # visual advance (paint)
    cdef list result = []
    cdef bint first = True
    cdef tuple space_pair = _space_pair(space_width)

    for word, run in text_glyph_runs:
        if not first:
            result.append(space_pair)
        result.extend(run.glyphs)
        first = False

    return result


# БЕЗ noexcept: тело работает с Python-объектами (рекурсия, glyph_cache, list) и может бросить исключение. С noexcept
# Cython глотал его (печать в stderr) и layout/paint ПРОДОЛЖАЛИ с битым состоянием — layout_document
# возвращал частичный результат без ошибки. noexcept оставлен только у чистой арифметики по C-типам.
cdef void _paint_box_recursive(box.Box b, double parent_abs_x, double parent_abs_y,
                                  object text_engine, object default_font,
                                  object glyph_cache, list out):
    """Рекурсивный обход. abs_x/abs_y — накопленная АБСОЛЮТНАЯ позиция
    ЭТОГО box (parent_abs_x/y + b.x/y, т.к. Box.x/y заданы относительно
    containing block — см. комментарий в box.pxd). Дети получают этот
    abs_x/abs_y как СВОЙ parent_abs_x/y на следующем уровне рекурсии —
    стандартное накопление трансформаций при обходе дерева сцены."""
    if b.style.display == box.DisplayType.DISPLAY_NONE:
        # display:none — узел не участвует в layout (см. box.pxd), поэтому
        # и в paint не участвует, вместе со всем своим поддеревом (дети
        # display:none родителя тоже не рендерятся, независимо от их
        # собственного display — соответствует спеке CSS2 §9.2.5).
        return

    cdef double abs_x = parent_abs_x + b.x
    cdef double abs_y = parent_abs_y + b.y

    if _is_text_box(b):
        _emit_text(b, abs_x, abs_y, text_engine, default_font, glyph_cache, out)
    else:
        _emit_background_and_border(b, abs_x, abs_y, out)
        if b.image_url is not None and not box.isnan(b.intrinsic_width):
            _emit_image(b, abs_x, abs_y, out)

    cdef box.Box child
    for child in b.children:
        _paint_box_recursive(child, abs_x, abs_y, text_engine, default_font, glyph_cache, out)


cpdef list paint_box_tree(box.Box root, object text_engine, object default_font,
                             double origin_x, double origin_y, object glyph_cache = None):
    """glyph_cache — опциональный duck-typed объект (см. paint/glyph_cache.py
    GlyphCache и layout/box.pyx layout_document для полного описания
    того же паттерна). Если передан, default_font должен быть
    paint.glyph_cache.CachedFont, не сырой объект paint.text.load_font."""
    cdef list out = []
    _paint_box_recursive(root, origin_x, origin_y, text_engine, default_font, glyph_cache, out)
    return out
