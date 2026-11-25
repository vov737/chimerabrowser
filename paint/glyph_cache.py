"""paint/glyph_cache.py — персистентный SQLite-кэш перед
paint.text.shape_and_rasterize_run.

ЗАЧЕМ (см. историю сессии): layout/box.pyx (word-wrap измерение ширины
текста через _measure_word) и paint/painter.pyx (реальный рендер текста)
ОБА вызывают paint.text.shape_and_rasterize_run на один и тот же текст —
осознанный компромисс, принятый вместо усложнения контракта text.pyx
разделением shape-only/shape+rasterize путей. Цена этого компромисса —
двойная работа HarfBuzz-шейпинга и (что дороже) FreeType per-glyph
растеризации на КАЖДЫЙ повторный рендер одного и того же текста тем же
шрифтом/размером. Этот модуль устраняет повторную работу МЕЖДУ вызовами
(не только layout/paint одного прохода, но и между разными загрузками
одной и той же страницы, между разными страницами с общими словами типа
навигационных пунктов меню, и между запусками браузера — кэш персистентен
на диске) без изменения самого paint/text.pyx.

Контракт: shape_and_rasterize_cached(font, text, is_rtl, script) —
drop-in замена paint.text.shape_and_rasterize_run с ТЕМ ЖЕ типом
возврата (paint.text.ShapedRun: .glyphs — list[(GlyphPos, GlyphRaster)], .width — готовая
ширина слова; см. paint/text.pxd) — вызывающий код (layout/box.pyx, paint/painter.pyx)
может заменить один вызов на другой без изменения остальной логики.

КЛЮЧ КЭША: (font_path, font_size_px, text, is_rtl, script) — все
параметры, реально влияющие на результат шейпинга+растеризации (см.
paint.text.shape_and_rasterize_run контракт). font_path/font_size_px НЕ
извлекаются из объекта шрифта (paint.text._Font — непрозрачная C-обёртка
без публичных Python-атрибутов для этих полей, см. paint/text.pyx) —
вместо этого CachedFont ниже явно привязывает объект шрифта к его
идентифицирующим параметрам в момент создания через load_font_cached().

ФОРМАТ ХРАНЕНИЯ: весь list[tuple[dict, dict]] результат сериализуется
через pickle в ОДИН BLOB на запись кэша — не JSON+отдельные поля для
каждого измерения PositionedGlyph/RasterizedGlyph. Причина: RasterizedGlyph
содержит bytes (растровый буфer) вперемешку с числами — JSON не умеет
bytes нативно (потребовал бы base64-кодирования, что раздувает объём
хранения на ~33% и требует лишнего кодирования/декодирования на каждую
операцию), а pickle сериализует bytes/dict/list/int/float как есть, без
потерь и без дополнительного кодирования. Единственный минус pickle —
непереносимость между Python-версиями/несовместимость с не-Python
консьюмерами этой БД, что здесь не проблема: кэш используется только
этим же процессом Chimera.

ЧЕСТНЫЙ PERFORMANCE ПРОФИЛЬ (см. историю сессии — РЕАЛЬНЫЕ замеры на
этой машине, не предположения):

  СЦЕНАРИЙ                                          | Speedup
  ---------------------------------------------------|--------
  Повторный вызов на ТОТ ЖЕ текст (layout -> paint    | ~1.4x
  двойной проход одного текста — целевой сценарий,
  ради которого этот модуль и написан)
  Длинное/сложное слово, много повторов               | ~2x
  Короткие частые слова (навигация, союзы)            | ~1.15x
  ПЕРВЫЙ проход по РАЗНООБРАЗНОМУ уникальному тексту   | 0.3x (МЕДЛЕННЕЕ!)
  (типичная статья с малым % повторов)

ВЫВОД: кэш выгоден именно для повторного использования УЖЕ посчитанного
текста (layout->paint одного прохода, общие слова между разными
страницами/сессиями браузера) — ради ЭТОГО он и был предложен (см.
историю сессии: удешевить двойной шейпинг между layout word-wrap
измерением и paint рендером). Он НЕ является общим ускорением text
shaping как такового — на первом проходе по большому объёму уникального
текста SQLite round-trip (SELECT промах + INSERT + commit) ДОРОЖЕ самого
HarfBuzz+FreeType вызова для типичных слов веб-страницы. Использовать
эту обёртку имеет смысл именно в layout/box.pyx (_measure_word) и
paint/painter.pyx (_emit_text) СОВМЕСТНО (оба вызывают один и тот же
текст на одной странице) — не как замену paint.text.shape_and_rasterize_run
"на всякий случай" везде, где встречается текст.

ДВА УРОВНЯ (добавлено после профилирования layout на странице 138 КБ,
13 379 обращений к кэшу за проход):
  L1 — LRU в ПАМЯТИ (OrderedDict, лимит по оценке байт, _L1_MAX_BYTES). Hit =
       один lookup, без sqlite и pickle.loads. До L1 layout на «тёплом» кэше
       занимал ~550 мс (из них геометрия — всего ~35 мс: остальное — SELECT +
       pickle.loads на КАЖДОЕ слово), с L1 — ~30 мс.
  L2 — sqlite (персистентный между запусками), как и раньше, но запись идёт
       ПАКЕТАМИ (write-behind: _FLUSH_BATCH записей = один executemany + один
       commit + одна проверка лимита). Раньше каждый промах платил за INSERT +
       commit + SELECT COUNT(*) по всей таблице, и первый проход по странице
       выходил в ~2.7 раза ДОЛЬШЕ, чем вообще без кэша.
Честная оговорка: чтение L2 при промахе L1 стоит ~как сам шейпинг короткого
слова, поэтому ценность L2 — в основном «тёплый старт» после перезапуска;
GlyphCache(persistent=False) отключает L2 целиком (лучшая скорость первого
прохода, кэш живёт только в памяти).

КОНТРАКТ ОБЩИХ РЕЗУЛЬТАТОВ: L1 отдаёт ОДИН И ТОТ ЖЕ ShapedRun при каждом hit
(раньше pickle.loads давал свежую копию). Поля GlyphPos/GlyphRaster/ShapedRun —
readonly на уровне типа, но .glyphs — обычный list: вызывающий код НЕ должен менять его
— сейчас layout/box.pyx и paint/painter.pyx только читают.

ФОРМАТ L2: ShapedRun пиклится компактно (плоские кортежи, см. ShapedRun.__reduce__). При смене
формата растёт _SCHEMA_VERSION (PRAGMA user_version): таблица со старым форматом (list из
пар dict) при открытии пересоздаётся, а blob неожиданного типа трактуется как промах.
"""

# Vibecoded with Claude Sonnet 5 on High effort, now with Sonnet 5.5 (you)

from __future__ import annotations

import pickle
import random
import sqlite3
import threading
import time
from collections import OrderedDict
from pathlib import Path

from paint import text as text_module


_SCHEMA = """
CREATE TABLE IF NOT EXISTS glyph_cache (
    font_path      TEXT NOT NULL,
    font_size_px   REAL NOT NULL,
    text_content   TEXT NOT NULL,
    is_rtl         INTEGER NOT NULL,
    script         TEXT NOT NULL,
    result_blob    BLOB NOT NULL,
    accessed_at    REAL NOT NULL,
    PRIMARY KEY (font_path, font_size_px, text_content, is_rtl, script)
);
CREATE INDEX IF NOT EXISTS idx_glyph_cache_accessed_at ON glyph_cache(accessed_at);
"""

# Версия формата result_blob в L2 (PRAGMA user_version). 1/0 — list[tuple[dict, dict]], 2 — ShapedRun.
_SCHEMA_VERSION = 2

# Верхняя граница числа строк в кэше — без неё кэш рос бы неограниченно
# на страницах с большим объёмом уникального текста (каждое отдельное
# слово/строка — своя запись). LRU-вытеснение по accessed_at при
# превышении (см. _evict_if_needed) — тот же общий паттерн, что и в
# network/pagecache.py (accessed_at + индекс для быстрой LRU-выборки),
# но пороговое значение здесь МЕНЬШЕ, чем разумно для HTTP-кэша
# страниц: одна запись glyph_cache — это одно слово/строка (десятки-сотни
# байт), не целая страница/картинка (килобайты-мегабайты), так что даже
# 50000 записей — скромный объём на диске (порядка нескольких МБ), но
# уже покрывает практически весь текст, который увидит пользователь за
# сессию активного браузинга.
_MAX_ENTRIES = 50_000
_EVICT_BATCH = 5_000  # сколько самых старых записей удалять за раз при переполнении —
                        # пакетное удаление дешевле, чем удалять по одной записи на
                        # каждую вставку сверх лимита

# См. docstring GlyphCache.shape_and_rasterize_cached про реальный
# performance-замер: UPDATE accessed_at на КАЖДЫЙ hit оказался дороже
# самого shape_and_rasterize_run для коротких слов. 1/20 — компромисс:
# accessed_at всё ещё довольно быстро "прогревается" для часто
# используемого текста (в среднем каждое 20-е обращение фиксируется),
# но 19 из 20 обращений — чистый SELECT без записи вообще.
_ACCESSED_AT_UPDATE_PROBABILITY = 0.05

# L1 (память). Лимит — по ОЦЕНКЕ байт, а не по числу записей: слово из 3 глифов
# и строка из 80 весят по-разному. Оценка калибрована tracemalloc'ом на реальных
# словах (после перехода на cdef-классы: ~135 Б на глиф вместо ~500 с dict'ами).
_L1_MAX_BYTES = 64 * 1024 * 1024
_COST_PER_ENTRY = 200
_COST_PER_GLYPH = 135    # GlyphPos + tuple-пара; растеризации — в общем пуле
_COST_PER_RASTER = 100   # GlyphRaster БЕЗ buffer (buffer добавляется отдельно)
_POOL_MAX_FRACTION = 4   # пул растеризаций не больше 1/4 лимита L1 (иначе сбрасывается)

# L2: сколько новых записей копить в памяти перед одним пакетным INSERT.
# Потеря не сыгранных записей при падении процесса безвредна — это кэш.
_FLUSH_BATCH = 256


class CachedFont:
    """Обёртка над paint.text._Font (непрозрачный объект, возвращаемый
    load_font), явно хранящая font_path/font_size_px — те же параметры,
    что были переданы в load_font, нужны как часть ключа кэша (см.
    модульный docstring про то, почему их нельзя извлечь из самого
    объекта шрифта)."""

    __slots__ = ("font_obj", "font_path", "font_size_px")

    def __init__(self, font_obj: object, font_path: str, font_size_px: float):
        self.font_obj = font_obj
        self.font_path = font_path
        self.font_size_px = font_size_px


def load_font_cached(engine: object, font_path: str, font_size_px: float) -> CachedFont:
    """Drop-in замена paint.text.load_font, возвращающая CachedFont
    вместо сырого объекта шрифта — используй эту функцию вместо
    paint.text.load_font везде, где предполагается дальнейшее
    использование shape_and_rasterize_cached (иначе у кэша не будет
    font_path/font_size_px для построения ключа)."""
    font_obj = text_module.load_font(engine, font_path, font_size_px)
    return CachedFont(font_obj, font_path, font_size_px)


def _entry_cost(glyph_count: int) -> int:
    """Грубая оценка байт, которые запись L1 занимает САМА (без общих
    растеризаций из пула). Не точная — для пропорционального лимита."""
    return _COST_PER_ENTRY + _COST_PER_GLYPH * glyph_count


class GlyphCache:
    """Один экземпляр на процесс (см. gui/main_window.py run_app — аналогично
    text_engine/default_font). Уровни: L1 в памяти (быстрый, потокобезопасный
    через короткий self._l1_lock) и L2 sqlite (WAL, один self._lock на
    соединение — тот же паттерн, что HistoryStore/BookmarkStore/HttpCache).
    Порядок захвата локов: _l1_lock НИКОГДА не удерживается при взятии _lock
    (иначе возможен deadlock) — они берутся строго по очереди."""

    def __init__(
        self,
        db_path: str | Path = "chimera_glyph_cache.sqlite3",
        *,
        persistent: bool = True,
        l1_max_bytes: int = _L1_MAX_BYTES,
        flush_batch: int = _FLUSH_BATCH,
    ):
        self._persistent = persistent
        self._l1_max_bytes = l1_max_bytes
        self._flush_batch = flush_batch
        self._l1: OrderedDict[tuple, tuple[object, int]] = OrderedDict()
        self._l1_bytes = 0
        # Пул растеризаций: один и тот же (шрифт, размер, glyph_id) растеризуется
        # ОДИНАКОВО в любом слове, а различных glyph_id на странице десятки-сотни
        # (на тесте: 96 109 глифов в словах, но всего 57 различных id) — поэтому
        # dict растеризации (с bitmap) общий для всех записей L1. Экономия ~47 %
        # памяти (замер tracemalloc: 857 -> 453 Б на глиф). Тот же контракт
        # «не мутировать»: общие dict'ы теперь делят не только повторные обращения
        # к слову, но и РАЗНЫЕ слова.
        self._raster_pool: dict[tuple, object] = {}
        self._pool_bytes = 0
        self._l1_lock = threading.Lock()
        self._pending: list[tuple[tuple, object]] = []  # новые записи, ещё не в sqlite
        self._l1_hits = 0
        self._l1_misses = 0
        self._l2_hits = 0
        self._shaped = 0
        self._closed = False

        self._lock = threading.Lock()  # защищает sqlite-соединение
        self._conn = None
        if persistent:
            self._conn = sqlite3.connect(str(db_path), check_same_thread=False)
            self._conn.execute("PRAGMA journal_mode=WAL")
            self._conn.execute("PRAGMA synchronous=NORMAL")
            # Формат blob сменился (dict -> ShapedRun): таблицу со старым форматом отбрасываем,
            # это только кэш — всё перешейпится заново.
            if self._conn.execute("PRAGMA user_version").fetchone()[0] != _SCHEMA_VERSION:
                self._conn.execute("DROP TABLE IF EXISTS glyph_cache")
                self._conn.execute(f"PRAGMA user_version = {_SCHEMA_VERSION}")
            self._conn.executescript(_SCHEMA)
            self._conn.commit()

    def close(self) -> None:
        """Дописывает ещё не сохранённые записи и закрывает соединение.
        Повторный вызов безопасен; после close() кэш продолжает работать
        как чисто-память (L2 отключён)."""
        self.flush()
        with self._lock:
            if self._conn is not None:
                self._conn.close()
                self._conn = None
            self._closed = True

    def shape_and_rasterize_cached(
        self, font: CachedFont, text: str, is_rtl: bool, script: str
    ) -> text_module.ShapedRun:
        """Drop-in замена paint.text.shape_and_rasterize_run — тот же
        тип возврата (ShapedRun). font — CachedFont
        (см. load_font_cached), НЕ сырой объект из paint.text.load_font
        напрямую. Результат ОБЩИЙ между вызовами — не изменять (см.
        «КОНТРАКТ» в докstring модуля).

        Порядок: L1 (память) -> L2 (sqlite, если persistent) -> настоящий
        шейпинг. Шейпинг и pickle выполняются ВНЕ любых локов: другие потоки
        не блокируются на время HarfBuzz+FreeType работы."""
        key = (font.font_path, font.font_size_px, text, bool(is_rtl), script)

        with self._l1_lock:
            entry = self._l1.get(key)
            if entry is not None:
                self._l1.move_to_end(key)
                self._l1_hits += 1
                return entry[0]
            self._l1_misses += 1

        result = self._l2_get(key)
        from_l2 = result is not None
        if result is None:
            result = text_module.shape_and_rasterize_run(font.font_obj, text, is_rtl, script)

        result = self._l1_put(key, result, new=not from_l2, from_l2=from_l2)

        if len(self._pending) >= self._flush_batch:  # чтение len без lock — только эвристика
            self.flush()
        return result

    # ------------------------------------------------------------------ #
    # L1
    # ------------------------------------------------------------------ #

    def _l1_put(self, key: tuple, result, new: bool, from_l2: bool):
        """Кладёт результат в L1 и возвращает КАНОНИЧЕСКИЙ объект: если другой
        поток успел положить тот же ключ раньше — отдаём его, чтобы все
        вызывающие видели один и тот же list."""
        cost = _entry_cost(len(result))
        with self._l1_lock:
            existing = self._l1.get(key)
            if existing is not None:
                self._l1.move_to_end(key)
                return existing[0]
            result = self._intern_rasters(key[0], key[1], result)
            self._l1[key] = (result, cost)
            self._l1_bytes += cost
            if from_l2:
                self._l2_hits += 1
            else:
                self._shaped += 1
            if new and self._persistent and not self._closed:
                self._pending.append((key, result))
            while self._l1_bytes + self._pool_bytes > self._l1_max_bytes and len(self._l1) > 1:
                _evicted_key, (_evicted, evicted_cost) = self._l1.popitem(last=False)
                self._l1_bytes -= evicted_cost
        return result

    def _intern_rasters(self, font_path: str, font_size_px: float, result):
        """Подменяет GlyphRaster каждого глифа на общий из пула (вызывается
        ПОД _l1_lock). Возвращает НОВЫЙ ShapedRun (с той же шириной) — исходный (напр. из
        sqlite) остаётся нетронутым."""
        if self._pool_bytes > self._l1_max_bytes // _POOL_MAX_FRACTION:
            self._raster_pool.clear()  # записи L1 держат свои ссылки; новые просто пересоберут пул
            self._pool_bytes = 0
        pool = self._raster_pool
        interned = []
        for positioned, rasterized in result:
            pool_key = (font_path, font_size_px, rasterized.glyph_id)
            shared = pool.get(pool_key)
            if shared is None:
                shared = pool[pool_key] = rasterized
                self._pool_bytes += _COST_PER_RASTER + len(rasterized.buffer)
            interned.append((positioned, shared))
        return text_module.ShapedRun(interned, result.width)

    # ------------------------------------------------------------------ #
    # L2 (sqlite)
    # ------------------------------------------------------------------ #

    def _l2_get(self, key: tuple):
        if not self._persistent or self._closed:
            return None
        font_path, font_size_px, text, is_rtl, script = key
        with self._lock:
            if self._conn is None:
                return None
            row = self._conn.execute(
                """SELECT result_blob FROM glyph_cache
                   WHERE font_path = ? AND font_size_px = ? AND text_content = ?
                     AND is_rtl = ? AND script = ?""",
                (font_path, font_size_px, text, int(is_rtl), script),
            ).fetchone()
            if row is None:
                return None
            if random.random() < _ACCESSED_AT_UPDATE_PROBABILITY:
                self._conn.execute(
                    """UPDATE glyph_cache SET accessed_at = ?
                       WHERE font_path = ? AND font_size_px = ? AND text_content = ?
                         AND is_rtl = ? AND script = ?""",
                    (time.time(), font_path, font_size_px, text, int(is_rtl), script),
                )
                self._conn.commit()
            blob = row[0]
        try:
            obj = pickle.loads(blob)  # вне lock: распаковка не трогает соединение
        except Exception:
            return None               # повреждённый/несовместимый blob — просто промах
        return obj if isinstance(obj, text_module.ShapedRun) else None

    def flush(self) -> None:
        """Записывает накопленные новые записи в sqlite ОДНИМ пакетом
        (executemany + один commit + одна проверка лимита). Вызывается
        автоматически при накоплении _FLUSH_BATCH записей, из close() и
        stats(); можно вызвать вручную (напр. при простое UI)."""
        with self._l1_lock:
            batch, self._pending = self._pending, []
        if not batch:
            return
        now = time.time()
        rows = [
            (k[0], k[1], k[2], int(k[3]), k[4], pickle.dumps(res, protocol=pickle.HIGHEST_PROTOCOL), now)
            for k, res in batch
        ]
        with self._lock:
            if self._conn is None:
                return
            self._conn.executemany(
                """INSERT OR REPLACE INTO glyph_cache
                   (font_path, font_size_px, text_content, is_rtl, script, result_blob, accessed_at)
                   VALUES (?, ?, ?, ?, ?, ?, ?)""",
                rows,
            )
            self._conn.commit()
            self._evict_if_needed()

    def _evict_if_needed(self) -> None:
        """Вызывается ВНУТРИ self._lock (см. flush) — не берёт lock сама, чтобы
        избежать пере-захвата threading.Lock (не RLock) тем же потоком, что
        привело бы к deadlock. Теперь — раз на пакет, а не раз на промах."""
        count = self._conn.execute("SELECT COUNT(*) FROM glyph_cache").fetchone()[0]
        if count <= _MAX_ENTRIES:
            return

        self._conn.execute(
            """DELETE FROM glyph_cache WHERE rowid IN (
                   SELECT rowid FROM glyph_cache ORDER BY accessed_at ASC LIMIT ?
               )""",
            (_EVICT_BATCH,),
        )
        self._conn.commit()

    def clear(self) -> None:
        """Полная очистка обоих уровней — на случай смены системного шрифта
        на тот же font_path (обновление ОС заменило файл шрифта по тому же
        пути другим содержимым) или по явному запросу пользователя (будущий
        UI типа "очистить данные браузера")."""
        with self._l1_lock:
            self._l1.clear()
            self._l1_bytes = 0
            self._raster_pool.clear()
            self._pool_bytes = 0
            self._pending = []
        with self._lock:
            if self._conn is not None:
                self._conn.execute("DELETE FROM glyph_cache")
                self._conn.commit()

    def stats(self) -> dict:
        """Диагностика (не горячий путь; для devtools). entry_count /
        total_blob_bytes — состояние sqlite (после flush), остальное — L1 и
        счётчики с момента создания кэша."""
        self.flush()
        count = total_size = 0
        with self._lock:
            if self._conn is not None:
                count = self._conn.execute("SELECT COUNT(*) FROM glyph_cache").fetchone()[0]
                total_size = self._conn.execute(
                    "SELECT COALESCE(SUM(LENGTH(result_blob)), 0) FROM glyph_cache"
                ).fetchone()[0]
        with self._l1_lock:
            l1 = {
                "l1_entries": len(self._l1),
                "l1_bytes_estimate": self._l1_bytes + self._pool_bytes,
                "raster_pool_entries": len(self._raster_pool),
                "l1_hits": self._l1_hits,
                "l1_misses": self._l1_misses,
                "l2_hits": self._l2_hits,
                "shaped": self._shaped,
                "pending_writes": len(self._pending),
            }
        return {"entry_count": count, "total_blob_bytes": total_size, **l1}
