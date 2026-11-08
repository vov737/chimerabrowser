# Подключение QuickJS-NG как git submodule

Этот файл — самодостаточная инструкция для сессии, где будет писаться `js/`
(QuickJS-NG bridge + DOM Level 0/1/2, см. `ARCHITECTURE.md`). Все команды
ниже проверены вживую перед тем, как попасть в этот файл.

## Почему submodule, а не vendoring/pip-пакет

- **Не vendoring (копирование исходников в репо напрямую):** QuickJS-NG
  активно развивается (релизы каждые несколько недель), и copy-paste
  исходников означало бы вручную синхронизировать патчи безопасности и не
  видеть в `git log`, какая именно версия апстрима используется.
- **Не pip-пакет:** на PyPI нет официальных бинарных биндингов QuickJS-NG
  под нужным нам API (мы пишем свою Cython-обёртку в `js/engine.pyx`, а не
  используем чужой Python-wrapper) — нужны именно C-исходники для
  компиляции в `js/vendor/quickjs-ng/`, на которые Cython будет линковаться
  напрямую через `.pxd`-декларации.
- **Submodule** даёт: точную зафиксированную версию (commit pin) в
  `.gitmodules` + `git log`, независимое обновление без слияния истории
  двух проектов, и возможность собирать статическую библиотеку `qjs` из
  апстримного `CMakeLists.txt`/`Makefile` без модификации.

## Актуальная версия на момент написания

Последний релиз QuickJS-NG — **v0.16.2** (тег в репозитории, дата коммита
2026-08-20). Рекомендуется пинить submodule на конкретный тег, а не на
`master` — `master` может содержать breaking changes API между релизами,
которые сломают `js/engine.pyx` без предупреждения.

## Шаг 1 — инициализация submodule

Из корня репозитория Chimera (там же, где `ARCHITECTURE.md`):

```bash
git submodule add https://github.com/quickjs-ng/quickjs.git js/vendor/quickjs-ng
cd js/vendor/quickjs-ng
git checkout v0.16.1
cd ../../..
git add .gitmodules js/vendor/quickjs-ng
git commit -m "Add QuickJS-NG v0.16.1 as submodule"
```

`git submodule add` сам клонирует репозиторий и создаёт `.gitmodules` —
не нужно делать `git clone` отдельно. `git checkout v0.16.1` внутри
submodule переключает его на конкретный тег (detached HEAD — это нормально
и ожидаемо для submodule, а не баг).

## Шаг 2 — важный нюанс: вложенный submodule test262

QuickJS-NG сам содержит вложенный submodule `test262` (официальный набор
ECMAScript conformance-тестов от TC39), объявленный в его собственном
`.gitmodules` с `update = none`:

```
[submodule "test262"]
	path = test262
	url = https://github.com/tc39/test262
	shallow = true
	update = none
```

`update = none` означает, что стандартный `git submodule update --init
--recursive` **не** утянет `test262` автоматически — и это то поведение,
которое нужно: `test262` — это тесты самого QuickJS-NG (не нужны для сборки
браузерного движка), а репозиторий `tc39/test262` немаленький. Если когда-то
понадобится гонять их conformance-сьют для проверки — тогда отдельно:

```bash
cd js/vendor/quickjs-ng
git submodule update --init test262
```

Но для обычной сборки `qjs`-библиотеки этот шаг **пропускается**.

## Шаг 3 — клонирование Chimera с уже добавленным submodule (для других машин/CI)

Когда submodule уже закоммичен в Chimera, свежий клон репозитория его не
подтягивает автоматически — нужен один из двух путей:

```bash
# Вариант A: клонировать сразу с submodules
git clone --recurse-submodules <url-репозитория-chimera>

# Вариант B: если уже склонировали без --recurse-submodules
git submodule update --init js/vendor/quickjs-ng
```

Оба варианта НЕ утянут `test262` (см. Шаг 2) — это ожидаемо.

## Шаг 4 — что дальше нужно для Cython-обёртки

`js/vendor/quickjs-ng/` после инициализации содержит (среди прочего):

```
js/vendor/quickjs-ng/
├── quickjs.h          # публичный C API — от него будет писаться js/engine.pxd
├── quickjs.c
├── quickjs-libc.h      # РАСШИРЕННОЕ API (файлы, os, консоль) — см. предупреждение ниже
├── quickjs-libc.c
├── cutils.h / cutils.c
├── libregexp.h / .c
├── libunicode.h / .c
├── CMakeLists.txt      # содержит отдельные таргеты qjs (ядро) и qjs-libc (расширенное API)
└── Makefile             # альтернатива CMake, если Cython-сборка пойдёт через distutils/setuptools напрямую
```

**Важно для безопасности будущей Cython-обёртки:** `CMakeLists.txt`
компилирует `qjs` (ядро интерпретатора) и `qjs-libc` (файловый
ввод-вывод, `std`/`os` модули JS) как **раздельные** таргеты — `qjs-libc`
линкуется отдельно и не входит в `qjs` по умолчанию. Для `js/engine.pyx`
в браузерном движке нужно линковаться **только** с `qjs`, НЕ с `qjs-libc` —
JS-код со страницы не должен иметь доступ к файловой системе/процессам
хост-машины через `std.open()`/`os.exec()` и подобные функции, которые
предоставляет именно `quickjs-libc`, а не ядро `quickjs.c`. Это будет
явно зафиксировано в `js/engine.pxd`/`setup.py` в соответствующей сессии.

## Шаг 5 — обновление до новой версии в будущем

```bash
cd js/vendor/quickjs-ng
git fetch --tags
git checkout v0.X.Y   # новая целевая версия
cd ../../..
git add js/vendor/quickjs-ng
git commit -m "Bump QuickJS-NG to v0.X.Y"
```

Перед обновлением стоит свериться с `js/vendor/quickjs-ng/Changelog.md` на
breaking changes в публичном C API (`quickjs.h`) — сигнатуры, на которые
опирается `js/engine.pxd`, могут поменяться между минорными версиями (проект
пока не достиг v1.0, API не заморожен по SemVer).

## Проверка после инициализации

```bash
cd js/vendor/quickjs-ng
git describe --tags        # должно показать v0.16.1 (или актуальную запиненную версию)
ls quickjs.h                # публичный API, ~1460 строк на v0.16.1
du -sh .                    # ~5 МБ без test262
```
