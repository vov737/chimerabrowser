# paint/text.pxd — C-декларации для text shaping + rasterization.
#
# Контракт модуля (см. ARCHITECTURE.md): шейпинг текста через HarfBuzz
# (определение, какие глифы и с какими позициями/лигатурами показать для
# строки) + растеризация глифов через FreeType (рендер контуров шрифта в
# битмапы). Используется paint/painter.pyx при рендере текстовых box'ов —
# сам painter.pyx не знает про FreeType/HarfBuzz напрямую, только про
# результат в виде ShapedGlyphRun (см. ниже).
#
# ОБЪЁМ ЭТОЙ СЕССИИ (см. историю сессии): полный шейпинг (лигатуры,
# кернинг через сам HarfBuzz shape()) + растеризация + БАЗОВЫЙ RTL
# (bidi direction передаётся в hb_buffer, но полноценный Unicode
# Bidi Algorithm (UAX #9) для смешанного LTR/RTL текста в одной строке —
# вне объёма; предполагается, что вызывающий код уже разбил текст на
# однонаправленные runs перед вызовом shape_and_rasterize_run).
#
# ПОДКЛЮЧЕНИЕ БИБЛИОТЕК (см. историю сессии для полного обоснования):
#   - FreeType: РУЧНОЙ cdef extern from "freetype/freetype.h" — freetype-py
#     (единственный доступный Python-пакет) это ctypes-обёртка без .pxd,
#     cimport невозможен в принципе, поэтому пишем контракт сами против
#     системных заголовков (pkg-config freetype2).
#   - HarfBuzz: cimport вендоренного paint/vendor/uharfbuzz/charfbuzz.pxd
#     (взят из sdist пакета uharfbuzz, т.к. PyPI-wheel не публикует .pxd
#     как package data) — обрезан от hb-subset.h/hb-subset-serialize.h/
#     hb-raster.h (не нужны для рендера текста на странице, и
#     hb-subset-serialize.h к тому же физически отсутствует в системном
#     libharfbuzz-dev, см. комментарий в самом charfbuzz.pxd).

# Vibecoded with Claude Sonnet 5 on High effort, now with Sonnet 5.5 (you)

from libc.stdint cimport uint32_t, int32_t
cimport paint.vendor.uharfbuzz.charfbuzz as hb


# ------------------------------------------------------------------ #
# FreeType — ручной cdef extern (freetype-py не даёт .pxd, см. выше).
# Покрыты только сигнатуры, реально используемые text.pyx: библиотека
# init/done, загрузка face из файла/памяти, установка размера, загрузка
# и растеризация одного глифа по glyph index. НЕ покрыто: transform
# matrix (FT_Set_Transform), вариационные шрифты (MM/OpenType Variations
# — FT_Set_Var_*), встроенные битмап-стрйки отдельно от outline-рендера
# (FT_Select_Size) — не нужны для базового текстового рендера, можно
# добавить позже при необходимости.
# ------------------------------------------------------------------ #

cdef extern from "freetype/freetype.h":

    ctypedef signed long FT_Long
    ctypedef unsigned long FT_ULong
    ctypedef signed int FT_Int
    ctypedef unsigned int FT_UInt
    ctypedef signed int FT_Int32
    ctypedef signed long FT_Fixed
    ctypedef signed long FT_Pos
    ctypedef signed long FT_F26Dot6   # 26.6 fixed-point (используется для char_width/height в
                                        # FT_Set_Char_Size — старший 26 бит целая часть, 6 бит дробная)
    ctypedef int FT_Error
    ctypedef unsigned char FT_Byte
    ctypedef const char FT_String
    ctypedef unsigned short FT_UShort
    ctypedef signed short FT_Short

    ctypedef struct FT_LibraryRec:
        pass
    ctypedef FT_LibraryRec* FT_Library

    ctypedef struct FT_Vector:
        FT_Pos x
        FT_Pos y

    ctypedef struct FT_Glyph_Metrics:
        FT_Pos width
        FT_Pos height
        FT_Pos horiBearingX
        FT_Pos horiBearingY
        FT_Pos horiAdvance
        FT_Pos vertBearingX
        FT_Pos vertBearingY
        FT_Pos vertAdvance

    ctypedef struct FT_Bitmap:
        unsigned int rows
        unsigned int width
        int pitch
        unsigned char* buffer
        unsigned short num_grays
        unsigned char pixel_mode
        unsigned char palette_mode
        void* palette

    # ПОРЯДОК ВАЖЕН: FT_GlyphSlotRec объявляется ДО FT_FaceRec, т.к.
    # FT_FaceRec.glyph имеет тип FT_GlyphSlot — в отличие от настоящего
    # C-заголовка (где FT_FaceRec_ и FT_GlyphSlotRec_ взаимно ссылаются
    # друг на друга через forward-declared opaque pointer typedef,
    # разрешаемые компилятором, видящим весь файл целиком), Cython требует
    # последовательного порядка объявлений сверху вниз. Разрываем цикл:
    # FT_GlyphSlotRec НЕ объявляет поле .face (типа FT_Face) — оно нам не
    # нужно (text.pyx никогда не идёт glyph -> face назад, только
    # face -> face.glyph вперёд после FT_Load_Glyph) — что снимает
    # необходимость взаимной ссылки.
    ctypedef struct FT_GlyphSlotRec:
        FT_UInt glyph_index
        FT_Glyph_Metrics metrics
        FT_Fixed linearHoriAdvance
        FT_Fixed linearVertAdvance
        FT_Vector advance
        FT_Bitmap bitmap
        FT_Int bitmap_left
        FT_Int bitmap_top
    ctypedef FT_GlyphSlotRec* FT_GlyphSlot

    ctypedef struct FT_FaceRec:
        FT_Long num_glyphs
        FT_String* family_name
        FT_String* style_name
        FT_UShort units_per_EM
        FT_Short ascender
        FT_Short descender
        FT_Short height
        FT_GlyphSlot glyph
    ctypedef FT_FaceRec* FT_Face

    ctypedef enum FT_Render_Mode:
        FT_RENDER_MODE_NORMAL   # 8-bit anti-aliased grayscale — единственный
                                   # режим, который используется в первой версии
                                   # (LCD-subpixel/monochrome — вне объёма)
        FT_RENDER_MODE_LIGHT
        FT_RENDER_MODE_MONO
        FT_RENDER_MODE_LCD
        FT_RENDER_MODE_LCD_V
        FT_RENDER_MODE_SDF

    cdef int FT_LOAD_DEFAULT
    cdef int FT_LOAD_NO_HINTING
    cdef int FT_LOAD_RENDER   # растеризует сразу в FT_Load_Glyph, без отдельного
                                # вызова FT_Render_Glyph — используется как основной
                                # путь в text.pyx (проще, меньше вызовов на глиф)
    cdef int FT_LOAD_NO_BITMAP
    cdef int FT_LOAD_COLOR

    FT_Error FT_Init_FreeType(FT_Library* alibrary)
    FT_Error FT_Done_FreeType(FT_Library library)

    FT_Error FT_New_Face(FT_Library library, const char* filepathname,
                           FT_Long face_index, FT_Face* aface)
    FT_Error FT_New_Memory_Face(FT_Library library, const FT_Byte* file_base,
                                  FT_Long file_size, FT_Long face_index, FT_Face* aface)
    FT_Error FT_Done_Face(FT_Face face)

    FT_Error FT_Set_Char_Size(FT_Face face, FT_F26Dot6 char_width, FT_F26Dot6 char_height,
                                FT_UInt horz_resolution, FT_UInt vert_resolution)
    FT_Error FT_Set_Pixel_Sizes(FT_Face face, FT_UInt pixel_width, FT_UInt pixel_height)

    FT_UInt FT_Get_Char_Index(FT_Face face, FT_ULong charcode)
    FT_Error FT_Load_Glyph(FT_Face face, FT_UInt glyph_index, FT_Int32 load_flags)
    FT_Error FT_Render_Glyph(FT_GlyphSlot slot, FT_Render_Mode render_mode)

    FT_Error FT_Get_Kerning(FT_Face face, FT_UInt left_glyph, FT_UInt right_glyph,
                              FT_UInt kern_mode, FT_Vector* akerning)


# ------------------------------------------------------------------ #
# hb-ft.h — официальный HarfBuzz<->FreeType интеграционный мост.
# ОТСУТСТВУЕТ в вендоренном paint/vendor/uharfbuzz/charfbuzz.pxd (сам
# uharfbuzz реализует связку HarfBuzz+FreeType иначе внутри своего
# _harfbuzz.pyx, не через hb-ft.h) — поэтому декларации здесь добавлены
# САМИ, а не взяты из вендоренного файла. hb_ft_font_create_referenced
# избавляет от ручного управления временем жизни FT_Face относительно
# hb_font_t (сам инкрементит FreeType refcount при создании и декрементит
# при hb_font_destroy) — предпочтительнее сырого hb_ft_font_create,
# который требует, чтобы вызывающий код гарантировал, что FT_Face
# переживёт hb_font_t сам по себе.
# ------------------------------------------------------------------ #

cdef extern from "hb-ft.h":
    hb.hb_font_t* hb_ft_font_create_referenced(FT_Face ft_face)


# ------------------------------------------------------------------ #
# Публичные структуры результата (не FreeType/HarfBuzz — наши, для
# передачи из text.pyx наружу в paint/painter.pyx). ПОЗИЦИИ И РАЗМЕРЫ
# УЖЕ В ПИКСЕЛЯХ (double), не в HarfBuzz-де-факто 26.6 fixed-point или
# FreeType-де-факто 26.6 — конвертация сделана внутри text.pyx, чтобы
# painter.pyx не должен был знать про fixed-point арифметику шрифтовых
# библиотек вообще (тот же принцип разделения ответственности, что и у
# layout/box.pxd — Box.content_width уже double px, не какой-то
# внутренний CSS-специфичный формат).
# ------------------------------------------------------------------ #

# Результат шейпинга — настоящие cdef-классы (раньше: два dict на глиф + tuple).
# Замер на 18k глифов: Python-объекты (dict) составляли 36% времени shape_and_rasterize_run и
# ~500 Б/глиф в L1-кэше; плюс ширину слова layout пересчитывал суммой по dict на каждый проход.
# Все поля readonly: объекты ОБЩИЕ между вызовами (glyph_cache отдаёт один и тот же ShapedRun
# разным вызывающим), и теперь мутацию запрещает сам тип, а не договорённость «не менять».
cdef class GlyphPos:
    cdef readonly uint32_t glyph_id
    cdef readonly double x_offset
    cdef readonly double y_offset
    cdef readonly double x_advance
    cdef readonly double y_advance
    cdef readonly uint32_t cluster


cdef class GlyphRaster:
    cdef readonly uint32_t glyph_id
    cdef readonly int32_t bitmap_left
    cdef readonly int32_t bitmap_top
    cdef readonly uint32_t width
    cdef readonly uint32_t height
    cdef readonly int32_t pitch
    cdef readonly bytes buffer


cdef class ShapedRun:
    cdef readonly list glyphs      # list[tuple[GlyphPos, GlyphRaster]]
    cdef readonly double width     # сумма x_advance всех глифов (px) — считается ОДИН раз при создании


ctypedef struct PositionedGlyph:
    uint32_t glyph_id       # FreeType/HarfBuzz glyph index (НЕ Unicode codepoint — это
                               # индекс в конкретном шрифтовом файле, шейпинг уже сделал
                               # codepoint -> glyph_id маппинг с учётом лигатур/subst)
    double x_offset          # px, смещение позиции глифа относительно pen position
                               # (HarfBuzz x_offset/y_offset — учитывает, например, диакритику)
    double y_offset
    double x_advance         # px, на сколько сдвинуть перо ПОСЛЕ этого глифа
    double y_advance
    uint32_t cluster         # индекс байта/codepoint в исходной строке, которому
                               # соответствует этот глиф — нужен для hit-testing
                               # (клик мышью -> какой символ) и для курсора/selection
                               # в будущем текстовом редактировании; НЕ реализовано в
                               # этой сессии, но поле уже здесь, т.к. hb_buffer отдаёт
                               # его бесплатно при шейпинге, откладывать нечего


ctypedef struct RasterizedGlyph:
    uint32_t glyph_id
    int32_t bitmap_left     # px смещение от pen position до левого края bitmap (FT_GlyphSlot.bitmap_left)
    int32_t bitmap_top      # px смещение от baseline до ВЕРХНЕГО края bitmap (не нижнего —
                               # Freetype-конвенция, см. комментарий в text.pyx у места использования)
    uint32_t width           # px, ширина bitmap
    uint32_t height          # px, высота bitmap
    int32_t pitch            # байт на строку bitmap (может быть больше width из-за выравнивания
                               # памяти — ОБЯЗАТЕЛЬНО использовать pitch, не width, при обходе buffer)
    unsigned char* buffer    # 8-bit grayscale alpha-канал (FT_RENDER_MODE_NORMAL), owned —
                               # см. docstring shape_and_rasterize_run в text.pyx про lifetime


# ------------------------------------------------------------------ #
# Публичные функции модуля (реализация в text.pyx)
# ------------------------------------------------------------------ #

# Инициализация/освобождение общей FT_Library — вызывается один раз на
# процесс (не на шрифт/строку), см. docstring в text.pyx. Возвращает
# непрозрачный Python-уровня handle (обёртка над FT_Library) —
# text.pyx сам решает внутреннее представление, наружу (в paint/painter.pyx)
# нужен только факт "движок инициализирован", не сам указатель.
cpdef object init_text_engine()

# Загружает шрифт из файла на диске, возвращает непрозрачный Python-уровня
# handle над FT_Face (обёртка). font_size_px — уже финальный пиксельный
# размер (em square в пикселях) — em/px конвертация из CSS font-size (с
# учётом DPI) это ответственность вызывающего кода (paint/painter.pyx или
# выше), не text.pyx.
cpdef object load_font(object engine, str font_path, double font_size_px)

# Главная точка входа: шейпинг + растеризация одного direction-однородного
# run текста (см. ограничение объёма сессии про UAX#9 bidi выше).
# text — Python str (Unicode codepoints, НЕ байты — HarfBuzz buffer сам
# принимает UTF-8/UTF-16/UTF-32, text.pyx кодирует в UTF-8 внутри).
# is_rtl — направление ЭТОГО run'а (True для арабского/иврита run'ов,
# False иначе) — определение того, ГДЕ проходят границы run'ов в смешанном
# тексте, это задача вызывающего кода (полноценный bidi-алгоритм — вне
# объёма). script — ISO 15924 4-буквенный код (напр. "Arab", "Latn",
# "Cyrl") для hb_buffer_set_script — влияет на выбор шейпинговых правил
# HarfBuzz (лигатуры/formы для арабского принципиально другие, чем для
# латиницы). Возвращает list[tuple[PositionedGlyph, RasterizedGlyph]] —
# для каждого позиционированного глифа сразу его растеризованный bitmap
# (объединено в одну функцию, а не раздельные shape()/rasterize(), т.к.
# raster зависит от glyph_id, который узнаётся только после шейпинга —
# разделение на два публичных вызова не давало бы возможности переиспользовать
# промежуточное состояние без утечки деталей реализации наружу).
cpdef ShapedRun shape_and_rasterize_run(object font, str text, bint is_rtl, str script)
