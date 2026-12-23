"""
The endpoint allowlist, retries, rate limits, redaction and the real HTTP client.
"""

import http.server
import json
import re
import threading
import traceback
import urllib.parse
from collections.abc import Callable, Iterator
from email.utils import formatdate
from pathlib import Path

import pytest

import cuttape
from cuttape.config import Config
from cuttape.digikey import DigiKey
from cuttape.errors import Code, DistributorError
from cuttape.state import Limits, RateLimiter
from cuttape.transport import (
    TIMEOUT_S,
    Endpoint,
    Request,
    Response,
    UnreachableError,
    retry_after_s,
    urllib_send,
)
from fakes import (
    CLIENT_SECRET,
    DK_DETAILS_PATH,
    DK_KEYWORD_PATH,
    SECRETS,
    Clock,
    FakeWeb,
    answer,
    dk_details,
    dk_error,
    dk_keyword,
)

Build = Callable[[Config], DigiKey]

PACKAGE = Path(cuttape.__file__).parent


def test_the_allowlist_is_the_three_read_endpoints() -> None:
    assert {e.value for e in Endpoint} == {
        ("POST", "https://api.digikey.com/v1/oauth2/token"),
        ("POST", "https://api.digikey.com/products/v4/search/keyword"),
        ("GET", "https://api.digikey.com/products/v4/search/{number}/productdetails"),
    }


def test_only_the_transport_opens_connections() -> None:
    for path in PACKAGE.glob("*.py"):
        source = path.read_text(encoding="utf-8")
        if path.name != "transport.py":
            assert not re.search(
                r"urllib\.request|http\.client|import (socket|subprocess|httpx|requests)", source
            ), path


@pytest.mark.parametrize(
    "number", ["../../../ordering/v3/orders", "a/b?c=d#e", "X/../../keyword", "%2e%2e/x"]
)
def test_a_part_number_stays_one_path_segment(number: str) -> None:
    url = Endpoint.DIGIKEY_DETAILS.url(number)
    assert re.fullmatch(
        r"https://api\.digikey\.com/products/v4/search/[A-Za-z0-9._~%-]+/productdetails", url
    )


@pytest.mark.parametrize("number", ["", ".", ".."])
def test_dot_segments_are_refused(number: str) -> None:
    with pytest.raises(DistributorError):
        Endpoint.DIGIKEY_DETAILS.url(number)


def test_other_endpoints_take_no_number() -> None:
    with pytest.raises(ValueError, match="DIGIKEY_DETAILS"):
        Endpoint.DIGIKEY_KEYWORD.url("x")


def test_short_retry_after_is_waited_for(web: FakeWeb, digikey: DigiKey, clock: Clock) -> None:
    burst = dk_error(429, "BurstLimit exceeded", {"retry-after": "7"})
    web.on(DK_DETAILS_PATH, burst, dk_details())
    assert digikey.part("REG1117-33").parts
    assert clock.slept == [7]


def test_long_retry_after_is_reported(web: FakeWeb, digikey: DigiKey, clock: Clock) -> None:
    web.on(DK_DETAILS_PATH, dk_error(429, "BurstLimit exceeded", {"retry-after": "45"}))
    with pytest.raises(DistributorError) as failure:
        digikey.part("REG1117-33")
    assert (failure.value.code, failure.value.retry_after_s) == (Code.RATE_LIMITED, 45)
    assert clock.slept == []


def test_retries_are_bounded(web: FakeWeb, digikey: DigiKey, clock: Clock) -> None:
    web.on(DK_DETAILS_PATH, answer({}, 503))
    with pytest.raises(DistributorError) as failure:
        digikey.part("REG1117-33")
    assert failure.value.code is Code.UNAVAILABLE
    assert len(web.sent_to(DK_DETAILS_PATH)) == 3
    assert clock.slept == [1, 2]


def test_a_lost_connection_is_retried(web: FakeWeb, digikey: DigiKey) -> None:
    web.on(DK_DETAILS_PATH, UnreachableError("TimeoutError"), dk_details())
    assert digikey.part("REG1117-33").parts


def test_exhausted_quota_stops_calls_until_it_ends(
    web: FakeWeb, digikey: DigiKey, clock: Clock
) -> None:
    daily = dk_error(429, "Daily Ratelimit exceeded", {"retry-after": "5"})
    web.on(DK_DETAILS_PATH, daily, dk_details())
    for _ in range(2):
        with pytest.raises(DistributorError) as failure:
            digikey.part("REG1117-33")
        assert failure.value.code is Code.DAILY_QUOTA
    assert len(web.sent_to(DK_DETAILS_PATH)) == 1
    clock.time += 6
    assert digikey.part("REG1117-33").parts


def test_a_lookup_without_an_answer_gives_up_soon(
    web: FakeWeb, digikey: DigiKey, clock: Clock
) -> None:
    def time_out(_request: Request) -> Response:
        clock.time += TIMEOUT_S
        raise UnreachableError("TimeoutError")

    web.on(DK_DETAILS_PATH, time_out)
    started = clock.time
    with pytest.raises(DistributorError) as failure:
        digikey.part("REG1117-33")
    assert failure.value.code is Code.UNAVAILABLE
    assert len(web.sent_to(DK_DETAILS_PATH)) == 2
    assert clock.time - started <= 25


def test_an_absurd_retry_after_blocks_for_a_day_at_most(
    web: FakeWeb, digikey: DigiKey, clock: Clock
) -> None:
    daily = dk_error(429, "Daily Ratelimit exceeded", {"retry-after": "999999999"})
    web.on(DK_DETAILS_PATH, daily, dk_details())
    with pytest.raises(DistributorError):
        digikey.part("REG1117-33")
    clock.time += 86401
    assert digikey.part("REG1117-33").parts


def test_minute_limit_holds_across_processes(tmp_path: Path, clock: Clock) -> None:
    def limiter() -> RateLimiter:
        path = tmp_path / "calls.json"
        return RateLimiter(path, Limits(2, 100), now=clock.now, sleep=clock.sleep)

    limiter().acquire()
    limiter().acquire()
    with pytest.raises(DistributorError) as failure:
        limiter().acquire()
    assert failure.value.code is Code.RATE_LIMITED
    assert failure.value.retry_after_s == pytest.approx(60, abs=0.1)
    clock.time += 55
    limiter().acquire()
    assert clock.slept == [pytest.approx(5, abs=0.1)]


def test_day_limit(tmp_path: Path, clock: Clock) -> None:
    limiter = RateLimiter(tmp_path / "calls.json", Limits(100, 3), now=clock.now, sleep=clock.sleep)
    for _ in range(3):
        limiter.acquire()
    with pytest.raises(DistributorError) as failure:
        limiter.acquire()
    assert failure.value.code is Code.DAILY_QUOTA
    clock.time += 86401
    limiter.acquire()


def test_retry_after_forms() -> None:
    now = 1_800_000_000.0
    assert retry_after_s({"retry-after": "12"}, now) == 12
    assert retry_after_s({"retry-after": formatdate(now + 90, usegmt=True)}, now) == 90
    assert retry_after_s({"retry-after": "soon"}, now) is None
    assert retry_after_s({}, now) is None


def test_secrets_are_redacted_from_errors(web: FakeWeb, digikey: DigiKey) -> None:
    # DigiKey sends back all that a request to it held, as it is and URL-encoded.
    def echo(request: Request) -> str:
        encoded = urllib.parse.quote_plus(CLIENT_SECRET)
        return " ".join([*request.headers.values(), CLIENT_SECRET, encoded])

    web.on(DK_KEYWORD_PATH, lambda r: dk_error(400, echo(r)))
    with pytest.raises(DistributorError) as failure:
        digikey.search("x", 1, in_stock=False)
    shown = "".join(traceback.format_exception(failure.value))
    assert "<redacted>" in shown
    for secret in (*SECRETS, "token-1", "test-client-secret"):
        assert secret not in shown


def test_request_repr_has_no_secret(web: FakeWeb, digikey: DigiKey) -> None:
    web.on(DK_DETAILS_PATH, dk_details())
    digikey.part("REG1117-33")
    shown = repr(web.requests)
    for secret in (*SECRETS, "token-1"):
        assert secret not in shown


def test_part_data_is_not_stored(web: FakeWeb, digikey: DigiKey, config: Config) -> None:
    web.on(DK_DETAILS_PATH, dk_details())
    web.on(DK_KEYWORD_PATH, dk_keyword())
    digikey.part("REG1117-33")
    stored = {p.name: p.read_text(encoding="utf-8") for p in config.state_dir.iterdir()}
    assert set(stored) == {"digikey_calls.json", "digikey_calls.lock", "digikey_token.json"}
    assert "REG1117" not in "".join(stored.values())
    assert set(json.loads(stored["digikey_calls.json"])) == {"calls", "blocked_until"}


class _Handler(http.server.BaseHTTPRequestHandler):
    seen: list[str]

    def do_POST(self) -> None:
        self.seen.append(self.path)
        self.rfile.read(int(self.headers.get("Content-Length", 0)))
        status = 302 if self.path.startswith("/redirect") else 429
        self.send_response(status)
        self.send_header("Location", "/stolen")
        self.send_header("Retry-After", "3")
        self.end_headers()
        self.wfile.write(b'{"a": 1}')

    def log_message(self, format: str, *args: object) -> None:
        pass


@pytest.fixture
def server() -> Iterator[str]:
    _Handler.seen = []
    with http.server.ThreadingHTTPServer(("127.0.0.1", 0), _Handler) as httpd:
        threading.Thread(target=httpd.serve_forever, daemon=True).start()
        yield f"http://127.0.0.1:{httpd.server_port}"
        httpd.shutdown()


def test_http_client_returns_error_answers(server: str) -> None:
    response = urllib_send(Request("POST", f"{server}/x", {}, b"{}"))
    assert (response.status, response.headers["retry-after"]) == (429, "3")
    assert response.json() == {"a": 1}


def test_http_client_does_not_follow_redirects(server: str) -> None:
    assert urllib_send(Request("POST", f"{server}/redirect", {}, b"{}")).status == 302
    assert _Handler.seen == ["/redirect"]


@pytest.mark.parametrize("url", ["http://127.0.0.1:1/?key={}", "http://127.0.0.1/ \n?k={}"])
def test_http_client_errors_do_not_quote_the_url(url: str) -> None:
    with pytest.raises(UnreachableError) as failure:
        urllib_send(Request("POST", url.format(CLIENT_SECRET), {}, b"{}"))
    assert CLIENT_SECRET not in "".join(traceback.format_exception(failure.value))
