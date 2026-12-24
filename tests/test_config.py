"""
Credentials and the config file.
"""

import dataclasses
from pathlib import Path

import pytest

from cuttape.config import Config, load_config
from cuttape.errors import Code, ConfigError, SupplierError
from fakes import CLIENT_ID


def test_credential_from_file_or_environment(config: Config) -> None:
    assert config.credential("digikey_client_id") == CLIENT_ID
    other = dataclasses.replace(config, environ={"CUTTAPE_DIGIKEY_CLIENT_ID": "from-env"})
    assert other.credential("digikey_client_id") == "from-env"


def test_credential_file_others_can_read_is_refused(config: Config) -> None:
    (config.config_dir / "digikey_client_id").chmod(0o644)
    with pytest.raises(SupplierError, match="chmod 600") as failure:
        config.credential("digikey_client_id")
    assert failure.value.code is Code.NOT_CONFIGURED


def test_malformed_credential_is_not_quoted(config: Config) -> None:
    (config.config_dir / "digikey_client_id").write_text("one\ntwo\n", encoding="utf-8")
    with pytest.raises(SupplierError) as failure:
        config.credential("digikey_client_id")
    assert "two" not in failure.value.message


def test_config_file(tmp_path: Path) -> None:
    assert load_config(tmp_path, tmp_path).digikey.currency == "USD"
    path = tmp_path / "config.toml"
    path.write_text(
        '[digikey]\nsite = "DE"\n[orders]\nallow = true\nmax_total = 200\ncurrency = "EUR"\n',
        encoding="utf-8",
    )
    loaded = load_config(tmp_path, tmp_path)
    assert (loaded.digikey.site, loaded.digikey.language) == ("DE", "en")
    assert (loaded.orders.allow, loaded.orders.max_total, loaded.orders.currency) == (
        True,
        200,
        "EUR",
    )


def test_supplier_choice(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.delenv("CUTTAPE_SUPPLIERS", raising=False)
    path = tmp_path / "config.toml"
    path.write_text('suppliers = ["mouser", "digikey"]\ndisabled = ["lcsc"]\n', encoding="utf-8")
    config = load_config(tmp_path, tmp_path)
    assert config.ranked
    assert not load_config(tmp_path / "none", tmp_path).ranked
    assert (config.suppliers, config.disabled, config.only) == (
        ("mouser", "digikey"),
        ("lcsc",),
        False,
    )
    monkeypatch.setenv("CUTTAPE_SUPPLIERS", "digikey, mouser")
    config = load_config(tmp_path, tmp_path)
    assert (config.suppliers, config.disabled, config.only) == (
        ("digikey", "mouser"),
        ("lcsc",),
        True,
    )


def test_another_config_directory(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    (tmp_path / "config.toml").write_text('disabled = ["lcsc"]\n', encoding="utf-8")
    monkeypatch.setenv("CUTTAPE_CONFIG_DIR", str(tmp_path))
    config = load_config(state_dir=tmp_path)
    assert (config.config_dir, config.disabled) == (tmp_path, ("lcsc",))
    monkeypatch.setenv("CUTTAPE_CONFIG_DIR", str(tmp_path / "typo"))
    with pytest.raises(ConfigError, match="CUTTAPE_CONFIG_DIR names no directory"):
        load_config(state_dir=tmp_path)


@pytest.mark.parametrize(
    "content",
    [
        "[digikey",
        "[other]\n",
        "digikey = 1",
        "[digikey]\nacount = '1'",
        "[digikey]\nsite = 1",
        "suppliers = []",
        "disabled = 1",
        "[digikey]\nredirect_uri = 'http://localhost'",
        "[orders]\ncurrency = 'US$'",
        "[orders]\ncurrency = 'EURO'",
        "[orders]\ncurrency = 123",
    ],
)
def test_bad_config_file(tmp_path: Path, content: str) -> None:
    (tmp_path / "config.toml").write_text(content, encoding="utf-8")
    with pytest.raises(ConfigError):
        load_config(tmp_path, tmp_path)
