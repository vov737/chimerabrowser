"""
setup.py — сборка Cython-расширений (js/layout/paint).

Собирает js/engine.pyx и js/dom.pyx против исходников QuickJS-NG
(js/vendor/quickjs-ng/, см. QUICKJS_SUBMODULE.md) — только ядро (dtoa.c,
libregexp.c, libunicode.c, quickjs.c), БЕЗ quickjs-libc.c: та даёт JS-коду
доступ к файловой системе и процессам хоста через std.open()/os.exec(), что
недопустимо для браузерного движка, выполняющего JS с произвольных
веб-страниц (см. QUICKJS_SUBMODULE.md, раздел "Шаг 4" — эта граница
безопасности зафиксирована там же).

js/dom.pyx линкуется против ТЕХ ЖЕ QuickJS-NG исходников, что и js/engine.pyx
(оба нуждаются в полном ядре — dom.pyx напрямую вызывает JS_NewClass,
JS_NewCFunction2 и другие части публичного C API, объявленные в
js/engine.pxd). Дублирование QUICKJS_CORE_SOURCES между двумя Extension —
осознанное: distutils/setuptools компилирует каждый .c файл отдельно на
Extension, независимая компиляция гарантирует, что js.engine и js.dom можно
собирать/тестировать по отдельности (что и делалось на этапе разработки
dom.pyx — временный setup_dom_test.py компилировал только эту пару, не
трогая остальной build) без риска, что один Extension сломает сборку
другого через общее компилированное состояние.

_GNU_SOURCE обязателен на Linux (glibc) — quickjs.c использует GNU-расширения
libc (напр. asprintf), без этого define сборка падает при разборе системных
заголовков. На Windows (MSVC, не glibc) макрос безвреден, но и бесполезен —
сборка проходит одинаково что с ним, что без; оставлен безусловным для
всех платформ ради простоты, а не потому что реально нужен на Windows.
"""

# Vibecoded with Claude Sonnet 5 on High effort, now with Sonnet 5.5 (you)

from pathlib import Path
import sys

from setuptools import Extension, setup
from Cython.Build import cythonize

QUICKJS_DIR = Path(__file__).parent / "js" / "vendor" / "quickjs-ng"

QUICKJS_CORE_SOURCES = [
    str(QUICKJS_DIR / "dtoa.c"),
    str(QUICKJS_DIR / "libregexp.c"),
    str(QUICKJS_DIR / "libunicode.c"),
    str(QUICKJS_DIR / "quickjs.c"),
]

# Платформенная развилка — POSIX (Linux/macOS, gcc/clang) и Windows (MSVC)
# расходятся в двух местах:
#
# 1. libraries=["m", "dl", "pthread"] — это Unix-специфичные системные
#    библиотеки (libm.so/libdl.so/libpthread.so), у которых просто нет
#    аналога в виде отдельного .lib на Windows: математика (libm) уже в
#    стандартной CRT (ucrt.lib/msvcrt.lib, линкуется автоматически),
#    динамическая загрузка (libdl, dlopen/dlsym) на Windows — это
#    LoadLibrary/GetProcAddress из kernel32.lib (тоже по умолчанию), а
#    потоки (pthread) — нативный Win32 API, тоже kernel32.lib. Явное
#    перечисление ["m", "dl", "pthread"] на MSVC даёт
#    "LNK1181: не удается открыть входной файл m.lib" — линкер честно не
#    находит файл с таким именем, потому что его в природе не существует
#    в этой форме на Windows.
# 2. extra_compile_args=["-std=c11"] — это GCC/Clang-синтаксис флага, MSVC
#    его не понимает вообще (там свой флаг: /std:c11 или /std:clatest для
#    последнего доступного стандарта — используется, если версия MSVC
#    достаточно новая; /std:c11 как явный fallback для более старых
#    тулчейнов, см. QUICKJS_SUBMODULE.md/историю сессии про настройку
#    Visual Studio Build Tools).
_IS_WINDOWS = sys.platform == "win32"

_PLATFORM_LIBRARIES = [] if _IS_WINDOWS else ["m", "dl", "pthread"]
_PLATFORM_COMPILE_ARGS = ["/std:clatest"] if _IS_WINDOWS else ["-std=c11"]

_COMMON_EXTENSION_KWARGS = dict(
    include_dirs=[str(QUICKJS_DIR)],
    define_macros=[("_GNU_SOURCE", None)],
    libraries=_PLATFORM_LIBRARIES,
    extra_compile_args=_PLATFORM_COMPILE_ARGS,
)


# ---------------------------------------------------------------------- #
# paint.text — FreeType + HarfBuzz. В отличие от QuickJS-NG (вендорен как
# git submodule, собираем из исходников сами) и в отличие от остального
# кода этого файла (общий _COMMON_EXTENSION_KWARGS), FreeType/HarfBuzz —
# ВНЕШНИЕ системные библиотеки, обнаруживаемые ПО-РАЗНОМУ на разных
# платформах (см. историю сессии про выбор этого подхода):
#
#   - Linux/macOS: pkg-config (freetype2, harfbuzz) — стандартный путь,
#     заголовки и .so уже стоят системно (или через apt/brew install
#     libfreetype-dev libharfbuzz-dev).
#   - Windows: НЕТ системного pkg-config-подобного механизма для этих
#     библиотек — используем vcpkg (см. историю сессии: `vcpkg install
#     freetype:x64-windows harfbuzz:x64-windows`), у которого
#     предсказуемая структура каталогов `<vcpkg_root>/installed/
#     <triplet>/{include,lib,bin}`. Путь к vcpkg root берётся из
#     переменной окружения VCPKG_ROOT, если задана (стандартная
#     переменная, которую сам vcpkg рекомендует выставлять при
#     bootstrap — см. `$env:VCPKG_ROOT = "C:\vcpkg"` в истории сессии),
#     иначе — дефолт C:\vcpkg (путь, который реально использовался при
#     установке в этой сессии). Если vcpkg стоит в другом месте — задай
#     VCPKG_ROOT перед запуском сборки:
#         $env:VCPKG_ROOT = "D:\your\vcpkg\path"; python setup.py build_ext
#
# pkg-config на Windows НЕ используется даже если он случайно доступен
# (напр. через MSYS2) — vcpkg-путь детерминирован и не зависит от того,
# что ещё установлено в PATH, что важно для воспроизводимой сборки на
# чужой машине с MSVC.
# ---------------------------------------------------------------------- #

def _pkgconfig_flags(pkg_name: str) -> dict:
    """POSIX-путь: спрашиваем pkg-config за include/lib dirs + libraries
    для одного пакета (freetype2 или harfbuzz). Бросает исключение, если
    pkg-config не установлен или пакет не найден — сборка должна упасть
    громко здесь, а не молча собраться без paint.text."""
    import subprocess

    cflags = subprocess.check_output(["pkg-config", "--cflags", pkg_name]).decode().split()
    libs = subprocess.check_output(["pkg-config", "--libs", pkg_name]).decode().split()
    return dict(
        include_dirs=[f[2:] for f in cflags if f.startswith("-I")],
        library_dirs=[f[2:] for f in libs if f.startswith("-L")],
        libraries=[f[2:] for f in libs if f.startswith("-l")],
    )


def _vcpkg_flags() -> dict:
    """Windows-путь: строим include/lib пути напрямую из структуры
    каталогов vcpkg, без обращения к внешнему инструменту обнаружения
    (в отличие от pkg-config, vcpkg САМ не предоставляет универсальный
    CLI для "дай мне флаги компилятора для пакета X" вне CMake-интеграции
    — vcpkg_cmake_get_vars существует только внутри CMake-портов, не как
    отдельная команда, которую можно вызвать из setup.py напрямую)."""
    import os

    vcpkg_root = Path(os.environ.get("VCPKG_ROOT", r"C:\vcpkg"))
    triplet_dir = vcpkg_root / "installed" / "x64-windows"

    if not triplet_dir.exists():
        raise FileNotFoundError(
            f"vcpkg triplet directory not found: {triplet_dir}\n"
            f"Убедись, что vcpkg install freetype:x64-windows harfbuzz:x64-windows "
            f"выполнен, и VCPKG_ROOT указывает на корень vcpkg (сейчас: {vcpkg_root})."
        )

    return dict(
        include_dirs=[str(triplet_dir / "include"), str(triplet_dir / "include" / "harfbuzz"), str(triplet_dir / "include" / "freetype")],
        library_dirs=[str(triplet_dir / "lib")],
        # vcpkg именует .lib файлы БЕЗ префикса "lib" и БЕЗ расширения в
        # параметре libraries (freetype.lib -> "freetype", не "libfreetype"
        # и не "freetype.lib") — стандартная MSVC-конвенция именования
        # import library, которую setuptools ожидает в этом поле.
        libraries=["freetype", "harfbuzz"],
    )


_TEXT_EXTENSION_KWARGS = dict(
    define_macros=[("_GNU_SOURCE", None)] if not _IS_WINDOWS else [],
    extra_compile_args=_PLATFORM_COMPILE_ARGS,
)
_TEXT_EXTENSION_KWARGS.update(_vcpkg_flags() if _IS_WINDOWS else _pkgconfig_flags("freetype2"))

if not _IS_WINDOWS:
    # На POSIX harfbuzz — отдельный pkg-config пакет от freetype2 (два
    # раздельных вызова _pkgconfig_flags, не один "freetype2 harfbuzz"
    # запрос) — объединяем их флаги руками, т.к. _pkgconfig_flags
    # рассчитана на один пакет за раз для простоты и переиспользуемости
    # (тот же паттерн уже проверялся в истории сессии как setup_text_full.py).
    _hb_flags = _pkgconfig_flags("harfbuzz")
    _TEXT_EXTENSION_KWARGS["include_dirs"] = list(dict.fromkeys(
        _TEXT_EXTENSION_KWARGS["include_dirs"] + _hb_flags["include_dirs"]
    ))
    _TEXT_EXTENSION_KWARGS["library_dirs"] = list(dict.fromkeys(
        _TEXT_EXTENSION_KWARGS["library_dirs"] + _hb_flags["library_dirs"]
    ))
    _TEXT_EXTENSION_KWARGS["libraries"] = list(dict.fromkeys(
        _TEXT_EXTENSION_KWARGS["libraries"] + _hb_flags["libraries"]
    ))
# На Windows _vcpkg_flags() уже вернул include_dirs/library_dirs, общие
# для FreeType И HarfBuzz разом (единая структура каталогов vcpkg
# triplet), поэтому отдельного объединения там не нужно.

extensions = [
    Extension(
        name="js.engine",
        sources=["js/engine.pyx"] + QUICKJS_CORE_SOURCES,
        **_COMMON_EXTENSION_KWARGS,
    ),
    Extension(
        name="js.dom",
        sources=["js/dom.pyx"] + QUICKJS_CORE_SOURCES,
        **_COMMON_EXTENSION_KWARGS,
    ),
    Extension(
        name="layout.box",
        # layout/box.pxd cimport'ит js.dom (Box.dom_node: dom.DOMNode) —
        # транзитивная зависимость от QuickJS-NG остаётся, хотя box.pyx
        # сам по себе не вызывает C API движка напрямую (это чистая
        # box-model арифметика поверх DOMNode-ссылок).
        sources=["layout/box.pyx"] + QUICKJS_CORE_SOURCES,
        **_COMMON_EXTENSION_KWARGS,
    ),
    Extension(
        name="layout.cascade",
        # cimport'ит и js.dom (matching обходит DOMNode.parent/sibling), и
        # layout.box (ComputedStyle/DisplayType/PositionType) — та же
        # транзитивная зависимость от QuickJS-NG.
        sources=["layout/cascade.pyx"] + QUICKJS_CORE_SOURCES,
        **_COMMON_EXTENSION_KWARGS,
    ),
    Extension(
        name="layout.flex",
        # cimport'ит только layout.box (Box/ComputedStyle/FlexDirection +
        # box model арифметику edge_horizontal/edge_vertical/etc) — не
        # cimport'ит js.dom напрямую (flex.pyx работает с Box, не с
        # DOMNode впрямую), но транзитивная зависимость от QuickJS-NG всё
        # равно остаётся через layout.box, который cimport'ит js.dom.
        sources=["layout/flex.pyx"] + QUICKJS_CORE_SOURCES,
        **_COMMON_EXTENSION_KWARGS,
    ),
    Extension(
        name="paint.text",
        # НЕ использует _COMMON_EXTENSION_KWARGS (нет зависимости на
        # QuickJS-NG вообще — paint/text.pyx не cimport'ит ни js.dom, ни
        # layout.box, полностью независим от остального движка на уровне
        # сборки) — только FreeType + HarfBuzz, обнаруженные platform-
        # specific способом выше (_TEXT_EXTENSION_KWARGS).
        sources=["paint/text.pyx"],
        **_TEXT_EXTENSION_KWARGS,
    ),
    Extension(
        name="paint.painter",
        # cimport'ит layout.box (Box/ComputedStyle/DisplayType + box model
        # арифметику) — та же транзитивная зависимость от QuickJS-NG, что
        # и у layout.cascade/layout.flex (layout.box сам cimport'ит
        # js.dom). НЕ линкуется на FreeType/HarfBuzz напрямую — доступ к
        # paint.text идёт через обычный Python-level `from paint import
        # text as text_module` (см. painter.pyx), не cimport, поэтому
        # paint.text не должен быть уже собран НА МОМЕНТ компиляции этого
        # расширения (в отличие от cimport-зависимостей вроде js.dom,
        # порядок сборки extensions в этом списке для paint.painter
        # относительно paint.text не имеет значения — важен только на
        # момент import во время выполнения, что setuptools гарантирует
        # сам, компилируя оба до того, как код вообще запустится).
        sources=["paint/painter.pyx"] + QUICKJS_CORE_SOURCES,
        **_COMMON_EXTENSION_KWARGS,
    ),
]

setup(
    name="chimera-native",
    ext_modules=cythonize(
        extensions,
        language_level=3,
        annotate=True,  # генерирует .html рядом с каждым .pyx (напр. js/dom.html) —
        # построчная подсветка: жёлтый = Python C-API вызовы (медленно, boxing/
        # refcounting), белый = чистый C (быстро). Полезно смотреть ПЕРЕД оптимизацией
        # layout/paint — так видно, где реально стоит добавлять cdef-типизацию,
        # а не гадать. Не влияет на рантайм скомпилированного .so, только на сборку.
        compiler_directives={
            "embedsignature": True,
            # Директивы производительности — применены осознанно, не пачкой:
            #
            # boundscheck=False, wraparound=False: убирают проверки границ
            # для typed memoryviews/C-массивов. На ТЕКУЩЕМ коде (js/) эффект
            # нулевой — тут нет прямой индексации сырых буферов, только
            # обычные Python list/JSValue* с ручной арифметикой указателей
            # (последняя вообще не проверяется этими директивами). Реальная
            # польза раскроется в layout/paint (box-массивы, пиксельные
            # буферы) — включены заранее, чтобы не менять конфигурацию
            # сборки посреди разработки следующих модулей.
            #
            # ВАЖНО — wraparound=False сломал реальный код при первом
            # включении: js/dom.pyx использовал self.children[-1]
            # (отрицательная индексация Python list), а wraparound=False
            # даёт для неё undefined behavior — привело к сегфолту.
            # Компилятор явно предупреждает об этом ("the result of using
            # negative indices ... is undefined") — этот warning нельзя
            # игнорировать наравне с шумом из apstream quickjs.c. Баг
            # исправлен (self.children[len(self.children)-1] вместо [-1]),
            # но это причина, по которой каждое включение подобной
            # директивы должно сопровождаться полным regression-прогоном,
            # а не восприниматься как безобидная настройка.
            "boundscheck": False,
            "wraparound": False,
            # infer_types: автовывод C-типов для необъявленных локальных
            # переменных, где это возможно без явного cdef. Измеренный
            # эффект на build_document/append_child/remove_child (текущий
            # код js/) — в пределах шума измерений (~5.0ms vs ~5.0ms на
            # 100 повторов), т.к. горячие пути здесь — вызовы в C API
            # QuickJS-NG (JS_NewObjectClass, JS_SetOpaque и т.п.), не
            # чистая Python-арифметика, которую infer_types мог бы ускорить.
            "infer_types": True,
            # cdivision: C-семантика деления (без ZeroDivisionError и без
            # приведения знака остатка к Python-правилам). В js/ деления
            # в горячих циклах нет вообще — включено как задел на layout/
            # (позиционирование боксов, дробные проценты в CSS-размерах).
            "cdivision": True,
        },
    ),
)