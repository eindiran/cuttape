"""
Searches: categories, what happens when nothing fits, the short results, and the calls left.
"""

import json
from pathlib import Path
from typing import Any

import pytest

from cuttape import lookup
from cuttape.config import Config
from cuttape.errors import SupplierError
from cuttape.state import Limits, RateLimiter
from cuttape.suppliers import Connect
from cuttape.suppliers.digikey import DigiKey
from cuttape.transport import Effect, Response
from fakes import DK_KEYWORD_PATH, Clock, FakeWeb, dk_error, dk_keyword, dk_product


def _search(client: Any, keywords: str, **options: Any) -> dict[str, Any]:
    options.setdefault("in_stock", False)
    document = lookup.search([client], keywords, 10, **options)
    return document["results"][0]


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
