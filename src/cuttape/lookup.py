"""
One query at one or more suppliers, and the document the CLI and the MCP tools return.
"""

from __future__ import annotations

import dataclasses
import itertools
import math
import re
import unicodedata
from concurrent.futures import ThreadPoolExecutor
from enum import StrEnum
from typing import TYPE_CHECKING, Any

from cuttape import model, suppliers
from cuttape.errors import Code, SupplierError

if TYPE_CHECKING:
    from collections.abc import Callable, Iterator, Sequence

DEFAULT_LIMIT = 10
MAX_LIMIT = 50
# Each word left out of a search that found nothing is one more call.
_MAX_DROPPED = 3
# How suppliers write sizes and values. DigiKey often finds "6.00mm" but not "6mm".
WORDING = 'M3X0.5, 6.00mm, 0.236", 0.1uF, 10 kOhms, 700 mA'


# Words of a search that say nothing about a part.
_FILLERS = {"a", "and", "for", "in", "of", "or", "the", "to", "with"}


class Status(StrEnum):
    """
    How a lookup went, over all suppliers asked.
    """

    FOUND = "found"
    NO_MATCH = "no_match"
    # Some suppliers failed. The others answered, with or without matches.
    PARTIAL = "partial"
    FAILED = "failed"


def search(  # noqa: PLR0913 - the options of a search
    clients: Sequence[Any],
    keywords: str,
    limit: int = DEFAULT_LIMIT,
    *,
    in_stock: bool,
    category: str | None = None,
    parameters: bool = False,
    offers: bool = True,
) -> dict[str, Any]:
    """
    A keyword search as a JSON document, with up to `limit` parts of each supplier. Their
    `parameters` are long, so they are left out unless asked for. Without `offers`, each part
    is only what `_brief` keeps.

    `category` has words of the names of categories, for suppliers that can search in those.
    When nothing fits all keywords, the first few of them are searched for.
    """

    def ask(client: Any) -> tuple[model.Matches, str]:
        find = suppliers.need(client, "search").search
        notes, where = _in_category(client, category) if category else ([], {})
        matches, words = find(keywords, limit, in_stock=in_stock, **where), keywords
        for shorter in _shorter(keywords):
            if matches.total_matches != 0:
                break
            matches, words = find(shorter, limit, in_stock=in_stock, **where), shorter
        if words != keywords and matches.parts:
            notes.append(f'Nothing fits every word. These parts fit "{words}".')
        return dataclasses.replace(matches, notes=[*notes, *matches.notes]), words

    document, used = _ask_all(clients, keywords, ask)
    for result, words in zip(document["results"], used, strict=True):
        if result["error"] is None and words is not None:
            missing = _missing_words(words, result["parts"])
            result["notes"] += _search_notes(result, limit, missing, in_stock=in_stock)
            if not parameters:
                for found in result["parts"]:
                    del found["parameters"]
            if not offers:
                result["parts"] = [_brief(found) for found in result["parts"]]
    return document


def _in_category(client: Any, words: str) -> tuple[list[str], dict[str, Any]]:
    """
    A note on where a supplier searches, and what its search needs for that.
    """
    if not isinstance(client, suppliers.FEATURES["categories"]):
        return [f"{client.label} has no search by category, so these are from all of them."], {}
    found = client.categories(words)
    return [f"Only in the category {'; '.join(found.values())}."], {"categories": list(found)}


def _shorter(keywords: str) -> Iterator[str]:
    """
    The keywords without the last word, the last two and so on, as long as two are left.
    """
    words = keywords.split()
    for dropped in range(1, min(_MAX_DROPPED, len(words) - 2) + 1):
        yield " ".join(words[:-dropped])


def _brief(part: dict[str, Any]) -> dict[str, Any]:
    """
    What it takes to choose among many parts: what a part is, its stock, and the offer that
    allows the smallest order.
    """
    kept = (
        "manufacturer",
        "manufacturer_part_number",
        "description",
        "category",
        "stock",
        "lifecycle",
    )
    brief = {key: part[key] for key in kept}
    # Usually without a value, or not asked for.
    brief |= {key: part[key] for key in ("notes", "parameters") if part.get(key)}
    offers = sorted(part["offers"], key=_order_size)
    if not offers:
        return {**brief, "smallest_order": None, "other_offers": 0}
    first = offers[0]
    prices = first["price_breaks"]
    smallest = {
        "supplier_part_number": first["supplier_part_number"],
        "quantity": first["min_order_quantity"],
        "unit_price": prices[0][1] if prices else None,
        "marketplace": first["marketplace"],
    }
    return {**brief, "smallest_order": smallest, "other_offers": len(offers) - 1}


def _order_size(offer: dict[str, Any]) -> tuple[bool, float, bool, float]:
    """
    Sorts offers: those in stock first, then by the least one can buy, then by who sells it and
    the price.
    """
    prices = offer["price_breaks"]
    price = prices[0][1] if prices else None
    return (
        offer["stock"] == 0,
        offer["min_order_quantity"] or math.inf,
        bool(offer["marketplace"]),
        math.inf if price is None else price,
    )


def part(
    clients: Sequence[Any],
    number: str,
    others: Sequence[str] = (),
    manufacturer: str | None = None,
) -> dict[str, Any]:
    """
    An exact part number lookup as a JSON document, of one manufacturer if it is given.
    `others` are suppliers that could have been asked too.
    """

    def ask(client: Any) -> tuple[model.Matches, list[str]]:
        matches = suppliers.need(client, "part").part(number)
        found = model.makers(matches.parts) if manufacturer else []
        return _only_by(manufacturer, matches), found

    document, makers_by_supplier = _ask_all(clients, number, ask)
    left_out = [maker for found in makers_by_supplier if found for maker in found]
    if document["status"] == Status.NO_MATCH:
        also = f" Not asked: {', '.join(others)}." if others else ""
        if left_out:
            names = ", ".join(sorted(model.different_makers(left_out)))
            document["hint"] = (
                f'No supplier asked names "{manufacturer}" as the maker of this number, but these: '
                f"{names}. If one of them is the one you mean, use that name.{also}"
            )
        else:
            document["hint"] = (
                f"No supplier asked has this number.{also} Or search by keywords, with the start "
                "of the number or a description."
            )
    return document


def _only_by(manufacturer: str | None, matches: model.Matches) -> model.Matches:
    """
    The matches without those another manufacturer makes, and with a note that names these.
    """
    kept = [p for p in matches.parts if model.made_by(p, manufacturer)]
    notes = list(matches.notes)
    if others := model.makers(p for p in matches.parts if p not in kept):
        notes.append(f'Not by "{manufacturer}", so left out: the parts of {", ".join(others)}.')
    if manufacturer and any(p.manufacturer is None for p in kept):
        notes.append(f'The manufacturer is not stated: check that it is "{manufacturer}".')
    return dataclasses.replace(matches, total_matches=len(kept), notes=notes, parts=kept)


def related(client: Any, number: str, kind: model.RelatedKind, limit: int) -> dict[str, Any]:
    """
    The parts a supplier links to one part, as a JSON document.

    Raises `SupplierError` when the supplier has no such links or the lookup fails.
    """
    found = suppliers.need(client, "related").related(number, kind, limit)
    status = Status.FOUND if found.parts else Status.NO_MATCH
    return {
        "status": str(status),
        "supplier": client.name,
        "kind": str(kind),
        **dataclasses.asdict(found),
        "notes": [*found.notes, *client.quota_notes()],
    }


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


def _ask_all[T](
    clients: Sequence[Any], query: str, ask: Callable[[Any], tuple[model.Matches, T]]
) -> tuple[dict[str, Any], list[T | None]]:
    """
    Each supplier's result: the fields of `Matches`, or its `error` alone when it failed,
    paired with each call's auxiliary value (or None when it failed).
    """

    def result(client: Any) -> tuple[dict[str, Any], T | None]:
        try:
            matches, extra = ask(client)
        except (SupplierError, OSError) as e:
            return {"supplier": client.name, "error": failure(e)}, None
        answer = {"supplier": client.name, "error": None, **dataclasses.asdict(matches)}
        answer["notes"] = [*matches.notes, *client.quota_notes()]
        return answer, extra

    with ThreadPoolExecutor(max_workers=len(clients)) as pool:
        outcomes = list(pool.map(result, clients))
    results = [entry for entry, _ in outcomes]
    extras = [extra for _, extra in outcomes]
    return {"status": str(_status(results)), "query": query, "results": results}, extras


def _status(results: Sequence[dict[str, Any]]) -> Status:
    answered = [r for r in results if r["error"] is None]
    if not answered:
        return Status.FAILED
    if len(answered) < len(results):
        return Status.PARTIAL
    return Status.FOUND if any(r["parts"] for r in answered) else Status.NO_MATCH


def _missing_words(keywords: str, parts: Sequence[dict[str, Any]]) -> list[str]:
    """
    The words of a search that no part has in its manufacturer, number, description or
    parameters.

    Suppliers return such parts too: Mouser when only some words fit, and DigiKey when a word
    is inside one of its own order numbers.
    """
    shown = [
        " ".join(
            [
                *(
                    part[key] or ""
                    for key in ("manufacturer", "manufacturer_part_number", "description")
                ),
                *itertools.chain(*(part["parameters"] or {}).items()),
            ]
        )
        for part in parts
    ]
    own = {_spelling(o["supplier_part_number"] or "") for p in parts for o in p["offers"]}
    return [
        word
        for word in dict.fromkeys(keywords.split())
        if parts
        and word.casefold() not in _FILLERS
        and _spelling(word) not in own
        and not any(_has(text, word) for text in shown)
    ]


def _has(text: str, word: str) -> bool:
    """
    Whether a text has a word in any spelling. One that begins with a digit is a value or a
    size, so it does not count inside a longer one: "5V" is not in "15V", nor "1uF" in "0.1uF".
    """
    if not word[:1].isdigit():
        return any(form in _spelling(text) for form in _forms(_spelling(word)))
    runs = re.findall(r"[\d.]+|[^\W\d_]+", _symbols(word))
    pattern = r"[\W_]*".join(map(re.escape, runs))
    return re.search(rf"(?<![\d.]){pattern}", _symbols(text)) is not None


def _forms(word: str) -> list[str]:
    """
    A word and what it can be the plural of: "switches", "batteries", "pulleys".
    """
    forms = [word]
    for ending, singular in (("s", ""), ("es", ""), ("ies", "y")):
        if re.search(rf"[a-z]{{3}}{ending}$", word):
            forms.append(word.removesuffix(ending) + singular)
    return forms


def _spelling(text: str) -> str:
    """
    What spellings of a word share.
    """
    return model.loose_key(_symbols(text))


def _symbols(text: str) -> str:
    """
    `text` in lower case, with "u" for the micro sign and "ohm" for the ohm sign.
    """
    folded = unicodedata.normalize("NFKC", text).casefold()
    return folded.replace("\N{GREEK SMALL LETTER MU}", "u").replace(
        "\N{GREEK SMALL LETTER OMEGA}", "ohm"
    )


def _search_notes(
    result: dict[str, Any], limit: int, missing: Sequence[str], *, in_stock: bool
) -> list[str]:
    """
    What to do about a search that found nothing, something else, or more than it shows.
    `missing` are the words that no part shown has.
    """
    loose = []
    if missing:
        words = ", ".join(f'"{word}"' for word in missing)
        # Only what has a digit can be a size or a value.
        has_value = any(re.search(r"\d", word) for word in missing)
        advice = f", or write sizes and values the way suppliers do: {WORDING}" if has_value else ""
        loose = [
            f"In no number or description shown: {words}. These can be other kinds of parts. "
            f"Try fewer or other words, or a category{advice}."
        ]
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
            "Nothing fits every word, which does not prove that the supplier has no such part. "
            f"Use fewer words, or write sizes and values the way suppliers do: {WORDING}."
        )
    elif total is not None and total <= max(shown, limit if shown < limit else 0):
        # All are here, apart from those the in-stock filter took away.
        return loose
    elif shown < limit:
        note = "There can be more matches in stock. Raise the limit or add words."
    elif total is not None and total <= MAX_LIMIT:
        note = f"{count} matches are shown. Raise the limit to {total} to see all."
    elif missing:
        # More words would not help.
        return loose
    else:
        note = f"{count} matches are shown. Add words to narrow the search."
    return [*loose, note]
