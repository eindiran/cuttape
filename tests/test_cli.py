"""
The command line: exit statuses, JSON, text, and several suppliers at once.
"""

import dataclasses
import json
import os
import subprocess
import sys
from collections.abc import Callable
from pathlib import Path
from typing import Any

import pytest

from cuttape import cli
from cuttape.config import Config
from cuttape.errors import ConfigError
from cuttape.suppliers import Connect
from fakes import (
    DK_DETAILS_PATH,
    DK_KEYWORD_PATH,
    FakeWeb,
    dk_details,
    dk_error,
    dk_keyword,
    dk_offer,
    dk_product,
)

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


def test_no_match_suggests_a_search(web: FakeWeb, run: Run) -> None:
    web.on(DK_DETAILS_PATH, dk_error(404, "Not found"))
    web.on(DK_KEYWORD_PATH, dk_keyword(total=None))
    code, document = run("part", "nothing", "--json")
    assert (code, document["status"]) == (1, "no_match")
    assert "Or search by keywords" in document["hint"]
    assert "Not asked" not in document["hint"]


def test_found(web: FakeWeb, run: Run) -> None:
    web.on(DK_DETAILS_PATH, dk_details())
    code, document = run("part", "REG1117-33", "--json")
    assert (code, document["status"]) == (0, "found")
    (result,) = document["results"]
    assert (result["supplier"], result["error"]) == ("digikey", None)
    assert result["parts"][0]["offers"][1]["price_breaks"] == [[1, 0.55], [10, 0.482]]


def test_a_supplier_that_is_off_is_not_contacted(web: FakeWeb, run: Run, config: Config) -> None:
    off = dataclasses.replace(config, disabled=("digikey",))
    assert run("part", "x-1", "--from", "digikey", using=off)[0] == 2
    # With none named, there is none to ask.
    assert run("part", "x-1", using=off)[0] == 2
    assert web.requests == []
    assert "digikey (DigiKey): turned off" in run("suppliers", using=off)[1]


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
    assert "M3X0.5" in tip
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


def test_text_of_a_part_with_nothing_stated(web: FakeWeb, run: Run) -> None:
    web.on(DK_KEYWORD_PATH, dk_keyword({}, total=1))
    code, out = run("search", "x")
    assert code == 0
    assert "\n  unknown\n    unknown\n" in out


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
    (config.config_dir / "digikey_client_secret").unlink()
    code, document = run("suppliers", "--json")
    entries = {e["name"]: e for e in document["suppliers"]}
    assert code == 0
    assert entries["digikey"]["asked_by_default"]
    assert not entries["digikey"]["ready"]
    assert "needs digikey_client_secret" in run("suppliers")[1]


def test_a_key_that_others_can_read_is_no_missing_key(run: Run, config: Config) -> None:
    (config.config_dir / "digikey_client_id").chmod(0o644)
    out = run("suppliers")[1]
    assert "digikey (DigiKey): not usable" in out
    assert "problem: other users can access" in out
    # It is asked, so that the reason shows.
    code, out = run("part", "REG1117-33", "--from", "all")
    assert code == 3
    assert "run chmod 600 on it" in out


@pytest.mark.parametrize(
    "argv",
    [
        [],
        ["search", " "],
        ["search", "x", "--limit", "51"],
        ["part", "x", "--from", "amazon"],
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
