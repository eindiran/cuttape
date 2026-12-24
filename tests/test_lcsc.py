"""
LCSC: signatures, conversion, errors sent with status 200, and carts. The answers are cut from
the samples of https://www.lcsc.com/agent/docs.
"""

import hashlib
from typing import Any

import pytest

from cuttape.config import Config
from cuttape.errors import Code, SupplierError
from cuttape.suppliers import Connect
from cuttape.suppliers.lcsc import Lcsc, signature
from cuttape.transport import Effect
from fakes import FakeWeb, answer, body, query

KEYWORD = "/keywordsearch"
DETAILS = "/productdetails"
PRODUCT: dict[str, Any] = {
    "lcscProductNumber": "C5353278",
    "manufacturer": {"id": 13045, "name": "FOSAN"},
    "manufacturerProductNumber": "SMBJ54A",
    "package": "SMB",
    "packageType": "Tape & Reel (TR)",
    "description": "87.1VC Clamp 6.9A Ipp TVS DIODE SMB",
    "datasheetURL": "https://datasheet.example/c107.pdf?productCode=C5353278",
    "productPhotoURL": ["https://assets.example/front.jpg", "https://assets.example/back.jpg"],
    "isInStock": True,
    "minimumOrderQuantity": 10,
    "incrementQuantity": 10,
    "isOnSale": True,
    "productPrice": {
        "currency": "USD",
        "standardPricing": [
            {"breakQuantity": 10, "unitPrice": 0.0239, "discountRate": 0.5},
            {"breakQuantity": 100, "unitPrice": 0.0193, "discountRate": 0.5},
        ],
        "quantityAvailable": 100,
    },
}


def ok(result: Any) -> Any:
    return answer({"code": 200, "message": "ok", "success": True, "result": result})


def failed(code: int, message: str) -> Any:
    return answer({"code": code, "message": message, "success": False, "result": None})


@pytest.fixture
def lcsc(connect: Connect, config: Config) -> Lcsc:
    return connect(config, "lcsc", (Effect.READ, Effect.ACCOUNT))


def test_signature_follows_the_documented_steps() -> None:
    # Built by hand after https://www.lcsc.com/agent/authentication, which gives no example
    # result. Parameters are sorted and encoded, and one without a value is left out.
    text = (
        "key=K&nonce=N&secret=S&timestamp=1698765432"
        "&a=x+y&cartProducts=%5B%22%7B%5C%22n%5C%22%3A%5C%221%5C%22%7D%22%5D&z=1"
    )
    payload = {"z": 1, "a": "x y", "none": None, "cartProducts": [{"n": "1"}]}
    expected = hashlib.sha256(text.encode()).hexdigest()
    assert signature("K", "S", "N", 1698765432, payload) == expected


def test_part_by_c_number(web: FakeWeb, lcsc: Lcsc) -> None:
    web.on(DETAILS, ok(PRODUCT))
    matches = lcsc.part("c5353278")
    (part,) = matches.parts
    assert part.description == "SMB; 87.1VC Clamp 6.9A Ipp TVS DIODE SMB"
    assert part.product_url == "https://www.lcsc.com/product-detail/C5353278.html"
    (offer,) = part.offers
    assert (offer.stock, offer.min_order_quantity, offer.order_multiple) == (100, 10, 10)
    # The discount is in these prices already.
    assert offer.price_breaks == [(10, 0.0239), (100, 0.0193)]
    assert matches.currency == "USD"
    (sent,) = web.requests
    assert query(sent)["lcscProductNumber"] == "C5353278"
    assert sent.headers["key"] == "test-lcsc-key"
    signed = signature(
        "test-lcsc-key",
        "test-lcsc-secret/+",
        sent.headers["nonce"],
        int(sent.headers["timestamp"]),
        query(sent),
    )
    assert sent.headers["signature"] == signed
    assert "test-lcsc-secret" not in str(sent.headers)


def test_part_by_manufacturer_number(web: FakeWeb, lcsc: Lcsc) -> None:
    other = {**PRODUCT, "manufacturerProductNumber": "SMBJ54CA", "lcscProductNumber": "C1"}
    web.on(KEYWORD, ok({"productCount": 2, "products": [other, PRODUCT]}))
    assert [p.manufacturer_part_number for p in lcsc.part("SMBJ54A").parts] == ["SMBJ54A"]


def test_in_stock_search_drops_what_is_sold_out(web: FakeWeb, lcsc: Lcsc) -> None:
    sold_out = {**PRODUCT, "productPrice": {"quantityAvailable": 0}}
    web.on(KEYWORD, ok({"productCount": 2, "products": [sold_out, PRODUCT]}))
    assert [p.stock for p in lcsc.search("TVS", 5, in_stock=True).parts] == [100]
    assert query(web.requests[0])["inStockOnly"] == "true"


@pytest.mark.parametrize(("count", "total"), [(900, None), (2, 2)])
def test_a_filter_that_did_not_work_makes_up_no_total(
    web: FakeWeb, lcsc: Lcsc, count: int, total: int | None
) -> None:
    sold_out = {**PRODUCT, "productPrice": {"quantityAvailable": 0}}
    web.on(KEYWORD, ok({"productCount": count, "products": [sold_out, sold_out]}))
    matches = lcsc.search("TVS", 2, in_stock=True)
    assert (matches.parts, matches.total_matches) == ([], total)


def test_the_currency_is_the_one_of_the_answer(web: FakeWeb, lcsc: Lcsc) -> None:
    euros = {**PRODUCT, "productPrice": {**PRODUCT["productPrice"], "currency": "EUR"}}
    web.on(DETAILS, ok(euros))
    assert lcsc.part("C5353278").currency == "EUR"
    unpriced = {**PRODUCT, "lcscProductNumber": "C2", "productPrice": {"quantityAvailable": 0}}
    web.on(KEYWORD, ok({"productCount": 2, "products": [unpriced, PRODUCT]}))
    assert lcsc.search("TVS", 5, in_stock=False).currency == "USD"
    web.on(KEYWORD, ok({"productCount": 2, "products": [euros, PRODUCT]}))
    assert lcsc.search("TVS", 5, in_stock=False).currency is None


def test_a_cart_has_at_most_fifty_lines(web: FakeWeb, lcsc: Lcsc) -> None:
    with pytest.raises(SupplierError, match="at most 50"):
        lcsc.create_cart([(f"C{i}", 1) for i in range(51)])
    assert web.requests == []


@pytest.mark.parametrize(
    ("code", "message", "kind"),
    [
        (4003, "signature mismatch", Code.AUTH),
        (4003, "a business rule", Code.REJECTED),
        (430, "daily limit", Code.DAILY_QUOTA),
        (5002, "IP not authorized", Code.FORBIDDEN),
        (4001, "keyword is required.", Code.REJECTED),
    ],
)
def test_errors(web: FakeWeb, lcsc: Lcsc, code: int, message: str, kind: Code) -> None:
    web.on(KEYWORD, failed(code, message))
    with pytest.raises(SupplierError, match=message) as failure:
        lcsc.search("x", 1, in_stock=False)
    assert failure.value.code is kind


def test_unknown_c_number_is_no_match(web: FakeWeb, lcsc: Lcsc) -> None:
    web.on(DETAILS, failed(4003, "This product does not exist."))
    assert lcsc.part("C999999999").parts == []


def test_new_cart(web: FakeWeb, lcsc: Lcsc) -> None:
    refused = {
        "addResponse": "fail",
        "remark": "This product does not exist.",
        "cartProduct": {"lcscProductNumber": "C2859691"},
    }
    taken = {
        "addResponse": "success",
        "price": {"quantity": 1, "unitPrice": 1.5386, "discountRate": 0.9, "extendedPrice": 1.38},
        "cartProduct": {"lcscProductNumber": "C2761617", "description": "Battery charger"},
    }
    web.on(
        "/cart/v1/create",
        ok({"cartCode": "C2605", "currency": "USD", "cartProductDetails": [refused, taken]}),
    )
    cart = lcsc.create_cart([("C2859691", 100), ("C2761617", 1)])
    assert (cart.cart_id, cart.total) == ("C2605", 1.38)
    assert cart.lines[0].problem == "This product does not exist."
    assert cart.lines[1].unit_price == 1.38474
    (sent,) = web.requests
    assert body(sent)["cartProducts"][0] == {"lcscProductNumber": "C2859691", "quantity": "100"}


def test_a_cart_total_is_unknown_when_a_line_has_none(web: FakeWeb, lcsc: Lcsc) -> None:
    lines = [{"price": {"extendedPrice": 1.5}, "cartProduct": {}}, {"cartProduct": {}}]
    web.on("/cart/v1/search/product", ok({"cartCode": "C2605", "cartProductDetails": lines}))
    assert lcsc.cart("C2605").total is None


def test_details_of_another_part_are_not_returned(web: FakeWeb, lcsc: Lcsc) -> None:
    web.on(DETAILS, ok(PRODUCT), ok({}))
    assert lcsc.part("C1815").parts == []
    assert lcsc.part("C1815").parts == []


def test_order_status(web: FakeWeb, lcsc: Lcsc) -> None:
    order = {
        "orderCode": "WM26",
        "orderStatus": "In Progress",
        "orderAmount": 27.21,
        "currency": "USD",
    }
    line = {
        "lcscProductNumber": "C60474",
        "quantity": 100,
        "discountPrice": 0.0008,
        "extendedPrice": 0.08,
    }
    web.on("/v1/search/detail", ok({"orderCode": "WM26", "orderDetails": [line]}))
    web.on("/management/v1/search", ok({"orderCounts": 1, "orders": [order]}))
    state = lcsc.order("WM26")
    assert (state.status, state.total, state.lines[0].quantity) == ("In Progress", 27.21, 100)
    with pytest.raises(SupplierError) as failure:
        lcsc.order("WM99")
    assert failure.value.code is Code.NOT_FOUND
