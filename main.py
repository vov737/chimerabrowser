"""main.py — единственная точка входа Chimera (см. ARCHITECTURE.md:
"main.py — точка входа: создаёт QApplication, MainWindow из gui/").

WINDOWS DLL DIRECTORY FIX (см. историю сессии — найдено и продиагностировано
пользователем через `dumpbin /DEPENDENTS` на реальной Windows-машине):

paint/text.pyd (и любой другой .pyd, слинкованный на FreeType/HarfBuzz —
paint/painter.pyd транзитивно тоже, т.к. импортирует paint.text) зависит
от freetype.dll/harfbuzz.dll, физически лежащих в
<vcpkg_root>/installed/x64-windows/bin/ (см. setup.py:_vcpkg_flags про
include/lib пути — bin/ с DLL это третья часть той же vcpkg-раскладки).
Windows DLL loader ищет зависимости DLL в: (1) папке самого .pyd,
(2) системных папках (System32 и т.п.), (3) папках из PATH — НЕ в
произвольной папке vcpkg, даже если она использовалась на этапе сборки
(include_dirs/library_dirs в setup.py влияют ТОЛЬКО на компиляцию/линковку,
не на рантайм-поиск DLL). Без этого фикса `import paint.text` на Windows
падает с "ImportError: DLL load failed while importing text: Не найден
указанный модуль." — сама сборка (dumpbin /DEPENDENTS) при этом абсолютно
корректна, ошибка чисто рантаймовая.

os.add_dll_directory (Python 3.8+, Windows-only API) — единственный
надёжный способ добавить произвольную папку в DLL search path на
современных версиях Windows (модификация PATH переменной окружения того
же эффекта не даёт начиная с изменений безопасности Windows 10 — DLL
search order изменился, см. https://docs.python.org/3/library/os.html#os.add_dll_directory).
ДОЛЖЕН быть вызван ДО первого импорта любого модуля, зависящего от этих
DLL (js.dom, layout.box/cascade/flex, paint.text, paint.painter — все
транзитивно через QuickJS-NG/FreeType/HarfBuzz) — поэтому это самая
первая исполняемая логика в этом файле, раньше даже импорта gui/.

ОСТАЛЬНАЯ ЧАСТЬ ФАЙЛА — «обвязка» процесса вокруг gui.main_window.run_app:

  * командная строка: `python main.py [URL ...] [--data-dir DIR] [--debug]
    [--no-images] [--version]`; незнакомые однодефисные опции (-platform offscreen,
    -style Fusion …) передаются в Qt как есть. --help/--version/ошибки
    аргументов обрабатываются ДО импорта Qt и Cython-модулей — мгновенно;
  * каталог данных: по умолчанию пользовательский (%LOCALAPPDATA%\\Chimera /
    ~/Library/Application Support/Chimera / $XDG_DATA_HOME/chimera), а не
    «текущая папка» — раньше запуск из другого каталога молча создавал новые
    пустые базы истории/закладок. При ПЕРВОМ запуске с дефолтным каталогом
    базы, найденные в текущей папке или рядом с main.py, КОПИРУЮТСЯ туда через
    sqlite3 backup API (все три базы в WAL-режиме — простое копирование файла
    потеряло бы данные из -wal); оригиналы не трогаются;
  * журнал (chimera.log, ротация), faulthandler (crash.log — Python-стек при
    segfault в QuickJS/Cython/FreeType), sys.excepthook и sys.unraisablehook:
    необработанные и «непробрасываемые» исключения (Qt-слоты, потоки, __del__,
    колбэки из C) попадают в журнал, а не пропадают при запуске через pythonw;
  * внятная ошибка вместо голого ImportError, если не собраны .pyd, не найдены
    DLL (VCPKG_ROOT) или не установлен пакет.
"""

# Vibecoded with Claude Sonnet 5 on High effort, now with Sonnet 5.5 (you)

import argparse
import faulthandler
import logging
import logging.handlers
import os
import sqlite3
import sys
import threading
from pathlib import Path

APP_NAME = "Chimera"
APP_VERSION = "0.0.1"

# Имена файлов баз совпадают с прежними дефолтами run_app (текущая папка) —
# по ним же ищутся старые базы для одноразового переноса.
HISTORY_DB = "chimera_history.sqlite3"
BOOKMARKS_DB = "chimera_bookmarks.sqlite3"
GLYPH_CACHE_DB = "chimera_glyph_cache.sqlite3"
LOCAL_STORAGE_DB = "chimera_localstorage.sqlite3"
INDEXEDDB_DB = "chimera_indexeddb.sqlite3"

log = logging.getLogger("chimera")


def _fix_windows_dll_search_path() -> None:
    """Регистрирует <VCPKG_ROOT>/installed/x64-windows/bin в DLL search
    path на Windows — см. модульный докstring выше про полную причину.
    No-op на Linux/macOS (там freetype/harfbuzz находятся системным
    линкером через стандартный soname-механизм ld.so, эта проблема
    Windows-специфична — DLL search order отличается от Linux rpath/
    ld.so.conf принципиально, см. setup.py:_pkgconfig_flags для POSIX-пути).

    VCPKG_ROOT — та же переменная окружения и тот же дефолт (C:\\vcpkg),
    что использует setup.py:_vcpkg_flags на этапе СБОРКИ — если vcpkg
    стоит в нестандартном месте, установи VCPKG_ROOT ОДИНАКОВО что перед
    `python setup.py build_ext`, что перед запуском main.py, иначе
    сборка найдёт заголовки/либы в одном месте, а рантайм будет искать
    DLL в другом (дефолтном) — рассинхрон, который проще всего избежать,
    выставив VCPKG_ROOT один раз в системных переменных окружения, а не
    только в одной PowerShell-сессии."""
    if sys.platform != "win32":
        return

    vcpkg_root = os.environ.get("VCPKG_ROOT", r"C:\vcpkg")
    dll_dir = os.path.join(vcpkg_root, "installed", "x64-windows", "bin")

    if not os.path.isdir(dll_dir):
        # Не бросаем исключение здесь — если пользователь ещё не
        # доустановил FreeType/HarfBuzz через vcpkg, пусть падение
        # произойдёт естественным образом на реальном `import paint.text`
        # ниже с понятным ImportError, а не с непонятным "путь не найден"
        # из этой функции, которая технически не обязана гарантировать
        # существование каталога (напр. чистая сборка без paint/ вообще
        # теоретически могла бы работать без vcpkg, если бы её кто-то
        # делал — эта функция не должна решать за вызывающий код, что
        # является ошибкой, а что нет).
        return

    os.add_dll_directory(dll_dir)


_fix_windows_dll_search_path()


# ---------------------------------------------------------------------- #
# Командная строка
# ---------------------------------------------------------------------- #

# Опции Qt вида «-имя значение» (однодефисные «длинные»). Без этого списка
# значение (напр. offscreen) было бы принято за URL.
_QT_VALUE_OPTIONS = frozenset({
    "-platform", "-platformpluginpath", "-style", "-stylesheet", "-display",
    "-geometry", "-name", "-title", "-session", "-qmljsdebugger",
})


def split_qt_args(argv: list[str]) -> tuple[list[str], list[str]]:
    """Делит argv на (наши аргументы, аргументы для Qt). К Qt относятся
    однодефисные «длинные» опции (-platform, -style …) вместе со значением;
    всё после `--` — наши (URL, начинающиеся с дефиса)."""
    qt_args: list[str] = []
    ours: list[str] = []
    tokens = iter(argv)
    for token in tokens:
        if token == "--":
            ours.append(token)
            ours.extend(tokens)
            break
        if len(token) > 2 and token[0] == "-" and token[1] != "-":
            qt_args.append(token)
            if token in _QT_VALUE_OPTIONS:
                value = next(tokens, None)
                if value is not None:
                    qt_args.append(value)
        else:
            ours.append(token)
    return ours, qt_args


def build_arg_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        prog="chimera",
        description="Chimera — браузер на собственном движке (парсер, layout, paint, QuickJS).",
        epilog="Однодефисные опции Qt (например -platform offscreen) передаются в Qt без изменений.",
    )
    parser.add_argument("urls", nargs="*", metavar="URL",
                        help="адреса для открытия при старте (по вкладке на каждый; "
                             "схема достраивается: example.com -> https://example.com)")
    parser.add_argument("--data-dir", metavar="DIR",
                        help="каталог баз и журналов (по умолчанию — пользовательский каталог данных)")
    parser.add_argument("--debug", action="store_true", help="подробный журнал (DEBUG)")
    parser.add_argument("--no-images", action="store_true",
                        help="не загружать картинки страниц (<img>): пока они только загружаются и "
                             "декодируются, но не рисуются — экономит трафик и память")
    parser.add_argument("--version", action="version", version=f"{APP_NAME} {APP_VERSION}")
    return parser


def parse_args(argv: list[str] | None = None) -> tuple[argparse.Namespace, list[str]]:
    """-> (наши аргументы, аргументы для Qt). Завершает процесс на --help/
    --version/неверных аргументах (стандартное поведение argparse)."""
    ours, qt_args = split_qt_args(sys.argv[1:] if argv is None else list(argv))
    return build_arg_parser().parse_args(ours), qt_args


# ---------------------------------------------------------------------- #
# Каталог данных и перенос старых баз
# ---------------------------------------------------------------------- #

def default_data_dir(platform: str | None = None, environ=None, home: Path | str | None = None) -> Path:
    """Пользовательский каталог данных ОС (параметры — для тестов)."""
    platform = platform or sys.platform
    env = os.environ if environ is None else environ
    home_dir = Path(home) if home else Path.home()
    if platform == "win32":
        return Path(env.get("LOCALAPPDATA") or home_dir / "AppData" / "Local") / APP_NAME
    if platform == "darwin":
        return home_dir / "Library" / "Application Support" / APP_NAME
    return Path(env.get("XDG_DATA_HOME") or home_dir / ".local" / "share") / APP_NAME.lower()


def resolve_data_dir(explicit: str | None) -> Path:
    path = Path(explicit).expanduser() if explicit else default_data_dir()
    path.mkdir(parents=True, exist_ok=True)
    return path.resolve()


def _copy_sqlite(source: Path, target: Path) -> bool:
    """Копия живой sqlite-базы через backup API (учитывает WAL). При сбое
    частично записанный target удаляется, чтобы не остаться битой базой."""
    src = dst = None
    try:
        src = sqlite3.connect(str(source))
        dst = sqlite3.connect(str(target))
        src.backup(dst)
        return True
    except (sqlite3.Error, OSError) as exc:
        log.warning("Не удалось перенести базу %s: %s", source, exc)
        if dst is not None:
            dst.close()
            dst = None
        for leftover in (target, Path(f"{target}-wal"), Path(f"{target}-shm")):
            try:
                leftover.unlink()
            except OSError:
                pass
        return False
    finally:
        if src is not None:
            src.close()
        if dst is not None:
            dst.close()


def migrate_legacy_databases(data_dir: Path, search_dirs: list[Path]) -> list[str]:
    """Одноразово КОПИРУЕТ старые базы (из текущей папки и папки main.py) в
    data_dir — только те, которых там ещё нет. Оригиналы не удаляются.
    Возвращает описания выполненных переносов."""
    migrated: list[str] = []
    for name in (HISTORY_DB, BOOKMARKS_DB, GLYPH_CACHE_DB):
        target = data_dir / name
        if target.exists():
            continue
        for directory in search_dirs:
            source = Path(directory) / name
            if source.is_file() and source.resolve() != target.resolve():
                if _copy_sqlite(source, target):
                    migrated.append(f"{source} -> {target}")
                break
    return migrated


# ---------------------------------------------------------------------- #
# Журнал и обработка падений
# ---------------------------------------------------------------------- #

_fault_file = None       # faulthandler пишет в файловый дескриптор при крэше —
_qt_message_handler = None  # держим ссылки живыми на всё время процесса


def setup_logging(data_dir: Path, debug: bool = False) -> Path:
    """Журнал в data_dir/chimera.log (ротация 1 МБ x 3) + stderr (если он есть:
    под pythonw.exe sys.stderr is None). Возвращает путь к файлу журнала."""
    log_path = data_dir / "chimera.log"
    handlers: list[logging.Handler] = [
        logging.handlers.RotatingFileHandler(log_path, maxBytes=1_000_000, backupCount=3, encoding="utf-8")
    ]
    if sys.stderr is not None:
        handlers.append(logging.StreamHandler(sys.stderr))
    formatter = logging.Formatter("%(asctime)s %(levelname)-8s %(name)s: %(message)s")
    root = logging.getLogger()
    for handler in list(root.handlers):  # повторный вызов (тесты) не дублирует вывод
        root.removeHandler(handler)
    for handler in handlers:
        handler.setFormatter(formatter)
        root.addHandler(handler)
    root.setLevel(logging.DEBUG if debug else logging.INFO)
    logging.captureWarnings(True)
    return log_path


def install_crash_handlers(data_dir: Path) -> None:
    """faulthandler -> crash.log (Python-стек при segfault в нативном коде) и
    sys/threading.excepthook -> журнал."""
    global _fault_file
    try:
        _fault_file = open(data_dir / "crash.log", "a", encoding="utf-8")
        faulthandler.enable(file=_fault_file, all_threads=True)
    except OSError as exc:
        log.warning("faulthandler не включён: %s", exc)

    def hook(exc_type, exc, tb) -> None:
        if issubclass(exc_type, KeyboardInterrupt):
            sys.__excepthook__(exc_type, exc, tb)
            return
        log.critical("Необработанное исключение", exc_info=(exc_type, exc, tb))

    sys.excepthook = hook
    threading.excepthook = lambda args: hook(args.exc_type, args.exc_value, args.exc_traceback)

    def unraisable_hook(unraisable) -> None:
        # Исключения, которые Python/Cython не может пробросить (__del__, noexcept-функции,
        # колбэки из C), по умолчанию уходят ТОЛЬКО в stderr; под pythonw его нет.
        log.error(
            "Проигнорированное исключение в %r%s",
            unraisable.object,
            f": {unraisable.err_msg}" if unraisable.err_msg else "",
            exc_info=(unraisable.exc_type, unraisable.exc_value, unraisable.exc_traceback),
        )

    sys.unraisablehook = unraisable_hook


def install_qt_message_handler() -> None:
    """Предупреждения/ошибки Qt (qWarning и т.п.) -> журнал, а не терминал."""
    global _qt_message_handler
    try:
        from PySide6.QtCore import QtMsgType, qInstallMessageHandler
    except ImportError:
        return  # причину покажет ошибка импорта gui ниже
    qt_log = logging.getLogger("qt")
    levels = {
        QtMsgType.QtDebugMsg: logging.DEBUG,
        QtMsgType.QtInfoMsg: logging.INFO,
        QtMsgType.QtWarningMsg: logging.WARNING,
        QtMsgType.QtCriticalMsg: logging.ERROR,
        QtMsgType.QtFatalMsg: logging.CRITICAL,
    }

    def handler(msg_type, _context, message) -> None:
        qt_log.log(levels.get(msg_type, logging.WARNING), "%s", message)

    _qt_message_handler = handler
    qInstallMessageHandler(handler)


# ---------------------------------------------------------------------- #
# Запуск
# ---------------------------------------------------------------------- #

_LOCAL_PACKAGES = ("js", "layout", "paint", "parser", "network", "history", "storage", "gui")


def import_error_hint(exc: ImportError) -> str:
    """Что делать при ImportError — по имени модуля и тексту ошибки."""
    name = (getattr(exc, "name", None) or "").split(".")[0]
    if "DLL load failed" in str(exc):
        vcpkg = os.environ.get("VCPKG_ROOT", r"C:\vcpkg")
        return (f"Не найдена DLL, от которой зависит .pyd. Проверьте, что FreeType/HarfBuzz "
                f"установлены через vcpkg и что VCPKG_ROOT ({vcpkg}) совпадает с тем, что был "
                f"при сборке: DLL ищутся в <VCPKG_ROOT>\\installed\\x64-windows\\bin.")
    if name in ("js", "layout", "paint"):
        return "Cython-расширения не собраны или собраны для другой версии Python: python setup.py build_ext --inplace"
    if name and name not in _LOCAL_PACKAGES:
        return f"Не установлен Python-пакет: pip install {name}"
    return "Проверьте, что main.py запускается из корня проекта и все подпапки на месте."


def _report_import_error(exc: ImportError, log_path: Path) -> int:
    log.error("Импорт не удался: %s", exc, exc_info=True)
    print(f"{APP_NAME}: не удалось запустить — {exc}\n  Подсказка: {import_error_hint(exc)}\n"
          f"  Подробности: {log_path}", file=sys.stderr)
    return 2


def main(argv: list[str] | None = None) -> int:
    for stream in (sys.stdout, sys.stderr):  # кириллица в консолях cp866/cp1251 не должна ронять print
        if stream is not None and hasattr(stream, "reconfigure"):
            stream.reconfigure(errors="replace")

    args, qt_args = parse_args(argv)  # --help/--version/ошибки — до тяжёлых импортов
    data_dir = resolve_data_dir(args.data_dir)
    log_path = setup_logging(data_dir, args.debug)
    install_crash_handlers(data_dir)
    log.info("%s %s, Python %s, %s; данные: %s; журнал: %s",
             APP_NAME, APP_VERSION, sys.version.split()[0], sys.platform, data_dir, log_path)

    if args.data_dir is None:  # явный --data-dir = «ровно здесь», без переноса
        for line in migrate_legacy_databases(data_dir, [Path.cwd(), Path(__file__).resolve().parent]):
            log.info("Перенесена копия старой базы: %s", line)

    install_qt_message_handler()
    try:
        from gui.urlutil import normalize_url
        from gui.main_window import run_app
    except ImportError as exc:
        return _report_import_error(exc, log_path)

    start_urls = [url for url in (normalize_url(raw) for raw in args.urls) if url]
    try:
        code = run_app(
            history_db_path=data_dir / HISTORY_DB,
            bookmarks_db_path=data_dir / BOOKMARKS_DB,
            glyph_cache_db_path=data_dir / GLYPH_CACHE_DB,
            local_storage_db_path=data_dir / LOCAL_STORAGE_DB,
            indexeddb_db_path=data_dir / INDEXEDDB_DB,
            start_urls=start_urls,
            qt_args=qt_args,
            load_images=not args.no_images,
        )
    except Exception:  # noqa: BLE001 — последний рубеж: в журнал, не молча
        log.critical("Приложение завершилось с ошибкой", exc_info=True)
        return 1
    return code if isinstance(code, int) else 0


if __name__ == "__main__":
    sys.exit(main())
