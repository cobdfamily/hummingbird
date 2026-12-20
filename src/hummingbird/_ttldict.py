"""Tiny TTL + size-capped mapping for in-process session/credential caches.

Stdlib has no straight-LRU+TTL; this is the minimal viable shape we need
for the KADOS session store and the auth-cache. Single-process only --
do NOT use across uvicorn workers; that requires an external store
(Redis/database) since each worker has its own dict.

Time source is ``time.monotonic`` by default, so the cache is robust to
wall-clock adjustments; a caller can pass its own clock (tests do).
"""

from __future__ import annotations

import time
from collections import OrderedDict
from collections.abc import Callable
from typing import Generic, TypeVar


K = TypeVar("K")
V = TypeVar("V")


def monotonic_now() -> float:
    """The default clock. Looks ``time.monotonic`` up on each call rather
    than binding it at import, so a test that swaps it still reaches
    caches built with the default."""
    return time.monotonic()


class TTLDict(Generic[K, V]):
    """OrderedDict with TTL + size cap. Eviction policy: oldest-by-insertion
    on size overflow; lazy expiration on access. Each ``set`` refreshes the
    insertion order (LRU); each ``get`` returns ``None`` if expired and
    drops the entry."""

    def __init__(
        self,
        *,
        maxsize: int,
        ttl_seconds: float,
        clock: Callable[[], float] = monotonic_now,
    ) -> None:
        if maxsize < 1:
            raise ValueError("maxsize must be >= 1")
        if ttl_seconds <= 0:
            raise ValueError("ttl_seconds must be > 0")
        self._maxsize = maxsize
        self._ttl = ttl_seconds
        self._clock = clock
        # key -> (value, expires_at_monotonic)
        self._data: OrderedDict[K, tuple[V, float]] = OrderedDict()

    def get(self, key: K) -> V | None:
        record = self._data.get(key)
        if record is None:
            return None
        value, expires_at = record
        if self._clock() > expires_at:
            self._data.pop(key, None)
            return None
        return value

    def set(self, key: K, value: V) -> None:
        # Drop and reinsert so the most-recent entry is on the right end
        # of the OrderedDict and the leftmost is the oldest (eviction
        # target on overflow).
        if key in self._data:
            del self._data[key]
        self._data[key] = (value, self._clock() + self._ttl)
        while len(self._data) > self._maxsize:
            self._data.popitem(last=False)

    def pop(self, key: K, default: V | None = None) -> V | None:
        record = self._data.pop(key, None)
        if record is None:
            return default
        value, expires_at = record
        if self._clock() > expires_at:
            return default
        return value

    def clear(self) -> None:
        """Drop every entry. Used by tests to reset between cases;
        production code should rely on TTL + size cap instead."""
        self._data.clear()

    def __contains__(self, key: object) -> bool:
        return self.get(key) is not None  # type: ignore[arg-type]

    def __len__(self) -> int:
        return len(self._data)
