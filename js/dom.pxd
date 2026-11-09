# js/dom.pxd — C-декларации для DOM Level 0/1/2 (мутируемое дерево узлов).
#
# Контракт модуля (см. ARCHITECTURE.md): экспортирует DOMNode (cdef class)
# как публичный C-совместимый интерфейс для layout/ и paint/ — те читают
# поля напрямую через .pxd, минуя Python-атрибуты, там где важна скорость
# (обход дерева на layout-проходе). js/engine.pyx НЕ импортирует этот файл
# (движок ничего не знает о DOM — только выполняет JS; связь JS<->DOM это
# отдельный биндинг-слой в dom.pyx, который знает и про Engine, и про DOMNode).
#
# Модель владения памятью: cdef class с автоматическим refcounting (решение
# зафиксировано в истории сессии) — не сырой malloc/free. Это значит узлы
# управляются как обычные Python-объекты снаружи (можно держать ссылку на
# DOMNode из Python-кода, GC разберётся), но поля объявлены через cdef для
# прямого C-доступа без атрибутного поиска там, где это доступно.

# Vibecoded with Claude Sonnet 5 on High effort, now with Sonnet 5.5 (you)

from libc.stdint cimport int32_t
cimport js.engine as qjs


# Числовые теги для типа узла — используются вместо строкового tag для
# быстрого сравнения в layout-проходе (напр. "это TEXT_NODE?" — сравнение
# int дешевле сравнения строк). Строковый tag (для элементов — "div",
# "span" и т.д.) хранится отдельно как обычный Python str атрибут, эти
# теги — только для базовой категоризации узла по типу DOM-ноды.
cpdef enum NodeType:
    ELEMENT_NODE = 1
    TEXT_NODE = 3
    COMMENT_NODE = 8
    DOCUMENT_NODE = 9
    DOCUMENT_FRAGMENT_NODE = 11


# Forward declaration: DOMNode ссылается на Document (в _register_subtree/
# _unregister_subtree) раньше, чем Document объявлен ниже в этом файле —
# Cython допускает forward-reference для cdef class через предварительное
# неполное объявление.
cdef class Document:
    """Корень дерева — соответствует window.document в JS. Отдельный класс
    от DOMNode (не просто DOMNode с node_type=DOCUMENT_NODE), т.к. Document
    несёт дополнительное состояние, которого нет у обычных узлов: реестр
    node_id -> DOMNode (для getElementById и подобных быстрых lookup) и
    базовый URL страницы (нужен при резолве относительных ссылок из JS,
    напр. new URL(x) или location-related API в будущем)."""

    cdef public DOMNode root
    cdef public dict node_registry        # dict[int32_t, DOMNode] — node_id -> узел
    cdef public str base_url
    cdef public int32_t next_node_id      # счётчик для узлов, создаваемых из JS (createElement)
    cdef public int32_t mutation_count    # растёт при ЛЮБОМ изменении дерева/атрибутов/текста: TabWidget по нему решает, нужен ли relayout
                                            # начинается ПОСЛЕ максимального node_id из parser/html.py,
                                            # чтобы не пересечься с уже существующими id

    cdef object _engine   # ссылка на Engine (Python-уровень) — для доступа к JSContext
                            # при биндинге document в window; не публичный C-контракт


cdef class DOMNode:
    # -------------------------------------------------------------- #
    # Поля, читаемые напрямую из layout/paint через cimport (без Python
    # attribute lookup) — эта часть и есть публичный C-контракт .pxd.
    # -------------------------------------------------------------- #

    cdef public int32_t node_id       # стабильный id, соответствует node_id из parser/html.py

    # Кэш вычисленного стиля между перерасчётами раскладки (см. cascade.compute_style_cached).
    # ComputedStyle после вычисления layout/paint НЕ мутируют — один объект безопасно переиспользуется.
    cdef public object cached_style   # box.ComputedStyle или None
    cdef public bint style_dirty      # собственный стиль мог измениться: новый/перемещённый узел, смена атрибута
    cdef public bint kids_dirty       # у детей изменился состав/порядок — стили сиблингов могут измениться
    cdef public int style_serial      # serial RuleIndex, с которым посчитан cached_style
    cdef public NodeType node_type
    cdef public str tag                # "div", "span", "#text" для текстовых узлов, и т.д.
    cdef public str text_content        # непосредственный текст узла (для TEXT_NODE), None иначе

    # Дерево — сырые ссылки на другие DOMNode (не int32 индексы): т.к. это
    # cdef class с refcounting, хранение прямых ссылок безопасно (Python
    # разберётся с циклами через generational GC — parent<->children это
    # классический reference cycle, cyclic GC для cdef class в Cython
    # работает так же, как для обычных Python-классов).
    cdef public DOMNode parent
    cdef public list children           # list[DOMNode] — Python list, не C-массив:
                                          # операции вставки/удаления детей (JS insertBefore,
                                          # removeChild) на список Python быстрее в реализации,
                                          # чем ручной realloc C-массива на каждую мутацию
    cdef public DOMNode next_sibling
    cdef public DOMNode previous_sibling

    # -------------------------------------------------------------- #
    # Атрибуты — обычный Python dict, не C-структура: атрибуты меняются
    # редко относительно частоты обхода дерева (layout/paint читают
    # tag/children/text на КАЖДЫЙ проход, но setAttribute вызывается
    # эпизодически из JS) — нет смысла усложнять C-представление ради
    # редкого пути.
    # -------------------------------------------------------------- #

    cdef public dict attrs               # dict[str, str]

    # -------------------------------------------------------------- #
    # Заготовка под layout/box.pxd — поле для side-table box'а, который
    # layout/ вычислит для этого узла. NULL/None до первого layout-прохода.
    # Объявлено здесь (не в layout/box.pxd), чтобы избежать циклического
    # импорта dom.pxd<->box.pxd — box.pxd будет импортировать dom.pxd,
    # не наоборот, а связь "у этого узла есть свой box" естественно живёт
    # на самом узле как opaque-ссылка (void*), которую распаковывает
    # только layout/paint, знающие реальный тип.
    # -------------------------------------------------------------- #

    cdef void* layout_box_ptr            # opaque-указатель на будущий Box из layout/box.pxd

    # -------------------------------------------------------------- #
    # Приватное состояние JS<->Python моста (не публичный C-контракт —
    # эти поля не нужны layout/paint, только внутренней механике dom.pyx).
    # Все cdef-поля cdef class должны быть объявлены именно в .pxd (не в
    # .pyx) — таково правило Cython для extension types с разделённой
    # декларацией/реализацией.
    # -------------------------------------------------------------- #

    cdef object _js_wrapper           # зарезервировано под будущую обёртку JSValue, пока не используется впрямую
    cdef bint _js_wrapper_valid
    cdef object _owner_document        # Document, которому принадлежит узел — для доступа к node_registry при мутациях

    cdef void _register_subtree(self, Document doc)
    cdef void _unregister_subtree(self, Document doc)
    cdef qjs.JSValue _get_or_create_js_wrapper(self, qjs.Engine engine)
