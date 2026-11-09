# chimerabrowser

Мой собственный браузер построен на Python 3.12.10 на Windows 10 x64 (с использованием Claude Sonnet 5.5 на моей собственной архитектуре, смотри ARCHITECTURE.md [на русском] и ARCHITECTURE_eng.md [на английском]) с Cython для ускорения работы критических важных его частей. / My own browser built on Python 3.12.10 on Windows 10 x64 (with using Claude Sonnet 5 on my own architecture, credit: ARCHITECTURE.md [in Russian] and ARCHITECTURE_eng.md [in English]) with Cython for acceleration critical parts in my browser.

Но есть одна загвоздка: QuickJS-NG будет подмодулем моего браузера для обертки QuickJS-NG на Cython [смотри QUICKJS_SUBMODULE.md {на русском} и QUICKJS_SUBMODULE_eng.md {на английском}]. / But there's a catch: QuickJS-NG will be a submodule of my browser for the QuickJS-NG Cython wrapper [credit: QUICKJS_SUBMODULE.md {in Russian} and QUICKJS_SUBMODULE_eng.md {in English}].

Вот его требования: | Here his requirements:
```bash
pip install pycurl selectolax lxml tinycss2 cssselect pyside6 cython==3.2.9 setuptools
```
