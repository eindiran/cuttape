"""
One query at one or more suppliers, and the document the CLI and the MCP tools return.
"""

from __future__ import annotations

import dataclasses
from concurrent.futures import ThreadPoolExecutor
from enum import StrEnum
from typing import TYPE_CHECKING, Any

from cuttape import model, suppliers
from cuttape.errors import Code, SupplierError

if TYPE_CHECKING:
    from collections.abc import Callable, Sequence

DEFAULT_LIMIT = 10
MAX_LIMIT = 50


class Status(StrEnum):
    """
    How a lookup went, over all suppliers asked.
    """

    FOUND = "found"
    NO_MATCH = "no_match"
    # Some suppliers failed. The others answered, with or without matches.
    PARTIAL = "partial"
    FAILED = "failed"


def search(
    clients: Sequence[Any],
    keywords: str,
    limit: int = DEFAULT_LIMIT,
    *,
    in_stock: bool,
) -> dict[str, Any]:
    """
    A keyword search as a JSON document, with up to `limit` parts of each supplier.
    """

    def ask(client: Any) -> model.Matches:
        return suppliers.need(client, "search").search(keywords, limit, in_stock=in_stock)

    document = _ask_all(clients, keywords, ask)
    for result in document["results"]:
        if result["error"] is None:
            result["notes"] += _search_notes(result, limit, in_stock=in_stock)
    return document


def part(clients: Sequence[Any], number: str, others: Sequence[str] = ()) -> dict[str, Any]:
    """
    An exact part number lookup as a JSON document. `others` are suppliers that could have
    been asked too.
    """
    document = _ask_all(clients, number, lambda c: suppliers.need(c, "part").part(number))
    if document["status"] == Status.NO_MATCH:
        also = f" Not asked: {', '.join(others)}." if others else ""
        document["hint"] = (
            f"No supplier asked has this number.{also} Or search by keywords, with the start of "
            "the number or a description."
        )
    return document


def failure(error: Exception) -> dict[str, Any]:
    """
    The `error` object for an exception. Other than `SupplierError`, only the state directory
    and output files raise any: the transport converts its own.
    """
    if isinstance(error, SupplierError):
        return {
            "code": str(error.code),
            "message": error.message,
            "retry_after_s": error.retry_after_s,
        }
    if isinstance(error, OSError):
        message = f"cannot use {error.filename}: {error.strerror}"
        return {"code": str(Code.LOCAL_STATE), "message": message, "retry_after_s": None}
    raise error


def _ask_all(
    clients: Sequence[Any], query: str, ask: Callable[[Any], model.Matches]
) -> dict[str, Any]:
    """
    Each supplier's result: the fields of `Matches`, or its `error` alone when it failed.
    """

    def result(client: Any) -> dict[str, Any]:
        try:
            matches = ask(client)
        except (SupplierError, OSError) as e:
            return {"supplier": client.name, "error": failure(e)}
        return {"supplier": client.name, "error": None, **dataclasses.asdict(matches)}

    with ThreadPoolExecutor(max_workers=len(clients)) as pool:
        results = list(pool.map(result, clients))
    return {"status": str(_status(results)), "query": query, "results": results}


def _status(results: Sequence[dict[str, Any]]) -> Status:
    answered = [r for r in results if r["error"] is None]
    if not answered:
        return Status.FAILED
    if len(answered) < len(results):
        return Status.PARTIAL
    return Status.FOUND if any(r["parts"] for r in answered) else Status.NO_MATCH


def _search_notes(result: dict[str, Any], limit: int, *, in_stock: bool) -> list[str]:
    """
    What to do about a search that found nothing or more than it shows.
    """
    shown, total = len(result["parts"]), result["total_matches"]
    count = f"Only {shown} of {total}" if total is not None else f"Only the first {shown}"
    if not shown and in_stock and total is None:
        note = "None of the first matches is in stock. Raise the limit or add words."
    elif not shown and in_stock:
        note = (
            "Nothing in stock matches. Search again without the in-stock filter: the part may be "
            "sold out."
        )
    elif not shown:
        note = (
            "Nothing fits every word. Use fewer words, or write sizes and values the way "
            "suppliers do: M3X0.5, 0.1uF, 10 kOhms."
        )
    elif total is not None and total <= max(shown, limit if shown < limit else 0):
        # All are here, apart from those the in-stock filter took away.
        return []
    elif shown < limit:
        note = "There can be more matches in stock. Raise the limit or add words."
    elif total is not None and total <= MAX_LIMIT:
        note = f"{count} matches are shown. Raise the limit to {total} to see all."
    else:
        note = f"{count} matches are shown. Add words to narrow the search."
    return [note]
