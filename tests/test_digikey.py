"""
DigiKey: token handling, exact lookup, conversion of its answers.
"""

import dataclasses
import json
import stat
import urllib.parse
from collections.abc import Callable
from typing import Any

import pytest

from cuttape.config import Config, DigiKeySettings
from cuttape.digikey import DigiKey
from cuttape.errors import Code, DistributorError
from fakes import (
    ACCOUNT_ID,
    CLIENT_ID,
    CLIENT_SECRET,
    DK_DETAILS_PATH,
    DK_KEYWORD_PATH,
    TOKEN_PATH,
    Clock,
    FakeWeb,
    dk_details,
    dk_error,
    dk_keyword,
    dk_offer,
    dk_product,
    token,
    without,
)

Build = Callable[[Config], DigiKey]


def test_token_request_and_product_headers(web: FakeWeb, digikey: DigiKey) -> None:
    web.on(DK_DETAILS_PATH, dk_details())
    digikey.part("REG1117-33")
    asked, details = web.requests
    assert asked.method == "POST"
    assert urllib.parse.parse_qs((asked.body or b"").decode()) == {
        "client_id": [CLIENT_ID],
        "client_secret": [CLIENT_SECRET],
        "grant_type": ["client_credentials"],
    }
    assert details.method == "GET"
    assert details.headers["Authorization"] == "Bearer token-1"
    assert details.headers["X-DIGIKEY-Client-Id"] == CLIENT_ID
    assert details.headers["X-DIGIKEY-Account-Id"] == ACCOUNT_ID
    assert details.headers["X-DIGIKEY-Locale-Currency"] == "USD"


def test_token_is_shared_by_later_runs_and_private(
    web: FakeWeb, build: Build, config: Config
) -> None:
    web.on(DK_DETAILS_PATH, dk_details())
    build(config).part("REG1117-33")
    build(config).part("REG1117-33")
    assert len(web.sent_to(TOKEN_PATH)) == 1
    mode = (config.state_dir / "digikey_token.json").stat().st_mode
    assert stat.S_IMODE(mode) == 0o600


@pytest.mark.parametrize(("elapsed", "tokens"), [(530, 1), (545, 2)])
def test_token_is_renewed_before_it_expires(
    web: FakeWeb, digikey: DigiKey, clock: Clock, elapsed: int, tokens: int
) -> None:
    web.on(TOKEN_PATH, token("token-1", 599), token("token-2", 599))
    web.on(DK_DETAILS_PATH, dk_details())
    digikey.part("REG1117-33")
    clock.time += elapsed
    digikey.part("REG1117-33")
    assert len(web.sent_to(TOKEN_PATH)) == tokens
    assert web.requests[-1].headers["Authorization"] == f"Bearer token-{tokens}"


def test_another_client_id_gets_its_own_token(web: FakeWeb, build: Build, config: Config) -> None:
    web.on(DK_DETAILS_PATH, dk_details())
    build(config).part("REG1117-33")
    other = dataclasses.replace(config, environ={"CUTTAPE_DIGIKEY_CLIENT_ID": "other"})
    build(other).part("REG1117-33")
    assert len(web.sent_to(TOKEN_PATH)) == 2


def test_401_renews_the_token_and_retries_once(web: FakeWeb, digikey: DigiKey) -> None:
    web.on(TOKEN_PATH, token("token-1"), token("token-2"))
    web.on(DK_DETAILS_PATH, dk_error(401, "Bearer token expired"), dk_details())
    assert len(digikey.part("REG1117-33").parts) == 1
    sent = [r.headers["Authorization"] for r in web.sent_to(DK_DETAILS_PATH)]
    assert sent == ["Bearer token-1", "Bearer token-2"]


def test_second_401_is_an_auth_failure(web: FakeWeb, digikey: DigiKey) -> None:
    web.on(TOKEN_PATH, token("token-1"), token("token-2"))
    web.on(DK_DETAILS_PATH, dk_error(401, "not subscribed"))
    with pytest.raises(DistributorError) as failure:
        digikey.part("REG1117-33")
    assert failure.value.code is Code.AUTH
    assert len(web.sent_to(DK_DETAILS_PATH)) == 2


def test_refused_credentials_are_not_retried(web: FakeWeb, digikey: DigiKey) -> None:
    web.on(TOKEN_PATH, dk_error(401, "Invalid client"))
    with pytest.raises(DistributorError, match="client ID and secret") as failure:
        digikey.part("REG1117-33")
    assert failure.value.code is Code.AUTH
    assert len(web.requests) == 1


def test_details_are_converted(web: FakeWeb, digikey: DigiKey) -> None:
    web.on(DK_DETAILS_PATH, dk_details())
    matches = digikey.part("reg1117-33")
    (part,) = matches.parts
    assert part.stock == 7321
    assert part.lead_time_days == 84
    assert part.lifecycle == "Active"
    assert part.datasheet_url == "https://example.com/reg1117.pdf"
    assert matches.retrieved_at == "2027-01-15T08:00:00Z"
    assert matches.may_be_stale_hours is None
    assert matches.currency == "USD"
    cut_tape = part.offers[1]
    assert cut_tape.distributor_part_number == "497-1-1-ND"
    assert (cut_tape.stock, cut_tape.min_order_quantity) == (7321, 1)
    assert cut_tape.price_breaks == [(1, 0.55), (10, 0.482)]


def test_missing_values_are_unknown(web: FakeWeb, digikey: DigiKey) -> None:
    bare = {
        "ManufacturerProductNumber": "REG1117-33",
        "ProductVariations": [
            {"StandardPricing": [{"BreakQuantity": 1, "UnitPrice": 0}], "MinimumOrderQuantity": 0}
        ],
    }
    web.on(DK_DETAILS_PATH, dk_details(bare))
    (part,) = digikey.part("REG1117-33").parts
    assert part.stock is None
    assert part.lead_time_days is None
    assert part.lifecycle is None
    (offer,) = part.offers
    assert offer.stock is None
    assert offer.min_order_quantity is None
    assert offer.price_breaks[0].unit_price is None


@pytest.mark.parametrize(
    ("total", "offers", "stock"),
    [
        # DigiKey leaves the total out when a part is sold out.
        (None, [0, 0], 0),
        (None, [300], 300),
        # The total can be more than the offers hold.
        (100, [0, 20], 20),
        (500, [500, 500], 500),
        (100, [], 100),
        (100, [0, None], 100),
        (None, [0, None], None),
        (None, [], None),
    ],
)
def test_stock_is_what_one_offer_can_supply(
    web: FakeWeb, digikey: DigiKey, total: int | None, offers: list[int | None], stock: int | None
) -> None:
    product = dk_product(ProductVariations=[dk_offer(f"{i}-ND", s) for i, s in enumerate(offers)])
    product = without(product, "QuantityAvailable")
    if total is not None:
        product["QuantityAvailable"] = total
    web.on(DK_DETAILS_PATH, dk_details(product))
    assert digikey.part("REG1117-33").parts[0].stock == stock


@pytest.mark.parametrize(
    ("described", "shown"),
    [
        (
            {"ProductDescription": "1=56 PC", "DetailedDescription": "D" * 600},
            "1=56 PC; " + "D" * 600,
        ),
        ({"ProductDescription": "Bearing", "DetailedDescription": "Ball bearing"}, "Ball bearing"),
        ({"ProductDescription": "BALL BEARING", "DetailedDescription": " "}, "BALL BEARING"),
        ({"ProductDescription": "BALL BEARING"}, "BALL BEARING"),
        ({}, None),
    ],
)
def test_description_has_the_short_and_the_whole_detailed_one(
    web: FakeWeb, digikey: DigiKey, described: dict[str, str], shown: str | None
) -> None:
    web.on(DK_DETAILS_PATH, dk_details(dk_product(Description=described)))
    assert digikey.part("REG1117-33").parts[0].description == shown


def test_lead_time_of_zero_weeks_is_unknown(web: FakeWeb, digikey: DigiKey) -> None:
    web.on(DK_DETAILS_PATH, dk_details(dk_product(ManufacturerLeadWeeks="0")))
    assert digikey.part("REG1117-33").parts[0].lead_time_days is None


@pytest.mark.parametrize(
    ("asked", "note"),
    [
        ("AC-C13-NA", 'Found "AC-C13 NA"'),
        ("ac c13 na", 'Found "AC-C13 NA"'),
        ("AC\u2011C13 NA", 'Found "AC-C13 NA"'),
        ("T1249 C13 NA ND", 'Found "T1249-C13-NA-ND"'),
        ("t1249-c13-na", "alternate number"),
    ],
)
def test_other_spellings_and_alternate_numbers_are_found_with_a_note(
    web: FakeWeb, digikey: DigiKey, asked: str, note: str
) -> None:
    cord = dk_product(
        ManufacturerProductNumber="AC-C13 NA",
        ProductVariations=[dk_offer("T1249-C13-NA-ND", 5)],
        OtherNames=["T1249-C13-NA", "OLD77"],
    )
    web.on(DK_DETAILS_PATH, dk_error(404, "Requested Product Not Found"))
    web.on(DK_KEYWORD_PATH, dk_keyword(dk_product(), cord))
    matches = digikey.part(asked)
    assert [p.manufacturer_part_number for p in matches.parts] == ["AC-C13 NA"]
    assert asked in matches.notes[0]
    assert note in matches.notes[0]
    assert matches.may_be_stale_hours == 24


def test_details_for_another_spelling_are_kept(web: FakeWeb, digikey: DigiKey) -> None:
    web.on(DK_DETAILS_PATH, dk_details())
    matches = digikey.part("REG1117\u201133")
    assert len(matches.parts) == 1
    assert matches.notes
    assert web.sent_to(DK_KEYWORD_PATH) == []


def test_a_part_of_another_value_is_not_returned(web: FakeWeb, digikey: DigiKey) -> None:
    def resistor(value: str, alternate: str) -> dict[str, Any]:
        return dk_product(
            ManufacturerProductNumber=f"RC0402FR-07{value}L",
            ProductUrl=f"https://x.example/{value}",
            ProductVariations=[dk_offer(f"{alternate}-ND", 5)],
            OtherNames=[alternate],
        )

    ten = resistor("10K", "311-10.0KLRCT")
    others = [resistor("100K", "311-100KLRCT"), resistor("1K", "311-1.00KLRCT")]
    web.on(DK_DETAILS_PATH, dk_error(404, "Requested Product Not Found"))
    web.on(DK_KEYWORD_PATH, dk_keyword(*others, ten))
    for asked in ("311-10.0KLRCT", "311 10.0KLRCT ND"):
        parts = digikey.part(asked).parts
        assert [p.manufacturer_part_number for p in parts] == ["RC0402FR-0710KL"]


def test_an_alternate_number_is_not_matched_loosely(web: FakeWeb, digikey: DigiKey) -> None:
    contact = dk_product(ManufacturerProductNumber="66103-2", OtherNames=["103-2"])
    web.on(DK_DETAILS_PATH, dk_error(404, "Requested Product Not Found"))
    web.on(DK_KEYWORD_PATH, dk_keyword(contact))
    assert digikey.part("10-32").parts == []


def test_a_literal_match_hides_other_spellings(web: FakeWeb, digikey: DigiKey) -> None:
    plus = dk_product(ManufacturerProductNumber="DS1307+", ProductUrl="https://x.example/plus")
    plain = dk_product(ManufacturerProductNumber="DS1307", ProductUrl="https://x.example/plain")
    web.on(DK_DETAILS_PATH, dk_error(404, "Duplicate Products found"))
    web.on(DK_KEYWORD_PATH, dk_keyword(plus, plain))
    matches = digikey.part("ds1307")
    assert [p.manufacturer_part_number for p in matches.parts] == ["DS1307"]
    assert matches.notes == []


def test_a_number_of_only_punctuation_matches_nothing(web: FakeWeb, digikey: DigiKey) -> None:
    web.on(DK_DETAILS_PATH, dk_error(404, "Requested Product Not Found"))
    web.on(DK_KEYWORD_PATH, dk_keyword(dk_product(OtherNames=["--"])))
    assert digikey.part("///").parts == []


def test_a_query_too_long_for_digikey_is_not_sent(web: FakeWeb, digikey: DigiKey) -> None:
    for ask in (digikey.part, lambda q: digikey.search(q, 1, in_stock=False)):
        with pytest.raises(DistributorError) as failure:
            ask("A" * 251)
        assert failure.value.code is Code.INVALID_QUERY
    assert web.requests == []


def test_part_falls_back_to_exact_keyword_matches(web: FakeWeb, digikey: DigiKey) -> None:
    other_maker = dk_product(Manufacturer={"Name": "Other"}, ProductUrl="https://x.example/2")
    near = dk_product(ManufacturerProductNumber="REG1117-33A", ProductVariations=[])
    web.on(DK_DETAILS_PATH, dk_error(404, "Duplicate Products found for reg1117-33."))
    web.on(DK_KEYWORD_PATH, dk_keyword(dk_product(), near, exact=(dk_product(), other_maker)))
    matches = digikey.part("REG1117-33")
    assert [p.manufacturer for p in matches.parts] == ["Example Semi", "Other"]
    assert matches.may_be_stale_hours == 24


def test_details_of_another_part_are_not_returned(web: FakeWeb, digikey: DigiKey) -> None:
    web.on(DK_DETAILS_PATH, dk_details(dk_product(ManufacturerProductNumber="REG1117-50")))
    web.on(DK_KEYWORD_PATH, dk_keyword())
    assert digikey.part("REG1117-33").parts == []


def test_refused_details_without_account_id_use_keyword_search(
    web: FakeWeb, build: Build, config: Config
) -> None:
    web.on(DK_DETAILS_PATH, dk_error(400, "Account ID is missing"))
    web.on(DK_KEYWORD_PATH, dk_keyword(dk_product()))
    without = dataclasses.replace(config, digikey=DigiKeySettings())
    matches = build(without).part("REG1117-33")
    assert len(matches.parts) == 1
    assert "account_id" in matches.notes[0]
    with pytest.raises(DistributorError) as failure:
        build(config).part("REG1117-33")
    assert failure.value.code is Code.REJECTED


def test_search_request_and_order(web: FakeWeb, digikey: DigiKey) -> None:
    exact = dk_product(ManufacturerProductNumber="EXACT")
    sold_out = without(
        dk_product(ManufacturerProductNumber="GONE", ProductVariations=[dk_offer("1-ND", 0)]),
        "QuantityAvailable",
    )
    web.on(DK_KEYWORD_PATH, dk_keyword(dk_product(), exact=(sold_out, exact)))
    matches = digikey.search("3.3V regulator", 2, in_stock=True)
    assert json.loads(web.requests[-1].body or b"") == {
        "Keywords": "3.3V regulator",
        "Limit": 2,
        "Offset": 0,
        "FilterOptionsRequest": {"SearchOptions": ["InStock"]},
    }
    assert [p.manufacturer_part_number for p in matches.parts] == ["EXACT", "REG1117-33"]
    assert matches.total_matches == 6463


def test_search_says_when_matches_are_left_out(web: FakeWeb, digikey: DigiKey) -> None:
    other = dk_product(ManufacturerProductNumber="OTHER")
    web.on(DK_KEYWORD_PATH, dk_keyword(dk_product(), other))
    (note,) = digikey.search("x", 1, in_stock=False).notes
    assert "1 of 6463" in note
    assert "Add words" in note
    web.on(DK_KEYWORD_PATH, dk_keyword(dk_product(), other, total=2))
    (note,) = digikey.search("x", 1, in_stock=False).notes
    assert "1 of 2" in note
    assert "limit to 2" in note
    assert "Add words" not in note
    assert digikey.search("x", 2, in_stock=False).notes == []


def test_empty_search_says_what_to_try(web: FakeWeb, digikey: DigiKey) -> None:
    # DigiKey leaves the count out when nothing matches.
    web.on(DK_KEYWORD_PATH, dk_keyword(total=None))
    matches = digikey.search("GT2 belt 400mm", 5, in_stock=False)
    assert matches.total_matches == 0
    assert "fewer words" in matches.notes[0]


def test_empty_in_stock_search_suggests_dropping_the_filter(web: FakeWeb, digikey: DigiKey) -> None:
    web.on(DK_KEYWORD_PATH, dk_keyword(total=None))
    (note,) = digikey.search("TPHR6503PL1,LQ", 5, in_stock=True).notes
    assert "without the in-stock filter" in note
    assert "fewer words" not in note
    sold_out = without(dk_product(ProductVariations=[dk_offer("1-ND", 0)]), "QuantityAvailable")
    web.on(DK_KEYWORD_PATH, dk_keyword(sold_out, total=1))
    matches = digikey.search("REG1117-33", 5, in_stock=True)
    assert matches.parts == []
    assert "sold out" in matches.notes[0]


def test_an_unknown_part_number_suggests_a_search(web: FakeWeb, digikey: DigiKey) -> None:
    web.on(DK_DETAILS_PATH, dk_error(404, "Requested Product Not Found"))
    web.on(DK_KEYWORD_PATH, dk_keyword(total=None))
    (note,) = digikey.part("NOSUCHPART").notes
    assert "search_parts" in note


def test_answer_without_products_is_a_failure(web: FakeWeb, digikey: DigiKey) -> None:
    web.on(DK_KEYWORD_PATH, dk_error(200, "surprise"))
    with pytest.raises(DistributorError) as failure:
        digikey.search("x", 1, in_stock=False)
    assert failure.value.code is Code.BAD_RESPONSE
