"""
DigiKey's Product Information API V4.

https://developer.digikey.com/products/product-information-v4/productsearch
"""

from __future__ import annotations

import dataclasses
import hashlib
import json
import threading
import time
import urllib.parse
from http import HTTPStatus
from typing import TYPE_CHECKING, Any

from cuttape import model
from cuttape.errors import Code, DistributorError
from cuttape.state import Limits, read_private_json, write_private_json
from cuttape.transport import Endpoint

if TYPE_CHECKING:
    from collections.abc import Callable, Sequence

    from cuttape.config import Config
    from cuttape.transport import Response, Transport

NAME = "digikey"
# https://developer.digikey.com/documentation, "Rate Limits"
LIMITS = Limits(per_minute=120, per_day=1000)
_MAX_KEYWORD_CHARS = 250
# The most products one search returns.
_MAX_PRODUCTS = 50
# A token is renewed this long before it expires (seconds). They last about 10 minutes.
_RENEW_EARLY_S = 60.0
_NO_PART_NOTE = (
    "DigiKey has no part with this number. Search by keywords instead (search_parts), with the "
    "start of the number or a description."
)
_NO_STOCK_NOTE = (
    "Nothing in stock matches. Search again without the in-stock filter: the part may be sold out."
)
_NO_MATCH_NOTE = (
    "DigiKey matches only parts that fit every word. Use fewer words, or write sizes and values "
    "the way DigiKey does: M3X0.5, 0.1uF, 10 kOhms."
)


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


def classify(response: Response, retry_after_s: float | None) -> DistributorError | None:
    """
    The failure an answer of the product API reports.
    """
    status, message = response.status, _message(response)
    if status == HTTPStatus.TOO_MANY_REQUESTS:
        # The body of an exhausted quota says "Daily Ratelimit exceeded", that of an
        # exceeded minute "BurstLimit exceeded".
        code = Code.DAILY_QUOTA if "daily" in message.lower() else Code.RATE_LIMITED
        return DistributorError(code, message, retry_after_s)
    codes = {
        HTTPStatus.BAD_REQUEST: Code.REJECTED,
        HTTPStatus.UNAUTHORIZED: Code.AUTH,
        HTTPStatus.FORBIDDEN: Code.FORBIDDEN,
        HTTPStatus.NOT_FOUND: Code.NOT_FOUND,
    }
    code = codes.get(HTTPStatus(status)) if status in codes else None
    return DistributorError(code, message, retry_after_s) if code else None


def _classify_token(response: Response, retry_after_s: float | None) -> DistributorError | None:
    if response.status == HTTPStatus.TOO_MANY_REQUESTS:
        return DistributorError(Code.RATE_LIMITED, _message(response), retry_after_s)
    if HTTPStatus.BAD_REQUEST <= response.status < HTTPStatus.INTERNAL_SERVER_ERROR:
        return DistributorError(
            Code.AUTH, f"DigiKey refused the client ID and secret: {_message(response)}"
        )
    return None


class DigiKey:
    """
    Looks parts up at DigiKey. Safe to use from several threads.
    """

    name = NAME

    def __init__(
        self, config: Config, transport: Transport, now: Callable[[], float] = time.time
    ) -> None:
        """
        `now` is the clock, in Unix time.
        """
        self._config = config
        self._transport = transport
        self._now = now
        self._token_file = config.state_dir / "digikey_token.json"
        self._token_lock = threading.Lock()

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
        shown = found[:limit]
        notes = []
        if not shown and in_stock:
            notes.append(_NO_STOCK_NOTE)
        elif not shown:
            notes.append(_NO_MATCH_NOTE)
        elif len(found) > limit or (total or 0) > len(products):
            advice = (
                f"Raise the limit to {total} to see all."
                if total and total <= _MAX_PRODUCTS
                else "Add words to narrow the search."
            )
            notes.append(f"Only {len(shown)} of {total or 'more'} matches are shown. {advice}")
        return model.Matches(
            total_matches=total,
            retrieved_at=retrieved_at,
            may_be_stale_hours=model.DIGIKEY_KEYWORD_AGE_H,
            currency=_currency(answer),
            notes=notes,
            parts=shown,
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
        answer = self._call(Endpoint.DIGIKEY_KEYWORD, body=json.dumps(request).encode())
        if not isinstance(answer.get("Products"), list):
            raise DistributorError(Code.BAD_RESPONSE, "DigiKey's answer has no product list")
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

        Product details are current but name one product. When they have no match, or are
        refused for want of an account ID, the keyword search is used instead.
        """
        _check_length(number)
        notes = []
        try:
            answer = self._call(Endpoint.DIGIKEY_DETAILS, number=number)
        except DistributorError as e:
            no_account = self._config.digikey.account_id is None
            if e.code is not Code.NOT_FOUND:
                if not (no_account and e.code in {Code.REJECTED, Code.AUTH}):
                    raise
                notes.append(
                    f"DigiKey refused product details ({e.message}), so this is keyword search "
                    "data. DigiKey documents account_id in config.toml as required for them."
                )
        else:
            product = answer.get("Product")
            if not isinstance(product, dict):
                raise DistributorError(Code.BAD_RESPONSE, "DigiKey's answer has no product")
            if matches := self._numbered([product], number, answer, None):
                return matches
        products, answer, retrieved_at = self._keyword(number, _MAX_PRODUCTS, in_stock=False)
        if matches := self._numbered(products, number, answer, model.DIGIKEY_KEYWORD_AGE_H):
            return dataclasses.replace(matches, notes=[*notes, *matches.notes])
        return model.Matches(
            total_matches=0,
            retrieved_at=retrieved_at,
            may_be_stale_hours=model.DIGIKEY_KEYWORD_AGE_H,
            currency=_currency(answer),
            notes=[*notes, _NO_PART_NOTE],
            parts=[],
        )

    def _numbered(
        self,
        products: list[dict[str, Any]],
        number: str,
        answer: dict[str, Any],
        stale_hours: int | None,
    ) -> model.Matches | None:
        """
        The products numbered `number`. Without one, those that have it as an alternate
        number, and without those the ones whose own number differs only in punctuation.
        `notes` says when a match is not literal. None without any.

        Alternate numbers are compared literally: they are many, and one of an unrelated part
        can equal `number` once the punctuation is gone.
        """
        literal, loose = model.literal_key(number), model.loose_key(number)
        notes = []
        found = [p for p in products if literal in map(model.literal_key, _numbers(p))]
        if not found:
            found = [p for p in products if literal in map(model.literal_key, _other_names(p))]
            notes = [f'DigiKey lists "{number}" as an alternate number of what was found.']
        if not found and loose:
            close = [(p, n) for p in products for n in _numbers(p) if model.loose_key(n) == loose]
            found = [p for p in products if any(p is q for q, _ in close)]
            names = ", ".join(dict.fromkeys(f'"{n}"' for _, n in close))
            notes = [
                f'No part is numbered "{number}". Found {names}, which differs in punctuation: '
                "check that it is the part you mean."
            ]
        if not found:
            return None
        return model.Matches(
            total_matches=len(found),
            retrieved_at=model.timestamp(self._now()),
            may_be_stale_hours=stale_hours,
            currency=_currency(answer),
            notes=notes,
            parts=[_part(p) for p in found],
        )

    def _call(
        self, endpoint: Endpoint, *, number: str | None = None, body: bytes | None = None
    ) -> dict[str, Any]:
        """
        Call the product API, once more with a new token when the first is refused.
        """
        token = self._token()
        try:
            return self._authorized(endpoint, token, number, body)
        except DistributorError as e:
            if e.code is not Code.AUTH:
                raise
        return self._authorized(endpoint, self._token(refused=token), number, body)

    def _authorized(
        self, endpoint: Endpoint, token: str, number: str | None, body: bytes | None
    ) -> dict[str, Any]:
        settings = self._config.digikey
        client_id = self._config.credential("digikey_client_id")
        headers = {
            "Authorization": f"Bearer {token}",
            "X-DIGIKEY-Client-Id": client_id,
            "X-DIGIKEY-Locale-Site": settings.site,
            "X-DIGIKEY-Locale-Language": settings.language,
            "X-DIGIKEY-Locale-Currency": settings.currency,
        }
        if settings.account_id:
            headers["X-DIGIKEY-Account-Id"] = settings.account_id
        if body is not None:
            headers["Content-Type"] = "application/json"
        return self._transport.call(
            endpoint,
            classify,
            secrets=(*self._secrets(), token),
            number=number,
            headers=headers,
            body=body,
        )

    def _secrets(self) -> Sequence[str]:
        return (
            self._config.credential("digikey_client_id"),
            self._config.credential("digikey_client_secret"),
            self._config.digikey.account_id or "",
        )

    def _token(self, refused: str | None = None) -> str:
        """
        The cached access token, or a new one when it is missing, about to expire, issued
        to another client ID, or equal to `refused`.
        """
        client_id, client_secret, _ = self._secrets()
        owner = hashlib.sha256(client_id.encode()).hexdigest()
        with self._token_lock:
            cached = read_private_json(self._token_file)
            token, expires_at = cached.get("token"), cached.get("expires_at")
            if (
                isinstance(token, str)
                and isinstance(expires_at, int | float)
                and cached.get("client") == owner
                and self._now() < expires_at - _RENEW_EARLY_S
                and token != refused
            ):
                return token
            form = {
                "client_id": client_id,
                "client_secret": client_secret,
                "grant_type": "client_credentials",
            }
            requested_at = self._now()
            answer = self._transport.call(
                Endpoint.DIGIKEY_TOKEN,
                _classify_token,
                secrets=self._secrets(),
                headers={"Content-Type": "application/x-www-form-urlencoded"},
                body=urllib.parse.urlencode(form).encode(),
            )
            token, lifetime = answer.get("access_token"), model.count(answer.get("expires_in"))
            if not isinstance(token, str) or not token or lifetime is None:
                raise DistributorError(Code.BAD_RESPONSE, "DigiKey's token answer has no token")
            write_private_json(
                self._token_file,
                {"token": token, "expires_at": requested_at + lifetime, "client": owner},
            )
            return token


def _currency(answer: dict[str, Any]) -> str | None:
    return model.text(model.mapping(answer.get("SearchLocaleUsed")).get("Currency"))


def _check_length(query: str) -> None:
    if len(query) > _MAX_KEYWORD_CHARS:
        raise DistributorError(
            Code.INVALID_QUERY, f"DigiKey takes at most {_MAX_KEYWORD_CHARS} characters"
        )


def _numbers(product: dict[str, Any]) -> list[str]:
    """
    The manufacturer's number of a product and DigiKey's number of each packaging.
    """
    variations = model.mappings(product.get("ProductVariations"))
    numbers = [
        product.get("ManufacturerProductNumber"),
        *(v.get("DigiKeyProductNumber") for v in variations),
    ]
    return [number for number in map(model.text, numbers) if number]


def _other_names(product: dict[str, Any]) -> list[str]:
    names = product.get("OtherNames")
    return [n for n in map(model.text, names) if n] if isinstance(names, list) else []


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


def _offer(variation: dict[str, Any]) -> model.Offer:
    marketplace = variation.get("MarketPlace")
    return model.Offer(
        distributor_part_number=model.text(variation.get("DigiKeyProductNumber")),
        packaging=model.text(model.mapping(variation.get("PackageType")).get("Name")),
        stock=model.count(variation.get("QuantityAvailableforPackageType")),
        min_order_quantity=model.positive(variation.get("MinimumOrderQuantity")),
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
    )
