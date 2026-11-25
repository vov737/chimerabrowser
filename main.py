 # Vibecoded with Claude Sonnet 5 on High effort, now with Sonnet 5.5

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
HISTORY_DB = "chimera_history.sqlite3"
BOOKMARKS_DB = "chimera_bookmarks.sqlite3"
GLYPH_CACHE_DB = "chimera_glyph_cache.sqlite3"
LOCAL_STORAGE_DB = "chimera_localstorage.sqlite3"
INDEXEDDB_DB = "chimera_indexeddb.sqlite3"
log = logging.getLogger("chimera")


def _fix_windows_dll_search_path() -> None:
    if sys.platform != "win32":
        return

    vcpkg_root = os.environ.get("VCPKG_ROOT", r"C:\vcpkg")
    dll_dir = os.path.join(vcpkg_root, "installed", "x64-windows", "bin")

    if not os.path.isdir(dll_dir):
        return
    os.add_dll_directory(dll_dir)

_fix_windows_dll_search_path()


_QT_VALUE_OPTIONS = frozenset({
    "-platform", "-platformpluginpath", "-style", "-stylesheet", "-display",
    "-geometry", "-name", "-title", "-session", "-qmljsdebugger",
})


def split_qt_args(argv: list[str]) -> tuple[list[str], list[str]]:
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
                        help="address for opening from start with autocorreting: example.com -> https://example.com")
    parser.add_argument("--data-dir", metavar="DIR",
                        help="catalog for databases and logs")
    parser.add_argument("--debug", action="store_true", help="DEBUG mode with a lot of additional logs for debugging and finding some errors")
    parser.add_argument("--no-images", action="store_true",
                        help="don't parsing pictures (<img>): only download, NOT parsing or painting")
    parser.add_argument("--version", action="version", version=f"{APP_NAME} {APP_VERSION}")
    return parser


def parse_args(argv: list[str] | None = None) -> tuple[argparse.Namespace, list[str]]:
    ours, qt_args = split_qt_args(sys.argv[1:] if argv is None else list(argv))
    return build_arg_parser().parse_args(ours), qt_args



def default_data_dir(platform: str | None = None, environ=None, home: Path | str | None = None) -> Path:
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
    src = dst = None
    try:
        src = sqlite3.connect(str(source))
        dst = sqlite3.connect(str(target))
        src.backup(dst)
        return True
    except (sqlite3.Error, OSError) as exc:
        log.warning("Don't moved database %s: %s", source, exc)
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


_fault_file = None
_qt_message_handler = None  


def setup_logging(data_dir: Path, debug: bool = False) -> Path:
    log_path = data_dir / "chimera.log"
    handlers: list[logging.Handler] = [
        logging.handlers.RotatingFileHandler(log_path, maxBytes=1_000_000, backupCount=3, encoding="utf-8")
    ]
    if sys.stderr is not None:
        handlers.append(logging.StreamHandler(sys.stderr))
    formatter = logging.Formatter("%(asctime)s %(levelname)-8s %(name)s: %(message)s")
    root = logging.getLogger()
    for handler in list(root.handlers):
        root.removeHandler(handler)
    for handler in handlers:
        handler.setFormatter(formatter)
        root.addHandler(handler)
    root.setLevel(logging.DEBUG if debug else logging.INFO)
    logging.captureWarnings(True)
    return log_path


def install_crash_handlers(data_dir: Path) -> None:
    global _fault_file
    try:
        _fault_file = open(data_dir / "crash.log", "a", encoding="utf-8")
        faulthandler.enable(file=_fault_file, all_threads=True)
    except OSError as exc:
        log.warning("faulthandler don't enabled: %s", exc)

    def hook(exc_type, exc, tb) -> None:
        if issubclass(exc_type, KeyboardInterrupt):
            sys.__excepthook__(exc_type, exc, tb)
            return
        log.critical("Exception isn't processed:", exc_info=(exc_type, exc, tb))

    sys.excepthook = hook
    threading.excepthook = lambda args: hook(args.exc_type, args.exc_value, args.exc_traceback)

    def unraisable_hook(unraisable) -> None:
        log.error(
            "Ignored exception at %r%s",
            unraisable.object,
            f": {unraisable.err_msg}" if unraisable.err_msg else "",
            exc_info=(unraisable.exc_type, unraisable.exc_value, unraisable.exc_traceback),
        )

    sys.unraisablehook = unraisable_hook


def install_qt_message_handler() -> None:
    global _qt_message_handler
    try:
        from PySide6.QtCore import QtMsgType, qInstallMessageHandler
    except ImportError:
        return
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


_LOCAL_PACKAGES = ("js", "layout", "paint", "parser", "network", "history", "storage", "gui")


def import_error_hint(exc: ImportError) -> str:
    name = (getattr(exc, "name", None) or "").split(".")[0]
    if "DLL load failed" in str(exc):
        vcpkg = os.environ.get("VCPKG_ROOT", r"C:\vcpkg")
        return (f"Не найдена DLL, от которой зависит .pyd. Проверьте, что FreeType/HarfBuzz "
                f"установлены через vcpkg и что VCPKG_ROOT ({vcpkg}) совпадает с тем, что был "
                f"при сборке: DLL ищутся в <VCPKG_ROOT>\\installed\\x64-windows\\bin.")
    if name in ("js", "layout", "paint"):
        return "Cython extensions doesn't compiled or complied for other (maybe older or newer) version Python: python setup.py build_ext --inplace"
    if name and name not in _LOCAL_PACKAGES:
        return f"Don't installed Python package: pip install {name}"
    return "Make sure, your main.py executed from project directory and all subdirectories are in their places."


def _report_import_error(exc: ImportError, log_path: Path) -> int:
    log.error("Import failed: %s", exc, exc_info=True)
    print(f"{APP_NAME}: don't executed — {exc}\n  Hint: {import_error_hint(exc)}\n"
          f"  More info: {log_path}", file=sys.stderr)
    return 2


def main(argv: list[str] | None = None) -> int:
    for stream in (sys.stdout, sys.stderr): 
        if stream is not None and hasattr(stream, "reconfigure"):
            stream.reconfigure(errors="replace")

    args, qt_args = parse_args(argv) 
    data_dir = resolve_data_dir(args.data_dir)
    log_path = setup_logging(data_dir, args.debug)
    install_crash_handlers(data_dir)
    log.info("%s %s, Python %s, %s; databases: %s; logs: %s",
             APP_NAME, APP_VERSION, sys.version.split()[0], sys.platform, data_dir, log_path)

    if args.data_dir is None: 
        for line in migrate_legacy_databases(data_dir, [Path.cwd(), Path(__file__).resolve().parent]):
            log.info("Moved a copy of old database: %s", line)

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
    except Exception:  
        log.critical("App failed with error: ", exc_info=True)
        return 1
    return code if isinstance(code, int) else 0


if __name__ == "__main__":
    sys.exit(main())
