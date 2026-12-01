"""Shared guard for stores that hold one sqlite3 connection.

Every durable store in ActionMesh opens a single :class:`sqlite3.Connection`
with ``check_same_thread=False`` so FastAPI's threadpool and per-request
async tasks may use it. That is only safe if the whole statement unit —
``execute`` plus ``fetchall``/``fetchone`` plus ``commit`` — is atomic with
respect to other threads. Without serialisation, a write interleaved with a
read returns ``()`` rows, torn payloads, and ``InterfaceError`` ("bad
parameter or other API misuse") under ordinary concurrent traffic.

The fix is one re-entrant lock per store, taken for the duration of each
public method. :func:`guarded` is that lock as a decorator so method bodies
stay exactly as written. ``RLock`` because a few methods compose other
public methods (``mark_cancel_requested`` reads then writes, ``fail``
releases, ``release_leases`` saves), and a plain ``Lock`` would deadlock.
"""

from __future__ import annotations

import contextlib
import functools
import sqlite3
import threading
import time
from collections.abc import Callable, Iterator
from typing import Any, TypeVar

F = TypeVar("F", bound=Callable[..., Any])

#: How long a process waits for another process to finish opening (and migrating)
#: the same database before giving up. Migration is fast; the wait is only ever long
#: when a second process is mid-migrate, so a few seconds is generous and bounded.
_OPEN_LOCK_TIMEOUT_S = 30.0


@contextlib.contextmanager
def open_serialized(connection: sqlite3.Connection) -> Iterator[None]:
    """Hold a database-wide write lock while a process opens (and migrates) a store.

    ``_lock`` only serialises threads in *one* process. Two backend processes
    opening the same file both read ``user_version``, both decide which migrations
    to run, and both ``ALTER TABLE`` — the second raises ``duplicate column name``
    and that process fails to start. ``BEGIN IMMEDIATE`` takes SQLite's file write
    lock before the version is read, so the second opener blocks until the first
    commits its migration and version bump, then re-reads a schema that is already
    current and runs nothing.

    A ``:memory:`` store is private to one connection and needs no cross-process
    lock; the branch makes that explicit rather than paying for a lock nobody can
    contend for.
    """
    if connection.execute("PRAGMA database_list").fetchone()[2] == "":
        yield  # in-memory: no other process can open this file
        return
    deadline = time.monotonic() + _OPEN_LOCK_TIMEOUT_S
    connection.commit()
    acquired = False
    while True:
        try:
            connection.execute("BEGIN IMMEDIATE")
            acquired = True
            break
        except sqlite3.OperationalError:
            if time.monotonic() >= deadline:
                raise
            time.sleep(0.05)
    try:
        yield
    finally:
        if acquired:
            # The body may have closed the connection to refuse it (a database from a
            # newer program). Nothing is left to roll back, and the refusal has already
            # been decided; the lock dies with the connection.
            with contextlib.suppress(sqlite3.ProgrammingError):
                connection.rollback()


def guarded(method: F) -> F:
    """Run ``method`` under the owning store's ``_lock`` (an ``RLock``).

    Stores assign ``self._lock = threading.RLock()`` in ``__init__`` before
    any guarded method can run. Attribute errors fall back to no locking so
    a store that forgot the lock fails loudly in its own tests, not with a
    confusing ``*_locked`` NameError here.
    """

    @functools.wraps(method)
    def wrapper(self: Any, *args: Any, **kwargs: Any) -> Any:
        lock = getattr(self, "_lock", None)
        if lock is None:  # pragma: no cover - construction-order misuse
            return method(self, *args, **kwargs)
        with lock:
            return method(self, *args, **kwargs)

    return wrapper  # type: ignore[return-value]


def make_lock() -> threading.RLock:
    """The per-store lock. Kept a helper so tests can name it."""

    return threading.RLock()


def assert_guarded(store: object, public_methods: list[str]) -> None:
    """Raise if any named public method is missing the ``@guarded`` wrapper.

    A store that holds a single ``sqlite3.Connection`` with
    ``check_same_thread=False`` is only safe under one re-entrant lock taken
    for the whole execute/fetch/commit unit. The failure mode of forgetting
    one decorator is not a loud error at authoring time — it is a torn read
    or ``InterfaceError`` in production under concurrency, which is how the
    live 8330-error repro happened. This makes the omission a test failure.

    ``public_methods`` is the explicit list of names the caller expects to be
    guarded; the check is ``getattr`` identity against the wrapped function
    (``functools.wraps`` preserves ``__wrapped__``). Methods that are not
    listed are not checked, so the list documents intent.
    """
    missing: list[str] = []
    for name in public_methods:
        method = getattr(store, name, None)
        if method is None:
            missing.append(f"{name} (missing)")
        elif not hasattr(method, "__wrapped__"):
            missing.append(name)
    if missing:
        raise AssertionError(
            f"{type(store).__name__} methods not guarded by @guarded: {', '.join(missing)}"
        )
