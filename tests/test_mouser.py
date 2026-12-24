"""
Mouser: search, conversion of its string fields, errors sent with status 200, and carts.
"""

from typing import Any

import pytest

from cuttape.config import Config
from cuttape.errors import Code, SupplierError
from cuttape.suppliers import Connect
from cuttape.suppliers.mouser import Mouser
from cuttape.transport import Effect
from fakes import FakeWeb, answer, body, query

KEYWORD = "/search/keyword"
PART = "/search/partnumber"
INSERT = "/cart/items/insert"


def product(**changes: Any) -> dict[str, Any]:
    return {
        "Availability": "1,234 In Stock",
        "AvailabilityInStock": "1234",
        "DataSheetUrl": "https://example.com/reg1117.pdf",
        "Description": "LDO Voltage Regulators 3.3V",
        "ImagePath": "https://www.mouser.com/images/reg1117.jpg",
        "LeadTime": "98 Days",
        "LifecycleStatus": None,
        "IsDiscontinued": "false",
        "Manufacturer": "Example Semi",
        "ManufacturerPartNumber": "REG1117-33",
        "Min": "1",
        "Mult": "5",
        "MouserPartNumber": "511-REG1117-33",
        "ProductAttributes": [
            {"AttributeName": "Packaging", "AttributeValue": "Reel"},
            {"AttributeName": "Packaging", "AttributeValue": "Cut Tape"},
        ],
        "PriceBreaks": [{"Quantity": 1, "Price": "$0.56", "Currency": "USD"}],
        "ProductDetailUrl": "https://www.mouser.com/ProductDetail/511-REG1117-33",
        **changes,
    }


def found(*products: dict[str, Any], total: int | None = None) -> Any:
    results = {"NumberOfResult": total or len(products), "Parts": list(products)}
    return answer({"Errors": [], "SearchResults": results})


def failed(message: str, status: int = 200) -> Any:
    errors = [{"Id": 0, "Code": "Invalid", "Message": message, "PropertyName": None}]
    return answer({"Errors": errors, "SearchResults": None}, status)


@pytest.fixture
def mouser(connect: Connect, config: Config) -> Mouser:
    return connect(config, "mouser", (Effect.READ, Effect.ACCOUNT))


def test_part_is_converted(web: FakeWeb, mouser: Mouser) -> None:
    near = product(ManufacturerPartNumber="REG1117-33A", MouserPartNumber="511-REG1117-33A")
    web.on(PART, found(near, product()))
    matches = mouser.part("511-reg1117-33")
    (part,) = matches.parts
    assert (part.stock, part.lead_time_days, part.lifecycle) == (1234, 98, None)
    (offer,) = part.offers
    assert (offer.min_order_quantity, offer.order_multiple) == (1, 5)
    assert (offer.packaging, offer.price_breaks) == ("Reel, Cut Tape", [(1, 0.56)])
    assert (matches.currency, matches.total_matches) == ("USD", 1)
    assert query(web.requests[0]) == {"apiKey": "test-search-key/+"}


def test_search_request(web: FakeWeb, mouser: Mouser) -> None:
    web.on(KEYWORD, found(product(), total=900))
    assert mouser.search("regulator", 7, in_stock=True).total_matches == 900
    assert body(web.requests[0]) == {
        "SearchByKeywordRequest": {
            "keyword": "regulator",
            "records": 7,
            "startingRecord": 0,
            "searchOptions": "InStock",
        }
    }


@pytest.mark.parametrize(
    ("fields", "stock"),
    [
        ({"AvailabilityInStock": "0", "Availability": "None"}, 0),
        ({"AvailabilityInStock": None, "Availability": "1,234 In Stock"}, 1234),
        ({"AvailabilityInStock": None, "Availability": "On Order"}, None),
        ({"AvailabilityInStock": "", "Availability": None}, None),
    ],
)
def test_stock(web: FakeWeb, mouser: Mouser, fields: dict[str, Any], stock: int | None) -> None:
    web.on(PART, found(product(**fields)))
    assert mouser.part("REG1117-33").parts[0].stock == stock


@pytest.mark.parametrize(
    ("fields", "notes"),
    [
        ({"RestrictionMessage": "Not sold in your region."}, ["Not sold in your region."]),
        (
            {"SuggestedReplacement": "511-REG1117B"},
            ["Mouser suggests 511-REG1117B as a replacement."],
        ),
        ({"SuggestedReplacement": "511-REG1117-33"}, []),
        ({"SuggestedReplacement": "", "RestrictionMessage": None}, []),
    ],
)
def test_part_notes(web: FakeWeb, mouser: Mouser, fields: dict[str, Any], notes: list[str]) -> None:
    web.on(PART, found(product(**fields)))
    assert mouser.part("REG1117-33").parts[0].notes == notes


@pytest.mark.parametrize(
    ("entry", "price"),
    [
        ({"RawPrice": 0.123, "Price": "$0.12"}, 0.123),
        ({"RawPrice": 0, "Price": "$1,234.50"}, 1234.5),
        ({"Price": "$1.234", "Currency": "USD"}, 1.234),
        ({"Price": "1.234,50 EUR", "Currency": "EUR"}, 1234.5),
        ({"Price": "0,56 €", "Currency": "EUR"}, 0.56),
        ({"Price": "0,123 €", "Currency": "EUR"}, 0.123),
        ({"Price": "1\u00a0234,50 zł", "Currency": "PLN"}, 1234.5),
        ({"Price": "£1,234.50", "Currency": "GBP"}, 1234.5),
        ({"Price": "CHF 1'234.50", "Currency": "CHF"}, 1234.5),
        ({"Price": "¥1,200", "Currency": "JPY"}, 1200.0),
        ({"Price": "¥0.85", "Currency": "JPY"}, 0.85),
        ({"Price": "₹12,34,567.50", "Currency": "INR"}, 1234567.5),
        ({"Price": "R$ 1.234,50", "Currency": "BRL"}, 1234.5),
        ({"Price": "1,234 EUR", "Currency": "EUR"}, None),
        ({"Price": "$.50"}, None),
        ({"Price": "-$5.00"}, None),
        ({"Price": "$1.00 - $2.00"}, None),
        ({"Price": "Quote"}, None),
    ],
)
def test_price(web: FakeWeb, mouser: Mouser, entry: dict[str, Any], price: float | None) -> None:
    web.on(PART, found(product(PriceBreaks=[{"Quantity": 1, **entry}])))
    assert mouser.part("REG1117-33").parts[0].offers[0].price_breaks == [(1, price)]


def test_currency_ignores_missing_entries_and_drops_mixed(web: FakeWeb, mouser: Mouser) -> None:
    missing = product(PriceBreaks=[{"Quantity": 1, "Price": "$0.56", "Currency": None}])
    web.on(KEYWORD, found(missing, product()))
    assert mouser.search("regulator", 5, in_stock=False).currency == "USD"
    euros = product(PriceBreaks=[{"Quantity": 1, "Price": "0.56", "Currency": "EUR"}])
    web.on(KEYWORD, found(euros, product()))
    assert mouser.search("regulator", 5, in_stock=False).currency is None


@pytest.mark.parametrize(
    ("message", "status", "code"),
    [
        ("Invalid unique identifier.", 200, Code.AUTH),
        ("Maximum calls per minute exceeded", 403, Code.RATE_LIMITED),
        ("Maximum calls per day exceeded", 403, Code.DAILY_QUOTA),
        ("Something else", 200, Code.REJECTED),
        ("Forbidden", 403, Code.FORBIDDEN),
    ],
)
def test_errors(web: FakeWeb, mouser: Mouser, message: str, status: int, code: Code) -> None:
    web.on(PART, failed(message, status))
    with pytest.raises(SupplierError, match=message) as failure:
        mouser.part("REG1117-33")
    assert failure.value.code is code
    assert len(web.requests) == 1


@pytest.mark.parametrize("number", ["A|B", "AB", "A" * 41])
def test_numbers_mouser_would_misread_are_not_sent(
    web: FakeWeb, mouser: Mouser, number: str
) -> None:
    with pytest.raises(SupplierError) as failure:
        mouser.part(number)
    assert failure.value.code is Code.INVALID_QUERY
    assert web.requests == []


def test_typographic_characters_are_written_plainly(web: FakeWeb, mouser: Mouser) -> None:
    web.on(PART, found(product(ManufacturerPartNumber="PHR-4")))
    matches = mouser.part("PHR\N{NON-BREAKING HYPHEN}4")
    assert body(web.requests[-1])["SearchByPartRequest"]["mouserPartNumber"] == "PHR-4"
    assert (len(matches.parts), matches.notes) == (1, [])
    web.on(KEYWORD, found(product()))
    mouser.search("0.1\N{MICRO SIGN}F 10k\N{OHM SIGN}", 5, in_stock=False)
    assert body(web.requests[-1])["SearchByKeywordRequest"]["keyword"] == "0.1uF 10kOhm"
    asked = len(web.requests)
    with pytest.raises(SupplierError, match="\N{DEGREE SIGN}") as failure:
        mouser.search("50 \N{DEGREE SIGN}C", 5, in_stock=False)
    assert failure.value.code is Code.INVALID_QUERY
    assert len(web.requests) == asked


def test_a_part_that_is_not_sold_has_no_number_to_use(web: FakeWeb, mouser: Mouser) -> None:
    unsold = product(Manufacturer="Other Co", MouserPartNumber="N/A")
    web.on(PART, found(product(), unsold))
    with pytest.raises(SupplierError) as failure:
        mouser.files("REG1117-33")
    assert "N/A" not in failure.value.message
    assert "REG1117-33 (Other Co)" in failure.value.message


def test_longer_numbers_are_named_when_there_is_no_such_part(web: FakeWeb, mouser: Mouser) -> None:
    longer = [product(ManufacturerPartNumber=f"B4B-PH-K-S(LF)({n})") for n in range(6)]
    web.on(PART, found(*longer, product(ManufacturerPartNumber="B4B-XH")))
    matches = mouser.part("b4b-ph-k-s")
    assert matches.parts == []
    (note,) = matches.notes
    assert "begin with it: B4B-PH-K-S(LF)(0), B4B-PH-K-S(LF)(1)," in note
    assert "(4) and 1 more." in note
    assert "XH" not in note
    assert mouser.part("B4B").notes == []


def test_new_cart_uses_the_order_key_and_shows_refused_lines(web: FakeWeb, mouser: Mouser) -> None:
    lines = [
        {
            "MouserPartNumber": "511-A",
            "Quantity": 10,
            "UnitPrice": 0.5,
            "ExtendedPrice": 5.0,
            "Errors": [],
        },
        {"MouserPartNumber": "511-B", "Quantity": 1, "Errors": [{"Message": "Not available"}]},
    ]
    cart = {"CartKey": "key-1", "CurrencyCode": "USD", "MerchandiseTotal": 5.0, "CartItems": lines}
    web.on(INSERT, answer({"Errors": [], **cart}))
    made = mouser.create_cart([("511-A", 10), ("511-B", 1)])
    assert (made.cart_id, made.total) == ("key-1", 5.0)
    assert [line.problem for line in made.lines] == [None, "Not available"]
    (sent,) = web.requests
    assert query(sent) == {"apiKey": "test-order-key/+"}
    assert body(sent)["CartItems"][0] == {"MouserPartNumber": "511-A", "Quantity": 10}


def test_errors_deep_in_an_answer_do_not_show_the_key(web: FakeWeb, mouser: Mouser) -> None:
    quoted = [{"Message": "bad call /cart?apiKey=test-order-key%2F%2B test-order-key/+"}]
    line = {"MouserPartNumber": "511-A", "Errors": quoted}
    web.on(INSERT, answer({"CartKey": "key-1", "CartItems": [line]}))
    problem = mouser.create_cart([("511-A", 1)]).lines[0].problem or ""
    assert "<redacted>" in problem
    assert "test-order-key" not in problem


def test_files_of_another_spelling_say_so(web: FakeWeb, mouser: Mouser) -> None:
    web.on(PART, found(product(ManufacturerPartNumber="DS1307+", MouserPartNumber="700-DS1307+")))
    part = mouser.files("DS1307")
    assert part.number == "700-DS1307+"
    assert 'Found "DS1307+"' in part.notes[0]
    exact = mouser.files("DS1307+")
    assert (exact.number, exact.notes) == ("DS1307+", [])


def test_a_cart_with_errors_is_still_a_cart(web: FakeWeb, mouser: Mouser) -> None:
    web.on(INSERT, answer({"CartKey": "key-1", "Errors": [{"Message": "One line failed"}]}))
    cart = mouser.create_cart([("511-A", 10)])
    assert (cart.cart_id, cart.notes) == ("key-1", ["Mouser says: One line failed"])


def test_a_plain_message_is_passed_on(web: FakeWeb, mouser: Mouser) -> None:
    web.on(PART, answer({"Message": "The request is invalid."}, 400))
    with pytest.raises(SupplierError, match="HTTP 400: The request is invalid"):
        mouser.part("REG1117-33")


def test_a_lost_cart_answer_is_not_repeated(web: FakeWeb, mouser: Mouser) -> None:
    web.on(INSERT, answer({}, 502))
    with pytest.raises(SupplierError) as failure:
        mouser.create_cart([("511-A", 10)])
    assert failure.value.code is Code.UNCERTAIN
    assert len(web.requests) == 1


def test_order_status(web: FakeWeb, mouser: Mouser) -> None:
    line = {
        "Quantity": 10,
        "UnitPrice": 0.5,
        "ExtPrice": 5.0,
        "ProductInfo": {"MouserPartNumber": "511-A"},
    }
    order = {"OrderStatusName": "Shipped", "CurrencyCode": "USD", "OrderLines": [line]}
    web.on(
        "/orderhistory/webOrderNumber",
        answer({**order, "SummaryDetail": {"OrderTotal": "$1,012.99"}}),
    )
    state = mouser.order("12345")
    assert (state.status, state.total) == ("Shipped", 1012.99)
    web.on("/orderhistory/webOrderNumber", answer({"WebOrderId": None, "OrderLines": None}))
    with pytest.raises(SupplierError) as failure:
        mouser.order("99")
    assert failure.value.code is Code.NOT_FOUND
    assert (state.lines[0].supplier_part_number, state.lines[0].total) == ("511-A", 5.0)
    with pytest.raises(SupplierError):
        mouser.order("../1")


@pytest.mark.parametrize(
    ("currency", "shown_total", "expected"),
    [
        ("EUR", "1.012,99 €", 1012.99),
        ("EUR", "€1.012,99", 1012.99),
        ("EUR", "1 012,99 €", 1012.99),
        ("GBP", "£1,012.99", 1012.99),
        ("JPY", "¥12,500", 12500.0),
        ("JPY", "￥1,200", 1200.0),
        ("JPY", "1.200 JPY", 1200.0),
        ("KRW", "₩15,000", 15000.0),
        ("CHF", "CHF 1'012.99", 1012.99),
        ("CAD", "CA$1,012.99", 1012.99),
        ("SEK", "1\u00a0012,99 kr.", 1012.99),
        ("INR", "Rs. 12,34,567.50", 1234567.5),
        ("USD", 42.5, 42.5),
        ("EUR", "0,00 €", 0.0),
        ("EUR", "1,234 €", None),
        ("EUR", "1.23,45 €", None),
        ("USD", "12.34 pieces", None),
    ],
)
def test_order_status_non_usd_totals(
    web: FakeWeb, mouser: Mouser, currency: str, shown_total: Any, expected: float | None
) -> None:
    order = {
        "OrderStatusName": "Shipped",
        "CurrencyCode": currency,
        "OrderLines": [],
        "SummaryDetail": {"OrderTotal": shown_total},
    }
    web.on("/orderhistory/webOrderNumber", answer(order))
    state = mouser.order("12345")
    assert (state.currency, state.total) == (currency, expected)
