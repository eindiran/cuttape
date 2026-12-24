"""
Mouser's Search, Cart and Order APIs, version 1.

https://api.mouser.com/api/docs/ui/index

Search takes the key `mouser_api_key`. Carts, orders and the order history take another one,
`mouser_order_key`. A search key is refused there, and the other way around.
"""

from __future__ import annotations

import json
import re
import time
import unicodedata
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
    CART = ("GET", f"{_BASE}/cart", Effect.READ)
    CART_INSERT = ("POST", f"{_BASE}/cart/items/insert", Effect.ACCOUNT)
    ORDER_OPTIONS = ("POST", f"{_BASE}/order/options/query", Effect.READ)
    # One address: `SubmitOrder` in the body tells a summary from an order.
    ORDER_SUMMARY = ("POST", f"{_BASE}/order", Effect.READ)
    ORDER_SUBMIT = ("POST", f"{_BASE}/order", Effect.ORDER)
    ORDER_HISTORY = ("GET", f"{_BASE}/orderhistory/webOrderNumber", Effect.READ)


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
_CART_URL = "https://www.mouser.com/cart/"
# Reported by the author of another client: https://github.com/eljefedelrodeodeljefe/mouser-mcp
_UNPAID_NOTE = (
    "Check on Mouser's website that the order was paid. Orders made through the API have been "
    "reported to stay unpaid without an error."
)
_GROUP_DIGITS = 3
_MAX_AFFIX_CHARS = 3
# Currencies whose totals have no fractional digits, so a single separator before 3 digits
# is a thousands separator (e.g. "¥1,200" or "1.200 JPY").
_ZERO_DECIMAL = frozenset({"JPY", "KRW", "VND", "CLP", "HUF", "ISK"})
_DOT_DECIMAL = frozenset(
    {"USD", "GBP", "CAD", "AUD", "NZD", "SGD", "HKD", "MXN", "TWD", "CNY", "INR", "CHF"}
)
_ZERO_DECIMAL_SYMBOLS = ("¥", "￥", "₩")
_DOT_DECIMAL_AFFIXES = frozenset(
    {"$", "US$", "CA$", "A$", "NZ$", "S$", "HK$", "NT$", "MX$", "C$", "£", "₹"}
)
_GROUP_SEPARATORS = re.compile(r"['\u2019 \u00a0\u202f]")
_AMOUNT_PATTERN = re.compile(r"(.*?)\s*([0-9](?:[0-9.,'\u2019\u00a0\u202f ]*[0-9])?)\s*(.*)")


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


def classify_submitted(response: Response, retry_after_s: float | None) -> SupplierError | None:
    """
    The failure the answer to a submitted order reports.

    With an order number it was placed, whatever else is said. Without one, only a refused
    key or a used up limit proves that it was not: such an answer has no order in it.
    """
    order = model.mapping(response.json()).get("Order")
    if _order_id(model.mapping(order)):
        return None
    failure = classify(response, retry_after_s)
    refusals = {Code.AUTH, Code.FORBIDDEN, Code.RATE_LIMITED, Code.DAILY_QUOTA}
    if failure is None or (order is None and failure.code in refusals):
        return failure
    return SupplierError(Code.UNAVAILABLE, failure.message)


def classify_cart(response: Response, retry_after_s: float | None) -> SupplierError | None:
    """
    The failure the answer to a cart change reports. With a cart key there is a cart, and the
    errors are about its lines.
    """
    if model.text(model.mapping(response.json()).get("CartKey")):
        return None
    return classify(response, retry_after_s)


_CLASSIFY = {
    Api.CART: classify_cart,
    Api.CART_INSERT: classify_cart,
    Api.ORDER_SUBMIT: classify_submitted,
}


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


def _order_id(order: dict[str, Any]) -> str | None:
    """
    The number of a placed order. A summary has none, or 0.
    """
    number = str(order.get("OrderID") or "").strip()
    return number if number.strip("0") else None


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


class Mouser(Client):
    """
    Looks parts up at Mouser, fills carts and orders them. Safe to use from several threads.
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

    def create_cart(self, lines: Sequence[tuple[str, int]]) -> model.Cart:
        """
        A new cart with these Mouser part numbers and quantities.
        """
        items = [{"MouserPartNumber": number, "Quantity": quantity} for number, quantity in lines]
        answer = self._order_call(Api.CART_INSERT, body={"CartItems": items})
        return _cart(answer)

    def cart(self, cart_id: str) -> model.Cart:
        """
        A cart as it is now.
        """
        return _cart(self._order_call(Api.CART, query={"cartKey": cart_id}))

    def order_choices(self, cart_id: str) -> tuple[list[model.Choice], list[model.Choice]]:
        """
        The shipping methods and the payment methods for a cart.
        """
        answer = self._order_call(Api.ORDER_OPTIONS, body={"OrderInitialize": {"CartKey": cart_id}})
        options = _checked(answer.get("OrderInitialize"))
        shipping = [
            choice
            for m in model.mappings(model.mapping(options.get("Shipping")).get("Methods"))
            if (choice := _shipping_choice(m)) is not None
        ]
        payment = [
            choice
            for p in model.mappings(model.mapping(options.get("Payment")).get("PaymentTypes"))
            if (choice := _payment_choice(p)) is not None
        ]
        return shipping, payment

    def preview_order(self, cart_id: str, shipping: str, payment: str) -> model.OrderPreview:
        """
        What the order would be, without ordering.
        """
        currency = self.cart(cart_id).currency
        if not currency:
            raise SupplierError(Code.BAD_RESPONSE, "Mouser did not state the cart's currency")
        order = _checked(self._order(Api.ORDER_SUMMARY, cart_id, shipping, payment, currency))
        method = model.mapping(order.get("ShippingMethod"))
        return model.OrderPreview(
            cart_id=cart_id,
            currency=model.text(order.get("CurrencyCode")),
            lines=_lines(order.get("OrderLines")),
            merchandise_total=model.money(order.get("MerchandiseTotal")),
            shipping_cost=model.money(method.get("PrimaryShippingRate")),
            tax=model.money(order.get("TaxAmount")),
            fees=model.money(order.get("additionalFeesTotal")),
            total=model.money(order.get("OrderTotal")),
            ship_to=_address(order.get("ShippingAddress")),
            shipping=model.text(method.get("PrimaryMethod")),
            payment=model.text(model.mapping(order.get("PaymentMethod")).get("Name")),
        )

    def place_order(
        self, cart_id: str, shipping: str, payment: str, currency: str
    ) -> model.OrderState:
        """
        Order the cart in the currency of its preview. This spends money and cannot be taken
        back here.
        """
        order = model.mapping(self._order(Api.ORDER_SUBMIT, cart_id, shipping, payment, currency))
        # With a number it was placed, whatever else the answer says.
        order_id = _order_id(order)
        if not order_id:
            said = "; ".join(_all_errors(order)) or "Mouser's answer has no order number"
            raise SupplierError(
                Code.UNCERTAIN,
                f"{said}. Look at the order history on its website before trying again",
            )
        return model.OrderState(
            order_id=order_id,
            status="Submitted",
            currency=model.text(order.get("CurrencyCode")),
            total=model.money(order.get("OrderTotal")),
            lines=_lines(order.get("OrderLines")),
            notes=[*(f"Mouser says: {error}" for error in _all_errors(order)), _UNPAID_NOTE],
        )

    def order(self, order_id: str) -> model.OrderState:
        """
        An order by its web order number.
        """
        if not order_id.isdecimal():
            raise SupplierError(Code.INVALID_QUERY, "a Mouser web order number has only digits")
        answer = self._order_call(Api.ORDER_HISTORY, query={"webOrderNumber": order_id})
        if not answer.get("WebOrderId") and not model.text(answer.get("OrderStatusName")):
            raise SupplierError(Code.NOT_FOUND, f"Mouser has no web order {order_id}")
        summary = model.mapping(answer.get("SummaryDetail"))
        currency = model.text(answer.get("CurrencyCode"))
        return model.OrderState(
            order_id=order_id,
            status=model.text(answer.get("OrderStatusName")),
            currency=currency,
            total=_shown_amount(summary.get("OrderTotal"), currency),
            lines=[
                _history_line(line, currency) for line in model.mappings(answer.get("OrderLines"))
            ],
        )

    def _order(
        self, endpoint: Api, cart_id: str, shipping: str, payment: str, currency: str
    ) -> Any:
        method, _, card = payment.partition(":")
        if not shipping.isdecimal() or not method.isdecimal():
            raise SupplierError(
                Code.INVALID_QUERY, "shipping and payment are codes from the list of choices"
            )
        paid = {"Method": int(method), **({"CreditCardLastFourDigits": card} if card else {})}
        body = {
            "Order": {
                "CartKey": cart_id,
                "PrimaryShipping": {"Code": int(shipping)},
                "Payment": paid,
                "CurrencyCode": currency,
                "SubmitOrder": endpoint is Api.ORDER_SUBMIT,
            }
        }
        return self._order_call(endpoint, body=body).get("Order")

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

    def _order_call(
        self,
        endpoint: Api,
        *,
        query: dict[str, str] | None = None,
        body: dict[str, Any] | None = None,
    ) -> dict[str, Any]:
        return self._keyed("mouser_order_key", endpoint, query or {}, body)

    def _keyed(
        self, credential: str, endpoint: Api, query: dict[str, str], body: dict[str, Any] | None
    ) -> dict[str, Any]:
        key = self._config.credential(credential)
        return self._transport.call(
            endpoint,
            _CLASSIFY.get(endpoint, classify),
            secrets=(key,),
            query={"apiKey": key, **query},
            headers={"Content-Type": "application/json"} if body is not None else {},
            body=None if body is None else json.dumps(body).encode(),
        )

    def _matches(
        self, products: Sequence[dict[str, Any]], total: int, notes: list[str]
    ) -> model.Matches:
        currency = one_currency(
            entry.get("Currency")
            for product in products
            for entry in model.mappings(product.get("PriceBreaks"))
        )
        return model.Matches(
            total_matches=total,
            retrieved_at=model.timestamp(self._now()),
            may_be_stale_hours=None,
            # The account decides the currency, so all prices have the same one.
            currency=currency,
            notes=notes,
            parts=[_part(p) for p in products],
        )


def _checked(value: Any) -> dict[str, Any]:
    """
    An object of the order API, whose errors are inside it with a good HTTP status.
    """
    document = model.mapping(value)
    if not document:
        raise SupplierError(Code.BAD_RESPONSE, "Mouser's answer has no order data")
    if errors := _all_errors(document):
        raise SupplierError(Code.REJECTED, "; ".join(errors))
    return document


def _all_errors(document: dict[str, Any]) -> list[str]:
    """
    The errors of an order or its options, and those of the address and the methods in it.
    """
    found = _said(document.get("Errors"))
    for name in (
        "ShippingAddress",
        "BillingAddress",
        "Shipping",
        "ShippingMethod",
        "PaymentMethod",
    ):
        error = model.mapping(model.mapping(document.get(name)).get("Error"))
        found += [f"{name}: {said}" for said in _said(error.get("Errors"))]
    return found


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


def _shown_amount(value: Any, currency: str | None = None) -> float | None:
    """
    A non-negative amount from a number or a formatted string such as "$1,234.50",
    "1.234,50 EUR", "1 234,50 €", "CHF 1'234.50" or "¥1,200".

    Returns None when the text is unrecognized or genuinely ambiguous (such as "1,234 EUR").
    """
    if (numeric := model.money(value)) is not None:
        return numeric
    shown = model.text(value)
    if not shown or not (match := _AMOUNT_PATTERN.fullmatch(shown)):
        return None
    prefix, raw, suffix = match[1].strip(), match[2], match[3].strip()
    if not (_currency_affix(prefix) and _currency_affix(suffix)):
        return None
    return model.money(_parse_amount(raw, currency, (prefix, suffix)))


def _shown_price(value: Any, currency: str | None = None) -> float | None:
    """
    A positive unit price from a number or formatted string. Zero stands for an unstated price.
    """
    return _shown_amount(value, currency) or None


def _currency_affix(affix: str) -> bool:
    """
    Whether text beside an amount is a currency symbol or code (such as "$", "CA$", "EUR",
    "kr." or "US $"). Rejects signs, prose and stray punctuation.
    """
    if not affix:
        return True
    parts = affix.split()
    if len(parts) > 2:  # noqa: PLR2004 - at most a prefix and symbol, such as "US $"
        return False
    if len(parts) == 2 and not any(  # noqa: PLR2004
        unicodedata.category(c) == "Sc" for part in parts for c in part
    ):
        return False
    return all(_currency_token(part) for part in parts)


def _currency_token(token: str) -> bool:
    if token.endswith("."):
        token = token[:-1]
        if not token or not token.isalpha():
            return False
    return 1 <= len(token) <= _MAX_AFFIX_CHARS and all(
        c.isalpha() or unicodedata.category(c) == "Sc" for c in token
    )


def _grouped(integer: str, sep: str) -> bool:
    """
    Whether `integer` has valid thousands grouping with `sep`, including Indian 2-digit groups
    with commas (such as "12,34,567").
    """
    if re.fullmatch(rf"[1-9][0-9]{{0,2}}(?:{re.escape(sep)}[0-9]{{3}})+", integer):
        return True
    return sep == "," and re.fullmatch(r"[1-9][0-9]?(?:,[0-9]{2})+,[0-9]{3}", integer) is not None


def _parse_amount(raw: str, currency: str | None, affixes: tuple[str, str]) -> float | None:
    if _GROUP_SEPARATORS.search(raw):
        return _parse_spaced(raw)
    dots, commas = raw.count("."), raw.count(",")
    if not dots and not commas:
        return float(raw)
    if dots and commas:
        return _parse_mixed(raw)
    sep = "." if dots else ","
    if (dots or commas) > 1:
        return float(raw.replace(sep, "")) if _grouped(raw, sep) else None
    left, right = raw.split(sep)
    if len(right) != _GROUP_DIGITS or left.startswith("0") or len(left) > _GROUP_DIGITS:
        return float(f"{left}.{right}")
    return _parse_ambiguous(left, right, sep, currency, affixes)


def _parse_mixed(raw: str) -> float | None:
    dec = "." if raw.rfind(".") > raw.rfind(",") else ","
    thou = "," if dec == "." else "."
    if raw.count(dec) != 1:
        return None
    integer, fraction = raw.split(dec)
    return float(f"{integer.replace(thou, '')}.{fraction}") if _grouped(integer, thou) else None


def _parse_spaced(raw: str) -> float | None:
    seps = set(_GROUP_SEPARATORS.findall(raw))
    if len(seps) != 1:
        return None
    sep = seps.pop()
    dec_count = raw.count(".") + raw.count(",")
    if dec_count > 1:
        return None
    if dec_count == 1:
        dec = "." if "." in raw else ","
        integer, fraction = raw.split(dec)
        if not fraction.isdigit() or not _grouped(integer, sep):
            return None
        return float(f"{integer.replace(sep, '')}.{fraction}")
    return float(raw.replace(sep, "")) if _grouped(raw, sep) else None


def _parse_ambiguous(
    left: str, right: str, sep: str, currency: str | None, affixes: tuple[str, str]
) -> float | None:
    """
    A single separator before 3 digits (such as "1,200" or "1.234"), using the currency when it
    decides whether the separator is thousands or decimal.
    """
    inferred = next((a for a in affixes if len(a) == 3 and a.isascii() and a.isupper()), "")  # noqa: PLR2004
    code = (currency or inferred).upper()
    joined = " ".join(affixes)
    if code:
        zero_decimal = code in _ZERO_DECIMAL
        dot_decimal = code in _DOT_DECIMAL
    else:
        zero_decimal = (
            any(s in joined for s in _ZERO_DECIMAL_SYMBOLS) and "CN" not in joined.upper()
        )
        dot_decimal = any(a in _DOT_DECIMAL_AFFIXES for a in affixes) or "CN¥" in joined.upper()
    if sep == ".":
        return float(left + right) if zero_decimal else float(f"{left}.{right}")
    return float(left + right) if (zero_decimal or dot_decimal) else None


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
        category=model.text(product.get("Category")),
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
                        model.price(entry.get("RawPrice"))
                        or _shown_price(entry.get("Price"), model.text(entry.get("Currency"))),
                    )
                    for entry in model.mappings(product.get("PriceBreaks"))
                    if (quantity := model.positive(entry.get("Quantity")))
                ],
            )
        ],
        notes=_notes(product),
    )


def _lines(value: Any) -> list[model.CartLine]:
    return [
        model.CartLine(
            supplier_part_number=model.text(line.get("MouserPartNumber")),
            description=model.text(line.get("Description")),
            quantity=model.count(line.get("Quantity")),
            unit_price=model.price(line.get("UnitPrice")),
            total=model.money(line.get("ExtendedPrice")),
            problem="; ".join(_said(line.get("Errors"))) or None,
            notes=_line_notes(line),
        )
        for line in model.mappings(value)
    ]


def _line_notes(line: dict[str, Any]) -> list[str]:
    messages = line.get("InfoMessages")
    notes = texts(messages) if isinstance(messages, list) else []
    stock, quantity = model.count(line.get("MouserATS")), model.count(line.get("Quantity"))
    if stock is not None and quantity is not None and quantity > stock:
        notes.append(f"Mouser has only {stock} to ship now")
    return notes


def _history_line(line: dict[str, Any], currency: str | None = None) -> model.CartLine:
    product = model.mapping(line.get("ProductInfo"))
    return model.CartLine(
        supplier_part_number=model.text(product.get("MouserPartNumber")),
        description=model.text(product.get("PartDescription")),
        quantity=model.count(line.get("Quantity")),
        unit_price=_shown_price(line.get("UnitPrice"), currency),
        total=_shown_amount(line.get("ExtPrice"), currency),
        problem=None,
    )


def _cart(answer: dict[str, Any]) -> model.Cart:
    cart_id = model.text(answer.get("CartKey"))
    if not cart_id:
        raise SupplierError(Code.BAD_RESPONSE, "Mouser's answer has no cart key")
    return model.Cart(
        cart_id=cart_id,
        currency=model.text(answer.get("CurrencyCode")),
        total=model.money(answer.get("MerchandiseTotal")),
        lines=_lines(answer.get("CartItems")),
        url=_CART_URL,
        notes=[f"Mouser says: {error}" for error in _said(answer.get("Errors"))],
    )


def _shipping_choice(method: dict[str, Any]) -> model.Choice | None:
    code, name = model.count(method.get("Code")), model.text(method.get("Method"))
    if code is None or not name:
        return None
    return model.Choice(str(code), name, model.money(method.get("Rate")))


def _payment_choice(payment: dict[str, Any]) -> model.Choice | None:
    method, name = model.count(payment.get("Method")), model.text(payment.get("Name"))
    if method is None or not name:
        return None
    card = model.text(payment.get("CreditCardLastFourDigits"))
    code = f"{method}:{card}" if card else str(method)
    label = f"{name} ending {card}" if card else name
    return model.Choice(code, label, None)


def _address(value: Any) -> str | None:
    address = model.mapping(value)
    keys = ("FirstName", "LastName", "Company", "AddressOne", "AddressTwo", "City")
    keys += ("StateOrProvince", "PostalCode", "CountryCode")
    return ", ".join(texts(address.get(k) for k in keys)) or None
