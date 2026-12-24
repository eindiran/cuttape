"""
One query at DigiKey, and the document the CLI and the MCP tools return.
"""

from __future__ import annotations

import dataclasses
from enum import StrEnum
from typing import TYPE_CHECKING, Any

from cuttape.errors import Code, SupplierError
from cuttape.state import RateLimiter
from cuttape.suppliers.digikey import LIMITS, NAME, DigiKey
from cuttape.transport import Transport

if TYPE_CHECKING:
    from collections.abc import Callable

    from cuttape.config import Config
    from cuttape.model import Matches

DEFAULT_LIMIT = 10
MAX_LIMIT = 50


class Status(StrEnum):
    """
    How a lookup went.
    """

    FOUND = "found"
    NO_MATCH = "no_match"
    FAILED = "failed"


def connect(config: Config) -> DigiKey:
    """
    DigiKey with the rate limits kept across runs. A missing credential shows on a lookup.
    """
    limiter = RateLimiter(config.state_dir / f"{NAME}_calls.json", LIMITS)
    return DigiKey(config, Transport(limiter))


def search(
    digikey: DigiKey, keywords: str, limit: int = DEFAULT_LIMIT, *, in_stock: bool
) -> dict[str, Any]:
    """
    A keyword search as a JSON document, with up to `limit` parts.
    """
    return _run(keywords, lambda: digikey.search(keywords, limit, in_stock=in_stock))


def part(digikey: DigiKey, number: str) -> dict[str, Any]:
    """
    An exact part number lookup as a JSON document.
    """
    return _run(number, lambda: digikey.part(number))


def _run(query: str, ask: Callable[[], Matches]) -> dict[str, Any]:
    """
    The document: the fields of `Matches`, or `error` alone when the lookup failed.
    """
    try:
        matches = ask()
    except SupplierError as e:
        error = {"code": str(e.code), "message": e.message, "retry_after_s": e.retry_after_s}
    except OSError as e:
        # Only the state directory raises this: the transport converts its own errors.
        message = f"cannot use {e.filename}: {e.strerror}"
        error = {"code": str(Code.LOCAL_STATE), "message": message, "retry_after_s": None}
    else:
        status = Status.FOUND if matches.parts else Status.NO_MATCH
        return {
            "status": str(status),
            "query": query,
            "error": None,
            "distributor": NAME,
            **dataclasses.asdict(matches),
        }
    return {"status": str(Status.FAILED), "query": query, "error": error}
