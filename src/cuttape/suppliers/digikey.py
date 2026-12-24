"""
DigiKey's APIs for product information V4 and order status V4.

https://developer.digikey.com/products

Both take the same client ID, and the app it belongs to has to be subscribed to each. The other
APIs want a person to log in, and are not used.
"""

from __future__ import annotations

import dataclasses
import json
import re
import time
import urllib.parse
from http import HTTPStatus
from typing import TYPE_CHECKING, Any

from cuttape import model
from cuttape.errors import Code, SupplierError
from cuttape.state import Limits
from cuttape.suppliers.base import (
    TokenCache,
    linked_files,
    numbered,
    one_part,
    part_files,
    texts,
)
from cuttape.transport import Effect, Endpoint, fetch_public

if TYPE_CHECKING:
    from collections.abc import Callable, Sequence

    from cuttape.config import Config
    from cuttape.transport import Classify, Response, Transport

NAME = "digikey"


class Api(Endpoint):
    """
    The requests this module can make.
    """

    TOKEN = ("POST", "https://api.digikey.com/v1/oauth2/token", Effect.READ)
    KEYWORD = ("POST", "https://api.digikey.com/products/v4/search/keyword", Effect.READ)
    DETAILS = (
        "GET",
        "https://api.digikey.com/products/v4/search/{number}/productdetails",
        Effect.READ,
    )
    SUBSTITUTES = (
        "GET",
        "https://api.digikey.com/products/v4/search/{number}/substitutions",
        Effect.READ,
    )
    ASSOCIATIONS = (
        "GET",
        "https://api.digikey.com/products/v4/search/{number}/associations",
        Effect.READ,
    )
    MEDIA = ("GET", "https://api.digikey.com/products/v4/search/{number}/media", Effect.READ)

    ORDER = ("GET", "https://api.digikey.com/orderstatus/v4/salesorder/{number}", Effect.READ)
    ORDERS = ("GET", "https://api.digikey.com/orderstatus/v4/orders", Effect.READ)


# What an app has to be subscribed to for a request, besides product information.
_SUBSCRIPTIONS = {
    Api.ORDER: "Order Status",
    Api.ORDERS: "Order Status",
}
# https://developer.digikey.com/documentation, "Rate Limits". cuttape counts all APIs together.
LIMITS = Limits(per_minute=120, per_day=1000)
_MAX_KEYWORD_CHARS = 250
# The most products one search returns.
_MAX_PRODUCTS = 50
# "Keyword search data is cached and may be up to 24 hours stale."
# https://developer.digikey.com/faq
_KEYWORD_AGE_H = 24
# A token is renewed this long before it expires (seconds). They last about 10 minutes.
_RENEW_EARLY_S = 60.0
# The most orders one request returns.
_MAX_ORDERS = 25
_DAY_S = 86400
_MAX_LABEL_CHARS = 80
_ASSOCIATIONS = {
    "MatingProducts": "mating part",
    "AssociatedProducts": "accessory",
    "ForUseWithProducts": "for use with",
    "Kits": "kit with it",
}
_SITE = "https://www.digikey.com"
_MEDIA_KINDS = {
    "Datasheets": model.FileKind.DATASHEET,
    "Product Photos": model.FileKind.IMAGE,
    "CAD Models": model.FileKind.CAD,
}
# Pages of other sites where a person can get symbols, footprints and 3D models.
_EDA_PAGES = "EDA Models"
# These serve web pages about the part. Its files are on other hosts.
_PAGE_HOSTS = {"www.digikey.com", "media.digikey.com", "forum.digikey.com"}


def _message(response: Response) -> str:
    """
    What an error answer says, with its status.
    """
    document = model.mapping(response.json())
    said = [
        document.get(key)
        for key in ("ErrorMessage", "ErrorDetails", "title", "detail", "error_description")
    ]
    parts = dict.fromkeys(s for s in map(model.text, said) if s)
    return ": ".join([f"HTTP {response.status}", *parts])


def classify(response: Response, retry_after_s: float | None) -> SupplierError | None:
    """
    The failure an answer of the product API reports.
    """
    status, message = response.status, _message(response)
    if status == HTTPStatus.TOO_MANY_REQUESTS:
        # The body of an exhausted quota says "Daily Ratelimit exceeded", that of an
        # exceeded minute "BurstLimit exceeded".
        code = Code.DAILY_QUOTA if "daily" in message.lower() else Code.RATE_LIMITED
        return SupplierError(code, message, retry_after_s)
    codes: dict[int, Code] = {
        HTTPStatus.BAD_REQUEST: Code.REJECTED,
        HTTPStatus.UNAUTHORIZED: Code.AUTH,
        HTTPStatus.FORBIDDEN: Code.FORBIDDEN,
        HTTPStatus.NOT_FOUND: Code.NOT_FOUND,
    }
    code = codes.get(status)
    return SupplierError(code, message, retry_after_s) if code else None


def _classify_subscribed(name: str) -> Classify:
    """
    `classify` for an API that the app can lack.
    """

    def check(response: Response, retry_after_s: float | None) -> SupplierError | None:
        failure = classify(response, retry_after_s)
        if (
            failure
            and failure.code is Code.AUTH
            and re.search(r"not subscribed|invalid client-?id", failure.message, re.I)
        ):
            # A new token would not help.
            return SupplierError(
                Code.FORBIDDEN,
                f"your DigiKey app is not subscribed to the {name} API. Add it to the app under "
                "Organizations on developer.digikey.com",
            )
        return failure

    return check


def _classify_token(response: Response, retry_after_s: float | None) -> SupplierError | None:
    if response.status == HTTPStatus.TOO_MANY_REQUESTS:
        return SupplierError(Code.RATE_LIMITED, _message(response), retry_after_s)
    if HTTPStatus.BAD_REQUEST <= response.status < HTTPStatus.INTERNAL_SERVER_ERROR:
        return SupplierError(
            Code.AUTH, f"DigiKey refused the client ID and secret: {_message(response)}"
        )
    return None


class DigiKey:
    """
    Looks parts up at DigiKey. Safe to use from several threads.
    """

    name = NAME
    label = "DigiKey"

    def __init__(
        self, config: Config, transport: Transport, now: Callable[[], float] = time.time
    ) -> None:
        """
        `now` is the clock, in Unix time.
        """
        self._config = config
        self._transport = transport
        self._now = now
        self._tokens = TokenCache(
            config.state_dir / "digikey_token.json",
            self._login,
            renew_early_s=_RENEW_EARLY_S,
            now=now,
        )

    def search(self, keywords: str, limit: int, *, in_stock: bool) -> model.Matches:
        """
        The first `limit` keyword matches, exact part number matches before the others.
        """
        products, answer, retrieved_at = self._keyword(keywords, limit, in_stock=in_stock)
        found = [_part(product) for product in products]
        if in_stock:
            # The filter is not documented to cover ExactMatches.
            found = [p for p in found if p.stock != 0]
        total = model.count(answer.get("ProductsCount"))
        if total is None and not products:
            # DigiKey leaves the count out when nothing matches.
            total = 0
        return model.Matches(
            total_matches=total,
            retrieved_at=retrieved_at,
            may_be_stale_hours=_KEYWORD_AGE_H,
            currency=_currency(answer),
            notes=[],
            parts=found[:limit],
        )

    def _keyword(
        self, keywords: str, limit: int, *, in_stock: bool
    ) -> tuple[list[dict[str, Any]], dict[str, Any], str]:
        """
        The distinct products of a keyword search, the whole answer, and when it came.
        """
        _check_length(keywords)
        request: dict[str, Any] = {"Keywords": keywords, "Limit": limit, "Offset": 0}
        if in_stock:
            request["FilterOptionsRequest"] = {"SearchOptions": ["InStock"]}
        answer = self._call(Api.KEYWORD, body=json.dumps(request).encode())
        if not isinstance(answer.get("Products"), list):
            raise SupplierError(Code.BAD_RESPONSE, "DigiKey's answer has no product list")
        products = {
            (
                model.text(model.mapping(product.get("Manufacturer")).get("Name")),
                model.text(product.get("ManufacturerProductNumber")),
                model.text(product.get("ProductUrl")),
            ): product
            for product in [
                *model.mappings(answer.get("ExactMatches")),
                *model.mappings(answer["Products"]),
            ]
        }
        return list(products.values()), answer, model.timestamp(self._now())

    def part(self, number: str) -> model.Matches:
        """
        The parts whose manufacturer or DigiKey number is `number`.

        Product details are current but name one product. When they have no match, the
        keyword search is used instead.
        """
        found, answer, stale_hours, notes = self._numbered(number)
        return model.Matches(
            total_matches=len(found),
            retrieved_at=model.timestamp(self._now()),
            may_be_stale_hours=stale_hours,
            currency=_currency(answer),
            notes=notes,
            parts=[_part(p) for p in found],
        )

    def files(self, number: str) -> model.PartFiles:
        """
        The files of the one part with this number.
        """
        found, _, _, notes = self._numbered(number)
        product = one_part(found, number, _numbers, _part)
        files = linked_files(product.get("DatasheetUrl"), [product.get("PhotoUrl")])
        own = _numbers(product)
        more: list[str] = []
        try:
            # Other makers can use the manufacturer's number.
            media = self._call(Api.MEDIA, number=_own_number(product))
        except SupplierError as e:
            if e.code is not Code.NOT_FOUND:
                more = [f"DigiKey's list of further files failed: {e.message}."]
        else:
            listed, more = _media(media)
            kinds = {file.kind for file in listed}
            files = [*(file for file in files if file.kind not in kinds), *listed]
        part = part_files(number, notes, own, files)
        return dataclasses.replace(part, notes=[*part.notes, *more])

    def fetch(self, file: model.RemoteFile) -> Response:
        """
        The content of a file that `files` gave.
        """
        return fetch_public(file.url or "")

    def related(self, number: str, kind: model.RelatedKind, limit: int) -> model.Related:
        """
        The substitutes or accessories that DigiKey lists for the one part with this number,
        up to `limit` of each relation.
        """
        found, _, _, notes = self._numbered(number)
        own = _own_number(one_part(found, number, _numbers, _part))
        substitutes = kind is model.RelatedKind.SUBSTITUTES
        try:
            # Other makers can use the manufacturer's number.
            answer = self._call(Api.SUBSTITUTES if substitutes else Api.ASSOCIATIONS, number=own)
        except SupplierError as e:
            if e.code is not Code.NOT_FOUND:
                raise
            answer = {}
        if substitutes:
            linked = [
                (model.text(p.get("SubstituteType")) or "substitute", p)
                for p in model.mappings(answer.get("ProductSubstitutes"))
            ]
        else:
            groups = model.mapping(answer.get("ProductAssociations"))
            linked = [
                (relation, p)
                for key, relation in _ASSOCIATIONS.items()
                for p in model.mappings(groups.get(key))
            ]
        parts = _related(linked)
        shown: list[model.RelatedPart] = []
        for relation in dict.fromkeys(p.relation for p in parts):
            same = [p for p in parts if p.relation == relation]
            shown += same[:limit]
            if len(same) > limit:
                notes = [*notes, f'Only {limit} of {len(same)} with the relation "{relation}".']
        return model.Related(
            number=own,
            retrieved_at=model.timestamp(self._now()),
            currency=_currency(answer),
            notes=notes,
            parts=shown,
        )

    def order(self, order_id: str) -> model.OrderState:
        """
        An order by its sales order number, which is the one DigiKey shows to customers.
        """
        if not order_id.isdecimal():
            raise SupplierError(Code.INVALID_QUERY, "a DigiKey sales order number has only digits")
        return _order(self._call(Api.ORDER, number=order_id))

    def orders(self, days: int) -> model.Orders:
        """
        The sales orders of the last `days` days. DigiKey can split one order into several.
        """
        answer = self._call(
            Api.ORDERS,
            query={
                "StartDate": model.timestamp(self._now() - days * _DAY_S)[:10],
                # A day ahead, since the date here can be behind DigiKey's.
                "EndDate": model.timestamp(self._now() + _DAY_S)[:10],
                "PageSize": str(_MAX_ORDERS),
            },
        )
        if not isinstance(answer.get("Orders"), list):
            raise SupplierError(Code.BAD_RESPONSE, "DigiKey's answer has no order list")
        placed = model.mappings(answer["Orders"])
        found = [_order(s) for order in placed for s in model.mappings(order.get("SalesOrders"))]
        total = model.count(answer.get("TotalOrders"))
        more = total is not None and total > len(placed)
        return model.Orders(
            notes=[f"Only {len(placed)} of {total} orders are shown. Ask for fewer days."]
            if more
            else [],
            orders=sorted(found, key=lambda o: o.placed_on or "", reverse=True),
        )

    def _numbered(
        self, number: str
    ) -> tuple[list[dict[str, Any]], dict[str, Any], int | None, list[str]]:
        """
        The products with this number, the answer they are from, its age, and notes.
        """
        _check_length(number)
        try:
            answer = self._call(Api.DETAILS, number=number)
        except SupplierError as e:
            if e.code is not Code.NOT_FOUND:
                raise
        else:
            product = answer.get("Product")
            if not isinstance(product, dict):
                raise SupplierError(Code.BAD_RESPONSE, "DigiKey's answer has no product")
            found, matched = numbered([product], number, _numbers, _other_names)
            if found:
                return found, answer, None, matched
        products, answer, _ = self._keyword(number, _MAX_PRODUCTS, in_stock=False)
        found, matched = numbered(products, number, _numbers, _other_names)
        return found, answer, _KEYWORD_AGE_H, matched

    def _call(self, endpoint: Api, **request: Any) -> dict[str, Any]:
        """
        The JSON object of an answer. `request` has arguments of `Transport.call`.
        """
        name = _SUBSCRIPTIONS.get(endpoint)
        check = _classify_subscribed(name) if name else classify

        def call(token: str) -> dict[str, Any]:
            headers = self._headers(token)
            if "body" in request:
                headers["Content-Type"] = "application/json"
            secrets = (*self._secrets(), token)
            return self._transport.call(
                endpoint, check, secrets=secrets, headers=headers, **request
            )

        return self._tokens.use(self._config.credential("digikey_client_id"), call)

    def _headers(self, token: str) -> dict[str, str]:
        settings = self._config.digikey
        client_id = self._config.credential("digikey_client_id")
        return {
            "Authorization": f"Bearer {token}",
            "X-DIGIKEY-Client-Id": client_id,
            "X-DIGIKEY-Locale-Site": settings.site,
            "X-DIGIKEY-Locale-Language": settings.language,
            "X-DIGIKEY-Locale-Currency": settings.currency,
        }

    def _secrets(self) -> tuple[str, str]:
        return (
            self._config.credential("digikey_client_id"),
            self._config.credential("digikey_client_secret"),
        )

    def _login(self) -> tuple[str, float]:
        """
        An access token and the Unix time it expires at.
        """
        client_id, client_secret = self._secrets()
        form = {
            "client_id": client_id,
            "client_secret": client_secret,
            "grant_type": "client_credentials",
        }
        requested_at = self._now()
        answer = self._transport.call(
            Api.TOKEN,
            _classify_token,
            secrets=self._secrets(),
            headers={"Content-Type": "application/x-www-form-urlencoded"},
            body=urllib.parse.urlencode(form).encode(),
            # The quota is for the Product Information API, which the token is not in.
            counted=False,
        )
        token, lifetime = (
            model.text(answer.get("access_token")),
            model.count(answer.get("expires_in")),
        )
        if not token or lifetime is None:
            raise SupplierError(Code.BAD_RESPONSE, "DigiKey's token answer has no token")
        return token, requested_at + lifetime


def _currency(answer: dict[str, Any]) -> str | None:
    return model.text(model.mapping(answer.get("SearchLocaleUsed")).get("Currency"))


def _check_length(query: str) -> None:
    if len(query) > _MAX_KEYWORD_CHARS:
        raise SupplierError(
            Code.INVALID_QUERY, f"DigiKey takes at most {_MAX_KEYWORD_CHARS} characters"
        )


def _numbers(product: dict[str, Any]) -> list[str]:
    """
    The manufacturer's number of a product and DigiKey's number of each packaging.
    """
    variations = model.mappings(product.get("ProductVariations"))
    return texts(
        [
            product.get("ManufacturerProductNumber"),
            *(v.get("DigiKeyProductNumber") for v in variations),
        ]
    )


def _own_number(product: dict[str, Any]) -> str:
    """
    The number to ask DigiKey for more about a product by. The listings of third-party sellers
    have fewer files and links than its own.
    """
    own = [
        v.get("DigiKeyProductNumber")
        for v in model.mappings(product.get("ProductVariations"))
        if v.get("MarketPlace") is not True
    ]
    return [*_numbers(product), *texts(own)][-1]


def _other_names(product: dict[str, Any]) -> list[str]:
    names = product.get("OtherNames")
    return texts(names) if isinstance(names, list) else []


def _stock(product: dict[str, Any], offers: Sequence[model.Offer]) -> int | None:
    """
    The largest stock of one offer, or DigiKey's figure for the part when no offer has one.

    DigiKey's figure is left out for sold-out parts and can be more than its offers hold.
    """
    stated = [offer.stock for offer in offers if offer.stock is not None]
    if any(stated) or (stated and len(stated) == len(offers)):
        return max(stated)
    return model.count(product.get("QuantityAvailable"))


def _description(product: dict[str, Any]) -> str | None:
    """
    DigiKey's short and detailed descriptions. The short one is cut at 32 characters and
    often loses the size, the detailed one can leave out the pack size or the type.
    """
    description = model.mapping(product.get("Description"))
    short = model.text(description.get("ProductDescription"))
    detailed = model.text(description.get("DetailedDescription"))
    if short and detailed and short.casefold() not in detailed.casefold():
        return f"{short}; {detailed}"
    return detailed or short


def _lifecycle(product: dict[str, Any]) -> str | None:
    if status := model.text(model.mapping(product.get("ProductStatus")).get("Status")):
        return status
    if product.get("Discontinued") is True:
        return "Discontinued"
    return "End of life" if product.get("EndOfLife") is True else None


def _reel(variation: dict[str, Any]) -> int | None:
    """
    How many pieces a whole reel or tape box has, which is only sold whole. None for other
    packagings: a bulk part can have a standard package of 500 and be sold by the piece.
    """
    packaging = model.text(model.mapping(variation.get("PackageType")).get("Name")) or ""
    least = model.count(variation.get("MinimumOrderQuantity")) or 0
    if least <= 1 or not re.match(r"tape (&|and) (reel|box)", packaging, re.I):
        return None
    return model.positive(variation.get("StandardPackage")) or least


def _offer(variation: dict[str, Any]) -> model.Offer:
    marketplace = variation.get("MarketPlace")
    return model.Offer(
        supplier_part_number=model.text(variation.get("DigiKeyProductNumber")),
        packaging=model.text(model.mapping(variation.get("PackageType")).get("Name")),
        stock=model.count(variation.get("QuantityAvailableforPackageType")),
        min_order_quantity=model.positive(variation.get("MinimumOrderQuantity")),
        order_multiple=_reel(variation),
        marketplace=marketplace if isinstance(marketplace, bool) else None,
        price_breaks=[
            model.PriceBreak(quantity, model.price(entry.get("UnitPrice")))
            for entry in model.mappings(variation.get("StandardPricing"))
            if (quantity := model.positive(entry.get("BreakQuantity")))
        ],
    )


def _part(product: dict[str, Any]) -> model.Part:
    # DigiKey sends 0 for parts that only third parties sell.
    weeks = model.positive(product.get("ManufacturerLeadWeeks"))
    offers = [_offer(v) for v in model.mappings(product.get("ProductVariations"))]
    return model.Part(
        manufacturer=model.text(model.mapping(product.get("Manufacturer")).get("Name")),
        manufacturer_part_number=model.text(product.get("ManufacturerProductNumber")),
        description=_description(product),
        stock=_stock(product, offers),
        lead_time_days=None if weeks is None else weeks * 7,
        lifecycle=_lifecycle(product),
        product_url=model.url(product.get("ProductUrl")),
        datasheet_url=model.url(product.get("DatasheetUrl")),
        offers=offers,
        notes=_notes(product),
        parameters=_parameters(product),
    )


def _related(linked: Sequence[tuple[str, dict[str, Any]]]) -> list[model.RelatedPart]:
    """
    One entry for each relation and part. DigiKey lists each packaging on its own.
    """
    groups: dict[tuple[str, str | None, str | None], list[dict[str, Any]]] = {}
    for relation, product in linked:
        maker = model.text(model.mapping(product.get("Manufacturer")).get("Name"))
        key = (relation, maker, model.text(product.get("ManufacturerProductNumber")))
        groups.setdefault(key, []).append(product)
    parts = []
    for (relation, maker, number), products in groups.items():
        stocks = [model.count(p.get("QuantityAvailable")) for p in products]
        prices = [_written_price(p.get("UnitPrice")) for p in products]
        address = model.text(products[0].get("ProductUrl")) or ""
        parts.append(
            model.RelatedPart(
                relation=relation,
                manufacturer=maker,
                manufacturer_part_number=number,
                description=model.text(products[0].get("Description")),
                stock=max((s for s in stocks if s is not None), default=None),
                unit_price=min((p for p in prices if p is not None), default=None),
                supplier_part_numbers=texts(p.get("DigiKeyProductNumber") for p in products),
                # Those of substitutes have no host.
                product_url=model.url(f"{_SITE}{address}" if address[:1] == "/" else address),
            )
        )
    return parts


def _written_price(value: Any) -> float | None:
    """
    A price that comes as text, such as "0.26". A "0" stands for one that is not stated.
    """
    try:
        return model.price(float(value))
    except (TypeError, ValueError):
        return None


def _order(sales_order: dict[str, Any]) -> model.OrderState:
    status = model.mapping(sales_order.get("Status"))
    number = model.count(sales_order.get("SalesOrderId"))
    if number is None:
        raise SupplierError(Code.BAD_RESPONSE, "DigiKey's answer has no sales order number")
    return model.OrderState(
        order_id=str(number),
        status=model.text(status.get("ShortDescription"))
        or model.text(status.get("SalesOrderStatus")),
        currency=model.text(sales_order.get("Currency")),
        total=model.money(sales_order.get("TotalPrice")),
        lines=[_order_line(line) for line in model.mappings(sales_order.get("LineItems"))],
        placed_on=(model.text(sales_order.get("DateEntered")) or "")[:10] or None,
    )


def _order_line(line: dict[str, Any]) -> model.CartLine:
    notes = []
    for key, said in (("QuantityShipped", "shipped"), ("QuantityBackOrder", "on backorder")):
        if count := model.positive(line.get(key)):
            notes.append(f"{count} {said}.")
    for shipment in model.mappings(line.get("ItemShipments")):
        tracking = model.text(shipment.get("TrackingNumber"))
        expected = (model.text(shipment.get("ExpectedDeliveryDate")) or "")[:10]
        if tracking or expected:
            notes.append(
                f"Tracking number {tracking or 'unknown'}, expected {expected or 'unknown'}."
            )
    return model.CartLine(
        supplier_part_number=model.text(line.get("DigiKeyProductNumber")),
        description=model.text(line.get("Description")),
        quantity=model.count(line.get("QuantityOrdered")),
        unit_price=model.price(line.get("UnitPrice")),
        total=model.money(line.get("TotalPrice")),
        problem=None,
        notes=notes,
    )


def _media(answer: dict[str, Any]) -> tuple[list[model.RemoteFile], list[str]]:
    """
    The files among a part's media, and notes with the pages that have CAD models.
    """
    files, notes = [], []
    for link in model.mappings(answer.get("MediaLinks")):
        kind, title = model.text(link.get("MediaType")) or "", model.text(link.get("Title")) or ""
        address = model.url(link.get("Url"))
        if not address or urllib.parse.urlsplit(address).hostname in _PAGE_HOSTS:
            continue
        if kind == _EDA_PAGES:
            notes.append(f"CAD models to get in a browser: {title}, {address}")
            continue
        known = _MEDIA_KINDS.get(kind)
        label = title if known else ", ".join(filter(None, (kind, title)))
        files.append(
            model.RemoteFile(
                known or model.FileKind.DOCUMENT, (label or kind)[:_MAX_LABEL_CHARS], address
            )
        )
    return files, notes


def _notes(product: dict[str, Any]) -> list[str]:
    """
    What can make buying the part a mistake.
    """
    notes = []
    if last := model.text(product.get("DateLastBuyChance")):
        notes.append(f"Last chance to buy: {last[:10]}.")
    if product.get("Ncnr") is True:
        notes.append("An order of it cannot be canceled, and it cannot be returned.")
    if any(v.get("TariffActive") is True for v in model.mappings(product.get("ProductVariations"))):
        notes.append("DigiKey marks it as subject to a tariff: the price at checkout can differ.")
    return notes


def _parameters(product: dict[str, Any]) -> dict[str, str]:
    found: dict[str, str] = {}
    for entry in model.mappings(product.get("Parameters")):
        name, value = model.text(entry.get("ParameterText")), model.text(entry.get("ValueText"))
        # A dash stands for a value that is not stated.
        if name and value and value != "-":
            found[name] = f"{found[name]}, {value}" if name in found else value
    return found
