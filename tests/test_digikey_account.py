"""
DigiKey's Order Status: orders, and a missing subscription.
"""

from typing import Any

import pytest

from cuttape.config import Config
from cuttape.errors import Code, SupplierError
from cuttape.suppliers import Connect
from cuttape.suppliers.digikey import DigiKey
from cuttape.transport import Effect
from fakes import TOKEN_PATH, FakeWeb, answer, query


@pytest.fixture
def client(connect: Connect, config: Config) -> DigiKey:
    return connect(config, "digikey", (Effect.READ,))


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
