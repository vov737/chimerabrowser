# js/engine.pxd — Cython-декларации над публичным C API QuickJS-NG (quickjs.h).
#
# Контракт модуля (см. ARCHITECTURE.md): это низкоуровневый .pxd, используемый
# ТОЛЬКО из js/engine.pyx (и позже js/dom.pyx для DOM-биндингов) — прямых
# потребителей снаружи js/ быть не должно, наружу торчит только Python-API
# из engine.pyx.
#
# ВАЖНО про layout JSValue: quickjs.h определяет структуру JSValue тремя
# разными способами в зависимости от билд-флагов:
#   1. JS_CHECK_JSVALUE (debug-режим для отладки refcounting) — не используется в продакшене
#   2. JS_NAN_BOXING=1 (64-битное упакованное значение) — включается АВТОМАТИЧЕСКИ
#      только когда INTPTR_MAX < INT64_MAX, то есть на 32-битных платформах
#   3. Обычный режим (union + int64 tag) — используется на 64-бит платформах
#      (наш случай — x86_64), это и есть layout, объявленный ниже
#
# Мы намеренно НЕ линкуем/используем static inline функции из quickjs.h
# напрямую (JS_NewBool, JS_NewInt32, JS_NewFloat64, JS_NewString, простые
# JS_Is* проверки) — они не экспортируются как символы в скомпилированную
# библиотеку (компилятор их инлайнит в код, который их вызывает, а не кладёт
# в .a/.so). Вместо C-shim файла эти простые обёртки реализованы напрямую в
# Cython как `cdef inline` в engine.pyx поверх полей структуры JSValue —
# ABI этой структуры стабилен на 64-бит платформах (часть публичного
# контракта самого QuickJS-NG), так что это не хрупкое решение.

# Vibecoded with Claude Sonnet 5 on High effort, now with Sonnet 5.5 (you)

from libc.stdint cimport int32_t, int64_t, uint32_t
from libc.stddef cimport size_t


cdef extern from "quickjs.h":
    # ------------------------------------------------------------------ #
    # Базовые типы
    # ------------------------------------------------------------------ #

    ctypedef struct JSRuntime:
        pass

    ctypedef struct JSContext:
        pass

    # union внутри JSValue — доступ к полям напрямую из Cython для
    # реализации тонких инлайн-обёрток (JS_NewBool/JS_NewInt32/... из
    # quickjs.h), которые сами не экспортируются как символы (static inline).
    ctypedef union JSValueUnion:
        int32_t int32
        double float64
        void* ptr
        int32_t short_big_int

    ctypedef struct JSValue:
        JSValueUnion u
        int64_t tag

    # JSValueConst == JSValue в обычном (не JS_CHECK_JSVALUE) режиме сборки —
    # см. комментарий в quickjs.h. Отдельного ctypedef не нужно, Cython
    # трактует их как один и тот же тип на уровне ABI.

    # ------------------------------------------------------------------ #
    # Теги типов (enum JS_TAG_*) — используются для ручной реализации
    # JS_Is*-проверок поверх .tag поля, раз сами проверки static inline.
    # ------------------------------------------------------------------ #

    cdef int JS_TAG_BIG_INT
    cdef int JS_TAG_SYMBOL
    cdef int JS_TAG_STRING
    cdef int JS_TAG_STRING_ROPE
    cdef int JS_TAG_MODULE
    cdef int JS_TAG_FUNCTION_BYTECODE
    cdef int JS_TAG_OBJECT
    cdef int JS_TAG_INT
    cdef int JS_TAG_BOOL
    cdef int JS_TAG_NULL
    cdef int JS_TAG_UNDEFINED
    cdef int JS_TAG_UNINITIALIZED
    cdef int JS_TAG_CATCH_OFFSET
    cdef int JS_TAG_EXCEPTION
    cdef int JS_TAG_SHORT_BIG_INT
    cdef int JS_TAG_FLOAT64

    # ------------------------------------------------------------------ #
    # Флаги JS_Eval — тип кода (global/module) и режим (strict/async/...)
    # ------------------------------------------------------------------ #

    cdef int JS_EVAL_TYPE_GLOBAL
    cdef int JS_EVAL_TYPE_MODULE
    cdef int JS_EVAL_FLAG_STRICT
    cdef int JS_EVAL_FLAG_COMPILE_ONLY
    cdef int JS_EVAL_FLAG_ASYNC

    # ------------------------------------------------------------------ #
    # Жизненный цикл рантайма и контекста
    # ------------------------------------------------------------------ #

    JSRuntime* JS_NewRuntime()
    void JS_FreeRuntime(JSRuntime* rt)
    void JS_SetMemoryLimit(JSRuntime* rt, size_t limit)
    void JS_RunGC(JSRuntime* rt)
    void JS_SetMaxStackSize(JSRuntime* rt, size_t stack_size)
    void JS_UpdateStackTop(JSRuntime* rt)

    JSContext* JS_NewContext(JSRuntime* rt)
    void JS_FreeContext(JSContext* ctx)

    # ------------------------------------------------------------------ #
    # JS Job support — microtask queue (Promise reactions, async/await
    # continuations) и будущий setTimeout/setInterval поверх неё (см.
    # историю сессии: QTimer-мост в gui/main_window.py был сознательно
    # отложен именно из-за отсутствия этого API — теперь добавляется).
    #
    # QuickJS-NG САМ ставит Promise-реакции в эту очередь при резолве/
    # реджекте промиса (внутренний job_list в JSRuntime) — движок не ждёт
    # явного вызова от нас, чтобы ЗАПЛАНИРОВАТЬ job, но требует явного
    # вызова JS_ExecutePendingJob, чтобы job РЕАЛЬНО выполнился (в
    # отличие от браузерных микротасков, которые движок обычно прокручивает
    # сам между тактами event loop — QuickJS-NG как embeddable-библиотека
    # оставляет это хосту, т.к. хост сам решает, КОГДА уместно вернуть
    # управление в JS: сразу же, или подождать, пока I/O-события буду
    # готовы, и т.п.).
    # ------------------------------------------------------------------ #

    bint JS_IsJobPending(JSRuntime* rt)

    # ВАЖНО (см. полный контракт в js/engine.pyx:pump_jobs, где эта
    # семантика используется): pctx — output-параметр (JSContext**), НЕ
    # означает "передай контекст, из которого исполнять" — сама функция
    # сама решает, из какого JSContext исполнить следующий job (в
    # мультиконтекстном JSRuntime у разных job'ов может быть разный
    # ctx — job поставлен в очередь ТЕМ контекстом, где был создан Promise/
    # async вызов). Возврат: 0 = очередь пуста (*pctx установлен в NULL),
    # 1 = job выполнен успешно (*pctx = ctx, в котором он выполнялся),
    # -1 = job выбросил исключение (*pctx = ctx, исключение нужно забрать
    # через JS_GetException(*pctx) — иначе оно останется висеть в этом
    # ctx и будет молча "проглочено" при следующем JS_GetException вызове
    # где-то ещё, что запутает диагностику).
    int JS_ExecutePendingJob(JSRuntime* rt, JSContext** pctx)

    JSContext* JS_GetPendingJobContext(JSRuntime* rt)

    # ------------------------------------------------------------------ #
    # Выполнение кода
    # ------------------------------------------------------------------ #

    JSValue JS_Eval(JSContext* ctx, const char* input, size_t input_len,
                     const char* filename, int eval_flags)

    JSValue JS_Call(JSContext* ctx, JSValue func_obj, JSValue this_obj,
                      int argc, JSValue* argv)

    # ------------------------------------------------------------------ #
    # Управление памятью значений
    # ------------------------------------------------------------------ #

    void JS_FreeValue(JSContext* ctx, JSValue v)
    JSValue JS_DupValue(JSContext* ctx, JSValue v)

    # ------------------------------------------------------------------ #
    # Исключения
    # ------------------------------------------------------------------ #

    JSValue JS_GetException(JSContext* ctx)
    bint JS_IsError(JSContext* ctx, JSValue val)

    # ------------------------------------------------------------------ #
    # Конверсии: JS -> C
    # ------------------------------------------------------------------ #

    int JS_ToInt32(JSContext* ctx, int32_t* pres, JSValue val)
    int JS_ToFloat64(JSContext* ctx, double* pres, JSValue val)
    int JS_ToBool(JSContext* ctx, JSValue val)  # -1 при исключении
    const char* JS_ToCStringLen2(JSContext* ctx, size_t* plen, JSValue val1, bint cesu8)
    void JS_FreeCString(JSContext* ctx, const char* ptr)

    # ------------------------------------------------------------------ #
    # Конструкторы значений (только экспортированные — не static inline)
    # ------------------------------------------------------------------ #

    JSValue JS_NewStringLen(JSContext* ctx, const char* str1, size_t len1)
    JSValue JS_NewObject(JSContext* ctx)
    JSValue JS_NewArray(JSContext* ctx)
    bint JS_IsArray(JSValue val)
    bint JS_IsFunction(JSContext* ctx, JSValue val)

    # ------------------------------------------------------------------ #
    # Свойства объектов
    # ------------------------------------------------------------------ #

    JSValue JS_GetPropertyStr(JSContext* ctx, JSValue this_obj, const char* prop)
    int JS_SetPropertyStr(JSContext* ctx, JSValue this_obj, const char* prop, JSValue val)
    JSValue JS_GetPropertyUint32(JSContext* ctx, JSValue this_obj, uint32_t idx)
    int JS_SetPropertyUint32(JSContext* ctx, JSValue this_obj, uint32_t idx, JSValue val)

    JSValue JS_GetGlobalObject(JSContext* ctx)

    # ------------------------------------------------------------------ #
    # Кастомные классы (для js/dom.pyx — DOMNode/Document как настоящие
    # JS-объекты с методами appendChild/getElementById/etc, не просто
    # plain objects с данными).
    # ------------------------------------------------------------------ #

    ctypedef uint32_t JSClassID

    ctypedef void JSClassFinalizer(JSRuntime* rt, JSValue val)

    ctypedef struct JSClassExoticMethods:
        pass  # не используется в этой сессии — property interceptors (напр.
              # для будущих live HTMLCollection типа element.children),
              # оставлено как заготовка, поля не нужны для текущего биндинга

    ctypedef struct JSClassDef:
        const char* class_name
        JSClassFinalizer* finalizer
        void* gc_mark   # JSClassGCMark* — не используем: DOMNode не хранит
                          # JSValue внутри себя (хранит Python object graph
                          # через cdef public поля), поэтому JS-стороне
                          # нечего размечать доп. GC-обходом
        void* call        # JSClassCall* — NULL: DOMNode-обёртка не вызываемый
                            # объект (это не function), только data+methods
        JSClassExoticMethods* exotic

    JSClassID JS_NewClassID(JSRuntime* rt, JSClassID* pclass_id)
    int JS_NewClass(JSRuntime* rt, JSClassID class_id, const JSClassDef* class_def)
    bint JS_IsRegisteredClass(JSRuntime* rt, JSClassID class_id)
    void JS_SetClassProto(JSContext* ctx, JSClassID class_id, JSValue obj)
    JSValue JS_GetClassProto(JSContext* ctx, JSClassID class_id)

    JSValue JS_NewObjectClass(JSContext* ctx, JSClassID class_id)
    int JS_SetOpaque(JSValue obj, void* opaque)
    void* JS_GetOpaque(JSValue obj, JSClassID class_id)
    void* JS_GetOpaque2(JSContext* ctx, JSValue obj, JSClassID class_id)

    # ------------------------------------------------------------------ #
    # Нативные функции (методы DOM-объектов: appendChild, getElementById...)
    # ------------------------------------------------------------------ #

    ctypedef JSValue JSCFunction(JSContext* ctx, JSValue this_val, int argc, JSValue* argv)

    ctypedef enum JSCFunctionEnum:
        JS_CFUNC_generic
        JS_CFUNC_getter
        JS_CFUNC_setter

    JSValue JS_NewCFunction2(JSContext* ctx, JSCFunction* func, const char* name,
                               int length, JSCFunctionEnum cproto, int magic)

    int JS_SetConstructor(JSContext* ctx, JSValue func_obj, JSValue proto)

    ctypedef uint32_t JSAtom

    JSAtom JS_NewAtom(JSContext* ctx, const char* str)
    void JS_FreeAtom(JSContext* ctx, JSAtom v)

    # JS_DefinePropertyGetSet — нужен для ЖИВЫХ свойств (childNodes, parentNode,
    # firstChild, lastChild и т.д.): в отличие от JS_SetPropertyStr (кладёт
    # статичное значение один раз в момент создания обёртки), геттер —
    # обычная JSCFunction без аргументов (argc=0), вызываемая заново при
    # КАЖДОМ обращении к свойству из JS — читает актуальное состояние
    # Python DOMNode на момент чтения, а не снимок на момент создания
    # обёртки. getter/setter могут быть NULL по отдельности (тогда
    # свойство read-only или write-only соответственно); передача обеих
    # JSValue как JS_UNDEFINED эквивалентна отсутствию — этого достаточно
    # для readonly-свойств вроде childNodes.
    #
    # ВАЖНО: реальная сигнатура в quickjs.h принимает JSAtom prop, НЕ
    # const char* prop (в отличие от *Str-вариантов вроде
    # JS_DefinePropertyValueStr) — атом нужно создать через JS_NewAtom
    # перед вызовом и освободить через JS_FreeAtom после.
    int JS_DefinePropertyGetSet(JSContext* ctx, JSValue this_obj, JSAtom prop,
                                  JSValue getter, JSValue setter, int flags)

    # ------------------------------------------------------------------ #
    # Определение свойств (для non-writable/non-enumerable там, где нужно —
    # напр. node.nodeType должен быть readonly по спеке DOM)
    # ------------------------------------------------------------------ #

    cdef int JS_PROP_WRITABLE
    cdef int JS_PROP_ENUMERABLE
    cdef int JS_PROP_CONFIGURABLE
    cdef int JS_PROP_C_W_E   # writable+configurable+enumerable, обычная комбинация

    int JS_DefinePropertyValueStr(JSContext* ctx, JSValue this_obj, const char* prop,
                                    JSValue val, int flags)

    # variadic по факту (fmt, ...), но в Cython .pxd объявляем с одним %s
    # аргументом — этого достаточно для наших сообщений об ошибках, а
    # реальный ABI-вызов (cdecl varargs) совместим с вызовом ровно одного
    # доп. аргумента, если формат-строка ожидает именно один %s.
    JSValue JS_ThrowTypeError(JSContext* ctx, const char* fmt, const char* arg)


# ---------------------------------------------------------------------- #
# Engine — публичная cdef class декларация (реализация в engine.pyx).
# Экспортируется здесь, чтобы js/dom.pyx мог cimport её и получить прямой
# C-доступ к _rt/_ctx для регистрации DOM-класса в JSRuntime и биндинга
# window.document в JSContext конкретного движка.
# ---------------------------------------------------------------------- #

# ---------------------------------------------------------------------- #
# Геттеры/сеттеры для JS_DefinePropertyGetSet — ОТДЕЛЬНАЯ сигнатура,
# не JSCFunction: в union JSCFunctionType (quickjs.h) поле .getter имеет
# тип `JSValue (*)(JSContext*, JSValueConst this_val)` — БЕЗ argc/argv,
# `.setter` — `JSValue (*)(JSContext*, JSValueConst, JSValueConst val)`
# ровно один аргумент значения, тоже без argc.
#
# ВАЖНО: это НЕ extern-объявление (нет `cdef extern from` вокруг) —
# quickjs.h не содержит отдельных ИМЕНОВАННЫХ typedef для этих сигнатур
# (getter/setter — безымянные поля внутри union JSCFunctionType, доступные
# только как часть union, не как самостоятельный тип). Объявление этих
# ctypedef внутри extern-блока заставляло Cython думать, что тип уже
# определён в quickjs.h под этим именем — реальная сборка gcc падала с
# "unknown type name JSGetterFunction", т.к. такого typedef в заголовке
# нет. Здесь Cython генерирует typedef САМ в сгенерированном .c-файле —
# ровно то, что нужно.
#
# JS_NewCFunction2 формально типизирован как принимающий JSCFunction*, но
# фактически параметр func передаётся как указатель внутрь union — при
# cproto=JS_CFUNC_getter/setter QuickJS-NG интерпретирует переданный
# указатель как getter/setter-сигнатуру уже внутри себя (см.
# js_call_c_function в quickjs.c). Поэтому вызывающий код в dom.pyx
# приводит (<JSCFunction*>) на месте вызова JS_NewCFunction2 — тот же
# приём, которым сам quickjs.c оперирует через union.
# ---------------------------------------------------------------------- #

ctypedef JSValue JSGetterFunction(JSContext* ctx, JSValue this_val)
ctypedef JSValue JSSetterFunction(JSContext* ctx, JSValue this_val, JSValue val)


cdef class Engine:
    cdef JSRuntime* _rt
    cdef JSContext* _ctx

    cdef object _build_eval_error(self, JSContext* error_ctx = *)


# ---------------------------------------------------------------------- #
# Модульные функции конверсии JSValue <-> Python (реализация в engine.pyx).
# Экспортированы отдельно от Engine, т.к. нужны из js/dom.pyx внутри
# C-callback'ов нативных DOM-методов, где нет доступа к Engine-инстансу.
# ---------------------------------------------------------------------- #

cdef object to_python(JSContext* ctx, JSValue val)
cdef str jsvalue_to_str(JSContext* ctx, JSValue val)
cdef list array_to_list(JSContext* ctx, JSValue val)
cdef dict object_to_dict(JSContext* ctx, JSValue val)
cdef JSValue from_python(JSContext* ctx, object py_val)

