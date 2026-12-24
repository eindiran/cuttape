"""
Carts.
"""

from __future__ import annotations

import re
from typing import TYPE_CHECKING, Any

from cuttape import suppliers
from cuttape.errors import Code, SupplierError

if TYPE_CHECKING:
    from collections.abc import Sequence

    from cuttape.model import Cart


def parse_lines(lines: Sequence[str]) -> list[tuple[str, int]]:
    """
    Lines such as "511-REG1117-33=10" as part numbers and quantities.

    Raises `SupplierError` for a line that is not one, or a number that comes twice.
    """
    parsed: dict[str, int] = {}
    for line in lines:
        match = re.fullmatch(r"\s*(\S.*?)\s*=\s*([1-9]\d{0,8})\s*", line, re.ASCII)
        if not match:
            raise SupplierError(Code.INVALID_QUERY, f'"{line}" is not of the form NUMBER=QUANTITY')
        if match[1] in parsed:
            raise SupplierError(Code.INVALID_QUERY, f"{match[1]} is there twice")
        parsed[match[1]] = int(match[2])
    if not parsed:
        raise SupplierError(Code.INVALID_QUERY, "no lines")
    return list(parsed.items())


def create_cart(client: Any, lines: Sequence[str]) -> Cart:
    """
    A new cart at the supplier.
    """
    return suppliers.need(client, "cart").create_cart(parse_lines(lines))
