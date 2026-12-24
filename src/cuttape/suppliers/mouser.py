"""
Mouser's Search API, version 1.

https://api.mouser.com/api/docs/ui/index

It takes the key `mouser_api_key`. Mouser has another key for its cart and order APIs, which
is refused here.
"""

from __future__ import annotations

import json
import re
import time
from http import HTTPStatus
from typing import TYPE_CHECKING, Any

from cuttape import model
from cuttape.errors import Code, SupplierError
from cuttape.state import Limits
from cuttape.suppliers.base import linked_files, numbered, one_part, part_files, texts
from cuttape.transport import Effect, Endpoint, fetch_public

if TYPE_CHECKING:
    from collections.abc import Callable, Sequence

    from cuttape.config import Config
    from cuttape.transport import Response, Transport

NAME = "mouser"
_BASE = "https://api.mouser.com/api/v1"


class Api(Endpoint):
    """
    The requests this module can make.
    """

    KEYWORD = ("POST", f"{_BASE}/search/keyword", Effect.READ)
    PART = ("POST", f"{_BASE}/search/partnumber", Effect.READ)


# https://www.mouser.com/en/api-search/
LIMITS = Limits(per_minute=30, per_day=1000)
_MAX_PRODUCTS = 50
_MIN_NUMBER_CHARS = 3
_MAX_NUMBER_CHARS = 40
# Mouser refuses all characters but ASCII ones. These have a plain spelling, and are common in
# text from data sheets and web pages.
_PLAIN = {
    "\N{MICRO SIGN}": "u",
    "\N{GREEK SMALL LETTER MU}": "u",
    "\N{OHM SIGN}": "Ohm",
    "\N{GREEK CAPITAL LETTER OMEGA}": "Ohm",
    "\N{MINUS SIGN}": "-",
    "\N{NO-BREAK SPACE}": " ",
    # From the hyphen to the horizontal bar.
    **{chr(code): "-" for code in range(0x2010, 0x2016)},
}


def classify(response: Response, retry_after_s: float | None) -> SupplierError | None:
    """
    The failure an answer reports, which can come with status 200 in its `Errors` list.

    Mouser does not document how it reports a limit, so the wording of the errors decides.
    """
    document = model.mapping(response.json())
    errors = _said(document.get("Errors"))
    status = response.status
    if status < HTTPStatus.BAD_REQUEST and not errors:
        return None
    said = "; ".join(errors or texts([document.get("Message")])).rstrip(".")
    message = said if said and status == HTTPStatus.OK else f"HTTP {status}: {said}".rstrip(": ")
    words = message.lower()
    if re.search(r"\bper day\b|\bdaily\b", words):
        code = Code.DAILY_QUOTA
    elif status == HTTPStatus.TOO_MANY_REQUESTS or re.search(r"per minute|too ?many", words):
        code = Code.RATE_LIMITED
    elif status == HTTPStatus.UNAUTHORIZED or re.search(r"api ?key|unique identifier", words):
        code = Code.AUTH
        message += ". Mouser has one key for search and another for carts and orders"
    elif status == HTTPStatus.FORBIDDEN:
        code = Code.FORBIDDEN
    elif status == HTTPStatus.NOT_FOUND:
        code = Code.NOT_FOUND
    else:
        code = Code.REJECTED
    return SupplierError(code, message, retry_after_s)


def _plain(query: str) -> str:
    """
    `query` in ASCII. Raises `SupplierError` for a character without a plain spelling.
    """
    plain = query.translate(str.maketrans(_PLAIN))
    if odd := next((c for c in plain if not c.isascii()), None):
        raise SupplierError(
            Code.INVALID_QUERY, f'Mouser does not take the character "{odd}": leave it out'
        )
    return plain


def _said(errors: Any) -> list[str]:
    """
    The texts of an `Errors` list. An error without a text still counts.
    """
    if not errors:
        return []
    if not isinstance(errors, list):
        return [model.text(errors) or "unspecified error"]
    keys = ("Code", "PropertyName", "Message")
    return [
        " ".join(texts(model.mapping(e).get(k) for k in keys)) or "unspecified error"
        for e in errors
    ]


class Mouser:
    """
    Looks parts up at Mouser. Safe to use from several threads.
    """

    name = NAME
    label = "Mouser"

    def __init__(
        self, config: Config, transport: Transport, now: Callable[[], float] = time.time
    ) -> None:
        """
        `now` is the clock, in Unix time.
        """
        self._config = config
        self._transport = transport
        self._now = now

    def search(self, keywords: str, limit: int, *, in_stock: bool) -> model.Matches:
        """
        The first `limit` keyword matches.
        """
        products, total = self._products(
            Api.KEYWORD,
            {
                "SearchByKeywordRequest": {
                    "keyword": _plain(keywords),
                    "records": min(limit, _MAX_PRODUCTS),
                    "startingRecord": 0,
                    "searchOptions": "InStock" if in_stock else "None",
                }
            },
        )
        return self._matches(products[:limit], total, [])

    def part(self, number: str) -> model.Matches:
        """
        The parts whose manufacturer or Mouser number is `number`.
        """
        found, notes = self._numbered(number)
        return self._matches(found, len(found), notes)

    def files(self, number: str) -> model.PartFiles:
        """
        The files of the one part with this number.
        """
        found, notes = self._numbered(number)
        product = one_part(found, number, _numbers, _part)
        return part_files(
            number,
            notes,
            _numbers(product),
            linked_files(product.get("DataSheetUrl"), [product.get("ImagePath")]),
        )

    def fetch(self, file: model.RemoteFile) -> Response:
        """
        The content of a file that `files` gave.
        """
        return fetch_public(file.url or "")

    def _numbered(self, number: str) -> tuple[list[dict[str, Any]], list[str]]:
        number = _plain(number)
        # The endpoint reads "|" as a separator between several part numbers.
        if "|" in number or not _MIN_NUMBER_CHARS <= len(number) <= _MAX_NUMBER_CHARS:
            raise SupplierError(
                Code.INVALID_QUERY,
                f"Mouser takes part numbers of {_MIN_NUMBER_CHARS} to {_MAX_NUMBER_CHARS} "
                'characters without "|"',
            )
        products, _ = self._products(
            Api.PART,
            {"SearchByPartRequest": {"mouserPartNumber": number, "partSearchOptions": "None"}},
        )
        return numbered(products, number, _numbers)

    def _products(self, endpoint: Api, body: dict[str, Any]) -> tuple[list[dict[str, Any]], int]:
        answer = self._keyed("mouser_api_key", endpoint, {}, body)
        results = model.mapping(answer.get("SearchResults"))
        if not isinstance(results.get("Parts"), list):
            raise SupplierError(Code.BAD_RESPONSE, "Mouser's answer has no part list")
        products = model.mappings(results["Parts"])
        return products, model.count(results.get("NumberOfResult")) or len(products)

    def _keyed(
        self, credential: str, endpoint: Api, query: dict[str, str], body: dict[str, Any] | None
    ) -> dict[str, Any]:
        key = self._config.credential(credential)
        return self._transport.call(
            endpoint,
            classify,
            secrets=(key,),
            query={"apiKey": key, **query},
            headers={"Content-Type": "application/json"} if body is not None else {},
            body=None if body is None else json.dumps(body).encode(),
        )

    def _matches(
        self, products: Sequence[dict[str, Any]], total: int, notes: list[str]
    ) -> model.Matches:
        currencies = {
            model.text(entry.get("Currency"))
            for product in products
            for entry in model.mappings(product.get("PriceBreaks"))
        }
        return model.Matches(
            total_matches=total,
            retrieved_at=model.timestamp(self._now()),
            may_be_stale_hours=None,
            # The account decides the currency, so all prices have the same one.
            currency=currencies.pop() if len(currencies) == 1 else None,
            notes=notes,
            parts=[_part(p) for p in products],
        )


def _numbers(product: dict[str, Any]) -> list[str]:
    numbers = texts([product.get("ManufacturerPartNumber"), product.get("MouserPartNumber")])
    # What Mouser writes for a part it does not sell.
    return [number for number in numbers if number != "N/A"]


def _stock(product: dict[str, Any]) -> int | None:
    """
    The stated stock: a number, or in `Availability` a text such as "1,234 In Stock".
    """
    stated = model.count(product.get("AvailabilityInStock"))
    if stated is not None:
        return stated
    match = re.fullmatch(
        r"([\d,]+)\s+In Stock", model.text(product.get("Availability")) or "", re.I
    )
    return model.count(match[1]) if match else None


def _lead_time_days(value: Any) -> int | None:
    match = re.fullmatch(r"(\d+)\s*(day|week)s?", model.text(value) or "", re.I | re.ASCII)
    if not match:
        return None
    return int(match[1]) * (7 if match[2].lower() == "week" else 1) or None


def _shown_price(value: Any) -> float | None:
    """
    A price written the US way, such as "$1,234.50".
    """
    shown = model.text(value) or ""
    if re.fullmatch(r"\$?(\d+|\d{1,3}(,\d{3})+)\.\d+", shown, re.ASCII):
        return model.price(float(shown.lstrip("$").replace(",", "")))
    return None


def _packaging(product: dict[str, Any]) -> str | None:
    names = texts(
        a.get("AttributeValue")
        for a in model.mappings(product.get("ProductAttributes"))
        if a.get("AttributeName") == "Packaging"
    )
    return ", ".join(dict.fromkeys(names)) or None


def _notes(product: dict[str, Any]) -> list[str]:
    """
    A limit on who can buy the part, and the part that Mouser suggests in its place.
    """
    notes = texts([product.get("RestrictionMessage")])
    suggested = model.text(product.get("SuggestedReplacement"))
    # Mouser suggests some parts as their own replacement.
    if suggested and suggested not in _numbers(product):
        notes.append(f"Mouser suggests {suggested} as a replacement.")
    return notes


def _part(product: dict[str, Any]) -> model.Part:
    stock = _stock(product)
    discontinued = str(product.get("IsDiscontinued")).lower() == "true"
    number = model.text(product.get("MouserPartNumber"))
    return model.Part(
        manufacturer=model.text(product.get("Manufacturer")),
        manufacturer_part_number=model.text(product.get("ManufacturerPartNumber")),
        description=model.text(product.get("Description")),
        stock=stock,
        lead_time_days=_lead_time_days(product.get("LeadTime")),
        lifecycle=model.text(product.get("LifecycleStatus"))
        or ("Discontinued" if discontinued else None),
        product_url=model.url(product.get("ProductDetailUrl")),
        datasheet_url=model.url(product.get("DataSheetUrl")),
        offers=[
            model.Offer(
                supplier_part_number=None if number == "N/A" else number,
                packaging=_packaging(product),
                stock=stock,
                min_order_quantity=model.positive(product.get("Min")),
                order_multiple=model.positive(product.get("Mult")),
                marketplace=False,
                price_breaks=[
                    model.PriceBreak(
                        quantity,
                        model.price(entry.get("RawPrice")) or _shown_price(entry.get("Price")),
                    )
                    for entry in model.mappings(product.get("PriceBreaks"))
                    if (quantity := model.positive(entry.get("Quantity")))
                ],
            )
        ],
        notes=_notes(product),
    )
