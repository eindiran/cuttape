"""
The JSON documents as text for a person.
"""

from __future__ import annotations

from typing import TYPE_CHECKING, Any

from cuttape.suppliers import SUPPLIERS

if TYPE_CHECKING:
    from collections.abc import Iterator, Mapping, Sequence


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
    # McMaster-Carr does not give the manufacturer's number.
    numbers = [part["manufacturer_part_number"]]
    numbers += [offer["supplier_part_number"] for offer in part["offers"]]
    number = next(filter(None, numbers), None)
    yield "  " + "  ".join(filter(None, (shown(number), part["manufacturer"])))
    yield f"    {shown(part['description'])}"
    if part["category"]:
        yield f"    category {part['category']}"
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


def plan(document: Mapping[str, Any]) -> Iterator[str]:
    """
    The ways to buy a list of parts, and what each supplier offers for each part.
    """
    for entry in document["suppliers"]:
        if entry["error"]:
            yield f"{SUPPLIERS[entry['supplier']].client.label}: {error(entry['error'])}"
    currency = document["currency"]
    for made in document["plans"]:
        orders = made["orders"]
        names = " + ".join(SUPPLIERS[o["supplier"]].client.label for o in orders)
        missing = f", without {', '.join(made['missing'])}" if made["missing"] else ", all parts"
        if made["total"] is None and (totals := made.get("totals")):
            total = " + ".join(_amount(amount, code) for code, amount in totals.items())
        else:
            total = _amount(made["total"], made.get("currency", currency))
        yield f"{names}: {total}{missing}"
        for order in orders if len(orders) > 1 else ():
            order_currency = order.get("currency", currency)
            yield (
                f"  {SUPPLIERS[order['supplier']].client.label} "
                f"{_amount(order['total'], order_currency)}: {', '.join(order['part_numbers'])}"
            )
        if third_party := [number for o in orders for number in o["third_party"]]:
            yield f"  shipped separately by third-party sellers: {', '.join(third_party)}"
    if document["plans"]:
        yield "Shipping, tax and fees are extra, for each supplier."
    for part in document["parts"]:
        yield f"{part['quantity']} x {part['part_number']}"
        yield from (f"  note: {note}" for note in part["notes"])
        for option in part["options"]:
            yield from _option(option, option.get("currency", currency))
        for none in part["unavailable"]:
            yield f"  {SUPPLIERS[none['supplier']].client.label}: {none['reason']}"


def _option(option: Mapping[str, Any], currency: str | None) -> Iterator[str]:
    packaging = f" ({option['packaging']})" if option["packaging"] else ""
    third_party = ", third-party seller" if option["marketplace"] else ""
    yield (
        f"  {SUPPLIERS[option['supplier']].client.label}: {option['order_quantity']} at "
        f"{option['unit_price']} = {_amount(option['cost'], currency)}, "
        f"{shown(option['supplier_part_number'])}{packaging}, {shown(option['manufacturer'])}, "
        f"stock {shown(option['stock'])}, lifecycle {shown(option['lifecycle'])}{third_party}"
    )
    yield from (f"    note: {note}" for note in option["notes"])


def lines(items: Sequence[Mapping[str, Any]], currency: str | None) -> Iterator[str]:
    """
    The lines of a cart or an order.
    """
    for item in items:
        yield (
            f"  {shown(item['quantity'])} x {shown(item['supplier_part_number'])}"
            f" at {shown(item['unit_price'])} = {_amount(item['total'], currency)}"
            f"  {item['description'] or ''}".rstrip()
        )
        if item["problem"]:
            yield f"    problem: {item['problem']}"
        yield from (f"    note: {note}" for note in item["notes"])


def cart(document: Mapping[str, Any]) -> Iterator[str]:
    """
    A cart.
    """
    found = document["cart"]
    yield f"cart {found['cart_id']}, total {_amount(found['total'], found['currency'])}"
    yield from lines(found["lines"], found["currency"])
    yield from (f"  note: {note}" for note in found["notes"])
    if found["url"]:
        yield f"  see it at {found['url']}"
    yield f"  next: {document['next']}"


def choices(document: Mapping[str, Any]) -> Iterator[str]:
    """
    The shipping and payment methods for a cart.
    """
    for kind in ("shipping", "payment"):
        yield f"--{kind}"
        for choice in document[kind]:
            cost = "" if choice["cost"] is None else f"  {choice['cost']:.2f}"
            yield f"  {choice['code']}  {choice['name']}{cost}"


def preview(document: Mapping[str, Any]) -> Iterator[str]:
    """
    What an order would be, and how to place it.
    """
    order = document["order"]
    currency = order["currency"]
    yield "This is a preview. Nothing has been ordered."
    yield from lines(order["lines"], currency)
    for name, key in (
        ("parts", "merchandise_total"),
        ("shipping", "shipping_cost"),
        ("tax", "tax"),
        ("fees", "fees"),
        ("TOTAL", "total"),
    ):
        yield f"  {name}: {_amount(order[key], currency)}"
    yield f"  ship to: {shown(order['ship_to'])}"
    yield f"  by: {shown(order['shipping'])}, paid with: {shown(order['payment'])}"
    yield "Once the user has approved this order, this command spends the money:"
    yield f"  {document['place_command']}"


def order(document: Mapping[str, Any]) -> Iterator[str]:
    """
    An order that was placed.
    """
    yield from _placed(document["order"])


def label(document: Mapping[str, Any]) -> Iterator[str]:
    """
    What a barcode stands for.
    """
    read = document["label"]
    yield (
        f"{shown(read['quantity'])} x {shown(read['supplier_part_number'])}"
        f"  {shown(read['manufacturer_part_number'])}  {shown(read['manufacturer'])}"
    )
    yield f"  {shown(read['description'])}"
    for name in ("order_id", "lot_code", "date_code", "country_of_origin"):
        if read[name]:
            yield f"  {name.replace('_', ' ').replace(' id', '')}: {read[name]}"


def orders(document: Mapping[str, Any]) -> Iterator[str]:
    """
    The orders of an account.
    """
    yield from (f"note: {note}" for note in document["notes"])
    for placed in document["orders"]:
        yield from _placed(placed)
    if not document["orders"]:
        yield "no orders in that time"


def _placed(placed: Mapping[str, Any]) -> Iterator[str]:
    day = f" of {placed['placed_on']}" if placed["placed_on"] else ""
    yield (
        f"order {placed['order_id']}{day}: {shown(placed['status'])}, "
        f"total {_amount(placed['total'], placed['currency'])}"
    )
    yield from lines(placed["lines"], placed["currency"])
    yield from (f"  note: {note}" for note in placed["notes"])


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
        if entry["missing_for_orders"]:
            yield f"  for carts and orders: needs {', '.join(entry['missing_for_orders'])}"
