"""
The only module that opens connections, and only to the URLs `Endpoint` lists.

Callers name an endpoint and never pass a URL, so an address outside the list cannot be
requested. None of the endpoints changes anything at DigiKey. Its keyword search is an HTTP
POST, so the method says nothing about that.

No URL and no text of a library exception goes into an error message, and what DigiKey
answers is redacted first.
"""

from __future__ import annotations

import email.utils
import http.client
import json
import time
import urllib.error
import urllib.parse
import urllib.request
from dataclasses import dataclass, field
from enum import Enum
from http import HTTPStatus
from typing import IO, TYPE_CHECKING, Any, Protocol, override

from cuttape.errors import Code, DistributorError
from cuttape.state import MAX_WAIT_S

if TYPE_CHECKING:
    from collections.abc import Callable, Mapping, Sequence
    from email.message import Message

    from cuttape.state import RateLimiter

TIMEOUT_S = 10.0
_ATTEMPTS = 3
# No retry starts this long after the first attempt (seconds). With the timeout, a lookup
# that gets no answer fails after about 20 s.
_RETRY_WINDOW_S = 15.0
_MAX_BODY_BYTES = 20_000_000
_MAX_MESSAGE_CHARS = 300
# How long an exhausted daily quota is believed when no Retry-After came (seconds).
_QUOTA_BLOCK_S = 3600.0
# The longest it is believed when one came: the quota is daily.
_MAX_QUOTA_BLOCK_S = 86400.0


class Endpoint(Enum):
    """
    Every request this program can make: method and URL.
    """

    DIGIKEY_TOKEN = ("POST", "https://api.digikey.com/v1/oauth2/token")
    DIGIKEY_KEYWORD = ("POST", "https://api.digikey.com/products/v4/search/keyword")
    DIGIKEY_DETAILS = (
        "GET",
        "https://api.digikey.com/products/v4/search/{number}/productdetails",
    )

    def url(self, number: str | None) -> str:
        """
        The URL, with `number` escaped into the one path segment that takes it.
        """
        template = self.value[1]
        if ("{number}" in template) != (number is not None):
            raise ValueError(f"{self.name}: a part number belongs to DIGIKEY_DETAILS only")
        if number is None:
            return template
        if number in {"", ".", ".."}:
            raise DistributorError(Code.INVALID_QUERY, "not a part number")
        return template.replace("{number}", urllib.parse.quote(number, safe=""))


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
    An HTTP answer of any status.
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


def urllib_send(request: Request) -> Response:
    """
    Send one request. Raises `UnreachableError` when no complete answer came.
    """
    opener = urllib.request.build_opener(_NoRedirect)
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
            return Response(answer.status or 0, headers, answer.read(_MAX_BODY_BYTES))
    except (OSError, ValueError, http.client.HTTPException) as e:
        # Such an exception can quote the URL, so neither its text nor the cause is kept.
        raise UnreachableError(type(e).__name__) from None


class Classify(Protocol):
    """
    Reads an answer: the failure it reports, or None for a good one.
    """

    def __call__(self, response: Response, retry_after_s: float | None) -> DistributorError | None:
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
    Sends requests within the rate limits and retries what can pass.

    Server errors, lost connections and short rate limits are retried, `_ATTEMPTS` calls
    in all within `_RETRY_WINDOW_S`. An exhausted daily quota is not, and further calls are
    refused until it ends.
    """

    def __init__(
        self,
        limiter: RateLimiter,
        send: Callable[[Request], Response] = urllib_send,
        *,
        sleep: Callable[[float], None] = time.sleep,
        now: Callable[[], float] = time.time,
    ) -> None:
        """
        `send` makes one HTTP exchange; tests pass a fake.
        """
        self._limiter = limiter
        self._send = send
        self._sleep = sleep
        self._now = now

    def call(  # noqa: PLR0913 - the parts of a request
        self,
        endpoint: Endpoint,
        classify: Classify,
        *,
        secrets: Sequence[str],
        number: str | None = None,
        headers: Mapping[str, str] | None = None,
        body: bytes | None = None,
    ) -> dict[str, Any]:
        """
        The JSON object an endpoint answers with.

        Raises `DistributorError`, whose message holds none of `secrets`.
        """
        url = endpoint.url(number)
        sent = {"Accept": "application/json", "User-Agent": "cuttape", **(headers or {})}
        request = Request(endpoint.value[0], url, sent, body)
        started = self._now()
        for attempt in range(1, _ATTEMPTS + 1):
            # DigiKey's quota is for the Product Information API, which the token is not in.
            if endpoint is not Endpoint.DIGIKEY_TOKEN:
                self._limiter.acquire()
            outcome = self._attempt(request, classify)
            if isinstance(outcome, dict):
                return outcome
            wait = self._wait_before_retry(outcome, attempt)
            if wait is None or self._now() - started > _RETRY_WINDOW_S:
                raise DistributorError(
                    outcome.code, redact(outcome.message, secrets), outcome.retry_after_s
                )
            self._sleep(wait)
        raise AssertionError("the last attempt returns or raises")

    def _attempt(self, request: Request, classify: Classify) -> dict[str, Any] | DistributorError:
        try:
            response = self._send(request)
        except UnreachableError as e:
            return DistributorError(Code.UNAVAILABLE, f"no answer ({e})")
        wait = retry_after_s(response.headers, self._now())
        if response.status >= HTTPStatus.INTERNAL_SERVER_ERROR:
            return DistributorError(Code.UNAVAILABLE, f"HTTP {response.status}", wait)
        if failure := classify(response, wait):
            if failure.code is Code.DAILY_QUOTA:
                self._limiter.block(
                    _QUOTA_BLOCK_S if wait is None else min(wait, _MAX_QUOTA_BLOCK_S)
                )
            return failure
        document = response.json()
        if response.status != HTTPStatus.OK or not isinstance(document, dict):
            return DistributorError(
                Code.BAD_RESPONSE, f"HTTP {response.status} without the expected JSON"
            )
        return document

    @staticmethod
    def _wait_before_retry(failure: DistributorError, attempt: int) -> float | None:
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
