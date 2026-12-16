# SPDX-FileCopyrightText: (c) TagStudio Contributors
# SPDX-License-Identifier: MIT


from pathlib import Path
from sqlite3 import Connection


def sqlite_file_uri(path: Path) -> str:
    """Build a SQLite URI for a filesystem path, including Windows shares."""
    uri = path.absolute().as_uri()
    if uri.startswith("file://") and not uri.startswith("file:///"):
        # SQLite expects the UNC host in the path with an empty URI authority.
        return "file:////" + uri.removeprefix("file://")
    return uri


def list_tables(con: Connection) -> list[str]:
    return [
        row[0]
        for row in con.execute("SELECT name FROM sqlite_master WHERE type == 'table'").fetchall()
    ]
