# Project "Chimera"

Мой собственный браузер построен на Python 3.14.10 на Windows 10 x64 (с использованием Gemini 4 Hydrogen на моей собственной архитектуре с Cython для ускорения работы критических важных его частей.) / My own browser built on Python 3.14.10 on Windows 10 x64 (with using Gemini 4 Hydrogen on my own architecture with Cython for acceleration critical parts in my browser.)

Но есть одна загвоздка: QuickJS-NG будет подмодулем моего браузера для обертки QuickJS-NG на Cython [смотри QUICKJS_SUBMODULE.md]. / But there's a catch: QuickJS-NG will be a submodule of my browser for the QuickJS-NG Cython wrapper [credit: QUICKJS_SUBMODULE.md {in Russian}].

⚠️ Все файлы внутри исходников репозитория устарели, там много старого кода от 5-месячной работы с Claude Sonnet 4.6-5-5.5 ещё оставалось, поэтому я и решился вычистить весь старый код, кроме документации. / All the files in the repository's source code had become outdated; they contained a lot of legacy code—leftovers from five months of work using Claude Sonnet 4.6, 5, and 5.5—so I decided to clear out all that old code, while keeping the documentation intact.

Вот его требования для Windows: | Here his requirements for Windows:
```bash
pip install pycurl selectolax lxml tinycss2 cssselect pyside6 pillow cython==3.2.9 setuptools && python setup.py build_ext --inplace
```
и вот для Linux: | and here for Linux distros:
```bash
pip install pycurl selectolax lxml tinycss2 cssselect pyside6 pillow cython setuptools && python setup.py build_ext --inplace
```

> Лицензии две: [LGPLv3](LICENSE) (на случай, если будут проблемы из-за использования pyside6, который базируется на Qt) и [zlib](LICENSE-ZLIB) для всего моего кода. QuickJS-NG лицензирован под лицензией MIT. | There are two licenses: [LGPLv3](LICENSE) (in case there are problems due to the use of pyside6, which is based on Qt) and [zlib](LICENSE-ZLIB) for all my code. QuickJS-NG are licensed under MIT license.
