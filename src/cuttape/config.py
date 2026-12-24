"""
Settings and credentials.

Settings come from `~/.config/cuttape/config.toml`, every key of which is optional:

```toml
suppliers = ["digikey", "mouser"]   # asked when a command names none, the preferred first;
                                    # default: DigiKey
disabled = ["lcsc"]                 # not used at all, whatever keys it has

[digikey]
site = "US"
language = "en"
currency = "USD"
redirect_uri = "https://localhost"  # the OAuth callback of your DigiKey app, for `cuttape login`

[orders]
allow = true             # let `cuttape order place` spend money; default: false
max_total = 200          # refuse a larger order, in the order's currency
currency = "USD"         # refuse orders in any other currency (optional)
```

`CUTTAPE_SUPPLIERS=digikey,mouser` in the environment replaces `suppliers` for one run, and turns
all others off. `CUTTAPE_CONFIG_DIR` names another directory for the config and the credentials.
Calls are still counted together with those of the usual one.

The user brings the keys: cuttape has none of its own. Each credential comes from its
environment variable or, without one, from a file beside the config that only its owner can
read.
"""

from __future__ import annotations

import os
import stat
import tomllib
from dataclasses import dataclass, field, fields
from pathlib import Path
from typing import TYPE_CHECKING, Any

from cuttape.errors import Code, ConfigError, SupplierError

if TYPE_CHECKING:
    from collections.abc import Mapping

CONFIG_DIR = Path("~/.config/cuttape")
STATE_DIR = Path("~/.cache/cuttape")
# What must survive the cache being cleared: the marks of ordered carts, and logins.
DATA_DIR = Path("~/.local/share/cuttape")
ONLY_VARIABLE = "CUTTAPE_SUPPLIERS"
DIR_VARIABLE = "CUTTAPE_CONFIG_DIR"


@dataclass(frozen=True)
class DigiKeySettings:
    """
    The `[digikey]` table. The locale decides currency, prices and which parts are sold.
    """

    site: str = "US"
    language: str = "en"
    currency: str = "USD"
    redirect_uri: str = "https://localhost"


@dataclass(frozen=True)
class OrderSettings:
    """
    The `[orders]` table. No order can be placed until the user sets `allow`.
    """

    allow: bool = False
    max_total: float | None = None
    currency: str | None = None


_TABLES = {"digikey": DigiKeySettings, "orders": OrderSettings}


@dataclass(frozen=True)
class Config:
    """
    Where credentials and state are kept, and the settings of the config file.
    """

    config_dir: Path
    state_dir: Path
    digikey: DigiKeySettings = field(default_factory=DigiKeySettings)
    environ: Mapping[str, str] = field(default_factory=lambda: os.environ, repr=False)
    orders: OrderSettings = field(default_factory=OrderSettings)
    # Asked by default, the preferred first.
    suppliers: tuple[str, ...] = ("digikey",)
    # Whether the user set `suppliers`, so that their order says something.
    ranked: bool = False
    disabled: tuple[str, ...] = ()
    # Whether `suppliers` are the only ones to use, for this run.
    only: bool = False
    data_dir: Path = field(default_factory=DATA_DIR.expanduser)

    def credential(self, name: str) -> str:
        """
        The credential `name`, such as `digikey_client_id`.

        Raises `SupplierError` when it is missing or other users can read its file.
        """
        variable = f"CUTTAPE_{name.upper()}"
        if value := self.environ.get(variable, "").strip():
            return value
        path = self.config_dir / name
        try:
            value = path.read_text(encoding="utf-8").strip()
        except FileNotFoundError:
            value = ""
        except (OSError, UnicodeDecodeError) as e:
            raise SupplierError(
                Code.NOT_CONFIGURED, f"cannot read {path}: {type(e).__name__}"
            ) from None
        if not value:
            raise SupplierError(Code.NOT_CONFIGURED, f"no credential in {path} or ${variable}")
        self.private_file(name)
        if not value.isascii() or not value.isprintable() or " " in value:
            raise SupplierError(Code.NOT_CONFIGURED, f"{path} must hold one line with the key")
        return value

    def private_file(self, name: str) -> Path:
        """
        The path of a file in the config directory that only its owner can read.

        Raises `SupplierError` when it is missing or other users can read it.
        """
        path = self.config_dir / name
        try:
            mode = path.stat().st_mode
        except OSError as e:
            raise SupplierError(
                Code.NOT_CONFIGURED, f"cannot read {path}: {type(e).__name__}"
            ) from None
        if mode & (stat.S_IRWXG | stat.S_IRWXO):
            raise SupplierError(
                Code.NOT_CONFIGURED, f"other users can access {path}: run chmod 600 on it"
            )
        return path


def _checked(path: Path, table: str, key: str, value: Any) -> Any:
    """
    A setting of the right type. `max_total` is a number, `allow` is a switch,
    `redirect_uri` is an address, and the others go into HTTP headers.
    """
    name = f"{path}: {table}.{key}"
    if key == "allow":
        if not isinstance(value, bool):
            raise ConfigError(f"{name} must be true or false")
    elif key == "max_total":
        if isinstance(value, bool) or not isinstance(value, int | float) or value <= 0:
            raise ConfigError(f"{name} must be a positive number")
    elif key == "redirect_uri":
        if not isinstance(value, str) or not value.startswith("https://"):
            raise ConfigError(f"{name} must be an https address")
    elif key == "currency":
        if (
            not isinstance(value, str)
            or len(value) != 3  # noqa: PLR2004 - ISO 4217 code
            or not value.isalpha()
            or not value.isascii()
        ):
            raise ConfigError(f"{name} must be a 3-letter currency code")
    elif not isinstance(value, str) or not value.isalnum() or not value.isascii():
        raise ConfigError(f"{name} must be a string of letters and digits")
    return value


def _names(path: Path, key: str, value: Any) -> tuple[str, ...]:
    if not isinstance(value, list) or not all(isinstance(name, str) for name in value):
        raise ConfigError(f"{path}: {key} must be a list of names")
    return tuple(dict.fromkeys(value))


def _config_dir(environ: Mapping[str, str]) -> Path:
    if not (named := environ.get(DIR_VARIABLE, "").strip()):
        return CONFIG_DIR.expanduser()
    directory = Path(named).expanduser()
    if not directory.is_dir():
        # Else a typo would look like missing keys.
        raise ConfigError(f"{DIR_VARIABLE} names no directory: {directory}")
    return directory


def load_config(
    config_dir: Path | None = None,
    state_dir: Path = STATE_DIR,
    *,
    environ: Mapping[str, str] | None = None,
    data_dir: Path | None = None,
) -> Config:
    """
    Read the settings, from the directory the user chose if none is given. A missing file
    gives the defaults.

    Raises `ConfigError` for invalid TOML, an unknown key, a value of the wrong type or a
    chosen directory that does not exist.
    """
    env = os.environ if environ is None else environ
    config_dir = config_dir.expanduser() if config_dir else _config_dir(env)
    state_dir = state_dir.expanduser()
    path = config_dir / "config.toml"
    try:
        document = tomllib.loads(path.read_text(encoding="utf-8"))
    except FileNotFoundError:
        document = {}
    except (OSError, UnicodeDecodeError, tomllib.TOMLDecodeError) as e:
        raise ConfigError(f"cannot read {path}: {e}") from e
    ranked = "suppliers" in document
    suppliers = _names(path, "suppliers", document.pop("suppliers", ["digikey"]))
    if not suppliers:
        raise ConfigError(f"{path}: suppliers must name at least one")
    disabled = _names(path, "disabled", document.pop("disabled", []))
    only = [name.strip() for name in env.get(ONLY_VARIABLE, "").split(",") if name.strip()]
    tables: dict[str, Any] = {}
    for name, kind in _TABLES.items():
        table = document.pop(name, {})
        if not isinstance(table, dict):
            raise ConfigError(f"{path}: {name} must be a table")
        known = {f.name for f in fields(kind)}
        for key, value in table.items():
            if key not in known:
                raise ConfigError(f"{path}: unknown key {name}.{key}")
            _checked(path, name, key, value)
        tables[name] = kind(**table)
    if document:
        raise ConfigError(f"{path}: unknown key {next(iter(document))}")
    return Config(
        config_dir,
        state_dir,
        environ=env,
        suppliers=tuple(dict.fromkeys(only)) or suppliers,
        ranked=ranked or bool(only),
        disabled=disabled,
        only=bool(only),
        data_dir=DATA_DIR.expanduser() if data_dir is None else data_dir,
        **tables,
    )
