"""
The command line: exit statuses, JSON, text, and several suppliers at once.
"""

import dataclasses
import io
import json
import os
import shlex
import subprocess
import sys
from collections.abc import Callable
from pathlib import Path
from typing import Any

import pytest

from cuttape import cli
from cuttape.config import Config, OrderSettings
from cuttape.errors import ConfigError
from cuttape.suppliers import Connect, digikey
from cuttape.transport import Response
from fakes import (
    DK_DETAILS_PATH,
    DK_KEYWORD_PATH,
    FakeWeb,
    answer,
    dk_details,
    dk_error,
    dk_keyword,
    dk_link,
    dk_offer,
    dk_product,
)
from test_automationdirect import FILLER
from test_digikey_account import LABEL, list_part, sales_order, user_token
from test_mcmaster import login
from test_mouser import found, product
from test_orders import CART, order

MOUSER = "/search/partnumber"

Run = Callable[..., tuple[int, Any]]


@pytest.fixture
def run(
    connect: Connect,
    config: Config,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> Run:
    """
    Runs a command and returns its exit status and output: a document with --json, else text.
    """

    def call(*argv: str, using: Config = config) -> tuple[int, Any]:
        monkeypatch.setattr(cli, "load_config", lambda: using)
        code = cli.run(argv, connect)
        out = capsys.readouterr().out
        return code, json.loads(out) if "--json" in argv else out

    return call


def test_the_config_says_who_is_asked(web: FakeWeb, run: Run, config: Config) -> None:
    web.on(DK_DETAILS_PATH, dk_details())
    web.on(MOUSER, found(product()))
    code, document = run("part", "REG1117-33", "--json")
    assert (code, document["status"]) == (0, "found")
    assert [r["supplier"] for r in document["results"]] == ["digikey"]
    both = dataclasses.replace(config, suppliers=("mouser", "digikey"))
    _, document = run("part", "REG1117-33", "--json", using=both)
    assert [r["supplier"] for r in document["results"]] == ["mouser", "digikey"]
    _, document = run("part", "REG1117-33", "--from", "mouser", "--json")
    (result,) = document["results"]
    assert result["parts"][0]["offers"][0]["price_breaks"] == [[1, 0.56]]


def test_no_match_suggests_a_search(web: FakeWeb, run: Run) -> None:
    web.on(DK_DETAILS_PATH, dk_error(404, "Not found"))
    web.on(DK_KEYWORD_PATH, dk_keyword(total=None))
    code, document = run("part", "nothing", "--json")
    assert (code, document["status"]) == (1, "no_match")
    assert "Or search by keywords" in document["hint"]
    assert "Not asked: mouser, lcsc, automationdirect." in document["hint"]


def test_all_means_all_that_are_set_up(web: FakeWeb, run: Run, config: Config) -> None:
    (config.config_dir / "lcsc_api_secret").unlink()
    web.on(DK_DETAILS_PATH, dk_details())
    web.on(MOUSER, found(product()))
    web.on("/products/REG1117-33", answer({"message": "Product not found"}, 404))
    code, document = run("part", "REG1117-33", "--from", "all", "--json")
    assert code == 0
    names = ["digikey", "mouser", "automationdirect"]
    assert [r["supplier"] for r in document["results"]] == names


def test_a_default_supplier_without_search_is_left_out(
    web: FakeWeb, run: Run, config: Config
) -> None:
    web.on("/search/keyword", found(product()))
    chosen = dataclasses.replace(config, suppliers=("automationdirect", "mouser"))
    code, document = run("search", "reg1117", "--json", using=chosen)
    assert (code, [r["supplier"] for r in document["results"]]) == (0, ["mouser"])
    alone = dataclasses.replace(config, suppliers=("automationdirect",))
    code, out = run("search", "reg1117", using=alone)
    assert code == 3
    assert "AutomationDirect has no search here" in out


def test_all_asks_the_preferred_first_and_none_that_is_off(
    web: FakeWeb, run: Run, config: Config
) -> None:
    web.on(MOUSER, found())
    web.on("/products/x-1", answer({"message": "Product not found"}, 404))
    chosen = dataclasses.replace(
        config,
        suppliers=("automationdirect", "digikey"),
        disabled=("digikey", "lcsc", "mcmaster"),
    )
    _, document = run("part", "x-1", "--from", "all", "--json", using=chosen)
    assert [r["supplier"] for r in document["results"]] == ["automationdirect", "mouser"]
    _, document = run("part", "x-1", "--json", using=chosen)
    assert [r["supplier"] for r in document["results"]] == ["automationdirect"]
    assert "Not asked: mouser." in document["hint"]


@pytest.mark.parametrize(
    "command",
    [
        "part x-1 --from digikey,mouser",
        "cart new A=1 --from mouser",
        "order place C --from mouser --shipping 1 --payment 1 --confirm 0",
    ],
)
def test_a_supplier_that_is_off_is_not_contacted(
    web: FakeWeb, run: Run, config: Config, command: str
) -> None:
    allow = OrderSettings(allow=True)
    off = dataclasses.replace(config, orders=allow, suppliers=("mouser",), disabled=("mouser",))
    assert run(*command.split(), using=off)[0] == 2
    # With none named, there is none to ask.
    assert run("part", "x-1", using=off)[0] == 2
    only = dataclasses.replace(config, orders=allow, only=True)
    assert run(*command.split(), using=only)[0] == 2
    assert web.requests == []
    assert "mouser (Mouser): turned off" in run("suppliers", using=only)[1]


def test_an_ambiguous_number_names_the_choices(web: FakeWeb, run: Run) -> None:
    other = dk_product(
        ProductUrl="https://x.example/2",
        ProductVariations=[dk_offer("9-ND", 1)],
        Manufacturer={"Name": "Other Co"},
    )
    web.on(DK_DETAILS_PATH, dk_error(404, "Duplicate Products found"))
    web.on(DK_KEYWORD_PATH, dk_keyword(dk_product(), other))
    code, out = run("files", "REG1117-33")
    assert code == 3
    assert "Use one of their own numbers: 497-1-1-ND (Example Semi), 9-ND (Other Co)" in out


def test_part_of_one_manufacturer(web: FakeWeb, run: Run) -> None:
    web.on(MOUSER, found(product(), product(Manufacturer="Other Co")))
    unbranded = {**FILLER, "sku": "REG1117-33", "part_number": "REG1117-33", "brand": ""}
    web.on("/products/REG1117-33", answer(unbranded))
    asked = ("part", "REG1117-33", "--from", "mouser,automationdirect", "--json", "--manufacturer")
    code, document = run(*asked, "example")
    mouser, other = document["results"]
    assert (code, mouser["total_matches"]) == (0, 1)
    assert [p["manufacturer"] for p in mouser["parts"]] == ["Example Semi"]
    assert mouser["notes"] == ['Not by "example", so left out: the parts of Other Co.']
    assert len(other["parts"]) == 1
    assert "The manufacturer is not stated" in other["notes"][-1]
    code, document = run("part", "REG1117-33", "--from", "mouser", "--json", "--manufacturer", "x")
    assert (code, document["results"][0]["parts"]) == (1, [])
    assert "but these: Example Semi, Other Co. If one of them" in document["hint"]
    assert "keywords" not in document["hint"]
    assert "Example Semi, Other Co" in document["results"][0]["notes"][0]


def test_one_failure_keeps_the_other_answers(web: FakeWeb, run: Run) -> None:
    web.on(DK_DETAILS_PATH, answer({}, 500))
    web.on(MOUSER, found(product()))
    code, document = run("part", "REG1117-33", "--from", "digikey,mouser", "--json")
    assert (code, document["status"]) == (4, "partial")
    failed, answered = document["results"]
    assert failed["error"]["code"] == "unavailable"
    assert "parts" not in failed
    assert answered["parts"]


def test_a_supplier_without_search_says_who_has_it(run: Run) -> None:
    code, out = run("search", "bolt", "--from", "mcmaster")
    assert code == 3
    assert "McMaster-Carr has no search here. These have: digikey, mouser, lcsc" in out


@pytest.mark.parametrize(
    ("limit", "total", "note"),
    [
        ("1", 6463, "Only 1 of 6463 matches are shown. Add words"),
        ("1", 2, "Raise the limit to 2"),
        ("2", 2, None),
    ],
)
def test_search_says_when_matches_are_left_out(
    web: FakeWeb, run: Run, limit: str, total: int, note: str | None
) -> None:
    described = {"Description": {"ProductDescription": "Linear Voltage Regulator"}}
    products = [dk_product(**described, ManufacturerProductNumber=n) for n in ("A", "B")]
    web.on(DK_KEYWORD_PATH, dk_keyword(*products, total=total))
    _, document = run("search", "regulator", "--limit", limit, "--json")
    notes = document["results"][0]["notes"]
    assert (note in notes[0]) if note else notes == []


@pytest.mark.parametrize(
    ("query", "missing"),
    [
        ("timing pulleys reg", '"timing", "pulleys".'),
        ("61806", '"61806".'),
        # Spelled otherwise, a plural, and the supplier's own number.
        ("0.1uF CAPACITORS x7r", None),
        ("switches batteries", None),
        ("capacitor with x7r", None),
        # A value inside a longer one is another value.
        ("1uF 6V 50V 0603", '"1uF", "6V".'),
        ("10kohm 100 ohm", '"100".'),
        ("296-18066-2-ND", None),
    ],
)
def test_search_says_which_words_nothing_shown_has(
    web: FakeWeb, run: Run, query: str, missing: str | None
) -> None:
    shown = dk_product(
        Description={
            "ProductDescription": "0.1 \N{MICRO SIGN}F Ceramic Capacitor X7R Switch Battery",
            "DetailedDescription": "16V 50 V 10 k\N{OHM SIGN} 10 0603",
        },
        ProductVariations=[dk_offer("296-18066-2-ND", 5)],
    )
    web.on(DK_KEYWORD_PATH, dk_keyword(shown, total=6463))
    (note,) = run("search", query, "--limit", "1", "--json")[1]["results"][0]["notes"]
    if missing:
        assert f"In no number or description shown: {missing}" in note
        assert "Add words" not in note
        assert ("6.00mm" in note) is any(c.isdigit() for c in missing)
    else:
        assert "Add words" in note


def test_related(web: FakeWeb, run: Run) -> None:
    web.on(DK_DETAILS_PATH, dk_details())
    link = dk_link("LM358", "LM-ND", SubstituteType="Similar")
    web.on("/substitutions", answer({"ProductSubstitutes": [link]}), answer({}))
    code, out = run("related", "REG1117-33")
    assert code == 0
    assert "substitutes of 497-1-1-ND: 1\n  LM358  onsemi  (Similar)" in out
    assert "stock 50, from 0.26" in out
    code, out = run("related", "REG1117-33")
    assert (code, "none listed" in out) == (1, True)


def test_parameters_are_shown_when_asked_for(web: FakeWeb, run: Run) -> None:
    shaped = dk_product(Parameters=[{"ParameterText": "Shape", "ValueText": "Diametric"}])
    web.on(DK_KEYWORD_PATH, dk_keyword(shaped, total=1))
    (result,) = run("search", "diametric", "--json")[1]["results"]
    assert "parameters" not in result["parts"][0]
    # The word is only in the parameters, so it is no loose match.
    assert result["notes"] == []
    assert "    Shape: Diametric\n" in run("search", "diametric", "--parameters")[1]
    web.on(DK_DETAILS_PATH, dk_details(shaped))
    assert "    Shape: Diametric\n" in run("part", "REG1117-33")[1]


def test_filtered_pages_do_not_claim_to_be_complete(web: FakeWeb, run: Run) -> None:
    # The filter is not documented to cover exact matches.
    sold_out = [
        dk_product(ProductUrl=f"https://x.example/{n}", ProductVariations=[dk_offer("1-ND", 0)])
        for n in range(2)
    ]
    argv = ("search", "reg1117", "--in-stock", "--limit", "2")
    web.on(DK_KEYWORD_PATH, dk_keyword(dk_product(), sold_out[0], total=None))
    assert "There can be more matches in stock" in run(*argv)[1]
    web.on(DK_KEYWORD_PATH, dk_keyword(*sold_out, total=None))
    assert "None of the first matches is in stock" in run(*argv)[1]


def test_empty_searches_say_what_to_try(web: FakeWeb, run: Run) -> None:
    web.on(DK_KEYWORD_PATH, dk_keyword(total=None))
    tip = run("search", "GT2 belt 400mm")[1]
    assert "ewer words" in tip
    assert "6.00mm" in tip
    out = run("search", "TPHR6503PL1,LQ", "--in-stock")[1]
    assert "without the in-stock filter" in out
    assert "fewer words" not in out


def test_an_unknown_total_is_not_made_up(web: FakeWeb, run: Run) -> None:
    web.on(DK_KEYWORD_PATH, dk_keyword(dk_product(), total=None))
    out = run("search", "reg1117", "--limit", "1")[1]
    assert "DigiKey: first 1 matches" in out
    assert "Only the first 1 matches are shown" in out


def test_missing_key_is_named(run: Run, config: Config, tmp_path: Path) -> None:
    empty = dataclasses.replace(config, config_dir=tmp_path / "none")
    code, document = run("search", "x", "--json", using=empty)
    error = document["results"][0]["error"]
    assert (code, error["code"]) == (3, "not_configured")
    assert "CUTTAPE_DIGIKEY_CLIENT_ID" in error["message"]


def test_unusable_state_directory_is_a_failure(run: Run, config: Config, tmp_path: Path) -> None:
    (tmp_path / "file").write_text("", encoding="utf-8")
    broken = dataclasses.replace(config, state_dir=tmp_path / "file")
    code, document = run("part", "REG1117-33", "--json", using=broken)
    assert (code, document["results"][0]["error"]["code"]) == (3, "local_state")


def test_text(web: FakeWeb, run: Run) -> None:
    bare = {
        "ManufacturerProductNumber": "REG1117-33",
        "ProductVariations": [dk_offer("1-ND", None)],
    }
    burst = dk_error(429, "BurstLimit exceeded", {"retry-after": "45"})
    web.on(DK_DETAILS_PATH, dk_details(bare), burst)
    code, out = run("part", "REG1117-33")
    assert code == 0
    assert "stock unknown, lead time unknown, lifecycle unknown" in out
    assert "price unknown" in out
    code, out = run("part", "REG1117-33")
    assert code == 3
    assert "DigiKey: failed, rate_limited" in out
    assert "try again in 45 s" in out


def test_text_has_the_notes_of_a_part(web: FakeWeb, run: Run) -> None:
    web.on(MOUSER, found(product(RestrictionMessage="Not sold in your region.")))
    _, out = run("part", "REG1117-33", "--from", "mouser")
    assert "    note: Not sold in your region.\n" in out


def test_text_of_a_part_with_nothing_stated(web: FakeWeb, run: Run) -> None:
    web.on(DK_KEYWORD_PATH, dk_keyword({}, total=1))
    code, out = run("search", "x")
    assert code == 0
    assert "\n  unknown\n    unknown\n" in out


def test_files_and_download(
    web: FakeWeb, run: Run, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    web.on(DK_DETAILS_PATH, dk_details(dk_product(PhotoUrl="https://x.example/p.png")))
    contents = {"pdf": b"%PDF-1.7", "png": b"<html>robot check"}
    monkeypatch.setattr(
        digikey, "fetch_public", lambda url: Response(200, {}, contents[url.rsplit(".", 1)[1]])
    )
    assert "datasheet  https://example.com/reg1117.pdf" in run("files", "REG1117-33")[1]
    argv = ("download", "REG1117-33", "--directory", str(tmp_path), "--json")
    code, document = run(*argv)
    assert (code, document["status"]) == (4, "partial")
    sheet, photo = document["files"]
    assert Path(sheet["path"]).read_bytes() == b"%PDF-1.7"
    assert photo["error"]["code"] == "forbidden"
    code, document = run(*argv, "--kind", "datasheet")
    assert (code, document["files"][0]["error"]["code"]) == (3, "local_state")
    assert run(*argv, "--kind", "datasheet", "--replace")[0] == 0
    code, document = run(*argv, "--kind", "cad")
    assert (code, document["error"]["code"]) == (3, "not_found")


def test_cart(web: FakeWeb, run: Run) -> None:
    line = {"MouserPartNumber": "511-A", "Quantity": 10, "UnitPrice": 0.5, "ExtendedPrice": 5.0}
    cart = {"CartKey": "key-1", "CurrencyCode": "USD", "MerchandiseTotal": 5.0}
    web.on("/cart/items/insert", answer({**cart, "CartItems": [line]}))
    code, out = run("cart", "new", "511-A=10", "--from", "mouser")
    assert code == 0
    assert "cart key-1, total 5.00 USD" in out
    assert "10 x 511-A at 0.5 = 5.00 USD" in out
    assert "next: cuttape order choices key-1 --from mouser" in out
    refused = {**line, "Errors": [{"Message": "Not available"}]}
    web.on("/api/v1/cart", answer({**cart, "CartItems": [refused]}))
    code, out = run("cart", "show", "key-1", "--from", "mouser")
    assert code == 4
    assert "problem: Not available" in out


def test_order_from_preview_to_place(web: FakeWeb, run: Run, config: Config) -> None:
    using = dataclasses.replace(config, orders=OrderSettings(allow=True))
    web.on("/api/v1/cart", answer(CART))
    web.on("/api/v1/order", order(), order(), order(OrderID="777"))
    argv = ["order", "preview", "key-1", "--from", "mouser", "--shipping", "3", "--payment", "5:1"]
    code, out = run(*argv, using=using)
    assert code == 0
    assert "Nothing has been ordered" in out
    assert "TOTAL: 13.39 USD" in out
    assert "Once the user has approved" in out
    command = shlex.split(out.splitlines()[-1])
    assert command[:3] == ["cuttape", "order", "place"]
    code, out = run(*command[1:], using=using)
    assert code == 0
    assert "order 777: Submitted, total 13.39 USD" in out


def test_ascii_output_does_not_fail(tmp_path: Path) -> None:
    code = "from cuttape import cli; cli.run = lambda _: print('10 kOhm \u00b11%') or 0; cli.main()"
    done = subprocess.run(
        [sys.executable, "-c", code],
        env={**os.environ, "PYTHONIOENCODING": "ascii", "HOME": str(tmp_path)},
        capture_output=True,
        text=True,
        check=False,
    )
    assert (done.returncode, done.stdout) == (0, "10 kOhm ?1%\n")


def test_a_reader_that_stops_early_is_no_failure(tmp_path: Path) -> None:
    reader, writer = os.pipe()
    os.close(reader)
    try:
        done = subprocess.run(
            [sys.executable, "-c", "from cuttape import cli; cli.main()", "suppliers", "--json"],
            env={**os.environ, "HOME": str(tmp_path)},
            stdout=writer,
            stderr=subprocess.PIPE,
            text=True,
            check=False,
        )
    finally:
        os.close(writer)
    assert (done.returncode, done.stderr) == (0, "")


def test_suppliers(run: Run, config: Config) -> None:
    (config.config_dir / "mouser_order_key").unlink()
    code, document = run("suppliers", "--json")
    entries = {e["name"]: e for e in document["suppliers"]}
    assert code == 0
    assert entries["digikey"]["asked_by_default"]
    assert entries["mouser"]["ready"]
    assert entries["mouser"]["missing_for_orders"] == ["mouser_order_key"]
    assert entries["automationdirect"]["features"] == ["part"]
    assert "needs mcmaster_certificate_password, mcmaster_certificate.pem" in run("suppliers")[1]


def test_a_key_that_others_can_read_is_no_missing_key(
    web: FakeWeb, run: Run, config: Config
) -> None:
    (config.config_dir / "mouser_api_key").chmod(0o644)
    (config.config_dir / "lcsc_api_secret").unlink()
    out = run("suppliers")[1]
    assert "mouser (Mouser): not usable" in out
    assert "problem: other users can access" in out
    # It is asked, so that the reason shows.
    web.on("/products/REG1117-33", answer({"message": "Product not found"}, 404))
    web.on(DK_DETAILS_PATH, dk_details())
    code, out = run("part", "REG1117-33", "--from", "all")
    assert code == 4
    assert "run chmod 600 on it" in out


def test_order_choices_and_status(web: FakeWeb, run: Run) -> None:
    options = {"Shipping": {"Methods": [{"Method": "Ground", "Rate": 7.99, "Code": 3}]}}
    web.on("/order/options/query", answer({"OrderInitialize": options}))
    code, out = run("order", "choices", "key-1", "--from", "mouser")
    assert code == 0
    assert "3  Ground  7.99" in out
    document = run("order", "choices", "key-1", "--from", "mouser", "--json")[1]
    assert document["shipping"] == [{"code": "3", "name": "Ground", "cost": 7.99}]
    web.on("/orderhistory/webOrderNumber", answer({"WebOrderId": 5, "OrderStatusName": "Shipped"}))
    code, out = run("order", "status", "5", "--from", "mouser")
    assert code == 0
    assert "order 5: Shipped" in out


def test_login(web: FakeWeb, run: Run, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(cli.secrets, "token_urlsafe", lambda _: "s")
    monkeypatch.setattr("sys.stdin", io.StringIO("https://localhost/?code=c&state=s\n"))
    terminal = io.StringIO()
    monkeypatch.setattr(terminal, "isatty", lambda: True)
    monkeypatch.setattr("sys.stderr", terminal)
    opened: list[str] = []
    monkeypatch.setattr(cli.webbrowser, "open", lambda address: opened.append(address) or True)
    web.on("/v1/oauth2/token", user_token())
    code, document = run("login", "--json")
    assert (code, document["logged_in"]) == (0, True)
    assert "in the browser window that opened" in terminal.getvalue()
    assert opened[0] in terminal.getvalue()
    assert run("login", "--forget")[1] == "the login on this machine is forgotten\n"


def test_a_digikey_list(web: FakeWeb, run: Run, monkeypatch: pytest.MonkeyPatch) -> None:
    web.on("/v1/oauth2/token", user_token())
    monkeypatch.setattr(cli.secrets, "token_urlsafe", lambda _: "s")
    monkeypatch.setattr("sys.stdin", io.StringIO("https://localhost/?code=c&state=s\n"))
    run("login")
    web.on("/mylists/v1/lists", answer("L-1"))
    unknown = {"RequestedPartNumber": "NOPE", "Quantities": [], "Flags": {"IsMatched": False}}
    web.on(
        "/L-1/parts",
        answer(["u-1"]),
        answer({"PartsList": [list_part(10, 10)]}),
        answer({"PartsList": [unknown]}),
    )
    code, out = run("cart", "new", "REG1117-33=10", "--from", "digikey")
    assert code == 0
    assert "cart L-1, total 5.00 USD" in out
    assert "10 x 497-1-1-ND at 0.5 = 5.00 USD" in out
    assert "next: Check the cart out on the supplier's website." in out
    code, out = run("cart", "show", "L-1", "--from", "digikey")
    assert code == 4
    assert "problem: DigiKey found no such part" in out


def test_barcode_from_a_scanner(web: FakeWeb, run: Run, monkeypatch: pytest.MonkeyPatch) -> None:
    web.on("/v1/oauth2/token", user_token())
    monkeypatch.setattr(cli.secrets, "token_urlsafe", lambda _: "s")
    monkeypatch.setattr("sys.stdin", io.StringIO("https://localhost/?code=c&state=s\n0012\n\n"))
    run("login")
    web.on("/ProductBarcodes/0012", answer({**LABEL, "SalesorderId": 7}))
    code, out = run("barcode", "-")
    assert code == 0
    assert out == "10 x 497-1-1-ND  REG1117-33  Example Semi\n  IC REG\n  order: 7\n"
    code, out = run("barcode", "-")
    assert (code, "no barcode was given" in out) == (3, True)


def test_order_list(web: FakeWeb, run: Run) -> None:
    web.on(
        "/orderstatus/v4/orders",
        answer({"Orders": [{"SalesOrders": [sales_order(7, "2027-01-02")]}]}),
    )
    code, out = run("order", "list", "--from", "digikey", "--days", "9")
    assert code == 0
    assert "order 7 of 2027-01-02: Order shipped, total 12.50 USD\n  10 x 497-1-1-ND" in out
    # Nobody asked for the address.
    assert "Main St" not in out


def test_subscribe(web: FakeWeb, run: Run) -> None:
    web.on("/v1/login", login())
    web.on("/v1/products", answer({"PartNumber": "4936K451"}, 201))
    assert run("subscribe", "4936K451") == (0, "done: 4936K451\n")
    assert web.requests[-1].method == "PUT"


@pytest.mark.parametrize(
    "argv",
    [
        [],
        ["search", " "],
        ["search", "x", "--limit", "51"],
        ["part", "x", "--from", "amazon"],
        ["cart", "new", "A=1"],
        ["cart", "new", "A=1", "--from", "automationdirect"],
        ["order", "place", "key-1", "--from", "mouser", "--shipping", "3", "--payment", "5"],
    ],
)
def test_bad_command_line(argv: list[str]) -> None:
    with pytest.raises(SystemExit) as stop:
        cli.run(argv)
    assert stop.value.code == 2


def test_bad_config(
    run: Run, config: Config, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    unknown = dataclasses.replace(config, suppliers=("amazon",))
    monkeypatch.setattr(cli, "load_config", lambda: unknown)
    assert cli.run(["part", "abc"]) == 2
    assert '"amazon" is no supplier' in capsys.readouterr().err

    def broken() -> Config:
        raise ConfigError("unknown key x")

    monkeypatch.setattr(cli, "load_config", broken)
    assert cli.run(["part", "abc"]) == 2
    assert "unknown key x" in capsys.readouterr().err
