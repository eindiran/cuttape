"""
Downloads: which files are saved, under which names, and from where they may come.
"""

import socket
from pathlib import Path
from typing import Any

import pytest

from cuttape import files
from cuttape.errors import Code, SupplierError
from cuttape.model import FileKind, RemoteFile
from cuttape.transport import Request, Response, fetch_public, is_public, public_send

SHEET = RemoteFile(FileKind.DATASHEET, "datasheet", url="https://x.example/a/../../evil.pdf")
STEP = RemoteFile(FileKind.CAD, "3-D STEP", url="https://x.example/v1/cad/x.STEP")
DWG = RemoteFile(FileKind.CAD, "2-D DWG", url="https://x.example/v1/cad/x.DWG")


class Client:
    """
    A supplier whose files all have one content.
    """

    name = "digikey"

    def __init__(self, content: bytes, kind: str = "application/octet-stream") -> None:
        self.response = Response(200, {"content-type": kind}, content)

    def fetch(self, _file: RemoteFile) -> Response:
        return self.response


def test_the_name_is_ours_and_stays_in_the_directory(tmp_path: Path) -> None:
    path = files.save(Client(b"%PDF-1.7 x"), "../../A/B#1", SHEET, tmp_path)
    assert path == tmp_path / "digikey-A_B-1-datasheet.pdf"
    assert path.read_bytes() == b"%PDF-1.7 x"
    assert files.save(Client(b"ISO-10303-21;"), "4936K451", STEP, tmp_path).suffix == ".step"
    assert files.save(Client(b"AC1032"), "4936K451", DWG, tmp_path).suffix == ".dwg"
    other = RemoteFile(FileKind.CAD, "3-D SAT", url="https://x.example/v1/cad/x.SAT")
    assert files.save(Client(b"700 0 1"), "4936K451", other, tmp_path).suffix == ".sat"
    names = {files.save(Client(b"%PDF-"), n, SHEET, tmp_path).name for n in ("DS1307", "DS1307+")}
    assert len(names) == 2


def test_existing_files_are_kept_unless_replaced(tmp_path: Path) -> None:
    files.save(Client(b"%PDF-1"), "A", SHEET, tmp_path)
    with pytest.raises(SupplierError, match="exists already"):
        files.save(Client(b"%PDF-2"), "A", SHEET, tmp_path)
    assert (
        files.save(Client(b"%PDF-2"), "A", SHEET, tmp_path, replace=True).read_bytes() == b"%PDF-2"
    )


def test_a_web_page_is_not_saved_as_a_datasheet(tmp_path: Path) -> None:
    page = Client(b"<!DOCTYPE html><html>robot check", "text/html; charset=utf-8")
    with pytest.raises(SupplierError, match="Open it in a browser") as failure:
        files.save(page, "A", SHEET, tmp_path)
    assert failure.value.code is Code.FORBIDDEN
    assert list(tmp_path.iterdir()) == []


@pytest.mark.parametrize(
    "content", [b"", b"Access denied", b"\x1f\x8b\x08", b'{"error":"gone"}', b"\xef\xbb\xbf<html>x"]
)
def test_what_is_no_datasheet_is_refused(tmp_path: Path, content: bytes) -> None:
    with pytest.raises(SupplierError, match="browser"):
        files.save(Client(content), "A", SHEET, tmp_path)
    assert list(tmp_path.iterdir()) == []


def test_an_image_is_known_by_its_content(tmp_path: Path) -> None:
    photo = RemoteFile(FileKind.IMAGE, "image", url="https://x.example/a.jpg")
    webp = Client(b"RIFF\x00\x00\x00\x00WEBPVP8 ")
    assert files.save(webp, "A", photo, tmp_path).suffix == ".webp"
    other = RemoteFile(FileKind.IMAGE, "image", url="https://x.example/a.webp")
    with pytest.raises(SupplierError):
        files.save(Client(b"Access denied"), "B", other, tmp_path)


def test_a_cad_file_has_the_promised_format(tmp_path: Path) -> None:
    with pytest.raises(SupplierError, match="not a step"):
        files.save(Client(b"Access denied"), "A", STEP, tmp_path)


def test_files_with_one_label_get_different_names() -> None:
    photo = RemoteFile(FileKind.IMAGE, "Image", url="https://x.example/v1/images/a.png")
    found = files.chosen([photo, photo, photo], None, None)
    assert [f.label for f in found] == ["Image", "Image #2", "Image #3"]


def test_missing_directory(tmp_path: Path) -> None:
    with pytest.raises(SupplierError, match="not a directory"):
        files.save(Client(b"%PDF-"), "A", SHEET, tmp_path / "none")


def test_choosing_files() -> None:
    assert files.chosen([SHEET, STEP, DWG], FileKind.CAD, "step") == [STEP]
    assert files.chosen([SHEET, STEP, DWG], None, None) == [SHEET, STEP, DWG]
    with pytest.raises(SupplierError, match="The supplier has: cad"):
        files.chosen([STEP], FileKind.IMAGE, None)


@pytest.fixture
def hosts(monkeypatch: pytest.MonkeyPatch) -> dict[str, str]:
    known = {"files.example": "93.184.216.34", "inside.example": "10.0.0.5"}

    def resolve(host: str, port: int, **_: Any) -> list[Any]:
        return [(socket.AF_INET, socket.SOCK_STREAM, 6, "", (known.get(host, host), port))]

    monkeypatch.setattr(socket, "getaddrinfo", resolve)
    return known


@pytest.mark.usefixtures("hosts")
def test_redirects_are_followed_without_credentials() -> None:
    sent: list[Request] = []

    def send(request: Request) -> Response:
        sent.append(request)
        if request.url.endswith("/a"):
            return Response(302, {"location": "/b.pdf"}, b"")
        return Response(200, {}, b"%PDF-")

    assert fetch_public("https://files.example/a", send).body == b"%PDF-"
    assert sent[1].url == "https://files.example/b.pdf"
    assert all(set(r.headers) == {"User-Agent", "Accept"} for r in sent)


@pytest.mark.usefixtures("hosts")
@pytest.mark.parametrize(
    "target",
    [
        "http://127.0.0.1/",
        "https://inside.example/",
        "http://169.254.169.254/",
        "file:///etc/hosts",
    ],
)
def test_private_addresses_are_refused(target: str) -> None:
    def redirect_first(request: Request) -> Response:
        if request.url == "https://files.example/":
            return Response(302, {"location": target}, b"")
        return public_send(request)

    for url in (target, "https://files.example/"):
        with pytest.raises(SupplierError) as failure:
            fetch_public(url, redirect_first)
        assert failure.value.code is Code.BAD_RESPONSE


def test_the_checked_address_is_the_one_connected_to(monkeypatch: pytest.MonkeyPatch) -> None:
    answers = iter(["93.184.216.34", "127.0.0.1"])
    reached: list[str] = []

    def resolve(_host: str, port: int, **_: Any) -> list[Any]:
        return [(socket.AF_INET, socket.SOCK_STREAM, 6, "", (next(answers), port))]

    def connect(address: tuple[str, int], _timeout: float) -> socket.socket:
        reached.append(address[0])
        raise ConnectionRefusedError

    monkeypatch.setattr(socket, "getaddrinfo", resolve)
    monkeypatch.setattr(socket, "create_connection", connect)
    with pytest.raises(SupplierError, match="does not answer"):
        fetch_public("http://files.example/a.pdf")
    assert reached == ["93.184.216.34"]


@pytest.mark.parametrize(
    "address",
    [
        "10.0.0.1",
        "127.0.0.1",
        "224.0.0.1",
        "::1",
        "::ffff:10.0.0.1",
        "64:ff9b::a00:1",
        "2002:a00:1::",
    ],
)
def test_what_is_not_public(address: str) -> None:
    assert not is_public(address)
    assert is_public("93.184.216.34")
    assert is_public("2606:2800:220:1:248:1893:25c8:1946")


def test_odd_addresses() -> None:
    with pytest.raises(SupplierError, match="not a web address"):
        fetch_public("https://[bad/a.pdf")
    sent: list[str] = []

    def send(request: Request) -> Response:
        sent.append(request.url)
        return Response(200, {}, b"%PDF-")

    fetch_public("https://files.example/a b/\u00b5%20c.pdf?x=1&y=a b", send)
    assert sent == ["https://files.example/a%20b/%C2%B5%20c.pdf?x=1&y=a%20b"]


@pytest.mark.usefixtures("hosts")
def test_missing_files_and_loops() -> None:
    with pytest.raises(SupplierError, match="HTTP 404"):
        fetch_public("https://files.example/", lambda _: Response(404, {}, b""))
    with pytest.raises(SupplierError, match="redirects too often"):
        fetch_public("https://files.example/", lambda _: Response(301, {"location": "/"}, b""))
