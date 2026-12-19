# Project "Chimera"

Мой собственный браузер построен на Python 3.14.10 на Windows 10 x64 (с использованием Gemini 4 Hydrogen на моей собственной архитектуре с Cython для ускорения работы критических важных его частей.) / My own browser built on Python 3.14.10 on Windows 10 x64 (with using Gemini 4 Hydrogen on my own architecture with Cython for acceleration critical parts in my browser.)

Но есть одна загвоздка: QuickJS-NG будет подмодулем моего браузера для обертки QuickJS-NG на Cython [смотри QUICKJS_SUBMODULE.md]. / But there's a catch: QuickJS-NG will be a submodule of my browser for the QuickJS-NG Cython wrapper [credit: QUICKJS_SUBMODULE.md {in Russian}].

⚠️ Все файлы внутри исходников репозитория устарели, там много старого кода от 5-месячной работы с Claude Sonnet 4.6-5-5.5 ещё оставалось, поэтому я и решился вычистить весь старый код, кроме документации. / All the files in the repository's source code had become outdated; they contained a lot of legacy code—leftovers from five months of work using Claude Sonnet 4.6, 5, and 5.5—so I decided to clear out all that old code, while keeping the documentation intact.

Вот его требования для Windows: | Here his requirements for Windows:
```bash
pip install pycurl selectolax lxml tinycss2 cssselect pyside6 pillow cython==3.2.9 setuptools publicsuffixlist && python setup.py build_ext --inplace
```
и вот для Linux: | and here for Linux distros:
```bash
pip install pycurl selectolax lxml tinycss2 cssselect pyside6 pillow cython setuptools publicsuffixlist && python setup.py build_ext --inplace
```

> Лицензии две: [LGPLv3](LICENSE) (на случай, если будут проблемы из-за использования pyside6, который базируется на Qt) и [zlib](LICENSE-ZLIB) для всего моего кода. QuickJS-NG лицензирован под лицензией MIT. | There are two licenses: [LGPLv3](LICENSE) (in case there are problems due to the use of pyside6, which is based on Qt) and [zlib](LICENSE-ZLIB) for all my code. QuickJS-NG are licensed under MIT license.
>> Иногда я могу задержаться с выпуском релизов моего браузера, у меня иногда есть на это время, а иногда его нет от слова совсем. Я очень хочу сделать свой крутой браузер и у меня есть мечта про конкуренцию с Firefox/Safari/Chrome/Ladybird и меня это очень мотивирует идти дальше в ногу со временем. | Sometimes I might fall behind on releasing updates for my browser; there are times when I have the time for it, and other times when I have absolutely none at all. I’m really keen on building a fantastic browser, and I dream of competing with the likes of Firefox, Safari, Chrome, and Ladybird and this really motivates me to keep moving forward and stay in step with the times.

TODO:
- [ ] Доделать Cython-часть обёртки над QuickJS-NG и избавиться позже от `js/webapi.py`
  > Finish the Cython portion of the wrapper for QuickJS-NG, and later remove `js/webapi.py`
  
- [ ] Достроить систему расширений на Manifest V2 (MV2) и усиливать её безопасность
    > Finish building Manifest V2 extension system and strengthen their safety

- [ ] Сделать крупные изменения в GUI и DevTools
     > Made significant changes in GUI and DevTools
     >> Там лишь отображение псевдо-DOM, потребления памяти у QuickJS-NG, запросов по сети и их кукисов, информация внутри IndexedDB/localStorage-sessionStorage и в целом HTML-код сайта | It displays a representation of the pseudo-DOM, QuickJS-NG memory usage, network requests and their associated cookies, data stored within IndexedDB/localStorage/sessionStorage, and the site's HTML code in general.

- [x] Продолжать работу над браузером :)
  > Continuing to work on my browser :)
