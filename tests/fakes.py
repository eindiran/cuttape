"""
Stand-ins for the suppliers: answers shaped after the published API specs, and a
`send` that plays them back and keeps the requests.
"""

import json
import urllib.parse
from collections.abc import Callable, Mapping
from dataclasses import dataclass, field
from typing import Any

from cuttape.transport import Request, Response

CLIENT_ID = "test-client-id"
CLIENT_SECRET = "test-client-secret/+"
CREDENTIALS = {
    "mouser_api_key": "test-search-key/+",
    "mouser_order_key": "test-order-key/+",
    "lcsc_api_key": "test-lcsc-key",
    "lcsc_api_secret": "test-lcsc-secret/+",
    "mcmaster_username": "a-user",
    "mcmaster_password": "a-pass/+",
}
SECRETS = (CLIENT_ID, CLIENT_SECRET)

TOKEN_PATH = "/v1/oauth2/token"
DK_KEYWORD_PATH = "/products/v4/search/keyword"
DK_DETAILS_PATH = "/productdetails"


class Clock:
    """
    A clock that only `sleep` moves.
    """

    def __init__(self) -> None:
        self.time = 1_800_000_000.0
        self.slept: list[float] = []

    def now(self) -> float:
        return self.time

    def sleep(self, seconds: float) -> None:
        self.slept.append(seconds)
        self.time += seconds


def answer(document: Any, status: int = 200, headers: Mapping[str, str] | None = None) -> Response:
    return Response(status, headers or {}, json.dumps(document).encode())


Reply = Response | Exception | Callable[[Request], Response]


@dataclass
class FakeWeb:
    """
    Answers by the end of the URL's path. The last reply of a path repeats.
    """

    replies: dict[str, list[Reply]] = field(default_factory=dict)
    requests: list[Request] = field(default_factory=list)

    def on(self, path: str, *replies: Reply) -> None:
        self.replies[path] = list(replies)

    def __call__(self, request: Request) -> Response:
        self.requests.append(request)
        path = request.url.partition("?")[0]
        for suffix, queue in self.replies.items():
            if path.endswith(suffix):
                reply = queue.pop(0) if len(queue) > 1 else queue[0]
                if isinstance(reply, Exception):
                    raise reply
                return reply if isinstance(reply, Response) else reply(request)
        raise AssertionError(f"no reply for {path}")

    def sent_to(self, path: str) -> list[Request]:
        return [r for r in self.requests if r.url.partition("?")[0].endswith(path)]


def token(value: str = "token-1", expires_in: int = 599) -> Response:
    return answer({"access_token": value, "expires_in": expires_in, "token_type": "Bearer"})


def dk_product(**changes: Any) -> dict[str, Any]:
    return {
        "Description": {"ProductDescription": "IC REG LINEAR 3.3V 1A SOT223"},
        "Manufacturer": {"Id": 497, "Name": "Example Semi"},
        "ManufacturerProductNumber": "REG1117-33",
        "UnitPrice": 0.55,
        "ProductUrl": "https://www.digikey.com/en/products/detail/x/1",
        "DatasheetUrl": "//example.com/reg1117.pdf",
        "ProductVariations": [
            {
                "DigiKeyProductNumber": "497-1-2-ND",
                "PackageType": {"Id": 1, "Name": "Tape & Reel (TR)"},
                "StandardPricing": [{"BreakQuantity": 2500, "UnitPrice": 0.21}],
                "MarketPlace": False,
                "QuantityAvailableforPackageType": 5000,
                "MinimumOrderQuantity": 2500,
                "StandardPackage": 2500,
            },
            {
                "DigiKeyProductNumber": "497-1-1-ND",
                "PackageType": {"Id": 2, "Name": "Cut Tape (CT)"},
                "StandardPricing": [
                    {"BreakQuantity": 1, "UnitPrice": 0.55},
                    {"BreakQuantity": 10, "UnitPrice": 0.482},
                ],
                "MarketPlace": False,
                "QuantityAvailableforPackageType": 7321,
                "MinimumOrderQuantity": 1,
                "StandardPackage": 1,
            },
        ],
        "QuantityAvailable": 12321,
        "ProductStatus": {"Id": 0, "Status": "Active"},
        "ManufacturerLeadWeeks": "12",
        **changes,
    }


def dk_link(number: str, digikey_number: str, **changes: Any) -> dict[str, Any]:
    """
    An entry of DigiKey's substitutes or associations.
    """
    return {
        "ProductUrl": f"/en/products/detail/x/{number}/1",
        "Description": "IC OP AMP",
        "Manufacturer": {"Id": 488, "Name": "onsemi"},
        "ManufacturerProductNumber": number,
        "UnitPrice": "0.26",
        "QuantityAvailable": 50,
        "DigiKeyProductNumber": digikey_number,
        **changes,
    }


def dk_offer(number: str, stock: int | None, **changes: Any) -> dict[str, Any]:
    stated = {} if stock is None else {"QuantityAvailableforPackageType": stock}
    return {"DigiKeyProductNumber": number, **stated, **changes}


def without(product: dict[str, Any], *keys: str) -> dict[str, Any]:
    return {k: v for k, v in product.items() if k not in keys}


def dk_details(product: dict[str, Any] | None = None) -> Response:
    used = {"Site": "US", "Language": "en", "Currency": "USD"}
    return answer({"SearchLocaleUsed": used, "Product": product or dk_product()})


def dk_keyword(
    *products: dict[str, Any], exact: tuple[dict[str, Any], ...] = (), total: int | None = 6463
) -> Response:
    return answer(
        {
            "Products": list(products),
            "ExactMatches": list(exact),
            **({} if total is None else {"ProductsCount": total}),
            "SearchLocaleUsed": {"Site": "US", "Language": "en", "Currency": "USD"},
        }
    )


def dk_error(status: int, message: str, headers: Mapping[str, str] | None = None) -> Response:
    return answer({"StatusCode": status, "ErrorMessage": message}, status, headers)


def body(request: Request) -> Any:
    """
    The JSON a request sent.
    """
    return json.loads(request.body or b"null")


def query(request: Request) -> dict[str, str]:
    """
    The query parameters of a request.
    """
    return dict(urllib.parse.parse_qsl(urllib.parse.urlsplit(request.url).query))
