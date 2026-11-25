"""
network/http_client.py — асинхронный HTTP-клиент поверх pycurl.Multi.

Идея: pycurl.Multi сам по себе синхронный и работает через select()/poll().
Чтобы отдать наружу нормальный async/await API (для PySide6 + asyncio event loop),
крутим curl-петлю в отдельном треде-демоне, а результаты каждого запроса
прокидываем в asyncio через loop.call_soon_threadsafe().

Так UI-поток никогда не блокируется на сетевых операциях, а вызывающий код
пишет обычный `await client.fetch(req)`.

Контракт модуля (см. ARCHITECTURE.md):
    Request  — что отправляем
    Response — что получаем
    Cookie, CookieJar — RFC 6265 cookie jar, живёт на HttpClient.cookie_jar
    HttpClient.fetch(req) -> Response
    HttpClient.fetch_many(reqs) -> list[Response]  (параллельно, один Multi handle)

Cookie jar: HttpClient автоматически подставляет Cookie: заголовок в
исходящие запросы (из cookie_jar.get_cookie_header) и сохраняет Set-Cookie
из ответов (в cookie_jar.store_from_response) — вызывающему коду не нужно
вручную прокидывать cookies между запросами, это прозрачно, как и в
настоящем браузере. Публичный доступ к jar (client.cookie_jar) нужен для
js/ (document.cookie биндинги) и для gui/ (например, кнопка "очистить
cookies сайта").
"""

# Vibecoded with Claude Sonnet 5 on High effort, now with Sonnet 5.5 (you)

from __future__ import annotations

import asyncio
import io
import re
import threading
import time
from typing import NamedTuple
from urllib.parse import urlsplit


class Request(NamedTuple):
    url: str
    method: str = "GET"
    headers: dict[str, str] | None = None
    body: bytes | None = None
    timeout: float = 60.0


class Response(NamedTuple):
    status: int
    headers: dict[str, str]
    body: bytes
    final_url: str          # после редиректов
    elapsed: float          # секунды, для будущего профилирования/кэш-политик
    error: str | None = None  # если запрос не удался (сеть/таймаут), status будет 0


class Cookie(NamedTuple):
    """Одна cookie по модели RFC 6265. domain хранится БЕЗ ведущей точки
    (нормализовано при парсинге) — сам факт "распространяется на
    поддомены или нет" вынесен в отдельный host_only, а не кодируется
    точкой в строке, т.к. неявное кодирование через точку — частый источник
    багов при сравнении/сериализации доменов в других реализациях."""
    name: str
    value: str
    domain: str              # без ведущей точки, напр. "github.com"
    host_only: bool          # True = cookie только для точного домена (без Domain= в Set-Cookie)
    path: str
    expires_at: float | None  # unix timestamp; None = session cookie (умирает с сессией)
    secure: bool
    http_only: bool
    same_site: str            # "Strict" | "Lax" | "None"
    created_at: float


class _PendingRequest:
    """Внутреннее состояние одного запроса, живущего в curl-треде."""

    __slots__ = ("curl", "future", "loop", "start_time")

    def __init__(self, curl, future: asyncio.Future, loop: asyncio.AbstractEventLoop):
        self.curl = curl
        self.future = future
        self.loop = loop
        self.start_time = time.monotonic()


def _parse_headers(raw: bytes) -> tuple[dict[str, str], list[str]]:
    """Парсит сырые HTTP-заголовки от curl (может содержать несколько
    статус-строк подряд из-за редиректов — берём заголовки последнего блока).

    Возвращает (headers, set_cookie_lines) отдельно: обычные заголовки как
    dict (последнее значение для повторяющегося имени побеждает — обычное
    поведение для большинства заголовков), но Set-Cookie специально
    вынесен в отдельный список, а не втиснут в dict — сервер закономерно
    отправляет НЕСКОЛЬКО Set-Cookie в одном ответе (по одному на cookie),
    и dict[key]=value молча потерял бы все, кроме последнего."""
    headers: dict[str, str] = {}
    set_cookie_lines: list[str] = []
    blocks = raw.decode("iso-8859-1", errors="replace").split("\r\n\r\n")
    non_empty = [b for b in blocks if b.strip()]
    last_block = non_empty[-1] if non_empty else ""
    for line in last_block.split("\r\n"):
        if ":" not in line:
            continue
        key, _, value = line.partition(":")
        key = key.strip().lower()
        value = value.strip()
        if key == "set-cookie":
            set_cookie_lines.append(value)
        else:
            headers[key] = value
    return headers, set_cookie_lines


class CookieJar:
    """
    In-memory cookie jar по модели RFC 6265. Живёт на HttpClient (одна
    JAR на весь браузерный процесс — как и в настоящих браузерах, cookies
    не изолированы по вкладке, только по origin/domain).

    Персистентность на диск — сознательно НЕ реализована в этой версии:
    session-only jar покрывает базовый браузер уже сейчас, а sqlite3-backed
    персистентность (по аналогии с pagecache.py/history/db.py) добавляется
    отдельным шагом, когда понадобится переживать перезапуск приложения —
    сейчас это не блокирует остальную разработку и не усложняет API.

    Thread-safety: доступ из curl-треда (при получении Set-Cookie) и из
    вызывающего asyncio-треда (при формировании исходящего запроса) —
    нужен свой lock, отдельный от HttpClient._lock (тот защищает только
    очередь новых запросов, не имеет отношения к cookies).
    """

    def __init__(self) -> None:
        self._lock = threading.Lock()
        # (domain, path, name) -> Cookie — составной ключ по RFC 6265:
        # cookie идентифицируется тройкой, а не только именем (одно и то же
        # имя на разных доменах/путях — разные cookies, это норма).
        self._cookies: dict[tuple[str, str, str], Cookie] = {}

    def store_from_response(self, url: str, set_cookie_lines: list[str]) -> None:
        """Разбирает все Set-Cookie заголовки одного ответа и сохраняет
        валидные в jar. Невалидные (сломанный синтаксис, domain, не
        совпадающий с запрошенным origin) молча пропускаются — RFC 6265
        требует именно этого поведения, а не reject всего ответа."""
        parsed_url = urlsplit(url)
        request_host = parsed_url.hostname or ""
        now = time.time()

        with self._lock:
            for line in set_cookie_lines:
                cookie = _parse_set_cookie(line, request_host=request_host, now=now)
                if cookie is None:
                    continue
                key = (cookie.domain, cookie.path, cookie.name)
                if cookie.expires_at is not None and cookie.expires_at <= now:
                    # Set-Cookie с истёкшим expires — это explicit-удаление
                    # существующей cookie (стандартный приём: сервер шлёт
                    # ту же cookie с датой в прошлом, чтобы её стереть).
                    self._cookies.pop(key, None)
                else:
                    self._cookies[key] = cookie

    def get_cookie_header(self, url: str) -> str | None:
        """Собирает значение заголовка Cookie: для исходящего запроса на
        url — только cookies, чьи domain/path/secure совпадают. Возвращает
        None, если подходящих cookies нет (вместо пустой строки — вызывающему
        коду проще проверить None, чем сравнивать с "")."""
        parsed_url = urlsplit(url)
        host = parsed_url.hostname or ""
        path = parsed_url.path or "/"
        is_secure_request = parsed_url.scheme == "https"

        matching: list[Cookie] = []
        now = time.time()
        with self._lock:
            expired_keys = []
            for key, cookie in self._cookies.items():
                if cookie.expires_at is not None and cookie.expires_at <= now:
                    expired_keys.append(key)
                    continue
                if not _domain_matches(host, cookie.domain, cookie.host_only):
                    continue
                if not _path_matches(path, cookie.path):
                    continue
                if cookie.secure and not is_secure_request:
                    continue
                matching.append(cookie)
            for key in expired_keys:
                del self._cookies[key]

        if not matching:
            return None

        # RFC 6265 §5.4: cookies с более длинным path сортируются первыми
        # (более специфичные раньше), при равенстве — по created_at раньше
        # раньше. Порядок не влияет на семантику большинства серверов, но
        # соответствие спеке дешёвое и предсказуемое.
        matching.sort(key=lambda c: (-len(c.path), c.created_at))
        return "; ".join(f"{c.name}={c.value}" for c in matching)

    def clear(self) -> None:
        with self._lock:
            self._cookies.clear()

    def clear_for_domain(self, domain: str) -> None:
        with self._lock:
            keys_to_delete = [k for k in self._cookies if k[0] == domain or k[0].endswith("." + domain)]
            for k in keys_to_delete:
                del self._cookies[k]

    def all_cookies(self) -> list[Cookie]:
        with self._lock:
            return list(self._cookies.values())


_SAME_SITE_VALUES = {"strict", "lax", "none"}


def _parse_set_cookie(line: str, *, request_host: str, now: float) -> Cookie | None:
    """Парсит одну строку Set-Cookie (без имени заголовка, только значение).
    Возвращает None для синтаксически некорректных cookies (RFC 6265 §5.2 —
    невалидная cookie отбрасывается целиком, не "чинится")."""
    parts = [p.strip() for p in line.split(";")]
    if not parts or "=" not in parts[0]:
        return None

    name, _, value = parts[0].partition("=")
    name = name.strip()
    value = value.strip()
    if not name:
        return None

    domain = request_host
    host_only = True
    path = "/"
    expires_at: float | None = None
    max_age: int | None = None
    secure = False
    http_only = False
    same_site = "Lax"  # RFC 6265bis: браузеры по умолчанию трактуют отсутствие SameSite как Lax

    for attr in parts[1:]:
        if "=" in attr:
            attr_name, _, attr_value = attr.partition("=")
            attr_name = attr_name.strip().lower()
            attr_value = attr_value.strip()
        else:
            attr_name = attr.strip().lower()
            attr_value = ""

        if attr_name == "domain" and attr_value:
            # Ведущая точка в Domain= — устаревший синтаксис (RFC 2965),
            # современные браузеры её просто игнорируют при сравнении, а
            # не учитывают отдельно от бездоточной формы.
            normalized = attr_value.lstrip(".").lower()
            # RFC 6265 §5.3: cookie для domain, не являющегося suffix-match
            # текущего host, должна быть отброшена целиком (защита от
            # сервера, пытающегося установить cookie для чужого домена).
            if normalized != request_host.lower() and not request_host.lower().endswith("." + normalized):
                return None
            domain = normalized
            host_only = False
        elif attr_name == "path" and attr_value:
            path = attr_value if attr_value.startswith("/") else "/"
        elif attr_name == "expires" and attr_value:
            expires_at = _parse_http_date(attr_value)
        elif attr_name == "max-age" and attr_value:
            try:
                max_age = int(attr_value)
            except ValueError:
                pass
        elif attr_name == "secure":
            secure = True
        elif attr_name == "httponly":
            http_only = True
        elif attr_name == "samesite" and attr_value.lower() in _SAME_SITE_VALUES:
            same_site = attr_value.capitalize() if attr_value.lower() != "none" else "None"

    # Max-Age побеждает Expires при одновременном присутствии (RFC 6265 §5.3,
    # пункт про приоритет — Max-Age современнее и точнее, т.к. не зависит
    # от рассинхронизации часов клиент/сервер).
    if max_age is not None:
        expires_at = now + max_age if max_age > 0 else now - 1  # max-age<=0 -> немедленное удаление

    return Cookie(
        name=name, value=value, domain=domain, host_only=host_only, path=path,
        expires_at=expires_at, secure=secure, http_only=http_only,
        same_site=same_site, created_at=now,
    )


def _domain_matches(request_host: str, cookie_domain: str, host_only: bool) -> bool:
    request_host = request_host.lower()
    cookie_domain = cookie_domain.lower()
    if host_only:
        return request_host == cookie_domain
    # domain-match по RFC 6265 §5.1.3: точное совпадение ИЛИ request_host —
    # поддомен cookie_domain (значит cookie с Domain=example.com видна и на
    # www.example.com).
    return request_host == cookie_domain or request_host.endswith("." + cookie_domain)


def _path_matches(request_path: str, cookie_path: str) -> bool:
    # path-match по RFC 6265 §5.1.4: точное совпадение, ИЛИ cookie_path —
    # префикс с завершающим '/', ИЛИ request_path продолжается сразу с '/'
    # после cookie_path (без этого "/foo" совпал бы с "/foobar", что неверно).
    if request_path == cookie_path:
        return True
    if request_path.startswith(cookie_path):
        if cookie_path.endswith("/"):
            return True
        if request_path[len(cookie_path):].startswith("/"):
            return True
    return False


_HTTP_DATE_FORMATS = (
    "%a, %d %b %Y %H:%M:%S %Z",   # RFC 1123: "Fri, 06 Aug 2026 10:25:58 GMT"
    "%A, %d-%b-%y %H:%M:%S %Z",   # RFC 850 / старый Netscape формат: "Friday, 06-Aug-26 10:25:58 GMT"
                                    # (полное имя дня недели + 2-значный год — оба отличаются от RFC 1123)
    "%a %b %d %H:%M:%S %Y",       # asctime-подобный, изредка встречается
)


def _parse_http_date(raw: str) -> float | None:
    import calendar
    from datetime import datetime

    for fmt in _HTTP_DATE_FORMATS:
        try:
            dt = datetime.strptime(raw, fmt)
            return calendar.timegm(dt.timetuple())
        except ValueError:
            continue
    return None


class HttpClient:
    """
    Живёт столько же, сколько приложение — держит один Multi handle и один
    фоновый поток. НЕ создавать новый HttpClient на каждый запрос — тогда
    теряется весь смысл переиспользования соединений (keep-alive, HTTP/2
    multiplexing через nghttp2).
    """

    def __init__(self, *, max_connections: int = 32, user_agent: str = "Mozilla/5.0 AppleWebKit/537.36 (KHTML, like Gecko) Chimera/0.0.1 Safari/537.36", cookie_jar: CookieJar | None = None):
        import pycurl  # локальный импорт: модуль может использоваться в тестах без сети

        self._pycurl = pycurl
        self._multi = pycurl.CurlMulti()
        self._multi.setopt(pycurl.M_MAX_TOTAL_CONNECTIONS, max_connections)
        self._user_agent = user_agent

        # cookie_jar можно передать снаружи (напр. чтобы несколько
        # HttpClient — маловероятно, но на будущее для тестов — делили
        # один jar), по умолчанию создаётся свой на весь сеанс приложения.
        self.cookie_jar = cookie_jar if cookie_jar is not None else CookieJar()

        self._lock = threading.Lock()
        self._new_requests: list[tuple] = []  # (curl, _PendingRequest) очередь на добавление
        self._stop = threading.Event()
        self._thread = threading.Thread(target=self._run_loop, daemon=True, name="chimera-curl-loop")
        self._thread.start()

    def close(self) -> None:
        self._stop.set()
        self._thread.join(timeout=5)

    def __del__(self):
        if not self._stop.is_set():
            self._stop.set()

    # ------------------------------------------------------------------ #
    # Публичный API
    # ------------------------------------------------------------------ #

    async def fetch(self, req: Request) -> Response:
        results = await self.fetch_many([req])
        return results[0]

    async def fetch_many(self, reqs: list[Request]) -> list[Response]:
        """Запускает все reqs параллельно на одном Multi handle и ждёт всех."""
        loop = asyncio.get_running_loop()
        futures = [loop.create_future() for _ in reqs]

        with self._lock:
            for req, fut in zip(reqs, futures):
                curl = self._build_curl(req)
                state = _PendingRequest(curl, fut, loop)
                self._new_requests.append((curl, state))

        return await asyncio.gather(*futures)

    # ------------------------------------------------------------------ #
    # Внутренняя curl-петля (работает в отдельном треде)
    # ------------------------------------------------------------------ #

    def _build_curl(self, req: Request):
        pycurl = self._pycurl
        curl = pycurl.Curl()
        curl.setopt(pycurl.URL, req.url.encode("utf-8") if isinstance(req.url, str) else req.url)
        curl.setopt(pycurl.FOLLOWLOCATION, True)
        curl.setopt(pycurl.MAXREDIRS, 10)
        curl.setopt(pycurl.CONNECTTIMEOUT, min(10, req.timeout))
        curl.setopt(pycurl.TIMEOUT, int(req.timeout))
        curl.setopt(pycurl.USERAGENT, self._user_agent)
        curl.setopt(pycurl.ACCEPT_ENCODING, "")
        curl.setopt(pycurl.HTTP_VERSION, pycurl.CURL_HTTP_VERSION_2TLS)

        # Keep-Alive: соединения и так переиспользуются автоматически в рамках
        # одного Multi handle (в этом и смысл держать HttpClient живым весь
        # сеанс работы приложения — connection pool на объекте Multi).
        # Явно включаем TCP keepalive пробы, чтобы держать соединение живым
        # даже при простое между переходами по страницам.
        curl.setopt(pycurl.TCP_KEEPALIVE, 1)
        curl.setopt(pycurl.TCP_KEEPIDLE, 60)
        curl.setopt(pycurl.TCP_KEEPINTVL, 30)
        # FORBID_REUSE не ставим (False по умолчанию) — именно это давало бы
        # закрытие соединения после каждого запроса, чего нам не нужно.

        header_buf = io.BytesIO()
        body_buf = io.BytesIO()
        curl.setopt(pycurl.HEADERFUNCTION, header_buf.write)

        method = req.method.upper()

        if method == "HEAD":
            # NOBODY говорит curl'у не читать тело ответа вообще (экономит
            # трафик), а не просто "не отправлять" его как для остальных
            # методов. CUSTOMREQUEST=HEAD без NOBODY тело всё равно скачает.
            curl.setopt(pycurl.NOBODY, True)
            curl.setopt(pycurl.WRITEFUNCTION, body_buf.write)
        else:
            curl.setopt(pycurl.WRITEFUNCTION, body_buf.write)

            if method == "GET":
                pass  # поведение по умолчанию
            elif method == "POST":
                # POST — единственный метод с отдельным флагом в libcurl,
                # который сам выставляет правильный Content-Length
                curl.setopt(pycurl.POST, True)
                curl.setopt(pycurl.POSTFIELDS, req.body or b"")
            elif method in ("PUT", "DELETE", "PATCH", "OPTIONS", "QUERY", "TRACE", "CONNECT"):
                # Всё остальное, включая недавно предложенный QUERY (RFC ещё
                # в разработке, "safe" метод с телом — альтернатива
                # GET-с-телом), идёт через CUSTOMREQUEST. Тело, если есть,
                # льём через UPLOAD+READFUNCTION, а не POSTFIELDS (тот
                # исторически заточен под form-urlencoded POST).
                curl.setopt(pycurl.CUSTOMREQUEST, method)
                if req.body:
                    body_reader = io.BytesIO(req.body)
                    curl.setopt(pycurl.UPLOAD, True)
                    curl.setopt(pycurl.INFILESIZE, len(req.body))
                    curl.setopt(pycurl.READFUNCTION, body_reader.read)
                    curl._chimera_body_reader = body_reader  # держим ссылку, иначе GC соберёт раньше времени
                else:
                    curl.setopt(pycurl.UPLOAD, False)
            else:
                # неизвестный/нестандартный метод — доверяем вызывающему коду
                curl.setopt(pycurl.CUSTOMREQUEST, method)
                if req.body:
                    curl.setopt(pycurl.POSTFIELDS, req.body)

        # Cookie jar: подставляем накопленные cookies для этого URL, если
        # вызывающий код не задал заголовок Cookie явно сам (явный
        # req.headers['Cookie'] — редкий, но осознанный случай, должен
        # иметь приоритет над автоматическим jar).
        outgoing_headers = dict(req.headers or {})
        has_explicit_cookie = any(k.lower() == "cookie" for k in outgoing_headers)
        if not has_explicit_cookie:
            cookie_header = self.cookie_jar.get_cookie_header(req.url)
            if cookie_header is not None:
                outgoing_headers["Cookie"] = cookie_header

        if outgoing_headers:
            header_lines = [f"{k}: {v}" for k, v in outgoing_headers.items()]
            curl.setopt(pycurl.HTTPHEADER, header_lines)

        curl._chimera_header_buf = header_buf
        curl._chimera_body_buf = body_buf
        return curl

    def _run_loop(self) -> None:
        pycurl = self._pycurl
        multi = self._multi
        curl_to_state: dict[object, _PendingRequest] = {}

        while not self._stop.is_set():
            with self._lock:
                if self._new_requests:
                    for curl, state in self._new_requests:
                        multi.add_handle(curl)
                        curl_to_state[curl] = state
                    self._new_requests.clear()

            if not curl_to_state:
                time.sleep(0.01)
                continue

            while True:
                ret, num_handles = multi.perform()
                if ret != pycurl.E_CALL_MULTI_PERFORM:
                    break

            multi.select(0.1)

            num_q, ok_list, err_list = multi.info_read()

            for curl in ok_list:
                self._finish_request(curl, curl_to_state, multi, error=None)

            for curl, errno, errmsg in err_list:
                self._finish_request(curl, curl_to_state, multi, error=f"curl error {errno}: {errmsg}")

        for curl in list(curl_to_state):
            multi.remove_handle(curl)
            curl.close()

    def _finish_request(self, curl, curl_to_state: dict, multi, *, error: str | None) -> None:
        pycurl = self._pycurl
        state = curl_to_state.pop(curl, None)
        multi.remove_handle(curl)

        if state is None:
            curl.close()
            return

        elapsed = time.monotonic() - state.start_time
        header_buf: io.BytesIO = curl._chimera_header_buf
        body_buf: io.BytesIO = curl._chimera_body_buf

        if error is None:
            try:
                status = curl.getinfo(pycurl.RESPONSE_CODE)
                final_url = curl.getinfo(pycurl.EFFECTIVE_URL)
                headers, set_cookie_lines = _parse_headers(header_buf.getvalue())
                if set_cookie_lines:
                    # final_url (после редиректов), т.к. RFC 6265 domain-match
                    # проверяется относительно того хоста, который РЕАЛЬНО
                    # отправил Set-Cookie, а не исходного URL запроса —
                    # иначе cookie с редиректящего сайта могла бы принять
                    # domain, не совпадающий с фактическим отправителем.
                    self.cookie_jar.store_from_response(final_url, set_cookie_lines)
                response = Response(
                    status=status,
                    headers=headers,
                    body=body_buf.getvalue(),
                    final_url=final_url,
                    elapsed=elapsed,
                    error=None,
                )
            except Exception as exc:  # noqa: BLE001 — сетевой код, любая ошибка должна дойти до вызывающего
                response = Response(0, {}, b"", "", elapsed, error=str(exc))
        else:
            response = Response(0, {}, b"", "", elapsed, error=error)

        curl.close()
        state.loop.call_soon_threadsafe(_set_result_safe, state.future, response)


def _set_result_safe(future: asyncio.Future, response: Response) -> None:
    if not future.done():
        future.set_result(response)