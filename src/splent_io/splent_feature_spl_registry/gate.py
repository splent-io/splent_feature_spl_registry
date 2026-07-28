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

Two implementation notes that are easy to get wrong.

The lock lives on its OWN connection, not on the ORM session's. MySQL's
GET_LOCK is scoped to a connection, and ``Session.commit()`` returns the
session's connection to the pool, so a lock taken through the session would be
held by whichever connection happened to be checked out at the time and
released, later, by a different one.

The session is committed the moment the lock is acquired. InnoDB's REPEATABLE
READ gives a transaction one snapshot, so a count issued inside a transaction
that started before the lock was taken would read the world as it was before
the previous holder committed, and the lock would have bought nothing.
"""

from __future__ import annotations

import contextlib
import logging
import threading

from sqlalchemy import text

logger = logging.getLogger(__name__)

#: Base name of the advisory lock. Suffixed with the database name, so two
#: products sharing one MariaDB server do not queue behind each other.
LOCK_NAME = "splent_spl_registry_publish"

#: MySQL caps a lock name at 64 characters.
MAX_LOCK_NAME = 64

DEFAULT_TIMEOUT_SECONDS = 10

_MYSQL_DIALECTS = ("mysql", "mariadb")

#: Used only where the database has no advisory lock of its own. It serialises
#: one process, which is all a single process SQLite deployment has.
_process_gate = threading.Lock()

_warned_dialects: set[str] = set()


class GateBusy(Exception):
    """The gate could not be taken in time. Nothing was counted or written."""


def lock_name(bind) -> str:
    database = getattr(getattr(bind, "url", None), "database", None) or "default"
    return f"{LOCK_NAME}:{database}"[:MAX_LOCK_NAME]


@contextlib.contextmanager
def publishing_gate(session, timeout_seconds: int = DEFAULT_TIMEOUT_SECONDS):
    """Serialise the count-then-reserve window across every worker.

    Raises :class:`GateBusy` when the lock cannot be taken inside
    *timeout_seconds*, which is a refusal to guess rather than a failure: a
    caller that is told to try again has published nothing, and a caller that
    counted against a stale number may have published twice.
    """
    bind = session.get_bind()
    dialect = getattr(getattr(bind, "dialect", None), "name", "") or ""

    if dialect not in _MYSQL_DIALECTS:
        yield from _process_gate_fallback(session, dialect, timeout_seconds)
        return

    name = lock_name(bind)
    connection = bind.connect()
    try:
        acquired = connection.execute(
            text("SELECT GET_LOCK(:name, :timeout)"),
            {"name": name, "timeout": timeout_seconds},
        ).scalar()
        if not acquired:
            raise GateBusy(
                f"Could not take the publishing gate within {timeout_seconds}s."
            )
        # Drop whatever snapshot this session is already holding, so the counts
        # that follow see every reservation committed while we waited.
        session.commit()
        try:
            yield
        finally:
            connection.execute(text("SELECT RELEASE_LOCK(:name)"), {"name": name})
    finally:
        connection.close()


def _process_gate_fallback(session, dialect: str, timeout_seconds: int):
    """Serialise within this process, for a database with no advisory lock.

    SQLite has one writer anyway, so a process wide lock is the whole of the
    concurrency there. Anything else gets a warning, once, because a deployment
    with several workers on such a database is NOT bounded by this and the
    operator has to know.
    """
    if dialect not in _warned_dialects:
        _warned_dialects.add(dialect)
        logger.warning(
            "The '%s' database has no advisory lock, so the publishing quotas "
            "are serialised per process only. With more than one worker the "
            "ceilings can be overshot by the in flight concurrency.",
            dialect or "unknown",
        )
    if not _process_gate.acquire(timeout=timeout_seconds):
        raise GateBusy(
            f"Could not take the publishing gate within {timeout_seconds}s."
        )
    try:
        session.commit()
        yield
    finally:
        _process_gate.release()
