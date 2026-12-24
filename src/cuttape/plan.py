"""
Which suppliers to order a list of parts from.

Each part is looked up at each supplier, which gives at most one option per supplier: the
cheapest way to buy enough there. The plans are then the choices between few orders and low
cost. Shipping, tax and fees are not in the lookups, so no total has them.
"""

from __future__ import annotations

import dataclasses
import re
import threading
import time
from concurrent.futures import ThreadPoolExecutor
from dataclasses import dataclass, field
from itertools import combinations
from typing import TYPE_CHECKING, Any

from cuttape import model
from cuttape.errors import Code, SupplierError
from cuttape.lookup import Status, failure

if TYPE_CHECKING:
    from collections.abc import Callable, Collection, Iterable, Iterator, Sequence

MAX_PARTS = 100
MAX_QUANTITY = 999_999_999
# A list can be longer than the calls a supplier allows per minute (seconds).
_LONGEST_WAIT_S = 65.0
_TRIES = 3
# Failures that are about one part. After any other, the supplier is not asked again.
_ABOUT_THE_PART = {Code.INVALID_QUERY, Code.NOT_FOUND}
# These can be. The supplier has failed when it answers no part in another way.
_MAYBE_ABOUT_THE_PART = {Code.REJECTED, Code.BAD_RESPONSE}
_NOT_LOOKED_UP = "not looked up"


@dataclass(frozen=True)
class Wanted:
    """
    A part to buy. `manufacturer` is needed when several use the number.
    """

    part_number: str
    quantity: int
    manufacturer: str | None = None


@dataclass(frozen=True)
class Option:
    """
    The cheapest way to buy enough of a part at one supplier.
    """

    supplier: str
    supplier_part_number: str | None
    manufacturer: str | None
    manufacturer_part_number: str | None
    packaging: str | None
    # Can be more than wanted: for a minimum, or because a price break makes more cost less.
    order_quantity: int
    unit_price: float
    cost: float
    # None when the supplier does not state it. Otherwise it is enough.
    stock: int | None
    marketplace: bool | None
    lifecycle: str | None
    notes: list[str]
    currency: str | None = None


@dataclass
class _Answers:
    """
    What one supplier said: for each part an option, or the reason why there is none.
    """

    supplier: str
    error: dict[str, Any] | None = None
    currency: str | None = None
    # Of the first answer, the oldest.
    retrieved_at: str | None = None
    may_be_stale_hours: int | None = None
    parts: list[Option | str] = field(default_factory=list)
    # Who makes what it lists under each number, also when it is sold out.
    makers: list[list[str]] = field(default_factory=list)


@dataclass(frozen=True)
class _Plan:
    suppliers: tuple[str, ...]
    # The supplier of each part, or None where none of `suppliers` has it.
    chosen: tuple[str | None, ...]
    # Scalar total when all orders share one currency; None for mixed-currency plans.
    total: float | None
    # Each part from a third party counts as one of its own, since offers do not name the seller.
    shipments: int
    currency: str | None = None
    # Per-currency subtotals, ordered by supplier preference.
    totals: tuple[tuple[str, float], ...] = ()

    @property
    def missing(self) -> int:
        return self.chosen.count(None)


def parse(lines: Sequence[str]) -> list[Wanted]:
    """
    Lines such as "NE555P=10" or "BSS138=10:onsemi".
    """
    wanted = []
    for line in lines:
        match = re.fullmatch(
            r"\s*(\S.*?)\s*=\s*([1-9]\d{0,8})\s*(?::\s*(\S.*?)\s*)?", line, re.ASCII
        )
        if not match:
            raise SupplierError(
                Code.INVALID_QUERY, f'"{line}" is not of the form NUMBER=QUANTITY[:MANUFACTURER]'
            )
        wanted.append(Wanted(match[1], int(match[2]), match[3]))
    return wanted


class PlanCancelledError(Exception):
    """
    A plan was canceled before all lookups finished.
    """


class _Tracker:
    """
    Shared sleep, progress reporting and cancellation state across supplier threads.
    """

    def __init__(
        self,
        total: int,
        sleep: Callable[[float], None],
        on_progress: Callable[[int, int, str], None] | None,
        cancelled: threading.Event | None,
    ) -> None:
        self._total = total
        self._sleep = sleep
        self._on_progress = on_progress
        self._cancelled = cancelled
        self._done = 0
        self._lock = threading.Lock()

    def check_cancelled(self) -> None:
        if self._cancelled and self._cancelled.is_set():
            raise PlanCancelledError

    def wait(self, seconds: float, message: str) -> None:
        self.check_cancelled()
        if self._on_progress:
            with self._lock:
                done = self._done
            self._on_progress(done, self._total, message)
        if self._cancelled and self._sleep is time.sleep:
            if self._cancelled.wait(seconds):
                raise PlanCancelledError
        else:
            self._sleep(seconds)
            self.check_cancelled()

    def step(self, message: str) -> None:
        with self._lock:
            self._done += 1
            done = self._done
        if self._on_progress:
            self._on_progress(done, self._total, message)


def plan(
    clients: Sequence[Any],
    wanted: Sequence[Wanted],
    sleep: Callable[[float], None] = time.sleep,
    *,
    on_progress: Callable[[int, int, str], None] | None = None,
    cancelled: threading.Event | None = None,
) -> dict[str, Any]:
    """
    The ways to buy the parts from the suppliers, the preferred of which comes first, as a
    JSON document. Its first plan leaves the fewest parts out, with the fewest shipments for that.

    Waits when a supplier's calls per minute are used up, so a long list can take minutes.
    """
    wanted = _merged(wanted)
    if not 1 <= len(wanted) <= MAX_PARTS:
        raise SupplierError(Code.INVALID_QUERY, f"a plan takes 1 to {MAX_PARTS} parts")
    tracker = _Tracker(len(clients) * len(wanted), sleep, on_progress, cancelled)
    with ThreadPoolExecutor(max_workers=len(clients)) as pool:
        answers = list(pool.map(lambda client: _ask(client, wanted, tracker), clients))
    currencies = {a.supplier: a.currency for a in answers}
    priced_currencies = {a.currency for a in answers if any(isinstance(p, Option) for p in a.parts)}
    currency = priced_currencies.pop() if len(priced_currencies) == 1 else None
    options = [
        {a.supplier: o for a in answers if isinstance(o := a.parts[i], Option)}
        for i in range(len(wanted))
    ]
    plans = _plans(options, [a.supplier for a in answers], currencies)
    return {
        "status": str(_status(answers, plans)),
        "currency": currency,
        "suppliers": [
            {
                "supplier": a.supplier,
                "currency": a.currency,
                "error": a.error,
                "retrieved_at": a.retrieved_at,
                "may_be_stale_hours": a.may_be_stale_hours,
            }
            for a in answers
        ],
        "plans": [_shown(p, wanted, options, currencies) for p in plans],
        "parts": [
            {
                **dataclasses.asdict(part),
                "options": [dataclasses.asdict(o) for o in options[i].values()],
                "unavailable": [
                    {"supplier": a.supplier, "reason": reason}
                    for a in answers
                    if isinstance(reason := a.parts[i], str)
                ],
                "notes": _part_notes(part, [m for a in answers for m in a.makers[i]])
                if options[i]
                else [],
            }
            for i, part in enumerate(wanted)
        ],
    }


def _part_notes(part: Wanted, makers: Iterable[str]) -> list[str]:
    """
    A warning when suppliers list different parts under one number.
    """
    different = model.different_makers(makers)
    if part.manufacturer or len(different) < 2:  # noqa: PLR2004
        return []
    if shared := model.shared_name(different):
        advice = f'If they are one company, "{shared}" as the manufacturer stands for all of them.'
    else:
        advice = "If these are not one company, name the one you want."
    return [f"The suppliers name different manufacturers: {', '.join(different)}. {advice}"]


def _merged(wanted: Iterable[Wanted]) -> list[Wanted]:
    """
    Each part once, with all the pieces wanted: a price break counts for them together.
    """
    parts: dict[tuple[str, str], Wanted] = {}
    for part in wanted:
        key = (model.literal_key(part.part_number), model.loose_key(part.manufacturer or ""))
        before = parts.get(key)
        parts[key] = (
            dataclasses.replace(before, quantity=before.quantity + part.quantity)
            if before
            else part
        )
    return list(parts.values())


def _ask(client: Any, wanted: Sequence[Wanted], tracker: _Tracker) -> _Answers:
    answers = _Answers(client.name)
    refused: list[SupplierError] = []
    for part in wanted:
        tracker.check_cancelled()
        makers: list[str] = []
        answers.makers.append(makers)
        if answers.error:
            answers.parts.append(_NOT_LOOKED_UP)
            tracker.step(f"{client.name}: skipped {part.part_number}")
            continue
        try:
            matches = _look_up(client, part.part_number, tracker)
        except (SupplierError, OSError) as e:
            if isinstance(e, SupplierError) and e.code in _ABOUT_THE_PART | _MAYBE_ABOUT_THE_PART:
                answers.parts.append(e.message)
                if e.code in _MAYBE_ABOUT_THE_PART:
                    refused.append(e)
            else:
                answers.error = failure(e)
                answers.parts.append(_NOT_LOOKED_UP)
            tracker.step(f"{client.name}: {part.part_number}")
            continue
        answers.retrieved_at = answers.retrieved_at or matches.retrieved_at
        ages = (answers.may_be_stale_hours, matches.may_be_stale_hours)
        answers.may_be_stale_hours = max(filter(None, ages), default=None)
        makers += model.makers(matches.parts)
        found = _option(client.name, matches, part)
        if isinstance(found, Option):
            if answers.currency not in {None, matches.currency}:
                found = f"priced in {matches.currency}"
            else:
                answers.currency = matches.currency
        answers.parts.append(found)
        tracker.step(f"{client.name}: {part.part_number}")
    if len(refused) == len(wanted):
        answers.error = failure(refused[0])
        answers.parts = [_NOT_LOOKED_UP for _ in wanted]
    return answers


def _look_up(client: Any, number: str, tracker: _Tracker) -> model.Matches:
    for _ in range(_TRIES - 1):
        tracker.check_cancelled()
        try:
            return client.part(number)
        except SupplierError as e:
            wait = e.retry_after_s
            if e.code is not Code.RATE_LIMITED or wait is None or wait > _LONGEST_WAIT_S:
                raise
            tracker.wait(wait, f"Waiting {wait:.0f}s for {client.name} rate limit ({number})")
    tracker.check_cancelled()
    return client.part(number)


def _option(supplier: str, matches: model.Matches, wanted: Wanted) -> Option | str:
    """
    The cheapest way to buy the part, or why there is none.
    """
    if not matches.parts:
        return ". ".join(["no such part", *matches.notes])
    parts = [p for p in matches.parts if model.made_by(p, wanted.manufacturer)]
    if not parts:
        return f'made by {", ".join(model.makers(matches.parts))}, not "{wanted.manufacturer}"'
    ways = [
        (part, offer, way)
        for part in parts
        for offer in part.offers
        for way in _ways(offer, wanted.quantity)
    ]
    enough = [w for w in ways if w[1].stock is None or w[1].stock >= w[2][0]]
    if not enough:
        return _reason(parts, wanted.quantity, priced=bool(ways))
    if not wanted.manufacturer and (said := _ambiguous_makers(parts, enough)):
        return said
    part, offer, (quantity, price) = min(enough, key=_expense)
    return Option(
        supplier=supplier,
        supplier_part_number=offer.supplier_part_number,
        manufacturer=part.manufacturer,
        manufacturer_part_number=part.manufacturer_part_number,
        packaging=offer.packaging,
        order_quantity=quantity,
        unit_price=price,
        cost=round(quantity * price, 4),
        stock=offer.stock,
        marketplace=offer.marketplace,
        lifecycle=part.lifecycle,
        notes=[*matches.notes, *part.notes],
        currency=matches.currency,
    )


def _ambiguous_makers(
    parts: Sequence[model.Part], enough: Sequence[tuple[model.Part, model.Offer, tuple[int, float]]]
) -> str | None:
    """
    A reason to refuse when several parts share a number and may be by different manufacturers,
    including listings whose manufacturer is not stated.
    """
    makers = model.different_makers(model.makers(parts))
    has_unknown = any(p.manufacturer is None for p in parts)
    if len(makers) <= 1 and not (len(parts) > 1 and has_unknown):
        return None
    if not makers:
        return "several parts use this number without naming their manufacturer"
    # The cheapest is often a copy with other ratings, and the only one in stock can be
    # another product.
    able = model.different_makers(model.makers(p for p, _, _ in enough))
    unknown_able = any(p.manufacturer is None for p, _, _ in enough)
    able_shown = [*able, *(["an unstated manufacturer"] if unknown_able else [])]
    said = f"several manufacturers use this number, name one: {', '.join(able_shown)}"
    others = [m for m in makers if not any(model.same_maker(m, a) for a in able)]
    if has_unknown and not unknown_able:
        others.append("an unstated manufacturer")
    if others:
        said += f". Listed too, but not to be had in this quantity: {', '.join(others)}"
    return said


def _ways(offer: model.Offer, wanted: int) -> Iterator[tuple[int, float]]:
    """
    Quantities that can be ordered and are enough, with their unit prices: the smallest one,
    and those where a lower price begins.
    """
    breaks = sorted(offer.price_breaks)
    if not breaks:
        return
    multiple = offer.order_multiple or 1
    least = max(wanted, offer.min_order_quantity or 1, breaks[0].quantity)
    for quantity in [least, *(b.quantity for b in breaks if b.quantity > least)]:
        ordered = -(-quantity // multiple) * multiple
        price = next(b.unit_price for b in reversed(breaks) if b.quantity <= ordered)
        if price is not None:
            yield ordered, price


def _expense(way: tuple[model.Part, model.Offer, tuple[int, float]]) -> tuple[Any, ...]:
    """
    What to compare ways to buy by. A third party ships for itself and a custom reel has a
    fee, and neither charge is in the price.
    """
    _, offer, (quantity, price) = way
    custom_reel = re.search(r"digi-?reel", offer.packaging or "", re.I) is not None
    return (bool(offer.marketplace), round(quantity * price, 4), custom_reel, quantity)


def _reason(parts: Sequence[model.Part], wanted: int, *, priced: bool) -> str:
    offers = [o for p in parts for o in p.offers]
    stock = max((o.stock or 0 for o in offers), default=0)
    if not priced:
        reason = "no price stated"
    elif not stock:
        reason = "out of stock"
    elif stock < wanted:
        reason = f"too few in stock: {stock}"
    else:
        # Enough for the wish, but not for what has to be ordered at least.
        least = min(
            next(_ways(o, wanted), (wanted, 0.0))[0] for o in offers if (o.stock or 0) >= wanted
        )
        reason = f"at least {least} have to be ordered, and {stock} are in stock"
    lifecycles = dict.fromkeys(p.lifecycle for p in parts if p.lifecycle)
    if lifecycles:
        reason += f", lifecycle {', '.join(lifecycles)}"
    said = dict.fromkeys(note for part in parts for note in part.notes)
    return ". ".join([reason, *said])


def _plans(
    options: Sequence[dict[str, Option]],
    names: Sequence[str],
    currencies: dict[str, str | None],
) -> list[_Plan]:
    """
    Each supplier alone, each larger number of shipments within a currency that saves money or
    gets more parts, and cross-currency combinations only when they cover more parts than any
    single-currency plan with as few shipments.
    """
    groups = _currency_groups(names, currencies)
    single_currency = [
        p for group in groups for p in _group_plans(options, group, currencies, names[:1])
    ]
    mixed = _mixed_plans(options, names, currencies, single_currency) if len(groups) > 1 else []
    rank = _currency_rank(names, currencies)
    return sorted(
        dict.fromkeys([*single_currency, *mixed]),
        key=lambda p: (
            p.missing,
            p.shipments,
            rank.get(p.currency, len(names)) if p.total is not None else len(names),
            p.total if p.total is not None else float("inf"),
        ),
    )


def _currency_groups(names: Sequence[str], currencies: dict[str, str | None]) -> list[list[str]]:
    """
    Suppliers grouped by stated currency. Each supplier with an unknown currency stays alone so
    unknown currencies are never added together.
    """
    by_code: dict[str, list[str]] = {}
    groups: list[list[str]] = []
    for name in names:
        code = currencies.get(name)
        if code is None:
            groups.append([name])
            continue
        if code not in by_code:
            by_code[code] = []
            groups.append(by_code[code])
        by_code[code].append(name)
    return groups


def _currency_rank(
    names: Sequence[str], currencies: dict[str, str | None]
) -> dict[str | None, int]:
    rank: dict[str | None, int] = {}
    for index, name in enumerate(names):
        code = currencies.get(name)
        if code is not None and code not in rank:
            rank[code] = index
    return rank


def _group_plans(
    options: Sequence[dict[str, Option]],
    group: Sequence[str],
    currencies: dict[str, str | None],
    preferred: Sequence[str],
) -> list[_Plan]:
    currency = currencies.get(group[0]) if group else None
    possible = [
        made
        for size in range(1, len(group) + 1)
        for some in combinations(group, size)
        for sold_by in (_cheapest, _own_first)
        if set((made := _made(options, some, sold_by, currency)).chosen) >= set(some)
    ]
    alone = [p for p in possible if len(p.suppliers) == 1]
    keep = preferred if set(preferred) <= set(group) else ()
    best = [*_worthwhile(possible, ()), *(_worthwhile(possible, keep) if keep else ())]
    # Another shipment has to gain something, also when it is for the preferred supplier.
    return list(
        dict.fromkeys(
            p
            for p in [*alone, *best]
            if len(p.suppliers) == 1
            or not any(
                q.shipments < p.shipments
                and (q.missing, q.total or 0.0) <= (p.missing, p.total or 0.0)
                for q in possible
            )
        )
    )


def _mixed_plans(
    options: Sequence[dict[str, Option]],
    names: Sequence[str],
    currencies: dict[str, str | None],
    single_currency: Sequence[_Plan],
) -> list[_Plan]:
    """
    Plans combining suppliers in different currencies, kept only when they cover strictly more
    parts than any plan with at most as many shipments.
    """
    candidates = [
        made
        for size in range(2, len(names) + 1)
        for some in combinations(names, size)
        if _spans_currencies(some, currencies)
        for prefer_own in (False, True)
        if set((made := _made_mixed(options, some, currencies, prefer_own=prefer_own)).chosen)
        >= set(some)
    ]
    kept: list[_Plan] = []
    # Track the fewest missing parts achievable at or below each shipment count.
    best_missing: int | None = None
    for count in sorted({p.shipments for p in [*single_currency, *candidates]}):
        single_best = min(
            (p.missing for p in single_currency if p.shipments == count), default=None
        )
        if single_best is not None and (best_missing is None or single_best < best_missing):
            best_missing = single_best
        mixed_here = [p for p in candidates if p.shipments == count]
        if not mixed_here:
            continue
        top = min(mixed_here, key=lambda p: (p.missing, tuple(names.index(s) for s in p.suppliers)))
        if best_missing is None or top.missing < best_missing:
            best_missing = top.missing
            kept.append(top)
    return kept


def _spans_currencies(some: Sequence[str], currencies: dict[str, str | None]) -> bool:
    codes = [currencies.get(name) for name in some]
    return None in codes or len(set(codes)) > 1


def _cheapest(option: Option) -> tuple[float, bool]:
    return option.cost, bool(option.marketplace)


def _own_first(option: Option) -> tuple[bool, float]:
    """
    For fewer shipments: a third party's offer only where no supplier has one of its own.
    """
    return bool(option.marketplace), option.cost


def _made(
    options: Sequence[dict[str, Option]],
    some: Sequence[str],
    sold_by: Callable[[Option], tuple[float, float]],
    currency: str | None,
) -> _Plan:
    chosen = tuple(
        min((n for n in some if n in part), key=lambda n: sold_by(part[n]), default=None)
        for part in options
    )
    bought = [part[name] for part, name in zip(options, chosen, strict=True) if name]
    third_party = sum(bool(o.marketplace) for o in bought)
    own = {o.supplier for o in bought if not o.marketplace}
    total = round(sum(o.cost for o in bought), 2)
    totals = ((currency, total),) if currency else ()
    return _Plan(tuple(some), chosen, total, len(own) + third_party, currency, totals)


def _made_mixed(
    options: Sequence[dict[str, Option]],
    some: Sequence[str],
    currencies: dict[str, str | None],
    *,
    prefer_own: bool,
) -> _Plan:
    """
    Assign each part without comparing prices across different currencies: prefer the currency
    of the earliest supplier in `some` that carries the part, then compare costs within it.
    """
    rank = _currency_rank(some, currencies)

    def pick(name: str, option: Option) -> tuple[Any, ...]:
        code = currencies.get(name)
        currency_order = rank.get(code, len(some))
        return (
            bool(option.marketplace) if prefer_own else False,
            currency_order,
            option.cost,
            bool(option.marketplace),
        )

    chosen = tuple(
        min((n for n in some if n in part), key=lambda n: pick(n, part[n]), default=None)
        for part in options
    )
    bought = [part[name] for part, name in zip(options, chosen, strict=True) if name]
    third_party = sum(bool(o.marketplace) for o in bought)
    own = {o.supplier for o in bought if not o.marketplace}
    subtotals: dict[str, float] = {}
    for option in bought:
        label = option.currency or "unknown"
        subtotals[label] = round(subtotals.get(label, 0.0) + option.cost, 2)
    return _Plan(tuple(some), chosen, None, len(own) + third_party, None, tuple(subtotals.items()))


def _worthwhile(plans: Sequence[_Plan], keep: Collection[str]) -> Iterator[_Plan]:
    """
    The best plan for each number of shipments, if it is better than all with fewer.
    """
    best: tuple[int, float] | None = None
    fitting = [p for p in plans if set(keep) <= set(p.suppliers)]
    for count in sorted({p.shipments for p in fitting}):
        top = min(
            (p for p in fitting if p.shipments == count),
            key=lambda p: (p.missing, p.total or 0.0),
        )
        key = (top.missing, top.total or 0.0)
        if best is None or key < best:
            best = key
            yield top


def _shown(
    made: _Plan,
    wanted: Sequence[Wanted],
    options: Sequence[dict[str, Option]],
    currencies: dict[str, str | None],
) -> dict[str, Any]:
    rows = list(zip(wanted, options, made.chosen, strict=True))
    shown: dict[str, Any] = {
        "total": made.total,
        "currency": made.currency,
        "shipments": made.shipments,
        "missing": [part.part_number for part, _, name in rows if name is None],
        "orders": [
            {
                "supplier": supplier,
                "currency": currencies.get(supplier),
                "total": round(sum(o[supplier].cost for _, o, name in rows if name == supplier), 2),
                "part_numbers": [part.part_number for part, _, name in rows if name == supplier],
                "third_party": [
                    part.part_number
                    for part, o, name in rows
                    if name == supplier and o[supplier].marketplace
                ],
            }
            for supplier in made.suppliers
        ],
    }
    if made.total is None and made.totals:
        shown["totals"] = dict(made.totals)
    return shown


def _status(answers: Sequence[_Answers], plans: Sequence[_Plan]) -> Status:
    if all(a.error for a in answers) and not plans:
        return Status.FAILED
    if any(a.error for a in answers) or (plans and plans[0].missing):
        return Status.PARTIAL
    return Status.FOUND if plans else Status.NO_MATCH
