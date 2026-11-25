# paint/text.pyx — реализация text shaping (HarfBuzz) + rasterization
# (FreeType). См. paint/text.pxd для контракта, объёма этой сессии и
# обоснования выбора способа подключения библиотек (ручной cdef extern
# для FreeType, вендоренный charfbuzz.pxd для HarfBuzz + свой блок для
# hb-ft.h — см. историю сессии).
#
# ЖИЗНЕННЫЙ ЦИКЛ FT_Library: ОДИН на процесс, создаётся init_text_engine()
# один раз при старте браузера (аналогично тому, как QuickJS-NG engine.pyx
# создаёт один JSRuntime на движок, не на страницу) — FreeType сам
# документирует FT_Library как дорогой в создании и дешёвый в переиспользовании
# объект; создавать новый на каждый шрифт/страницу было бы расточительно и
# не нужно (FT_Face от одной FT_Library спокойно используется для множества
# независимых текстовых рендеров).

# Vibecoded with Claude Sonnet 5 on High effort, now with Sonnet 5.5 (you)

from libc.stdint cimport uint32_t, int32_t
cimport paint.text as text
cimport paint.vendor.uharfbuzz.charfbuzz as hb


cdef class _TextEngine:
    """Непрозрачная Python-обёртка над FT_Library. Публично наружу (в
    paint/painter.pyx) виден только сам факт владения этим объектом —
    внутренний указатель text._ft_library не экспортируется через .pxd
    (там cpdef object init_text_engine() возвращает именно этот класс как
    object, не типизированно) — тот же паттерн сокрытия деталей реализации,
    что и Engine в js/engine.pxd для QuickJS-NG JSRuntime."""
    cdef text.FT_Library _library
    cdef bint _initialized

    def __cinit__(self):
        self._initialized = False

    def __dealloc__(self):
        if self._initialized:
            text.FT_Done_FreeType(self._library)
            self._initialized = False


cdef class _Font:
    """Непрозрачная Python-обёртка над одной парой (FT_Face, hb_font_t)
    для одного шрифтового файла на одном пиксельном размере. FT_Face и
    hb_font_t СВЯЗАНЫ через hb_ft_font_create_referenced (см. docstring
    load_font ниже про lifecycle) — оба освобождаются вместе в __dealloc__,
    в порядке hb_font_t СНАЧАЛА (у него держится своя ссылка/refcount на
    FT_Face изнутри HarfBuzz — hb_font_destroy освобождает эту ссылку,
    после чего наш собственный FT_Done_Face освобождает то, что осталось
    от нашего исходного владения)."""
    cdef text.FT_Face _face
    cdef hb.hb_font_t* _hb_font
    cdef _TextEngine _engine   # держим ссылку на движок, чтобы FT_Library
                                 # не была уничтожена раньше _Font, который
                                 # от неё зависит (Python refcounting на
                                 # cdef class поле это гарантирует само по
                                 # себе — явный cdef-держатель этого требует)
    cdef bint _owns_face

    def __cinit__(self):
        self._owns_face = False
        self._hb_font = NULL

    def __dealloc__(self):
        if self._hb_font != NULL:
            hb.hb_font_destroy(self._hb_font)
        if self._owns_face:
            text.FT_Done_Face(self._face)


cpdef object init_text_engine():
    """См. контракт в text.pxd. Бросает RuntimeError, если
    FT_Init_FreeType вернул ненулевой код ошибки — FreeType error codes
    не самодокументируемы без таблицы (fterrors.h содержит текстовые
    описания только под макросом FT_ERRORDEF, который нужно явно
    подключать отдельным заголовком) — для первой версии просто
    пробрасываем числовой код, вызывающий может свериться с
    https://freetype.org/freetype2/docs/reference/ft2-error_code_values.html
    при необходимости."""
    cdef _TextEngine engine = _TextEngine()
    cdef text.FT_Error err = text.FT_Init_FreeType(&engine._library)
    if err != 0:
        raise RuntimeError(f"FT_Init_FreeType failed with error code {err}")
    engine._initialized = True
    return engine


cpdef object load_font(object engine, str font_path, double font_size_px):
    """См. контракт в text.pxd. font_size_px применяется через
    FT_Set_Pixel_Sizes(face, 0, pixel_height) — передаём 0 для width,
    что по документации FreeType означает "то же значение, что height"
    (стандартная практика для НЕ-stretched шрифтов; поддержка отдельного
    horizontal/vertical размера — не нужна для обычного текста на
    странице, вне объёма).

    lifecycle FT_Face <-> hb_font_t: hb_ft_font_create_referenced
    инкрементит FreeType-внутренний refcount на FT_Face (аналогично
    FT_Reference_Face) — оба объекта после этого независимо друг от
    друга валидны до своего собственного destroy/done. Наш _Font
    держит both и освобождает оба в __dealloc__ (см. docstring класса)."""
    if not isinstance(engine, _TextEngine):
        raise TypeError("engine must be an object returned by init_text_engine()")

    cdef _TextEngine eng = <_TextEngine>engine
    cdef _Font font = _Font()
    font._engine = eng

    font_path_bytes = font_path.encode("utf-8")
    cdef const char* c_font_path = font_path_bytes

    cdef text.FT_Error err = text.FT_New_Face(eng._library, c_font_path, 0, &font._face)
    if err != 0:
        raise RuntimeError(f"FT_New_Face failed for '{font_path}' with error code {err}")
    font._owns_face = True

    err = text.FT_Set_Pixel_Sizes(font._face, 0, <text.FT_UInt>font_size_px)
    if err != 0:
        raise RuntimeError(f"FT_Set_Pixel_Sizes failed with error code {err}")

    font._hb_font = text.hb_ft_font_create_referenced(font._face)
    if font._hb_font == NULL:
        raise RuntimeError("hb_ft_font_create_referenced returned NULL")

    return font


cdef bytes _script_to_iso15924_tag(str script):
    """HarfBuzz hb_script_from_string ожидает ISO 15924 4-буквенный код
    как bytes ('Arab', 'Latn', 'Cyrl' и т.д.) — просто кодируем строку,
    без дополнительной валидации (невалидный/неизвестный тег HarfBuzz сам
    резолвит в HB_SCRIPT_UNKNOWN и продолжает работать с разумным
    fallback-поведением шейпинга, падать тут не за что)."""
    return script.encode("ascii")


# ------------------------------------------------------------------ #
# Результат шейпинга: cdef-классы вместо dict (см. объявления и обоснование в text.pxd)
# ------------------------------------------------------------------ #

cdef class GlyphPos:
    """Позиция одного глифа (px). Поля readonly из Python; создаётся из text.pyx через
    GlyphPos.__new__ + присваивание (быстро), из других модулей — GlyphPos(...)."""

    def __init__(self, uint32_t glyph_id=0, double x_offset=0.0, double y_offset=0.0,
                 double x_advance=0.0, double y_advance=0.0, uint32_t cluster=0):
        self.glyph_id = glyph_id
        self.x_offset = x_offset
        self.y_offset = y_offset
        self.x_advance = x_advance
        self.y_advance = y_advance
        self.cluster = cluster

    def __repr__(self):
        return f"GlyphPos(id={self.glyph_id}, adv={self.x_advance:.2f})"


cdef class GlyphRaster:
    """8-bit alpha-bitmap глифа (FT_RENDER_MODE_NORMAL). buffer — bytes, pitch — байт на строку."""

    def __init__(self, uint32_t glyph_id=0, int32_t bitmap_left=0, int32_t bitmap_top=0,
                 uint32_t width=0, uint32_t height=0, int32_t pitch=0, bytes buffer=b""):
        self.glyph_id = glyph_id
        self.bitmap_left = bitmap_left
        self.bitmap_top = bitmap_top
        self.width = width
        self.height = height
        self.pitch = pitch
        self.buffer = buffer

    def __repr__(self):
        return f"GlyphRaster(id={self.glyph_id}, {self.width}x{self.height})"


cdef class ShapedRun:
    """Результат shape_and_rasterize_run для одного run'а: .glyphs — list[(GlyphPos, GlyphRaster)],
    .width — сумма x_advance, посчитанная при создании (layout больше не суммирует по глифам
    при каждом проходе). Итерируется как список пар: `for pos, raster in run`."""

    def __init__(self, list glyphs, double width=-1.0):
        cdef double total = 0.0
        if width < 0.0:
            for pair in glyphs:
                total += (<GlyphPos>pair[0]).x_advance
            width = total
        self.glyphs = glyphs
        self.width = width

    def __len__(self):
        return len(self.glyphs)

    def __iter__(self):
        return iter(self.glyphs)

    def __getitem__(self, i):
        return self.glyphs[i]

    def __bool__(self):
        return len(self.glyphs) > 0

    def __repr__(self):
        return f"ShapedRun({len(self.glyphs)} glyphs, width={self.width:.2f})"

    def __reduce__(self):
        # Компактный формат для L2 (sqlite): плоские кортежи вместо dict'ов с повторяющимися ключами.
        state = [(p.glyph_id, p.x_offset, p.y_offset, p.x_advance, p.y_advance, p.cluster,
                  r.bitmap_left, r.bitmap_top, r.width, r.height, r.pitch, r.buffer)
                 for p, r in self.glyphs]
        return (_run_from_state, (state, self.width))


def _run_from_state(list state, double width):
    """Обратная операция к ShapedRun.__reduce__ (pickle)."""
    cdef list pairs = []
    for (gid, xo, yo, xa, ya, cl, left, top, w, h, pitch, buf) in state:
        pairs.append((GlyphPos(gid, xo, yo, xa, ya, cl), GlyphRaster(gid, left, top, w, h, pitch, buf)))
    return ShapedRun(pairs, width)


cdef bytes _EMPTY_BUFFER = b""


cpdef ShapedRun shape_and_rasterize_run(object font, str text_str, bint is_rtl, str script):
    """См. полный контракт и ограничения объёма (без UAX#9 bidi) в text.pxd. Возвращает ShapedRun:
    .glyphs — list[tuple[GlyphPos, GlyphRaster]] (positioned, rasterized), .width — сумма
    x_advance в px. Раньше возвращался list[tuple[dict, dict]]; переход на cdef-классы — по
    замерам (dict-объекты = 36% времени функции и ~500 Б/глиф в кэше)."""
    if not isinstance(font, _Font):
        raise TypeError("font must be an object returned by load_font()")

    cdef _Font f = <_Font>font
    cdef hb.hb_buffer_t* buf = hb.hb_buffer_create()
    if buf == NULL:
        raise RuntimeError("hb_buffer_create returned NULL")

    cdef list results = []
    cdef double total_width = 0.0
    cdef GlyphPos pos_obj
    cdef GlyphRaster raster_obj
    cdef ShapedRun run
    cdef bytes text_utf8
    cdef bytes script_tag
    cdef unsigned int glyph_count = 0
    cdef hb.hb_glyph_info_t* infos
    cdef hb.hb_glyph_position_t* positions
    cdef unsigned int i
    cdef uint32_t glyph_id
    cdef double x_offset_px, y_offset_px, x_advance_px, y_advance_px
    cdef text.FT_Error ft_err
    cdef text.FT_GlyphSlot slot
    cdef bytes raster_buffer_copy

    try:
        text_utf8 = text_str.encode("utf-8")
        # item_offset=0, item_length=-1 — HarfBuzz-конвенция "весь текст
        # от offset до конца буфера" (-1 = "до конца", не "0 символов" —
        # частая ошибка при первом знакомстве с этим API).
        hb.hb_buffer_add_utf8(buf, text_utf8, len(text_utf8), 0, -1)

        hb.hb_buffer_set_direction(
            buf,
            hb.HB_DIRECTION_RTL if is_rtl else hb.HB_DIRECTION_LTR,
        )

        script_tag = _script_to_iso15924_tag(script)
        hb.hb_buffer_set_script(buf, hb.hb_script_from_string(script_tag, len(script_tag)))

        # Language не резолвится из script автоматически в HarfBuzz —
        # hb_buffer_guess_segment_properties() заполнило бы его эвристикой
        # ПО СОДЕРЖИМОМУ буфера, но мы уже явно задали direction/script
        # выше (полученные от вызывающего кода, не эвристикой) — вызов
        # guess_segment_properties() здесь всё равно нужен, чтобы
        # доопределить language (единственное поле из "segment properties",
        # которое мы не задали руками), а HarfBuzz достаточно умён не
        # перезаписывать уже явно установленные direction/script при этом
        # вызове (перезаписывает только НЕ установленные поля).
        hb.hb_buffer_guess_segment_properties(buf)

        hb.hb_shape(f._hb_font, buf, NULL, 0)

        infos = hb.hb_buffer_get_glyph_infos(buf, &glyph_count)
        positions = hb.hb_buffer_get_glyph_positions(buf, &glyph_count)

        for i in range(glyph_count):
            glyph_id = <uint32_t>infos[i].codepoint  # ПОСЛЕ шейпинга hb_glyph_info_t.codepoint
                                                         # это уже glyph INDEX в шрифте, не Unicode
                                                         # codepoint (HarfBuzz переиспользует то же
                                                         # поле до/после шейпинга с разным смыслом —
                                                         # задокументированная, но нередко путающая
                                                         # особенность самого HarfBuzz API)

            # HarfBuzz позиции — 26.6 fixed-point (та же конвенция, что и
            # FreeType, не совпадение — HarfBuzz исторически спроектирован
            # для совместной работы с FreeType) => делим на 64.0 для px.
            x_offset_px = positions[i].x_offset / 64.0
            y_offset_px = positions[i].y_offset / 64.0
            x_advance_px = positions[i].x_advance / 64.0
            y_advance_px = positions[i].y_advance / 64.0

            pos_obj = GlyphPos.__new__(GlyphPos)
            pos_obj.glyph_id = glyph_id
            pos_obj.x_offset = x_offset_px
            pos_obj.y_offset = y_offset_px
            pos_obj.x_advance = x_advance_px
            pos_obj.y_advance = y_advance_px
            pos_obj.cluster = <uint32_t>infos[i].cluster
            total_width += x_advance_px

            # --- Растеризация этого конкретного глифа через FreeType ---
            # FT_LOAD_RENDER — растеризует сразу внутри FT_Load_Glyph
            # (см. комментарий в text.pxd про этот флаг).
            ft_err = text.FT_Load_Glyph(f._face, glyph_id, text.FT_LOAD_RENDER)
            if ft_err != 0:
                # Не бросаем исключение на отдельный "плохой" глиф
                # (напр. .notdef с некорректными данными в битом шрифте)
                # — пропускаем растеризацию для НЕГО, но продолжаем со
                # следующими глифами run'а, отдавая пустой (0x0) bitmap.
                # Останавливать рендер всей строки текста из-за одного
                # проблемного глифа хуже, чем отрендерить остальное.
                raster_obj = GlyphRaster.__new__(GlyphRaster)
                raster_obj.glyph_id = glyph_id
                raster_obj.buffer = _EMPTY_BUFFER
                results.append((pos_obj, raster_obj))
                continue

            slot = f._face.glyph

            # КОПИРУЕМ буфер в Python bytes СЕЙЧАС, пока slot.bitmap.buffer
            # ещё валиден — FreeType переиспользует один и тот же внутренний
            # буфер glyph slot для КАЖДОГО FT_Load_Glyph на том же FT_Face
            # (это не per-glyph выделение памяти, которое живёт независимо
            # после вызова) — если бы мы сохранили сырой указатель
            # slot.bitmap.buffer без копирования, следующая итерация цикла
            # (следующий FT_Load_Glyph того же face) молча перезаписала бы
            # данные ПРЕДЫДУЩЕГО глифа, и получившийся RasterizedGlyph.buffer
            # содержал бы неверные (более поздние) данные — классическая
            # use-after-overwrite ошибка, если бы это был указатель, а не
            # владеющая копия.
            raster_buffer_copy = (<char*>slot.bitmap.buffer)[:slot.bitmap.pitch * slot.bitmap.rows]

            raster_obj = GlyphRaster.__new__(GlyphRaster)
            raster_obj.glyph_id = glyph_id
            raster_obj.bitmap_left = <int32_t>slot.bitmap_left
            raster_obj.bitmap_top = <int32_t>slot.bitmap_top
            raster_obj.width = <uint32_t>slot.bitmap.width
            raster_obj.height = <uint32_t>slot.bitmap.rows
            raster_obj.pitch = <int32_t>slot.bitmap.pitch
            raster_obj.buffer = raster_buffer_copy

            results.append((pos_obj, raster_obj))

    finally:
        hb.hb_buffer_destroy(buf)

    run = ShapedRun.__new__(ShapedRun)
    run.glyphs = results
    run.width = total_width
    return run
