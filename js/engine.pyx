# js/engine.pyx — Python-обёртка над QuickJS-NG C API.
#
# Контракт модуля (см. ARCHITECTURE.md): публичный класс Engine — это то,
# с чем работает остальной код (js/dom.pyx для DOM-биндингов, а через них —
# gui/ и layout/js/). Внутренние детали работы с JSValue/refcounting не
# протекают наружу: Python-уровень API оперирует обычными Python-объектами
# (str/int/float/bool/None/dict/list), конверсия туда-обратно происходит
# внутри этого модуля.
#
# Управление памятью: QuickJS-NG использует refcounting для JSValue (кроме
# примитивов вроде int/bool/undefined — у них нет заголовка с refcount, тег
# сам говорит, надо ли освобождать). Любой JSValue, ПОЛУЧЕННЫЙ как результат
# вызова (JS_Eval, JS_Call, JS_GetPropertyStr и т.д.), требует ровно одного
# JS_FreeValue, когда Python-код с ним закончил работу — это отражено через
# внутренний контекст-менеджер _owned_value(), не через ручной try/finally
# в каждом месте вызова (упростить надёжность: пропущенный free — утечка
# памяти в интерпретаторе, лишний free — use-after-free/double-free, оба
# случая класс багов, который проще предотвратить одной точкой ответственности).

# Vibecoded with Claude Sonnet 5 on High effort, now with Sonnet 5.5 (you)

from libc.stdint cimport int32_t
cimport js.engine as qjs


class JSEvalError(Exception):
    """JS-исключение, пойманное при выполнении кода (SyntaxError, TypeError,
    любой throw из самого JS) — НЕ путать с ошибками самого биндинга/Cython
    слоя, те всплывают как обычные Python-исключения (RuntimeError и т.п.)."""

    def __init__(self, message: str, stack: str | None = None):
        super().__init__(message)
        self.stack = stack


cdef inline qjs.JSValue _mkval(int64_t tag, int32_t val) noexcept:
    """Эквивалент макроса JS_MKVAL из quickjs.h — этот макрос не
    экспортируется как символ (препроцессорный), реализован напрямую через
    union-поля структуры JSValue (см. комментарий в engine.pxd про layout)."""
    cdef qjs.JSValue v
    v.u.int32 = val
    v.tag = tag
    return v


cdef inline qjs.JSValue _new_bool(bint val) noexcept:
    return _mkval(qjs.JS_TAG_BOOL, 1 if val else 0)


cdef inline qjs.JSValue _new_int32(int32_t val) noexcept:
    return _mkval(qjs.JS_TAG_INT, val)


cdef inline qjs.JSValue _new_float64(double val) noexcept:
    cdef qjs.JSValue v
    v.u.float64 = val
    v.tag = qjs.JS_TAG_FLOAT64
    return v


cdef inline qjs.JSValue _undefined() noexcept:
    return _mkval(qjs.JS_TAG_UNDEFINED, 0)


cdef inline qjs.JSValue _null() noexcept:
    return _mkval(qjs.JS_TAG_NULL, 0)


cdef inline bint _is_exception(qjs.JSValue v) noexcept:
    return v.tag == qjs.JS_TAG_EXCEPTION


cdef inline bint _is_undefined(qjs.JSValue v) noexcept:
    return v.tag == qjs.JS_TAG_UNDEFINED


cdef inline bint _is_null(qjs.JSValue v) noexcept:
    return v.tag == qjs.JS_TAG_NULL


cdef inline bint _is_bool(qjs.JSValue v) noexcept:
    return v.tag == qjs.JS_TAG_BOOL


cdef inline bint _is_int(qjs.JSValue v) noexcept:
    return v.tag == qjs.JS_TAG_INT


cdef inline bint _is_float64(qjs.JSValue v) noexcept:
    return v.tag == qjs.JS_TAG_FLOAT64


cdef inline bint _is_object(qjs.JSValue v) noexcept:
    return v.tag == qjs.JS_TAG_OBJECT


cdef inline bint _is_string(qjs.JSValue v) noexcept:
    return v.tag == qjs.JS_TAG_STRING or v.tag == qjs.JS_TAG_STRING_ROPE


# Лимит нативного стека, который QuickJS позволяет JS-коду (глубина рекурсии).
# Дефолт QuickJS-NG — 1 МБ, а стек главного потока python.exe на Windows ~2 МБ, и
# часть его уже занята Python/Cython/Qt/qasync-кадрами над вызовом eval(). При 1 МБ
# глубокая рекурсия на тяжёлой странице упирается в конец реального стека РАНЬШЕ,
# чем QuickJS бросает "stack overflow" -> Windows fatal exception: access violation.
cdef size_t JS_STACK_LIMIT_BYTES = 768 * 1024


cdef class Engine:
    """
    Обёртка над одним JSRuntime + один JSContext — по спеке QuickJS-NG один
    JSContext достаточен для одной "реалм" (глобальный объект + встроенные
    объекты), что соответствует одной вкладке браузера. Несколько вкладок —
    несколько отдельных Engine (изоляция между вкладками того же процесса,
    как и в настоящих браузерах — разные JS-контексты, не общее состояние).

    НЕ потокобезопасен: QuickJS-NG в целом не рассчитан на конкурентный
    доступ к одному JSContext из нескольких потоков одновременно — вызовы
    в Engine должны идти из одного потока (или сериализоваться снаружи,
    напр. через тот же подход, что и curl-тред в network/http_client.py:
    вся работа с движком в своём выделенном треде, результаты прокидываются
    через thread-safe очередь).
    """

    def __cinit__(self):
        self._rt = qjs.JS_NewRuntime()
        if self._rt == NULL:
            raise RuntimeError("QuickJS-NG: JS_NewRuntime() failed")

        qjs.JS_SetMaxStackSize(self._rt, JS_STACK_LIMIT_BYTES)

        self._ctx = qjs.JS_NewContext(self._rt)
        if self._ctx == NULL:
            qjs.JS_FreeRuntime(self._rt)
            self._rt = NULL
            raise RuntimeError("QuickJS-NG: JS_NewContext() failed")

    def __dealloc__(self):
        # Порядок важен: контекст должен быть освобождён СТРОГО до рантайма
        # (JS_FreeContext ссылается на объекты, живущие в рантайме) — как и
        # у файловых дескрипторов, освобождение в обратном порядке создания.
        if self._ctx != NULL:
            qjs.JS_FreeContext(self._ctx)
            self._ctx = NULL
        if self._rt != NULL:
            qjs.JS_FreeRuntime(self._rt)
            self._rt = NULL

    def set_memory_limit(self, size_t limit_bytes) -> None:
        """Ограничивает суммарную память, которую может выделить движок —
        важно для браузерного контекста: вредоносный/багованный JS со
        страницы не должен иметь возможность съесть всю память процесса."""
        qjs.JS_SetMemoryLimit(self._rt, limit_bytes)

    def run_gc(self) -> None:
        qjs.JS_RunGC(self._rt)

    # ------------------------------------------------------------------ #
    # Выполнение кода
    # ------------------------------------------------------------------ #

    def eval(self, str code, str filename = "<eval>", bint strict = <bint>False) -> object:
        """Выполняет code как глобальный скрипт (не модуль — см. eval_module
        для ESM). Возвращает Python-эквивалент результата выражения (или
        None для statement'ов без значения, как обычный JS eval). Бросает
        JSEvalError при синтаксической ошибке или непойманном throw."""
        code_bytes = code.encode("utf-8")
        filename_bytes = filename.encode("utf-8")

        # QuickJS запоминает вершину стека при JS_NewRuntime; вызовы же приходят из
        # разных мест (QTimer, asyncio-колбэк qasync) с другой глубиной стека. Без
        # обновления stack_limit указывает не туда и проверка переполнения не срабатывает.
        qjs.JS_UpdateStackTop(self._rt)

        cdef int flags = qjs.JS_EVAL_TYPE_GLOBAL
        if strict:
            flags |= qjs.JS_EVAL_FLAG_STRICT

        cdef qjs.JSValue result = qjs.JS_Eval(
            self._ctx, code_bytes, len(code_bytes), filename_bytes, flags
        )

        if _is_exception(result):
            qjs.JS_FreeValue(self._ctx, result)
            raise self._build_eval_error()

        py_result = to_python(self._ctx, result)
        qjs.JS_FreeValue(self._ctx, result)
        return py_result

    cdef object _build_eval_error(self, qjs.JSContext* error_ctx = NULL):
        """Вызывается сразу после того, как JS_Eval/JS_Call/JS_ExecutePendingJob
        сигнализировали ошибку — достаёт реальное исключение через
        JS_GetException и конвертирует в Python JSEvalError с сообщением
        и стектрейсом.

        error_ctx — контекст, В КОТОРОМ произошла ошибка. NULL (дефолт)
        означает self._ctx — единственный контекст, который держит Engine
        (см. докstring класса: один JSContext на один Engine). Явный
        параметр нужен для pump_jobs (см. ниже): JS_ExecutePendingJob
        возвращает *pctx — контекст, в котором конкретный job выполнялся,
        который ТЕОРЕТИЧЕСКИ может отличаться от self._ctx в
        multi-context JSRuntime (сейчас Engine такого не поддерживает, но
        API спроектирован корректно на будущее, а не привязан жёстко к
        self._ctx только потому, что sейчас он единственный)."""
        cdef qjs.JSContext* ctx = error_ctx if error_ctx != NULL else self._ctx
        cdef qjs.JSValue exc = qjs.JS_GetException(ctx)

        message = to_python(ctx, exc)
        stack = None

        if _is_object(exc):
            stack_val = qjs.JS_GetPropertyStr(ctx, exc, b"stack")
            if not _is_undefined(stack_val):
                stack = to_python(ctx, stack_val)
            qjs.JS_FreeValue(ctx, stack_val)

            # У Error-объектов .message информативнее, чем str(exc) от
            # самого объекта (который дал бы "Error: text" или toString()) —
            # предпочитаем .message, если это похоже на Error-инстанс.
            message_val = qjs.JS_GetPropertyStr(ctx, exc, b"message")
            if not _is_undefined(message_val):
                message_str = to_python(ctx, message_val)
                if message_str:
                    message = message_str
            qjs.JS_FreeValue(ctx, message_val)

        qjs.JS_FreeValue(ctx, exc)
        return JSEvalError(str(message) if message is not None else "Unknown JS error", stack=stack)

    # ------------------------------------------------------------------ #
    # JS Job queue (microtasks: Promise reactions, async/await continuations)
    # — см. подробное обоснование семантики в engine.pxd (JS_ExecutePendingJob
    # секция). Используется QTimer-мостом в gui/main_window.py (см. историю
    # сессии) для периодической прокрутки очереди — без этого Promise-based
    # JS-код на странице (fetch().then(...), async function) НИКОГДА бы не
    # продолжил выполнение после первого await/.then(), т.к. сам движок не
    # исполняет job'ы сам по себе, только копит их в очереди.
    # ------------------------------------------------------------------ #

    def has_pending_jobs(self) -> bool:
        """True, если в очереди микрозадач есть хотя бы один job,
        ожидающий выполнения. QTimer-мост может использовать это для
        логики "пропустить тик, если явно нечего делать" — хотя сам
        pump_jobs ниже и так дёшев на пустой очереди (JS_ExecutePendingJob
        с пустым job_list — это одна проверка list_empty() и немедленный
        возврат, см. реализацию в quickjs.c), так что вызывать
        has_pending_jobs перед pump_jobs не обязательно для корректности,
        только опциональная микрооптимизация/диагностика."""
        return <bint>qjs.JS_IsJobPending(self._rt)

    def pump_jobs(self, int max_jobs = 100) -> int:
        """Выполняет job'ы из очереди микрозадач, пока очередь не опустеет
        ИЛИ пока не исполнено max_jobs штук за один вызов (защита от
        зависания UI-потока — см. ниже). Возвращает число РЕАЛЬНО
        выполненных job'ов (успешных и упавших суммарно, не считая
        финальную проверку пустой очереди).

        ПОЧЕМУ ЕСТЬ max_jobs, А НЕ "крутить, пока не опустеет,
        безусловно": JS-код может ставить в очередь новые job'ы ИЗНУТРИ
        уже выполняющегося job'а (напр. Promise chain — .then().then().then()
        — каждое .then() добавляет новый job при резолве предыдущего) —
        теоретически бесконечная (или очень длинная) cepочка занята бы
        весь QTimer-тик (см. gui/main_window.py, ~16мс бюджет на тик,
        поделённый между JS pump + reflow + paint + обработка Qt-событий)
        целиком на один вызов pump_jobs, что заблокировало бы UI-поток
        дольше одного кадра. max_jobs=100 — консервативный практический
        лимит: обычная страница ставит от единиц до нескольких десятков
        job'ов за тик; если страница реально генерирует >100 job'ов
        между тиками (патологический случай/чрезмерно рекурсивный
        Promise chain), оставшиеся выполнятся на СЛЕДУЮЩЕМ тике QTimer
        (through ~16мс позже) — так работа JS размазывается по нескольким
        кадрам вместо блокировки одного, ценой не-мгновенного (но всё
        ещё быстрого, в масштабе десятков миллисекунд) завершения длинных
        Promise-цепочек.

        Ошибки ВНУТРИ job'ов (непойманный throw в .then()-колбэке,
        rejected Promise без .catch()) НЕ прерывают цикл — они логируются
        (см. ниже) и цикл продолжает со следующим job'ом. Одна упавшая
        асинхронная операция на странице не должна останавливать все
        остальные (тот же принцип отказоустойчивости, которым
        руководствуются настоящие браузеры: необработанный Promise
        rejection печатается в консоль, но не останавливает event loop
        страницы)."""
        cdef qjs.JSContext* job_ctx
        cdef int ret
        cdef int executed = 0

        qjs.JS_UpdateStackTop(self._rt)  # см. комментарий в eval()

        while executed < max_jobs:
            ret = qjs.JS_ExecutePendingJob(self._rt, &job_ctx)

            if ret == 0:
                # Очередь пуста — job_ctx гарантированно NULL (см.
                # реализацию в quickjs.c и комментарий в engine.pxd),
                # нормальное завершение цикла, не ошибка.
                break

            executed += 1

            if ret < 0:
                # Job выбросил исключение — забираем его СЕЙЧАС (иначе
                # оно останется висеть в job_ctx и будет либо молча
                # проглочено следующим неродственным JS_GetException
                # вызовом где-то ещё в коде, либо, что хуже, спутает
                # диагностику будущей ошибки). НЕ пробрасываем как Python
                # исключение из pump_jobs — см. docstring выше про
                # отказоустойчивость; вместо этого логируем через stderr
                # (простейший вариант для этой сессии — полноценная
                # интеграция с DevTools console, куда должны попадать
                # необработанные Promise rejections, как в настоящих
                # браузерах, это отдельная будущая задача, привязанная к
                # gui/devtools.py, которого ещё нет).
                try:
                    error = self._build_eval_error(job_ctx)
                    import sys
                    print(f"Uncaught (in promise) {error}", file=sys.stderr)
                    if error.stack:
                        print(error.stack, file=sys.stderr)
                except Exception:
                    # _build_eval_error сам может споткнуться в
                    # экзотических случаях (напр. если исключение —
                    # не Error-объект, а что-то совсем нестандартное) —
                    # не даём диагностике ошибки сломать сам event loop.
                    import sys
                    print("Uncaught (in promise) <unprintable exception>", file=sys.stderr)

        return executed

    # ------------------------------------------------------------------ #
    # Конверсия JSValue <-> Python вынесена в модульные функции
    # (to_python/from_python ниже) — не методы Engine, т.к. js/dom.pyx
    # тоже нуждается в этой конверсии внутри C-callback'ов нативных
    # DOM-методов (appendChild, getAttribute и т.п.), где нет доступа к
    # конкретному Engine-инстансу, только к JSContext* этого вызова.
    # ------------------------------------------------------------------ #




# ---------------------------------------------------------------------- #
# Модульные функции конверсии JSValue <-> Python — берут JSContext*
# напрямую (не self/Engine), чтобы быть переиспользуемыми из C-callback'ов
# в js/dom.pyx, где нет доступа к конкретному Engine-инстансу.
# ---------------------------------------------------------------------- #

cdef object to_python(qjs.JSContext* ctx, qjs.JSValue val):
    # Примечание: JS не различает int/float на уровне языка — оба тега
    # JS_TAG_INT/JS_TAG_FLOAT64 это внутреннее представление ДВИЖКА (см.
    # подробный комментарий в истории — то же ограничение применимо и здесь).
    if _is_undefined(val) or _is_null(val):
        return None
    if _is_bool(val):
        return bool(val.u.int32)
    if _is_int(val):
        return int(val.u.int32)
    if _is_float64(val):
        return float(val.u.float64)
    if _is_string(val):
        return jsvalue_to_str(ctx, val)
    if qjs.JS_IsArray(val):
        return array_to_list(ctx, val)
    if _is_object(val):
        return object_to_dict(ctx, val)
    # function/symbol/bigint и прочие пока не конвертируются в Python —
    # см. подробности в исходном комментарии этой функции (перенесённом
    # из Engine._to_python).
    return None


cdef str jsvalue_to_str(qjs.JSContext* ctx, qjs.JSValue val):
    cdef size_t length = 0
    cdef const char* c_str = qjs.JS_ToCStringLen2(ctx, &length, val, <bint>False)
    if c_str == NULL:
        return ""
    try:
        return c_str[:length].decode("utf-8", errors="replace")
    finally:
        qjs.JS_FreeCString(ctx, c_str)


cdef list array_to_list(qjs.JSContext* ctx, qjs.JSValue val):
    cdef qjs.JSValue length_val = qjs.JS_GetPropertyStr(ctx, val, b"length")
    cdef int32_t length = 0
    qjs.JS_ToInt32(ctx, &length, length_val)
    qjs.JS_FreeValue(ctx, length_val)

    result = []
    cdef qjs.JSValue item
    cdef int32_t i
    for i in range(length):
        item = qjs.JS_GetPropertyUint32(ctx, val, <unsigned int>i)
        result.append(to_python(ctx, item))
        qjs.JS_FreeValue(ctx, item)
    return result


cdef dict object_to_dict(qjs.JSContext* ctx, qjs.JSValue val):
    # Упрощённая версия — см. TODO в исходном комментарии (перенесённом из
    # Engine._object_to_dict): полноценный обход через
    # JS_GetOwnPropertyNames будет добавлен, когда понадобится передавать
    # произвольные объекты через границу JS<->Python, не только DOM-узлы.
    return {}


cdef qjs.JSValue from_python(qjs.JSContext* ctx, object py_val):
    if py_val is None:
        return _undefined()
    if isinstance(py_val, bool):
        return _new_bool(py_val)
    if isinstance(py_val, int):
        return _new_int32(py_val)
    if isinstance(py_val, float):
        return _new_float64(py_val)
    if isinstance(py_val, str):
        encoded = py_val.encode("utf-8")
        return qjs.JS_NewStringLen(ctx, encoded, len(encoded))
    raise TypeError(f"cannot convert {type(py_val).__name__} to JSValue yet")
