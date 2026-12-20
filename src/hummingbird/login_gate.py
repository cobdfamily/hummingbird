"""Limits on sign-in checks, so an open server can't be used to hammer the library behind it.

With the NNELS plugin every check that misses the credential cache starts a headless browser and
tries the login on nnels.ca. Left alone, anyone on the internet could make the server open as many
browsers as they liked and try as many passwords as they liked against NNELS. Two guards stop that:

  - At most ``MAX_CONCURRENT_CHECKS`` checks run at once. A check that can't start within
    ``SLOT_WAIT_SECONDS`` is refused with 503 and a Retry-After.
  - A username or client address that keeps failing has to wait before its next check, a wait
    that doubles with each failure past its free allowance. While it waits, a check is refused
    with 429 and a Retry-After, without reaching the library at all.

A success clears the username's failures but not the address's: otherwise an attacker could
mix in one account they own to keep their address clean while they guess at someone else's.
Failures are forgotten ``FORGET_AFTER_SECONDS`` after the last one.

Single-process only, like the caches in ``_ttldict``.
"""

from __future__ import annotations

import asyncio
import math
from collections.abc import Awaitable, Callable
from dataclasses import dataclass
from enum import Enum
from typing import TypeVar

from fastapi import HTTPException

from ._ttldict import TTLDict, monotonic_now


# Each NNELS check is a headless Chromium of a few hundred MB, so two at
# once keeps a burst from eating the host's memory while still letting
# two people sign in at the same moment.
MAX_CONCURRENT_CHECKS = 2

# How many checks may wait for a slot at once. Past this a check is
# refused as busy straight away, so a flood can't pile up thousands of
# open requests each waiting out SLOT_WAIT_SECONDS.
MAX_WAITING_CHECKS = 32

# How long a check waits for a free slot before it's refused. An NNELS
# login takes several seconds; 30 s of queue plus the login stays inside
# a phone's usual 60 s request timeout.
SLOT_WAIT_SECONDS = 30.0

# What a refused-for-busy client is told to wait.
BUSY_RETRY_AFTER_SECONDS = 30

# The first wait once a key has used up its free failures, and the most
# it can grow to.
FIRST_WAIT_SECONDS = 30.0
MAX_WAIT_SECONDS = 15 * 60.0

# Doublings that take FIRST_WAIT_SECONDS past MAX_WAIT_SECONDS. Counting
# stops here, so a key that keeps failing for days can't overflow the
# float the wait is worked out in.
_DOUBLINGS_TO_CAP = math.ceil(math.log2(MAX_WAIT_SECONDS / FIRST_WAIT_SECONDS))

# A key's failures are forgotten this long after its last one.
FORGET_AFTER_SECONDS = 60 * 60.0

# Bounds memory under a flood of unique usernames or addresses; the
# oldest record is dropped first.
MAX_TRACKED_KEYS = 10_000

HTTP_TOO_MANY_REQUESTS = 429
HTTP_SERVICE_UNAVAILABLE = 503

Accepted = TypeVar("Accepted")


class StrikeKind(Enum):
    """What a failure is held against."""

    USERNAME = "username"
    CLIENT = "client"

    @property
    def free_failures(self) -> int:
        """How many failures a key of this kind gets before it has to wait."""
        return _FREE_FAILURES[self]


_FREE_FAILURES = {
    # A person mistyping their password a couple of times shouldn't wait.
    StrikeKind.USERNAME: 3,
    # Several people behind one office or home address share it.
    StrikeKind.CLIENT: 10,
}


@dataclass(frozen=True)
class _Strikes:
    failures: int
    wait_until: float


class LoginRefused(HTTPException):
    """A check the gate turned away before it reached the library. An HTTPException, so every
    route (and the KADOS dispatcher, which passes HTTPExceptions through) answers with its
    status and Retry-After as it stands."""

    def __init__(self, status_code: int, retry_after_seconds: int, detail: str) -> None:
        super().__init__(
            status_code=status_code,
            detail=detail,
            headers={"Retry-After": str(retry_after_seconds)},
        )
        self.retry_after_seconds = retry_after_seconds


def wait_after(failures: int, kind: StrikeKind) -> float:
    """How long a key waits after its ``failures``-th failure: nothing within its free allowance,
    then ``FIRST_WAIT_SECONDS`` doubling each time, up to ``MAX_WAIT_SECONDS``."""
    over_allowance = failures - kind.free_failures
    if over_allowance <= 0:
        return 0.0
    doublings = min(over_allowance - 1, _DOUBLINGS_TO_CAP)
    doubled = FIRST_WAIT_SECONDS * (2 ** doublings)
    return min(doubled, MAX_WAIT_SECONDS)


class LoginGate:
    """Runs sign-in checks under the two guards above. ``clock`` is injectable so tests never
    sleep for real."""

    def __init__(
        self,
        *,
        max_concurrent: int = MAX_CONCURRENT_CHECKS,
        max_waiting: int = MAX_WAITING_CHECKS,
        slot_wait_seconds: float = SLOT_WAIT_SECONDS,
        clock: Callable[[], float] = monotonic_now,
    ) -> None:
        self._slots = asyncio.Semaphore(max_concurrent)
        self._max_waiting = max_waiting
        self._waiting = 0
        self._slot_wait_seconds = slot_wait_seconds
        self._clock = clock
        self._strikes: TTLDict[tuple[StrikeKind, str], _Strikes] = TTLDict(
            maxsize=MAX_TRACKED_KEYS,
            ttl_seconds=FORGET_AFTER_SECONDS,
            clock=clock,
        )

    async def check(
        self,
        username: str,
        client: str | None,
        attempt: Callable[[], Awaitable[Accepted | None]],
    ) -> Accepted | None:
        """Runs ``attempt`` if neither key is waiting and a slot frees up in time, and records how
        it went. ``attempt`` returns None for wrong credentials, anything else for right ones.
        An exception from ``attempt`` (the library unreachable, say) counts as neither."""
        keys = self._keys(username, client)
        self._refuse_if_waiting(keys)

        await self._take_slot()

        try:
            # A request that queued behind a failure for the same key must wait like any other
            self._refuse_if_waiting(keys)
            accepted = await attempt()
        finally:
            self._slots.release()

        if accepted is None:
            for key in keys:
                self._strike(key)
        else:
            self._strikes.pop((StrikeKind.USERNAME, _normalized(username)))
        return accepted

    async def _take_slot(self) -> None:
        """Waits for a slot, but not forever and not in an endless line: a queue that never drains
        is its own outage. Refuses as busy when the line is full or the wait runs out."""
        if self._waiting >= self._max_waiting:
            raise _busy()
        self._waiting += 1
        try:
            await asyncio.wait_for(self._slots.acquire(), timeout=self._slot_wait_seconds)
        except TimeoutError:
            raise _busy() from None
        finally:
            self._waiting -= 1

    def _keys(self, username: str, client: str | None) -> list[tuple[StrikeKind, str]]:
        keys = [(StrikeKind.USERNAME, _normalized(username))]
        if client:
            keys.append((StrikeKind.CLIENT, client))
        return keys

    def _refuse_if_waiting(self, keys: list[tuple[StrikeKind, str]]) -> None:
        now = self._clock()
        longest = 0.0
        for key in keys:
            strikes = self._strikes.get(key)
            if strikes is not None:
                longest = max(longest, strikes.wait_until - now)
        if longest > 0:
            raise LoginRefused(
                HTTP_TOO_MANY_REQUESTS,
                math.ceil(longest),
                "too many failed sign-ins, wait before trying again",
            )

    def _strike(self, key: tuple[StrikeKind, str]) -> None:
        kind, _ = key
        previous = self._strikes.get(key)
        failures = 1 if previous is None else previous.failures + 1
        wait_until = self._clock() + wait_after(failures, kind)
        self._strikes.set(key, _Strikes(failures=failures, wait_until=wait_until))


def _busy() -> LoginRefused:
    return LoginRefused(
        HTTP_SERVICE_UNAVAILABLE,
        BUSY_RETRY_AFTER_SECONDS,
        "too many sign-ins at once, try again shortly",
    )


def _normalized(username: str) -> str:
    """NNELS sign-in names are email addresses, so ``Alice@x`` and ``alice@x `` are the same
    person and share one count."""
    return username.strip().casefold()
