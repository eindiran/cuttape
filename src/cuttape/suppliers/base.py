"""
What suppliers have in common: the features a supplier can offer, each as a protocol, and
the token handling and part number matching that several of them need.
"""

from __future__ import annotations

import hashlib
import threading
from typing import TYPE_CHECKING, Any, Protocol, runtime_checkable

from cuttape import model
from cuttape.errors import Code, SupplierError
from cuttape.state import read_private_json, write_private_json

if TYPE_CHECKING:
    from collections.abc import Callable, Collection, Iterable, Sequence
    from pathlib import Path

    from cuttape.transport import Response, Transport


# Fewer characters begin too many numbers.
_MIN_START_CHARS = 4
_MAX_LONGER = 5
# Below this part of the calls allowed, results say how many are left.
_FEW_CALLS = 0.1


class Client:
    """
    What the clients of all suppliers share.
    """

    label: str
    _transport: Transport

    def quota_notes(self) -> list[str]:
        """
        A warning when few calls are left for the day.
        """
        left, allowed = self._transport.calls_left()
        if left > allowed * _FEW_CALLS:
            return []
        return [
            f"{left} of {self.label}'s {allowed} calls a day are left. Keep them for the parts "
            "you have chosen."
        ]


@runtime_checkable
class Searches(Protocol):
    """
    Has a keyword search.
    """

    def search(self, keywords: str, limit: int, *, in_stock: bool) -> model.Matches:
        """
        The first `limit` keyword matches.
        """
        ...


@runtime_checkable
class HasCategories(Protocol):
    """
    Has a keyword search that can be limited to categories.
    """

    def categories(self, words: str) -> dict[str, str]:
        """
        The names of the categories with all these words, by ID. Raises `SupplierError` when
        there are none or too many.
        """
        ...

    def search(
        self, keywords: str, limit: int, *, in_stock: bool, categories: Collection[str] = ()
    ) -> model.Matches:
        """
        The first `limit` keyword matches in the categories with these IDs, or in all.
        """
        ...


@runtime_checkable
class LooksUp(Protocol):
    """
    Finds a part by its number.
    """

    def part(self, number: str) -> model.Matches:
        """
        The parts with this manufacturer or supplier number.
        """
        ...


@runtime_checkable
class HasFiles(Protocol):
    """
    Has datasheets, CAD files or images of a part.
    """

    def files(self, number: str) -> model.PartFiles:
        """
        The files of the one part with this number.
        """
        ...

    def fetch(self, file: model.RemoteFile) -> Response:
        """
        The content of a file that `files` gave.
        """
        ...


@runtime_checkable
class HasRelated(Protocol):
    """
    Links a part to substitutes and accessories.
    """

    def related(self, number: str, kind: model.RelatedKind, limit: int) -> model.Related:
        """
        The parts around the one part with this number, up to `limit` of each relation.
        """
        ...


@runtime_checkable
class HasSubscriptions(Protocol):
    """
    Shows only parts that the account has subscribed to.
    """

    def subscribe(self, number: str) -> None:
        """
        Add a part to the account's list.
        """
        ...

    def unsubscribe(self, number: str) -> None:
        """
        Take a part off the account's list.
        """
        ...


@runtime_checkable
class HasCart(Protocol):
    """
    Can put parts into a cart, which a person can then check out on the website.
    """

    def create_cart(self, lines: Sequence[tuple[str, int]]) -> model.Cart:
        """
        A new cart with these supplier part numbers and quantities.
        """
        ...

    def cart(self, cart_id: str) -> model.Cart:
        """
        A cart as it is now.
        """
        ...


@runtime_checkable
class TakesOrders(Protocol):
    """
    Can order a cart through its API.
    """

    def order_choices(self, cart_id: str) -> tuple[list[model.Choice], list[model.Choice]]:
        """
        The shipping methods and the payment methods for a cart.
        """
        ...

    def preview_order(self, cart_id: str, shipping: str, payment: str) -> model.OrderPreview:
        """
        What the order would be, without ordering.
        """
        ...

    def place_order(
        self, cart_id: str, shipping: str, payment: str, currency: str
    ) -> model.OrderState:
        """
        Order the cart in the currency of its preview. This spends money and cannot be taken
        back here.
        """
        ...


@runtime_checkable
class ShowsOrders(Protocol):
    """
    Can say how an order is doing.
    """

    def order(self, order_id: str) -> model.OrderState:
        """
        An order that was placed, here or on the website.
        """
        ...


@runtime_checkable
class ListsOrders(Protocol):
    """
    Can list the account's orders.
    """

    def orders(self, days: int) -> model.Orders:
        """
        The orders of the last `days` days.
        """
        ...


@runtime_checkable
class ReadsBarcodes(Protocol):
    """
    Can say what the barcode on a bag stands for.
    """

    def scan(self, barcode: str) -> model.Label:
        """
        The part and the quantity behind the text of a barcode.
        """
        ...


@runtime_checkable
class HasLogin(Protocol):
    """
    Needs a person to log in for some features.
    """

    def login_url(self, state: str) -> str:
        """
        The address where a person logs in. `state` comes back in the answer.
        """
        ...

    def log_in(self, answer: str, state: str) -> None:
        """
        Finish a login with the address that the browser was sent to after it.
        """
        ...

    def log_out(self) -> None:
        """
        Forget the login on this machine.
        """
        ...


class TokenCache:
    """
    An access token that is kept in a private file for later runs.
    """

    def __init__(
        self,
        path: Path,
        login: Callable[[], tuple[str, float]],
        *,
        renew_early_s: float,
        now: Callable[[], float],
    ) -> None:
        """
        `login` gets a new token and the Unix time it expires at. A token is renewed
        `renew_early_s` before that.
        """
        self._path = path
        self._login = login
        self._renew_early_s = renew_early_s
        self._now = now
        self._lock = threading.Lock()

    def token(self, owner: str, refused: str | None = None) -> str:
        """
        The token of the account `owner`: a new one when there is none, it is about to
        expire, or it equals `refused`.
        """
        client = hashlib.sha256(owner.encode()).hexdigest()
        with self._lock:
            cached = read_private_json(self._path)
            token, expires_at = cached.get("token"), cached.get("expires_at")
            if (
                isinstance(token, str)
                and isinstance(expires_at, int | float)
                and cached.get("client") == client
                and self._now() < expires_at - self._renew_early_s
                and token != refused
            ):
                return token
            token, expires_at = self._login()
            self.keep(owner, token, expires_at)
            return token

    def keep(self, owner: str, token: str, expires_at: float) -> None:
        """
        Store a token that was got in another way than by `login`.
        """
        client = hashlib.sha256(owner.encode()).hexdigest()
        write_private_json(self._path, {"token": token, "expires_at": expires_at, "client": client})

    def clear(self) -> None:
        """
        Forget the token.
        """
        self._path.unlink(missing_ok=True)

    def use[T](self, owner: str, call: Callable[[str], T]) -> T:
        """
        `call` with the token, and once more with a new one when it is refused.
        """
        token = self.token(owner)
        try:
            return call(token)
        except SupplierError as e:
            if e.code is not Code.AUTH:
                raise
        return call(self.token(owner, refused=token))


def numbered[T](
    products: Sequence[T],
    number: str,
    own: Callable[[T], Iterable[str]],
    alternates: Callable[[T], Iterable[str]] = lambda _: (),
) -> tuple[list[T], list[str]]:
    """
    The products numbered `number`, with notes for the user. Without one, those that have it
    as an alternate number, and without those the ones whose own number differs only in
    punctuation. When there are none, a note names the numbers that begin with it.

    Alternate numbers are compared literally: they are many, and one of an unrelated part
    can equal `number` once the punctuation is gone.
    """
    literal, loose = model.literal_key(number), model.loose_key(number)
    if found := [p for p in products if literal in map(model.literal_key, own(p))]:
        return found, []
    if found := [p for p in products if literal in map(model.literal_key, alternates(p))]:
        return found, [f'"{number}" is listed as an alternate number of what was found.']
    if not loose:
        return [], []
    close = [(p, n) for p in products for n in own(p) if model.loose_key(n) == loose]
    if not close:
        return [], _longer(number, (n for p in products for n in own(p)))
    found = [p for p in products if any(p is q for q, _ in close)]
    names = ", ".join(dict.fromkeys(f'"{n}"' for _, n in close))
    return found, [
        f'No part is numbered "{number}". Found {names}, which differs in punctuation: '
        "check that it is the part you mean."
    ]


def _longer(number: str, others: Iterable[str]) -> list[str]:
    """
    A note with the numbers that begin with `number`, such as "B4B-PH-K-S(LF)(SN)" for
    "B4B-PH-K-S".
    """
    start = model.loose_key(number)
    longer = list(dict.fromkeys(n for n in others if model.loose_key(n).startswith(start)))
    if len(start) < _MIN_START_CHARS or not longer:
        return []
    more = f" and {len(longer) - _MAX_LONGER} more" if len(longer) > _MAX_LONGER else ""
    return [
        f'No part is numbered "{number}", but these begin with it: '
        f"{', '.join(longer[:_MAX_LONGER])}{more}. Look one up if it can be the part you mean."
    ]


def texts(values: Iterable[Any]) -> list[str]:
    """
    The non-blank strings among `values`.
    """
    return [value for value in map(model.text, values) if value]


def one_currency(values: Iterable[Any]) -> str | None:
    """
    The currency when every stated one agrees, or None when none is stated or they differ.
    """
    found = set(texts(values))
    return found.pop() if len(found) == 1 else None


def linked_files(datasheet: Any, images: Iterable[Any]) -> list[model.RemoteFile]:
    """
    The files behind a datasheet link and image links, leaving out what is no web address.
    """
    files = [(model.FileKind.DATASHEET, "datasheet", model.url(datasheet))]
    files += [
        (model.FileKind.IMAGE, f"image {i}", model.url(link)) for i, link in enumerate(images, 1)
    ]
    return [model.RemoteFile(kind, label, address) for kind, label, address in files if address]


def part_files(
    asked: str, notes: list[str], own: Sequence[str], files: list[model.RemoteFile]
) -> model.PartFiles:
    """
    The files of a part that was found for the number `asked`. `notes` are those of
    `numbered`: with any, the part has another number, and `own` gives it, the supplier's last.
    """
    return model.PartFiles(own[-1] if notes and own else asked, notes, files)


def one_part[T](
    parts: Sequence[T],
    number: str,
    own: Callable[[T], Sequence[str]],
    read: Callable[[T], model.Part],
) -> T:
    """
    The only one of `parts`. Raises `SupplierError` for none or several, and then names the
    numbers that tell them apart, with the manufacturers. `own` gives a part's numbers, the
    supplier's own last, and `read` converts a part.

    Several listings of one manufacturer's part, such as those of third-party sellers, count
    as one. The first is taken that the supplier sells itself.
    """
    if not parts:
        raise SupplierError(Code.NOT_FOUND, f'no part is numbered "{number}"')
    same = {
        (p.manufacturer, model.literal_key(p.manufacturer_part_number or ""))
        for p in map(read, parts)
    }
    if len(same) > 1 or (len(parts) > 1 and None in {maker for maker, _ in same}):
        choices = ", ".join(
            dict.fromkeys(
                f"{numbers[-1]} ({maker})" if (maker := read(p).manufacturer) else numbers[-1]
                for p in parts
                if (numbers := own(p))
            )
        )
        raise SupplierError(
            Code.INVALID_QUERY,
            f'{len(parts)} parts are numbered "{number}". Use one of their own numbers: {choices}',
        )
    return min(parts, key=lambda p: all(o.marketplace for o in read(p).offers))
