"""
MCP server for AI agents (`cuttape mcp`): the lookups of the CLI as two read-only tools.
"""

from __future__ import annotations

from importlib.metadata import version
from typing import TYPE_CHECKING, Annotated, Any, override

from mcp.server.mcpserver import Context, MCPServer
from mcp.server.mcpserver.exceptions import ToolError
from mcp.types import CallToolResult, InputRequiredResult, Tool, ToolAnnotations
from pydantic import Field

from cuttape import lookup

if TYPE_CHECKING:
    from cuttape.suppliers.digikey import DigiKey

_INSTRUCTIONS = """\
Looks up electronic and mechanical parts at DigiKey. Nothing can be ordered or changed.

Use get_part for a known part number and search_parts otherwise. status is found, no_match
or failed. A failed lookup has an error: tell the user, since it does not mean that DigiKey
does not sell the part.

null means unknown: do not report it as zero, out of stock or in stock. may_be_stale_hours
says how old the data can be: check stock that matters with get_part and the DigiKey number.

An order is filled from one offer. A part's stock is that of its largest single offer,
which can be a third party's or have a high minimum: look at the offers before relying on
it. To price a quantity, take an offer whose stock and min_order_quantity allow it.
price_breaks lists [quantity, unit price] pairs in the result's currency: use the last one
whose quantity is not above the one needed. Offers of one part can share the same stock,
so do not add it up. A reel often has a minimum of thousands: take Cut Tape for small
quantities. marketplace true means that a third party sells and ships the offer, and a
separate shipping fee may apply.

Wire, cable and tubing are sold by the foot when an offer is a Digi-Spool or its minimum is
the length of the spool in feet. Quantity, stock and price are then per foot, even when the
description gives the length of a whole spool.

A description does not hold every rating or dimension. Check the datasheet before proposing
a substitute, or say that it was not checked.

Read notes: they say when matches were left out, how to widen a search that found nothing,
and when a part was matched by another spelling of its number.

When passing data on, name DigiKey as its source and give its retrieved_at. DigiKey allows
1000 calls a day, so do not look up long lists unasked. After the error daily_quota do not
try again before retry_after_s.
"""
_READ = ToolAnnotations(read_only_hint=True, open_world_hint=True)


class _StrictServer(MCPServer):
    """
    Refuses arguments a tool does not have. The library drops them, so that a misspelled or
    made-up option looks as if it had worked.
    """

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
        return await super().call_tool(name, arguments, context)


def build(digikey: DigiKey) -> MCPServer:
    """
    The server over a DigiKey client; the CLI runs it on stdio.
    """
    server = _StrictServer("cuttape", version=version("cuttape"), instructions=_INSTRUCTIONS)

    def search_parts(
        keywords: Annotated[str, Field(description="What to search for.", pattern=r"\S")],
        limit: Annotated[
            int, Field(description="Most parts to return.", ge=1, le=lookup.MAX_LIMIT)
        ] = lookup.DEFAULT_LIMIT,
        in_stock: Annotated[bool, Field(description="Only parts in stock.")] = False,
    ) -> dict[str, Any]:
        """
        Search parts by keywords, such as a value, a package or part of a part number.
        """
        return lookup.search(digikey, keywords.strip(), limit, in_stock=in_stock)

    def get_part(
        part_number: Annotated[
            str,
            Field(description="The whole manufacturer or DigiKey number.", pattern=r"\S"),
        ],
    ) -> dict[str, Any]:
        """
        Look up one exact part number. Several parts come back when several manufacturers
        use it.
        """
        return lookup.part(digikey, part_number.strip())

    server.add_tool(search_parts, annotations=_READ)
    server.add_tool(get_part, annotations=_READ)
    return server
