# chimerabrowser

Мой собственный браузер построен на Python 3.12.10 на Windows 10 x64 (с использованием Claude Sonnet 5.5 на моей собственной архитектуре, смотри ARCHITECTURE.md [пока что лишь на русском] с Cython для ускорения работы критических важных его частей. / My own browser built on Python 3.12.10 on Windows 10 x64 (with using Claude Sonnet 5 on my own architecture, credit: ARCHITECTURE.md [in Russian]) with Cython for acceleration critical parts in my browser.

Но есть одна загвоздка: QuickJS-NG будет подмодулем моего браузера для обертки QuickJS-NG на Cython [смотри QUICKJS_SUBMODULE.md {на русском}]. / But there's a catch: QuickJS-NG will be a submodule of my browser for the QuickJS-NG Cython wrapper [credit: QUICKJS_SUBMODULE.md {in Russian}].

Вот его требования для Windows: | Here his requirements for Windows:
```bash
pip install pycurl selectolax lxml tinycss2 cssselect pyside6 pillow cython==3.2.9 setuptools
```
и вот для Linux: | and here for Linux distros:
```bash
pip install pycurl selectolax lxml tinycss2 cssselect pyside6 pillow cython setuptools
```
