"""
The endpoint allowlist, retries, rate limits, redaction and the real HTTP client.
"""

import http.server
import json
import re
import subprocess
import sys
import threading
import traceback
import urllib.parse
from collections.abc import Iterator
from email.utils import formatdate
from pathlib import Path

import pytest

import cuttape
from cuttape import suppliers, transport
from cuttape.config import Config
from cuttape.errors import Code, SupplierError
from cuttape.state import Limits, RateLimiter
from cuttape.suppliers import SUPPLIERS
from cuttape.suppliers.digikey import Api, DigiKey
from cuttape.transport import (
    TIMEOUT_S,
    Effect,
    Endpoint,
    Request,
    Response,
    Transport,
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

PACKAGE = Path(cuttape.__file__).parent


def test_every_request_this_program_can_make() -> None:
    made = {
        (e.effect.value, e.method, e.value[1])
        for entry in SUPPLIERS.values()
        for e in sys.modules[entry.client.__module__].Api
    }
    mouser, lcsc = "https://api.mouser.com/api/v1", "https://api.lcsc.com/rest/api/agent"
    mcmaster = "https://api.mcmaster.com/v1"
    digikey = "https://api.digikey.com/products/v4/search"
    assert made == {
        ("read", "POST", "https://api.digikey.com/v1/oauth2/token"),
        ("read", "POST", f"{digikey}/keyword"),
        ("read", "GET", f"{digikey}/categories"),
        ("read", "GET", f"{digikey}/{{number}}/productdetails"),
        ("read", "GET", f"{digikey}/{{number}}/media"),
        ("account", "POST", "https://api.digikey.com/mylists/v1/lists"),
        ("account", "POST", "https://api.digikey.com/mylists/v1/lists/{number}/parts"),
        ("read", "GET", "https://api.digikey.com/mylists/v1/lists/{number}/parts"),
        ("read", "GET", "https://api.digikey.com/orderstatus/v4/salesorder/{number}"),
        ("read", "GET", "https://api.digikey.com/orderstatus/v4/orders"),
        ("read", "GET", "https://api.digikey.com/Barcoding/v3/ProductBarcodes/{number}"),
        ("read", "GET", "https://api.digikey.com/Barcoding/v3/Product2DBarcodes/{number}"),
        ("read", "GET", f"{digikey}/{{number}}/substitutions"),
        ("read", "GET", f"{digikey}/{{number}}/associations"),
        ("read", "POST", f"{mouser}/search/keyword"),
        ("read", "POST", f"{mouser}/search/partnumber"),
        ("read", "GET", f"{mouser}/cart"),
        ("account", "POST", f"{mouser}/cart/items/insert"),
        ("read", "POST", f"{mouser}/order/options/query"),
        ("read", "POST", f"{mouser}/order"),
        ("order", "POST", f"{mouser}/order"),
        ("read", "GET", f"{mouser}/orderhistory/webOrderNumber"),
        ("read", "GET", f"{lcsc}/product/v1/keywordsearch"),
        ("read", "GET", f"{lcsc}/product/v1/productdetails"),
        ("account", "POST", f"{lcsc}/cart/v1/create"),
        ("read", "GET", f"{lcsc}/cart/v1/search/product"),
        ("read", "GET", f"{lcsc}/order/management/v1/search"),
        ("read", "GET", f"{lcsc}/order/management/v1/search/detail"),
        ("read", "GET", "https://www.automationdirect.com/rest/v1/products/{number}"),
        ("read", "POST", f"{mcmaster}/login"),
        ("read", "GET", f"{mcmaster}/products/{{number}}"),
        ("read", "GET", f"{mcmaster}/products/{{number}}/price"),
        ("read", "GET", f"{mcmaster}/cad/{{path}}"),
        ("read", "GET", f"{mcmaster}/datasheets/{{path}}"),
        ("read", "GET", f"{mcmaster}/images/{{path}}"),
        ("account", "PUT", f"{mcmaster}/products"),
        ("account", "DELETE", f"{mcmaster}/products"),
    }


def test_only_the_transport_opens_connections() -> None:
    for path in PACKAGE.rglob("*.py"):
        source = path.read_text(encoding="utf-8")
        if path.name != "transport.py":
            assert not re.search(
                r"urllib\.request|http\.client|import (socket|subprocess|httpx|requests)", source
            ), path


@pytest.mark.parametrize(
    "number", ["../../../ordering/v3/orders", "a/b?c=d#e", "X/../../keyword", "%2e%2e/x"]
)
def test_a_part_number_stays_one_path_segment(number: str) -> None:
    url = Api.DETAILS.url(number=number)
    assert re.fullmatch(
        r"https://api\.digikey\.com/products/v4/search/[A-Za-z0-9._~%-]+/productdetails", url
    )


@pytest.mark.parametrize("number", ["", ".", ".."])
def test_dot_segments_are_refused(number: str) -> None:
    with pytest.raises(SupplierError):
        Api.DETAILS.url(number=number)


def test_other_endpoints_take_no_number() -> None:
    with pytest.raises(ValueError, match="do not fit"):
        Api.KEYWORD.url(number="x")


class Change(Endpoint):
    """
    A request that changes an account.
    """

    MAKE = ("POST", "https://x.example/change", Effect.ACCOUNT)


def accept(response: Response, retry_after_s: float | None) -> SupplierError | None:
    return None


def test_only_the_allowed_kinds_of_calls_are_made(web: FakeWeb, tmp_path: Path) -> None:
    web.on("/change", answer({}))
    limiter = RateLimiter(tmp_path / "calls.json", Limits(10, 10))
    with pytest.raises(SupplierError) as failure:
        Transport(limiter, web).call(Change.MAKE, accept)
    assert failure.value.code is Code.NOT_ALLOWED
    assert web.requests == []
    Transport(limiter, web, allow=(Effect.ACCOUNT,)).call(Change.MAKE, accept)
    assert len(web.requests) == 1


def test_a_change_without_an_answer_is_not_repeated(web: FakeWeb, tmp_path: Path) -> None:
    web.on("/change", answer({}, 502))
    limiter = RateLimiter(tmp_path / "calls.json", Limits(10, 10))
    with pytest.raises(SupplierError) as failure:
        Transport(limiter, web, allow=(Effect.ACCOUNT,)).call(Change.MAKE, accept)
    assert failure.value.code is Code.UNCERTAIN
    assert len(web.requests) == 1


def test_short_retry_after_is_waited_for(web: FakeWeb, digikey: DigiKey, clock: Clock) -> None:
    burst = dk_error(429, "BurstLimit exceeded", {"retry-after": "7"})
    web.on(DK_DETAILS_PATH, burst, dk_details())
    assert digikey.part("REG1117-33").parts
    assert clock.slept == [7]


def test_long_retry_after_is_reported(web: FakeWeb, digikey: DigiKey, clock: Clock) -> None:
    web.on(DK_DETAILS_PATH, dk_error(429, "BurstLimit exceeded", {"retry-after": "45"}))
    with pytest.raises(SupplierError) as failure:
        digikey.part("REG1117-33")
    assert (failure.value.code, failure.value.retry_after_s) == (Code.RATE_LIMITED, 45)
    assert clock.slept == []


def test_retries_are_bounded(web: FakeWeb, digikey: DigiKey, clock: Clock) -> None:
    web.on(DK_DETAILS_PATH, answer({}, 503))
    with pytest.raises(SupplierError) as failure:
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
        with pytest.raises(SupplierError) as failure:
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
    with pytest.raises(SupplierError) as failure:
        digikey.part("REG1117-33")
    assert failure.value.code is Code.UNAVAILABLE
    assert len(web.sent_to(DK_DETAILS_PATH)) == 2
    assert clock.time - started <= 25


def test_an_absurd_retry_after_blocks_for_a_day_at_most(
    web: FakeWeb, digikey: DigiKey, clock: Clock
) -> None:
    daily = dk_error(429, "Daily Ratelimit exceeded", {"retry-after": "999999999"})
    web.on(DK_DETAILS_PATH, daily, dk_details())
    with pytest.raises(SupplierError):
        digikey.part("REG1117-33")
    clock.time += 86401
    assert digikey.part("REG1117-33").parts


def test_minute_limit_holds_across_processes(tmp_path: Path, clock: Clock) -> None:
    def limiter() -> RateLimiter:
        path = tmp_path / "calls.json"
        return RateLimiter(path, Limits(2, 100), now=clock.now, sleep=clock.sleep)

    limiter().acquire()
    limiter().acquire()
    with pytest.raises(SupplierError) as failure:
        limiter().acquire()
    assert failure.value.code is Code.RATE_LIMITED
    assert failure.value.retry_after_s == pytest.approx(60, abs=0.1)
    clock.time += 55
    limiter().acquire()
    assert clock.slept == [pytest.approx(5, abs=0.1)]


def test_limits_hold_for_processes_at_the_same_time(tmp_path: Path) -> None:
    code = (
        "import sys; from pathlib import Path; from cuttape.state import Limits, RateLimiter\n"
        "for _ in range(40): RateLimiter(Path(sys.argv[1]), Limits(10000, 10000)).acquire()"
    )
    path = tmp_path / "calls.json"
    running = [subprocess.Popen([sys.executable, "-c", code, str(path)]) for _ in range(4)]
    assert [p.wait() for p in running] == [0] * 4
    assert len(json.loads(path.read_text())["calls"]) == 160


def test_mcmaster_is_connected_with_its_certificate(config: Config) -> None:
    with pytest.raises(SupplierError, match=r"mcmaster_certificate\.pem"):
        suppliers.connect(config, "mcmaster").part("4936K451")


def test_day_limit(tmp_path: Path, clock: Clock) -> None:
    limiter = RateLimiter(tmp_path / "calls.json", Limits(100, 3), now=clock.now, sleep=clock.sleep)
    for _ in range(3):
        limiter.acquire()
    with pytest.raises(SupplierError) as failure:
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
    with pytest.raises(SupplierError) as failure:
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

    def do_GET(self) -> None:
        self.do_POST()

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


def test_http_client_says_what_failed() -> None:
    with pytest.raises(UnreachableError, match="ConnectionRefusedError"):
        urllib_send(Request("GET", "http://127.0.0.1:1/", {}, None))


def test_a_huge_answer_is_not_read_to_the_end(server: str, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(transport, "_MAX_BODY_BYTES", 3)
    with pytest.raises(UnreachableError, match="more than"):
        urllib_send(Request("GET", f"{server}/x", {}, None))


def test_http_client_does_not_follow_redirects(server: str) -> None:
    assert urllib_send(Request("POST", f"{server}/redirect", {}, b"{}")).status == 302
    assert _Handler.seen == ["/redirect"]


@pytest.mark.parametrize("url", ["http://127.0.0.1:1/?key={}", "http://127.0.0.1/ \n?k={}"])
def test_http_client_errors_do_not_quote_the_url(url: str) -> None:
    with pytest.raises(UnreachableError) as failure:
        urllib_send(Request("POST", url.format(CLIENT_SECRET), {}, b"{}"))
    assert CLIENT_SECRET not in "".join(traceback.format_exception(failure.value))
