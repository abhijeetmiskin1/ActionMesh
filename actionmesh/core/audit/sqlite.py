"""Durable SQLite backend for the audit chain.

Standard library only, matching ``actionmesh.core.storage.SQLiteStore``. The
schema is plain relational SQL with ``seq`` as the primary key, so moving to
PostgreSQL later is a driver change rather than a redesign.

Append-only is enforced by the schema, not by convention: ``seq`` is a PRIMARY
KEY, so a second write at a position that already exists raises rather than
overwriting history.
"""

from __future__ import annotations

import json
import sqlite3
from collections.abc import Callable
from datetime import datetime
from pathlib import Path

from actionmesh.core.sqlite_guard import guarded, make_lock, open_serialized
from actionmesh.protocol.models import GENESIS_HASH, AuditRecord

_COLUMNS = (
    "seq, record_id, timestamp, kind, actor, subject, decision, result, "
    "reason, payload, prev_hash, record_hash"
)


class SqliteAuditBackend:
    """Append-only durable sink for :class:`AuditRecord`."""

    def __init__(self, path: str | Path = ":memory:") -> None:
        self.path = str(path)
        self.connection = sqlite3.connect(self.path, check_same_thread=False, timeout=30.0)
        self._lock = make_lock()
        with open_serialized(self.connection):
            self.connection.execute(
                "CREATE TABLE IF NOT EXISTS audit_records ("
                "seq INTEGER PRIMARY KEY, "
                "record_id TEXT NOT NULL UNIQUE, "
                "timestamp TEXT NOT NULL, "
                "kind TEXT NOT NULL, "
                "actor TEXT NOT NULL, "
                "subject TEXT NOT NULL, "
                "decision TEXT NOT NULL, "
                "result TEXT NOT NULL, "
                "reason TEXT NOT NULL, "
                "payload TEXT NOT NULL, "
                "prev_hash TEXT NOT NULL, "
                "record_hash TEXT NOT NULL)"
            )
            self.connection.commit()

    @guarded
    def append_serialized(self, build: Callable[[int, str], AuditRecord]) -> AuditRecord:
        """Assign ``(seq, prev_hash)`` from the durable chain and insert, atomically.

        Only the backend sees the durable chain, because it is the object every process
        shares. Computing the position from a process-local record list put two backends
        on the same ``seq`` the moment both had appended, and the loser's ``INSERT``
        raised ``IntegrityError`` — a live execution that left no audit record. Here
        ``BEGIN IMMEDIATE`` serialises appenders across processes, and the next position
        and link are read from the table itself rather than from memory.
        """
        with open_serialized(self.connection):
            row = self.connection.execute(
                "SELECT seq, record_hash FROM audit_records ORDER BY seq DESC LIMIT 1"
            ).fetchone()
            next_seq = (row[0] + 1) if row else 0
            prev_hash = row[1] if row else GENESIS_HASH
            record = build(next_seq, prev_hash)
            dumped = record.model_dump()
            self.connection.execute(
                f"INSERT INTO audit_records ({_COLUMNS}) "
                "VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)",
                (
                    record.seq,
                    record.record_id,
                    dumped["timestamp"],
                    record.kind,
                    record.actor,
                    record.subject,
                    record.decision,
                    record.result,
                    record.reason,
                    json.dumps(dumped["payload"], sort_keys=True),
                    record.prev_hash,
                    record.record_hash,
                ),
            )
            self.connection.commit()
            return record

    @guarded
    def write(self, record: AuditRecord) -> None:
        """Append one record. Fails loudly if ``seq`` already exists."""
        dumped = record.model_dump()
        self.connection.execute(
            f"INSERT INTO audit_records ({_COLUMNS}) "
            "VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)",
            (
                record.seq,
                record.record_id,
                dumped["timestamp"],
                record.kind,
                record.actor,
                record.subject,
                record.decision,
                record.result,
                record.reason,
                json.dumps(dumped["payload"], sort_keys=True),
                record.prev_hash,
                record.record_hash,
            ),
        )
        self.connection.commit()

    @guarded
    def read_all(self) -> list[AuditRecord]:
        """Every record, in chain order."""
        rows = self.connection.execute(
            f"SELECT {_COLUMNS} FROM audit_records ORDER BY seq"
        ).fetchall()
        return [self._to_record(row) for row in rows]

    @guarded
    def count(self) -> int:
        row = self.connection.execute(
            "SELECT COUNT(*) FROM audit_records"
        ).fetchone()
        return int(row[0]) if row else 0

    @guarded
    def prune(self, keep: int) -> int:
        """Delete all but the newest ``keep`` records; return how many went.

        Chain-preserving: the surviving suffix still links from its own first row's
        ``prev_hash``, so :func:`compute_hash` and ``verify`` remain valid. Callers
        must have verified the chain *before* calling, or a broken prefix would be
        deleted and its damage forgotten. Returns 0 when nothing needed dropping.
        """
        if keep < 0:
            raise ValueError("keep cannot be negative")
        row = self.connection.execute(
            "SELECT MAX(seq) FROM audit_records"
        ).fetchone()
        newest = row[0] if row else None
        if newest is None:
            return 0
        cutoff = newest - keep
        if cutoff < 0:
            return 0
        cursor = self.connection.execute(
            "DELETE FROM audit_records WHERE seq < ?", (cutoff + 1,)
        )
        self.connection.commit()
        return cursor.rowcount

    @staticmethod
    def _to_record(row: tuple) -> AuditRecord:
        return AuditRecord(
            seq=row[0],
            record_id=row[1],
            # The ISO string is exactly what compute_hash() hashed, so a
            # round-tripped record re-verifies to the same digest.
            timestamp=datetime.fromisoformat(row[2]),
            kind=row[3],
            actor=row[4],
            subject=row[5],
            decision=row[6],
            result=row[7],
            reason=row[8],
            payload=json.loads(row[9]),
            prev_hash=row[10],
            record_hash=row[11],
        )

    @guarded
    def close(self) -> None:
        self.connection.close()


__all__ = ["SqliteAuditBackend"]
