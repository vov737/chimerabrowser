# Vibecoded with Claude Sonnet 5 on High effort, now with Sonnet 5.5
# ONLY for legacy and sunsetting old code in my browser.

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

_IS_WINDOWS = sys.platform == "win32"

_PLATFORM_LIBRARIES = [] if _IS_WINDOWS else ["m", "dl", "pthread"]
_PLATFORM_COMPILE_ARGS = ["/std:clatest"] if _IS_WINDOWS else ["-std=c11"]

_COMMON_EXTENSION_KWARGS = dict(
    include_dirs=[str(QUICKJS_DIR)],
    define_macros=[("_GNU_SOURCE", None)],
    libraries=_PLATFORM_LIBRARIES,
    extra_compile_args=_PLATFORM_COMPILE_ARGS,
)

def _pkgconfig_flags(pkg_name: str) -> dict:
    import subprocess

    cflags = subprocess.check_output(["pkg-config", "--cflags", pkg_name]).decode().split()
    libs = subprocess.check_output(["pkg-config", "--libs", pkg_name]).decode().split()
    return dict(
        include_dirs=[f[2:] for f in cflags if f.startswith("-I")],
        library_dirs=[f[2:] for f in libs if f.startswith("-L")],
        libraries=[f[2:] for f in libs if f.startswith("-l")],
    )


def _vcpkg_flags() -> dict:
    import os

    vcpkg_root = Path(os.environ.get("VCPKG_ROOT", r"C:\vcpkg"))
    triplet_dir = vcpkg_root / "installed" / "x64-windows"

    if not triplet_dir.exists():
        raise FileNotFoundError(
            f"vcpkg triplet directory not found: {triplet_dir}\n"
            f"Male sure vcpkg install freetype:x64-windows harfbuzz:x64-windows "
            f"is executed and VCPKG_ROOT leads on vcpkg directory (now: {vcpkg_root})."
        )

    return dict(
        include_dirs=[str(triplet_dir / "include"), str(triplet_dir / "include" / "harfbuzz"), str(triplet_dir / "include" / "freetype")],
        library_dirs=[str(triplet_dir / "lib")],
        libraries=["freetype", "harfbuzz"],
    )


_TEXT_EXTENSION_KWARGS = dict(
    define_macros=[("_GNU_SOURCE", None)] if not _IS_WINDOWS else [],
    extra_compile_args=_PLATFORM_COMPILE_ARGS,
)
_TEXT_EXTENSION_KWARGS.update(_vcpkg_flags() if _IS_WINDOWS else _pkgconfig_flags("freetype2"))

if not _IS_WINDOWS:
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
        sources=["layout/box.pyx"] + QUICKJS_CORE_SOURCES,
        **_COMMON_EXTENSION_KWARGS,
    ),
    Extension(
        name="layout.cascade",
        sources=["layout/cascade.pyx"] + QUICKJS_CORE_SOURCES,
        **_COMMON_EXTENSION_KWARGS,
    ),
    Extension(
        name="layout.flex",
        sources=["layout/flex.pyx"] + QUICKJS_CORE_SOURCES,
        **_COMMON_EXTENSION_KWARGS,
    ),
    Extension(
        name="paint.text",
        sources=["paint/text.pyx"],
        **_TEXT_EXTENSION_KWARGS,
    ),
    Extension(
        name="paint.painter",
        sources=["paint/painter.pyx"] + QUICKJS_CORE_SOURCES,
        **_COMMON_EXTENSION_KWARGS,
    ),
]

setup(
    name="chimera-native",
    ext_modules=cythonize(
        extensions,
        language_level=3,
        annotate=True,  
        compiler_directives={
            "embedsignature": True,
            "boundscheck": False,
            "wraparound": False,
            "infer_types": True,
            "cdivision": True,
        },
    ),
)
