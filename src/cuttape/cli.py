"""
The `cuttape` command: part lookup at DigiKey.
"""

from __future__ import annotations

import argparse
import json
import sys
from importlib.metadata import version
from typing import TYPE_CHECKING, Any

from cuttape import lookup
from cuttape.config import load_config
from cuttape.errors import ConfigError
from cuttape.lookup import Status

if TYPE_CHECKING:
    from collections.abc import Callable, Iterator, Sequence

    from cuttape.config import Config
    from cuttape.suppliers.digikey import DigiKey

_USAGE_EXIT = 2
_EXIT = {Status.FOUND: 0, Status.NO_MATCH: 1, Status.FAILED: 3}
_EPILOG = """\
exit status:
  0  at least one match
  1  no match
  2  the command line or the config file cannot be used
  3  the lookup failed
"""


def _limit(value: str) -> int:
    number = int(value)
    if not 1 <= number <= lookup.MAX_LIMIT:
        raise argparse.ArgumentTypeError(f"must be from 1 to {lookup.MAX_LIMIT}")
    return number


def _query(value: str) -> str:
    if not value.strip():
        raise argparse.ArgumentTypeError("must not be empty")
    return value.strip()


def _parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        prog="cuttape",
        description="Look up parts at DigiKey. Nothing is ordered or changed.",
        epilog=_EPILOG,
        formatter_class=argparse.RawDescriptionHelpFormatter,
    )
    parser.add_argument("--version", action="version", version=version("cuttape"))
    commands = parser.add_subparsers(dest="command", required=True)
    common = argparse.ArgumentParser(add_help=False)
    common.add_argument("--json", action="store_true", help="print one JSON document")
    search = commands.add_parser("search", parents=[common], help="search by keywords")
    search.add_argument("query", type=_query, metavar="KEYWORDS")
    search.add_argument(
        "--limit",
        type=_limit,
        default=lookup.DEFAULT_LIMIT,
        help=f"most parts to show, up to {lookup.MAX_LIMIT} (default: {lookup.DEFAULT_LIMIT})",
    )
    search.add_argument("--in-stock", action="store_true", help="only parts in stock")
    part = commands.add_parser("part", parents=[common], help="look up one exact part number")
    part.add_argument(
        "query", type=_query, metavar="NUMBER", help="the manufacturer's or DigiKey's number"
    )
    commands.add_parser("mcp", help="serve the lookups as MCP tools over stdio")
    return parser


def _shown(value: object) -> str:
    return "unknown" if value is None else str(value)


def _part_lines(part: dict[str, Any], currency: str | None) -> Iterator[str]:
    """
    One part of the JSON document as text.
    """
    lead = part["lead_time_days"]
    yield f"  {_shown(part['manufacturer_part_number'])}  {_shown(part['manufacturer'])}"
    yield f"    {_shown(part['description'])}"
    yield (
        f"    stock {_shown(part['stock'])}, "
        f"lead time {'unknown' if lead is None else f'{lead} days'}, "
        f"lifecycle {_shown(part['lifecycle'])}"
    )
    for offer in part["offers"]:
        third_party = ", third-party seller" if offer["marketplace"] else ""
        yield (
            f"    {_shown(offer['distributor_part_number'])} ({_shown(offer['packaging'])}): "
            f"stock {_shown(offer['stock'])}, "
            f"min {_shown(offer['min_order_quantity'])}{third_party}"
        )
        prices = [
            f"{quantity}+ {_shown(price)} {currency or ''}".rstrip()
            for quantity, price in offer["price_breaks"]
        ]
        yield f"      price {', '.join(prices) or 'unknown'}"
    yield f"    product {_shown(part['product_url'])}"
    yield f"    datasheet {_shown(part['datasheet_url'])}"


def _lines(document: dict[str, Any]) -> Iterator[str]:
    """
    The JSON document as text.
    """
    if error := document["error"]:
        retry = error["retry_after_s"]
        later = "" if retry is None else f" (try again in {retry:.0f} s)"
        yield f"failed, {error['code']}: {error['message']}{later}"
        return
    parts, stale = document["parts"], document["may_be_stale_hours"]
    age = f", data up to {stale} h old" if stale else ""
    yield (
        f"DigiKey: {len(parts)} of {_shown(document['total_matches'])} matches, "
        f"retrieved {document['retrieved_at']}{age}"
    )
    yield from (f"  note: {note}" for note in document["notes"])
    for part in parts:
        yield from _part_lines(part, document["currency"])


def run(argv: Sequence[str], build: Callable[[Config], DigiKey] = lookup.connect) -> int:
    """
    Run one command and return its exit status. `build` makes the DigiKey client.
    """
    args = _parser().parse_args(argv)
    try:
        digikey = build(load_config())
    except ConfigError as e:
        print(f"cuttape: {e}", file=sys.stderr)
        return _USAGE_EXIT
    if args.command == "mcp":
        try:
            from cuttape import mcp_server  # noqa: PLC0415 - needs the mcp extra
        except ModuleNotFoundError as e:
            print(f"cuttape: {e.name} is missing: install cuttape[mcp]", file=sys.stderr)
            return _USAGE_EXIT
        mcp_server.build(digikey).run("stdio")
        return 0
    if args.command == "search":
        document = lookup.search(digikey, args.query, args.limit, in_stock=args.in_stock)
    else:
        document = lookup.part(digikey, args.query)
    if args.json:
        print(json.dumps(document, indent=2))
    else:
        print("\n".join(_lines(document)))
    return _EXIT[Status(document["status"])]


def main() -> None:
    """
    The console entry point.
    """
    sys.exit(run(sys.argv[1:]))
