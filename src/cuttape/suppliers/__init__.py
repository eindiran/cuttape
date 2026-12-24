"""
The suppliers cuttape knows. Each module has one client class, which offers those features of
`base` that the supplier has.
"""

from __future__ import annotations

from dataclasses import dataclass
from typing import TYPE_CHECKING, Any

from cuttape.config import ONLY_VARIABLE
from cuttape.errors import Code, ConfigError, SupplierError
from cuttape.state import Limits, RateLimiter
from cuttape.suppliers import automationdirect, base, digikey, lcsc, mcmaster, mouser
from cuttape.transport import Effect, Transport, urllib_send

if TYPE_CHECKING:
    from collections.abc import Callable, Collection, Sequence

    from cuttape.config import Config

# What a feature is called for users, and the protocol that has it.
FEATURES: dict[str, type] = {
    "search": base.Searches,
    "categories": base.HasCategories,
    "part": base.LooksUp,
    "files": base.HasFiles,
    "related": base.HasRelated,
    "subscriptions": base.HasSubscriptions,
    "cart": base.HasCart,
    "orders": base.TakesOrders,
    "order status": base.ShowsOrders,
    "order list": base.ListsOrders,
    "barcodes": base.ReadsBarcodes,
    "login": base.HasLogin,
}


@dataclass(frozen=True)
class Entry:
    """
    One supplier: its client class, limits, and the credentials a lookup needs.
    """

    client: Any
    limits: Limits
    lookup_credentials: tuple[str, ...]
    # Further ones, for carts and orders.
    more_credentials: tuple[str, ...] = ()
    # Why its answers cannot be added up to an order of loose parts, if they cannot.
    not_planned: str = ""


SUPPLIERS: dict[str, Entry] = {
    digikey.NAME: Entry(
        digikey.DigiKey, digikey.LIMITS, ("digikey_client_id", "digikey_client_secret")
    ),
    mouser.NAME: Entry(mouser.Mouser, mouser.LIMITS, ("mouser_api_key",), ("mouser_order_key",)),
    lcsc.NAME: Entry(lcsc.Lcsc, lcsc.LIMITS, ("lcsc_api_key", "lcsc_api_secret")),
    mcmaster.NAME: Entry(
        mcmaster.McMaster,
        mcmaster.LIMITS,
        (
            "mcmaster_username",
            "mcmaster_password",
            "mcmaster_certificate_password",
            "mcmaster_certificate.pem",
        ),
        not_planned="McMaster-Carr's prices can be for packs, and its stock is not stated",
    ),
    automationdirect.NAME: Entry(
        automationdirect.AutomationDirect,
        automationdirect.LIMITS,
        (),
        not_planned="AutomationDirect's prices can be for packs, and its stock is not counted",
    ),
}

# Makes the client of a supplier that may have certain effects.
type Connect = Callable[[Config, str, Collection[Effect]], Any]


def connect(config: Config, name: str, allow: Collection[Effect] = (Effect.READ,)) -> Any:
    """
    The client of a supplier. A missing credential shows only when it is used.
    """
    entry = SUPPLIERS[name]
    send = mcmaster.CertificateSend(config) if name == mcmaster.NAME else urllib_send
    limiter = RateLimiter(config.state_dir / f"{name}_calls.json", entry.limits)
    return entry.client(config, Transport(limiter, send, allow=allow))


def known(names: Sequence[str]) -> list[str]:
    """
    `names` without repetitions. Raises `ConfigError` for one that is no supplier.
    """
    for name in names:
        if name not in SUPPLIERS:
            raise ConfigError(f'"{name}" is no supplier: choose from {", ".join(SUPPLIERS)}')
    return list(dict.fromkeys(names))


def enabled(config: Config) -> list[str]:
    """
    The suppliers the user has not turned off, the preferred first.

    Raises `ConfigError` for a setting with a name that is no supplier.
    """
    preferred, disabled = known(config.suppliers), known(config.disabled)
    names = preferred if config.only else dict.fromkeys([*preferred, *SUPPLIERS])
    return [name for name in names if name not in disabled]


def default(config: Config) -> list[str]:
    """
    The suppliers to ask when none is named, the preferred first. Raises `ConfigError` when
    all of them are turned off.
    """
    if names := [name for name in enabled(config) if name in config.suppliers]:
        return names
    source = ONLY_VARIABLE if config.only else "`suppliers` in the config"
    raise ConfigError(f"{source} names only suppliers that `disabled` turns off")


def allowed(config: Config, names: Sequence[str]) -> list[str]:
    """
    `names`. Raises `ConfigError` for one that the user has turned off.
    """
    on = enabled(config)
    for name in names:
        if name in config.disabled:
            raise ConfigError(f"{name} is turned off: `disabled` in the config names it")
        if name not in on:
            raise ConfigError(f"{name} is turned off: {ONLY_VARIABLE} does not name it")
    return list(names)


def need(client: Any, feature: str) -> Any:
    """
    `client` itself. Raises `SupplierError` when it lacks the feature.
    """
    if isinstance(client, FEATURES[feature]):
        return client
    raise SupplierError(
        Code.UNSUPPORTED,
        f"{client.label} has no {feature} here. These have: {', '.join(having(feature))}",
    )


def having(feature: str) -> list[str]:
    """
    The suppliers with a feature.
    """
    return [n for n, e in SUPPLIERS.items() if issubclass(e.client, FEATURES[feature])]


def plannable(names: Sequence[str]) -> list[str]:
    """
    Those of `names` that an order of loose parts can be planned with.
    """
    return [name for name in names if not SUPPLIERS[name].not_planned]


def ready(config: Config, name: str) -> bool:
    """
    Whether a supplier has all credentials for lookups. One that cannot be used, such as a
    file that others can read, counts too: asking the supplier then says what is wrong.
    """
    return not _state(config, SUPPLIERS[name].lookup_credentials)[0]


def overview(config: Config) -> list[dict[str, Any]]:
    """
    What each supplier can do here, and which credentials it still needs or has wrong. The
    preferred come first and those turned off last.
    """
    on = enabled(config)
    entries = []
    for name in dict.fromkeys([*on, *SUPPLIERS]):
        entry = SUPPLIERS[name]
        missing, problems = _state(config, entry.lookup_credentials)
        missing_more, problems_more = _state(config, entry.more_credentials)
        entries.append(
            {
                "name": name,
                "label": entry.client.label,
                "enabled": name in on,
                "asked_by_default": name in on and name in config.suppliers,
                "ready": not missing and not problems,
                "missing_credentials": missing,
                "missing_for_orders": missing_more,
                "problems": [*problems, *problems_more],
                "features": [f for f, kind in FEATURES.items() if issubclass(entry.client, kind)],
            }
        )
    return entries


def _state(config: Config, names: Sequence[str]) -> tuple[list[str], list[str]]:
    """
    Which credentials are missing, and what is wrong with those that are there.
    """
    missing, problems = [], []
    for name in names:
        try:
            if name.endswith(".pem"):
                config.private_file(name)
            else:
                config.credential(name)
        except SupplierError as e:
            path = config.config_dir / name
            if path.exists() and path.stat().st_size:
                problems.append(e.message)
            else:
                missing.append(name)
    return missing, problems
