"""
The `cuttape` command: part lookup, files, carts and orders at several suppliers.

Each command makes one JSON document. `render` turns it into text without `--json`.
"""

from __future__ import annotations

import argparse
import dataclasses
import io
import json
import os
import secrets
import shlex
import sys
import webbrowser
from importlib.metadata import version
from pathlib import Path
from typing import TYPE_CHECKING, Any

from cuttape import files, lookup, orders, plan, render, suppliers
from cuttape.config import load_config
from cuttape.errors import Code, ConfigError, SupplierError
from cuttape.lookup import Status
from cuttape.model import FileKind, RelatedKind
from cuttape.suppliers import SUPPLIERS
from cuttape.transport import Effect

if TYPE_CHECKING:
    from collections.abc import Callable, Iterator, Sequence

    from cuttape.config import Config
    from cuttape.suppliers import Connect

    type Command = Callable[[argparse.Namespace, Config, Connect], dict[str, Any]]
    type Render = Callable[[dict[str, Any]], Iterator[str]]

_USAGE_EXIT = 2
_ALL = "all"
_OK = "ok"
_EXIT = {
    _OK: 0,
    Status.FOUND: 0,
    Status.NO_MATCH: 1,
    Status.FAILED: 3,
    Status.PARTIAL: 4,
}
_EPILOG = """\
exit status:
  0  done, or at least one match
  1  no match
  2  the command line or the config file cannot be used
  3  failed
  4  some suppliers, files or parts are missing, the others are printed

You bring your own API keys: `cuttape suppliers` shows which are set up and which are missing.
`cuttape COMMAND --help` explains one command.
"""


def _limit(value: str) -> int:
    number = int(value)
    if not 1 <= number <= lookup.MAX_LIMIT:
        raise argparse.ArgumentTypeError(f"must be from 1 to {lookup.MAX_LIMIT}")
    return number


def _days(value: str) -> int:
    number = int(value)
    if not 1 <= number <= orders.MAX_DAYS:
        raise argparse.ArgumentTypeError(f"must be from 1 to {orders.MAX_DAYS}")
    return number


def _text(value: str) -> str:
    if not value.strip():
        raise argparse.ArgumentTypeError("must not be empty")
    return value.strip()


def _several(value: str) -> list[str]:
    try:
        return [_ALL] if value == _ALL else suppliers.known(value.split(","))
    except ConfigError as e:
        raise argparse.ArgumentTypeError(str(e)) from None


def _search(args: argparse.Namespace, config: Config, connect: Connect) -> dict[str, Any]:
    clients = [connect(config, n, (Effect.READ,)) for n in _asked(args, config, "search")]
    return lookup.search(
        clients,
        args.query,
        args.limit,
        in_stock=args.in_stock,
        category=args.category,
        parameters=args.parameters,
    )


def _part(args: argparse.Namespace, config: Config, connect: Connect) -> dict[str, Any]:
    names = _asked(args, config, "part")
    others = [n for n in suppliers.enabled(config) if n not in names and suppliers.ready(config, n)]
    clients = [connect(config, n, (Effect.READ,)) for n in names]
    return lookup.part(clients, args.query, others, args.manufacturer)


def _plan(args: argparse.Namespace, config: Config, connect: Connect) -> dict[str, Any]:
    if args.suppliers and args.suppliers != [_ALL]:
        names = suppliers.allowed(config, args.suppliers)
        for name in names:
            if reason := SUPPLIERS[name].not_planned:
                raise SupplierError(Code.UNSUPPORTED, f"{reason}: leave {name} out")
    else:
        names = [
            n for n in suppliers.plannable(suppliers.enabled(config)) if suppliers.ready(config, n)
        ]
    if not names:
        raise ConfigError("no supplier that can be planned with is set up: see `cuttape suppliers`")
    wanted = plan.parse(args.lines)
    return plan.plan([connect(config, n, (Effect.READ,)) for n in names], wanted)


def _asked(args: argparse.Namespace, config: Config, feature: str) -> list[str]:
    """
    The suppliers a lookup goes to. "all" means those that are turned on, set up and have the
    feature. The default ones without it are left out, unless none has it.
    """
    if args.suppliers and args.suppliers != [_ALL]:
        return suppliers.allowed(config, args.suppliers)
    able = suppliers.having(feature)
    chosen = suppliers.default(config)
    default = [n for n in chosen if n in able] or chosen
    if not args.suppliers:
        return default
    return [
        n for n in suppliers.enabled(config) if n in able and suppliers.ready(config, n)
    ] or default


def _related(args: argparse.Namespace, config: Config, connect: Connect) -> dict[str, Any]:
    client = _one(args, config, connect)
    return lookup.related(client, args.query, RelatedKind(args.kind), args.limit)


def _files(args: argparse.Namespace, config: Config, connect: Connect) -> dict[str, Any]:
    client = suppliers.need(_one(args, config, connect), "files")
    return {"status": _OK, "supplier": client.name, **files.listing(client.files(args.query))}


def _download(args: argparse.Namespace, config: Config, connect: Connect) -> dict[str, Any]:
    client = suppliers.need(_one(args, config, connect), "files")
    kind = FileKind(args.kind) if args.kind else None
    found = client.files(args.query)
    wanted = files.chosen(found.files, kind, args.match)
    saved = []
    for file in wanted:
        entry: dict[str, Any] = {"kind": str(file.kind), "label": file.label, "error": None}
        try:
            path = files.save(client, found.number, file, args.directory, replace=args.replace)
            entry |= {"path": str(path.resolve()), "bytes": path.stat().st_size}
        except (SupplierError, OSError) as e:
            entry["error"] = lookup.failure(e)
        saved.append(entry)
    failed = [entry for entry in saved if entry["error"]]
    status = _OK if not failed else Status.FAILED if len(failed) == len(saved) else Status.PARTIAL
    return {
        "status": str(status),
        "supplier": client.name,
        "number": found.number,
        "notes": found.notes,
        "files": saved,
    }


def _subscribe(args: argparse.Namespace, config: Config, connect: Connect) -> dict[str, Any]:
    client = suppliers.need(_one(args, config, connect, Effect.ACCOUNT), "subscriptions")
    if args.command == "subscribe":
        client.subscribe(args.query)
    else:
        client.unsubscribe(args.query)
    return {"status": _OK, "supplier": client.name, "number": args.query}


def _cart_new(args: argparse.Namespace, config: Config, connect: Connect) -> dict[str, Any]:
    client = _one(args, config, connect, Effect.ACCOUNT)
    return _cart(client, orders.create_cart(client, orders.parse_lines(args.lines)))


def _cart_show(args: argparse.Namespace, config: Config, connect: Connect) -> dict[str, Any]:
    client = suppliers.need(_one(args, config, connect), "cart")
    return _cart(client, client.cart(args.cart_id))


def _cart(client: Any, cart: Any) -> dict[str, Any]:
    refused = any(line.problem for line in cart.lines)
    return {
        "status": str(Status.PARTIAL) if refused else _OK,
        "supplier": client.name,
        "cart": dataclasses.asdict(cart),
        "next": f"cuttape order choices {shlex.quote(cart.cart_id)} --from {client.name}"
        if client.name in suppliers.having("orders")
        else "Check the cart out on the supplier's website.",
    }


def _order_choices(args: argparse.Namespace, config: Config, connect: Connect) -> dict[str, Any]:
    client = suppliers.need(_one(args, config, connect), "orders")
    shipping, payment = client.order_choices(args.cart_id)
    return {
        "status": _OK,
        "supplier": client.name,
        "shipping": [dataclasses.asdict(choice) for choice in shipping],
        "payment": [dataclasses.asdict(choice) for choice in payment],
    }


def _order_preview(args: argparse.Namespace, config: Config, connect: Connect) -> dict[str, Any]:
    client = _one(args, config, connect)
    shown, code = orders.preview(client, args.cart_id, args.shipping, args.payment)
    command = ["cuttape", "order", "place", args.cart_id, "--from", client.name]
    command += ["--shipping", args.shipping, "--payment", args.payment, "--confirm", code]
    return {
        "status": _OK,
        "supplier": client.name,
        "order": dataclasses.asdict(shown),
        "confirm": code,
        "next": "Show this order to the user. Run place_command only after they approved it.",
        "place_command": shlex.join(command),
    }


def _order_place(args: argparse.Namespace, config: Config, connect: Connect) -> dict[str, Any]:
    client = _one(args, config, connect, Effect.ORDER)
    placed = orders.place(
        config,
        client,
        args.cart_id,
        shipping=args.shipping,
        payment=args.payment,
        confirm=args.confirm,
    )
    return {"status": _OK, "supplier": client.name, "order": dataclasses.asdict(placed)}


def _order_status(args: argparse.Namespace, config: Config, connect: Connect) -> dict[str, Any]:
    client = suppliers.need(_one(args, config, connect), "order status")
    found = client.order(args.order_id)
    return {"status": _OK, "supplier": client.name, "order": dataclasses.asdict(found)}


def _order_list(args: argparse.Namespace, config: Config, connect: Connect) -> dict[str, Any]:
    client = suppliers.need(_one(args, config, connect), "order list")
    found = dataclasses.asdict(client.orders(args.days))
    return {"status": _OK, "supplier": client.name, **found}


def _barcode(args: argparse.Namespace, config: Config, connect: Connect) -> dict[str, Any]:
    client = suppliers.need(_one(args, config, connect), "barcodes")
    code = sys.stdin.readline() if args.code == "-" else args.code
    if not code.strip():
        raise SupplierError(Code.INVALID_QUERY, "no barcode was given")
    read = dataclasses.asdict(client.scan(code))
    return {"status": _OK, "supplier": client.name, "label": read}


def _login(args: argparse.Namespace, config: Config, connect: Connect) -> dict[str, Any]:
    """
    Talks to the person on stderr, so that stdout has only the result.
    """
    client = suppliers.need(_one(args, config, connect), "login")
    if args.forget:
        client.log_out()
        return {"status": _OK, "supplier": client.name, "logged_in": False}
    state = secrets.token_urlsafe(16)
    address = client.login_url(state)
    # Terminals do not all make a link of an address that wraps.
    opened = sys.stderr.isatty() and webbrowser.open(address)
    where = "in the browser window that opened" if opened else "at the address below"
    print(
        f"1. Log in to {client.label} {where}, and allow the access.\n\n{address}\n\n"
        "2. The browser then says that it cannot connect to localhost. That means it worked:\n"
        "   copy the whole address of that page, paste it here within a minute, and press Return:",
        file=sys.stderr,
        flush=True,
    )
    client.log_in(sys.stdin.readline(), state)
    return {"status": _OK, "supplier": client.name, "logged_in": True}


def _overview(_args: argparse.Namespace, config: Config, _connect: Connect) -> dict[str, Any]:
    return {"status": _OK, "suppliers": suppliers.overview(config)}


def _one(
    args: argparse.Namespace, config: Config, connect: Connect, effect: Effect | None = None
) -> Any:
    """
    The client of the one supplier a command is for, which may read and have `effect`.
    """
    name = (
        suppliers.allowed(config, [args.supplier]) if args.supplier else suppliers.default(config)
    )[0]
    return connect(config, name, (Effect.READ, *([effect] if effect else [])))


def _logged_in(document: dict[str, Any]) -> Iterator[str]:
    yield "logged in" if document["logged_in"] else "the login on this machine is forgotten"


def _subscribed(document: dict[str, Any]) -> Iterator[str]:
    yield f"done: {document['number']}"


def _parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        prog="cuttape",
        description="Look up electronic and mechanical parts at several suppliers, download "
        "their files, and fill carts.",
        epilog=_EPILOG,
        formatter_class=argparse.RawDescriptionHelpFormatter,
    )
    parser.add_argument("--version", action="version", version=version("cuttape"))
    commands = parser.add_subparsers(dest="command", required=True, metavar="COMMAND")
    output = argparse.ArgumentParser(add_help=False)
    output.add_argument("--json", action="store_true", help="print one JSON document")

    def add(
        to: Any, name: str, about: str, command: Command, show: Render, *parents: Any
    ) -> argparse.ArgumentParser:
        made = to.add_parser(name, parents=[output, *parents], help=about, description=about)
        made.set_defaults(run=command, show=show)
        return made

    names = ", ".join(SUPPLIERS)
    several = argparse.ArgumentParser(add_help=False)
    several.add_argument(
        "--from",
        dest="suppliers",
        type=_several,
        metavar="SUPPLIER[,...]",
        help=f'some of {names}, or "all" that are on and set up (default: see config)',
    )

    def single(
        feature: str,
        *,
        required: bool,
        help_text: str = "",
    ) -> argparse.ArgumentParser:
        parent = argparse.ArgumentParser(add_help=False)
        parent.add_argument(
            "--from",
            dest="supplier",
            choices=suppliers.having(feature),
            required=required,
            help=help_text,
        )
        return parent

    number = argparse.ArgumentParser(add_help=False)
    number.add_argument(
        "query", type=_text, metavar="NUMBER", help="the manufacturer's or supplier's number"
    )

    search = add(commands, "search", "search by keywords", _search, render.lookup, several)
    search.add_argument(
        "query",
        type=_text,
        metavar="KEYWORDS",
        help=f"sizes and values the way suppliers write them: {lookup.WORDING}",
    )
    search.add_argument(
        "--limit",
        type=_limit,
        default=lookup.DEFAULT_LIMIT,
        help=f"most parts per supplier, up to {lookup.MAX_LIMIT} (default: {lookup.DEFAULT_LIMIT})",
    )
    search.add_argument("--in-stock", action="store_true", help="only parts in stock")
    search.add_argument(
        "--category",
        type=_text,
        metavar="WORDS",
        help='only DigiKey\'s categories with these words in their name, such as "motion hardware" '
        "for rails, belts and framing",
    )
    search.add_argument(
        "--parameters", action="store_true", help="show ratings and dimensions, from DigiKey"
    )
    part = add(commands, "part", "look up one part number", _part, render.lookup, several, number)
    part.add_argument(
        "--manufacturer",
        type=_text,
        metavar="NAME",
        help="leave out other manufacturers' parts with this number",
    )

    planned = add(
        commands,
        "plan",
        "compare ways to buy a list of parts with few orders or at low cost",
        _plan,
        render.plan,
    )
    planned.add_argument(
        "--from",
        dest="suppliers",
        type=_several,
        metavar="SUPPLIER[,...]",
        help=f"some of {', '.join(suppliers.plannable(list(SUPPLIERS)))} (default: all that are "
        "on and set up)",
    )
    planned.add_argument(
        "lines",
        nargs="+",
        metavar="NUMBER=QUANTITY[:MANUFACTURER]",
        help='all pieces to buy, such as "BSS138=20:onsemi"',
    )

    links = single("related", required=False, help_text="default: digikey")
    links.set_defaults(supplier="digikey")
    around = add(
        commands,
        "related",
        "list substitutes or accessories of a part",
        _related,
        render.related,
        links,
        number,
    )
    around.add_argument(
        "--kind",
        choices=[str(k) for k in RelatedKind],
        default=str(RelatedKind.SUBSTITUTES),
        help="accessories are mating parts, parts that complete it, and kits "
        "(default: substitutes)",
    )
    around.add_argument(
        "--limit",
        type=_limit,
        default=lookup.DEFAULT_LIMIT,
        help=f"most parts of each relation (default: {lookup.DEFAULT_LIMIT})",
    )

    default = "default: the first of `suppliers` in the config"
    one = single("files", required=False, help_text=default)
    add(commands, "files", "list the files of a part", _files, render.files, one, number)
    download = add(
        commands, "download", "save files of a part", _download, render.saved, one, number
    )
    download.add_argument("--kind", choices=[str(k) for k in FileKind], help="default: all kinds")
    download.add_argument("--match", metavar="TEXT", help='only labels with this text: "step"')
    download.add_argument(
        "--directory", "-d", type=Path, default=Path(), help="default: the current directory"
    )
    download.add_argument("--replace", action="store_true", help="overwrite existing files")

    subscriptions = single("subscriptions", required=False, help_text="default: mcmaster")
    subscriptions.set_defaults(supplier="mcmaster")
    for name, about in (
        ("subscribe", "add a part to the account's McMaster-Carr list, which its API needs"),
        ("unsubscribe", "take a part off the account's McMaster-Carr list"),
    ):
        add(commands, name, about, _subscribe, _subscribed, subscriptions, number)

    _add_login(commands, add, single)
    _add_orders(commands, add, single)
    add(
        commands,
        "suppliers",
        "show what each supplier can do and needs",
        _overview,
        render.suppliers,
    )
    commands.add_parser("mcp", help="serve all this to agents as MCP tools over stdio")
    return parser


def _add_login(commands: Any, add: Callable[..., Any], single: Callable[..., Any]) -> None:
    scans = single("barcodes", required=False, help_text="default: digikey")
    scans.set_defaults(supplier="digikey")
    about = "say what the barcode on a DigiKey bag stands for. Needs `cuttape login`"
    barcode = add(commands, "barcode", about, _barcode, render.label, scans)
    barcode.add_argument(
        "code",
        type=_text,
        metavar="CODE",
        help='the text of the barcode, or "-" to read it from a scanner on standard input, which '
        "keeps the control characters of a 2D one",
    )

    logs_in = single("login", required=False, help_text="default: digikey")
    logs_in.set_defaults(supplier="digikey")
    about = "log in to DigiKey in a browser, which its lists and barcodes need"
    login = add(commands, "login", about, _login, _logged_in, logs_in)
    login.add_argument("--forget", action="store_true", help="remove the login of this machine")


def _add_orders(commands: Any, add: Callable[..., Any], single: Callable[..., Any]) -> None:
    cart_id = argparse.ArgumentParser(add_help=False)
    cart_id.add_argument("cart_id", type=_text, metavar="CART", help="the ID `cart new` printed")
    carts = commands.add_parser("cart", help="fill a cart to check out on the website")
    under = carts.add_subparsers(dest="action", required=True, metavar="ACTION")
    has_cart = single("cart", required=True)
    new = add(under, "new", "make a new cart. Nothing is ordered", _cart_new, render.cart, has_cart)
    new.add_argument(
        "lines", nargs="+", metavar="NUMBER=QUANTITY", help="a supplier part number and a quantity"
    )
    add(under, "show", "show a cart", _cart_show, render.cart, has_cart, cart_id)

    methods = argparse.ArgumentParser(add_help=False)
    for name in ("shipping", "payment"):
        methods.add_argument(
            f"--{name}", required=True, metavar="CODE", help="a code from `order choices`"
        )
    order = commands.add_parser("order", help="preview, place, list and follow orders")
    under = order.add_subparsers(dest="action", required=True, metavar="ACTION")
    takes = single("orders", required=True)
    add(
        under,
        "choices",
        "list the shipping and payment methods for a cart",
        _order_choices,
        render.choices,
        takes,
        cart_id,
    )
    add(
        under,
        "preview",
        "show what an order would be, without ordering",
        _order_preview,
        render.preview,
        takes,
        cart_id,
        methods,
    )
    place = add(
        under,
        "place",
        "ORDER a cart. This spends money and needs `allow` under [orders] in the config",
        _order_place,
        render.order,
        takes,
        cart_id,
        methods,
    )
    place.add_argument(
        "--confirm", required=True, metavar="CODE", help="the code `order preview` printed"
    )
    status = add(
        under,
        "status",
        "show an order that was placed",
        _order_status,
        render.order,
        single("order status", required=True),
    )
    status.add_argument("order_id", type=_text, metavar="ORDER")
    listed = add(
        under,
        "list",
        "list the account's orders, also those made on the website",
        _order_list,
        render.orders,
        single("order list", required=True),
    )
    listed.add_argument(
        "--days", type=_days, default=30, help="how far back, up to 3650 (default: 30)"
    )


def run(argv: Sequence[str], connect: Connect = suppliers.connect) -> int:
    """
    Run one command and return its exit status. `connect` makes the clients.
    """
    args = _parser().parse_args(argv)
    document: dict[str, Any]
    try:
        config = load_config()
        if args.command == "mcp":
            return _serve(config, connect)
        document = args.run(args, config, connect)
    except ConfigError as e:
        print(f"cuttape: {e}", file=sys.stderr)
        return _USAGE_EXIT
    except (SupplierError, OSError) as e:
        document = {"status": str(Status.FAILED), "error": lookup.failure(e)}
    if args.json:
        _print(json.dumps(document, indent=2))
    elif document.get("error"):
        _print(render.error(document["error"]))
    else:
        _print("\n".join(args.show(document)))
    return _EXIT[document["status"]]


def _print(text: str) -> None:
    """
    Print, and stop quietly when the reader has gone, as with `| head`. The command has done
    its work by then, so its exit status stays.
    """
    try:
        print(text, flush=True)
    except BrokenPipeError:
        # Python flushes stdout again when it exits, which would fail once more.
        with open(os.devnull, "wb") as nowhere:
            os.dup2(nowhere.fileno(), sys.stdout.fileno())


def _serve(config: Config, connect: Connect) -> int:
    try:
        from cuttape import mcp_server  # noqa: PLC0415 - needs the mcp extra
    except ModuleNotFoundError as e:
        print(f"cuttape: {e.name} is missing: install cuttape[mcp]", file=sys.stderr)
        return _USAGE_EXIT
    mcp_server.build(config, connect).run("stdio")
    return 0


def main() -> None:
    """
    The console entry point.
    """
    if isinstance(sys.stdout, io.TextIOWrapper):
        # Descriptions have characters that an ASCII terminal cannot show.
        sys.stdout.reconfigure(errors="replace")
    sys.exit(run(sys.argv[1:]))
