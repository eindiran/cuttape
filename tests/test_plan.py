"""
The planner: the cheapest way to buy one part, and the choice of suppliers for a list.
"""

import dataclasses
import json
import threading
from typing import Any

import pytest

from cuttape import cli, model, render
from cuttape.config import Config
from cuttape.errors import Code, SupplierError
from cuttape.plan import PlanCancelledError, Wanted, parse, plan
from cuttape.suppliers import Connect
from fakes import FakeWeb
from test_mouser import PART, found, product

type Found = list[model.Part] | SupplierError


def offer(*breaks: tuple[int, float], **changes: Any) -> model.Offer:
    fields: dict[str, Any] = {
        "supplier_part_number": "S-1",
        "packaging": None,
        "stock": 100_000,
        "min_order_quantity": 1,
        "order_multiple": 1,
        "marketplace": False,
        "price_breaks": [model.PriceBreak(*b) for b in breaks],
    }
    return model.Offer(**{**fields, **changes})


def part(
    *offers: model.Offer,
    maker: str | None = "Acme",
    lifecycle: str | None = None,
    notes: Any = (),
) -> model.Part:
    return model.Part(
        maker, "A", None, None, None, lifecycle, None, None, list(offers), list(notes)
    )


class Shop:
    """
    A supplier with fixed answers. Several answers for a number are given in turn.
    """

    def __init__(self, name: str, currency: str = "USD", **stock: Found | list[Found]) -> None:
        self.name = name
        self.asked: list[str] = []
        self._currency = currency
        self._stock = stock

    def part(self, number: str) -> model.Matches:
        self.asked.append(number)
        answer: Any = self._stock.get(number, [])
        if isinstance(answer, list) and answer and not isinstance(answer[0], model.Part):
            answer = answer.pop(0)
        if isinstance(answer, SupplierError):
            raise answer
        return model.Matches(len(answer), "2026-01-01T00:00:00Z", None, self._currency, [], answer)


def simple(price: float) -> list[model.Part]:
    return [part(offer((1, price)))]


def plans(document: dict[str, Any]) -> list[tuple[str, float, int]]:
    """
    Suppliers, total, and the number of parts left out.
    """
    return [
        ("+".join(o["supplier"] for o in p["orders"]), p["total"], len(p["missing"]))
        for p in document["plans"]
    ]


@pytest.mark.parametrize(
    ("offers", "wanted", "quantity", "cost"),
    [
        ([offer((1, 0.1), (100, 0.05))], 40, 40, 4.0),
        # A hundred cost less than ninety.
        ([offer((1, 0.1), (100, 0.05))], 90, 100, 5.0),
        ([offer((1, 0.1), min_order_quantity=25, order_multiple=10)], 5, 30, 3.0),
        ([offer((3000, 0.01), min_order_quantity=3000), offer((1, 0.1))], 200, 200, 20.0),
        ([offer((3000, 0.01), min_order_quantity=3000), offer((1, 0.1))], 400, 3000, 30.0),
        # The better price is for more than there are.
        ([offer((1, 0.1), (100, 0.05), stock=95)], 90, 90, 9.0),
        ([offer((1, 0.1), marketplace=True), offer((1, 0.2))], 10, 10, 2.0),
    ],
)
def test_cheapest_way_to_buy(
    offers: list[model.Offer], wanted: int, quantity: int, cost: float
) -> None:
    document = plan([Shop("mouser", A=[part(*offers)])], [Wanted("A", wanted)])
    (option,) = document["parts"][0]["options"]
    assert (option["order_quantity"], option["cost"]) == (quantity, cost)


def test_a_custom_reel_is_not_chosen_at_the_same_price() -> None:
    reel = offer((1, 0.1), packaging="Digi-Reel\u00ae", supplier_part_number="DKR")
    tape = offer((1, 0.1), packaging="Cut Tape (CT)", supplier_part_number="CT")
    document = plan([Shop("digikey", A=[part(reel, tape)])], [Wanted("A", 5)])
    assert document["parts"][0]["options"][0]["supplier_part_number"] == "CT"


@pytest.mark.parametrize(
    ("answer", "maker", "reason"),
    [
        ([], None, "no such part"),
        ([part(offer((1, 0.1), stock=3))], None, "too few in stock: 3"),
        ([part(offer((1, 0.1), stock=0))], None, "out of stock"),
        ([part(offer(), notes=["Not sold here."])], None, "no price stated. Not sold here."),
        ([part(offer(), lifecycle="Obsolete")], None, "no price stated, lifecycle Obsolete"),
        (simple(0.1), "Other", 'made by Acme, not "Other"'),
        (
            [part(offer((1, 0.1))), part(offer((1, 0.2)), maker="Copy")],
            None,
            "several manufacturers use this number, name one: Acme, Copy",
        ),
        (
            # The only one in stock can be another product.
            [part(offer((1, 9.0), stock=0)), part(offer((1, 0.1)), maker="Washers")],
            None,
            "several manufacturers use this number, name one: Washers. Listed too, but not to be "
            "had in this quantity: Acme",
        ),
        (
            [part(offer((1, 0.2)), maker="Acme"), part(offer((1, 0.1)), maker=None)],
            None,
            "several manufacturers use this number, name one: Acme, an unstated manufacturer",
        ),
        (
            [part(offer((1, 9.0), stock=0), maker="Acme"), part(offer((1, 0.1)), maker=None)],
            None,
            "several manufacturers use this number, name one: an unstated manufacturer. "
            "Listed too, but not to be had in this quantity: Acme",
        ),
        (
            [part(offer((1, 0.2)), maker=None), part(offer((1, 0.1)), maker=None)],
            None,
            "several parts use this number without naming their manufacturer",
        ),
        (SupplierError(Code.INVALID_QUERY, "too short"), None, "too short"),
    ],
)
def test_why_a_part_cannot_be_bought(answer: Found, maker: str | None, reason: str) -> None:
    document = plan([Shop("mouser", A=answer)], [Wanted("A", 5, maker)])
    assert document["parts"][0]["unavailable"] == [{"supplier": "mouser", "reason": reason}]
    assert (document["status"], document["plans"]) == ("no_match", [])


@pytest.mark.parametrize(
    ("asked", "chosen"),
    [("onsemi", "onsemi"), ("Vishay", "Vishay / Dale"), ("ANBON Semiconductor", "Anbon")],
)
def test_manufacturers_are_compared_by_whole_words(asked: str, chosen: str) -> None:
    makers = ["Anbon Semiconductor (Int'l) Limited", "onsemi", "Vishay / Dale"]
    parts = [part(offer((1, 0.1 + i)), maker=maker) for i, maker in enumerate(makers)]
    document = plan([Shop("digikey", A=parts)], [Wanted("A", 5, asked)])
    assert document["parts"][0]["options"][0]["manufacturer"].startswith(chosen)


def test_plans_trade_orders_for_money() -> None:
    first = Shop("digikey", A=simple(1.0), B=simple(5.0))
    second = Shop("mouser", A=simple(2.0), B=simple(1.0))
    dear = Shop("lcsc", A=simple(9.0), B=simple(9.0))
    document = plan([first, second, dear], [Wanted("A", 1), Wanted("B", 1)])
    assert plans(document) == [
        ("mouser", 3.0, 0),
        ("digikey", 6.0, 0),
        ("lcsc", 18.0, 0),
        ("digikey+mouser", 2.0, 0),
    ]
    assert document["plans"][-1]["orders"] == [
        {
            "supplier": "digikey",
            "currency": "USD",
            "total": 1.0,
            "part_numbers": ["A"],
            "third_party": [],
        },
        {
            "supplier": "mouser",
            "currency": "USD",
            "total": 1.0,
            "part_numbers": ["B"],
            "third_party": [],
        },
    ]


def test_the_plan_with_the_most_parts_and_fewest_orders_is_first() -> None:
    shops = [
        Shop("digikey", A=simple(1.0), B=simple(1.0)),
        Shop("mouser", C=simple(1.0)),
        Shop("lcsc", A=simple(0.5)),
    ]
    document = plan(shops, [Wanted(n, 1) for n in "ABCD"])
    assert plans(document)[0] == ("digikey+mouser", 3.0, 1)
    assert plans(document)[1] == ("digikey+mouser+lcsc", 2.5, 1)
    assert document["status"] == "partial"


def test_a_plan_with_the_preferred_supplier_is_kept() -> None:
    preferred = Shop("digikey", A=simple(1.0), B=simple(9.0))
    others = Shop("mouser", A=simple(0.9), B=simple(3.0)), Shop("lcsc", A=simple(5), B=simple(2.0))
    document = plan([preferred, *others], [Wanted("A", 1), Wanted("B", 1)])
    assert ("mouser+lcsc", 2.9, 0) in plans(document)
    assert ("digikey+lcsc", 3.0, 0) in plans(document)


def test_another_order_has_to_gain_something() -> None:
    preferred = Shop("digikey", A=simple(1.0))
    complete = Shop("mouser", A=simple(1.0), B=simple(1.0))
    document = plan([preferred, complete], [Wanted("A", 1), Wanted("B", 1)])
    assert plans(document) == [("mouser", 2.0, 0), ("digikey", 1.0, 1)]


def test_the_same_part_twice_is_bought_together() -> None:
    shop = Shop("mouser", A=[part(offer((1, 1.0), (10, 0.5)))])
    document = plan([shop], [Wanted("A", 5), Wanted("a", 5)])
    assert shop.asked == ["A"]
    assert plans(document) == [("mouser", 5.0, 0)]


def test_other_currencies_are_not_added_up() -> None:
    shops = [Shop("digikey", A=simple(1.0)), Shop("mouser", "EUR", A=simple(0.1))]
    document = plan(shops, [Wanted("A", 1)])
    assert document["currency"] is None
    assert plans(document) == [("digikey", 1.0, 0), ("mouser", 0.1, 0)]
    assert [p["currency"] for p in document["plans"]] == ["USD", "EUR"]
    assert [(o["supplier"], o["currency"]) for o in document["parts"][0]["options"]] == [
        ("digikey", "USD"),
        ("mouser", "EUR"),
    ]


def test_different_currencies_combine_only_to_cover_missing_parts() -> None:
    shops = [Shop("digikey", "EUR", A=simple(1.0)), Shop("lcsc", "USD", B=simple(2.0))]
    document = plan(shops, [Wanted("A", 1), Wanted("B", 1)])
    assert document["status"] == "found"
    assert document["currency"] is None
    first = document["plans"][0]
    assert (first["total"], first["currency"], first["totals"]) == (
        None,
        None,
        {"EUR": 1.0, "USD": 2.0},
    )
    assert [o["supplier"] for o in first["orders"]] == ["digikey", "lcsc"]
    rendered = "\n".join(render.plan(document))
    assert "DigiKey + LCSC: 1.00 EUR + 2.00 USD, all parts" in rendered
    assert "DigiKey 1.00 EUR: A" in rendered
    assert "LCSC 2.00 USD: B" in rendered


def test_different_manufacturers_are_pointed_out() -> None:
    copy = [part(offer((1, 0.1)), maker="Copy")]
    shops = [Shop("digikey", A=simple(1.0)), Shop("mouser", A=copy)]
    assert "Acme, Copy" in plan(shops, [Wanted("A", 1)])["parts"][0]["notes"][0]
    assert plan([shops[0]], [Wanted("A", 1)])["parts"][0]["notes"] == []
    # Also those of a supplier that has none to sell.
    gone = Shop("lcsc", A=[part(offer((1, 0.1), stock=0), maker="Copy")])
    assert "Acme, Copy" in plan([shops[0], gone], [Wanted("A", 1)])["parts"][0]["notes"][0]
    assert plan([shops[0], gone], [Wanted("A", 1, "Acme")])["parts"][0]["notes"] == []


def third(price: float) -> list[model.Part]:
    return [part(offer((1, price), marketplace=True))]


def test_third_parties_ship_separately() -> None:
    first = Shop("digikey", A=simple(1.0), B=third(1.0), C=third(1.0))
    second = Shop("mouser", A=simple(1.5), B=simple(1.5), C=simple(1.5))
    document = plan([first, second], [Wanted(n, 1) for n in "ABC"])
    # Fewer shipments come before those that cost less.
    assert plans(document) == [
        ("mouser", 4.5, 0),
        ("digikey+mouser", 4.0, 0),
        ("digikey", 3.0, 0),
    ]
    assert [p["shipments"] for p in document["plans"]] == [1, 2, 3]
    assert [p["orders"][0]["third_party"] for p in document["plans"]] == [[], [], ["B", "C"]]


def test_a_supplier_is_preferred_to_a_third_party_at_the_same_price() -> None:
    shops = [
        Shop("digikey", A=simple(1.0), B=third(2.0)),
        Shop("mouser", B=simple(2.0), C=simple(1.0)),
    ]
    first = plan(shops, [Wanted(n, 1) for n in "ABC"])["plans"][0]
    assert [o["part_numbers"] for o in first["orders"]] == [["A"], ["B", "C"]]
    assert first["shipments"] == 2


def test_a_used_up_minute_is_waited_for() -> None:
    limit = SupplierError(Code.RATE_LIMITED, "used up", 40.0)
    waited: list[float] = []
    shop = Shop("mouser", A=[limit, simple(1.0)])
    assert plans(plan([shop], [Wanted("A", 1)], waited.append)) == [("mouser", 1.0, 0)]
    assert waited == [40.0]


def test_a_failing_supplier_is_not_asked_again() -> None:
    quota = SupplierError(Code.DAILY_QUOTA, "used up", 9000.0)
    failing = Shop("mouser", A=simple(1.0), B=quota, C=simple(1.0))
    document = plan([failing], [Wanted(n, 1) for n in "ABC"])
    assert failing.asked == ["A", "B"]
    assert document["status"] == "partial"
    assert document["suppliers"][0]["error"]["code"] == "daily_quota"
    assert document["plans"][0]["missing"] == ["B", "C"]
    assert plan([Shop("mouser", A=quota)], [Wanted("A", 1)])["status"] == "failed"


def test_parse() -> None:
    assert parse(["BSS138=20", "A B-1 = 3 : Texas Instruments"]) == [
        Wanted("BSS138", 20),
        Wanted("A B-1", 3, "Texas Instruments"),
    ]
    for bad in ("BSS138", "BSS138=0", "=3", "A=1:"):
        with pytest.raises(SupplierError):
            parse([bad])


def test_command(
    web: FakeWeb,
    connect: Connect,
    config: Config,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    monkeypatch.setattr(cli, "load_config", lambda: config)
    web.on(PART, found(product()))
    assert cli.run(["plan", "REG1117-33=7", "--from", "mouser"], connect) == 0
    out = capsys.readouterr().out
    assert "Mouser: 5.60 USD, all parts" in out
    assert "10 at 0.56 = 5.60 USD, 511-REG1117-33" in out
    assert cli.run(["plan", "REG1117-33=7", "--from", "automationdirect", "--json"], connect) == 3
    assert "prices can be for packs" in json.loads(capsys.readouterr().out)["error"]["message"]


@pytest.mark.parametrize("code", [Code.REJECTED, Code.BAD_RESPONSE])
def test_a_refused_number_does_not_end_the_supplier(code: Code) -> None:
    refused = SupplierError(code, "InvalidCharacters")
    shop = Shop("mouser", A=refused, B=simple(1.0))
    document = plan([shop], [Wanted("A", 1), Wanted("B", 1)])
    assert plans(document) == [("mouser", 1.0, 1)]
    assert document["suppliers"][0]["error"] is None
    assert document["parts"][0]["unavailable"][0]["reason"] == "InvalidCharacters"
    # When it refuses everything, the parts are not what is wrong.
    document = plan([Shop("mouser", A=refused, B=refused)], [Wanted("A", 1), Wanted("B", 1)])
    assert document["suppliers"][0]["error"]["code"] == code
    assert document["status"] == "failed"


def test_a_cheaper_third_party_does_not_hide_the_plan_with_fewer_shipments() -> None:
    third_party = [part(offer((1, 0.99), marketplace=True))]
    shops = [
        Shop("mouser", A=simple(1.0), X=simple(1.0)),
        Shop("digikey", B=simple(1.0), X=third_party),
    ]
    document = plan(shops, [Wanted(number, 1) for number in "ABX"])
    complete = [p for p in document["plans"] if not p["missing"]]
    assert [(p["total"], p["shipments"]) for p in complete] == [(3.0, 2), (2.99, 3)]


def _note(*makers: str) -> str:
    shops = [
        Shop(name, A=[part(offer((1, 1.0)), maker=maker)])
        for name, maker in zip(("digikey", "mouser"), makers, strict=True)
    ]
    return " ".join(plan(shops, [Wanted("A", 1)])["parts"][0]["notes"])


def test_two_names_of_one_company_are_no_warning() -> None:
    assert _note("TDK Corporation", "TDK") == ""
    assert _note("W\N{LATIN SMALL LETTER U WITH DIAERESIS}rth Elektronik", "Wurth Elektronik") == ""
    assert '"JST" as the manufacturer' in _note("JST Sales America Inc.", "JST Commercial")
    assert "name the one you want" in _note("onsemi", "Anbon Semiconductor")
    # Neither are they two manufacturers at one supplier.
    listed = [
        part(offer((1, price)), maker=name) for name, price in (("Bourns Inc.", 2), ("Bourns", 1))
    ]
    assert plans(plan([Shop("lcsc", A=listed)], [Wanted("A", 1)])) == [("lcsc", 1.0, 0)]


def test_a_minimum_above_the_stock_is_no_lack_of_stock() -> None:
    reel = [part(offer((3000, 0.1), stock=2500, min_order_quantity=3000))]
    document = plan([Shop("digikey", A=reel)], [Wanted("A", 10)])
    (reason,) = document["parts"][0]["unavailable"]
    assert reason["reason"] == "at least 3000 have to be ordered, and 2500 are in stock"
    document = plan([Shop("digikey", A=reel)], [Wanted("A", 2600)])
    assert document["parts"][0]["unavailable"][0]["reason"] == "too few in stock: 2500"


def test_a_missing_part_has_the_notes_of_the_lookup() -> None:
    class Near(Shop):
        def part(self, number: str) -> model.Matches:
            return dataclasses.replace(super().part(number), notes=["But A-1 begins with it."])

    document = plan([Near("mouser")], [Wanted("A", 1)])
    (reason,) = document["parts"][0]["unavailable"]
    assert reason["reason"] == "no such part. But A-1 begins with it."


def test_progress_and_cancellation() -> None:
    events: list[tuple[int, int, str]] = []
    limit = SupplierError(Code.RATE_LIMITED, "used up", 12.0)
    shop = Shop("mouser", A=[limit, simple(1.0)], B=simple(2.0))
    plan(
        [shop],
        [Wanted("A", 1), Wanted("B", 1)],
        lambda _: None,
        on_progress=lambda done, total, msg: events.append((done, total, msg)),
    )
    assert events == [
        (0, 2, "Waiting 12s for mouser rate limit (A)"),
        (1, 2, "mouser: A"),
        (2, 2, "mouser: B"),
    ]
    cancel = threading.Event()
    slow = Shop("mouser", A=[limit, simple(1.0)], B=simple(2.0))

    def trigger() -> None:
        cancel.set()

    timer = threading.Timer(0.05, trigger)
    timer.start()
    try:
        with pytest.raises(PlanCancelledError):
            plan([slow], [Wanted("A", 1), Wanted("B", 1)], cancelled=cancel)
    finally:
        timer.cancel()
    assert slow.asked == ["A"]
