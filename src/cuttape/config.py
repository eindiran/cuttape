"""
Settings and credentials.

Settings come from `~/.config/cuttape/config.toml`, every key of which is optional:

```toml
[digikey]
account_id = "1234567"   # only if DigiKey refuses product details without it
site = "US"
language = "en"
currency = "USD"
```

Each credential comes from its environment variable or, without one, from a file beside
the config that only its owner can read.
"""

from __future__ import annotations

import os
import stat
import tomllib
from dataclasses import dataclass, field
from pathlib import Path
from typing import TYPE_CHECKING

from cuttape.errors import Code, ConfigError, DistributorError

if TYPE_CHECKING:
    from collections.abc import Mapping

CONFIG_DIR = Path("~/.config/cuttape")
STATE_DIR = Path("~/.cache/cuttape")
_DIGIKEY_KEYS = ("account_id", "site", "language", "currency")


@dataclass(frozen=True)
class DigiKeySettings:
    """
    The `[digikey]` table. The locale decides currency, prices and which parts are sold.
    """

    account_id: str | None = None
    site: str = "US"
    language: str = "en"
    currency: str = "USD"


@dataclass(frozen=True)
class Config:
    """
    Where credentials and state are kept, and the settings of the config file.
    """

    config_dir: Path
    state_dir: Path
    digikey: DigiKeySettings = field(default_factory=DigiKeySettings)
    environ: Mapping[str, str] = field(default_factory=lambda: os.environ, repr=False)

    def credential(self, name: str) -> str:
        """
        The credential `name`, such as `digikey_client_id`.

        Raises `DistributorError` when it is missing or other users can read its file.
        """
        variable = f"CUTTAPE_{name.upper()}"
        if value := self.environ.get(variable, "").strip():
            return value
        path = self.config_dir / name
        try:
            mode = path.stat().st_mode
            value = path.read_text(encoding="utf-8").strip()
        except FileNotFoundError:
            value, mode = "", 0
        except (OSError, UnicodeDecodeError) as e:
            raise DistributorError(
                Code.NOT_CONFIGURED, f"cannot read {path}: {type(e).__name__}"
            ) from None
        if not value:
            raise DistributorError(Code.NOT_CONFIGURED, f"no credential in {path} or ${variable}")
        if mode & (stat.S_IRWXG | stat.S_IRWXO):
            raise DistributorError(
                Code.NOT_CONFIGURED, f"other users can access {path}: run chmod 600 on it"
            )
        if not value.isascii() or not value.isprintable() or " " in value:
            raise DistributorError(Code.NOT_CONFIGURED, f"{path} must hold one line with the key")
        return value


def load_config(config_dir: Path = CONFIG_DIR, state_dir: Path = STATE_DIR) -> Config:
    """
    Read the settings. A missing file gives the defaults.

    Raises `ConfigError` for invalid TOML, an unknown key or a value that is not a string.
    """
    config_dir, state_dir = config_dir.expanduser(), state_dir.expanduser()
    path = config_dir / "config.toml"
    try:
        document = tomllib.loads(path.read_text(encoding="utf-8"))
    except FileNotFoundError:
        document = {}
    except (OSError, UnicodeDecodeError, tomllib.TOMLDecodeError) as e:
        raise ConfigError(f"cannot read {path}: {e}") from e
    table = document.pop("digikey", {})
    if document:
        raise ConfigError(f"{path}: unknown key {next(iter(document))}")
    if not isinstance(table, dict):
        raise ConfigError(f"{path}: digikey must be a table")
    for key, value in table.items():
        if key not in _DIGIKEY_KEYS:
            raise ConfigError(f"{path}: unknown key digikey.{key}")
        if not isinstance(value, str) or not value.isalnum() or not value.isascii():
            raise ConfigError(f"{path}: digikey.{key} must be a string of letters and digits")
    return Config(config_dir, state_dir, DigiKeySettings(**table))
