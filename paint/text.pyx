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


cpdef list shape_and_rasterize_run(object font, str text_str, bint is_rtl, str script):
    """См. полный контракт и ограничения объёма (без UAX#9 bidi) в
    text.pxd. Возвращает list[tuple[dict, dict]] — каждый элемент это
    (positioned, rasterized), где positioned/rasterized — словари с
    полями PositionedGlyph/RasterizedGlyph (см. text.pxd) в виде
    обычных Python dict, а не cdef struct напрямую — структуры cdef
    нельзя вернуть как элемент обычного Python list без обёртки
    (list по природе хранит PyObject*, не raw C struct), и заводить
    отдельный cdef class-обёртку для каждой из двух структур ради этой
    единственной функции избыточно для объёма этой сессии — если
    paint/painter.pyx (следующий шаг) обнаружит, что dict-doступ по
    ключу заметно медленнее на реальных объёмах текста, тогда стоит
    завести настоящие cdef class обёртки; пока не создано, т.к. это
    была бы преждевременная оптимизация без данных, что она нужна."""
    if not isinstance(font, _Font):
        raise TypeError("font must be an object returned by load_font()")

    cdef _Font f = <_Font>font
    cdef hb.hb_buffer_t* buf = hb.hb_buffer_create()
    if buf == NULL:
        raise RuntimeError("hb_buffer_create returned NULL")

    cdef list results = []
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

            positioned = {
                "glyph_id": glyph_id,
                "x_offset": x_offset_px,
                "y_offset": y_offset_px,
                "x_advance": x_advance_px,
                "y_advance": y_advance_px,
                "cluster": <uint32_t>infos[i].cluster,
            }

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
                rasterized = {
                    "glyph_id": glyph_id,
                    "bitmap_left": 0,
                    "bitmap_top": 0,
                    "width": 0,
                    "height": 0,
                    "pitch": 0,
                    "buffer": b"",
                }
                results.append((positioned, rasterized))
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

            rasterized = {
                "glyph_id": glyph_id,
                "bitmap_left": <int32_t>slot.bitmap_left,
                "bitmap_top": <int32_t>slot.bitmap_top,
                "width": <uint32_t>slot.bitmap.width,
                "height": <uint32_t>slot.bitmap.rows,
                "pitch": <int32_t>slot.bitmap.pitch,
                "buffer": raster_buffer_copy,
            }

            results.append((positioned, rasterized))

    finally:
        hb.hb_buffer_destroy(buf)

    return results
