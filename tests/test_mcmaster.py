"""
McMaster-Carr: login, subscriptions, conversion, and the client certificate. The answers are
the examples of https://www.mcmaster.com/help/api/.
"""

import http.server
import json
import shutil
import ssl
import subprocess
import threading
from collections.abc import Iterator
from pathlib import Path
from typing import Any

import pytest

from cuttape.config import Config
from cuttape.errors import Code, SupplierError
from cuttape.model import FileKind, RemoteFile
from cuttape.suppliers import Connect, mcmaster
from cuttape.suppliers.mcmaster import CertificateSend, McMaster
from cuttape.transport import Effect, Request, Response
from fakes import Clock, FakeWeb, answer, body

LOGIN = "/v1/login"
PRODUCTS = "/v1/products"
PART = "/v1/products/4936K451"
PRICE = "/v1/products/4936K451/price"
PRODUCT = {
    "PartNumber": "4936K451",
    "ProductStatus": "Active",
    "FamilyDescription": "Compact Extreme-Pressure Steel Pipe Fitting",
    "DetailDescription": "Adapter, 1/2 NPT Female, M20 x 1.5mm Male Thread",
    "Links": [{"Key": "Price", "Value": "/v1/products/4936K451/price"}],
}
DISCONTINUED = {
    "PartNumber": "1149A81",
    "ProductStatus": "Discontinued",
    "Links": [{"Key": "SuggestedProduct", "Value": "https://www.mcmaster.com/15185A41"}],
    "SuggestedProductDifferences": [
        {
            "Attribute": "Material",
            "DiscontinuedProductValue": "Plastic",
            "SuggestedProductValue": "Stainless Steel",
        }
    ],
}
EACH = [{"Amount": 3.46, "MinimumQuantity": 1, "UnitOfMeasure": "Each"}]


def error(status: int, message: str, description: str) -> Response:
    content = {"ErrorCode": status, "ErrorMessage": message, "ErrorDescription": description}
    return answer(content, status)


def login(token: str = "token-1") -> Response:
    # 24 hours after the start of the fake clock.
    return answer({"AuthToken": token, "ExpirationTS": "2027-01-16T08:00:00.6227667Z"})


EXPIRED = error(403, "EXPIRED_AUTHORIZATION_TOKEN", "Invalid authorization token: token-1.")
NOT_SUBSCRIBED = error(
    403, "NOT_SUBSCRIBED_TO_PRODUCT", "You are not subscribed to this product: 4936K451"
)


@pytest.fixture
def client(connect: Connect, config: Config, web: FakeWeb) -> McMaster:
    web.on(LOGIN, login())
    return connect(config, "mcmaster", (Effect.READ, Effect.ACCOUNT))


def test_part_is_converted(web: FakeWeb, client: McMaster) -> None:
    web.on(PART, answer(PRODUCT))
    web.on(PRICE, answer(EACH))
    matches = client.part("4936k451")
    (part,) = matches.parts
    assert part.description == (
        "Compact Extreme-Pressure Steel Pipe Fitting; "
        "Adapter, 1/2 NPT Female, M20 x 1.5mm Male Thread"
    )
    assert (part.stock, part.lead_time_days, part.lifecycle) == (None, None, "Active")
    assert part.product_url == "https://www.mcmaster.com/4936K451/"
    (offer,) = part.offers
    assert (offer.packaging, offer.min_order_quantity) == ("Each", 1)
    assert offer.price_breaks == [(1, 3.46)]
    assert (matches.currency, matches.notes) == (None, [])
    assert body(web.requests[0]) == {"UserName": "a-user", "Password": "a-pass/+"}
    assert web.requests[1].headers["Authorization"] == "Bearer token-1"


def test_prices_per_pack_and_per_piece_are_separate_offers(web: FakeWeb, client: McMaster) -> None:
    prices = [
        {"Amount": 9.0, "MinimumQuantity": 10, "UnitOfMeasure": "Pack of 100"},
        {"Amount": 10.0, "MinimumQuantity": 1, "UnitOfMeasure": "Pack of 100"},
        *EACH,
    ]
    web.on(PART, answer(PRODUCT))
    web.on(PRICE, answer(prices))
    offers = client.part("4936K451").parts[0].offers
    assert [(o.packaging, o.price_breaks) for o in offers] == [
        ("Pack of 100", [(1, 10.0), (10, 9.0)]),
        ("Each", [(1, 3.46)]),
    ]


def test_unsubscribed_part_changes_nothing_by_default(web: FakeWeb, client: McMaster) -> None:
    web.on(PART, NOT_SUBSCRIBED)
    with pytest.raises(SupplierError, match="cuttape subscribe 4936K451") as failure:
        client.part("4936K451")
    assert failure.value.code is Code.NOT_SUBSCRIBED
    assert {r.method for r in web.requests} == {"POST", "GET"}


def test_subscribe_and_unsubscribe(web: FakeWeb, client: McMaster) -> None:
    web.on(PRODUCTS, answer(PRODUCT, 201), Response(204, {}, b""))
    client.subscribe("4936k451")
    client.unsubscribe("4936K451")
    sent = [r for r in web.requests if r.url.endswith(PRODUCTS)]
    assert [r.method for r in sent] == ["PUT", "DELETE"]
    assert all(body(r) == {"URL": "https://mcmaster.com/4936K451"} for r in sent)


def test_a_client_for_reading_cannot_subscribe(
    web: FakeWeb, connect: Connect, config: Config
) -> None:
    web.on(LOGIN, login())
    with pytest.raises(SupplierError) as failure:
        connect(config, "mcmaster", (Effect.READ,)).subscribe("4936K451")
    assert failure.value.code is Code.NOT_ALLOWED
    assert not web.sent_to(PRODUCTS)


def test_files(web: FakeWeb, client: McMaster) -> None:
    links = [
        {"Key": "Price", "Value": PRICE},
        {"Key": "Image", "Value": "/v1/images/a/4936k451@1x_6.png"},
        {"Key": "3-D STEP", "Value": "/v1/cad/library/2018/4936K451_STEEL%20FITTING.STEP"},
        {"Key": "Data Sheet", "Value": "/v1/datasheets/x.pdf"},
    ]
    web.on(PART, answer({**PRODUCT, "Links": links}))
    found = client.files("4936K451").files
    assert [(f.kind, f.label) for f in found] == [
        ("image", "Image"),
        ("cad", "3-D STEP"),
        ("datasheet", "Data Sheet"),
    ]
    web.on("STEEL%20FITTING.STEP", Response(200, {}, b"ISO-10303-21;"))
    assert client.fetch(found[1]).body == b"ISO-10303-21;"
    assert web.requests[-1].headers["Authorization"] == "Bearer token-1"


def test_file_paths_are_escaped(web: FakeWeb, client: McMaster) -> None:
    web.on(".STEP", Response(200, {}, b"ISO-10303-21;"))
    client.fetch(RemoteFile(FileKind.CAD, "x", path="/v1/cad/a%20b/C (1,2)?x#y.STEP"))
    assert web.requests[-1].url.endswith("/v1/cad/a%20b/C%20(1,2)%3Fx%23y.STEP")


@pytest.mark.parametrize("path", ["/v1/cad/../login", "/v1/cad/a/%2e%2e/b", "/v1/cad/", "/v2/x"])
def test_odd_file_paths_are_not_followed(web: FakeWeb, client: McMaster, path: str) -> None:
    with pytest.raises(SupplierError):
        client.fetch(RemoteFile(FileKind.CAD, "x", path=path))
    assert all(r.url.endswith(LOGIN) for r in web.requests)


def test_discontinued_part_names_its_replacement(web: FakeWeb, client: McMaster) -> None:
    web.on("/v1/products/1149A81", answer(DISCONTINUED))
    matches = client.part("1149A81")
    (part,) = matches.parts
    assert (part.lifecycle, part.manufacturer_part_number) == ("Discontinued", None)
    assert (part.offers[0].supplier_part_number, part.offers[0].price_breaks) == ("1149A81", [])
    assert matches.notes == [
        "Discontinued. McMaster-Carr suggests 15185A41: "
        "Material is Stainless Steel instead of Plastic."
    ]


def test_unknown_part_is_no_match(web: FakeWeb, client: McMaster) -> None:
    web.on(PART, error(400, "BAD_REQUEST", "Invalid part number: 4936K451"))
    matches = client.part("4936K451")
    assert matches.parts == []
    assert "no part" in matches.notes[0]


def test_expired_token_is_renewed_once(web: FakeWeb, client: McMaster) -> None:
    web.on(LOGIN, login("token-1"), login("token-2"))
    web.on(PART, EXPIRED, answer(DISCONTINUED))
    client.part("4936K451")
    sent = [r.headers["Authorization"] for r in web.sent_to(PART)]
    assert sent == ["Bearer token-1", "Bearer token-2"]


def test_token_is_kept_for_a_day(web: FakeWeb, client: McMaster, clock: Clock) -> None:
    web.on(PART, answer(DISCONTINUED))
    client.part("4936K451")
    clock.time += 23 * 3600
    client.part("4936K451")
    assert len(web.sent_to(LOGIN)) == 1
    clock.time += 3600
    client.part("4936K451")
    assert len(web.sent_to(LOGIN)) == 2


def test_failed_login_is_not_repeated(web: FakeWeb, client: McMaster) -> None:
    web.on(LOGIN, error(401, "LOGIN_FAILED", "Incorrect username or password. a-user a-pass/+"))
    with pytest.raises(SupplierError) as failure:
        client.part("4936K451")
    assert failure.value.code is Code.AUTH
    assert len(web.requests) == 1
    assert "a-user" not in failure.value.message
    assert "a-pass" not in failure.value.message


@pytest.mark.parametrize("number", ["../login", "91290A115/price", "a b", "9" * 21, "\u0661"])
def test_only_part_numbers_are_sent(web: FakeWeb, client: McMaster, number: str) -> None:
    with pytest.raises(SupplierError) as failure:
        client.part(number)
    assert failure.value.code is Code.INVALID_QUERY
    assert web.requests == []


class _Handler(http.server.BaseHTTPRequestHandler):
    def do_GET(self) -> None:
        certificate: Any = self.connection
        self.send_response(200)
        self.end_headers()
        self.wfile.write(json.dumps(certificate.getpeercert()["subject"]).encode())

    def log_message(self, format: str, *args: object) -> None:
        pass


def _openssl(directory: Path, *args: str) -> None:
    subprocess.run(["openssl", *args], cwd=directory, check=True, capture_output=True)


@pytest.fixture
def tls_server(tmp_path: Path, config: Config, monkeypatch: pytest.MonkeyPatch) -> Iterator[str]:
    """
    A server that wants a client certificate, and that certificate in the config directory
    as one PEM file with an encrypted key.
    """
    if not shutil.which("openssl"):
        pytest.skip("needs the openssl command")
    for name, extra in (
        ("server", ["-addext", "subjectAltName=IP:127.0.0.1", "-nodes"]),
        ("client", ["-passout", "pass:cert-pass"]),
    ):
        _openssl(
            tmp_path,
            *("req", "-x509", "-newkey", "rsa:2048", "-days", "2", "-subj", f"/CN={name}"),
            *("-keyout", f"{name}.key", "-out", f"{name}.crt", *extra),
        )
    pem = config.config_dir / "mcmaster_certificate.pem"
    pem.write_text((tmp_path / "client.crt").read_text() + (tmp_path / "client.key").read_text())
    pem.chmod(0o600)
    monkeypatch.setenv("SSL_CERT_FILE", str(tmp_path / "server.crt"))
    context = ssl.SSLContext(ssl.PROTOCOL_TLS_SERVER)
    context.load_cert_chain(tmp_path / "server.crt", tmp_path / "server.key")
    context.load_verify_locations(tmp_path / "client.crt")
    context.verify_mode = ssl.CERT_REQUIRED
    with http.server.ThreadingHTTPServer(("127.0.0.1", 0), _Handler) as httpd:
        httpd.socket = context.wrap_socket(httpd.socket, server_side=True)
        threading.Thread(target=httpd.serve_forever, daemon=True).start()
        yield f"https://127.0.0.1:{httpd.server_port}/"
        httpd.shutdown()


def _password(config: Config, value: str) -> None:
    path = config.config_dir / "mcmaster_certificate_password"
    path.write_text(value, encoding="utf-8")
    path.chmod(0o600)


def test_client_certificate_is_presented(tls_server: str, config: Config) -> None:
    _password(config, "cert-pass")
    response = CertificateSend(config)(Request("GET", tls_server, {}, None))
    assert response.status == 200
    assert b"client" in response.body


def test_wrong_certificate_password_is_a_config_failure(tls_server: str, config: Config) -> None:
    _password(config, "wrong-pass")
    with pytest.raises(SupplierError, match="certificate") as failure:
        CertificateSend(config)(Request("GET", tls_server, {}, None))
    assert failure.value.code is Code.NOT_CONFIGURED
    assert "wrong-pass" not in failure.value.message


def test_missing_certificate_is_named(config: Config) -> None:
    with pytest.raises(SupplierError, match=r"mcmaster_certificate\.pem"):
        CertificateSend(config)(Request("GET", "https://127.0.0.1:1/", {}, None))


def test_certificate_is_loaded_once_across_threads(
    config: Config, monkeypatch: pytest.MonkeyPatch
) -> None:
    pem = config.config_dir / "mcmaster_certificate.pem"
    pem.write_text("dummy", encoding="utf-8")
    pem.chmod(0o600)
    _password(config, "cert-pass")
    loads = 0
    started = threading.Event()
    finish = threading.Event()

    class FakeContext:
        post_handshake_auth = False

        def load_cert_chain(self, _path: Any, *, password: str) -> None:
            nonlocal loads
            loads += 1
            started.set()
            finish.wait(timeout=5)
            assert password == "cert-pass"

    monkeypatch.setattr(ssl, "create_default_context", FakeContext)
    monkeypatch.setattr(mcmaster, "urllib_send", lambda _req, _ctx: Response(200, {}, b"ok"))
    sender = CertificateSend(config)
    results: list[int] = []

    def call() -> None:
        results.append(sender(Request("GET", "https://api.mcmaster.com/v1/x", {}, None)).status)

    first = threading.Thread(target=call)
    second = threading.Thread(target=call)
    first.start()
    assert started.wait(timeout=5)
    second.start()
    finish.set()
    first.join(timeout=5)
    second.join(timeout=5)
    assert loads == 1
    assert results == [200, 200]
