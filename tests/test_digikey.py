"""
DigiKey: token handling, exact lookup, conversion of its answers.
"""

import dataclasses
import json
import stat
import threading
import urllib.parse
from concurrent.futures import ThreadPoolExecutor
from typing import Any

import pytest

from cuttape.config import Config
from cuttape.errors import Code, SupplierError
from cuttape.model import RelatedKind
from cuttape.suppliers import Connect
from cuttape.suppliers.digikey import DigiKey
from cuttape.transport import Effect
from fakes import (
    CLIENT_ID,
    CLIENT_SECRET,
    DK_DETAILS_PATH,
    DK_KEYWORD_PATH,
    TOKEN_PATH,
    Clock,
    FakeWeb,
    answer,
    dk_details,
    dk_error,
    dk_keyword,
    dk_link,
    dk_offer,
    dk_product,
    token,
    without,
)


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
    assert details.headers["X-DIGIKEY-Locale-Currency"] == "USD"


def test_token_is_shared_by_later_runs_and_private(
    web: FakeWeb, connect: Connect, config: Config
) -> None:
    web.on(DK_DETAILS_PATH, dk_details())
    connect(config, "digikey", (Effect.READ,)).part("REG1117-33")
    connect(config, "digikey", (Effect.READ,)).part("REG1117-33")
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


def test_another_client_id_gets_its_own_token(
    web: FakeWeb, connect: Connect, config: Config
) -> None:
    web.on(DK_DETAILS_PATH, dk_details())
    connect(config, "digikey", (Effect.READ,)).part("REG1117-33")
    other = dataclasses.replace(config, environ={"CUTTAPE_DIGIKEY_CLIENT_ID": "other"})
    connect(other, "digikey", (Effect.READ,)).part("REG1117-33")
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
    with pytest.raises(SupplierError) as failure:
        digikey.part("REG1117-33")
    assert failure.value.code is Code.AUTH
    assert len(web.sent_to(DK_DETAILS_PATH)) == 2


def test_refused_credentials_are_not_retried(web: FakeWeb, digikey: DigiKey) -> None:
    web.on(TOKEN_PATH, dk_error(401, "Invalid client"))
    with pytest.raises(SupplierError, match="client ID and secret") as failure:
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
    assert cut_tape.supplier_part_number == "497-1-1-ND"
    assert (cut_tape.stock, cut_tape.min_order_quantity) == (7321, 1)
    assert cut_tape.price_breaks == [(1, 0.55), (10, 0.482)]


def test_parameters_and_purchase_notes(web: FakeWeb, digikey: DigiKey) -> None:
    values = (("Shape", "Cylindrical"), ("Grade", "-"), ("Feature", "A"), ("Feature", "B"))
    product = dk_product(
        Parameters=[{"ParameterText": name, "ValueText": value} for name, value in values],
        DateLastBuyChance="2027-03-01T00:00:00Z",
        Ncnr=True,
    )
    product["ProductVariations"][1]["TariffActive"] = True
    web.on(DK_DETAILS_PATH, dk_details(product), dk_details())
    part = digikey.part("REG1117-33").parts[0]
    assert part.parameters == {"Shape": "Cylindrical", "Feature": "A, B"}
    assert [note.split()[0] for note in part.notes] == ["Last", "An", "DigiKey"]
    assert "2027-03-01." in part.notes[0]
    plain = digikey.part("REG1117-33").parts[0]
    assert (plain.notes, plain.parameters) == ([], {})


@pytest.mark.parametrize(
    ("packaging", "sizes", "multiple"),
    [
        ("Tape & Reel (TR)", (3000, 3000), 3000),
        ("Tape & Box (TB)", (2000, None), 2000),
        ("Tape & Reel (TR)", (1, 3000), None),
        ("Bulk", (56, 500), None),
        ("Cut Tape (CT)", (1, 1), None),
    ],
)
def test_reels_are_sold_whole(
    web: FakeWeb,
    digikey: DigiKey,
    packaging: str,
    sizes: tuple[int, int | None],
    multiple: int | None,
) -> None:
    variation = dk_offer(
        "1-ND",
        9000,
        PackageType={"Name": packaging},
        MinimumOrderQuantity=sizes[0],
        StandardPackage=sizes[1],
    )
    web.on(DK_DETAILS_PATH, dk_details(dk_product(ProductVariations=[variation])))
    assert digikey.part("REG1117-33").parts[0].offers[0].order_multiple == multiple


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
        with pytest.raises(SupplierError) as failure:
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


def test_refused_details_are_a_failure(web: FakeWeb, digikey: DigiKey) -> None:
    web.on(DK_DETAILS_PATH, dk_error(400, "Bad request"))
    with pytest.raises(SupplierError) as failure:
        digikey.part("REG1117-33")
    assert failure.value.code is Code.REJECTED
    assert web.sent_to(DK_KEYWORD_PATH) == []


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


def test_empty_search_counts_zero_matches(web: FakeWeb, digikey: DigiKey) -> None:
    # DigiKey leaves the count out when nothing matches.
    web.on(DK_KEYWORD_PATH, dk_keyword(total=None))
    assert digikey.search("GT2 belt 400mm", 5, in_stock=False).total_matches == 0


def test_files_are_those_of_the_media_list(web: FakeWeb, digikey: DigiKey) -> None:
    web.on(DK_DETAILS_PATH, dk_details(dk_product(PhotoUrl="https://x.example/p.jpg")))
    links = (
        ("Datasheets", "REG Series", "https://x.example/reg.pdf"),
        ("CAD Models", "REG STP", "https://x.example/reg_stp.zip"),
        ("PCN Assembly/Origin", "Mold 2021", "https://mm.digikey.com/pcn.pdf"),
        ("Featured Product", "Buy it", "https://www.digikey.com/product-highlight/x"),
        ("EDA Models", "REG by SnapEDA", "https://eda.example/reg"),
        ("Datasheets", "No link", None),
    )
    media = [{"MediaType": kind, "Title": title, "Url": url} for kind, title, url in links]
    web.on("/media", answer({"MediaLinks": media}))
    found = digikey.files("REG1117-33")
    assert [(f.kind, f.label, f.url) for f in found.files] == [
        # DigiKey's list has no photo here, so the product's own one stays.
        ("image", "image 1", "https://x.example/p.jpg"),
        ("datasheet", "REG Series", "https://x.example/reg.pdf"),
        ("cad", "REG STP", "https://x.example/reg_stp.zip"),
        ("document", "PCN Assembly/Origin, Mold 2021", "https://mm.digikey.com/pcn.pdf"),
    ]
    assert found.notes == [
        "CAD models to get in a browser: REG by SnapEDA, https://eda.example/reg"
    ]
    assert web.requests[-1].url.endswith("/497-1-1-ND/media")


@pytest.mark.parametrize(("status", "notes"), [(404, 0), (400, 1)])
def test_files_without_a_media_list(
    web: FakeWeb, digikey: DigiKey, status: int, notes: int
) -> None:
    web.on(DK_DETAILS_PATH, dk_details())
    web.on("/media", dk_error(status, "nothing"))
    found = digikey.files("REG1117-33")
    assert [f.kind for f in found.files] == ["datasheet"]
    assert len(found.notes) == notes


def test_listings_of_several_sellers_are_one_part(web: FakeWeb, digikey: DigiKey) -> None:
    offers = [dk_offer("3P-1-ND", 5, MarketPlace=True)]
    other = dk_product(ProductUrl="https://x.example/2", ProductVariations=offers)
    web.on(DK_DETAILS_PATH, dk_error(404, "Duplicate Products found"))
    web.on(DK_KEYWORD_PATH, dk_keyword(other, dk_product()))
    assert [f.kind for f in digikey.files("REG1117-33").files] == ["datasheet"]
    assert web.requests[-1].url.endswith("/497-1-1-ND/media")


def test_files_are_asked_for_by_digikeys_own_listing(web: FakeWeb, digikey: DigiKey) -> None:
    product = dk_product()
    product["ProductVariations"].append(dk_offer("3P-1-ND", 5, MarketPlace=True))
    web.on(DK_DETAILS_PATH, dk_details(product))
    digikey.files("REG1117-33")
    assert web.requests[-1].url.endswith("/497-1-1-ND/media")


def test_substitutes_are_one_entry_per_part(web: FakeWeb, digikey: DigiKey) -> None:
    web.on(DK_DETAILS_PATH, dk_details())
    links = [
        dk_link("LM358", "LM-TR-ND", SubstituteType="Similar"),
        dk_link("LM358", "LM-CT-ND", SubstituteType="Similar", QuantityAvailable=70),
        without(
            dk_link("X60", "X-ND", SubstituteType="Similar", UnitPrice="0"), "QuantityAvailable"
        ),
        dk_link("Y1", "Y-ND", SubstituteType="Direct"),
    ]
    web.on("/substitutions", answer({"ProductSubstitutes": links}))
    found = digikey.related("REG1117-33", RelatedKind.SUBSTITUTES, 1)
    assert web.requests[-1].url.endswith("/497-1-1-ND/substitutions")
    assert [(p.relation, p.manufacturer_part_number) for p in found.parts] == [
        ("Similar", "LM358"),
        ("Direct", "Y1"),
    ]
    first = found.parts[0]
    assert (first.stock, first.unit_price) == (70, 0.26)
    assert first.supplier_part_numbers == ["LM-TR-ND", "LM-CT-ND"]
    assert first.product_url == "https://www.digikey.com/en/products/detail/x/LM358/1"
    assert found.notes == ['Only 1 of 2 with the relation "Similar".']
    unpriced = digikey.related("REG1117-33", RelatedKind.SUBSTITUTES, 5).parts[1]
    assert (unpriced.stock, unpriced.unit_price) == (None, None)


def test_accessories_say_how_they_are_related(web: FakeWeb, digikey: DigiKey) -> None:
    web.on(DK_DETAILS_PATH, dk_details())
    groups = {"Kits": [dk_link("KIT", "K-ND")], "MatingProducts": [dk_link("B4B", "B-ND")]}
    web.on("/associations", answer({"ProductAssociations": groups}), dk_error(404, "Not Found"))
    found = digikey.related("REG1117-33", RelatedKind.ACCESSORIES, 5)
    assert [(p.relation, p.manufacturer_part_number) for p in found.parts] == [
        ("mating part", "B4B"),
        ("kit with it", "KIT"),
    ]
    assert digikey.related("REG1117-33", RelatedKind.ACCESSORIES, 5).parts == []


def test_answer_without_products_is_a_failure(web: FakeWeb, digikey: DigiKey) -> None:
    web.on(DK_KEYWORD_PATH, dk_error(200, "surprise"))
    with pytest.raises(SupplierError) as failure:
        digikey.search("x", 1, in_stock=False)
    assert failure.value.code is Code.BAD_RESPONSE


def test_categories_are_loaded_once_across_threads(web: FakeWeb, digikey: DigiKey) -> None:
    started = threading.Event()
    finish = threading.Event()
    tree = {"Categories": [{"CategoryId": 7, "Name": "Linear Regulators", "Children": []}]}

    def slow(_request: Any) -> Any:
        started.set()
        finish.wait(timeout=5)
        return answer(tree)

    web.on("/categories", slow)
    with ThreadPoolExecutor(max_workers=2) as pool:
        first = pool.submit(digikey.categories, "regulators")
        assert started.wait(timeout=5)
        second = pool.submit(digikey.categories, "regulators")
        finish.set()
        assert first.result() == {"7": "Linear Regulators"}
        assert second.result() == {"7": "Linear Regulators"}
    assert len(web.sent_to("/categories")) == 1
