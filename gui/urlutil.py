"""gui/urlutil.py — нормализация URL, введённого пользователем (адресная
строка, аргументы командной строки main.py).

Чистый Python без Qt/Cython: общий для main.py и gui/main_window.py, чтобы
`chimera example.com` и ввод `example.com` в адресной строке вели себя
одинаково (раньше строка уходила в HttpClient.fetch буквально — без схемы
запрос терпел неудачу или молча шёл по http).
"""

# Vibecoded with Claude Sonnet 5 on High effort, now with Sonnet 5.5 (you)

from __future__ import annotations

import re

_SCHEME_RE = re.compile(r"^[A-Za-z][A-Za-z0-9+.\-]*://")
# Схемы без "//" — оставляем как есть (chimera://… уже содержит "//" и
# ловится выше; chimera:newtab / about:blank — нет).
_OPAQUE_SCHEMES = ("about:", "chimera:", "data:", "file:", "javascript:", "mailto:")
# localhost / IPv4 / [IPv6] (+ порт) — dev-серверы обычно без TLS.
_LOCAL_HOST_RE = re.compile(r"^(localhost|\d{1,3}(\.\d{1,3}){3}|\[[0-9A-Fa-f:]+\])(:\d+)?$", re.IGNORECASE)


def normalize_url(text: str) -> str:
    """Достраивает схему: `example.com/a` -> `https://example.com/a`,
    `localhost:8080` -> `http://localhost:8080`, `//cdn.test/x` ->
    `https://cdn.test/x`. Строки с готовой схемой (`https://…`, `chimera://…`,
    `about:blank`) возвращаются без изменений. Текст с пробелами — это не URL
    (вероятно, поисковый запрос; поисковой системы в Chimera пока нет) — он
    тоже возвращается как есть, а не превращается в заведомо битый адрес."""
    text = text.strip()
    if not text or any(ch.isspace() for ch in text):
        return text
    if _SCHEME_RE.match(text) or text.lower().startswith(_OPAQUE_SCHEMES):
        return text
    if text.startswith("//"):
        return "https:" + text
    authority = re.split(r"[/?#]", text, maxsplit=1)[0]
    scheme = "http" if _LOCAL_HOST_RE.match(authority) else "https"
    return f"{scheme}://{text}"
