# SPDX-FileCopyrightText: (c) TagStudio Contributors
# SPDX-License-Identifier: GPL-3.0-only

"""A library's pending import comparison and its dedicated new-file collection."""

import json
from dataclasses import dataclass
from time import time
from typing import TYPE_CHECKING
from uuid import uuid4

from sqlalchemy import text

if TYPE_CHECKING:
    from sqlalchemy.orm import Session

    from tagstudio.core.library.alchemy.disconnected import ScanResult
    from tagstudio.core.library.alchemy.library import Library


@dataclass(frozen=True)
class ImportDelta:
    key: str
    total: int
    added_ids: frozenset[int]
    missing_ids: frozenset[int]
    batch_key: str | None

    @property
    def pending(self) -> bool:
        return bool(self.added_ids or self.missing_ids)


def persist_import_delta(session: Session, result: ScanResult) -> None:
    if not result.complete or result.error:
        raise ValueError("Cannot persist an incomplete import comparison")
    session.execute(text("UPDATE muse_batches SET state='saved' WHERE state='initial'"))
    session.execute(text("DELETE FROM versions WHERE key='MUSE_INITIAL_SCAN'"))
    session.execute(text("""
        CREATE TABLE IF NOT EXISTS muse_import_delta (
            singleton INTEGER PRIMARY KEY CHECK (singleton=1),
            id TEXT NOT NULL, total INTEGER NOT NULL, batch_id TEXT, missing TEXT NOT NULL
        )
    """))
    # A copied database may already contain an import. Its old new-file collection is history.
    session.execute(text("DELETE FROM muse_import_delta"))
    if not result.added_ids and not result.missing_ids:
        return

    batch = None
    if result.added_ids:
        batch = uuid4().hex
        params = {"batch": batch, "ids": json.dumps(list(result.added_ids)), "recorded": time()}
        session.execute(text("""
            INSERT INTO muse_batches(id,state,recorded) VALUES (:batch,'saved',:recorded)
        """), params)
        session.execute(text("""
            INSERT INTO muse_members(entry_id,batch_id) SELECT value,:batch FROM json_each(:ids)
        """), params)
        session.execute(text("""
            UPDATE entries SET is_new=1 WHERE id IN (SELECT value FROM json_each(:ids))
        """), params)

    missing = session.execute(text("""
        SELECT entry_id, token FROM muse_disconnected
        WHERE entry_id IN (SELECT value FROM json_each(:ids))
    """), {"ids": json.dumps(list(result.missing_ids))})
    session.execute(text("""
        INSERT INTO muse_import_delta VALUES (1,:id,:total,:batch,:missing)
    """), {
        "id": uuid4().hex,
        "total": result.total,
        "batch": batch,
        "missing": json.dumps(dict(missing.tuples().all())),
    })


def read_import_delta(library: Library) -> ImportDelta | None:
    engine = library.engine
    if engine is None:
        return None
    with engine.connect() as connection:
        if not connection.exec_driver_sql("""
            SELECT 1 FROM sqlite_schema WHERE type='table' AND name='muse_import_delta'
        """).scalar():
            return None
        row = connection.exec_driver_sql("""
            SELECT id,total,batch_id FROM muse_import_delta WHERE singleton=1
        """).one_or_none()
        if row is None:
            return None
        key, total, batch = row
        added = connection.execute(text("""
            SELECT e.id FROM muse_members AS m JOIN entries AS e ON e.id=m.entry_id
            WHERE m.batch_id=:batch AND e.is_new
        """), {"batch": batch}).scalars()
        missing = connection.exec_driver_sql("""
            SELECT d.entry_id
            FROM muse_import_delta AS i, json_each(i.missing) AS m
            JOIN muse_disconnected AS d ON d.entry_id=CAST(m.key AS INTEGER) AND d.token=m.value
            WHERE i.singleton=1
        """).scalars()
        return ImportDelta(key, total, frozenset(added), frozenset(missing), batch)


def retire_empty_import(library: Library, expected: ImportDelta) -> None:
    """After a verified scan, retire only this session, rechecking both scopes atomically."""
    engine = library.engine
    if engine is None or expected.pending:
        return
    with engine.begin() as connection:
        connection.execute(text("""
            DELETE FROM muse_import_delta
            WHERE singleton=1 AND id=:id
              AND NOT EXISTS (
                SELECT 1 FROM muse_members m JOIN entries e ON e.id=m.entry_id
                WHERE m.batch_id=muse_import_delta.batch_id AND e.is_new
              )
              AND NOT EXISTS (
                SELECT 1 FROM json_each(muse_import_delta.missing) m
                JOIN muse_disconnected d ON d.entry_id=CAST(m.key AS INTEGER) AND d.token=m.value
              )
        """), {"id": expected.key})


def clear_import_delta(library: Library, expected: ImportDelta) -> bool:
    """End the same import comparison even if individual files have since reconnected."""
    engine = library.engine
    if engine is None:
        return False
    with engine.begin() as connection:
        row = connection.execute(text("""
            DELETE FROM muse_import_delta WHERE singleton=1 AND id=:id RETURNING batch_id
        """), {"id": expected.key}).one_or_none()
        if row is None:
            return False
        connection.execute(text("""
            UPDATE entries SET is_new=0
            WHERE id IN (SELECT entry_id FROM muse_members WHERE batch_id=:batch)
        """), {"batch": row[0]})
    return True
