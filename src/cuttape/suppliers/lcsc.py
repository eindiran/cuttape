"""
LCSC's open API.

https://www.lcsc.com/agent/docs

Placing an order is left out: the API wants addresses encrypted with a method that its public
documentation does not give. A cart made here shows on the website, where it can be ordered.
"""

from __future__ import annotations

import hashlib
import json
import re
import secrets
import string
import time
import urllib.parse
from http import HTTPStatus
from typing import TYPE_CHECKING, Any

from cuttape import model
from cuttape.errors import Code, SupplierError
from cuttape.state import Limits
from cuttape.suppliers.base import (
    Client,
    linked_files,
    numbered,
    one_currency,
    one_part,
    part_files,
    texts,
)
from cuttape.transport import Effect, Endpoint, fetch_public

if TYPE_CHECKING:
    from collections.abc import Callable, Mapping, Sequence

    from cuttape.config import Config
    from cuttape.transport import Response, Transport

NAME = "lcsc"
_BASE = "https://api.lcsc.com/rest/api/agent"


class Api(Endpoint):
    """
    The requests this module can make.
    """

    KEYWORD = ("GET", f"{_BASE}/product/v1/keywordsearch", Effect.READ)
    DETAILS = ("GET", f"{_BASE}/product/v1/productdetails", Effect.READ)
    CART_CREATE = ("POST", f"{_BASE}/cart/v1/create", Effect.ACCOUNT)
    CART = ("GET", f"{_BASE}/cart/v1/search/product", Effect.READ)
    ORDERS = ("GET", f"{_BASE}/order/management/v1/search", Effect.READ)
    ORDER_LINES = ("GET", f"{_BASE}/order/management/v1/search/detail", Effect.READ)


# https://www.lcsc.com/agent/basic-rules allows more for searches. This is the lowest limit
# of the calls made here.
LIMITS = Limits(per_minute=60, per_day=1000)
_CURRENCY = "USD"
_MAX_QUERY_CHARS = 500
_MAX_PRODUCTS = 50
_MAX_CART_LINES = 50
_CART_URL = "https://www.lcsc.com/cart"


def _signed(value: Any) -> str:
    """
    A parameter as LCSC's example code signs it: objects and lists become JSON strings from
    the inside out, so an object in a list is a string in it.
    """
    if value is None:
        return ""
    if isinstance(value, dict):
        inner = {key: _signed(value[key]) for key in sorted(value)}
        return json.dumps(inner, separators=(",", ":"), ensure_ascii=False)
    if isinstance(value, list):
        return json.dumps([_signed(v) for v in value], separators=(",", ":"), ensure_ascii=False)
    return str(value)


def signature(key: str, secret: str, nonce: str, timestamp: int, payload: Mapping[str, Any]) -> str:
    """
    The signature of https://www.lcsc.com/agent/authentication: a plain SHA-256 in hex.
    """
    parts = [f"key={key}&nonce={nonce}&secret={secret}&timestamp={timestamp}"]
    parts += [
        f"{urllib.parse.quote_plus(name)}={urllib.parse.quote_plus(_signed(payload[name]))}"
        for name in sorted(payload)
        if payload[name] is not None
    ]
    return hashlib.sha256("&".join(parts).encode()).hexdigest()


def classify(response: Response, retry_after_s: float | None) -> SupplierError | None:
    """
    The failure an answer reports. LCSC sends most of them with HTTP status 200.
    """
    document = model.mapping(response.json())
    code = model.count(document.get("code")) or response.status
    if response.status < HTTPStatus.BAD_REQUEST and document.get("success") is not False:
        return None
    said = model.text(document.get("message")) or f"HTTP {response.status}"
    codes = {
        401: Code.AUTH,
        429: Code.RATE_LIMITED,
        430: Code.DAILY_QUOTA,
        5001: Code.UNAVAILABLE,
        5002: Code.FORBIDDEN,
        5003: Code.FORBIDDEN,
        5004: Code.UNAVAILABLE,
    }
    kind = codes.get(code, Code.REJECTED)
    # 4003 stands for a failed signature, a missing resource and other rules alike.
    if code == 4003 and re.search(r"signature|authenticat|api ?key", said, re.I):  # noqa: PLR2004
        kind = Code.AUTH
    elif code == 4003 and re.search(r"not (exist|found)", said, re.I):  # noqa: PLR2004
        kind = Code.NOT_FOUND
    return SupplierError(kind, f"{said} (code {code})", retry_after_s)


class Lcsc(Client):
    """
    Looks parts up at LCSC and fills carts. Safe to use from several threads.
    """

    name = NAME
    label = "LCSC"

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
        products, total = self._keyword(keywords, limit, in_stock=in_stock)
        if in_stock:
            # The filter is documented for an answer with prices only, so it may not have
            # worked. Then the count is not that of the parts in stock.
            total = len(products) if total is not None and total <= len(products) else None
            products = [p for p in products if _part(p).stock != 0]
        return self._matches(products, total, [])

    def part(self, number: str) -> model.Matches:
        """
        The parts whose manufacturer or LCSC number is `number`.
        """
        found, notes = self._numbered(number)
        return self._matches(found, len(found), notes)

    def files(self, number: str) -> model.PartFiles:
        """
        The files of the one part with this number.
        """
        found, notes = self._numbered(number)
        product = one_part(found, number, _numbers, _part)
        photos = product.get("productPhotoURL")
        images = photos if isinstance(photos, list) else []
        return part_files(
            number, notes, _numbers(product), linked_files(product.get("datasheetURL"), images)
        )

    def fetch(self, file: model.RemoteFile) -> Response:
        """
        The content of a file that `files` gave.
        """
        return fetch_public(file.url or "")

    def create_cart(self, lines: Sequence[tuple[str, int]]) -> model.Cart:
        """
        A new cart with these LCSC part numbers and quantities.
        """
        if len(lines) > _MAX_CART_LINES:
            raise SupplierError(
                Code.INVALID_QUERY, f"LCSC takes at most {_MAX_CART_LINES} lines at once"
            )
        payload = {
            "cartName": f"cuttape {model.timestamp(self._now())}",
            "currency": _CURRENCY,
            "cartProducts": [
                {"lcscProductNumber": number.upper(), "quantity": str(quantity)}
                for number, quantity in lines
            ],
        }
        return _cart(self._call(Api.CART_CREATE, payload))

    def cart(self, cart_id: str) -> model.Cart:
        """
        A cart as it is now.
        """
        payload = {"cartCode": cart_id, "offset": "1", "limit": "500"}
        return _cart(self._call(Api.CART, payload))

    def order(self, order_id: str) -> model.OrderState:
        """
        An order by its code, such as WM2605110635.
        """
        listed = model.mappings(self._call(Api.ORDERS, {"orderCode": order_id}).get("orders"))
        found = [o for o in listed if o.get("orderCode") == order_id]
        if not found:
            raise SupplierError(Code.NOT_FOUND, f'LCSC has no order "{order_id}"')
        details = self._call(Api.ORDER_LINES, {"orderCode": order_id})
        return model.OrderState(
            order_id=order_id,
            status=model.text(found[0].get("orderStatus")),
            currency=model.text(found[0].get("currency")),
            total=model.money(found[0].get("orderAmount")),
            lines=[_order_line(line) for line in model.mappings(details.get("orderDetails"))],
        )

    def _numbered(self, number: str) -> tuple[list[dict[str, Any]], list[str]]:
        if re.fullmatch(r"C\d+", number, re.I | re.ASCII):
            payload = {
                "lcscProductNumber": number.upper(),
                "returnInformation": "All",
                "currency": _CURRENCY,
            }
            try:
                return numbered([self._call(Api.DETAILS, payload)], number, _numbers)
            except SupplierError as e:
                if e.code is not Code.NOT_FOUND:
                    raise
                return [], []
        products, _ = self._keyword(number, _MAX_PRODUCTS, in_stock=False)
        return numbered(products, number, _numbers)

    def _keyword(
        self, keywords: str, limit: int, *, in_stock: bool
    ) -> tuple[list[dict[str, Any]], int | None]:
        if len(keywords) > _MAX_QUERY_CHARS:
            raise SupplierError(
                Code.INVALID_QUERY, f"LCSC takes at most {_MAX_QUERY_CHARS} characters"
            )
        payload = {
            "keyword": keywords,
            "offset": "1",
            "limit": str(limit),
            "returnInformation": "All",
            "currency": _CURRENCY,
            "inStockOnly": "true" if in_stock else "false",
        }
        result = self._call(Api.KEYWORD, payload)
        if not isinstance(result.get("products"), list):
            raise SupplierError(Code.BAD_RESPONSE, "LCSC's answer has no product list")
        return model.mappings(result["products"]), model.count(result.get("productCount"))

    def _call(self, endpoint: Api, payload: dict[str, Any]) -> dict[str, Any]:
        """
        The `result` of a call. `payload` goes into the query of a GET and the body of a POST.
        """
        key = self._config.credential("lcsc_api_key")
        secret = self._config.credential("lcsc_api_secret")
        nonce = "".join(secrets.choice(string.ascii_lowercase + string.digits) for _ in range(16))
        timestamp = int(self._now())
        headers = {
            "key": key,
            "nonce": nonce,
            "timestamp": str(timestamp),
            "signature": signature(key, secret, nonce, timestamp, payload),
        }
        reads = endpoint.method == "GET"
        if not reads:
            headers["Content-Type"] = "application/json"
        answer = self._transport.call(
            endpoint,
            classify,
            secrets=(key, secret, headers["signature"]),
            query=payload if reads else None,
            headers=headers,
            body=None if reads else json.dumps(payload, separators=(",", ":")).encode(),
        )
        result = answer.get("result")
        if not isinstance(result, dict):
            raise SupplierError(Code.BAD_RESPONSE, "LCSC's answer has no result")
        return result

    def _matches(
        self, products: list[dict[str, Any]], total: int | None, notes: list[str]
    ) -> model.Matches:
        # The currency asked for is documented as ignored in some answers.
        currency = one_currency(
            model.mapping(p.get("productPrice")).get("currency") for p in products
        )
        return model.Matches(
            total_matches=total,
            retrieved_at=model.timestamp(self._now()),
            may_be_stale_hours=None,
            currency=currency,
            notes=notes,
            parts=[_part(p) for p in products],
        )


def _numbers(product: dict[str, Any]) -> list[str]:
    return texts([product.get("manufacturerProductNumber"), product.get("lcscProductNumber")])


def _paid(entry: dict[str, Any]) -> float | None:
    """
    The unit price of a cart line after the discount. LCSC's examples show that the rate is
    what is left to pay: 1.5386 at 0.9 makes 1.38. The price breaks of a product differ: one
    part has 0.0478 at the rate 1 and 0.0239 at 0.5, so there the discount is in the price.
    """
    price, rate = model.price(entry.get("unitPrice")), model.price(entry.get("discountRate"))
    return round(price * rate, 6) if price and rate and rate <= 1 else price


def _part(product: dict[str, Any]) -> model.Part:
    number = model.text(product.get("lcscProductNumber"))
    pricing = model.mapping(product.get("productPrice"))
    stock = model.count(pricing.get("quantityAvailable"))
    described = texts([product.get("package"), product.get("description")])
    return model.Part(
        manufacturer=model.text(model.mapping(product.get("manufacturer")).get("name")),
        manufacturer_part_number=model.text(product.get("manufacturerProductNumber")),
        description="; ".join(described) or None,
        stock=stock,
        lead_time_days=None,
        lifecycle=None if product.get("isOnSale") is not False else "Not on sale",
        product_url=model.url(product.get("productDetailURL"))
        or (f"https://www.lcsc.com/product-detail/{number}.html" if number else None),
        datasheet_url=model.url(product.get("datasheetURL")),
        offers=[
            model.Offer(
                supplier_part_number=number,
                packaging=model.text(product.get("packageType")),
                stock=stock,
                min_order_quantity=model.positive(product.get("minimumOrderQuantity")),
                order_multiple=model.positive(product.get("incrementQuantity")),
                marketplace=False,
                price_breaks=[
                    model.PriceBreak(quantity, model.price(entry.get("unitPrice")))
                    for entry in model.mappings(pricing.get("standardPricing"))
                    if (quantity := model.positive(entry.get("breakQuantity")))
                ],
            )
        ],
    )


def _cart(result: dict[str, Any]) -> model.Cart:
    cart_id = model.text(result.get("cartCode"))
    if not cart_id:
        raise SupplierError(Code.BAD_RESPONSE, "LCSC's answer has no cart code")
    lines = [_cart_line(line) for line in model.mappings(result.get("cartProductDetails"))]
    totals = [line.total for line in lines if not line.problem]
    known = [total for total in totals if total is not None]
    return model.Cart(
        cart_id=cart_id,
        # An answer to `cart show` does not say it.
        currency=model.text(result.get("currency")),
        total=round(sum(known), 2) if known and len(known) == len(totals) else None,
        lines=lines,
        url=_CART_URL,
        notes=["The total leaves out shipping, reel fees and taxes."],
    )


def _cart_line(line: dict[str, Any]) -> model.CartLine:
    product, price = model.mapping(line.get("cartProduct")), model.mapping(line.get("price"))
    refused = line.get("addResponse") == "fail"
    return model.CartLine(
        supplier_part_number=model.text(product.get("lcscProductNumber")),
        description=model.text(product.get("description")),
        quantity=model.count(price.get("quantity")),
        unit_price=_paid(price),
        total=model.money(price.get("extendedPrice")),
        problem=(model.text(line.get("remark")) or "not added") if refused else None,
    )


def _order_line(line: dict[str, Any]) -> model.CartLine:
    return model.CartLine(
        supplier_part_number=model.text(line.get("lcscProductNumber")),
        description=model.text(line.get("description")),
        quantity=model.count(line.get("quantity")),
        unit_price=model.price(line.get("discountPrice")) or model.price(line.get("unitPrice")),
        total=model.money(line.get("extendedPrice")),
        problem=model.text(line.get("remark")),
    )
