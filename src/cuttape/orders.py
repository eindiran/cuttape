"""
Carts and orders.

Nothing here can spend money by accident. To place an order

1. the user has to set `allow` under `[orders]` in the config,
2. the order has to be within `max_total`,
3. it needs the code that `preview` gave. It is made from everything the preview
   shows, so an order whose price, lines or address have changed since is refused, and
4. a cart is ordered once. The mark for it is written before the order is sent and is only
   removed when it is certain that nothing was ordered.
"""

from __future__ import annotations

import dataclasses
import hashlib
import json
import os
import re
from typing import TYPE_CHECKING, Any

from cuttape import suppliers
from cuttape.errors import Code, SupplierError

if TYPE_CHECKING:
    from collections.abc import Sequence
    from pathlib import Path

    from cuttape.config import Config
    from cuttape.model import Cart, OrderPreview, OrderState


MAX_QUANTITY = 999_999_999
# How far back orders can be listed.
MAX_DAYS = 3650
# Failures after which it is certain that nothing was ordered.
_REFUSED = {
    Code.AUTH,
    Code.DAILY_QUOTA,
    Code.FORBIDDEN,
    Code.INVALID_QUERY,
    Code.NOT_ALLOWED,
    Code.NOT_CONFIGURED,
    Code.RATE_LIMITED,
}


def parse_lines(lines: Sequence[str]) -> list[tuple[str, int]]:
    """
    Lines such as "511-REG1117-33=10" as part numbers and quantities.

    Raises `SupplierError` for a line that is not one, or a number that comes twice.
    """
    parsed = []
    for line in lines:
        match = re.fullmatch(r"\s*(\S.*?)\s*=\s*([1-9]\d{0,8})\s*", line, re.ASCII)
        if not match:
            raise SupplierError(Code.INVALID_QUERY, f'"{line}" is not of the form NUMBER=QUANTITY')
        parsed.append((match[1], int(match[2])))
    return _distinct(parsed)


def create_cart(client: Any, lines: Sequence[tuple[str, int]]) -> Cart:
    """
    A new cart at the supplier with these part numbers and quantities.
    """
    return suppliers.need(client, "cart").create_cart(_distinct(lines))


def _distinct(lines: Sequence[tuple[str, int]]) -> list[tuple[str, int]]:
    numbers = [number for number, _ in lines]
    if not numbers:
        raise SupplierError(Code.INVALID_QUERY, "no lines")
    if twice := next((n for n in numbers if numbers.count(n) > 1), None):
        raise SupplierError(Code.INVALID_QUERY, f"{twice} is there twice")
    return list(lines)


def preview(client: Any, cart_id: str, shipping: str, payment: str) -> tuple[OrderPreview, str]:
    """
    What an order would be, and the code that `place` wants for exactly this order.
    """
    shown = suppliers.need(client, "orders").preview_order(cart_id, shipping, payment)
    content = json.dumps(
        [client.name, shipping, payment, dataclasses.asdict(shown)], sort_keys=True
    )
    return shown, hashlib.sha256(content.encode()).hexdigest()[:8]


def place(  # noqa: PLR0913 - what identifies an order
    config: Config, client: Any, cart_id: str, *, shipping: str, payment: str, confirm: str
) -> OrderState:
    """
    Order a cart. This spends money.

    Raises `SupplierError` when one of the rules of this module is not met.
    """
    if not config.orders.allow:
        raise SupplierError(
            Code.NOT_ALLOWED,
            "orders are off. The user can turn them on in config.toml: [orders] allow = true",
        )
    shown, code = preview(client, cart_id, shipping, payment)
    if confirm != code:
        raise SupplierError(
            Code.NOT_ALLOWED,
            "the code is not the one of this order. Its price or content may have changed: "
            "preview it again and have the user approve what it shows",
        )
    if problems := [line.problem for line in shown.lines if line.problem]:
        raise SupplierError(Code.NOT_ALLOWED, f"a line has a problem: {problems[0]}")
    stated = [
        shown.currency,
        shown.ship_to,
        shown.lines,
        *(part for line in shown.lines for part in (line.supplier_part_number, line.quantity)),
    ]
    if shown.total is None or shown.currency is None or not all(stated):
        raise SupplierError(
            Code.NOT_ALLOWED,
            "the supplier did not state all of the lines, quantities, total, currency and address",
        )
    expected = config.orders.currency
    if expected is not None and shown.currency.upper() != expected.upper():
        raise SupplierError(
            Code.NOT_ALLOWED,
            f"the order is in {shown.currency}, not {expected.upper()} as set under [orders]",
        )
    limit = config.orders.max_total
    if limit is not None and shown.total > limit:
        raise SupplierError(
            Code.NOT_ALLOWED, f"the total {shown.total:.2f} is above max_total, {limit:.2f}"
        )
    mark = _mark(config.data_dir, client.name, cart_id)
    try:
        order: OrderState = client.place_order(cart_id, shipping, payment, shown.currency)
    except SupplierError as e:
        if e.code in _REFUSED:
            mark.unlink(missing_ok=True)
        raise
    if order.total != shown.total:
        placed = "no total" if order.total is None else f"a total of {order.total:.2f}"
        note = f"The order has {placed}, and {shown.total:.2f} was approved: check it now."
        return dataclasses.replace(order, notes=[*order.notes, note])
    return order


def _mark(data_dir: Path, supplier: str, cart_id: str) -> Path:
    """
    Claim a cart for one order, across processes. Its ID counts without case and punctuation,
    since a supplier can take several spellings of one ID.
    """
    directory = data_dir / "ordered"
    directory.mkdir(mode=0o700, parents=True, exist_ok=True)
    path = (
        directory
        / hashlib.sha256(
            f"{supplier}:{re.sub(r'[^a-z0-9]', '', cart_id.casefold())}".encode()
        ).hexdigest()[:32]
    )
    try:
        os.close(os.open(path, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600))
    except FileExistsError:
        raise SupplierError(
            Code.NOT_ALLOWED,
            "this cart was ordered already, or an order of it got no answer. Check the order "
            "history on the supplier's website, and use a new cart for another order",
        ) from None
    return path
