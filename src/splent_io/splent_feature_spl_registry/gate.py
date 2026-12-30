"""One publisher at a time through the counting window.

Every quota in this feature is a COUNT followed, some lines later, by the write
that would have made the next COUNT larger. Nothing between the two stops a
second request from reading the same number, so twenty concurrent publications
all read 99 of 100, all pass, and 119 permanent DOIs are minted on one shared
credential against a ceiling of 100. The overshoot is exactly the in flight
concurrency, and no amount of counting in SQL rather than in memory fixes it:
the count is right, the gap after it is the problem.

So the gap is closed rather than narrowed. This module hands out a single
advisory lock, held from before the first count until after the reservation is
committed, which is the whole of the critical section:

    ┌ gate ──────────────────────────────────────────┐
    │  count total / per user / per line             │
    │  claim the line if it is new                   │
    │  reserve the release row and the key call      │
    └────────────────────────────────────────────────┘
                    then, outside it, call UVLHub

The lock is released BEFORE the network call on purpose. Holding it across a
sixty second HTTP request would serialise every publication on the marketplace
behind the slowest one, and it is not needed there: the reservation is already
committed, so every other worker's count can see it.

The lock is the framework's, held by the database server across every worker.
Taking it commits the session, so the counts that follow see every reservation
committed while this one waited.
"""

import contextlib

from splent_framework.locks import LockBusy, lock

DEFAULT_TIMEOUT_SECONDS = 10


class GateBusy(Exception):
    """The gate could not be taken in time. Nothing was counted or written."""


@contextlib.contextmanager
def publishing_gate(timeout_seconds: int = DEFAULT_TIMEOUT_SECONDS):
    """Serialise the count-then-reserve window across every worker.

    Raises :class:`GateBusy` when the lock cannot be taken inside
    *timeout_seconds*, which is a refusal to guess rather than a failure: a
    caller that is told to try again has published nothing, and a caller that
    counted against a stale number may have published twice.
    """
    try:
        with lock("spl_registry_publish", wait=timeout_seconds):
            yield
    except LockBusy as exc:
        raise GateBusy(
            f"Could not take the publishing gate within {timeout_seconds}s."
        ) from exc
