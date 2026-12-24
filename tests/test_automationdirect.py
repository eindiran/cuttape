"""
AutomationDirect's product API. The answers are ones it gave.
"""

from typing import Any

import pytest

from cuttape.config import Config
from cuttape.errors import Code, SupplierError
from cuttape.suppliers import Connect
from cuttape.suppliers.automationdirect import AutomationDirect
from cuttape.transport import Effect, Response
from fakes import FakeWeb, answer

PRODUCTS = "/rest/v1/products"
FILLER = {
    "id": "D2-FILL",
    "sku": "D2-FILL",
    "part_number": "D2-FILL",
    "name": "DL205 I/O FILLER MODULE, COVER INCLUDED",
    "brand": "DirectLOGIC",
    "category": {"id": "directlogic_accessories", "name": "DirectLogic Accessories"},
    "description": "DirectLOGIC DL205 filler module with cover.",
    "status": "active",
    "pricing": {
        "unit_price": {"amount": 34.00, "currency": "USD", "amount_cents": 3400},
        "price_status": "current",
        "last_updated": "2026-12-23T23:32:55Z",
    },
    "availability": {"stock_status": "in_stock", "shipping_note": "Usually ships same day"},
    "weight": {"value": 0.06, "unit": "lbs"},
}
GONE = {"stock_status": "out_of_stock", "shipping_note": "Backordered"}


@pytest.fixture
def shop(connect: Connect, config: Config) -> AutomationDirect:
    return connect(config, "automationdirect", (Effect.READ,))


def test_part(web: FakeWeb, shop: AutomationDirect) -> None:
    web.on(f"{PRODUCTS}/d2-fill", answer(FILLER))
    matches = shop.part("d2-fill")
    (part,) = matches.parts
    (offer,) = part.offers
    assert (matches.currency, matches.total_matches, matches.notes) == ("USD", 1, [])
    assert (part.manufacturer, part.manufacturer_part_number) == ("DirectLOGIC", "D2-FILL")
    assert part.lifecycle == "active"
    assert part.product_url == "https://www.automationdirect.com/pn/D2-FILL"
    assert (offer.supplier_part_number, offer.price_breaks) == ("D2-FILL", [(1, 34.0)])
    # In stock, but not how many.
    assert (part.stock, offer.stock) == (None, None)
    assert part.notes[0].startswith("In stock")


def test_out_of_stock_is_a_stock_of_0(web: FakeWeb, shop: AutomationDirect) -> None:
    web.on(PRODUCTS + "/D2-FILL", answer(FILLER | {"availability": GONE, "status": "retired"}))
    (part,) = shop.part("D2-FILL").parts
    assert (part.stock, part.offers[0].stock, part.lifecycle) == (0, 0, "retired")
    assert part.notes == ["Shipping: Backordered."]


@pytest.mark.parametrize(
    ("changes", "pack"),
    [
        ({"name": "FTG MALE ELBOW 5/PK ROT-PBT 1/4in TUBE TO 1/4in MNPT"}, True),
        ({"name": "TUBING PUR BLK 100ft PKG 1/4in OD 0.156in ID"}, True),
        ({"description": "NITRA push-to-connect fitting. Package of 5."}, True),
        ({"description": "Packaged controller, 1/4hp"}, False),
    ],
)
def test_packs_are_pointed_out(
    web: FakeWeb, shop: AutomationDirect, changes: dict[str, str], pack: bool
) -> None:
    web.on(PRODUCTS + "/D2-FILL", answer(FILLER | changes))
    (part,) = shop.part("D2-FILL").parts
    assert any("one pack" in note for note in part.notes) is pack


def test_what_is_left_out_is_unknown(web: FakeWeb, shop: AutomationDirect) -> None:
    bare: dict[str, Any] = {"sku": "D2-FILL", "part_number": "D2-FILL", "brand": ""}
    web.on(PRODUCTS + "/D2-FILL", answer(bare))
    matches = shop.part("D2-FILL")
    (part,) = matches.parts
    assert (matches.currency, part.manufacturer, part.description, part.stock) == (None,) * 4
    assert (part.notes, part.offers[0].price_breaks) == ([], [])


def test_no_such_part(web: FakeWeb, shop: AutomationDirect) -> None:
    missing = {"errorCode": 1, "message": "Product not found: NO-SUCH"}
    web.on(PRODUCTS + "/NO-SUCH", answer(missing, 404))
    assert shop.part("NO-SUCH").parts == []


def test_numbers_the_server_refuses_are_not_sent(web: FakeWeb, shop: AutomationDirect) -> None:
    for number in ("A/B", "A\\B", "A;B"):
        matches = shop.part(number)
        assert matches.parts == []
        assert "Not looked up" in matches.notes[0]
    assert web.requests == []


@pytest.mark.parametrize(
    ("reply", "code"),
    [
        # The website's error page, when the API has moved.
        (Response(404, {}, b"<!DOCTYPE html><title>404 Error</title>"), Code.BAD_RESPONSE),
        (answer({}), Code.BAD_RESPONSE),
        (Response(403, {}, b"<html>"), Code.FORBIDDEN),
    ],
)
def test_a_failure_is_not_a_missing_part(
    web: FakeWeb, shop: AutomationDirect, reply: Response, code: Code
) -> None:
    web.on(PRODUCTS + "/D2-FILL", reply)
    with pytest.raises(SupplierError) as failure:
        shop.part("D2-FILL")
    assert failure.value.code is code
