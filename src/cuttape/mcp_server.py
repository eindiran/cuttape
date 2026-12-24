"""
MCP server for AI agents (`cuttape mcp`): what the commands do, apart from the login, which needs
a person at a browser.

The tools here only look up and download, with clients made for reading. Those that change an
account or order are in `mcp_account`. The annotations of the tools are evaluated when `build`
runs, since the suppliers on offer depend on the config, so this module does without
`from __future__ import annotations`.
"""

import asyncio
import concurrent.futures
import functools
import threading
from collections.abc import Sequence
from importlib.metadata import version
from pathlib import Path
from typing import Annotated, Any, Literal, override

import anyio
from mcp.server.mcpserver import Context, MCPServer
from mcp.server.mcpserver.exceptions import ToolError
from mcp.types import CallToolResult, InputRequiredResult, Tool, ToolAnnotations
from pydantic import BaseModel, ConfigDict, Field

from cuttape import files, lookup, mcp_account, plan, suppliers
from cuttape.config import Config, load_config
from cuttape.errors import ConfigError, SupplierError
from cuttape.model import FileKind, RelatedKind
from cuttape.suppliers import SUPPLIERS, Connect
from cuttape.transport import Effect

# Some clients cut this at 2048 characters, with the suppliers filled in. What is about one tool
# is in the description of that tool.
_INSTRUCTIONS = """\
Looks up electronic and mechanical parts at several suppliers, downloads their files, fills carts
and orders them. place_order spends the user's money: call it only after they said yes to what
preview_order showed.

{suppliers}

Read the notes in every result: they say what was left out, what matched only by another number,
what the supplier does not sell to the user, and what to try next. An entry with an error failed:
tell the user, since the supplier can still sell the part. null means unknown: do not report it
as zero, out of stock or in stock.

Check the datasheet before proposing a substitute, or say that it was not checked. Name the
supplier and retrieved_at with the data you pass on.

For a project, {choosing} Each supplier ships on its own, so use few, and look for what is missing
at those already chosen first. When the user limits a task to some suppliers, pass them as
`suppliers` in every call.

The user brings the API keys. When one is missing or refused, say for which supplier, and that
`cuttape suppliers` shows the setup. Never ask for a key in the chat. Calls per day are limited:
look up no long lists unasked, and after the error daily_quota wait for retry_after_s.
"""
_BY_RANK = """\
take a part from the supplier the user prefers when it fits, and say what
another supplier would save when that is much."""
_BY_OFFER = "take a part from the supplier with the better offer."
_OFF = "Turned off by the user. Propose nothing from there, and do not get its data in another way."
_NO_KEYS = "Keys are missing."
_READ = ToolAnnotations(read_only_hint=True, open_world_hint=True)
_SAVE = ToolAnnotations(read_only_hint=False, destructive_hint=False, open_world_hint=True)


class PlannedPart(BaseModel):
    """
    One part to buy.
    """

    model_config = ConfigDict(extra="forbid")

    part_number: str = Field(description="The whole manufacturer number.", pattern=r"\S")
    quantity: int = Field(
        description="All pieces to buy: those of one board times the boards, and spares.",
        ge=1,
        le=plan.MAX_QUANTITY,
    )
    manufacturer: str | None = Field(
        default=None, description="Give it when known: several can use one number.", pattern=r"\S"
    )


class _LiveConfig:
    """
    Reloads `config.toml` whenever it is added, edited or removed on disk, while leaving an
    in-memory config intact when no file existed or was written.
    """

    def __init__(self, initial: Config) -> None:
        self._initial = initial
        self._current = initial
        self._path = initial.config_dir / "config.toml"
        self._snapshot = self._read()
        self._generation = 0
        self._lock = threading.Lock()

    def _read(self) -> bytes | None:
        try:
            return self._path.read_bytes()
        except FileNotFoundError:
            return None
        except OSError as e:
            raise ConfigError(f"cannot read {self._path}: {e}") from e

    def current(self) -> tuple[Config, int]:
        """
        The active config and a generation counter that increments on each reload.
        """
        with self._lock:
            now = self._read()
            if now != self._snapshot:
                fresh = load_config(
                    self._initial.config_dir,
                    self._initial.state_dir,
                    environ=self._initial.environ,
                    data_dir=self._initial.data_dir,
                )
                suppliers.enabled(fresh)
                self._current = fresh
                self._snapshot = now
                self._generation += 1
            return self._current, self._generation


class _StrictServer(MCPServer):
    """
    Refuses arguments a tool does not have. The library drops them, so that a misspelled or
    made-up option looks as if it had worked. For a supplier that is not offered, it says why.
    """

    def __init__(self, instructions: str, live: _LiveConfig, offered_names: Sequence[str]) -> None:
        super().__init__("cuttape", version=version("cuttape"), instructions=instructions)
        self._live = live
        self._offered = tuple(offered_names)

    @override
    async def list_tools(self) -> list[Tool]:
        return [
            tool.model_copy(
                update={"input_schema": {**tool.input_schema, "additionalProperties": False}}
            )
            for tool in await super().list_tools()
        ]

    @override
    async def call_tool(
        self, name: str, arguments: dict[str, Any], context: Context[Any, Any] | None = None
    ) -> CallToolResult | InputRequiredResult:
        for tool in await super().list_tools():
            known = tool.input_schema.get("properties", {})
            if tool.name == name and (unknown := [a for a in arguments if a not in known]):
                raise ToolError(
                    f"{name} has no argument {', '.join(unknown)}. It takes {', '.join(known)}."
                )
        try:
            current, _ = self._live.current()
        except ConfigError as e:
            raise ToolError(str(e)) from None
        active = [n for n in self._offered if n in suppliers.enabled(current)]
        not_offered = _not_offered(current, active)
        asked = [arguments.get("supplier"), *_listed(arguments.get("suppliers"))]
        for supplier in (a for a in asked if isinstance(a, str)):
            if reason := not_offered.get(supplier):
                setup = " `cuttape suppliers` shows the setup." if reason == _NO_KEYS else ""
                raise ToolError(f"{supplier} cannot be asked. {reason}{setup}")
            unplanned = SUPPLIERS[supplier].not_planned if supplier in SUPPLIERS else ""
            if name == "plan_order" and unplanned:
                raise ToolError(f"{unplanned}. Leave {supplier} out.")
        return await super().call_tool(name, arguments, context)


def _listed(value: object) -> list[Any]:
    return value if isinstance(value, list) else []


def offered(config: Config) -> list[str]:
    """
    The suppliers agents may use, the preferred first: those that are set up, and the default
    ones, whose errors say what is missing.
    """
    on = suppliers.enabled(config)
    return [n for n in on if n in config.suppliers or suppliers.ready(config, n)]


def _not_offered(config: Config, names: Sequence[str]) -> dict[str, str]:
    """
    Why agents cannot use each of the other suppliers.
    """
    on = suppliers.enabled(config)
    return {n: _NO_KEYS if n in on else _OFF for n in SUPPLIERS if n not in names}


def _choice(config: Config, names: Sequence[str]) -> str:
    """
    What agents should know about the user's choice of suppliers.
    """
    preferred = _preferred(config, names)
    if preferred:
        said = f"The user prefers {', then '.join(preferred)}."
        if others := [n for n in names if n not in preferred]:
            said += f" Also here: {', '.join(others)}."
    else:
        said = f"The suppliers here: {', '.join(names)}. The user has not said which to prefer."
    if by_number := [n for n in names if n not in suppliers.having("search")]:
        said += (
            f"\nWithout a search, for get_part only: {', '.join(by_number)}. Get the number from "
            "its website."
        )
    reasons = _not_offered(config, names)
    for reason in dict.fromkeys(reasons.values()):
        said += f"\nNot here: {', '.join(n for n in reasons if reasons[n] == reason)}. {reason}"
    return said


def _preferred(config: Config, names: Sequence[str]) -> list[str]:
    return [n for n in config.suppliers if n in names] if config.ranked else []


def build(  # noqa: PLR0915 - one tool after the other
    config: Config, connect: Connect = suppliers.connect
) -> MCPServer:
    """
    The server; the CLI runs it on stdio. `connect` makes the clients.

    Raises `ConfigError` when the config names a supplier that does not exist, or turns off all
    that agents could use.
    """
    names = offered(config)
    if not names:
        raise ConfigError("no supplier is left for agents: see `cuttape suppliers`")
    default = [n for n in config.suppliers if n in names] or names[:1]
    live = _LiveConfig(config)
    clients = {name: connect(config, name, (Effect.READ,)) for name in names}
    clients_gen = 0
    clients_lock = threading.Lock()
    with_files = [n for n in names if n in suppliers.having("files")]
    with_search = [n for n in names if n in suppliers.having("search")]
    searched = [n for n in default if n in with_search] or with_search[:1]
    choosing = _BY_RANK if _preferred(config, names) else _BY_OFFER
    instructions = _INSTRUCTIONS.format(suppliers=_choice(config, names), choosing=choosing)
    server = _StrictServer(instructions, live, names)

    def read_clients(current: Config, gen: int) -> dict[str, Any]:
        nonlocal clients, clients_gen
        with clients_lock:
            if gen != clients_gen:
                active = [n for n in names if n in suppliers.enabled(current)]
                clients = {n: connect(current, n, (Effect.READ,)) for n in active}
                clients_gen = gen
            return clients

    def live_config() -> tuple[Config, int]:
        try:
            return live.current()
        except ConfigError as e:
            raise ToolError(str(e)) from None

    def active_in(current: Config, pool: Sequence[str]) -> list[str]:
        return [n for n in suppliers.enabled(current) if n in pool]

    def chosen_names(
        current: Config, chosen: Sequence[str] | None, pool: Sequence[str], *, all_active: bool
    ) -> list[str]:
        if chosen:
            return list(dict.fromkeys(chosen))
        active = active_in(current, pool)
        if not active:
            raise ToolError("no supplier is left for agents: see `cuttape suppliers`")
        if all_active:
            return active
        preferred = [n for n in current.suppliers if n in active]
        return preferred or active[:1]

    def single_client(supplier: str) -> Any:
        current, gen = live_config()
        if supplier not in suppliers.enabled(current):
            raise ToolError(f"{supplier} cannot be asked. {_OFF}")
        return read_clients(current, gen)[supplier]

    Several = Annotated[  # noqa: N806 - a type
        list[Literal[*names]] | None,  # ty: ignore[invalid-type-form]
        Field(description=f"Who to ask. Default: {', '.join(default)}.", min_length=1),
    ]
    Searched = Annotated[  # noqa: N806 - a type
        list[Literal[*with_search or names]] | None,  # ty: ignore[invalid-type-form]
        Field(description=f"Who to ask. Default: {', '.join(searched)}.", min_length=1),
    ]
    One = Annotated[  # noqa: N806 - a type
        Literal[*with_files or names],  # ty: ignore[invalid-type-form]
        Field(description="The supplier that has the part."),
    ]
    Number = Annotated[  # noqa: N806 - a type
        str, Field(description="The whole manufacturer or supplier number.", pattern=r"\S")
    ]

    def asked(
        chosen: Sequence[str] | None, pool: Sequence[str], *, all_active: bool = False
    ) -> tuple[list[Any], list[str]]:
        current, gen = live_config()
        selected = chosen_names(current, chosen, pool, all_active=all_active)
        active = read_clients(current, gen)
        return [active[name] for name in selected], [
            name for name in active_in(current, names) if name not in selected
        ]

    def search_parts(  # noqa: PLR0913, PLR0917 - the options of the tool
        keywords: Annotated[
            str,
            Field(
                description="What to search for. Write sizes and values the way suppliers do: "
                f"{lookup.WORDING}.",
                pattern=r"\S",
            ),
        ],
        suppliers: Searched = None,
        limit: Annotated[
            int, Field(description="Most parts per supplier.", ge=1, le=lookup.MAX_LIMIT)
        ] = lookup.DEFAULT_LIMIT,
        in_stock: Annotated[bool, Field(description="Only parts in stock.")] = False,
        category: Annotated[
            str | None,
            Field(
                description="Search only DigiKey's categories with these words in their name: "
                '"motion hardware" has rails, bearings, belts, pulleys and framing, "stepper '
                'motors" only those. Each part found shows its category.',
                pattern=r"\S",
            ),
        ] = None,
        offers: Annotated[
            bool,
            Field(
                description="Add all offers with their price breaks, and the links. Long: "
                "get_part has them for one part."
            ),
        ] = False,
        parameters: Annotated[
            bool,
            Field(
                description="Add DigiKey's ratings and dimensions of each part. Long: use a low "
                "limit. get_part always has them."
            ),
        ] = False,
    ) -> dict[str, Any]:
        """
        Search parts by keywords, such as a value, a package or part of a part number. For a
        known number use get_part, whose description explains offers and prices.

        Common words match unrelated parts: "linear rail" finds op amps. Look at the categories
        of what comes back, and give one. Before concluding that a supplier does not sell a kind
        of part, search its category with one or two words.

        smallest_order is the offer that allows the least pieces, preferring stock, and
        other_offers counts the others. Use get_part to price a quantity.
        """
        selected, _ = asked(suppliers, with_search)
        return lookup.search(
            selected,
            keywords.strip(),
            limit,
            in_stock=in_stock,
            category=(category or "").strip() or None,
            parameters=parameters,
            offers=offers,
        )

    def get_part(
        part_number: Number,
        suppliers: Several = None,
        manufacturer: Annotated[
            str | None,
            Field(
                description="Leave out other manufacturers' parts with this number.",
                pattern=r"\S",
            ),
        ] = None,
    ) -> dict[str, Any]:
        """
        Look up one exact part number. Several parts come back when several manufacturers
        use it: give the manufacturer when known. parameters are DigiKey's ratings and
        dimensions, since a description does not hold all of them.

        An order is filled from one offer. A part's stock is that of its largest single offer,
        which can be a third party's or have a high minimum. To price a quantity, take an offer
        whose stock, min_order_quantity and order_multiple allow it. price_breaks lists
        [quantity, unit price] pairs in the entry's currency: use the last one whose quantity is
        not above the one needed. Offers of one part can share the same stock, so do not add it
        up. marketplace true means that a third party sells and ships the offer, and a separate
        shipping fee may apply. Wire, cable and tubing are sold by the foot when an offer is a
        Digi-Spool or its minimum is the length of the spool in feet.

        may_be_stale_hours says how old the data can be: check stock that matters by the
        supplier's own number.
        """
        selected, others = asked(suppliers, names)
        return lookup.part(
            selected,
            part_number.strip(),
            others,
            (manufacturer or "").strip() or None,
        )

    def list_files(part_number: Number, supplier: One) -> dict[str, Any]:
        """
        List the datasheets, CAD files and images a supplier has for one part.
        """
        client = single_client(supplier)
        try:
            found = client.files(part_number.strip())
        except (SupplierError, OSError) as e:
            return {"status": "failed", "error": lookup.failure(e)}
        return {"status": "ok", "error": None, **files.listing(found)}

    def download_file(
        part_number: Number,
        supplier: One,
        kind: Annotated[FileKind, Field(description="What to download.")],
        directory: Annotated[
            str, Field(description="Absolute path of an existing directory to save to.")
        ],
        label_contains: Annotated[
            str | None,
            Field(description='Which one, when list_files shows several of a kind: "step".'),
        ] = None,
    ) -> dict[str, Any]:
        """
        Save one datasheet, CAD file or image of a part and return its path. An existing file
        is never replaced.
        """
        target = Path(directory)
        if not target.is_absolute():
            raise ToolError(f"{directory!r} is not an absolute path")
        client, number = single_client(supplier), part_number.strip()
        try:
            part = client.files(number)
            found = files.chosen(part.files, kind, label_contains)
            path = files.save(client, part.number, found[0], target)
        except (SupplierError, OSError) as e:
            return {"status": "failed", "error": lookup.failure(e)}
        others = [f.label for f in found[1:]]
        return {
            "status": "ok",
            "error": None,
            "path": str(path),
            "notes": part.notes,
            "not_downloaded": others,
        }

    with_related = [n for n in names if n in suppliers.having("related")]
    Linked = Annotated[  # noqa: N806 - a type
        Literal[*with_related or names],  # ty: ignore[invalid-type-form]
        Field(description="Whose links to use."),
    ]

    def find_related(
        part_number: Number,
        kind: Annotated[
            RelatedKind,
            Field(
                description="substitutes, or accessories: mating parts, parts that complete it, "
                "what it is for use with, and kits."
            ),
        ],
        supplier: Linked = (with_related or names)[0],
        limit: Annotated[
            int, Field(description="Most parts of each relation.", ge=1, le=lookup.MAX_LIMIT)
        ] = lookup.DEFAULT_LIMIT,
    ) -> dict[str, Any]:
        """
        List the substitutes or accessories a supplier links to one part, for a part that is sold
        out or a connector that needs its counterpart and contacts. A substitute can differ in
        ratings, pins or size: compare the parameters of both with get_part, and the datasheets.
        An empty list only means that the supplier has linked nothing.
        """
        client = single_client(supplier)
        try:
            found = lookup.related(client, part_number.strip(), kind, limit)
        except (SupplierError, OSError) as e:
            return {"status": "failed", "error": lookup.failure(e)}
        return {**found, "error": None}

    planned = suppliers.plannable(names)
    Planned = Annotated[  # noqa: N806 - a type
        list[Literal[*planned or names]] | None,  # ty: ignore[invalid-type-form]
        Field(description=f"Who to buy from. Default: {', '.join(planned)}.", min_length=1),
    ]

    async def plan_order(
        parts: Annotated[list[PlannedPart], Field(min_length=1, max_length=plan.MAX_PARTS)],
        ctx: Context[Any, Any],
        suppliers: Planned = None,
    ) -> dict[str, Any]:
        """
        Compare ways to buy a list of parts: each supplier alone, and more orders where they
        save money or get more parts. Orders nothing. Uses at least one call per part and
        supplier, and more than 25 parts can take minutes.

        The first plan leaves out the fewest parts with the fewest shipments. Each part in
        third_party counts as a shipment of its own, since its seller sends it separately and
        can charge for that. Totals are without shipping, tax and fees: say so, and let the user
        weigh a saving against one more shipment. order_quantity can be above the quantity asked
        for, because of a minimum or because more pieces cost less. When several manufacturers
        use a number, find out which one is meant and name it, even if only one has stock. Read
        unavailable and notes before recommending a plan.
        """
        selected, _ = asked(suppliers, planned, all_active=True)
        wanted = [
            plan.Wanted(p.part_number.strip(), p.quantity, (p.manufacturer or "").strip() or None)
            for p in parts
        ]
        loop = asyncio.get_running_loop()
        cancel = threading.Event()

        def report(done: int, total: int, message: str) -> None:
            if cancel.is_set() or loop.is_closed():
                return
            try:
                asyncio.run_coroutine_threadsafe(
                    ctx.report_progress(done, total, message), loop
                ).result(timeout=5.0)
            except (TimeoutError, RuntimeError, concurrent.futures.CancelledError):
                return

        try:
            return await anyio.to_thread.run_sync(
                functools.partial(
                    plan.plan,
                    selected,
                    wanted,
                    on_progress=report,
                    cancelled=cancel,
                ),
                abandon_on_cancel=True,
            )
        except BaseException:
            cancel.set()
            raise

    for tool, able, annotations in (
        (search_parts, with_search, _READ),
        (get_part, names, _READ),
        (find_related, with_related, _READ),
        (plan_order, planned, _READ),
        (list_files, with_files, _READ),
        (download_file, with_files, _SAVE),
    ):
        if able:
            server.add_tool(tool, annotations=annotations)
    mcp_account.add_tools(server, lambda: live_config()[0], connect, names)
    return server
