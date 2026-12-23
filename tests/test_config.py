"""
Credentials and the config file.
"""

import dataclasses
from pathlib import Path

import pytest

from cuttape.config import Config, load_config
from cuttape.errors import Code, ConfigError, DistributorError
from fakes import CLIENT_ID


def test_credential_from_file_or_environment(config: Config) -> None:
    assert config.credential("digikey_client_id") == CLIENT_ID
    other = dataclasses.replace(config, environ={"CUTTAPE_DIGIKEY_CLIENT_ID": "from-env"})
    assert other.credential("digikey_client_id") == "from-env"


def test_credential_file_others_can_read_is_refused(config: Config) -> None:
    (config.config_dir / "digikey_client_id").chmod(0o644)
    with pytest.raises(DistributorError, match="chmod 600") as failure:
        config.credential("digikey_client_id")
    assert failure.value.code is Code.NOT_CONFIGURED


def test_malformed_credential_is_not_quoted(config: Config) -> None:
    (config.config_dir / "digikey_client_id").write_text("one\ntwo\n", encoding="utf-8")
    with pytest.raises(DistributorError) as failure:
        config.credential("digikey_client_id")
    assert "two" not in failure.value.message


def test_config_file(tmp_path: Path) -> None:
    assert load_config(tmp_path, tmp_path).digikey.currency == "USD"
    path = tmp_path / "config.toml"
    path.write_text('[digikey]\naccount_id = "12"\nsite = "DE"\n', encoding="utf-8")
    settings = load_config(tmp_path, tmp_path).digikey
    assert (settings.account_id, settings.site, settings.language) == ("12", "DE", "en")


@pytest.mark.parametrize(
    "content",
    ["[digikey", "[other]\n", "digikey = 1", "[digikey]\nacount = '1'", "[digikey]\nsite = 1"],
)
def test_bad_config_file(tmp_path: Path, content: str) -> None:
    (tmp_path / "config.toml").write_text(content, encoding="utf-8")
    with pytest.raises(ConfigError):
        load_config(tmp_path, tmp_path)
