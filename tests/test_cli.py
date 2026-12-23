"""
The command line: exit statuses, JSON and text.
"""

import dataclasses
import json
from collections.abc import Callable
from pathlib import Path
from typing import Any

import pytest

from cuttape import cli
from cuttape.config import Config
from cuttape.errors import ConfigError
from fakes import (
    DK_DETAILS_PATH,
    DK_KEYWORD_PATH,
    FakeWeb,
    answer,
    dk_details,
    dk_error,
    dk_keyword,
)

Run = Callable[..., tuple[int, dict[str, Any]]]


@pytest.fixture
def run(
    build: Callable[[Config], Any],
    config: Config,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> Run:
    def call(*argv: str, using: Config = config) -> tuple[int, dict[str, Any]]:
        monkeypatch.setattr(cli, "load_config", lambda: using)
        code = cli.run([*argv, "--json"], build)
        return code, json.loads(capsys.readouterr().out)

    return call


def test_found(web: FakeWeb, run: Run) -> None:
    web.on(DK_DETAILS_PATH, dk_details())
    code, document = run("part", "REG1117-33")
    assert (code, document["status"], document["error"]) == (0, "found", None)
    assert document["parts"][0]["stock"] == 12321
    assert document["retrieved_at"] == "2027-01-15T08:00:00Z"


def test_no_match(web: FakeWeb, run: Run) -> None:
    web.on(DK_KEYWORD_PATH, dk_keyword())
    code, document = run("search", "nothing")
    assert (code, document["status"], document["parts"]) == (1, "no_match", [])


def test_failure_is_not_an_empty_result(web: FakeWeb, run: Run) -> None:
    web.on(DK_DETAILS_PATH, answer({}, 500))
    code, document = run("part", "REG1117-33")
    assert (code, document["status"], document["error"]["code"]) == (3, "failed", "unavailable")
    assert "parts" not in document


def test_missing_key_is_named(run: Run, config: Config, tmp_path: Path) -> None:
    empty = dataclasses.replace(config, config_dir=tmp_path / "none")
    code, document = run("search", "x", using=empty)
    assert (code, document["error"]["code"]) == (3, "not_configured")
    assert "CUTTAPE_DIGIKEY_CLIENT_ID" in document["error"]["message"]


def test_unusable_state_directory_is_a_failure(run: Run, config: Config, tmp_path: Path) -> None:
    (tmp_path / "file").write_text("", encoding="utf-8")
    broken = dataclasses.replace(config, state_dir=tmp_path / "file")
    code, document = run("part", "REG1117-33", using=broken)
    assert (code, document["error"]["code"]) == (3, "local_state")


def test_text(
    web: FakeWeb,
    build: Callable[[Config], Any],
    config: Config,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    monkeypatch.setattr(cli, "load_config", lambda: config)
    bare = {"ManufacturerProductNumber": "REG1117-33", "ProductVariations": [{}]}
    burst = dk_error(429, "BurstLimit exceeded", {"retry-after": "45"})
    web.on(DK_DETAILS_PATH, dk_details(bare), burst)
    assert cli.run(["part", "REG1117-33"], build) == 0
    out = capsys.readouterr().out
    assert "stock unknown, lead time unknown, lifecycle unknown" in out
    assert "price unknown" in out
    assert cli.run(["part", "REG1117-33"], build) == 3
    out = capsys.readouterr().out
    assert "failed, rate_limited" in out
    assert "try again in 45 s" in out


@pytest.mark.parametrize("argv", [[], ["search", " "], ["search", "x", "--limit", "51"]])
def test_bad_command_line(argv: list[str]) -> None:
    with pytest.raises(SystemExit) as stop:
        cli.run(argv)
    assert stop.value.code == 2


def test_bad_config(monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]) -> None:
    def broken() -> Config:
        raise ConfigError("unknown key x")

    monkeypatch.setattr(cli, "load_config", broken)
    assert cli.run(["part", "abc"]) == 2
    assert "unknown key x" in capsys.readouterr().err
