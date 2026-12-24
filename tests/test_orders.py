"""
The lines of a cart.
"""

import pytest

from cuttape import orders
from cuttape.errors import Code, SupplierError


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
