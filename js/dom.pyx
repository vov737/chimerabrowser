# js/dom.pyx — DOM Level 0/1/2, мутируемое дерево + JS-биндинги.
#
# Контракт модуля (см. ARCHITECTURE.md): строит DOMNode/Document дерево из
# parser.html.ParsedDocument (immutable snapshot -> мутируемое C-дерево),
# и связывает это дерево с window.document внутри переданного js.engine.Engine
# — JS-код страницы получает настоящий document.getElementById/createElement/
# appendChild и т.д., который мутирует ТЕ ЖЕ узлы, что видны из Python-стороны
# (layout/paint читают их напрямую через .pxd, без копирования).
#
# Модель JS<->Python связи: каждый DOMNode ЛЕНИВО получает JS-обёртку (JS
# object с opaque=указатель на DOMNode) только при первом обращении из JS —
# не все узлы страницы нужны JS-коду одновременно, создавать JS-обёртку для
# каждого узла заранее было бы лишней работой на страницах без активного JS.
# JS-обёртка держится в DOMNode._js_wrapper (WeakRef семантика не нужна:
# JSValue живёт, пока жив JSContext, а DOMNode пока жив Python-граф — цикл
# JS-object -> opaque -> DOMNode -> _js_wrapper -> JS-object разрывается
# вручную в finalizer, см. _dom_node_finalizer).

# Vibecoded with Claude Sonnet 5 on High effort, now with Sonnet 5.5 (you)

from libc.stdint cimport int32_t, uintptr_t
from cpython.object cimport PyObject

cimport js.engine as qjs
from js.engine cimport Engine

from parser.html import ParsedDocument, DOMNode as ParsedDOMNode


cdef extern from "Python.h":
    void Py_INCREF(object o)
    void Py_DECREF(object o)


cdef class _JSValueBox:
    """Тонкая обёртка вокруг JSValue (C-структуры) — нужна, чтобы держать
    JSValue внутри `cdef object` поля DOMNode._js_wrapper: сама JSValue не
    является Python-объектом, а cdef class может хранить C-структуру как
    обычное cdef-поле и при этом сам оставаться полноценным Python-object
    (значит подходит для хранения в obj-типизированном слоте)."""
    cdef qjs.JSValue value


# NodeType доступен как module-level класс (from js.dom import NodeType),
# конкретные значения — через NodeType.ELEMENT_NODE и т.д. (Cython cpdef enum
# не даёт голых module-level имён вроде отдельного ELEMENT_NODE — доступ
# всегда через сам класс NodeType, как обычный Python IntEnum-подобный тип).


class DOMError(Exception):
    """Ошибки уровня Python API (не JS-исключения — те бросаются внутри
    JS-контекста через JS_ThrowTypeError и ловятся уже как JSEvalError)."""


# ---------------------------------------------------------------------- #
# Регистрация JS-класса для DOMNode. ВАЖНО про модель QuickJS-NG:
# JS_NewClassID выделяет ID один раз на ПРОЦЕСС (устройство самого
# QuickJS-NG — ID глобальны, чтобы объекты одного класса можно было
# консистентно опознавать между разными JSRuntime), НО JS_NewClass
# (собственно регистрация класса — finalizer и т.д. — В КОНКРЕТНОМ
# рантайме) должна вызываться ОТДЕЛЬНО для КАЖДОГО JSRuntime. Изначальная
# реализация ошибочно регистрировала класс только в первом созданном
# Engine и пропускала регистрацию для всех последующих (флаг был
# process-wide, а не per-runtime) — это давало JS_NewObjectClass на
# незарегистрированном для этого rt классе, undefined behavior,
# воспроизводилось как сегфолт при использовании второго Engine.
# ---------------------------------------------------------------------- #

cdef qjs.JSClassID _dom_node_class_id = 0
cdef bint _dom_node_class_id_allocated = False


cdef void _dom_node_finalizer(qjs.JSRuntime* rt, qjs.JSValue val) noexcept:
    """Вызывается JS GC, когда JS-обёртка узла становится недостижимой.
    Разрывает обратную ссылку DOMNode -> JS-обёртка, чтобы не держать
    dangling-указатель на уже освобождаемый JSValue (после finalizer сам
    JSValue больше не валиден для любых операций)."""
    cdef void* opaque = qjs.JS_GetOpaque(val, _dom_node_class_id)
    if opaque != NULL:
        node = <object>opaque
        if isinstance(node, DOMNode):
            (<DOMNode>node)._js_wrapper_valid = False
        # снимаем Python-ссылку, которую держали через Py_INCREF в
        # _get_or_create_js_wrapper — иначе DOMNode никогда не будет
        # собран Python GC, даже когда на него не осталось Python-ссылок,
        # т.к. эта ссылка из C не видна обычному refcounting автоматически.
        Py_DECREF(<object>opaque)


cdef bint _class_ids_allocated = False


cdef void _reserve_class_ids(qjs.JSRuntime* rt) noexcept:
    """Гарантирует, что ID классов DOMNode/Document одинаковы во всех рантаймах И не
    пересекаются с ID, которые выдаст JS_NewClassID этого рантайма.

    В QuickJS-NG счётчик пользовательских class id (rt->js_class_id_alloc) — ПО-РАНТАЙМОВЫЙ,
    а не глобальный. Раньше ID выделялись «один раз на процесс» из первого рантайма
    (DOMNode=67), а Document в новом рантайме получал из его свежего счётчика тот же 67:
    класс Document регистрировался под id DOMNode, обёртки узлов создавались как Document с
    чужим finalizer'ом, флаг _js_wrapper_valid не сбрасывался -> JS_DupValue по освобождённой
    памяти (use-after-free, «Windows fatal exception: access violation» на тяжёлых страницах).

    Схема: ID обоих классов выделяются СРАЗУ, из первого рантайма; в каждый следующий рантайм
    «сжигаются» значения счётчика до превышения наших ID, чтобы никто другой их не получил."""
    global _class_ids_allocated, _dom_node_class_id_allocated, _document_class_id_allocated
    cdef qjs.JSClassID tmp
    cdef qjs.JSClassID highest
    if not _class_ids_allocated:
        qjs.JS_NewClassID(rt, &_dom_node_class_id)
        qjs.JS_NewClassID(rt, &_document_class_id)
        _dom_node_class_id_allocated = True
        _document_class_id_allocated = True
        _class_ids_allocated = True
        return
    highest = _dom_node_class_id if _dom_node_class_id > _document_class_id else _document_class_id
    while True:
        tmp = 0
        qjs.JS_NewClassID(rt, &tmp)
        if tmp > highest:
            break


cdef void _ensure_dom_node_class_registered(qjs.JSRuntime* rt) noexcept:
    global _dom_node_class_id, _dom_node_class_id_allocated

    # uintptr_t, НЕ long: на Windows x64 (LLP64) sizeof(long) == 4 байта,
    # но sizeof(void*) == 8 — усечение указателя до long обрезает старшие
    # 32 бита адреса и может дать коллизию двух разных JSRuntime* с
    # совпадающими младшими 32 битами. Тогда для второго рантайма
    # регистрация класса молча пропускается (rt_key уже "в множестве" из-за
    # чужого рантайма) — тот же undefined behavior/сегфолт на
    # JS_NewObjectClass с незарегистрированным для этого rt классом, что
    # уже был найден и исправлен для process-wide vs per-runtime бага.
    # uintptr_t гарантированно той же ширины, что указатель, на любой
    # платформе — единственный безопасный целочисленный тип для этого.
    # Регистрацию проверяем у САМОГО рантайма (JS_IsRegisteredClass), а не по адресу
    # JSRuntime* в Python-множестве: после освобождения рантайма (смена страницы) malloc
    # отдаёт тот же адрес следующему, множество говорило «уже зарегистрирован», класс в
    # новом рантайме оставался НЕзарегистрированным (нет finalizer, class_id за пределами
    # class_array) -> use-after-free обёрток -> access violation на тяжёлых страницах.

    if _class_ids_allocated and qjs.JS_IsRegisteredClass(rt, _dom_node_class_id):
        return
    _reserve_class_ids(rt)
    if qjs.JS_IsRegisteredClass(rt, _dom_node_class_id):
        return

    cdef qjs.JSClassDef class_def
    class_def.class_name = "DOMNode"
    class_def.finalizer = _dom_node_finalizer
    class_def.gc_mark = NULL
    class_def.call = NULL
    class_def.exotic = NULL

    qjs.JS_NewClass(rt, _dom_node_class_id, &class_def)


# ---------------------------------------------------------------------- #
# DOMNode — реализация методов поверх полей из dom.pxd
# ---------------------------------------------------------------------- #

cdef class DOMNode:

    def __cinit__(self):
        self.node_id = 0
        self.node_type = NodeType.ELEMENT_NODE
        self.tag = ""
        self.text_content = None
        self.parent = None
        self.children = []
        self.next_sibling = None
        self.previous_sibling = None
        self.attrs = {}
        self.layout_box_ptr = NULL
        self._js_wrapper = None
        self._js_wrapper_valid = False
        self._owner_document = None
        self.cached_style = None
        self.style_dirty = True
        self.kids_dirty = False
        self.style_serial = -1

    # ------------------------------------------------------------------ #
    # DOM Level 1 базовые методы (Python API — вызывается и из dom.pyx
    # самого биндинга, и напрямую из Python-кода, напр. gui/devtools.py)
    # ------------------------------------------------------------------ #

    def append_child(self, DOMNode child not None) -> None:
        """Аналог node.appendChild(child). Если child уже был где-то
        прикреплён — сначала открепляется оттуда (по спеке DOM Level 1,
        узел может быть только в одном месте дерева одновременно)."""
        if child.parent is not None:
            child.parent.remove_child(child)

        if self.children:
            # ВАЖНО: явный len(...)-1, НЕ children[-1] — при глобальной
            # директиве wraparound=False (см. setup.py) отрицательная
            # индексация Python list даёт undefined behavior на уровне
            # сгенерированного C (компилятор буквально предупреждает об
            # этом: "the result of using negative indices ... is undefined").
            # Открытый баг этого места дал реальный сегфолт при первом
            # включении wraparound=False — исправлено на явную безопасную
            # форму, не зависящую от того, включена директива или нет.
            last = self.children[len(self.children) - 1]
            last.next_sibling = child
            child.previous_sibling = last
        else:
            child.previous_sibling = None

        child.next_sibling = None
        child.parent = self
        self.children.append(child)
        child.style_dirty = True
        self.kids_dirty = True

        if self._owner_document is not None:
            child._register_subtree(self._owner_document)

    def remove_child(self, DOMNode child not None) -> None:
        if child.parent is not self:
            raise DOMError("node is not a child of this node")

        if child.previous_sibling is not None:
            child.previous_sibling.next_sibling = child.next_sibling
        if child.next_sibling is not None:
            child.next_sibling.previous_sibling = child.previous_sibling

        self.children.remove(child)
        child.parent = None
        child.next_sibling = None
        child.previous_sibling = None
        self.kids_dirty = True

        if self._owner_document is not None:
            child._unregister_subtree(self._owner_document)

    def insert_before(self, DOMNode new_node not None, DOMNode reference_node) -> None:
        """Аналог node.insertBefore(newNode, referenceNode).
        reference_node=None означает "вставить в конец" (append)."""
        if reference_node is None:
            self.append_child(new_node)
            return
        if reference_node.parent is not self:
            raise DOMError("reference_node is not a child of this node")

        if new_node.parent is not None:
            new_node.parent.remove_child(new_node)

        idx = self.children.index(reference_node)
        prev = reference_node.previous_sibling

        new_node.previous_sibling = prev
        new_node.next_sibling = reference_node
        reference_node.previous_sibling = new_node
        if prev is not None:
            prev.next_sibling = new_node

        new_node.parent = self
        self.children.insert(idx, new_node)
        new_node.style_dirty = True
        self.kids_dirty = True

        if self._owner_document is not None:
            new_node._register_subtree(self._owner_document)

    def replace_child(self, DOMNode new_node not None, DOMNode old_child not None) -> DOMNode:
        """Аналог node.replaceChild(newChild, oldChild). Возвращает
        замещённый (старый) узел — так по спеке DOM Level 1, не новый."""
        if old_child.parent is not self:
            raise DOMError("old_child is not a child of this node")

        if new_node is old_child:
            # replaceChild(x, x) — по спеке безвредный no-op, узел просто
            # остаётся на месте. Без этой явной проверки код ниже вызвал бы
            # remove_child(new_node) и following remove_child(old_child) на
            # ОДНОМ И ТОМ ЖЕ объекте — второй remove_child упал бы с
            # DOMError("node is not a child"), т.к. parent уже None после
            # первого.
            return old_child

        # new_node открепляем ПЕРВЫМ, до вычисления idx/prev/nxt: если
        # new_node уже был ребёнком ЭТОГО ЖЕ родителя и стоял раньше
        # old_child в списке, удаление сдвинуло бы индексы и старый idx
        # (посчитанный до этого удаления) указывал бы на позицию на 1
        # правее нужной. Пересчитываем всё заново уже относительно
        # состояния self.children после ухода new_node — тогда idx всегда
        # корректен вне зависимости от взаимного расположения new_node и
        # old_child.
        if new_node.parent is not None:
            new_node.parent.remove_child(new_node)

        prev = old_child.previous_sibling
        nxt = old_child.next_sibling
        idx = self.children.index(old_child)

        self.remove_child(old_child)

        new_node.previous_sibling = prev
        new_node.next_sibling = nxt
        if prev is not None:
            prev.next_sibling = new_node
        if nxt is not None:
            nxt.previous_sibling = new_node

        new_node.parent = self
        self.children.insert(idx, new_node)
        new_node.style_dirty = True
        self.kids_dirty = True

        if self._owner_document is not None:
            new_node._register_subtree(self._owner_document)

        return old_child

    def clone_node(self, bint deep = False) -> DOMNode:
        """Аналог node.cloneNode(deep). Клон — ВСЕГДА отсоединённый узел
        (parent=None, sibling=None), как того требует спека DOM Level 1 —
        appendChild/insertBefore вызывающая сторона делает сама. Клон
        получает node_id=0 (не привязан ни к какому Document — реальный
        уникальный id выдаётся только при вставке в дерево конкретного
        документа через createElement-подобный путь; присвоение id здесь
        потребовало бы доступа к owner Document, которого у отсоединённого
        клона может не быть, если клонируется узел, ещё не вставленный
        никуда). attrs копируется НОВЫМ dict (не той же ссылкой) — иначе
        setAttribute на клоне отражался бы на оригинале."""
        clone = DOMNode()
        clone.node_id = 0
        clone.node_type = self.node_type
        clone.tag = self.tag
        clone.text_content = self.text_content
        clone.attrs = dict(self.attrs)

        cdef DOMNode child_clone
        if deep:
            for child in self.children:
                child_clone = (<DOMNode>child).clone_node(True)
                child_clone.parent = clone
                clone.children.append(child_clone)
            for i in range(len(clone.children)):
                if i > 0:
                    clone.children[i].previous_sibling = clone.children[i - 1]
                    clone.children[i - 1].next_sibling = clone.children[i]

        return clone

    cdef void _register_subtree(self, Document doc):
        doc.mutation_count += 1
        self._owner_document = doc
        doc.node_registry[self.node_id] = self
        cdef DOMNode child
        for child in self.children:
            child._register_subtree(doc)

    cdef void _unregister_subtree(self, Document doc):
        doc.mutation_count += 1
        doc.node_registry.pop(self.node_id, None)
        # _owner_document НЕ обнуляем: по спеке ownerDocument отсоединённого узла остаётся тем
        # же документом. Иначе у снятого с дерева узла пропадал путь к Engine, и
        # firstChild/childNodes/parentNode для него возвращали null/[] при реально
        # существующих детях.
        cdef DOMNode child
        for child in self.children:
            child._unregister_subtree(doc)

    def get_attribute(self, str name) -> str | None:
        return self.attrs.get(name)

    def has_attribute(self, str name) -> bool:
        return name in self.attrs

    def set_attribute(self, str name, str value) -> None:
        if self._owner_document is not None:
            (<Document>self._owner_document).mutation_count += 1
        self.attrs[name] = value
        self.style_dirty = True
        if self.parent is not None:
            self.parent.kids_dirty = True

    def remove_attribute(self, str name) -> None:
        if self._owner_document is not None:
            (<Document>self._owner_document).mutation_count += 1
        self.attrs.pop(name, None)
        self.style_dirty = True
        if self.parent is not None:
            self.parent.kids_dirty = True

    def has_child_nodes(self) -> bool:
        return len(self.children) > 0

    def __repr__(self):
        if self.node_type == NodeType.TEXT_NODE:
            preview = (self.text_content or "")[:30]
            return f"<DOMNode #text {preview!r}>"
        return f"<DOMNode <{self.tag}> id={self.node_id}>"

    cdef qjs.JSValue _get_or_create_js_wrapper(self, Engine engine):
        """Возвращает JS-объект-обёртку этого узла, создавая её при первом
        обращении (см. docstring модуля про ленивую стратегию). Обёртка —
        JS-объект класса DOMNode (JSClassID) с opaque=указатель на этот
        Python DOMNode. Держим Python-ссылку на self через Py_INCREF на
        момент создания обёртки — иначе Python GC мог бы собрать узел, пока
        JS ещё держит на него JSValue (JS refcounting и Python refcounting
        — два независимых мира, opaque-указатель сам по себе НЕ увеличивает
        Python refcount)."""
        _ensure_dom_node_class_registered(engine._rt)

        if self._js_wrapper_valid and self._js_wrapper is not None:
            # КРИТИЧНО: JS_DupValue обязателен здесь. Каждый JSValue,
            # возвращаемый из нативной C-функции в JS-мир, интерпретируется
            # QuickJS-NG как передача ОТДЕЛЬНОЙ ссылки с собственным
            # refcount — вызывающая JS-сторона потом освободит её как
            # обычно (var/scope end/GC). Если возвращать один и тот же
            # закэшированный JSValue повторно БЕЗ дублирования, второй
            # "потребитель" в JS будет думать, что владеет независимой
            # ссылкой, хотя реальный refcount не был увеличен — при
            # освобождении обеих "ссылок" JS decrement'ирует refcount
            # дважды за одно увеличение, что даёт use-after-free/double-free
            # (именно так проявлялся баг — сегфолт на втором обращении к
            # уже закэшированной обёртке одного узла).
            return qjs.JS_DupValue(engine._ctx, (<_JSValueBox>self._js_wrapper).value)

        cdef qjs.JSValue obj = qjs.JS_NewObjectClass(engine._ctx, _dom_node_class_id)
        Py_INCREF(self)
        qjs.JS_SetOpaque(obj, <void*><PyObject*>self)

        box = _JSValueBox()
        box.value = obj
        self._js_wrapper = box
        self._js_wrapper_valid = True
        return obj


# ---------------------------------------------------------------------- #
# Document — корень дерева + JS document объект
# ---------------------------------------------------------------------- #

cdef class Document:

    def __cinit__(self):
        self.root = None
        self.node_registry = {}
        self.base_url = ""
        self.next_node_id = 1
        self.mutation_count = 0
        self._engine = None

    def get_element_by_id(self, str element_id) -> DOMNode | None:
        """Аналог document.getElementById. Линейный проход по registry
        (O(n) по числу узлов документа) — registry индексирован по node_id,
        не по атрибуту id, так что это НЕ O(1) lookup, просто проход без
        рекурсии по дереву (что немного дешевле обхода children на каждом
        уровне). Полноценный id->node индекс — оптимизация на будущее,
        если профилирование покажет, что это узкое место (getElementById
        обычно не вызывается в горячих циклах достаточно часто, чтобы это
        было критично на старте)."""
        cdef DOMNode node
        cdef DOMNode top
        for node in self.node_registry.values():
            if node.attrs.get("id") == element_id:
                top = node
                while top.parent is not None:
                    top = top.parent
                if top is self.root:   # узел из отсоединённого поддерева getElementById не находит
                    return node
        return None

    def create_element(self, str tag) -> DOMNode:
        """Аналог document.createElement(tag). Узел НЕ прикреплён к дереву
        сразу (как и в спеке — createElement создаёт отсоединённый узел,
        вызывающий код сам делает appendChild/insertBefore)."""
        node = DOMNode()
        node.node_id = self.next_node_id
        self.next_node_id += 1
        node.node_type = NodeType.ELEMENT_NODE
        node.tag = tag.lower()
        node._owner_document = self
        return node

    def create_text_node(self, str data) -> DOMNode:
        node = DOMNode()
        node.node_id = self.next_node_id
        self.next_node_id += 1
        node.node_type = NodeType.TEXT_NODE
        node.tag = "#text"
        node.text_content = data
        node._owner_document = self
        return node

    def create_comment(self, str data) -> DOMNode:
        node = DOMNode()
        node.node_id = self.next_node_id
        self.next_node_id += 1
        node.node_type = NodeType.COMMENT_NODE
        node.tag = "#comment"
        node.text_content = data
        node._owner_document = self
        return node

    def create_fragment(self) -> DOMNode:
        node = DOMNode()
        node.node_id = self.next_node_id
        self.next_node_id += 1
        node.node_type = NodeType.DOCUMENT_FRAGMENT_NODE
        node.tag = "#document-fragment"
        node._owner_document = self
        return node


def build_document(parsed: ParsedDocument) -> Document:
    """Строит мутируемое Document/DOMNode дерево из immutable снимка
    parser.html.ParsedDocument. node_id узлов СОХРАНЯЮТСЯ теми же, что были
    в снимке (это и есть весь смысл node_id — стабильная адресация между
    parser/ и js/, см. ARCHITECTURE.md).

    Два прохода по дереву неизбежны: parser/html.py хранит текст узла КАК
    ПОЛЕ на самом элементе, а DOM Level 1 требует отдельного TEXT_NODE
    ребёнка для текста — этим синтетическим text-узлам, которых не было в
    исходном снимке, нужны свои уникальные node_id, не пересекающиеся с
    существующими. Первый проход находит max_id среди РЕАЛЬНЫХ узлов
    снимка; второй строит дерево, раздавая синтетическим text-узлам id
    начиная с max_id+1."""
    doc = Document()
    doc.base_url = parsed.base_url

    cdef int32_t max_real_id = _find_max_node_id(parsed.root)
    cdef int32_t next_synthetic_id = max_real_id + 1

    doc.root = _convert_parsed_node(parsed.root, doc, &next_synthetic_id)
    doc.next_node_id = next_synthetic_id

    return doc


cdef int32_t _find_max_node_id(object parsed_node):
    cdef int32_t result = parsed_node.node_id
    cdef int32_t child_max
    for child in parsed_node.children:
        child_max = _find_max_node_id(child)
        if child_max > result:
            result = child_max
    return result


cdef DOMNode _convert_parsed_node(object parsed_node, Document doc, int32_t* next_synthetic_id):
    """parsed_node — parser.html.DOMNode (NamedTuple snapshot). Рекурсивно
    строит соответствующее дерево js.dom.DOMNode (мутируемое, cdef class).
    next_synthetic_id — счётчик для id синтетических text-узлов (см.
    build_document), передаётся по указателю и инкрементируется по ходу
    обхода, чтобы каждый text-узел получил гарантированно уникальный id."""
    node = DOMNode()
    node.node_id = parsed_node.node_id
    node.tag = parsed_node.tag
    node.attrs = dict(parsed_node.attrs)

    if parsed_node.text is not None:
        text_node = DOMNode()
        text_node.node_id = next_synthetic_id[0]
        next_synthetic_id[0] += 1
        text_node.node_type = NodeType.TEXT_NODE
        text_node.tag = "#text"
        text_node.text_content = parsed_node.text
        text_node.parent = node
        node.children.append(text_node)
        doc.node_registry[text_node.node_id] = text_node
        text_node._owner_document = doc

    cdef DOMNode child_node
    for child in parsed_node.children:
        child_node = _convert_parsed_node(child, doc, next_synthetic_id)
        child_node.parent = node
        node.children.append(child_node)

    # линкуем siblings в пределах уже собранных children (включая
    # синтетический text_node, если он есть, — он всегда первый ребёнок
    # в этой реализации, что соответствует порядку "текст, потом теги"
    # только если сам HTML был именно в таком порядке; для полной точности
    # позиции текста относительно дочерних элементов понадобится доработка
    # parser/html.py, чтобы возвращать текст с указанием позиции — TODO)
    cdef int i
    for i in range(len(node.children)):
        if i > 0:
            node.children[i].previous_sibling = node.children[i - 1]
            node.children[i - 1].next_sibling = node.children[i]

    doc.node_registry[node.node_id] = node
    node._owner_document = doc
    return node


# ---------------------------------------------------------------------- #
# Нативные JS-методы DOM-узлов. Каждая функция — обычный JSCFunction:
# (ctx, this_val, argc, argv) -> JSValue. this_val — JS-обёртка узла, на
# котором вызван метод; opaque этого this_val даёт Python DOMNode.
# ---------------------------------------------------------------------- #

cdef DOMNode _node_from_this(qjs.JSContext* ctx, qjs.JSValue this_val):
    """Достаёт Python DOMNode из opaque JS-объекта this_val. Возвращает
    None (не бросает исключение сама), если opaque пуст или не DOMNode —
    вызывающая nativeфункция сама решает, как на это реагировать (обычно
    JS_ThrowTypeError с понятным сообщением)."""
    cdef void* opaque = qjs.JS_GetOpaque(this_val, _dom_node_class_id)
    if opaque == NULL:
        return None
    obj = <object><PyObject*>opaque
    if not isinstance(obj, DOMNode):
        return None
    return <DOMNode>obj


cdef qjs.JSValue _js_append_child(qjs.JSContext* ctx, qjs.JSValue this_val,
                                     int argc, qjs.JSValue* argv) noexcept:
    node = _node_from_this(ctx, this_val)
    if node is None:
        return qjs.JS_ThrowTypeError(ctx, "%s", b"appendChild called on non-DOMNode object")
    if argc < 1:
        return qjs.JS_ThrowTypeError(ctx, "%s", b"appendChild requires 1 argument")

    cdef void* child_opaque = qjs.JS_GetOpaque(argv[0], _dom_node_class_id)
    if child_opaque == NULL:
        return qjs.JS_ThrowTypeError(ctx, "%s", b"appendChild argument must be a Node")

    child_obj = <object><PyObject*>child_opaque
    if not isinstance(child_obj, DOMNode):
        return qjs.JS_ThrowTypeError(ctx, "%s", b"appendChild argument must be a Node")

    try:
        (<DOMNode>node).append_child(<DOMNode>child_obj)
    except DOMError as exc:
        return qjs.JS_ThrowTypeError(ctx, "%s", str(exc).encode("utf-8"))

    return qjs.JS_DupValue(ctx, argv[0])  # appendChild возвращает добавленный узел, по спеке DOM


cdef qjs.JSValue _js_remove_child(qjs.JSContext* ctx, qjs.JSValue this_val,
                                     int argc, qjs.JSValue* argv) noexcept:
    node = _node_from_this(ctx, this_val)
    if node is None:
        return qjs.JS_ThrowTypeError(ctx, "%s", b"removeChild called on non-DOMNode object")
    if argc < 1:
        return qjs.JS_ThrowTypeError(ctx, "%s", b"removeChild requires 1 argument")

    cdef void* child_opaque = qjs.JS_GetOpaque(argv[0], _dom_node_class_id)
    if child_opaque == NULL:
        return qjs.JS_ThrowTypeError(ctx, "%s", b"removeChild argument must be a Node")

    child_obj = <object><PyObject*>child_opaque

    try:
        (<DOMNode>node).remove_child(<DOMNode>child_obj)
    except DOMError as exc:
        return qjs.JS_ThrowTypeError(ctx, "%s", str(exc).encode("utf-8"))

    return qjs.JS_DupValue(ctx, argv[0])


cdef qjs.JSValue _js_get_attribute(qjs.JSContext* ctx, qjs.JSValue this_val,
                                      int argc, qjs.JSValue* argv) noexcept:
    node = _node_from_this(ctx, this_val)
    if node is None:
        return qjs.JS_ThrowTypeError(ctx, "%s", b"getAttribute called on non-DOMNode object")
    if argc < 1:
        return qjs.JS_ThrowTypeError(ctx, "%s", b"getAttribute requires 1 argument")

    name = qjs.jsvalue_to_str(ctx, argv[0])
    value = (<DOMNode>node).get_attribute(name)
    if value is None:
        return _js_null_value()
    return qjs.from_python(ctx, value)


cdef qjs.JSValue _js_set_attribute(qjs.JSContext* ctx, qjs.JSValue this_val,
                                      int argc, qjs.JSValue* argv) noexcept:
    node = _node_from_this(ctx, this_val)
    if node is None:
        return qjs.JS_ThrowTypeError(ctx, "%s", b"setAttribute called on non-DOMNode object")
    if argc < 2:
        return qjs.JS_ThrowTypeError(ctx, "%s", b"setAttribute requires 2 arguments")

    name = qjs.jsvalue_to_str(ctx, argv[0])
    value = qjs.jsvalue_to_str(ctx, argv[1])
    (<DOMNode>node).set_attribute(name, value)
    return _js_undefined_value()


cdef qjs.JSValue _js_remove_attribute(qjs.JSContext* ctx, qjs.JSValue this_val,
                                         int argc, qjs.JSValue* argv) noexcept:
    node = _node_from_this(ctx, this_val)
    if node is None:
        return qjs.JS_ThrowTypeError(ctx, "%s", b"removeAttribute called on non-DOMNode object")
    if argc < 1:
        return qjs.JS_ThrowTypeError(ctx, "%s", b"removeAttribute requires 1 argument")

    name = qjs.jsvalue_to_str(ctx, argv[0])
    (<DOMNode>node).remove_attribute(name)
    return _js_undefined_value()


cdef qjs.JSValue _js_has_attribute(qjs.JSContext* ctx, qjs.JSValue this_val,
                                      int argc, qjs.JSValue* argv) noexcept:
    node = _node_from_this(ctx, this_val)
    if node is None:
        return qjs.JS_ThrowTypeError(ctx, "%s", b"hasAttribute called on non-DOMNode object")
    if argc < 1:
        return qjs.JS_ThrowTypeError(ctx, "%s", b"hasAttribute requires 1 argument")

    name = qjs.jsvalue_to_str(ctx, argv[0])
    return qjs.from_python(ctx, (<DOMNode>node).has_attribute(name))


cdef qjs.JSValue _js_has_child_nodes(qjs.JSContext* ctx, qjs.JSValue this_val,
                                        int argc, qjs.JSValue* argv) noexcept:
    node = _node_from_this(ctx, this_val)
    if node is None:
        return qjs.JS_ThrowTypeError(ctx, "%s", b"hasChildNodes called on non-DOMNode object")
    return qjs.from_python(ctx, (<DOMNode>node).has_child_nodes())


cdef qjs.JSValue _js_clone_node(qjs.JSContext* ctx, qjs.JSValue this_val,
                                   int argc, qjs.JSValue* argv) noexcept:
    node = _node_from_this(ctx, this_val)
    if node is None:
        return qjs.JS_ThrowTypeError(ctx, "%s", b"cloneNode called on non-DOMNode object")

    cdef bint deep = False
    if argc >= 1:
        deep = qjs.JS_ToBool(ctx, argv[0]) > 0

    clone = (<DOMNode>node).clone_node(deep)
    if (<DOMNode>node)._owner_document is not None:
        _adopt_subtree(<DOMNode>clone, <Document>(<DOMNode>node)._owner_document)

    # Клон — отсоединённый узел без _owner_document (см. docstring
    # clone_node), поэтому у него нет прямого пути к Engine через
    # _owner_document._engine, как у обычных узлов дерева. Достаём Engine
    # с ИСХОДНОГО node (у которого _owner_document обычно есть, раз он был
    # доступен из JS) и создаём JS-обёртку клона тем же движком — клон
    # физически принадлежит тому же JS-рантайму, что и оригинал, даже не
    # будучи частью того же document tree на Python-уровне.
    if (<DOMNode>node)._owner_document is None:
        return qjs.JS_ThrowTypeError(ctx, "%s", b"cloneNode: source node has no owner document/engine")
    engine_obj = (<Document>(<DOMNode>node)._owner_document)._engine
    if engine_obj is None:
        return qjs.JS_ThrowTypeError(ctx, "%s", b"cloneNode: source node's document has no engine bound")

    return (<DOMNode>clone)._get_or_create_js_wrapper(<Engine>engine_obj)


cdef qjs.JSValue _js_replace_child(qjs.JSContext* ctx, qjs.JSValue this_val,
                                      int argc, qjs.JSValue* argv) noexcept:
    node = _node_from_this(ctx, this_val)
    if node is None:
        return qjs.JS_ThrowTypeError(ctx, "%s", b"replaceChild called on non-DOMNode object")
    if argc < 2:
        return qjs.JS_ThrowTypeError(ctx, "%s", b"replaceChild requires 2 arguments")

    # DOM-спека: replaceChild(newChild, oldChild) — порядок именно такой,
    # newChild первым, в отличие от интуиции "replace old with new".
    cdef void* new_opaque = qjs.JS_GetOpaque(argv[0], _dom_node_class_id)
    cdef void* old_opaque = qjs.JS_GetOpaque(argv[1], _dom_node_class_id)
    if new_opaque == NULL or old_opaque == NULL:
        return qjs.JS_ThrowTypeError(ctx, "%s", b"replaceChild arguments must be Nodes")

    new_obj = <object><PyObject*>new_opaque
    old_obj = <object><PyObject*>old_opaque
    if not isinstance(new_obj, DOMNode) or not isinstance(old_obj, DOMNode):
        return qjs.JS_ThrowTypeError(ctx, "%s", b"replaceChild arguments must be Nodes")

    try:
        (<DOMNode>node).replace_child(<DOMNode>new_obj, <DOMNode>old_obj)
    except DOMError as exc:
        return qjs.JS_ThrowTypeError(ctx, "%s", str(exc).encode("utf-8"))

    # replaceChild возвращает СТАРЫЙ (замещённый) узел по спеке DOM —
    # argv[1] уже держит валидную JS-обёртку old_child (она не была
    # инвалидирована replace_child, только отсоединена от дерева), поэтому
    # достаточно JS_DupValue, как в removeChild/appendChild, без похода
    # через _get_or_create_js_wrapper.
    return qjs.JS_DupValue(ctx, argv[1])


cdef qjs.JSValue _js_null_value() noexcept:
    cdef qjs.JSValue v
    v.u.int32 = 0
    v.tag = qjs.JS_TAG_NULL
    return v


cdef qjs.JSValue _js_undefined_value() noexcept:
    cdef qjs.JSValue v
    v.u.int32 = 0
    v.tag = qjs.JS_TAG_UNDEFINED
    return v


cdef void _adopt_subtree(DOMNode n, Document doc) noexcept:
    """Выдаёт узлу и всем потомкам новые уникальные node_id документа и ставит им
    ownerDocument (для клонов и узлов из разобранного фрагмента innerHTML)."""
    n.node_id = doc.next_node_id
    doc.next_node_id += 1
    n._owner_document = doc
    cdef DOMNode c
    for c in n.children:
        _adopt_subtree(c, doc)


cdef qjs.JSValue _throw(qjs.JSContext* ctx, str message) noexcept:
    return qjs.JS_ThrowTypeError(ctx, "%s", message.encode("utf-8"))


cdef DOMNode _arg_node(qjs.JSValue v):
    """DOMNode из JS-аргумента или None (null/undefined/не-узел)."""
    cdef void* opaque = qjs.JS_GetOpaque(v, _dom_node_class_id)
    if opaque == NULL:
        return None
    obj = <object><PyObject*>opaque
    if not isinstance(obj, DOMNode):
        return None
    return <DOMNode>obj


cdef qjs.JSValue _wrap(qjs.JSContext* ctx, DOMNode owner, DOMNode target) noexcept:
    return _wrap_sibling_or_null(ctx, owner, target)


cdef qjs.JSValue _js_insert_before(qjs.JSContext* ctx, qjs.JSValue this_val,
                                      int argc, qjs.JSValue* argv) noexcept:
    node = _node_from_this(ctx, this_val)
    if node is None:
        return _throw(ctx, "insertBefore called on non-DOMNode object")
    if argc < 1:
        return _throw(ctx, "insertBefore requires 2 arguments")
    cdef DOMNode new_node = _arg_node(argv[0])
    if new_node is None:
        return _throw(ctx, "insertBefore: argument 1 must be a Node")
    cdef DOMNode ref_node = None
    if argc >= 2:
        ref_node = _arg_node(argv[1])      # null/undefined -> None -> вставка в конец
    try:
        (<DOMNode>node).insert_before(new_node, ref_node)
    except DOMError as exc:
        return _throw(ctx, str(exc))
    return qjs.JS_DupValue(ctx, argv[0])


cdef qjs.JSValue _js_attr_names(qjs.JSContext* ctx, qjs.JSValue this_val,
                                   int argc, qjs.JSValue* argv) noexcept:
    node = _node_from_this(ctx, this_val)
    cdef qjs.JSValue arr = qjs.JS_NewArray(ctx)
    if node is None:
        return arr
    cdef int32_t i = 0
    for name in list((<DOMNode>node).attrs.keys()):
        qjs.JS_SetPropertyUint32(ctx, arr, i, qjs.from_python(ctx, name))
        i += 1
    return arr


cdef qjs.JSValue _js_data(qjs.JSContext* ctx, qjs.JSValue this_val,
                             int argc, qjs.JSValue* argv) noexcept:
    node = _node_from_this(ctx, this_val)
    if node is None or (<DOMNode>node).text_content is None:
        return _js_null_value()
    return qjs.from_python(ctx, (<DOMNode>node).text_content)


cdef qjs.JSValue _js_set_data(qjs.JSContext* ctx, qjs.JSValue this_val,
                                 int argc, qjs.JSValue* argv) noexcept:
    node = _node_from_this(ctx, this_val)
    if node is None or argc < 1:
        return _js_undefined_value()
    (<DOMNode>node).text_content = qjs.jsvalue_to_str(ctx, argv[0])
    if (<DOMNode>node)._owner_document is not None:
        (<Document>(<DOMNode>node)._owner_document).mutation_count += 1
    return _js_undefined_value()


cdef qjs.JSValue _js_node_id(qjs.JSContext* ctx, qjs.JSValue this_val,
                                int argc, qjs.JSValue* argv) noexcept:
    node = _node_from_this(ctx, this_val)
    if node is None:
        return _js_null_value()
    return qjs.from_python(ctx, int((<DOMNode>node).node_id))


def _inner_html_impl(DOMNode node, str html, bint append):
    """innerHTML-сеттер / document.write: разбирает фрагмент тем же parser.html, что и страницу,
    переиздаёт узлам уникальные id документа и вешает их на node (append=False — сперва
    очищает детей). <script>/<style> из фрагмента, как и в браузерах, не выполняются."""
    from parser.html import parse_html
    cdef Document doc = <Document>node._owner_document
    if not append:
        for child in list(node.children):
            node.remove_child(child)
    if not html or doc is None:
        return
    parsed = parse_html(("<!DOCTYPE html><html><body>" + html).encode("utf-8"),
                        doc.base_url or "http://localhost/")
    body = None
    for top in [parsed.root] + list(parsed.root.children):
        if top.tag == "body":
            body = top
            break
        for sub in top.children:
            if sub.tag == "body":
                body = sub
                break
        if body is not None:
            break
    if body is None:
        return
    cdef Document tmp = Document()
    cdef int32_t nid = _find_max_node_id(parsed.root) + 1
    cdef DOMNode converted = _convert_parsed_node(body, tmp, &nid)
    for child in list(converted.children):
        (<DOMNode>child).parent = None
        (<DOMNode>child).previous_sibling = None
        (<DOMNode>child).next_sibling = None
        _adopt_subtree(<DOMNode>child, doc)
        node.append_child(<DOMNode>child)


cdef qjs.JSValue _js_set_inner(qjs.JSContext* ctx, qjs.JSValue this_val,
                                  int argc, qjs.JSValue* argv) noexcept:
    node = _node_from_this(ctx, this_val)
    if node is None or argc < 1:
        return _throw(ctx, "__setInner: bad arguments")
    cdef bint append = argc >= 2 and qjs.JS_ToBool(ctx, argv[1]) > 0
    try:
        _inner_html_impl(<DOMNode>node, qjs.jsvalue_to_str(ctx, argv[0]), append)
    except Exception as exc:
        return _throw(ctx, "innerHTML: " + str(exc))
    return _js_undefined_value()


cdef void _collect_matches(DOMNode root, list selectors, list out, bint first_only, object cascade_mod):
    cdef DOMNode child
    for child in root.children:
        if child.node_type != NodeType.ELEMENT_NODE:
            continue
        for sel in selectors:
            if cascade_mod.matches(child, sel):
                out.append(child)
                break
        if first_only and out:
            return
        _collect_matches(child, selectors, out, first_only, cascade_mod)
        if first_only and out:
            return


cdef qjs.JSValue _select_impl(qjs.JSContext* ctx, qjs.JSValue this_val, int argc,
                                 qjs.JSValue* argv, bint first_only) noexcept:
    node = _node_from_this(ctx, this_val)
    if node is None or argc < 1:
        return _throw(ctx, "querySelector: bad arguments")
    cdef list out = []
    try:
        from layout import cascade as cascade_mod
        selectors = cascade_mod.parse_selector_list(qjs.jsvalue_to_str(ctx, argv[0]))
        _collect_matches(<DOMNode>node, selectors, out, first_only, cascade_mod)
    except Exception as exc:
        return _throw(ctx, "SyntaxError: invalid selector (" + str(exc) + ")")
    if first_only:
        return _wrap(ctx, <DOMNode>node, out[0]) if out else _js_null_value()
    cdef qjs.JSValue arr = qjs.JS_NewArray(ctx)
    cdef int32_t i = 0
    for item in out:
        qjs.JS_SetPropertyUint32(ctx, arr, i, _wrap(ctx, <DOMNode>node, <DOMNode>item))
        i += 1
    return arr


cdef qjs.JSValue _js_qs(qjs.JSContext* ctx, qjs.JSValue this_val,
                           int argc, qjs.JSValue* argv) noexcept:
    return _select_impl(ctx, this_val, argc, argv, True)


cdef qjs.JSValue _js_qsa(qjs.JSContext* ctx, qjs.JSValue this_val,
                            int argc, qjs.JSValue* argv) noexcept:
    return _select_impl(ctx, this_val, argc, argv, False)


cdef qjs.JSValue _js_matches(qjs.JSContext* ctx, qjs.JSValue this_val,
                                int argc, qjs.JSValue* argv) noexcept:
    node = _node_from_this(ctx, this_val)
    if node is None or argc < 1:
        return _throw(ctx, "matches: bad arguments")
    try:
        from layout import cascade as cascade_mod
        selectors = cascade_mod.parse_selector_list(qjs.jsvalue_to_str(ctx, argv[0]))
        for sel in selectors:
            if cascade_mod.matches(<DOMNode>node, sel):
                return qjs.from_python(ctx, True)
    except Exception as exc:
        return _throw(ctx, "SyntaxError: invalid selector (" + str(exc) + ")")
    return qjs.from_python(ctx, False)


cdef qjs.JSValue _js_get_node_type(qjs.JSContext* ctx, qjs.JSValue this_val) noexcept:
    node = _node_from_getter_this(this_val)
    if node is None:
        return _js_null_value()
    return qjs.from_python(ctx, int(node.node_type))


cdef qjs.JSValue _js_get_tag_name(qjs.JSContext* ctx, qjs.JSValue this_val) noexcept:
    node = _node_from_getter_this(this_val)
    if node is None or node.node_type != NodeType.ELEMENT_NODE:
        return _js_undefined_value()
    return qjs.from_python(ctx, (node.tag or "").upper())


cdef void _install_dom_node_methods(qjs.JSContext* ctx, qjs.JSValue obj) noexcept:
    """Регистрирует нативные методы (appendChild, getAttribute, etc.)
    прямо на JS-объекте узла obj. Не через прототип (что было бы
    эффективнее по памяти — один прототип на класс, не набор функций на
    каждый инстанс) — упрощение для первой рабочей версии; переход на
    shared prototype через JS_SetClassProto/JS_GetClassProto оставлен как
    последующая оптимизация, когда будет ясно, что общая эта функция
    реально становится узким местом при большом числе DOM-узлов."""
    cdef qjs.JSValue fn

    fn = qjs.JS_NewCFunction2(ctx, _js_append_child, "appendChild", 1, qjs.JS_CFUNC_generic, 0)
    qjs.JS_SetPropertyStr(ctx, obj, "appendChild", fn)

    fn = qjs.JS_NewCFunction2(ctx, _js_remove_child, "removeChild", 1, qjs.JS_CFUNC_generic, 0)
    qjs.JS_SetPropertyStr(ctx, obj, "removeChild", fn)

    fn = qjs.JS_NewCFunction2(ctx, _js_get_attribute, "getAttribute", 1, qjs.JS_CFUNC_generic, 0)
    qjs.JS_SetPropertyStr(ctx, obj, "getAttribute", fn)

    fn = qjs.JS_NewCFunction2(ctx, _js_set_attribute, "setAttribute", 2, qjs.JS_CFUNC_generic, 0)
    qjs.JS_SetPropertyStr(ctx, obj, "setAttribute", fn)

    fn = qjs.JS_NewCFunction2(ctx, _js_remove_attribute, "removeAttribute", 1, qjs.JS_CFUNC_generic, 0)
    qjs.JS_SetPropertyStr(ctx, obj, "removeAttribute", fn)

    fn = qjs.JS_NewCFunction2(ctx, _js_has_attribute, "hasAttribute", 1, qjs.JS_CFUNC_generic, 0)
    qjs.JS_SetPropertyStr(ctx, obj, "hasAttribute", fn)

    fn = qjs.JS_NewCFunction2(ctx, _js_has_child_nodes, "hasChildNodes", 0, qjs.JS_CFUNC_generic, 0)
    qjs.JS_SetPropertyStr(ctx, obj, "hasChildNodes", fn)

    fn = qjs.JS_NewCFunction2(ctx, _js_clone_node, "cloneNode", 1, qjs.JS_CFUNC_generic, 0)
    qjs.JS_SetPropertyStr(ctx, obj, "cloneNode", fn)

    fn = qjs.JS_NewCFunction2(ctx, _js_replace_child, "replaceChild", 2, qjs.JS_CFUNC_generic, 0)
    qjs.JS_SetPropertyStr(ctx, obj, "replaceChild", fn)

    fn = qjs.JS_NewCFunction2(ctx, _js_insert_before, "insertBefore", 2, qjs.JS_CFUNC_generic, 0)
    qjs.JS_SetPropertyStr(ctx, obj, "insertBefore", fn)

    # Внутренние примитивы для JS-слоя DOM (js/dom_shim.py); имена с __ — не часть публичного API.
    fn = qjs.JS_NewCFunction2(ctx, _js_attr_names, "__attrNames", 0, qjs.JS_CFUNC_generic, 0)
    qjs.JS_SetPropertyStr(ctx, obj, "__attrNames", fn)
    fn = qjs.JS_NewCFunction2(ctx, _js_data, "__data", 0, qjs.JS_CFUNC_generic, 0)
    qjs.JS_SetPropertyStr(ctx, obj, "__data", fn)
    fn = qjs.JS_NewCFunction2(ctx, _js_set_data, "__setData", 1, qjs.JS_CFUNC_generic, 0)
    qjs.JS_SetPropertyStr(ctx, obj, "__setData", fn)
    fn = qjs.JS_NewCFunction2(ctx, _js_node_id, "__id", 0, qjs.JS_CFUNC_generic, 0)
    qjs.JS_SetPropertyStr(ctx, obj, "__id", fn)
    fn = qjs.JS_NewCFunction2(ctx, _js_set_inner, "__setInner", 2, qjs.JS_CFUNC_generic, 0)
    qjs.JS_SetPropertyStr(ctx, obj, "__setInner", fn)
    fn = qjs.JS_NewCFunction2(ctx, _js_qs, "__qs", 1, qjs.JS_CFUNC_generic, 0)
    qjs.JS_SetPropertyStr(ctx, obj, "__qs", fn)
    fn = qjs.JS_NewCFunction2(ctx, _js_qsa, "__qsa", 1, qjs.JS_CFUNC_generic, 0)
    qjs.JS_SetPropertyStr(ctx, obj, "__qsa", fn)
    fn = qjs.JS_NewCFunction2(ctx, _js_matches, "__matches", 1, qjs.JS_CFUNC_generic, 0)
    qjs.JS_SetPropertyStr(ctx, obj, "__matches", fn)


cdef void _install_dom_node_properties(qjs.JSContext* ctx, qjs.JSValue obj) noexcept:
    """tagName/nodeType/textContent остаются СТАТИЧНЫМИ значениями на
    JS-обёртке в момент её создания (см. исходное ограничение ниже) —
    структура дерева (parentNode/childNodes/firstChild/lastChild/
    nextSibling/previousSibling/nodeName/ownerDocument) реализована как
    ЖИВЫЕ геттеры через JS_DefinePropertyGetSet: они читают актуальное
    состояние Python DOMNode при КАЖДОМ обращении из JS, а не один раз в
    момент создания обёртки — без этого обход дерева из JS (node.parentNode,
    node.childNodes[0] и т.д.) видел бы мутации, сделанные ДО создания
    обёртки, но не ПОСЛЕ, что для навигации по дереву неприемлемо (в
    отличие от tagName/textContent, которые меняются гораздо реже и для
    которых JS-код обычно перечитывает их через отдельный вызов после
    известной мутации)."""
    # Всё — ЖИВЫЕ геттеры на ПРОТОТИПЕ класса (один набор на контекст, а не на каждый узел):
    # tagName/nodeType/textContent раньше были статичными значениями на каждой обёртке.
    _install_live_getter(ctx, obj, "nodeType", _js_get_node_type)
    _install_live_getter(ctx, obj, "tagName", _js_get_tag_name)
    _install_live_getter(ctx, obj, "parentNode", _js_get_parent_node)
    _install_live_getter(ctx, obj, "firstChild", _js_get_first_child)
    _install_live_getter(ctx, obj, "lastChild", _js_get_last_child)
    _install_live_getter(ctx, obj, "nextSibling", _js_get_next_sibling)
    _install_live_getter(ctx, obj, "previousSibling", _js_get_previous_sibling)
    _install_live_getter(ctx, obj, "childNodes", _js_get_child_nodes)
    _install_live_getter(ctx, obj, "nodeName", _js_get_node_name)
    _install_live_getter(ctx, obj, "ownerDocument", _js_get_owner_document)


cdef void _install_live_getter(qjs.JSContext* ctx, qjs.JSValue obj, str prop_name,
                                  qjs.JSGetterFunction* getter) noexcept:
    """Регистрирует один readonly живой геттер prop_name на obj через
    JS_DefinePropertyGetSet. Сеттер передаётся как JS_UNDEFINED — попытка
    присвоить node.parentNode = x из JS будет тихо игнорирована движком
    (стандартное поведение JS для свойства без setter в non-strict mode),
    что и требуется: структура дерева мутируется только через
    appendChild/removeChild/insertBefore/replaceChild, не прямым
    присваиванием в JS. flags=0 (не JS_PROP_C_W_E) — свойство не
    configurable/enumerable/writable по умолчанию, соответствует
    read-only accessor property из спеки DOM (parentNode и подобные —
    readonly-атрибуты интерфейса Node)."""
    name_bytes = prop_name.encode("utf-8")
    cdef qjs.JSAtom atom = qjs.JS_NewAtom(ctx, name_bytes)
    cdef qjs.JSValue getter_fn = qjs.JS_NewCFunction2(
        ctx, <qjs.JSCFunction*>getter, name_bytes, 0, qjs.JS_CFUNC_getter, 0
    )
    qjs.JS_DefinePropertyGetSet(ctx, obj, atom, getter_fn, _js_undefined_value(), 0)
    qjs.JS_FreeAtom(ctx, atom)


cdef DOMNode _node_from_getter_this(qjs.JSValue this_val):
    """Как _node_from_this, но без ctx (геттеры принимают только
    (ctx, this_val), ctx нужен лишь для JS_GetOpaque, который его не
    требует — сигнатура оставлена похожей на _node_from_this для
    единообразия, но параметр ctx там был не нужен для самого поиска
    opaque, только для потенциального будущего JS_ThrowTypeError)."""
    cdef void* opaque = qjs.JS_GetOpaque(this_val, _dom_node_class_id)
    if opaque == NULL:
        return None
    obj = <object><PyObject*>opaque
    if not isinstance(obj, DOMNode):
        return None
    return <DOMNode>obj


cdef qjs.JSValue _wrap_sibling_or_null(qjs.JSContext* ctx, DOMNode node, DOMNode target) noexcept:
    """Общий хвост для геттеров, возвращающих соседний DOMNode или null
    (parentNode/firstChild/lastChild/nextSibling/previousSibling). target
    может быть None (нет родителя/детей/соседа) — тогда JS null, как того
    требует спека DOM (не undefined: undefined означало бы "свойства не
    существует", а null — "существует, но пусто", что и есть правда для
    корня дерева без parentNode)."""
    if target is None:
        return _js_null_value()

    if node._owner_document is None:
        # Узел не привязан к документу (например, только что созданный
        # detached-узел или клон) — обёртку строить некем (нет Engine).
        # По спеке это не должно происходить для узла, у которого уже ЕСТЬ
        # обёртка (раз геттер вообще вызывается, значит this_val уже
        # существует, а значит и node тоже откуда-то получил Engine при
        # своём создании) — но на всякий случай не падаем, а отдаём null,
        # т.к. бросить исключение из геттера свойства для JS-кода будет
        # куда более неожиданным поведением, чем null.
        return _js_null_value()

    engine_obj = (<Document>node._owner_document)._engine
    if engine_obj is None:
        return _js_null_value()

    return target._get_or_create_js_wrapper(<Engine>engine_obj)


cdef qjs.JSValue _js_get_parent_node(qjs.JSContext* ctx, qjs.JSValue this_val) noexcept:
    node = _node_from_getter_this(this_val)
    if node is None:
        return _js_null_value()
    return _wrap_sibling_or_null(ctx, node, node.parent)


cdef qjs.JSValue _js_get_first_child(qjs.JSContext* ctx, qjs.JSValue this_val) noexcept:
    node = _node_from_getter_this(this_val)
    if node is None:
        return _js_null_value()
    first = node.children[0] if node.children else None
    return _wrap_sibling_or_null(ctx, node, first)


cdef qjs.JSValue _js_get_last_child(qjs.JSContext* ctx, qjs.JSValue this_val) noexcept:
    node = _node_from_getter_this(this_val)
    if node is None:
        return _js_null_value()
    # Явное len(...)-1 индексирование, НЕ node.children[-1]: тот же класс
    # бага, что уже был найден и исправлен в другом месте кодовой базы при
    # boundscheck=False/wraparound=False — здесь children это обычный
    # Python list (не C-массив с этими Cython-директивами), так что [-1]
    # само по себе безопасно, но код намеренно единообразен с остальной
    # кодовой базой, где явная длина — принятый стиль после того случая.
    last = node.children[len(node.children) - 1] if node.children else None
    return _wrap_sibling_or_null(ctx, node, last)


cdef qjs.JSValue _js_get_next_sibling(qjs.JSContext* ctx, qjs.JSValue this_val) noexcept:
    node = _node_from_getter_this(this_val)
    if node is None:
        return _js_null_value()
    return _wrap_sibling_or_null(ctx, node, node.next_sibling)


cdef qjs.JSValue _js_get_previous_sibling(qjs.JSContext* ctx, qjs.JSValue this_val) noexcept:
    node = _node_from_getter_this(this_val)
    if node is None:
        return _js_null_value()
    return _wrap_sibling_or_null(ctx, node, node.previous_sibling)


cdef qjs.JSValue _js_get_child_nodes(qjs.JSContext* ctx, qjs.JSValue this_val) noexcept:
    """childNodes — по спеке DOM это live NodeList, не статичный массив:
    в идеале обращение к node.childNodes[i] после мутации дерева должно
    видеть новых детей без повторного вызова .childNodes. Настоящий live
    NodeList потребовал бы отдельного JS-класса с индексным геттером
    поверх node.children в реальном времени — заметно больше работы
    (собственный JSClassID, [[Get]] trap на числовые индексы, .length
    геттер). Для первой версии отдаём ОБЫЧНЫЙ JS Array — снимок текущих
    детей на момент чтения .childNodes (сам факт того, что childNodes —
    геттер, а не статичное свойство, уже даёт живость на уровне "каждое
    новое обращение node.childNodes видит текущее состояние"; не живёт
    только УЖЕ полученный массив, если дерево смутировало после того, как
    JS-код положил результат в переменную — та же семантика, что и у
    большинства НЕ-Node коллекций в упрощённых DOM-реализациях)."""
    node = _node_from_getter_this(this_val)
    if node is None:
        return _js_null_value()

    if node._owner_document is None:
        return qjs.JS_NewArray(ctx)
    engine_obj = (<Document>node._owner_document)._engine
    if engine_obj is None:
        return qjs.JS_NewArray(ctx)

    cdef qjs.JSValue arr = qjs.JS_NewArray(ctx)
    cdef int32_t i = 0
    cdef DOMNode child
    for child in node.children:
        qjs.JS_SetPropertyUint32(ctx, arr, i, (<DOMNode>child)._get_or_create_js_wrapper(<Engine>engine_obj))
        i += 1
    return arr


cdef qjs.JSValue _js_get_node_name(qjs.JSContext* ctx, qjs.JSValue this_val) noexcept:
    """nodeName по спеке DOM: для ELEMENT_NODE — тег в верхнем регистре
    (историческая особенность DOM API, даже для XHTML/lowercase-исходников
    браузеры отдают "DIV", не "div"); для TEXT_NODE — литерально "#text";
    для COMMENT_NODE — "#comment"; для DOCUMENT_NODE — "#document". tagName
    (в отличие от nodeName) существует только у элементов и НЕ применяет
    это специальное форматирование для не-элементов — отдельное свойство
    специально для этого, отсюда и nodeName как отдельный геттер, а не
    просто alias на tagName."""
    node = _node_from_getter_this(this_val)
    if node is None:
        return _js_null_value()

    if node.node_type == NodeType.TEXT_NODE:
        return qjs.from_python(ctx, "#text")
    elif node.node_type == NodeType.COMMENT_NODE:
        return qjs.from_python(ctx, "#comment")
    elif node.node_type == NodeType.DOCUMENT_NODE:
        return qjs.from_python(ctx, "#document")
    elif node.node_type == NodeType.DOCUMENT_FRAGMENT_NODE:
        return qjs.from_python(ctx, "#document-fragment")
    else:
        tag = node.tag if node.tag is not None else ""
        return qjs.from_python(ctx, tag.upper())


cdef qjs.JSValue _js_get_owner_document(qjs.JSContext* ctx, qjs.JSValue this_val) noexcept:
    node = _node_from_getter_this(this_val)
    if node is None:
        return _js_null_value()
    if node._owner_document is None:
        return _js_null_value()

    doc = <Document>node._owner_document
    engine_obj = doc._engine
    if engine_obj is None:
        return _js_null_value()

    # Document имеет собственную JS-обёртку, установленную в bind_to_engine
    # (window.document) — но у Document нет своего кэша _js_wrapper, как у
    # DOMNode (_get_or_create_js_wrapper — метод именно DOMNode, у Document
    # его нет по .pxd контракту). Для ownerDocument переиспользуем ту же
    # obj-обёртку, что уже установлена как window.document в JS-глобале —
    # достаём её через Engine, а не создаём новую.
    #
    # ВАЖНО: JS_GetGlobalObject возвращает НОВУЮ ссылку (refcount+1), её
    # нужно освободить через JS_FreeValue после использования — иначе
    # каждое чтение node.ownerDocument утекает одну ссылку на глобальный
    # объект (тот же паттерн освобождения уже используется в bind_to_engine
    # ниже по файлу).
    cdef qjs.JSValue global_obj = qjs.JS_GetGlobalObject(ctx)
    cdef qjs.JSValue doc_val = qjs.JS_GetPropertyStr(ctx, global_obj, "document")
    qjs.JS_FreeValue(ctx, global_obj)
    return doc_val


# ---------------------------------------------------------------------- #
# document — биндинг Document в window
# ---------------------------------------------------------------------- #

cdef qjs.JSValue _js_get_element_by_id(qjs.JSContext* ctx, qjs.JSValue this_val,
                                          int argc, qjs.JSValue* argv) noexcept:
    cdef void* opaque = qjs.JS_GetOpaque(this_val, _document_class_id)
    if opaque == NULL:
        return qjs.JS_ThrowTypeError(ctx, "%s", b"getElementById called on non-Document object")
    doc = <object><PyObject*>opaque

    if argc < 1:
        return qjs.JS_ThrowTypeError(ctx, "%s", b"getElementById requires 1 argument")

    element_id = qjs.jsvalue_to_str(ctx, argv[0])
    node = (<Document>doc).get_element_by_id(element_id)
    if node is None:
        return _js_null_value()

    engine_obj = (<Document>doc)._engine
    return (<DOMNode>node)._get_or_create_js_wrapper(<Engine>engine_obj)


cdef qjs.JSValue _js_create_element(qjs.JSContext* ctx, qjs.JSValue this_val,
                                       int argc, qjs.JSValue* argv) noexcept:
    cdef void* opaque = qjs.JS_GetOpaque(this_val, _document_class_id)
    if opaque == NULL:
        return qjs.JS_ThrowTypeError(ctx, "%s", b"createElement called on non-Document object")
    doc = <object><PyObject*>opaque

    if argc < 1:
        return qjs.JS_ThrowTypeError(ctx, "%s", b"createElement requires 1 argument")

    tag = qjs.jsvalue_to_str(ctx, argv[0])
    node = (<Document>doc).create_element(tag)

    engine_obj = (<Document>doc)._engine
    return (<DOMNode>node)._get_or_create_js_wrapper(<Engine>engine_obj)


cdef Document _doc_from_this(qjs.JSValue this_val):
    cdef void* opaque = qjs.JS_GetOpaque(this_val, _document_class_id)
    if opaque == NULL:
        return None
    obj = <object><PyObject*>opaque
    if not isinstance(obj, Document):
        return None
    return <Document>obj


cdef qjs.JSValue _wrap_for_doc(qjs.JSContext* ctx, Document doc, DOMNode node) noexcept:
    if node is None or doc._engine is None:
        return _js_null_value()
    return node._get_or_create_js_wrapper(<Engine>doc._engine)


cdef qjs.JSValue _js_create_text_node(qjs.JSContext* ctx, qjs.JSValue this_val,
                                         int argc, qjs.JSValue* argv) noexcept:
    cdef Document doc = _doc_from_this(this_val)
    if doc is None:
        return _throw(ctx, "createTextNode called on non-Document object")
    data = qjs.jsvalue_to_str(ctx, argv[0]) if argc >= 1 else ""
    return _wrap_for_doc(ctx, doc, doc.create_text_node(data))


cdef qjs.JSValue _js_create_comment(qjs.JSContext* ctx, qjs.JSValue this_val,
                                       int argc, qjs.JSValue* argv) noexcept:
    cdef Document doc = _doc_from_this(this_val)
    if doc is None:
        return _throw(ctx, "createComment called on non-Document object")
    data = qjs.jsvalue_to_str(ctx, argv[0]) if argc >= 1 else ""
    return _wrap_for_doc(ctx, doc, doc.create_comment(data))


cdef qjs.JSValue _js_create_fragment(qjs.JSContext* ctx, qjs.JSValue this_val,
                                        int argc, qjs.JSValue* argv) noexcept:
    cdef Document doc = _doc_from_this(this_val)
    if doc is None:
        return _throw(ctx, "createDocumentFragment called on non-Document object")
    return _wrap_for_doc(ctx, doc, doc.create_fragment())


cdef qjs.JSValue _js_doc_root(qjs.JSContext* ctx, qjs.JSValue this_val,
                                 int argc, qjs.JSValue* argv) noexcept:
    cdef Document doc = _doc_from_this(this_val)
    if doc is None:
        return _js_null_value()
    return _wrap_for_doc(ctx, doc, doc.root)


cdef qjs.JSClassID _document_class_id = 0
cdef bint _document_class_id_allocated = False


cdef void _document_finalizer(qjs.JSRuntime* rt, qjs.JSValue val) noexcept:
    cdef void* opaque = qjs.JS_GetOpaque(val, _document_class_id)
    if opaque != NULL:
        Py_DECREF(<object><PyObject*>opaque)


cdef void _ensure_document_class_registered(qjs.JSRuntime* rt) noexcept:
    global _document_class_id, _document_class_id_allocated

    # uintptr_t, НЕ long — см. подробный комментарий в
    # _ensure_dom_node_class_registered выше, тот же класс бага.
    # Регистрацию проверяем у САМОГО рантайма (JS_IsRegisteredClass), а не по адресу
    # JSRuntime* в Python-множестве: после освобождения рантайма (смена страницы) malloc
    # отдаёт тот же адрес следующему, множество говорило «уже зарегистрирован», класс в
    # новом рантайме оставался НЕзарегистрированным (нет finalizer, class_id за пределами
    # class_array) -> use-after-free обёрток -> access violation на тяжёлых страницах.

    if _class_ids_allocated and qjs.JS_IsRegisteredClass(rt, _document_class_id):
        return
    _reserve_class_ids(rt)
    if qjs.JS_IsRegisteredClass(rt, _document_class_id):
        return

    cdef qjs.JSClassDef class_def
    class_def.class_name = "Document"
    class_def.finalizer = _document_finalizer
    class_def.gc_mark = NULL
    class_def.call = NULL
    class_def.exotic = NULL

    qjs.JS_NewClass(rt, _document_class_id, &class_def)


def document_mutation_count(DOMNode node) -> int:
    """Счётчик мутаций документа, которому принадлежит node (0, если узел ни к чему не привязан).
    Растёт при любом изменении дерева/атрибутов/текста — по нему TabWidget решает, нужен ли relayout."""
    if node is None or node._owner_document is None:
        return 0
    return (<Document>node._owner_document).mutation_count


def bind_to_engine(Document doc not None, engine not None) -> None:
    """Публичная точка входа модуля: связывает Document с window.document
    внутри переданного js.engine.Engine. После вызова JS-код, выполняемый
    через engine.eval(...), видит настоящий document.getElementById/
    createElement и т.д., работающий с ЭТИМ ЖЕ деревом узлов, которое видно
    из Python-стороны (напр. для последующего layout/paint прохода)."""
    cdef Engine eng = <Engine>engine
    _ensure_document_class_registered(eng._rt)

    doc._engine = engine

    cdef qjs.JSValue doc_obj = qjs.JS_NewObjectClass(eng._ctx, _document_class_id)
    Py_INCREF(doc)
    qjs.JS_SetOpaque(doc_obj, <void*><PyObject*>doc)

    # Общий прототип DOM-узлов: методы и геттеры ставятся ОДИН раз на контекст (раньше — на
    # каждую обёртку: 9 функций + 8 геттеров на узел). Прототип же даёт JS-слою
    # (js/dom_shim.py) точку расширения для DOM Level 0/1 и instanceof Node/Element.
    _ensure_dom_node_class_registered(eng._rt)
    cdef qjs.JSValue node_proto = qjs.JS_NewObject(eng._ctx)
    _install_dom_node_methods(eng._ctx, node_proto)
    _install_dom_node_properties(eng._ctx, node_proto)
    qjs.JS_SetClassProto(eng._ctx, _dom_node_class_id, node_proto)   # забирает ссылку

    cdef qjs.JSValue fn
    fn = qjs.JS_NewCFunction2(eng._ctx, _js_get_element_by_id, "getElementById", 1, qjs.JS_CFUNC_generic, 0)
    qjs.JS_SetPropertyStr(eng._ctx, doc_obj, "getElementById", fn)

    fn = qjs.JS_NewCFunction2(eng._ctx, _js_create_text_node, "createTextNode", 1, qjs.JS_CFUNC_generic, 0)
    qjs.JS_SetPropertyStr(eng._ctx, doc_obj, "createTextNode", fn)
    fn = qjs.JS_NewCFunction2(eng._ctx, _js_create_comment, "createComment", 1, qjs.JS_CFUNC_generic, 0)
    qjs.JS_SetPropertyStr(eng._ctx, doc_obj, "createComment", fn)
    fn = qjs.JS_NewCFunction2(eng._ctx, _js_create_fragment, "createDocumentFragment", 0, qjs.JS_CFUNC_generic, 0)
    qjs.JS_SetPropertyStr(eng._ctx, doc_obj, "createDocumentFragment", fn)
    fn = qjs.JS_NewCFunction2(eng._ctx, _js_doc_root, "__root", 0, qjs.JS_CFUNC_generic, 0)
    qjs.JS_SetPropertyStr(eng._ctx, doc_obj, "__root", fn)

    fn = qjs.JS_NewCFunction2(eng._ctx, _js_create_element, "createElement", 1, qjs.JS_CFUNC_generic, 0)
    qjs.JS_SetPropertyStr(eng._ctx, doc_obj, "createElement", fn)

    cdef qjs.JSValue global_obj = qjs.JS_GetGlobalObject(eng._ctx)
    qjs.JS_SetPropertyStr(eng._ctx, global_obj, "document", doc_obj)
    qjs.JS_FreeValue(eng._ctx, global_obj)
