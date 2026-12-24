"""
The only module that opens connections.

A supplier's API is called through an `Endpoint`, which fixes the method and the address, and
says what the call can do: `Effect`. A `Transport` is made for certain effects and refuses the
others, so a client made for lookups cannot change a cart or place an order.

Files that suppliers host elsewhere, such as datasheets, are fetched with `fetch_public`,
which sends no credentials and refuses addresses in private networks.

No URL and no text of a library exception goes into an error message, and what a supplier
answers is redacted first: Mouser takes its key in the query string.
"""

from __future__ import annotations

import email.utils
import http.client
import ipaddress
import json
import socket
import ssl
import time
import urllib.error
import urllib.parse
import urllib.request
from dataclasses import dataclass, field
from enum import Enum, StrEnum
from http import HTTPStatus
from typing import IO, TYPE_CHECKING, Any, Protocol, override

from cuttape import model
from cuttape.errors import Code, SupplierError
from cuttape.state import MAX_WAIT_S

if TYPE_CHECKING:
    from collections.abc import Callable, Collection, Mapping, Sequence
    from email.message import Message

    from cuttape.state import RateLimiter

TIMEOUT_S = 10.0
_ATTEMPTS = 3
# No retry starts this long after the first attempt (seconds). With the timeout, a lookup
# that gets no answer fails after about 20 s.
_RETRY_WINDOW_S = 15.0
_MAX_BODY_BYTES = 100_000_000
_MAX_REDIRECTS = 5
_MAX_MESSAGE_CHARS = 300
_LONG_SECRET_CHARS = 16
# How long an exhausted daily quota is believed when no Retry-After came (seconds).
_QUOTA_BLOCK_S = 3600.0
# The longest it is believed when one came: the quota is daily.
_MAX_QUOTA_BLOCK_S = 86400.0
# Where `Transport.call` puts an answer that is a JSON array.
ARRAY_KEY = "items"


class Effect(StrEnum):
    """
    What a call can change at the supplier.
    """

    READ = "read"
    # A cart or a subscription list. Costs nothing and can be undone.
    ACCOUNT = "account"
    # Spends money.
    ORDER = "order"


class Endpoint(Enum):
    """
    Base of each supplier's list of requests: method, URL and effect.

    A URL can have one `{number}`, which is escaped into a single path segment, or one
    `{path}`, for file paths that the supplier itself gave.
    """

    @property
    def method(self) -> str:
        """
        The HTTP method.
        """
        return self.value[0]

    @property
    def effect(self) -> Effect:
        """
        What the call can change.
        """
        return self.value[2]

    @property
    def quota(self) -> str:
        """
        Which rate-limit bucket this endpoint shares. Empty means the supplier's default bucket.
        """
        return self.value[3] if len(self.value) > 3 else ""  # noqa: PLR2004

    def url(self, *, number: str | None = None, path: str | None = None) -> str:
        """
        The URL with the placeholder filled in.
        """
        template: str = self.value[1]
        if ("{number}" in template) != (number is not None) or ("{path}" in template) != (
            path is not None
        ):
            raise ValueError(f"{self.name}: the arguments do not fit {template}")
        if number is not None:
            if number in {"", ".", ".."}:
                raise SupplierError(Code.INVALID_QUERY, "not a part number")
            return template.replace("{number}", urllib.parse.quote(number, safe=""))
        if path is not None:
            quoted = urllib.parse.quote(path, safe="%/@!$&'()*+,;=:~")
            if not path or ".." in urllib.parse.unquote(path).split("/"):
                raise SupplierError(Code.BAD_RESPONSE, "the supplier gave an unusable file path")
            return template.replace("{path}", quoted)
        return template


@dataclass(frozen=True)
class Request:
    """
    One HTTP request. Its repr leaves out every field that can hold a credential.
    """

    method: str
    url: str = field(repr=False)
    headers: Mapping[str, str] = field(repr=False)
    body: bytes | None = field(repr=False)


@dataclass(frozen=True)
class Response:
    """
    An HTTP answer of any status. Header names are in lower case.
    """

    status: int
    headers: Mapping[str, str]
    body: bytes = field(repr=False)

    def json(self) -> Any:
        """
        The decoded body, or None when it is not JSON.
        """
        try:
            return json.loads(self.body)
        except ValueError:
            return None


class UnreachableError(Exception):
    """
    No HTTP answer came. The message is the name of the library's exception.
    """


class _NoRedirect(urllib.request.HTTPRedirectHandler):
    """
    Returns a redirect as the answer: following it would leave the endpoint list and could
    pass the credentials on.
    """

    @override
    def redirect_request(
        self,
        req: urllib.request.Request,
        fp: IO[bytes],
        code: int,
        msg: str,
        headers: Message,
        newurl: str,
    ) -> None:
        return None


def urllib_send(request: Request, context: ssl.SSLContext | None = None) -> Response:
    """
    Send one request. `context` can hold a client certificate.

    Raises `UnreachableError` when no complete answer came.
    """
    return _exchange(request, urllib.request.HTTPSHandler(context=context))


def _exchange(request: Request, *handlers: urllib.request.BaseHandler) -> Response:
    opener = urllib.request.build_opener(_NoRedirect, *handlers)
    try:
        outgoing = urllib.request.Request(
            request.url, request.body, dict(request.headers), method=request.method
        )
        try:
            answer = opener.open(outgoing, timeout=TIMEOUT_S)
        except urllib.error.HTTPError as e:
            answer = e
        with answer:
            headers = {k.lower(): v for k, v in answer.headers.items()}
            body = answer.read(_MAX_BODY_BYTES + 1)
            if len(body) > _MAX_BODY_BYTES:
                raise UnreachableError(f"more than {_MAX_BODY_BYTES // 1_000_000} MB")
            return Response(answer.status or 0, headers, body)
    except (OSError, ValueError, http.client.HTTPException) as e:
        if isinstance(getattr(e, "reason", None), _PrivateAddressError):
            raise SupplierError(
                Code.BAD_RESPONSE, "the file's address is not a public one"
            ) from None
        # Such an exception can quote the URL, so neither its text nor the cause is kept.
        # The name of the inner error tells a refused connection from a failed certificate.
        inner = getattr(e, "reason", None)
        raise UnreachableError(
            type(inner if isinstance(inner, Exception) else e).__name__
        ) from None


class _PrivateAddressError(OSError):
    """
    A host is not on the public internet.
    """


def is_public(address: str) -> bool:
    """
    Whether an IP address is on the public internet. IPv6 forms that stand for an IPv4
    address are not taken for public, since that one can be private.
    """
    ip = ipaddress.ip_address(address)
    translated = isinstance(ip, ipaddress.IPv6Address) and (
        ip.ipv4_mapped or ip.sixtofour or ip.teredo or ip in _NAT64
    )
    return ip.is_global and not ip.is_multicast and not translated


_NAT64 = ipaddress.ip_network("64:ff9b::/96")


def _public_socket(host: str, port: int, timeout: float) -> socket.socket:
    """
    A connection to a host whose addresses are all public. It goes to an address that was
    checked, so a second answer of the name server cannot lead elsewhere.
    """
    found = [str(e[4][0]) for e in socket.getaddrinfo(host, port, type=socket.SOCK_STREAM)]
    if not found or not all(map(is_public, found)):
        raise _PrivateAddressError
    for address in found[:-1]:
        try:
            return socket.create_connection((address, port), timeout)
        except OSError:
            continue
    return socket.create_connection((found[-1], port), timeout)


class _PublicHTTPConnection(http.client.HTTPConnection):
    @override
    def connect(self) -> None:
        self.sock = _public_socket(self.host, self.port, TIMEOUT_S)


class _PublicHTTPSConnection(http.client.HTTPSConnection):
    @override
    def connect(self) -> None:
        plain = _public_socket(self.host, self.port, TIMEOUT_S)
        self.sock = ssl.create_default_context().wrap_socket(plain, server_hostname=self.host)


class _PublicHTTPHandler(urllib.request.HTTPHandler):
    @override
    def http_open(self, req: urllib.request.Request) -> http.client.HTTPResponse:
        return self.do_open(_PublicHTTPConnection, req)


class _PublicHTTPSHandler(urllib.request.HTTPSHandler):
    @override
    def https_open(self, req: urllib.request.Request) -> http.client.HTTPResponse:
        return self.do_open(_PublicHTTPSConnection, req)


def public_send(request: Request) -> Response:
    """
    `urllib_send` for hosts on the public internet only. A proxy would make the check
    pointless, so none is used.
    """
    no_proxy = urllib.request.ProxyHandler({})
    return _exchange(request, no_proxy, _PublicHTTPHandler(), _PublicHTTPSHandler())


def _web_address(url: str) -> str:
    """
    `url` with the characters escaped that suppliers leave as they are, such as spaces.

    Raises `SupplierError` when it is no web address.
    """
    try:
        parts = urllib.parse.urlsplit(url)
        usable = parts.scheme in {"http", "https"} and parts.hostname and (parts.port or 1)
    except ValueError:
        usable = False
    if not usable:
        raise SupplierError(Code.BAD_RESPONSE, "the file's address is not a web address")
    kept = "%/:=&?~#+!$,;'@()*[]"
    path, query = (urllib.parse.quote(part, safe=kept) for part in (parts.path, parts.query))
    return urllib.parse.urlunsplit((parts.scheme, parts.netloc, path, query, ""))


def fetch_public(url: str, send: Callable[[Request], Response] = public_send) -> Response:
    """
    Get a file from a URL that came from a supplier, following a few redirects.

    Raises `SupplierError` when there is no file to be had.
    """
    for _ in range(_MAX_REDIRECTS):
        url = _web_address(url)
        try:
            response = send(Request("GET", url, {"User-Agent": "cuttape", "Accept": "*/*"}, None))
        except UnreachableError as e:
            raise SupplierError(
                Code.UNAVAILABLE, f"the file's host does not answer ({e})"
            ) from None
        if response.status in {301, 302, 303, 307, 308} and "location" in response.headers:
            url = urllib.parse.urljoin(url, response.headers["location"])
            continue
        if response.status != HTTPStatus.OK:
            raise SupplierError(
                Code.UNAVAILABLE, f"the file's host answered HTTP {response.status}"
            )
        return response
    raise SupplierError(Code.UNAVAILABLE, "the file's host redirects too often")


class Classify(Protocol):
    """
    Reads an answer: the failure it reports, or None for a good one.
    """

    def __call__(self, response: Response, retry_after_s: float | None) -> SupplierError | None:
        """
        `retry_after_s` is the answer's Retry-After header.
        """
        ...


def redact(text: str, secrets: Sequence[str]) -> str:
    """
    `text` without the secrets, as they are and URL-encoded, shortened for a message.
    """
    for secret in sorted(filter(None, secrets), key=len, reverse=True):
        for form in {secret, urllib.parse.quote(secret, safe=""), urllib.parse.quote_plus(secret)}:
            text = text.replace(form, "<redacted>")
    return " ".join(text.split())[:_MAX_MESSAGE_CHARS]


def _scrubbed(value: Any, secrets: Sequence[str]) -> Any:
    """
    A decoded answer without the secrets, since error texts deep inside it are shown too.
    Only long ones are looked for: a short one could be an ordinary word of the data.
    """
    if isinstance(value, dict):
        return {key: _scrubbed(item, secrets) for key, item in value.items()}
    if isinstance(value, list):
        return [_scrubbed(item, secrets) for item in value]
    if not isinstance(value, str):
        return value
    for secret in secrets:
        if len(secret) >= _LONG_SECRET_CHARS:
            for form in {
                secret,
                urllib.parse.quote(secret, safe=""),
                urllib.parse.quote_plus(secret),
            }:
                value = value.replace(form, "<redacted>")
    return value


def _uncertain(message: str) -> SupplierError:
    return SupplierError(
        Code.UNCERTAIN,
        f"{message}. It is not known whether the change was made: check the account before "
        "trying again",
    )


def retry_after_s(headers: Mapping[str, str], now: float) -> float | None:
    """
    The Retry-After header in seconds from `now`: it holds a number or an HTTP date.
    """
    value = headers.get("retry-after", "").strip()
    if value.isascii() and value.isdigit():
        return float(value)
    try:
        return max(0.0, email.utils.parsedate_to_datetime(value).timestamp() - now)
    except ValueError:
        return None


class Transport:
    """
    Sends one supplier's requests within its rate limits and retries what can pass.

    Reads that meet a server error, a lost connection or a short rate limit are retried,
    `_ATTEMPTS` calls in all within `_RETRY_WINDOW_S`. Calls with another effect are sent
    once: when their answer is lost, nobody knows whether they took effect. An exhausted
    daily quota is not retried, and further calls are refused until it ends.
    """

    def __init__(
        self,
        limiter: RateLimiter,
        send: Callable[[Request], Response] = urllib_send,
        *,
        allow: Collection[Effect] = (Effect.READ,),
        sleep: Callable[[float], None] = time.sleep,
        now: Callable[[], float] = time.time,
    ) -> None:
        """
        `allow` lists the effects this client may have. `send` makes one HTTP exchange.
        """
        self._limiter = limiter
        self._send = send
        self._allow = frozenset(allow)
        self._sleep = sleep
        self._now = now

    def calls_left(self, bucket: str = "") -> tuple[int, int]:
        """
        How many calls are left now in `bucket`, and how many are allowed in 24 hours.
        """
        return self._limiter.left(bucket)

    def call(self, endpoint: Endpoint, classify: Classify, **request: Any) -> dict[str, Any]:
        """
        The JSON object an endpoint answers with. An array comes as its `ARRAY_KEY`.

        Takes the arguments of `fetch` and raises what it raises.
        """
        response = self.fetch(endpoint, classify, **request)
        document = _scrubbed(response.json(), request.get("secrets", ()))
        if isinstance(document, list):
            return {ARRAY_KEY: document}
        if not isinstance(document, dict):
            message = f"HTTP {response.status} without the expected JSON"
            if endpoint.effect is not Effect.READ:
                raise _uncertain(message)
            raise SupplierError(Code.BAD_RESPONSE, message)
        return document

    def fetch(  # noqa: PLR0913 - the parts of a request
        self,
        endpoint: Endpoint,
        classify: Classify,
        *,
        secrets: Sequence[str] = (),
        number: str | None = None,
        path: str | None = None,
        query: Mapping[str, str] | None = None,
        headers: Mapping[str, str] | None = None,
        body: bytes | None = None,
        counted: bool = True,
    ) -> Response:
        """
        The successful answer of an endpoint. `counted` is False for calls outside the quota.

        Raises `SupplierError`, whose message holds none of `secrets`.
        """
        if endpoint.effect not in self._allow:
            raise SupplierError(
                Code.NOT_ALLOWED, f"this client may not make {endpoint.effect} calls"
            )
        url = endpoint.url(number=number, path=path)
        if query:
            url = f"{url}?{urllib.parse.urlencode(query)}"
        sent = {"Accept": "application/json", "User-Agent": "cuttape", **(headers or {})}
        request = Request(endpoint.method, url, sent, body)
        started = self._now()
        bucket = endpoint.quota
        for attempt in range(1, _ATTEMPTS + 1):
            if counted:
                self._limiter.acquire(bucket)
            outcome = self._attempt(request, classify, bucket, counted=counted)
            if isinstance(outcome, Response):
                return outcome
            message = redact(outcome.message, secrets)
            lost = outcome.code in {Code.UNAVAILABLE, Code.BAD_RESPONSE}
            if lost and endpoint.effect is not Effect.READ:
                raise _uncertain(message)
            wait = self._wait_before_retry(outcome, attempt)
            if (
                wait is None
                or endpoint.effect is not Effect.READ
                or self._now() - started > _RETRY_WINDOW_S
            ):
                raise SupplierError(outcome.code, message, outcome.retry_after_s)
            self._sleep(wait)
        raise AssertionError("the last attempt returns or raises")

    def _attempt(
        self, request: Request, classify: Classify, bucket: str = "", *, counted: bool = True
    ) -> Response | SupplierError:
        try:
            response = self._send(request)
        except UnreachableError as e:
            return SupplierError(Code.UNAVAILABLE, f"no answer ({e})")
        wait = retry_after_s(response.headers, self._now())
        left, allowed = (
            model.count(response.headers.get(f"x-ratelimit-{key}"))
            for key in ("remaining", "limit")
        )
        if counted and left is not None and allowed:
            self._limiter.told(left, allowed, bucket)
        if response.status >= HTTPStatus.INTERNAL_SERVER_ERROR:
            return SupplierError(Code.UNAVAILABLE, f"HTTP {response.status}", wait)
        if failure := classify(response, wait):
            if counted and failure.code is Code.DAILY_QUOTA:
                self._limiter.block(
                    _QUOTA_BLOCK_S if wait is None else min(wait, _MAX_QUOTA_BLOCK_S), bucket
                )
            return failure
        if response.status not in {HTTPStatus.OK, HTTPStatus.CREATED, HTTPStatus.NO_CONTENT}:
            return SupplierError(Code.BAD_RESPONSE, f"HTTP {response.status} was not expected")
        return response

    @staticmethod
    def _wait_before_retry(failure: SupplierError, attempt: int) -> float | None:
        """
        Seconds until the next attempt, or None to give up.
        """
        if attempt == _ATTEMPTS:
            return None
        wait = failure.retry_after_s
        if failure.code is Code.UNAVAILABLE and wait is None:
            return float(2 ** (attempt - 1))
        if failure.code not in {Code.UNAVAILABLE, Code.RATE_LIMITED}:
            return None
        return wait if wait is not None and wait <= MAX_WAIT_S else None
