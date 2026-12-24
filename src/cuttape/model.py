"""
The result formats that every supplier's answers are converted to.

None means unknown: the supplier left the value out or sent something unreadable. A stock of
0 is only what a supplier stated.
"""

from __future__ import annotations

import re
import unicodedata
from dataclasses import dataclass, field
from datetime import UTC, datetime
from enum import StrEnum
from typing import TYPE_CHECKING, Any, NamedTuple

if TYPE_CHECKING:
    from collections.abc import Iterable, Sequence


class PriceBreak(NamedTuple):
    """
    The unit price from `quantity` pieces on. In JSON it is the pair [quantity, unit_price].
    """

    quantity: int
    unit_price: float | None


@dataclass(frozen=True)
class Offer:
    """
    One way to order a part, such as one packaging.
    """

    supplier_part_number: str | None
    packaging: str | None
    stock: int | None
    min_order_quantity: int | None
    # The quantity ordered has to be a multiple of this.
    order_multiple: int | None
    # Sold and shipped by a third party through the supplier.
    marketplace: bool | None
    price_breaks: list[PriceBreak]


@dataclass(frozen=True)
class Part:
    """
    One manufacturer part.
    """

    manufacturer: str | None
    manufacturer_part_number: str | None
    description: str | None
    # The most that one offer can supply. An order is filled from one offer.
    stock: int | None
    # The manufacturer's, for pieces beyond the stock.
    lead_time_days: int | None
    # In the supplier's words, such as "Active" or "Obsolete".
    lifecycle: str | None
    product_url: str | None
    datasheet_url: str | None
    offers: list[Offer]
    # What the supplier says about buying it, such as a region limit or a replacement.
    notes: list[str] = field(default_factory=list)
    # Ratings and dimensions by name, in the supplier's words. None where cuttape gets none.
    parameters: dict[str, str] | None = None
    # The supplier's category, the narrowest it states.
    category: str | None = None


@dataclass(frozen=True)
class Matches:
    """
    What one supplier answered to a lookup.
    """

    # Matches at the supplier, of which `parts` can be the first few.
    total_matches: int | None
    # ISO 8601, UTC.
    retrieved_at: str
    # How old the supplier says its data can be; None when it says nothing.
    may_be_stale_hours: int | None
    # Of all prices.
    currency: str | None
    # What the user should know about how the answer came about.
    notes: list[str]
    parts: list[Part]


class FileKind(StrEnum):
    """
    What a file of a part is for.
    """

    DATASHEET = "datasheet"
    CAD = "cad"
    IMAGE = "image"
    # Drawings, change notices, certificates and the like.
    DOCUMENT = "document"


@dataclass(frozen=True)
class RemoteFile:
    """
    A file a supplier has for a part. It has a public `url`, or a `path` in the supplier's API.
    """

    kind: FileKind
    # What tells files of one kind apart, such as "3-D STEP".
    label: str
    url: str | None = None
    path: str | None = field(default=None, repr=False)


@dataclass(frozen=True)
class PartFiles:
    """
    The files of one part. `number` is the part's own when it is not the one asked for, and
    `notes` then say so.
    """

    number: str
    notes: list[str]
    files: list[RemoteFile]


class RelatedKind(StrEnum):
    """
    What to look for around a part.
    """

    SUBSTITUTES = "substitutes"
    # Parts that mate with it or complete it, what it is for, and kits with it.
    ACCESSORIES = "accessories"


@dataclass(frozen=True)
class RelatedPart:
    """
    A part that the supplier links to another one.
    """

    # In the supplier's words, such as "Similar" or "mating part".
    relation: str
    manufacturer: str | None
    manufacturer_part_number: str | None
    description: str | None
    # The most that one packaging has.
    stock: int | None
    # For the smallest quantity.
    unit_price: float | None
    supplier_part_numbers: list[str]
    product_url: str | None


@dataclass(frozen=True)
class Related:
    """
    The parts around the one part `number`, which is the supplier's own number of it.
    """

    number: str
    retrieved_at: str
    currency: str | None
    notes: list[str]
    parts: list[RelatedPart]


@dataclass(frozen=True)
class CartLine:
    """
    One line of a cart as the supplier has it.
    """

    supplier_part_number: str | None
    description: str | None
    quantity: int | None
    unit_price: float | None
    total: float | None
    # Why the supplier did not take the line, or None.
    problem: str | None
    # What else the supplier says about the line.
    notes: list[str] = field(default_factory=list)


@dataclass(frozen=True)
class Cart:
    """
    A cart at a supplier.
    """

    cart_id: str
    currency: str | None
    total: float | None
    lines: list[CartLine]
    # Where a person can see it.
    url: str | None
    notes: list[str]


@dataclass(frozen=True)
class Choice:
    """
    A shipping or payment method: what to pass to choose it, its name, and its cost.
    """

    code: str
    name: str
    cost: float | None


@dataclass(frozen=True)
class OrderPreview:
    """
    What an order of a cart would be. Nothing has been ordered.
    """

    cart_id: str
    currency: str | None
    lines: list[CartLine]
    merchandise_total: float | None
    shipping_cost: float | None
    tax: float | None
    fees: float | None
    total: float | None
    ship_to: str | None
    shipping: str | None
    payment: str | None


@dataclass(frozen=True)
class OrderState:
    """
    An order that was placed.
    """

    order_id: str
    status: str | None
    currency: str | None
    total: float | None
    lines: list[CartLine]
    notes: list[str] = field(default_factory=list)
    # The date it was placed, as YYYY-MM-DD.
    placed_on: str | None = None


@dataclass(frozen=True)
class Orders:
    """
    The orders of a time span, the newest first.
    """

    notes: list[str]
    orders: list[OrderState]


@dataclass(frozen=True)
class Label:
    """
    What the barcode on the bag of a part says. Older barcodes have only the part and the
    quantity.
    """

    supplier_part_number: str | None
    manufacturer: str | None
    manufacturer_part_number: str | None
    description: str | None
    # As packed. The bag can hold fewer by now.
    quantity: int | None
    order_id: str | None
    lot_code: str | None
    date_code: str | None
    country_of_origin: str | None


def makers(parts: Iterable[Part]) -> list[str]:
    """
    The distinct manufacturers of parts, without those that are not stated.
    """
    return list(dict.fromkeys(p.manufacturer for p in parts if p.manufacturer))


def made_by(part: Part, manufacturer: str | None) -> bool:
    """
    Whether a part can be by this manufacturer. An unknown one is not ruled out.
    """
    return not manufacturer or not part.manufacturer or same_maker(manufacturer, part.manufacturer)


def same_maker(one: str, other: str) -> bool:
    """
    Whether two names agree as far as they go: "Vishay" is "Vishay / Dale" too. Whole words
    count, since "onsemi" is also in "Anbon Semiconductor".
    """
    first, second = (f" {' '.join(_words(name))} " for name in (one, other))
    return first in second or second in first


def different_makers(names: Iterable[str]) -> list[str]:
    """
    `names` without those that can be one company with a name before them.
    """
    kept: list[str] = []
    for name in names:
        if not any(same_maker(name, k) for k in kept):
            kept.append(name)
    return kept


def shared_name(names: Sequence[str]) -> str:
    """
    The words that all names begin with, such as "JST" of "JST Commercial" and "JST Sales
    America Inc.". Empty when they begin differently.
    """
    count = 0
    for words in zip(*map(_words, names), strict=False):
        if len(set(words)) > 1:
            break
        count += 1
    return " ".join(re.findall(r"\w+", names[0])[:count]) if names else ""


def _words(name: str) -> list[str]:
    """
    The words of a name without case and accents.
    """
    plain = unicodedata.normalize("NFKD", name)
    return re.findall(r"\w+", "".join(c for c in plain if not unicodedata.combining(c)).casefold())


def timestamp(now: float) -> str:
    """
    A Unix time as ISO 8601 in UTC, to the second.
    """
    return datetime.fromtimestamp(now, UTC).strftime("%Y-%m-%dT%H:%M:%SZ")


def text(value: Any) -> str | None:
    """
    A non-blank string, or None.
    """
    return (value.strip() or None) if isinstance(value, str) else None


def url(value: Any) -> str | None:
    """
    A web address, with the scheme added that some suppliers leave out.
    """
    address = text(value)
    if address and address.startswith("//"):
        address = f"https:{address}"
    return address if address and address.startswith(("https://", "http://")) else None


def count(value: Any) -> int | None:
    """
    A whole number of 0 or more, from a number or a string such as "12" or "1,234".
    """
    if isinstance(value, str) and re.fullmatch(r"\d+|\d{1,3}(,\d{3})+", value.strip(), re.ASCII):
        return int(value.replace(",", ""))
    if isinstance(value, float) and value.is_integer():
        value = int(value)
    if isinstance(value, int) and not isinstance(value, bool) and value >= 0:
        return value
    return None


def positive(value: Any) -> int | None:
    """
    `count` for quantities where 0 has no meaning.
    """
    return count(value) or None


def money(value: Any) -> float | None:
    """
    An amount of 0 or more.
    """
    if isinstance(value, int | float) and not isinstance(value, bool) and value >= 0:
        return float(value)
    return None


def price(value: Any) -> float | None:
    """
    A unit price above 0. A 0 stands for a price that is not stated.
    """
    return money(value) or None


def mapping(value: Any) -> dict[str, Any]:
    """
    A JSON object, or an empty one.
    """
    return value if isinstance(value, dict) else {}


def mappings(value: Any) -> list[dict[str, Any]]:
    """
    The objects in a JSON array, or an empty list.
    """
    return [item for item in value if isinstance(item, dict)] if isinstance(value, list) else []


def literal_key(number: str) -> str:
    """
    What two spellings of a part number share when they differ only in case.
    """
    return number.strip().casefold()


def loose_key(number: str) -> str:
    """
    What two spellings share when they also differ in punctuation, such as "AC-C13 NA" and
    "AC-C13-NA". Different parts can share it too: "DS1307" and "DS1307+". A point between
    digits is kept, since "10.0K" and "100K" are different values.
    """
    folded = unicodedata.normalize("NFKC", number).casefold()
    return re.sub(r"(?<!\d)\.|\.(?!\d)|[^\w.]|_", "", folded)
