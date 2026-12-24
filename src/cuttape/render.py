"""
The JSON documents as text for a person.
"""

from __future__ import annotations

from typing import TYPE_CHECKING, Any

from cuttape.suppliers import SUPPLIERS

if TYPE_CHECKING:
    from collections.abc import Iterator, Mapping


def shown(value: object) -> str:
    """
    A value, or "unknown".
    """
    return "unknown" if value is None else str(value)


def _amount(value: float | None, currency: str | None) -> str:
    return "unknown" if value is None else f"{value:.2f} {currency or ''}".rstrip()


def error(problem: Mapping[str, Any]) -> str:
    """
    One line for an `error` object.
    """
    retry = problem["retry_after_s"]
    later = "" if retry is None else f" (try again in {retry:.0f} s)"
    return f"failed, {problem['code']}: {problem['message']}{later}"


def lookup(document: Mapping[str, Any]) -> Iterator[str]:
    """
    The document of a search or a part lookup.
    """
    for result in document["results"]:
        label = SUPPLIERS[result["supplier"]].client.label
        if result["error"]:
            yield f"{label}: {error(result['error'])}"
            continue
        parts, stale = result["parts"], result["may_be_stale_hours"]
        total = result["total_matches"]
        count = f"{len(parts)} of {total}" if total is not None else f"first {len(parts)}"
        age = f", data up to {stale} h old" if stale else ""
        yield f"{label}: {count} matches, retrieved {result['retrieved_at']}{age}"
        yield from (f"  note: {note}" for note in result["notes"])
        for part in parts:
            yield from _part(part, result["currency"])
    if hint := document.get("hint"):
        yield hint


def _part(part: Mapping[str, Any], currency: str | None) -> Iterator[str]:
    lead = part["lead_time_days"]
    # Some data has no manufacturer's number.
    numbers = [part["manufacturer_part_number"]]
    numbers += [offer["supplier_part_number"] for offer in part["offers"]]
    number = next(filter(None, numbers), None)
    yield "  " + "  ".join(filter(None, (shown(number), part["manufacturer"])))
    yield f"    {shown(part['description'])}"
    yield (
        f"    stock {shown(part['stock'])}, "
        f"lead time {'unknown' if lead is None else f'{lead} days'}, "
        f"lifecycle {shown(part['lifecycle'])}"
    )
    yield from (f"    note: {note}" for note in part["notes"])
    yield from (f"    {name}: {value}" for name, value in (part.get("parameters") or {}).items())
    for offer in part["offers"]:
        packaging = f" ({offer['packaging']})" if offer["packaging"] else ""
        multiple = f", multiple {offer['order_multiple']}" if offer["order_multiple"] else ""
        third_party = ", third-party seller" if offer["marketplace"] else ""
        yield (
            f"    {shown(offer['supplier_part_number'])}{packaging}: "
            f"stock {shown(offer['stock'])}, min {shown(offer['min_order_quantity'])}"
            f"{multiple}{third_party}"
        )
        prices = [
            f"{quantity}+ {shown(price)} {currency or ''}".rstrip()
            for quantity, price in offer["price_breaks"]
        ]
        yield f"      price {', '.join(prices) or 'unknown'}"
    yield f"    product {shown(part['product_url'])}"
    if part["datasheet_url"]:
        yield f"    datasheet {part['datasheet_url']}"


def related(document: Mapping[str, Any]) -> Iterator[str]:
    """
    The substitutes or accessories of a part.
    """
    parts = document["parts"]
    yield f"{document['kind']} of {document['number']}: {len(parts) or 'none listed'}"
    yield from (f"  note: {note}" for note in document["notes"])
    for part in parts:
        yield (
            f"  {shown(part['manufacturer_part_number'])}  {shown(part['manufacturer'])}"
            f"  ({part['relation']})"
        )
        yield f"    {shown(part['description'])}"
        yield (
            f"    stock {shown(part['stock'])}, from "
            f"{_amount(part['unit_price'], document['currency'])}, "
            f"{', '.join(part['supplier_part_numbers'])}"
        )


def files(document: Mapping[str, Any]) -> Iterator[str]:
    """
    The files a supplier has for a part.
    """
    yield from (f"note: {note}" for note in document["notes"])
    for file in document["files"]:
        label = "" if file["label"] == file["kind"] else f" ({file['label']})"
        yield f"{file['kind']}{label}" + (f"  {file['url']}" if file["url"] else "")
    if not document["files"]:
        yield "no files"


def saved(document: Mapping[str, Any]) -> Iterator[str]:
    """
    The files that were downloaded.
    """
    yield from (f"note: {note}" for note in document["notes"])
    for file in document["files"]:
        if file["error"]:
            yield f"{file['kind']} {file['label']}: {error(file['error'])}"
        else:
            yield f"saved {file['path']} ({file['bytes']} bytes)"


def suppliers(document: Mapping[str, Any]) -> Iterator[str]:
    """
    What each supplier can do and what it needs.
    """
    for entry in document["suppliers"]:
        if not entry["enabled"]:
            yield f"{entry['name']} ({entry['label']}): turned off"
            continue
        state = "ready" if entry["ready"] else f"needs {', '.join(entry['missing_credentials'])}"
        default = ", asked by default" if entry["asked_by_default"] else ""
        if entry["problems"] and not entry["missing_credentials"]:
            state = "not usable"
        yield f"{entry['name']} ({entry['label']}): {state}{default}"
        yield from (f"  problem: {problem}" for problem in entry["problems"])
        yield f"  can do: {', '.join(entry['features'])}"
