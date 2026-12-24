"""
DigiKey's MyLists and Order Status: lists as carts, orders, a missing subscription, and the
login of a person.
"""

import urllib.parse
from typing import Any

import pytest

from cuttape.config import Config
from cuttape.errors import Code, SupplierError
from cuttape.suppliers import Connect
from cuttape.suppliers.digikey import DigiKey
from cuttape.transport import Effect, Request, Response
from fakes import (
    CLIENT_ID,
    DK_DETAILS_PATH,
    TOKEN_PATH,
    Clock,
    FakeWeb,
    answer,
    body,
    dk_details,
    dk_error,
    query,
)

LISTS = "/mylists/v1/lists"
PARTS = "/L-1/parts"


CALLBACK = "https://localhost/?code=the-code&scope=&state=s"


def user_token(
    access: str = "user-1", refresh: str = "refresh-token-1", lasts: int = 1800
) -> Response:
    return answer({"access_token": access, "refresh_token": refresh, "expires_in": lasts})


@pytest.fixture
def client(connect: Connect, config: Config) -> DigiKey:
    return connect(config, "digikey", (Effect.READ, Effect.ACCOUNT))


@pytest.fixture
def logged_in(web: FakeWeb, client: DigiKey) -> DigiKey:
    web.on(TOKEN_PATH, user_token())
    client.log_in(CALLBACK, "s")
    web.requests.clear()
    return client


def form(request: Request) -> dict[str, str]:
    return dict(urllib.parse.parse_qsl((request.body or b"").decode()))


def test_login(web: FakeWeb, client: DigiKey, config: Config) -> None:
    asked = dict(urllib.parse.parse_qsl(urllib.parse.urlsplit(client.login_url("s")).query))
    assert asked == {
        "response_type": "code",
        "client_id": CLIENT_ID,
        "redirect_uri": "https://localhost",
        "state": "s",
    }
    with pytest.raises(SupplierError, match="cuttape login") as failure:
        client.cart("L-1")
    assert failure.value.code is Code.NOT_CONFIGURED
    web.on(TOKEN_PATH, user_token())
    client.log_in(f"{CALLBACK}\n", "s")
    sent = form(web.requests[-1])
    assert (sent["grant_type"], sent["code"]) == ("authorization_code", "the-code")
    assert sent["redirect_uri"] == "https://localhost"
    web.on(PARTS, answer({"PartsList": []}))
    client.cart("L-1")
    assert web.requests[-1].headers["Authorization"] == "Bearer user-1"
    kept = config.data_dir / "digikey_login.json"
    assert kept.stat().st_mode & 0o077 == 0
    client.log_out()
    assert not kept.exists()
    with pytest.raises(SupplierError, match="cuttape login"):
        client.cart("L-1")


@pytest.mark.parametrize(
    ("address", "said"),
    [
        ("https://localhost/?error=access_denied&state=s", "access_denied"),
        ("https://localhost/", "it has no code"),
        ("", "it has no code"),
        ("https://localhost/?code=x&state=other", "another login"),
    ],
)
def test_what_is_no_login_is_not_sent(
    web: FakeWeb, client: DigiKey, address: str, said: str
) -> None:
    with pytest.raises(SupplierError, match=said):
        client.log_in(address, "s")
    assert web.requests == []


# DigiKey can give a new refresh token or the same one again.
@pytest.mark.parametrize("second", ["refresh-token-2", "refresh-token-1"])
def test_a_login_is_renewed_with_the_last_token(
    web: FakeWeb, clock: Clock, logged_in: DigiKey, second: str
) -> None:
    web.on(PARTS, answer({"PartsList": []}))
    web.on(TOKEN_PATH, user_token("user-2", second), user_token("user-3"))
    for refresh in ("refresh-token-1", second):
        clock.time += 1800
        logged_in.cart("L-1")
        sent = form(web.sent_to(TOKEN_PATH)[-1])
        assert (sent["grant_type"], sent["refresh_token"]) == ("refresh_token", refresh)
    assert web.requests[-1].headers["Authorization"] == "Bearer user-3"


def test_an_expired_login_is_explained(web: FakeWeb, logged_in: DigiKey, clock: Clock) -> None:
    clock.time += 1800
    web.on(TOKEN_PATH, dk_error(400, "refresh-token-1 is not valid"))
    with pytest.raises(SupplierError, match="Run `cuttape login`") as failure:
        logged_in.cart("L-1")
    assert failure.value.code is Code.AUTH
    assert "refresh-token-1" not in failure.value.message


def list_part(asked: int, quantity: int, stock: int = 100, **changes: Any) -> dict[str, Any]:
    pack = {
        "DigiKeyPartNumber": "497-1-1-ND",
        "QuantityAvailable": stock,
        "CalculatedUnitPrice": 0.5,
        "ExtendedPrice": 0.5 * quantity,
    }
    return {
        "RequestedPartNumber": "REG1117-33",
        "Description": "IC REG",
        "SelectedQuantityIndex": 0,
        "Quantities": [
            {
                "QuantityRequested": asked,
                "CalculatedQuantity": quantity,
                "SelectedPackOptionIndex": 1,
                "PackOptions": [{"DigiKeyPartNumber": "REEL-ND"}, pack],
            }
        ],
        "Flags": {"IsMatched": True, "IsMarketPlace": False},
        **changes,
    }


def test_a_list_is_made_filled_and_shown(web: FakeWeb, logged_in: DigiKey) -> None:
    unknown = {"RequestedPartNumber": "NOPE", "Quantities": [], "Flags": {"IsMatched": False}}
    web.on(LISTS, answer("L-1"))
    shown = answer({"PartsList": [list_part(10, 10), unknown], "TotalParts": 2})
    web.on(PARTS, answer(["u-1", "u-2"]), shown)
    cart = logged_in.create_cart([("REG1117-33", 10), ("NOPE", 1)])
    made, filled, read = web.requests
    assert body(made)["ListSettings"] == {"Visibility": "Private"}
    assert body(filled) == [
        {"RequestedPartNumber": "REG1117-33", "Quantities": [{"Quantity": 10}]},
        {"RequestedPartNumber": "NOPE", "Quantities": [{"Quantity": 1}]},
    ]
    assert query(read)["currencyIso"] == "USD"
    known, missing = cart.lines
    assert (known.supplier_part_number, known.unit_price, known.total) == ("497-1-1-ND", 0.5, 5.0)
    assert (known.problem, known.notes) == (None, [])
    assert (missing.supplier_part_number, missing.problem) == ("NOPE", "DigiKey found no such part")
    # The price of one line is not known.
    assert (cart.cart_id, cart.total) == ("L-1", None)
    assert cart.url == "https://www.digikey.com/en/mylists/list/L-1"


def test_a_line_says_what_differs_from_the_wish(web: FakeWeb, logged_in: DigiKey) -> None:
    changed = list_part(90, 100, stock=40, Flags={"IsMarketPlace": True})
    web.on(PARTS, answer({"PartsList": [changed], "TotalParts": 3}))
    cart = logged_in.cart("L-1")
    assert cart.lines[0].notes == [
        "DigiKey changed the quantity from 90.",
        "DigiKey has only 40 to ship now.",
        "Sold and shipped by a third party.",
    ]
    assert cart.total == 50.0
    assert "Only 1 of its 3 lines are shown." in cart.notes


def test_a_list_that_cannot_be_filled_is_named(web: FakeWeb, logged_in: DigiKey) -> None:
    web.on(LISTS, answer("L-1"))
    web.on(PARTS, dk_error(400, "Too many parts"))
    with pytest.raises(SupplierError, match="the list L-1 was made, but not filled") as failure:
        logged_in.create_cart([("A", 1)])
    assert failure.value.code is Code.REJECTED
    web.on(LISTS, answer({}))
    with pytest.raises(SupplierError, match="Look for the list") as failure:
        logged_in.create_cart([("A", 1)])
    assert failure.value.code is Code.UNCERTAIN


def test_a_client_for_lookups_makes_no_list(
    web: FakeWeb, connect: Connect, config: Config, logged_in: DigiKey
) -> None:
    with pytest.raises(SupplierError) as failure:
        connect(config, "digikey", (Effect.READ,)).create_cart([("A", 1)])
    assert failure.value.code is Code.NOT_ALLOWED
    assert web.sent_to(LISTS) == []


@pytest.mark.parametrize(
    "said",
    [
        {"ErrorMessage": "Invalid Client-Id: You are not subscribed to this API."},
        {"title": "Unauthorized", "detail": "Invalid clientId. X-DIGIKEY-Client-Id invalid"},
    ],
)
def test_a_missing_subscription_is_explained(
    web: FakeWeb, client: DigiKey, said: dict[str, str]
) -> None:
    web.on("/salesorder/12", answer(said, 401))
    with pytest.raises(SupplierError, match="not subscribed to the Order Status API") as failure:
        client.order("12")
    assert failure.value.code is Code.FORBIDDEN
    # Another token would not help.
    assert len(web.sent_to(TOKEN_PATH)) == 1


LABEL = {
    "DigiKeyPartNumber": "497-1-1-ND",
    "ManufacturerName": "Example Semi",
    "ManufacturerPartNumber": "REG1117-33",
    "ProductDescription": "IC REG",
    "Quantity": 10,
}


def test_barcodes(web: FakeWeb, logged_in: DigiKey) -> None:
    web.on("/ProductBarcodes/0012345", answer(LABEL))
    label = logged_in.scan("0012345\n")
    assert (label.supplier_part_number, label.quantity, label.order_id) == ("497-1-1-ND", 10, None)
    code = "[)>\x1e06\x1dP497-1-1-ND\x1dQ10/A"
    sent = urllib.parse.quote(code.replace("\x1e", "\u241e").replace("\x1d", "\u241d"), safe="")
    web.on(f"/Product2DBarcodes/{sent}", answer({**LABEL, "SalesorderId": 12, "LotCode": "L"}))
    label = logged_in.scan(code)
    assert (label.order_id, label.lot_code, label.date_code) == ("12", "L", None)
    assert web.requests[-1].headers["Authorization"] == "Bearer user-1"


def sales_order(number: int, day: str) -> dict[str, Any]:
    return {
        "SalesOrderId": number,
        "Status": {"SalesOrderStatus": "Shipped", "ShortDescription": "Order shipped"},
        "TotalPrice": 12.5,
        "Currency": "USD",
        "DateEntered": f"{day}T10:00:00",
        "ShippingAddress": {"AddressLine1": "1 Main St"},
        "LineItems": [
            {
                "DigiKeyProductNumber": "497-1-1-ND",
                "Description": "IC REG",
                "QuantityOrdered": 10,
                "QuantityShipped": 8,
                "QuantityBackOrder": 2,
                "UnitPrice": 0.5,
                "TotalPrice": 5.0,
                "ItemShipments": [
                    {"TrackingNumber": "T1", "ExpectedDeliveryDate": "2027-01-20T00:00:00"}
                ],
            }
        ],
    }


def test_order_status(web: FakeWeb, client: DigiKey) -> None:
    web.on("/salesorder/12", answer(sales_order(12, "2027-01-15")))
    order = client.order("12")
    assert (order.order_id, order.status, order.total) == ("12", "Order shipped", 12.5)
    assert order.placed_on == "2027-01-15"
    assert order.lines[0].notes == [
        "8 shipped.",
        "2 on backorder.",
        "Tracking number T1, expected 2027-01-20.",
    ]
    with pytest.raises(SupplierError) as failure:
        client.order("12/../x")
    assert failure.value.code is Code.INVALID_QUERY


def test_order_list(web: FakeWeb, client: DigiKey) -> None:
    split = {"SalesOrders": [sales_order(1, "2027-01-01"), sales_order(2, "2027-01-03")]}
    web.on("/orderstatus/v4/orders", answer({"TotalOrders": 4, "Orders": [split]}))
    found = client.orders(30)
    assert [o.order_id for o in found.orders] == ["2", "1"]
    assert found.notes == ["Only 1 of 4 orders are shown. Ask for fewer days."]
    asked = query(web.requests[-1])
    assert (asked["StartDate"], asked["EndDate"]) == ("2026-12-16", "2027-01-16")


def test_digikey_apis_have_separate_quotas(web: FakeWeb, logged_in: DigiKey) -> None:
    low = {"x-ratelimit-limit": "1000", "x-ratelimit-remaining": "5"}
    # Uncounted token responses and Order Status headers must not affect Product Information.
    web.on(TOKEN_PATH, answer({"access_token": "t1", "expires_in": 600}, headers=low))
    web.on("/salesorder/12", answer(sales_order(12, "2027-01-15"), headers=low))
    logged_in.order("12")
    assert logged_in.quota_notes() == []
    daily = dk_error(429, "Daily Ratelimit exceeded", {"retry-after": "3600"})
    web.on(DK_DETAILS_PATH, daily)
    with pytest.raises(SupplierError) as failure:
        logged_in.part("REG1117-33")
    assert failure.value.code is Code.DAILY_QUOTA
    # Other DigiKey APIs remain usable when Product Information is exhausted.
    web.on(PARTS, answer({"PartsList": []}))
    assert logged_in.cart("L-1").cart_id == "L-1"
    assert logged_in.order("12").order_id == "12"
    # And exhausting Order Status does not block MyLists.
    web.on("/salesorder/12", daily)
    with pytest.raises(SupplierError) as order_failure:
        logged_in.order("12")
    assert order_failure.value.code is Code.DAILY_QUOTA
    assert logged_in.cart("L-1").cart_id == "L-1"
    # Exhausting Product Information still shows its own warning and blocks Product Information.
    assert logged_in.quota_notes() == [
        "0 of DigiKey's 1000 calls a day are left. Keep them for the parts you have chosen."
    ]
    web.on(DK_DETAILS_PATH, dk_details())
    with pytest.raises(SupplierError) as still_blocked:
        logged_in.part("REG1117-33")
    assert still_blocked.value.code is Code.DAILY_QUOTA
