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
    from collections.abc import Callable, Iterable, Sequence
    from pathlib import Path


# Fewer characters begin too many numbers.
_MIN_START_CHARS = 4
_MAX_LONGER = 5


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
class LooksUp(Protocol):
    """
    Finds a part by its number.
    """

    def part(self, number: str) -> model.Matches:
        """
        The parts with this manufacturer or supplier number.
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
            write_private_json(
                self._path, {"token": token, "expires_at": expires_at, "client": client}
            )
            return token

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
