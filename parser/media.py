"""parser/media.py — вычисление media query (@media и атрибут media у <link>/<style>) против
размеров viewport. Чистый Python, без Qt/сети: так же, как parser/css.py, он не знает, откуда
берутся размеры — их передаёт вызывающий код (gui/tab_widget.py пересчитывает набор правил
при изменении ширины окна).

Поддерживается подмножество Media Queries Level 3/4, нужное реальным сайтам:
  * типы: all/screen -> да; print/speech/tty/tv/projection/handheld/braille/embossed/aural -> нет;
  * not / only; запятая = «или» между запросами; and / or / not и скобочная группировка;
  * width/height (+ min-/max-, device-width/height), aspect-ratio (+ min-/max-), orientation;
  * диапазонный синтаксис: (width >= 600px), (400px <= width < 700px);
  * resolution (min-/max-; dpi/dppx/x), -webkit-(min-/max-)device-pixel-ratio — экран 1 dppx;
  * color/min-color, monochrome, hover/any-hover, pointer/any-pointer,
    prefers-color-scheme (light), prefers-reduced-motion (no-preference), prefers-contrast,
    forced-colors (none), display-mode (browser), scripting (enabled), update (fast).

Неизвестный признак даёт «неизвестно» (трёхзначная логика, как в спецификации): запрос с ним
не совпадает, а `not` его НЕ инвертирует — иначе `not (непонятный-признак)` включало бы
стили, которые автор адресовал другим браузерам.
"""

# Vibecoded with Claude Sonnet 5 on High effort, now with Sonnet 5.5 (you)

from __future__ import annotations

import re

_FALSE_TYPES = frozenset({"print", "speech", "tty", "tv", "projection", "handheld", "braille", "embossed", "aural"})
_TRUE_TYPES = frozenset({"all", "screen"})
_EM_PX = 16.0

_LENGTH_RE = re.compile(r"^([+-]?\d*\.?\d+(?:e[+-]?\d+)?)(px|em|rem|pt|pc|in|cm|mm|vw|vh|ch|ex)?$", re.IGNORECASE)
_RESOLUTION_RE = re.compile(r"^([+-]?\d*\.?\d+)(dppx|x|dpi|dpcm)$", re.IGNORECASE)
_RATIO_RE = re.compile(r"^(\d*\.?\d+)\s*/\s*(\d*\.?\d+)$")
_UNIT_PX = {"px": 1.0, "em": _EM_PX, "rem": _EM_PX, "ex": _EM_PX / 2, "ch": _EM_PX / 2,
            "pt": 96 / 72, "pc": 16.0, "in": 96.0, "cm": 96 / 2.54, "mm": 96 / 25.4}

# Булевы/дискретные признаки: значения «устройства» (десктопный экран с мышью).
_DISCRETE = {
    "hover": "hover", "any-hover": "hover", "pointer": "fine", "any-pointer": "fine",
    "prefers-color-scheme": "light", "prefers-reduced-motion": "no-preference",
    "prefers-contrast": "no-preference", "prefers-reduced-transparency": "no-preference",
    "forced-colors": "none", "display-mode": "browser", "scripting": "enabled", "update": "fast",
    "overflow-block": "scroll", "overflow-inline": "scroll", "color-gamut": "srgb",
    "inverted-colors": "none", "video-dynamic-range": "standard", "dynamic-range": "standard",
}


def media_matches(query_list: str | None, width: float, height: float) -> bool:
    """True, если хотя бы один запрос из списка (через запятую) совпадает. Пустой/None — True
    (атрибута media нет = «для всех»)."""
    if query_list is None or not query_list.strip():
        return True
    for query in _split_top_level(query_list, ","):
        if _eval_query(query.strip(), width, height) is True:
            return True
    return False


# Типичные размеры окна — для media_can_match (от телефона до 4K).
_SAMPLE_VIEWPORTS = ((320, 480), (375, 667), (600, 800), (768, 1024), (800, 600), (1024, 768),
                     (1280, 720), (1440, 900), (1920, 1080), (2560, 1440), (3840, 2160))


def media_can_match(query_list: str | None) -> bool:
    """Может ли запрос совпасть ХОТЬ ПРИ КАКОМ-ТО разумном размере окна. Нужен, чтобы не
    качать таблицы, которые не применятся никогда (<link media="print">), но при этом не
    отбрасывать адресованные другой ширине (media="(max-width: 600px)") — окно можно
    изменить, и они понадобятся."""
    if query_list is None or not query_list.strip():
        return True
    return any(media_matches(query_list, w, h) for w, h in _SAMPLE_VIEWPORTS)


def _split_top_level(text: str, separator: str) -> list[str]:
    parts, depth, start = [], 0, 0
    for i, ch in enumerate(text):
        if ch == "(":
            depth += 1
        elif ch == ")":
            depth = max(0, depth - 1)
        elif ch == separator and depth == 0:
            parts.append(text[start:i])
            start = i + 1
    parts.append(text[start:])
    return parts


def _tokens(text: str) -> list[str]:
    """Верхнеуровневые токены запроса: слова и целые скобочные группы."""
    out, depth, current = [], 0, []
    for ch in text:
        if ch == "(":
            if depth == 0 and current:
                out.append("".join(current)); current = []
            depth += 1
            current.append(ch)
        elif ch == ")":
            depth = max(0, depth - 1)
            current.append(ch)
            if depth == 0:
                out.append("".join(current)); current = []
        elif ch.isspace() and depth == 0:
            if current:
                out.append("".join(current)); current = []
        else:
            current.append(ch)
    if current:
        out.append("".join(current))
    return out


def _eval_query(query: str, width: float, height: float) -> bool | None:
    tokens = _tokens(query.lower())
    if not tokens:
        return True
    negate = False
    if tokens[0] == "not":
        negate = True
        tokens = tokens[1:]
    elif tokens[0] == "only":
        tokens = tokens[1:]
    if not tokens:
        return None

    result: bool | None = True
    if not tokens[0].startswith("("):
        media_type = tokens[0]
        tokens = tokens[1:]
        if media_type in _TRUE_TYPES:
            result = True
        elif media_type in _FALSE_TYPES:
            result = False
        else:
            result = None  # неизвестный тип — «not all»
        if tokens:
            if tokens[0] != "and":
                return None
            tokens = tokens[1:]
            if not tokens:
                return None  # висящий «and» без условия — невалидный запрос
    if tokens:
        condition = _eval_condition_tokens(tokens, width, height)
        result = _and(result, condition)
    return _not(result) if negate else result


def _and(a: bool | None, b: bool | None) -> bool | None:
    if a is False or b is False:
        return False
    return None if (a is None or b is None) else True


def _or(a: bool | None, b: bool | None) -> bool | None:
    if a is True or b is True:
        return True
    return None if (a is None or b is None) else False


def _not(a: bool | None) -> bool | None:
    return None if a is None else (not a)


def _eval_condition_tokens(tokens: list[str], width: float, height: float) -> bool | None:
    """cond := [not] term ((and|or) term)*, term := '(' cond | feature ')'. Смешивать and и or без
    скобок по спецификации нельзя — считаем слева направо, как и браузеры при мягком разборе."""
    index = 0
    negate = False
    if tokens and tokens[0] == "not":
        negate = True
        index = 1
    if index >= len(tokens):
        return None
    value = _eval_term(tokens[index], width, height)
    index += 1
    while index + 1 < len(tokens):
        operator, term = tokens[index], tokens[index + 1]
        right = _eval_term(term, width, height)
        if operator == "and":
            value = _and(value, right)
        elif operator == "or":
            value = _or(value, right)
        else:
            return None
        index += 2
    if index != len(tokens):
        return None  # висящий токен — невалидный запрос
    return _not(value) if negate else value


def _eval_term(term: str, width: float, height: float) -> bool | None:
    if not (term.startswith("(") and term.endswith(")")):
        return None
    inner = term[1:-1].strip()
    if not inner:
        return None
    inner_tokens = _tokens(inner)
    # вложенная группа: (not (…)) / ((…) and (…)) / ((…))
    if inner.startswith("(") or inner_tokens[0] == "not":
        return _eval_condition_tokens(inner_tokens, width, height)
    return _eval_feature(inner, width, height)


# ------------------------------------------------------------------ #
# признаки
# ------------------------------------------------------------------ #

def _to_px(text: str) -> float | None:
    match = _LENGTH_RE.match(text.strip())
    if not match:
        return None
    number, unit = float(match.group(1)), (match.group(2) or "").lower()
    if not unit:
        return number if number == 0 else None  # безразмерное допустимо только для 0
    if unit in _UNIT_PX:
        return number * _UNIT_PX[unit]
    return None  # vw/vh и т.п. в media query не определены относительно чего-то осмысленного


def _to_ratio(text: str) -> float | None:
    match = _RATIO_RE.match(text.strip())
    if match:
        denominator = float(match.group(2))
        return float(match.group(1)) / denominator if denominator else None
    try:
        return float(text.strip())
    except ValueError:
        return None


def _to_dppx(text: str) -> float | None:
    match = _RESOLUTION_RE.match(text.strip())
    if not match:
        return None
    number, unit = float(match.group(1)), match.group(2).lower()
    return number / 96.0 if unit == "dpi" else number / 37.795 if unit == "dpcm" else number


def _compare(actual: float, operator: str, target: float) -> bool:
    return {"<": actual < target, "<=": actual <= target, ">": actual > target,
            ">=": actual >= target, "=": actual == target}[operator]


_RANGE_OP_RE = re.compile(r"(<=|>=|<|>|=)")


def _eval_feature(text: str, width: float, height: float) -> bool | None:
    numeric = {
        "width": (width, _to_px), "height": (height, _to_px),
        "device-width": (width, _to_px), "device-height": (height, _to_px),
        "aspect-ratio": (width / height if height else 0.0, _to_ratio),
        "device-aspect-ratio": (width / height if height else 0.0, _to_ratio),
        "resolution": (1.0, _to_dppx),
        "-webkit-device-pixel-ratio": (1.0, _to_ratio),
        "color": (8.0, _to_ratio), "color-index": (0.0, _to_ratio), "monochrome": (0.0, _to_ratio),
        "grid": (0.0, _to_ratio),
    }

    # диапазонный синтаксис: (width >= 600px), (600px <= width), (400px <= width < 700px)
    pieces = _RANGE_OP_RE.split(text)
    if len(pieces) >= 3 and ":" not in text:
        operands = [pieces[i].strip() for i in range(0, len(pieces), 2)]
        operators = [pieces[i] for i in range(1, len(pieces), 2)]
        names = [i for i, operand in enumerate(operands) if operand in numeric]
        if len(names) != 1:
            return None
        name_index = names[0]
        actual, convert = numeric[operands[name_index]]
        verdict: bool | None = True
        for k, operator in enumerate(operators):
            left, right = operands[k], operands[k + 1]
            if k + 1 == name_index:      # «значение op имя» -> сравниваем значение с именем
                target = convert(left)
                if target is None:
                    return None
                verdict = _and(verdict, _compare(target, operator, actual))
            elif k == name_index:        # «имя op значение»
                target = convert(right)
                if target is None:
                    return None
                verdict = _and(verdict, _compare(actual, operator, target))
        return verdict

    name, _, raw_value = text.partition(":")
    name, raw_value = name.strip(), raw_value.strip()
    has_value = bool(raw_value)

    prefix = None
    base = name
    for candidate in ("min-", "max-"):
        if name.startswith(candidate):
            prefix, base = candidate, name[len(candidate):]
    if name == "-webkit-min-device-pixel-ratio":
        prefix, base = "min-", "-webkit-device-pixel-ratio"
    elif name == "-webkit-max-device-pixel-ratio":
        prefix, base = "max-", "-webkit-device-pixel-ratio"

    if base in numeric:
        actual, convert = numeric[base]
        if not has_value:                       # булев контекст: (color), (width) -> не ноль
            return actual != 0
        target = convert(raw_value)
        if target is None:
            return None
        if prefix == "min-":
            return actual >= target
        if prefix == "max-":
            return actual <= target
        return actual == target

    if base == "orientation" and prefix is None:
        orientation = "portrait" if height >= width else "landscape"
        return orientation == raw_value if has_value else True

    if base in _DISCRETE and prefix is None:
        if not has_value:
            return _DISCRETE[base] not in ("none", "no-preference")
        return _DISCRETE[base] == raw_value
    return None
