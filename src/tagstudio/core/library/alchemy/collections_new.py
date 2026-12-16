# SPDX-FileCopyrightText: (c) TagStudio Contributors
# SPDX-License-Identifier: GPL-3.0-only
"""Library-local intake. The entry and its membership share the same transaction."""

from dataclasses import dataclass
from datetime import datetime
from time import time
from uuid import uuid4

from sqlalchemy import Engine, text
from sqlalchemy.orm import Session

SCHEMA = (
    """CREATE TABLE muse_batches (
        id TEXT PRIMARY KEY, state TEXT NOT NULL CHECK(state IN ('initial','pending','saved')),
        recorded REAL, managed REAL, revision INTEGER NOT NULL DEFAULT 0)""",
    """CREATE UNIQUE INDEX one_active_batch ON muse_batches(state) WHERE state!='saved'""",
    """CREATE TABLE muse_members (entry_id INTEGER PRIMARY KEY, batch_id TEXT NOT NULL
        REFERENCES muse_batches(id))""",
    "CREATE INDEX muse_by_batch ON muse_members(batch_id)",
    """CREATE TRIGGER muse_detach AFTER DELETE ON entries BEGIN
        DELETE FROM muse_members WHERE entry_id=OLD.id;
    END""",
    """CREATE TRIGGER muse_clear AFTER UPDATE OF is_new ON entries
        WHEN OLD.is_new AND NOT NEW.is_new BEGIN
        DELETE FROM muse_members WHERE entry_id=OLD.id;
    END""",
    """CREATE TRIGGER muse_empty AFTER DELETE ON muse_members BEGIN
        UPDATE muse_batches SET revision=revision+1 WHERE id=OLD.batch_id;
        DELETE FROM muse_batches WHERE id=OLD.batch_id AND NOT EXISTS
            (SELECT 1 FROM muse_members WHERE batch_id=OLD.batch_id);
    END""",
    """CREATE TRIGGER muse_resize AFTER UPDATE OF file_size ON entries
        WHEN OLD.file_size IS NOT NEW.file_size BEGIN
        UPDATE muse_batches SET revision=revision+1 WHERE id=(
            SELECT batch_id FROM muse_members WHERE entry_id=NEW.id);
    END""",
)


def migrate(conn):
    for sql in SCHEMA:
        conn.execute(sql)
    if conn.execute("SELECT 1 FROM entries WHERE is_new LIMIT 1").fetchone():
        batch = uuid4().hex
        conn.execute("INSERT INTO muse_batches(id,state) VALUES (?,'saved')", (batch,))
        conn.execute("INSERT INTO muse_members SELECT id,? FROM entries WHERE is_new", (batch,))


def enroll(session: Session, ids: list[int], *, initial: bool) -> None:
    if not ids:
        return
    mode = {"state": "initial" if initial else "pending"}
    key = session.scalar(text("SELECT id FROM muse_batches WHERE state=:state"), mode)
    if not key:
        key = uuid4().hex
        session.execute(
            text("INSERT INTO muse_batches(id,state,recorded) VALUES (:key,:state,:stamp)"),
            dict(mode, key=key, stamp=time()),
        )
    session.execute(
        text("INSERT INTO muse_members VALUES (:entry,:key)"),
        [{"entry": entry, "key": key} for entry in ids],
    )
    session.execute(text("UPDATE muse_batches SET revision=revision+1 WHERE id=:key"), {"key": key})


def finish_initial(engine: Engine) -> None:
    with engine.begin() as conn:
        conn.exec_driver_sql("UPDATE muse_batches SET state='saved' WHERE state='initial'")
        conn.exec_driver_sql("DELETE FROM versions WHERE key='MUSE_INITIAL_SCAN'")


@dataclass(frozen=True)
class Batch:
    key: str
    recorded: float | None
    managed: float | None
    count: int
    size: int | None
    revision: int


def local_date(value: float) -> str:
    return datetime.fromtimestamp(value).strftime("%Y-%m-%d %H/%M/%S")


def batches(engine: Engine, *, pending: bool = False) -> list[Batch]:
    with engine.connect() as conn:
        rows = conn.execute(
            text("""
            SELECT b.id,b.recorded,b.managed,count(*),
                CASE WHEN count(e.file_size)=count(*) THEN sum(e.file_size) END,b.revision
            FROM muse_batches b JOIN muse_members m ON m.batch_id=b.id
            JOIN entries e ON e.id=m.entry_id
            WHERE b.state=:state AND (e.is_new OR b.state='pending')
            GROUP BY b.id ORDER BY b.recorded DESC,b.rowid DESC
        """),
            {"state": "pending" if pending else "saved"},
        )
        return [Batch(*row) for row in rows]


def decide(engine: Engine, batch: Batch, action: str) -> bool:
    """Compare the displayed revision under a write lock before consuming the snapshot."""
    if action not in ("save", "manage", "cancel", "clear", "open"):
        raise ValueError(action)
    state = "saved" if action in ("clear", "open") else "pending"
    params = {"key": batch.key, "revision": batch.revision, "state": state}
    members = "SELECT entry_id FROM muse_members WHERE batch_id=:key"
    with engine.begin() as conn:
        matched = conn.execute(
            text("""
            UPDATE muse_batches SET revision=revision+1
            WHERE id=:key AND state=:state AND revision=:revision
        """),
            params,
        )
        if matched.rowcount != 1:
            return False
        if action == "cancel":
            conn.execute(text("DELETE FROM muse_members WHERE batch_id=:key"), params)
        elif action == "clear":
            conn.execute(text(f"UPDATE entries SET is_new=0 WHERE id IN ({members})"), params)
        elif action != "open":
            conn.execute(text(f"UPDATE entries SET is_new=1 WHERE id IN ({members})"), params)
            conn.execute(text("UPDATE muse_batches SET state='saved' WHERE id=:key"), params)
    return True


def mark_open(engine: Engine, key: str, clicked: float) -> None:
    """Record the click time only once the requested collection has been displayed."""
    with engine.begin() as conn:
        conn.execute(
            text("UPDATE muse_batches SET managed=:stamp WHERE id=:key AND state='saved'"),
            {"stamp": clicked, "key": key},
        )
