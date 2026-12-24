"""
Orders: every rule that keeps money from being spent by accident.
"""

import dataclasses
import shutil
from typing import Any

import pytest

from cuttape import orders
from cuttape.config import Config, OrderSettings
from cuttape.errors import Code, SupplierError
from cuttape.model import Choice
from cuttape.suppliers import Connect
from cuttape.transport import Effect, UnreachableError
from fakes import FakeWeb, answer, body

ORDER = "/api/v1/order"
CART = {"CartKey": "key-1", "CurrencyCode": "USD", "MerchandiseTotal": 5.0, "CartItems": []}


def summary(**changes: Any) -> dict[str, Any]:
    line = {
        "MouserPartNumber": "511-A",
        "Quantity": 10,
        "UnitPrice": 0.5,
        "ExtendedPrice": 5.0,
        "Errors": [],
    }
    return {
        "OrderLines": [line],
        "CurrencyCode": "USD",
        "MerchandiseTotal": 5.0,
        "TaxAmount": 0.4,
        "additionalFeesTotal": 0.0,
        "OrderTotal": 13.39,
        "ShippingAddress": {"FirstName": "Jo", "City": "Springfield", "CountryCode": "US"},
        "ShippingMethod": {"PrimaryMethod": "Ground", "PrimaryShippingRate": 7.99},
        "PaymentMethod": {"Name": "Credit Card"},
        "OrderID": None,
        "Errors": [],
        **changes,
    }


def order(**changes: Any) -> Any:
    return answer({"Order": summary(**changes)})


@pytest.fixture
def allowed(config: Config) -> Config:
    return dataclasses.replace(config, orders=OrderSettings(allow=True, max_total=100))


@pytest.fixture
def client(web: FakeWeb, connect: Connect, config: Config) -> Any:
    web.on("/api/v1/cart", answer(CART))
    return connect(config, "mouser", (Effect.READ, Effect.ORDER))


def submitted(web: FakeWeb) -> int:
    return sum(body(r)["Order"]["SubmitOrder"] for r in web.sent_to(ORDER))


def place(config: Config, client: Any, confirm: str) -> Any:
    return orders.place(config, client, "key-1", shipping="3", payment="5:1111", confirm=confirm)


def refused(config: Config, client: Any, confirm: str, code: Code = Code.NOT_ALLOWED) -> str:
    with pytest.raises(SupplierError) as failure:
        place(config, client, confirm)
    assert failure.value.code is code
    return failure.value.message


def test_preview_shows_the_order_and_never_submits(web: FakeWeb, client: Any) -> None:
    web.on(ORDER, order())
    shown, code = orders.preview(client, "key-1", "3", "5:1111")
    assert (shown.total, shown.shipping_cost, shown.tax) == (13.39, 7.99, 0.4)
    assert (shown.ship_to, shown.shipping) == ("Jo, Springfield, US", "Ground")
    assert len(code) == 8
    assert body(web.sent_to(ORDER)[0]) == {
        "Order": {
            "CartKey": "key-1",
            "PrimaryShipping": {"Code": 3},
            "Payment": {"Method": 5, "CreditCardLastFourDigits": "1111"},
            "CurrencyCode": "USD",
            "SubmitOrder": False,
        }
    }
    assert submitted(web) == 0


def test_place_with_the_code_orders_once(web: FakeWeb, client: Any, allowed: Config) -> None:
    web.on(ORDER, order(), order(), order(OrderID="777"))
    _, code = orders.preview(client, "key-1", "3", "5:1111")
    placed = place(allowed, client, code)
    assert (placed.order_id, placed.total) == ("777", 13.39)
    assert submitted(web) == 1
    web.on(ORDER, order())
    assert "ordered already" in refused(allowed, client, code)
    assert submitted(web) == 1


def test_a_zero_total_order_is_allowed(web: FakeWeb, client: Any, allowed: Config) -> None:
    free = order(OrderTotal=0.0)
    web.on(ORDER, free, free, order(OrderID="781", OrderTotal=0.0))
    _, code = orders.preview(client, "key-1", "3", "5:1111")
    placed = place(allowed, client, code)
    assert (placed.order_id, placed.total, submitted(web)) == ("781", 0.0, 1)


def test_order_currency_guard(web: FakeWeb, client: Any, allowed: Config) -> None:
    euro_only = dataclasses.replace(allowed, orders=OrderSettings(True, 100, "eur"))
    web.on(ORDER, order())
    _, code = orders.preview(client, "key-1", "3", "5:1111")
    assert "in USD, not EUR" in refused(euro_only, client, code)
    assert submitted(web) == 0
    usd_only = dataclasses.replace(allowed, orders=OrderSettings(True, 100, "usd"))
    web.on(ORDER, order(), order(OrderID="782"))
    placed = place(usd_only, client, code)
    assert (placed.order_id, submitted(web)) == ("782", 1)


def test_orders_are_off_by_default(web: FakeWeb, client: Any, config: Config) -> None:
    web.on(ORDER, order())
    _, code = orders.preview(client, "key-1", "3", "5:1111")
    assert "allow = true" in refused(config, client, code)
    assert submitted(web) == 0


def test_a_changed_price_needs_a_new_approval(web: FakeWeb, client: Any, allowed: Config) -> None:
    web.on(ORDER, order(), order(OrderTotal=14.0))
    _, code = orders.preview(client, "key-1", "3", "5:1111")
    assert "may have changed" in refused(allowed, client, code)
    assert submitted(web) == 0


def test_a_wrong_code_is_refused(web: FakeWeb, client: Any, allowed: Config) -> None:
    web.on(ORDER, order())
    for code in ("", "00000000"):
        refused(allowed, client, code)
    assert submitted(web) == 0


@pytest.mark.parametrize(
    "changes",
    [
        {"OrderTotal": 100.01},
        {"OrderTotal": None},
        {"OrderLines": []},
        {"OrderLines": [{"MouserPartNumber": "511-A", "Quantity": None}]},
        {"OrderLines": [{"Quantity": 1}]},
        {"OrderLines": [{"MouserPartNumber": "511-A", "Quantity": 1, "Errors": [{"Id": 7}]}]},
        {"CurrencyCode": None},
        {"ShippingAddress": None},
        {"OrderLines": [{"MouserPartNumber": "511-A", "Errors": [{"Message": "gone"}]}]},
    ],
)
def test_unsafe_orders_are_refused(
    web: FakeWeb, client: Any, allowed: Config, changes: dict[str, Any]
) -> None:
    web.on(ORDER, order(**changes))
    _, code = orders.preview(client, "key-1", "3", "5:1111")
    refused(allowed, client, code)
    assert submitted(web) == 0


@pytest.mark.parametrize(
    "lost",
    [
        UnreachableError("TimeoutError"),
        answer({}, 502),
        answer("not an object"),
        answer({}, 302),
        order(OrderID=None),
        order(OrderID="0"),
        answer({"Order": None}),
        answer({}, 408),
        answer({}, 409),
        answer({"Errors": [{"Message": "Moved"}]}, 302),
        answer({"Errors": [{"Message": "Something"}]}),
        order(Errors=[{"Message": "Card declined"}]),
        order(Errors="The request timed out while processing"),
        order(Errors=[{"Id": 7, "Message": None}]),
        answer({"Order": {"Errors": []}, "Errors": [{"Message": "Invalid API key"}]}),
    ],
)
def test_an_unclear_answer_blocks_a_second_order(
    web: FakeWeb, client: Any, allowed: Config, lost: Any
) -> None:
    web.on(ORDER, order(), order(), lost)
    _, code = orders.preview(client, "key-1", "3", "5:1111")
    refused(allowed, client, code, Code.UNCERTAIN)
    assert submitted(web) == 1
    web.on(ORDER, order())
    assert "Check the order history" in refused(allowed, client, code)
    assert submitted(web) == 1


def test_a_refused_key_allows_another_try(web: FakeWeb, client: Any, allowed: Config) -> None:
    no_key = answer({"Errors": [{"Message": "Invalid API key"}]})
    web.on(ORDER, order(), order(), no_key, order(), order(OrderID="778"))
    _, code = orders.preview(client, "key-1", "3", "5:1111")
    refused(allowed, client, code, Code.AUTH)
    assert place(allowed, client, code).order_id == "778"


def test_a_number_means_it_was_placed_whatever_else_is_said(
    web: FakeWeb, client: Any, allowed: Config
) -> None:
    warned = answer(
        {
            "Order": summary(OrderID="779", Errors=[{"Message": "a warning"}]),
            "Errors": [{"Message": "Confirmation email could not be sent"}],
        }
    )
    web.on(ORDER, order(), order(), warned)
    _, code = orders.preview(client, "key-1", "3", "5:1111")
    placed = place(allowed, client, code)
    assert (placed.order_id, placed.notes[0]) == ("779", "Mouser says: a warning")
    assert "was paid" in placed.notes[-1]


def test_another_total_than_the_approved_one_is_pointed_out(
    web: FakeWeb, client: Any, allowed: Config
) -> None:
    web.on(ORDER, order(), order(), order(OrderID="780", OrderTotal=950.0))
    _, code = orders.preview(client, "key-1", "3", "5:1111")
    assert "950.00, and 13.39 was approved" in place(allowed, client, code).notes[-1]


def test_the_mark_survives_a_cleared_cache_and_another_spelling(
    web: FakeWeb, client: Any, allowed: Config
) -> None:
    web.on(ORDER, order(), order(), answer({}, 502), order())
    _, code = orders.preview(client, "key-1", "3", "5:1111")
    refused(allowed, client, code, Code.UNCERTAIN)
    shutil.rmtree(allowed.state_dir)
    _, code = orders.preview(client, "KEY1", "3", "5:1111")
    with pytest.raises(SupplierError, match="ordered already"):
        orders.place(allowed, client, "KEY1", shipping="3", payment="5:1111", confirm=code)
    assert submitted(web) == 1


def test_a_client_for_reading_cannot_order(
    web: FakeWeb, connect: Connect, config: Config, allowed: Config
) -> None:
    web.on("/api/v1/cart", answer(CART))
    web.on(ORDER, order())
    for allow in ((Effect.READ,), (Effect.READ, Effect.ACCOUNT)):
        reader = connect(config, "mouser", allow)
        _, code = orders.preview(reader, "key-1", "3", "5:1111")
        assert "may not make order calls" in refused(allowed, reader, code)
    assert submitted(web) == 0


@pytest.mark.parametrize("where", ["ShippingAddress", "ShippingMethod", "PaymentMethod"])
def test_errors_inside_the_order_stop_the_preview(web: FakeWeb, client: Any, where: str) -> None:
    broken = summary()[where] | {"Error": {"Errors": [{"Message": "Card expired"}]}}
    web.on(ORDER, order(**{where: broken}))
    with pytest.raises(SupplierError, match=f"{where}: Card expired"):
        orders.preview(client, "key-1", "3", "5:1111")


@pytest.mark.parametrize(("shipping", "payment"), [("4", "5:1111"), ("3", "5:2222")])
def test_the_code_is_for_these_methods_only(
    web: FakeWeb, client: Any, allowed: Config, shipping: str, payment: str
) -> None:
    web.on(ORDER, order())
    _, code = orders.preview(client, "key-1", "3", "5:1111")
    with pytest.raises(SupplierError, match="not the one of this order"):
        orders.place(allowed, client, "key-1", shipping=shipping, payment=payment, confirm=code)
    assert submitted(web) == 0


def test_methods_have_to_be_codes(web: FakeWeb, client: Any) -> None:
    for shipping, payment in (("Ground", "5"), ("3", "Visa")):
        with pytest.raises(SupplierError, match="codes from the list"):
            orders.preview(client, "key-1", shipping, payment)
    assert not web.sent_to(ORDER)


def test_line_messages_are_shown_before_approval(web: FakeWeb, client: Any) -> None:
    line = summary()["OrderLines"][0] | {"InfoMessages": ["Ships in May"], "MouserATS": 4}
    web.on(ORDER, order(OrderLines=[line]))
    shown, _ = orders.preview(client, "key-1", "3", "5:1111")
    assert shown.lines[0].notes == ["Ships in May", "Mouser has only 4 to ship now"]


def test_choices_with_an_error_are_not_an_empty_list(web: FakeWeb, client: Any) -> None:
    options = {"Shipping": {"Error": {"Errors": [{"Message": "No address"}]}}}
    web.on("/order/options/query", answer({"OrderInitialize": options}))
    with pytest.raises(SupplierError, match="Shipping: No address"):
        client.order_choices("key-1")


def test_choices(web: FakeWeb, client: Any) -> None:
    options = {
        "Shipping": {
            "Methods": [
                {"Method": "Ground", "Rate": 7.99, "Code": 3},
                {"Method": None, "Rate": 1.0, "Code": 4},
                {"Method": "Express", "Rate": 12.0, "Code": None},
                {"Method": "Bad", "Rate": 1.0, "Code": "abc"},
            ]
        },
        "Payment": {
            "PaymentTypes": [
                {"Method": 5, "Name": "Visa", "CreditCardLastFourDigits": "1111"},
                {"Method": 1, "Name": "Invoice"},
                {"Method": None, "Name": "Card", "CreditCardLastFourDigits": "2222"},
                {"Method": 2, "Name": None, "CreditCardLastFourDigits": "3333"},
            ]
        },
    }
    web.on("/order/options/query", answer({"OrderInitialize": options}))
    shipping, payment = client.order_choices("key-1")
    assert shipping == [Choice("3", "Ground", 7.99)]
    assert payment == [Choice("5:1111", "Visa ending 1111", None), Choice("1", "Invoice", None)]


@pytest.mark.parametrize(
    "lines", [[], ["511-A"], ["511-A=0"], ["511-A=-1"], ["511-A=1.5"], ["=3"], ["A=1", "A=2"]]
)
def test_bad_cart_lines(lines: list[str]) -> None:
    with pytest.raises(SupplierError) as failure:
        orders.parse_lines(lines)
    assert failure.value.code is Code.INVALID_QUERY


def test_cart_lines() -> None:
    lines = ["511-REG1117-33=10", " A = B = 2 "]
    assert orders.parse_lines(lines) == [("511-REG1117-33", 10), ("A = B", 2)]
