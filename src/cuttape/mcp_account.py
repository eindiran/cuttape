"""
The MCP tools for carts, orders, barcodes and subscriptions.

They follow the rules of `orders`, as the commands do. Each call gets a client that may only do
what its tool is for. The annotations are evaluated when `add_tools` runs, since the suppliers
on offer depend on the config, so this module does without `from __future__ import annotations`.
"""

import dataclasses
from collections.abc import Callable, Sequence
from typing import Annotated, Any, Literal

from mcp.server.mcpserver import MCPServer
from mcp.server.mcpserver.exceptions import ToolError
from mcp.types import ToolAnnotations
from pydantic import BaseModel, ConfigDict, Field

from cuttape import lookup, orders, suppliers
from cuttape.config import Config
from cuttape.errors import ConfigError, SupplierError
from cuttape.model import Cart
from cuttape.suppliers import Connect
from cuttape.transport import Effect

_READ = ToolAnnotations(read_only_hint=True, open_world_hint=True)
_CHANGE = ToolAnnotations(read_only_hint=False, destructive_hint=False, open_world_hint=True)
_SPEND = ToolAnnotations(
    read_only_hint=False, destructive_hint=True, idempotent_hint=False, open_world_hint=True
)


class CartItem(BaseModel):
    """
    One line of a new cart.
    """

    model_config = ConfigDict(extra="forbid")

    part_number: str = Field(description="The supplier's own number of the part.", pattern=r"\S")
    quantity: int = Field(ge=1, le=orders.MAX_QUANTITY)


CartId = Annotated[str, Field(description="The cart_id that create_cart returned.", pattern=r"\S")]
Shipping = Annotated[str, Field(description="A shipping code from order_choices.", pattern=r"\S")]
Payment = Annotated[str, Field(description="A payment code from order_choices.", pattern=r"\S")]


def add_tools(
    server: MCPServer, current_config: Callable[[], Config], connect: Connect, names: Sequence[str]
) -> None:
    """
    Add each tool that one of the suppliers `names` has the feature for.
    """

    def able(feature: str) -> list[str]:
        return [name for name in names if name in suppliers.having(feature)]

    def attempt(
        supplier: str,
        feature: str,
        act: Callable[[Config, Any], dict[str, Any]],
        effect: Effect = Effect.READ,
    ) -> dict[str, Any]:
        try:
            config = current_config()
            suppliers.allowed(config, [supplier])
        except ConfigError as e:
            raise ToolError(str(e)) from None
        try:
            client = suppliers.need(connect(config, supplier, {Effect.READ, effect}), feature)
            done = act(config, client)
        except (SupplierError, OSError) as e:
            return {"status": "failed", "supplier": supplier, "error": lookup.failure(e)}
        return {"status": "ok", "supplier": supplier, "error": None, **done}

    With_cart = Annotated[  # noqa: N806 - a type
        Literal[*able("cart") or names],  # ty: ignore[invalid-type-form]
        Field(description="Whose cart."),
    ]
    With_orders = Annotated[  # noqa: N806 - a type
        Literal[*able("orders") or names],  # ty: ignore[invalid-type-form]
        Field(description="The supplier that has the cart."),
    ]
    With_status = Annotated[  # noqa: N806 - a type
        Literal[*able("order status") or names],  # ty: ignore[invalid-type-form]
        Field(description="The supplier the order was placed at."),
    ]
    With_list = Annotated[  # noqa: N806 - a type
        Literal[*able("order list") or names],  # ty: ignore[invalid-type-form]
        Field(description="Whose orders."),
    ]
    With_barcodes = Annotated[  # noqa: N806 - a type
        Literal[*able("barcodes") or names],  # ty: ignore[invalid-type-form]
        Field(description="The supplier the bag is from."),
    ]
    With_subscriptions = Annotated[  # noqa: N806 - a type
        Literal[*able("subscriptions") or names],  # ty: ignore[invalid-type-form]
        Field(description="Whose list of parts."),
    ]

    def create_cart(
        supplier: With_cart, items: Annotated[list[CartItem], Field(min_length=1)]
    ) -> dict[str, Any]:
        """
        Make a new cart. Nothing is ordered. The user can check it out at url, or where the
        supplier takes orders here, order_choices is next. At DigiKey it is a list in MyLists.
        Tell the user about every line with a problem.
        """
        lines = [(item.part_number.strip(), item.quantity) for item in items]
        return attempt(
            supplier, "cart", lambda _, c: _cart(orders.create_cart(c, lines)), Effect.ACCOUNT
        )

    def show_cart(supplier: With_cart, cart_id: CartId) -> dict[str, Any]:
        """
        Show a cart as it is now.
        """
        return attempt(supplier, "cart", lambda _, c: _cart(c.cart(cart_id.strip())))

    def order_choices(supplier: With_orders, cart_id: CartId) -> dict[str, Any]:
        """
        List the shipping and payment methods for a cart. Let the user choose both.
        """

        def act(_config: Config, client: Any) -> dict[str, Any]:
            shipping, payment = client.order_choices(cart_id.strip())
            return {
                "shipping": [dataclasses.asdict(choice) for choice in shipping],
                "payment": [dataclasses.asdict(choice) for choice in payment],
            }

        return attempt(supplier, "orders", act)

    def preview_order(
        supplier: With_orders, cart_id: CartId, shipping: Shipping, payment: Payment
    ) -> dict[str, Any]:
        """
        Show what an order would be, without ordering. Show the user its lines, total, address,
        shipping and payment, and ask whether to order exactly that.
        """

        def act(_config: Config, client: Any) -> dict[str, Any]:
            shown, code = orders.preview(client, cart_id.strip(), shipping, payment)
            return {"order": dataclasses.asdict(shown), "confirm": code}

        return attempt(supplier, "orders", act)

    def place_order(
        supplier: With_orders,
        cart_id: CartId,
        shipping: Shipping,
        payment: Payment,
        confirm: Annotated[
            str, Field(description="The confirm code of the preview that the user approved.")
        ],
    ) -> dict[str, Any]:
        """
        Order a cart. THIS SPENDS THE USER'S MONEY and cannot be taken back here. Call it only
        after the user saw what preview_order returned and said yes to that order. An order that
        has changed since is refused: preview it again and ask again.

        After the error uncertain it may have been placed: do not try again, and have the user
        check the order history on the supplier's website.
        """

        def act(config: Config, client: Any) -> dict[str, Any]:
            placed = orders.place(
                config,
                client,
                cart_id.strip(),
                shipping=shipping,
                payment=payment,
                confirm=confirm.strip(),
            )
            return {"order": dataclasses.asdict(placed)}

        return attempt(supplier, "orders", act, Effect.ORDER)

    def order_status(
        supplier: With_status,
        order_id: Annotated[str, Field(description="The supplier's order number.", pattern=r"\S")],
    ) -> dict[str, Any]:
        """
        Show how an order is doing, also one that was made on the website.
        """
        return attempt(
            supplier,
            "order status",
            lambda _, c: {"order": dataclasses.asdict(c.order(order_id.strip()))},
        )

    def list_orders(
        supplier: With_list,
        days: Annotated[int, Field(description="How far back.", ge=1, le=orders.MAX_DAYS)] = 30,
    ) -> dict[str, Any]:
        """
        List the account's orders, also those that were made on the website.
        """
        return attempt(supplier, "order list", lambda _, c: dataclasses.asdict(c.orders(days)))

    def read_barcode(
        supplier: With_barcodes,
        barcode: Annotated[
            str,
            Field(
                description="The text of the barcode, with the control characters of a 2D one.",
                pattern=r"\S",
            ),
        ],
    ) -> dict[str, Any]:
        """
        Say which part a supplier's bag holds and how many were packed. The user has to have
        logged in once with `cuttape login`.
        """
        return attempt(
            supplier, "barcodes", lambda _, c: {"label": dataclasses.asdict(c.scan(barcode))}
        )

    def change_subscription(
        supplier: With_subscriptions,
        part_number: Annotated[str, Field(description="The supplier's number.", pattern=r"\S")],
        action: Literal["subscribe", "unsubscribe"],
    ) -> dict[str, Any]:
        """
        Add a part to the list of those that the supplier's API shows to this account, or take it
        off. The list has a limit. A lookup that fails with not_subscribed needs it.
        """

        def act(_config: Config, client: Any) -> dict[str, Any]:
            number = part_number.strip()
            (client.subscribe if action == "subscribe" else client.unsubscribe)(number)
            return {"number": number}

        return attempt(supplier, "subscriptions", act, Effect.ACCOUNT)

    for tool, feature, annotations in (
        (create_cart, "cart", _CHANGE),
        (show_cart, "cart", _READ),
        (order_choices, "orders", _READ),
        (preview_order, "orders", _READ),
        (place_order, "orders", _SPEND),
        (order_status, "order status", _READ),
        (list_orders, "order list", _READ),
        (read_barcode, "barcodes", _READ),
        (change_subscription, "subscriptions", _CHANGE),
    ):
        if able(feature):
            server.add_tool(tool, annotations=annotations)


def _cart(cart: Cart) -> dict[str, Any]:
    """
    A cart, with the status that the command gives it too.
    """
    refused = any(line.problem for line in cart.lines)
    return {"status": "partial" if refused else "ok", "cart": dataclasses.asdict(cart)}
