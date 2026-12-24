"""
AutomationDirect's product API: automation, pneumatic and motion parts by their number.

https://www.automationdirect.com/api

The API is open and has no search. Its description (https://automationdirect.com/openapi.yaml)
states no limits. The site's robots.txt keeps crawlers out of these addresses, so this is for
single lookups that a user asks for.
"""

from __future__ import annotations

import re
import time
import urllib.parse
from http import HTTPStatus
from typing import TYPE_CHECKING, Any

from cuttape import model
from cuttape.errors import Code, SupplierError
from cuttape.state import Limits
from cuttape.suppliers.base import Client, numbered, texts
from cuttape.transport import Effect, Endpoint

if TYPE_CHECKING:
    from collections.abc import Callable

    from cuttape.config import Config
    from cuttape.transport import Response, Transport

NAME = "automationdirect"


class Api(Endpoint):
    """
    The requests this module can make.
    """

    PRODUCT = ("GET", "https://www.automationdirect.com/rest/v1/products/{number}", Effect.READ)


# A guess at what is polite to a free service.
LIMITS = Limits(per_minute=30, per_day=1000)
# The server refuses these in a path, also when they are escaped.
_REFUSED = re.compile(r"[/\\;]")
# "5/PK", "100ft PKG", "Package of 5", "100ft package"
_PACK = re.compile(r"\d\s*/\s*PK\b|\bPKG\b|\bpackage of \d|\d\s*(ft|m) package\b", re.IGNORECASE)


def classify(response: Response, retry_after_s: float | None) -> SupplierError | None:
    """
    The failure an answer reports.
    """
    status = response.status
    if status < HTTPStatus.BAD_REQUEST:
        return None
    said = model.text(model.mapping(response.json()).get("message"))
    if status == HTTPStatus.NOT_FOUND and not said:
        # The API names the product it did not find. This is the website's own error page.
        return SupplierError(Code.BAD_RESPONSE, "the product API is not where it was")
    codes: dict[int, Code] = {
        HTTPStatus.NOT_FOUND: Code.NOT_FOUND,
        HTTPStatus.TOO_MANY_REQUESTS: Code.RATE_LIMITED,
        HTTPStatus.FORBIDDEN: Code.FORBIDDEN,
        HTTPStatus.BAD_REQUEST: Code.INVALID_QUERY,
    }
    return SupplierError(codes.get(status, Code.REJECTED), said or f"HTTP {status}", retry_after_s)


class AutomationDirect(Client):
    """
    Looks parts up at AutomationDirect. Safe to use from several threads.
    """

    name = NAME
    label = "AutomationDirect"

    def __init__(
        self, config: Config, transport: Transport, now: Callable[[], float] = time.time
    ) -> None:
        """
        `now` is the clock, in Unix time.
        """
        self._config = config
        self._transport = transport
        self._now = now

    def part(self, number: str) -> model.Matches:
        """
        The part with this AutomationDirect number.
        """
        if _REFUSED.search(number):
            note = (
                "Not looked up: AutomationDirect's API takes no numbers with a slash or semicolon."
            )
            return self._matches([], [note])
        try:
            product = self._transport.call(Api.PRODUCT, classify, number=number)
        except SupplierError as e:
            if e.code is not Code.NOT_FOUND:
                raise
            return self._matches([], [])
        if not _numbers(product):
            raise SupplierError(Code.BAD_RESPONSE, "AutomationDirect's answer has no part number")
        return self._matches(*numbered([product], number, _numbers))

    def _matches(self, products: list[dict[str, Any]], notes: list[str]) -> model.Matches:
        currencies = [model.text(_price(p).get("currency")) for p in products]
        return model.Matches(
            total_matches=len(products),
            retrieved_at=model.timestamp(self._now()),
            may_be_stale_hours=None,
            currency=currencies[0] if currencies else None,
            notes=notes,
            parts=[_part(p) for p in products],
        )


def _numbers(product: dict[str, Any]) -> list[str]:
    return texts([product.get("part_number"), product.get("sku")])


def _price(product: dict[str, Any]) -> dict[str, Any]:
    return model.mapping(model.mapping(product.get("pricing")).get("unit_price"))


def _part(product: dict[str, Any]) -> model.Part:
    available = model.mapping(product.get("availability"))
    state = model.text(available.get("stock_status"))
    # The API never says how many there are.
    stock = 0 if state in {"out_of_stock", "backordered", "discontinued"} else None
    number = model.text(product.get("sku"))
    price = model.price(_price(product).get("amount"))
    # The name has sizes and pack counts that the description can lack.
    description = "; ".join(texts([product.get("name"), product.get("description")])) or None
    notes = ["In stock, but AutomationDirect does not say how many."] if state == "in_stock" else []
    if shipping := model.text(available.get("shipping_note")):
        notes.append(f"Shipping: {shipping}.")
    if _PACK.search(description or ""):
        notes.append("Sold in packs: the price is for one pack, whose size is in the description.")
    return model.Part(
        # The brand or product line. It is blank for some parts.
        manufacturer=model.text(product.get("brand")),
        manufacturer_part_number=model.text(product.get("part_number")),
        description=description,
        stock=stock,
        lead_time_days=None,
        lifecycle=model.text(product.get("status")),
        product_url=f"https://www.automationdirect.com/pn/{urllib.parse.quote(number, safe='')}"
        if number
        else None,
        datasheet_url=None,
        offers=[
            model.Offer(
                supplier_part_number=number,
                packaging=None,
                stock=stock,
                min_order_quantity=None,
                order_multiple=None,
                marketplace=None,
                price_breaks=[model.PriceBreak(1, price)] if price else [],
            )
        ],
        notes=notes,
    )
