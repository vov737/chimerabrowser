"""
parser/pykatex.py — рендер математических формул (LaTeX) через pykatex.

Контракт модуля (см. ARCHITECTURE.md): вход — сырая LaTeX-строка формулы
(извлечённая вызывающим кодом из <script type="math/tex">, $...$/$$...$$
разметки или MathML-совместимых источников), выход — готовый HTML+MathML
фрагмент. Этот фрагмент дальше проходит через ОБЫЧНЫЙ html.py/css.py
пайплайн: pykatex генерирует стандартную HTML-разметку (<span class="katex">
...) со своими CSS-классами, поэтому formula rendering не требует отдельного
render-пути в painter — она просто ещё один под-DOM-фрагмент, который
парсится как обычный HTML и стилизуется через KaTeX CSS (см. note ниже про
katex.min.css).

Важное ограничение текущей версии pykatex (0.1.1, единственная на PyPI на
момент написания): нет поддержки kwarg `macros` (в отличие от JS KaTeX API,
где custom-макросы — обычная опция). Если странице нужны кастомные макросы
(newcommand-подобные сокращения), их нужно будет либо развернуть текстовой
подстановкой ДО вызова render_formula, либо дождаться версии pykatex с
поддержкой macros — оставлено как заметка на будущее, не блокирует текущую
функциональность.

katex.min.css: KaTeX формулы требуют СВОЙ CSS-файл с шрифтами (KaTeX_*)
для корректного отображения — сгенерированный render_formula HTML ссылается
на CSS-классы вроде .katex, .katex-html и т.д., но сам этот CSS не
встроен в вывод pykatex. Этот CSS должен быть один раз загружен как
обычный stylesheet страницы (через network + parser/css.py) — модуль
предоставляет KATEX_CSS_CDN_URL как готовый URL на случай, если страница
сама не подключила его, но НЕ загружает его самостоятельно (parser не
резолвит сетевые ресурсы сам, см. ARCHITECTURE.md).
"""

# Vibecoded with Claude Sonnet 5 on High effort, now with Sonnet 5.5 (you)

from __future__ import annotations

from typing import Literal, NamedTuple

import pykatex


# CDN с официальным KaTeX CSS+шрифтами — используется только как fallback-URL,
# который вызывающий код может догрузить через network, если ни один
# stylesheet страницы не содержит .katex стилей. Сам parser ничего не грузит.
KATEX_CSS_CDN_URL = "https://cdn.jsdelivr.net/npm/katex@latest/dist/katex.css"

OutputFormat = Literal["html", "mathml", "htmlAndMathml"]
StrictMode = Literal["error", "warn", "ignore"]

_OUTPUT_MAP = {
    "html": pykatex.OUTPUT_HTML,
    "mathml": pykatex.OUTPUT_MATHML,
    "htmlAndMathml": pykatex.OUTPUT_HTML_AND_MATHML,
}
_STRICT_MAP = {
    "error": pykatex.STRICT_ERROR,
    "warn": pykatex.STRICT_WARN,
    "ignore": pykatex.STRICT_IGNORE,
}


class FormulaRenderResult(NamedTuple):
    html: str            # готовый HTML/MathML фрагмент для встраивания в DOM
    ok: bool              # False, если формула содержала ошибку (см. error)
    error: str | None     # текст ошибки LaTeX, если ok=False; None иначе


def render_formula(
    latex: str,
    *,
    display_mode: bool = False,
    output: OutputFormat = "htmlAndMathml",
    strict: StrictMode = "warn",
) -> FormulaRenderResult:
    """
    display_mode=True  -> формула рендерится как блочная, крупная, по центру
                           (аналог $$...$$ / \\[...\\])
    display_mode=False -> формула рендерится инлайново, в размер текста
                           (аналог $...$ / \\(...\\))

    output="htmlAndMathml" по умолчанию — даёт одновременно HTML+CSS-вёрстку
    (для painter) И MathML (для screen reader/accessibility и для
    возможности выделения-копирования формулы как текста, что HTML-only
    вывод KaTeX не поддерживает).

    strict="warn" по умолчанию (не "error"): некоторые формулы используют
    LaTeX-конструкции, которые технически не строгий TeX, но повсеместно
    встречаются в реальном вебе (напр. юникод-символы напрямую в формуле
    вместо \\text{}) — strict="error" бросал бы исключение на такой ввод,
    что для браузерного рендерера означало бы "белый экран" там, где
    настоящий браузер с MathJax/KaTeX просто показал бы формулу с warning
    в консоли. strict="warn" ближе к реальному поведению браузеров.

    Никогда не бросает исключение наружу: синтаксически некорректный LaTeX
    (undefined control sequence и т.п.) — это данные со страницы, не баг
    вызывающего кода, поэтому обрабатывается как обычный ok=False результат,
    а не как exception, который вызывающему коду пришлось бы try/except'ить
    на каждый вызов.
    """
    if not latex.strip():
        return FormulaRenderResult(html="", ok=True, error=None)

    try:
        html = pykatex.renderToString(
            latex,
            displayMode=display_mode,
            output=_OUTPUT_MAP[output],
            strict=_STRICT_MAP[strict],
            throwOnError=True,
        )
        return FormulaRenderResult(html=html, ok=True, error=None)
    except pykatex.ParseError as exc:
        # throwOnError=False дал бы встроенный в HTML красный текст ошибки
        # (mathcolor="#cc0000") вместо исключения — сознательно НЕ используем
        # этот режим здесь: вызывающий код (painter) может захотеть показать
        # ошибку иначе (напр. тултип с полным текстом ошибки при наведении),
        # а не обязательно красным текстом инлайн, как решает сам KaTeX.
        return FormulaRenderResult(html="", ok=False, error=str(exc))


def render_formulas(formulas: list[str], *, display_mode: bool = False) -> list[FormulaRenderResult]:
    """Пакетный рендер — для страницы с несколькими формулами сразу
    (типичный кейс: научная статья, конспект). Каждая формула рендерится
    независимо — одна битая формула не должна ронять рендер остальных."""
    return [render_formula(f, display_mode=display_mode) for f in formulas]
