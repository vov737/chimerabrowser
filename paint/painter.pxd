# paint/painter.pxd — C-декларации для backend-agnostic растеризации box
# tree в список draw-команд.
#
# АРХИТЕКТУРНОЕ РЕШЕНИЕ (см. историю сессии, подробное обоснование там):
# painter.pyx строит НЕЙТРАЛЬНЫЙ список draw-команд (DrawCommand) — не
# знает про QPainter/Qt/shiboken вообще. Причина: shiboken6 даёт только
# int-адрес C++ объекта (Shiboken.getCppPointer), не типизированный
# cimport-совместимый .pxd — чтобы дёргать QPainter напрямую из Cython,
# пришлось бы писать свой cdef extern C++ контракт (как для QuickJS-NG) И
# собирать этот файл в --cplus режиме, отдельно от остальных чисто-C
# расширений проекта. Решено вместо этого: paint/ остаётся обычным
# C-расширением (как js/ и layout/), а Qt-специфичный рендер (перевод
# DrawCommand -> реальные вызовы QPainter.drawRect/drawText/etc) — уже
# задача gui/ (Python, последняя сессия по ARCHITECTURE.md), которая и
# так единственный модуль с правом знать про все остальные сразу.
#
# ОБЪЁМ ЭТОЙ СЕССИИ: обход box tree (аккумулируя абсолютные координаты
# из относительных Box.x/y — см. комментарий в box.pxd про то, что x/y
# заданы относительно containing block, не экрана), генерация команд
# заливки фона (background_color), рамки (border — ТОЛЬКО прямоугольная,
# без border-radius/border-style в этой сессии, см. ограничения ниже) и
# текста (через paint/text.pyx). Прокрутка/клиппинг/z-index/stacking
# contexts — НЕ в этой сессии (нужен полноценный CSS painting order
# алгоритм, который сам по себе большая тема — оставлено на будущее).

# Vibecoded with Claude Sonnet 5 on High effort, now with Sonnet 5.5 (you)

from libc.stdint cimport uint8_t, uint32_t
cimport layout.box as box


# ------------------------------------------------------------------ #
# RGBAColor — результат парсинга CSS-цвета (см. _parse_css_color в
# painter.pyx). 8-bit на канал (уже привычный веб-формат), alpha
# отдельным полем 0-255 (не 0.0-1.0 float) — совпадает с тем, как Qt
# QColor.setRgb(r, g, b, a) тоже принимает 0-255, что упростит gui/,
# когда оно будет транслировать DrawCommand в реальные Qt-вызовы (не
# обязательство нашего кода знать про Qt, просто совпадение конвенций
# облегчает жизнь дальше по цепочке).
# ------------------------------------------------------------------ #

ctypedef struct RGBAColor:
    uint8_t r
    uint8_t g
    uint8_t b
    uint8_t a


cpdef enum DrawCommandType:
    DRAW_RECT = 0          # заливка прямоугольника сплошным цветом (background)
    DRAW_BORDER = 1        # прямоугольная рамка (см. ограничения объёма выше)
    DRAW_TEXT_RUN = 2      # один шейпленный+растеризованный run текста
    DRAW_IMAGE = 3         # растровая картинка (<img>): x/y/width/height — область content box,
                           # image_url — ключ, по которому GUI достаёт пиксели


# ------------------------------------------------------------------ #
# DrawCommand — cdef class, не cdef struct. РЕШЕНО (см. историю сессии):
# формат команд — "C-struct с дискриминирующим полем command_type +
# union-подобные поля" ради скорости и предсказуемости раскладки памяти,
# НО как cdef class, а не голый cdef struct — потому что cdef struct
# невозможно положить в обычный Python list напрямую (list хранит
# PyObject*, не raw C struct), а список draw-команд должен быть обычным
# Python-объектом, который gui/ (чистый Python-код) сможет проитерировать
# без дополнительного слоя распаковки. cdef class с cdef public полями
# даёт и то, и другое: C-уровня раскладка полей (быстрее, чем dict) +
# естественный list[DrawCommand] на Python-стороне.
#
# "union-подобные поля" реализованы как ПРОСТО несколько наборов полей на
# одном классе (не настоящий C union — Cython/Python object model не
# поддерживает union полей внутри cdef class с ref-counted атрибутами
# вроде str/list) — какие поля актуальны, определяется по command_type,
# использующий код обязан смотреть на command_type ПЕРЕД чтением
# type-specific полей (то же соглашение, что у настоящего C union, просто
# без экономии памяти самого union — приемлемо, т.к. DrawCommand не
# создаётся в горячем цикле в количествах, где несколько лишних полей на
# объект имели бы значение).
# ------------------------------------------------------------------ #

cdef class DrawCommand:
    cdef public DrawCommandType command_type

    # Общие для ВСЕХ типов команд — абсолютные (уже накопленные при
    # обходе дерева, см. docstring paint_box_tree) экранные координаты
    # верхнего левого угла области, которую красит эта команда.
    cdef public double x
    cdef public double y
    cdef public double width
    cdef public double height

    # --- Поля для DRAW_RECT / DRAW_BORDER ---
    cdef public RGBAColor color
    cdef public double border_width   # только для DRAW_BORDER — толщина рамки в px,
                                         # одинаковая со всех 4 сторон в этой сессии
                                         # (раздельные top/right/bottom/left border-width
                                         # уже ЕСТЬ в ComputedStyle.border_width как
                                         # EdgeValues, но рендер разной толщины на разных
                                         # сторонах в одну DRAW_BORDER команду усложнил бы
                                         # gui/-сторону сильнее, чем стоит для этой сессии
                                         # — можно расширить позже без слома контракта,
                                         # добавив EdgeValues вместо double)

    # --- Поля для DRAW_TEXT_RUN ---
    cdef public list glyphs        # list[tuple[dict, dict]] — ПРЯМОЙ передаточный формат
                                      # из text.shape_and_rasterize_run (см. text.pxd) без
                                      # промежуточного распаковывания — painter.pyx не
                                      # трогает содержимое кортежей, просто переносит
                                      # результат text.pyx в DrawCommand как есть
    cdef public RGBAColor text_color

    # --- Поля для DRAW_IMAGE ---
    cdef public str image_url      # абсолютный URL картинки (Box.image_url)


# ------------------------------------------------------------------ #
# Публичные функции модуля (реализация в painter.pyx)
# ------------------------------------------------------------------ #

# Главная точка входа: обходит поддерево box, начиная с корня, накапливая
# АБСОЛЮТНЫЕ координаты (Box.x/y относительны containing block — см.
# комментарий в box.pxd), и возвращает плоский list[DrawCommand] в
# ПОРЯДКЕ ОТРИСОВКИ (родитель перед детьми — соответствует тому, что фон
# родителя должен рисоваться до содержимого детей, элементарный painting
# order без учёта z-index/stacking contexts, см. ограничения объёма
# модуля выше). text_engine/default_font — уже инициализированные через
# paint.text.init_text_engine()/load_font() объекты (paint/painter.pyx
# не создаёт свой text engine — эта ответственность у вызывающего кода,
# т.к. text engine один на процесс, не на один вызов paint_box_tree,
# см. docstring в text.pyx).
cpdef list paint_box_tree(box.Box root, object text_engine, object default_font,
                             double origin_x, double origin_y)
