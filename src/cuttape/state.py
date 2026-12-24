"""
What outlives one run: the times of recent API calls and the access tokens.

Every CLI run is its own process, so the limits can only be kept through a file. A call
counts for 24 hours after it was made, since suppliers do not document when their
day starts. Lookup results are not cached.
"""

from __future__ import annotations

import contextlib
import fcntl
import json
import os
import time
from dataclasses import dataclass
from typing import TYPE_CHECKING, Any

from cuttape.errors import Code, SupplierError

if TYPE_CHECKING:
    from collections.abc import Callable, Generator
    from pathlib import Path

_MINUTE_S = 60.0
_HOUR_S = 3600.0
_DAY_S = 86400.0
# Longest a lookup sleeps for a rate limit before it reports the limit instead (seconds).
MAX_WAIT_S = 10.0


@dataclass(frozen=True)
class Limits:
    """
    Calls a supplier allows.
    """

    per_minute: int
    per_day: int
    # The supplier's answers say how many calls are left. That is used in place of the count
    # kept here, which can only guess when the supplier's day starts.
    stated: bool = False


def read_private_json(path: Path) -> dict[str, Any]:
    """
    The JSON object in `path`, or an empty one when the file is missing or damaged.
    """
    try:
        document = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return {}
    return document if isinstance(document, dict) else {}


def write_private_json(path: Path, document: dict[str, Any]) -> None:
    """
    Replace `path` in one step with a file only its owner can read.
    """
    path.parent.mkdir(mode=0o700, parents=True, exist_ok=True)
    temporary = path.with_name(f".{path.name}.{os.getpid()}.{time.monotonic_ns()}")
    descriptor = os.open(temporary, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600)
    try:
        with os.fdopen(descriptor, "w", encoding="utf-8") as out:
            json.dump(document, out)
        temporary.replace(path)
    finally:
        temporary.unlink(missing_ok=True)


@contextlib.contextmanager
def locked(path: Path) -> Generator[None]:
    """
    Keeps other processes out of the block. The lock file is kept beside `path`.
    """
    path.parent.mkdir(mode=0o700, parents=True, exist_ok=True)
    with path.with_suffix(".lock").open("w") as lock:
        fcntl.flock(lock, fcntl.LOCK_EX)
        yield


class RateLimiter:
    """
    Counts one supplier's calls across processes.
    """

    def __init__(
        self,
        path: Path,
        limits: Limits,
        *,
        now: Callable[[], float] = time.time,
        sleep: Callable[[float], None] = time.sleep,
    ) -> None:
        """
        `path` holds the call times.
        """
        self._path = path
        self._limits = limits
        self._now = now
        self._sleep = sleep

    @contextlib.contextmanager
    def _locked(self, bucket: str = "") -> Generator[dict[str, Any]]:
        """
        The state of one quota bucket, written back on leaving the block. The default bucket
        sits at the top level of the JSON file; named buckets live under `buckets`.
        """
        with locked(self._path):
            state = read_private_json(self._path)
            if bucket:
                buckets = state.get("buckets")
                if not isinstance(buckets, dict):
                    buckets = {}
                    state["buckets"] = buckets
                entry = buckets.get(bucket)
                if not isinstance(entry, dict):
                    entry = {}
                    buckets[bucket] = entry
            else:
                entry = state
            calls = entry.get("calls")
            now = self._now()
            entry["calls"] = [
                t
                for t in (calls if isinstance(calls, list) else [])
                if isinstance(t, int | float) and now - _DAY_S < t <= now
            ]
            if not isinstance(entry.get("blocked_until"), int | float):
                entry["blocked_until"] = 0.0
            yield entry
            write_private_json(self._path, state)

    def acquire(self, bucket: str = "") -> None:
        """
        Count one call in `bucket`, first sleeping up to `MAX_WAIT_S` when the minute is used up.

        Raises `SupplierError` when the wait would be longer or the day is used up.
        """
        waited = 0.0
        while True:
            wait = self._try_acquire(bucket)
            if wait is None:
                return
            if waited + wait > MAX_WAIT_S:
                raise SupplierError(
                    Code.RATE_LIMITED, "the calls allowed per minute are used up", wait
                )
            self._sleep(wait)
            waited += wait

    def _try_acquire(self, bucket: str = "") -> float | None:
        """
        Count a call in `bucket` and return None, or return the seconds until the minute has room.
        """
        with self._locked(bucket) as state:
            now, calls = self._now(), state["calls"]
            if now < state["blocked_until"]:
                raise SupplierError(
                    Code.DAILY_QUOTA, "the daily quota is used up", state["blocked_until"] - now
                )
            if len(calls) >= self._limits.per_day and not self._limits.stated:
                first = calls[-self._limits.per_day]
                soon = sum(first <= t <= first + _HOUR_S for t in calls)
                raise SupplierError(
                    Code.DAILY_QUOTA,
                    f"{self._limits.per_day} calls were made in the last 24 hours. After the "
                    f"wait they become free one by one, {soon} in the first hour",
                    first + _DAY_S - now,
                )
            minute = [t for t in calls if t > now - _MINUTE_S]
            if len(minute) >= self._limits.per_minute:
                return minute[-self._limits.per_minute] + _MINUTE_S - now + 0.01
            calls.append(now)
            return None

    def left(self, bucket: str = "") -> tuple[int, int]:
        """
        How many calls are left now in `bucket`, and how many are allowed in 24 hours.
        """
        with self._locked(bucket) as state:
            now = self._now()
            allowed = self._limits.per_day
            if now < state["blocked_until"]:
                return 0, allowed
            if self._limits.stated:
                return _told(state, now) or (allowed, allowed)
            return max(0, allowed - len(state["calls"])), allowed

    def told(self, left: int, allowed: int, bucket: str = "") -> None:
        """
        Keep what the supplier said about the calls left and those allowed in `bucket`.
        """
        with self._locked(bucket) as state:
            state["told"] = {"left": left, "allowed": allowed, "at": self._now()}

    def block(self, seconds: float, bucket: str = "") -> None:
        """
        Refuse calls to `bucket` for `seconds`, after the supplier said the daily quota is used up.
        """
        with self._locked(bucket) as state:
            state["blocked_until"] = self._now() + seconds


def _told(state: dict[str, Any], now: float) -> tuple[int, int] | None:
    """
    A fresh server-reported `(left, allowed)` pair, or None if missing, older than 24 hours,
    or recorded before a quota block that has since expired.
    """
    told = state.get("told")
    if not isinstance(told, dict):
        return None
    left, allowed, at = told.get("left"), told.get("allowed"), told.get("at")
    if (
        isinstance(left, bool)
        or isinstance(allowed, bool)
        or isinstance(at, bool)
        or not isinstance(left, int)
        or not isinstance(allowed, int)
        or not isinstance(at, int | float)
    ):
        return None
    if not (now - _DAY_S < at <= now) or at < state["blocked_until"]:
        return None
    return left, allowed
