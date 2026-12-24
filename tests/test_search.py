"""
Searches: categories, what happens when nothing fits, the short results, and the calls left.
"""

import json
from collections.abc import Callable
from pathlib import Path
from typing import Any

import pytest

from cuttape import lookup
from cuttape.config import Config
from cuttape.errors import Code, SupplierError
from cuttape.state import Limits, RateLimiter
from cuttape.suppliers import Connect
from cuttape.suppliers.digikey import DigiKey
from cuttape.transport import Effect, Request, Response
from fakes import DK_KEYWORD_PATH, Clock, FakeWeb, answer, body, dk_error, dk_keyword, dk_product
from test_mouser import found, product

CATEGORIES = "/products/v4/search/categories"
MOTION = {"CategoryId": 586, "Name": "Structural, Motion Hardware", "Children": []}
SENSORS = {"CategoryId": 2070, "Name": "Motion Sensors", "Children": []}
FASTENERS = {"CategoryId": 26, "Name": "Hardware, Fasteners, Accessories", "Children": [MOTION]}


def _finds(*fitting: str) -> Callable[[Request], Response]:
    """
    A DigiKey that finds one part for these keywords and nothing for others.
    """

    def reply(request: Request) -> Response:
        if body(request)["Keywords"] in fitting:
            return dk_keyword(dk_product(), total=1)
        return dk_keyword(total=None)

    return reply


def _search(client: Any, keywords: str, **options: Any) -> dict[str, Any]:
    options.setdefault("in_stock", False)
    document = lookup.search([client], keywords, 10, **options)
    return document["results"][0]


def test_search_in_a_category(web: FakeWeb, digikey: DigiKey) -> None:
    web.on(CATEGORIES, answer({"Categories": [FASTENERS, SENSORS]}))
    web.on(DK_KEYWORD_PATH, dk_keyword(dk_product(), total=1))
    result = _search(digikey, "reg1117", category="Motion hardware", in_stock=True)
    assert body(web.requests[-1])["FilterOptionsRequest"] == {
        "SearchOptions": ["InStock"],
        "CategoryFilter": [{"Id": "586"}],
    }
    assert result["notes"] == ["Only in the category Structural, Motion Hardware."]
    # The whole name of one is not all those that have its words.
    assert digikey.categories("motion sensors") == {"2070": "Motion Sensors"}
    assert list(digikey.categories("motion")) == ["586", "2070"]
    assert len(web.sent_to(CATEGORIES)) == 1


def test_unusable_categories_are_explained(web: FakeWeb, digikey: DigiKey) -> None:
    many = [{"CategoryId": i, "Name": f"Switches {i}"} for i in range(11)]
    web.on(CATEGORIES, answer({"Categories": many}))
    for words, said in (("pulley", "no category"), ("switches", "Switches 0; Switches 1;")):
        with pytest.raises(SupplierError, match=said) as failure:
            digikey.categories(words)
        assert failure.value.code is Code.INVALID_QUERY


def test_a_supplier_without_categories_says_so(
    web: FakeWeb, config: Config, connect: Connect
) -> None:
    web.on("/api/v1/search/keyword", found(product(Category="LDO Voltage Regulators")))
    result = _search(connect(config, "mouser", (Effect.READ,)), "reg1117", category="regulators")
    assert "Mouser has no search by category" in result["notes"][0]
    assert result["parts"][0]["category"] == "LDO Voltage Regulators"


def test_the_narrowest_category_is_shown(web: FakeWeb, digikey: DigiKey) -> None:
    narrow = {"Name": "Linear Regulators", "ChildCategories": []}
    wide = {"Name": "Integrated Circuits (ICs)", "ChildCategories": [narrow]}
    web.on(DK_KEYWORD_PATH, dk_keyword(dk_product(Category=wide), dk_product(ProductUrl=None)))
    shown = [p["category"] for p in _search(digikey, "reg1117")["parts"]]
    assert shown == ["Linear Regulators", None]


def test_words_are_left_out_from_the_end_when_nothing_fits(web: FakeWeb, digikey: DigiKey) -> None:
    web.on(DK_KEYWORD_PATH, _finds("REG LINEAR"))
    result = _search(digikey, "REG LINEAR 5mm bore")
    sent = [body(r)["Keywords"] for r in web.sent_to(DK_KEYWORD_PATH)]
    assert sent == ["REG LINEAR 5mm bore", "REG LINEAR 5mm", "REG LINEAR"]
    assert result["notes"] == ['Nothing fits every word. These parts fit "REG LINEAR".']


@pytest.mark.parametrize(("keywords", "calls"), [("a b", 1), ("a", 1), ("a b c d e f g", 4)])
def test_few_calls_are_spent_on_finding_nothing(
    web: FakeWeb, digikey: DigiKey, keywords: str, calls: int
) -> None:
    web.on(DK_KEYWORD_PATH, _finds())
    result = _search(digikey, keywords)
    assert len(web.sent_to(DK_KEYWORD_PATH)) == calls
    assert result["parts"] == []
    assert "Nothing fits every word, which does not prove" in result["notes"][0]


def test_brief_results_have_the_smallest_order(web: FakeWeb, digikey: DigiKey) -> None:
    web.on(
        DK_KEYWORD_PATH,
        dk_keyword(
            dk_product(),
            dk_product(ManufacturerProductNumber="BARE", ProductVariations=[]),
            total=2,
        ),
    )
    first, bare = _search(digikey, "reg1117", offers=False)["parts"]
    assert first["smallest_order"] == {
        "supplier_part_number": "497-1-1-ND",
        "quantity": 1,
        "unit_price": 0.55,
        "marketplace": False,
    }
    assert first["other_offers"] == 1
    assert not {"offers", "parameters", "product_url", "notes"} & set(first)
    assert (bare["smallest_order"], bare["other_offers"]) == (None, 0)


def test_brief_results_prefer_an_offer_in_stock(web: FakeWeb, digikey: DigiKey) -> None:
    gone, reel = dk_product()["ProductVariations"][::-1]
    gone["QuantityAvailableforPackageType"] = 0
    web.on(DK_KEYWORD_PATH, dk_keyword(dk_product(ProductVariations=[gone, reel]), total=1))
    (part,) = _search(digikey, "reg1117", offers=False)["parts"]
    assert part["smallest_order"]["quantity"] == 2500


def test_digikeys_own_count_decides(web: FakeWeb, config: Config, connect: Connect) -> None:
    config.state_dir.mkdir(parents=True)
    now = Clock().now()
    calls = {"calls": [now - 3600] * 1000}
    (config.state_dir / "digikey_calls.json").write_text(json.dumps(calls), encoding="utf-8")

    def with_left(left: int) -> Response:
        reply = dk_keyword(dk_product(), total=1)
        limits = {"x-ratelimit-limit": "1000", "x-ratelimit-remaining": str(left)}
        return Response(200, limits, reply.body)

    web.on(DK_KEYWORD_PATH, with_left(579), with_left(60), dk_error(429, "Daily Ratelimit"))
    digikey = connect(config, "digikey", (Effect.READ,))
    assert _search(digikey, "reg1117")["notes"] == []
    assert "60 of DigiKey's 1000 calls a day are left" in _search(digikey, "reg1117")["notes"][0]
    assert _search(digikey, "reg1117")["error"]["code"] == "daily_quota"


def test_the_wait_says_how_many_calls_become_free(tmp_path: Path, clock: Clock) -> None:
    limiter = RateLimiter(tmp_path / "calls.json", Limits(100, 3), now=clock.now, sleep=clock.sleep)
    for pause in (0, 60, 7200):
        clock.time += pause
        limiter.acquire()
    assert limiter.left() == (0, 3)
    with pytest.raises(SupplierError, match="2 in the first hour") as failure:
        limiter.acquire()
    assert failure.value.retry_after_s == 86400 - 7260


def test_told_count_expires_after_a_day_or_after_a_block(tmp_path: Path, clock: Clock) -> None:
    limiter = RateLimiter(
        tmp_path / "calls.json", Limits(120, 1000, stated=True), now=clock.now, sleep=clock.sleep
    )
    limiter.told(0, 1000)
    assert limiter.left() == (0, 1000)
    clock.time += 86401
    assert limiter.left() == (1000, 1000)
    limiter.told(0, 1000)
    limiter.block(3600)
    assert limiter.left() == (0, 1000)
    clock.time += 3601
    assert limiter.left() == (1000, 1000)
    limiter.told(999, 1000)
    assert limiter.left() == (999, 1000)
