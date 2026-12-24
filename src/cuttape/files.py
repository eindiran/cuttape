"""
Saving the files a supplier has for a part.
"""

from __future__ import annotations

import dataclasses
import re
import urllib.parse
from pathlib import Path
from typing import TYPE_CHECKING, Any

from cuttape.errors import Code, SupplierError
from cuttape.model import FileKind, PartFiles, RemoteFile

if TYPE_CHECKING:
    from collections.abc import Sequence

    from cuttape.transport import Response

# How files begin, and the extension they get. A supplier's file name is not used.
_SIGNATURES = (
    (b"%PDF-", "pdf"),
    (b"\x89PNG\r\n\x1a\n", "png"),
    (b"\xff\xd8\xff", "jpg"),
    (b"GIF8", "gif"),
    (b"ISO-10303-21", "step"),
    (b"AC10", "dwg"),
    (b"PK\x03\x04", "zip"),
    (b"{", "json"),
)
_DATASHEETS = {"pdf", "zip"}
_IMAGES = {"png", "jpg", "gif", "webp"}
# Extensions taken from the address for formats without a signature above.
_BY_ADDRESS = {"dxf", "igs", "iges", "sat", "sldprt", "stl", "x_t"}


def listing(part: PartFiles) -> dict[str, Any]:
    """
    The files of a part as a JSON document.
    """
    return {
        "number": part.number,
        "notes": part.notes,
        "files": [{"kind": str(f.kind), "label": f.label, "url": f.url} for f in part.files],
    }


def chosen(
    files: Sequence[RemoteFile], kind: FileKind | None, containing: str | None
) -> list[RemoteFile]:
    """
    The files of a kind whose label contains a text, such as "step". None leaves either open.

    Raises `SupplierError` when there are none, with a list of what there is.
    """
    named: list[RemoteFile] = []
    for file in files:
        # Files with one label would get one name.
        same = sum(f.label.partition(" #")[0] == file.label for f in named)
        label = f"{file.label} #{same + 1}" if same else file.label
        named.append(dataclasses.replace(file, label=label))
    found = [
        f
        for f in named
        if kind in {None, f.kind} and (containing or "").casefold() in f.label.casefold()
    ]
    if not found:
        there = ", ".join(f"{f.kind} ({f.label})" for f in files) or "no files"
        raise SupplierError(Code.NOT_FOUND, f"no such file. The supplier has: {there}")
    return found


def save(
    client: Any, number: str, file: RemoteFile, directory: Path, *, replace: bool = False
) -> Path:
    """
    Download one file into a directory that exists, and return its path. The name is made of
    the supplier, the part number and the label.

    Raises `SupplierError` when the file is there already or a web page came in its place.
    """
    if not directory.is_dir():
        raise SupplierError(Code.LOCAL_STATE, f"{directory} is not a directory")
    response: Response = client.fetch(file)
    name = "-".join(
        re.sub(r"[^A-Za-z0-9.+_]+", "-", text.replace("/", "_")).strip("-._") or "part"
        for text in (client.name, number, file.label)
    )
    path = directory / f"{name}.{_extension(file, response)}"
    try:
        with path.open("wb" if replace else "xb") as out:
            out.write(response.body)
    except FileExistsError:
        raise SupplierError(Code.LOCAL_STATE, f"{path} exists already") from None
    return path


def _extension(file: RemoteFile, response: Response) -> str:
    """
    The extension for a file's content. Raises `SupplierError` when the content is not what
    was asked for.
    """
    body = response.body.removeprefix(b"\xef\xbb\xbf").lstrip()
    kind = response.headers.get("content-type", "").partition(";")[0].strip().lower()
    if body[:1] == b"<" and (kind == "text/html" or b"<html" in body[:1000].lower()):
        # Many sites answer programs with a check for robots.
        raise SupplierError(
            Code.FORBIDDEN,
            "the site sent a web page in place of the file. Open it in a browser: "
            f"{file.url or file.label}",
        )
    found = next((e for start, e in _SIGNATURES if body.startswith(start)), None)
    if body.startswith(b"RIFF") and body[8:12] == b"WEBP":
        found = "webp"
    address = urllib.parse.urlsplit(file.url or file.path or "").path
    suffix = Path(address).suffix.lstrip(".").lower().replace("stp", "step")
    # A file whose address names a format that can be recognized has to be of that format.
    promised = suffix if suffix in {e for _, e in _SIGNATURES} else None
    if file.kind is FileKind.DATASHEET:
        right = found in _DATASHEETS
    elif file.kind is FileKind.IMAGE:
        right = found in _IMAGES
    else:
        right = promised in {None, found}
    if not body or not right:
        raise SupplierError(
            Code.BAD_RESPONSE,
            f"what the site sent is not a {promised or file.kind}. Try it in a browser: "
            f"{file.url or file.label}",
        )
    return found or (suffix if suffix in _BY_ADDRESS else "bin")
