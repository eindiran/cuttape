"""
The MCP tools that fill carts, order and read an account.
"""

import asyncio
import dataclasses
from typing import Any

import pytest
from mcp import Client
from mcp.types import TextContent

from cuttape.config import Config, OrderSettings, load_config
from cuttape.mcp_server import build
from cuttape.suppliers import Connect
from cuttape.transport import Effect
from fakes import TOKEN_PATH, FakeWeb, answer
from test_digikey_account import LABEL, sales_order, user_token
from test_mcp_server import _call, _tools
from test_orders import CART, ORDER, order, submitted

CHOICE = {"supplier": "mouser", "cart_id": "key-1", "shipping": "3", "payment": "5:1111"}


@pytest.fixture
def allowed(config: Config) -> Config:
    return dataclasses.replace(config, orders=OrderSettings(allow=True, max_total=100))


def test_an_agent_can_order_what_was_approved(
    web: FakeWeb, allowed: Config, connect: Connect
) -> None:
    line = {"MouserPartNumber": "511-A", "Quantity": 10, "UnitPrice": 0.5, "ExtendedPrice": 5.0}
    web.on("/cart/items/insert", answer({**CART, "CartItems": [line]}))
    items = [{"part_number": "511-A", "quantity": 10}]
    made = _call(allowed, connect, "create_cart", {"supplier": "mouser", "items": items})
    assert made.structured_content["cart"]["cart_id"] == "key-1"
    options = {"Shipping": {"Methods": [{"Method": "Ground", "Rate": 7.99, "Code": 3}]}}
    web.on("/order/options/query", answer({"OrderInitialize": options}))
    cart = {"supplier": "mouser", "cart_id": "key-1"}
    choices = _call(allowed, connect, "order_choices", cart).structured_content
    assert choices["shipping"] == [{"code": "3", "name": "Ground", "cost": 7.99}]
    web.on("/api/v1/cart", answer(CART))
    web.on(ORDER, order())
    shown = _call(allowed, connect, "preview_order", CHOICE).structured_content
    assert (shown["order"]["total"], submitted(web)) == (13.39, 0)
    web.on(ORDER, order(), order(OrderID="777"))
    approved = {**CHOICE, "confirm": shown["confirm"]}
    placed = _call(allowed, connect, "place_order", approved).structured_content
    assert (placed["status"], placed["order"]["order_id"], submitted(web)) == ("ok", "777", 1)
    again = _call(allowed, connect, "place_order", approved).structured_content
    assert "ordered already" in again["error"]["message"]
    assert submitted(web) == 1


def test_an_order_without_approval_is_refused(
    web: FakeWeb, config: Config, allowed: Config, connect: Connect
) -> None:
    web.on("/api/v1/cart", answer(CART))
    web.on(ORDER, order())
    code = _call(allowed, connect, "preview_order", CHOICE).structured_content["confirm"]
    for using, confirm, reason in (
        (config, code, "orders are off"),
        (allowed, "00000000", "have the user approve"),
        (dataclasses.replace(allowed, orders=OrderSettings(True, 5.0)), code, "above max_total"),
    ):
        asked = {**CHOICE, "confirm": confirm}
        document = _call(using, connect, "place_order", asked).structured_content
        assert document["error"]["code"] == "not_allowed"
        assert reason in document["error"]["message"]
    assert submitted(web) == 0


def test_each_tool_gets_only_what_it_needs(web: FakeWeb, allowed: Config, connect: Connect) -> None:
    asked: list[Any] = []

    def spy(config: Config, name: str, allow: Any = ()) -> Any:
        asked.append(set(allow))
        return connect(config, name, allow)

    def last(tool: str, arguments: dict[str, Any]) -> Any:
        _call(allowed, spy, tool, arguments)
        return asked[-1]

    web.on("/api/v1/cart", answer(CART))
    web.on("/cart/items/insert", answer(CART))
    web.on(ORDER, order())
    assert last("show_cart", {"supplier": "mouser", "cart_id": "key-1"}) == {Effect.READ}
    assert last("preview_order", CHOICE) == {Effect.READ}
    items = [{"part_number": "511-A", "quantity": 1}]
    cart = {"supplier": "mouser", "items": items}
    assert last("create_cart", cart) == {Effect.READ, Effect.ACCOUNT}
    assert last("place_order", {**CHOICE, "confirm": "x"}) == {Effect.READ, Effect.ORDER}


def test_problems_of_a_cart_show(web: FakeWeb, config: Config, connect: Connect) -> None:
    refused = {"MouserPartNumber": "511-B", "Errors": [{"Message": "Not available"}]}
    web.on("/cart/items/insert", answer({**CART, "CartItems": [refused]}))
    item = {"part_number": "511-B", "quantity": 1}
    cart = {"supplier": "mouser", "items": [item]}
    document = _call(config, connect, "create_cart", cart).structured_content
    assert (document["status"], document["cart"]["lines"][0]["problem"]) == (
        "partial",
        "Not available",
    )
    twice = {"supplier": "mouser", "items": [item, item]}
    document = _call(config, connect, "create_cart", twice).structured_content
    assert "there twice" in document["error"]["message"]
    for bad in ({**cart, "items": []}, {**cart, "items": [{**item, "quantity": 0}]}):
        assert _call(config, connect, "create_cart", bad).is_error


def test_orders_and_barcodes(web: FakeWeb, config: Config, connect: Connect) -> None:
    web.on("/orderstatus/v4/orders", answer({"Orders": [{"SalesOrders": [sales_order(7, "")]}]}))
    web.on("/salesorder/7", answer(sales_order(7, "2027-01-02")))
    listed = _call(config, connect, "list_orders", {"supplier": "digikey"}).structured_content
    assert [o["order_id"] for o in listed["orders"]] == ["7"]
    asked = {"supplier": "digikey", "order_id": "7"}
    shown = _call(config, connect, "order_status", asked).structured_content
    assert shown["order"]["placed_on"] == "2027-01-02"
    scanned = {"supplier": "digikey", "barcode": "0012"}
    document = _call(config, connect, "read_barcode", scanned).structured_content
    assert "cuttape login" in document["error"]["message"]
    web.on(TOKEN_PATH, user_token())
    connect(config, "digikey", (Effect.READ,)).log_in("https://localhost/?code=c&state=s", "s")
    web.on("/ProductBarcodes/0012", answer(LABEL))
    document = _call(config, connect, "read_barcode", scanned).structured_content
    assert document["label"]["quantity"] == 10


def test_subscriptions_come_with_mcmaster(config: Config, connect: Connect) -> None:
    assert "change_subscription" not in _tools(config, connect)
    for name in ("mcmaster_certificate.pem", "mcmaster_certificate_password"):
        path = config.config_dir / name
        path.write_text("x", encoding="utf-8")
        path.chmod(0o600)
    assert "change_subscription" in _tools(config, connect)


def test_order_settings_reload_while_the_server_runs(
    web: FakeWeb, config: Config, connect: Connect
) -> None:
    config_file = config.config_dir / "config.toml"
    config_file.write_text("[orders]\nallow = true\nmax_total = 100\n", encoding="utf-8")
    loaded = load_config(
        config.config_dir, config.state_dir, environ=config.environ, data_dir=config.data_dir
    )
    web.on("/api/v1/cart", answer(CART))
    web.on(ORDER, order())

    async def main() -> None:
        async with Client(build(loaded, connect)) as client:
            code = (await client.call_tool("preview_order", CHOICE)).structured_content["confirm"]
            approved = {**CHOICE, "confirm": code}
            config_file.write_text("[orders]\nallow = true\nmax_total = 5\n", encoding="utf-8")
            capped = (await client.call_tool("place_order", approved)).structured_content
            assert capped["error"]["code"] == "not_allowed"
            assert "above max_total" in capped["error"]["message"]
            config_file.write_text("[orders]\nallow = false\n", encoding="utf-8")
            off = (await client.call_tool("place_order", approved)).structured_content
            assert off["error"]["code"] == "not_allowed"
            assert "orders are off" in off["error"]["message"]
            config_file.write_text("[orders\n", encoding="utf-8")
            broken = await client.call_tool("place_order", approved)
            assert broken.is_error
            assert isinstance(broken.content[0], TextContent)
            assert "cannot read" in broken.content[0].text
            config_file.unlink()
            removed = (await client.call_tool("place_order", approved)).structured_content
            assert removed["error"]["code"] == "not_allowed"
            assert "orders are off" in removed["error"]["message"]
            assert submitted(web) == 0
            config_file.write_text("[orders]\nallow = true\nmax_total = 100\n", encoding="utf-8")
            web.on(ORDER, order(), order(OrderID="888"))
            placed = (await client.call_tool("place_order", approved)).structured_content
            assert (placed["status"], placed["order"]["order_id"], submitted(web)) == (
                "ok",
                "888",
                1,
            )

    asyncio.run(main())
