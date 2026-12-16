# SPDX-FileCopyrightText: (c) TagStudio Contributors
# SPDX-License-Identifier: GPL-3.0-only

import sqlite3
import stat
from collections.abc import Callable, Iterable, Iterator
from contextlib import contextmanager
from dataclasses import dataclass
from pathlib import Path
from typing import Literal

import structlog
from sqlalchemy import (
    Connection,
    Engine,
    Integer,
    String,
    and_,
    column,
    func,
    select,
    table,
    true,
    type_coerce,
)
from sqlalchemy.dialects import sqlite
from sqlalchemy.exc import OperationalError, SQLAlchemyError

from tagstudio.core.constants import SYSTEM_TAG_IDS
from tagstudio.core.library.alchemy.enums import MAX_SQL_VARIABLES
from tagstudio.core.library.alchemy.joins import TagEntry
from tagstudio.core.library.alchemy.library import Library
from tagstudio.core.library.alchemy.models import Entry, Tag
from tagstudio.core.library.ignore import is_globally_ignored
from tagstudio.core.library.management import FileRules, load_management
from tagstudio.core.library.paths import directory_identity, internal_path_checker
from tagstudio.core.library.registry import LibraryRegistry

logger = structlog.get_logger(__name__)

_WRITE_BATCH_SIZE = 256
_targets = table(
    "folder_tag_targets",
    column("id", Integer),
    column("path", String),
    column("file_identity", String),
    schema="temp",
)

type FolderTagReason = Literal[
    "cancelled",
    "database_error",
    "database_busy",
    "files_unavailable",
    "folder_unavailable",
    "rules_unavailable",
    "scope_changed",
    "tags_unavailable",
]


def _never_cancelled() -> bool:
    return False


class FolderTagError(Exception):
    def __init__(self, reason: FolderTagReason) -> None:
        super().__init__(reason)
        self.reason: FolderTagReason = reason


def database_error_reason(error: SQLAlchemyError) -> FolderTagReason:
    if isinstance(error, OperationalError):
        code = getattr(error.orig, "sqlite_errorcode", 0)
        if isinstance(code, int) and (code & 255) in (sqlite3.SQLITE_BUSY, sqlite3.SQLITE_LOCKED):
            return "database_busy"
    return "database_error"


@dataclass(frozen=True, slots=True)
class FolderContents:
    directories: tuple[Path, ...]
    files: tuple[Path, ...]
    next_after: str | None


@dataclass(frozen=True, slots=True)
class FolderTagResult:
    total: int | None = None
    completed: int = 0
    changed: int = 0
    reason: FolderTagReason | None = None

    @property
    def unprocessed(self) -> int | None:
        return None if self.total is None else self.total - self.completed


@dataclass(frozen=True, slots=True)
class FolderTagScope:
    """A pinned library session and rule snapshot for a folder macro window."""

    library: Library
    engine: Engine
    root: Path
    management_dir: Path
    rules: FileRules
    root_identity: tuple[int, int]
    registry: LibraryRegistry
    library_id: str | None

    @classmethod
    def capture(cls, library: Library, registry: LibraryRegistry) -> FolderTagScope:
        root, directory, engine = library.library_dir, library.management_dir, library.engine
        if root is None or directory is None or engine is None:
            raise FolderTagError("scope_changed")
        try:
            identity = library.resource_root_identity or directory_identity(root)
            record = registry.find_by_root(root)
            if record is not None and (
                record.resource_root != root or registry.management_dir(record) != directory
            ):
                raise FolderTagError("scope_changed")
        except (OSError, ValueError, RuntimeError) as error:
            raise FolderTagError("scope_changed") from error
        try:
            rules, _ = load_management(root, management_dir=directory)
        except (OSError, ValueError, TypeError, KeyError, RuntimeError) as error:
            raise FolderTagError("rules_unavailable") from error
        return cls(
            library,
            engine,
            root,
            directory,
            rules,
            identity,
            registry,
            record.id if record is not None else None,
        )

    def is_open(self) -> bool:
        return self.library.engine is self.engine and self.library.library_dir == self.root

    def _check_open(self, cancelled: Callable[[], bool]) -> None:
        if not self.is_open() or (
            self.library.management_rules is not None
            and self.library.management_rules != self.rules
        ):
            raise FolderTagError("scope_changed")
        if cancelled():
            raise FolderTagError("cancelled")

    def _validate(self, cancelled: Callable[[], bool]) -> None:
        self._check_open(cancelled)
        try:
            if (
                self.root.resolve(strict=True) != self.root
                or directory_identity(self.root) != self.root_identity
            ):
                raise FolderTagError("scope_changed")
            if self.library_id is not None:
                record = self.registry.get(self.library_id)
                if (
                    record is None
                    or not record.connected
                    or record.resource_root != self.root
                    or self.registry.management_dir(record) != self.management_dir
                    or (
                        record.root_identity is not None
                        and record.root_identity != self.root_identity
                    )
                ):
                    raise FolderTagError("scope_changed")
        except (OSError, ValueError, RuntimeError) as error:
            raise FolderTagError("scope_changed") from error
        try:
            rules, _ = load_management(self.root, management_dir=self.management_dir)
        except (OSError, ValueError, TypeError, KeyError, RuntimeError) as error:
            raise FolderTagError("rules_unavailable") from error
        if rules != self.rules:
            raise FolderTagError("scope_changed")

    @contextmanager
    def _connect(self, cancelled: Callable[[], bool]) -> Iterator[Connection]:
        with self.engine.connect() as connection:
            native = connection.connection.driver_connection
            assert isinstance(native, sqlite3.Connection)
            # Let SQLite stop before a long root query completes when the window closes.
            native.set_progress_handler(lambda: int(cancelled() or not self.is_open()), 5000)
            try:
                yield connection
            finally:
                native.set_progress_handler(None, 0)

    def _is_direct_directory(self, relative: Path) -> bool:
        absolute = self.root / relative
        if relative.parts and (
            internal_path_checker(self.root, self.management_dir)(relative)
            or is_globally_ignored(relative)
        ):
            return False
        try:
            return absolute.resolve(strict=True) == absolute and absolute.is_dir()
        except OSError, RuntimeError:
            return False

    def _eligible(self, relative: Path):
        path = type_coerce(Entry.path, String)
        clauses = [~func.tagstudio_internal_path(path), ~func.tagstudio_global_ignore(path)]
        if self.rules.mode != "off" and not self.rules.empty_enabled:
            clauses.append(~func.tagstudio_file_excluded(path, self.rules.token()))
        if relative.parts:
            # '/' and '0' are adjacent in the BINARY collation used by the path index.
            # This bounds a literal directory prefix even when its name has LIKE wildcards.
            prefix = relative.as_posix()
            clauses.extend((path >= prefix + "/", path < prefix + "0"))
        return and_(*clauses)

    def _physical_files(self, rows: Iterable[tuple[str, str | None]]) -> Iterator[Path]:
        safe_parents: dict[Path, bool] = {}
        for value, expected in rows:
            path = Path(value)
            if path.parent not in safe_parents:
                safe_parents[path.parent] = self._is_direct_directory(path.parent)
            if not safe_parents[path.parent]:
                continue
            try:
                file = (self.root / path).lstat()
            except OSError:
                continue
            if stat.S_ISREG(file.st_mode) and (
                expected is None or Library._file_identity(file) == expected
            ):
                yield path

    def browse(
        self,
        relative: Path,
        *,
        after: str | None = None,
        page_size: int = 256,
        cancelled: Callable[[], bool] = _never_cancelled,
    ) -> FolderContents:
        """Read only the expanded branch and fetch its direct files in bounded pages."""
        self._validate(cancelled)
        if not self._is_direct_directory(relative):
            raise FolderTagError("folder_unavailable")

        path = type_coerce(Entry.path, String)
        offset = len(relative.as_posix()) + 2 if relative.parts else 1
        suffix = func.substr(path, offset)
        separator = func.instr(suffix, "/")
        eligible = self._eligible(relative)
        folders: tuple[Path, ...] = ()
        files: list[Path] = []
        more: str | None = after
        with self._connect(cancelled) as connection:
            if after is None:
                name = func.substr(suffix, 1, separator - 1)
                names = connection.scalars(
                    select(name).where(eligible, separator > 0).distinct()
                ).all()
                folders = tuple(
                    child
                    for name in sorted(names, key=str.casefold)
                    if self._is_direct_directory(child := relative / name)
                )

            # Some recorded paths can be missing. Keep reading until there is a visible
            # page or the branch ends so a run of missing files cannot strand later rows.
            while len(files) < page_size:
                self._check_open(cancelled)
                limit = page_size - len(files)
                query = select(path).where(eligible, separator == 0).order_by(path).limit(limit + 1)
                if more is not None:
                    query = query.where(path > more)
                rows = connection.scalars(query).all()
                files.extend(self._physical_files((value, None) for value in rows[:limit]))
                more = rows[limit - 1] if len(rows) > limit else None
                if more is None:
                    break
        self._check_open(cancelled)
        return FolderContents(folders, tuple(files), more)

    def append_tags(
        self,
        relative: Path,
        tag_ids: Iterable[int],
        *,
        cancelled: Callable[[], bool] = _never_cancelled,
        progress: Callable[[int, int], None] | None = None,
    ) -> FolderTagResult:
        """Append ordinary tags to matching indexed files in short transactions."""
        total = None
        examined = completed = changed = 0
        reason: FolderTagReason | None = None
        try:
            self._validate(cancelled)
            if not self._is_direct_directory(relative):
                raise FolderTagError("folder_unavailable")
            tags = tuple(dict.fromkeys(tag_ids))
            if not tags or SYSTEM_TAG_IDS.intersection(tags):
                raise FolderTagError("tags_unavailable")

            with self._connect(cancelled) as connection:
                # Staging a compact SQLite snapshot gives a stable total and pins each
                # ID to its original path without loading all ORM objects or holding a
                # read transaction while files are checked and the first batch is written.
                connection.exec_driver_sql("DROP TABLE IF EXISTS temp.folder_tag_targets")
                connection.exec_driver_sql(
                    "CREATE TEMP TABLE folder_tag_targets "
                    "(id INTEGER PRIMARY KEY, path TEXT NOT NULL, file_identity TEXT)"
                )
                connection.execute(
                    sqlite.insert(_targets).from_select(
                        ("id", "path", "file_identity"),
                        select(Entry.id, Entry.path, Entry.file_identity).where(
                            self._eligible(relative)
                        ),
                    )
                )
                total = connection.scalar(select(func.count()).select_from(_targets)) or 0
                connection.commit()
                if progress is not None:
                    progress(0, total)
                previous_id = None
                while examined < total:
                    self._validate(cancelled)
                    query = select(_targets).order_by(_targets.c.id).limit(_WRITE_BATCH_SIZE)
                    if previous_id is not None:
                        query = query.where(_targets.c.id > previous_id)
                    rows = connection.execute(query).all()
                    connection.commit()
                    physical = set(
                        self._physical_files((row.path, row.file_identity) for row in rows)
                    )
                    ids = [row.id for row in rows if Path(row.path) in physical]
                    self._check_open(cancelled)
                    batch_completed, batch_changed = self._append_batch(
                        connection, ids, tags, cancelled
                    )
                    previous_id = rows[-1].id
                    examined += len(rows)
                    completed += batch_completed
                    changed += batch_changed
                    if progress is not None:
                        progress(examined, total)
            if completed < total:
                reason = "files_unavailable"
        except FolderTagError as error:
            reason = error.reason
        except SQLAlchemyError as error:
            if cancelled():
                reason = "cancelled"
            elif not self.is_open():
                reason = "scope_changed"
            else:
                logger.warning("Folder tag transaction failed", root=self.root, error=error)
                reason = database_error_reason(error)
        return FolderTagResult(total, completed, changed, reason)

    def _append_batch(
        self,
        connection: Connection,
        ids: list[int],
        tags: tuple[int, ...],
        cancelled: Callable[[], bool],
    ) -> tuple[int, int]:
        if not ids:
            return 0, 0
        # A file can move or be removed after the initial snapshot. Rejoin on its
        # exact stored path and identity in the write transaction, not just its ID.
        current = (
            select(Entry.id)
            .join(
                _targets,
                and_(
                    Entry.id == _targets.c.id,
                    Entry.path == _targets.c.path,
                    Entry.file_identity.is_not_distinct_from(_targets.c.file_identity),
                ),
            )
            .where(Entry.id.in_(ids))
            .subquery()
        )
        # Allow many selections without exceeding SQLite's variable limit.
        tag_batch = MAX_SQL_VARIABLES - len(ids) - 1
        changed: set[int] = set()
        with connection.begin():
            for start in range(0, len(tags), tag_batch):
                selected_tags = Tag.id.in_(tags[start : start + tag_batch])
                pairs = select(Tag.id, current.c.id).select_from(current).join(Tag, selected_tags)
                action = (
                    sqlite.insert(TagEntry)
                    .from_select(("tag_id", "entry_id"), pairs.where(true()))
                    .on_conflict_do_nothing()
                    .returning(TagEntry.entry_id)
                )
                changed.update(connection.scalars(action))
                count = connection.scalar(
                    select(func.count()).select_from(Tag).where(selected_tags)
                )
                if count != len(tags[start : start + tag_batch]):
                    raise FolderTagError("tags_unavailable")
            completed = connection.scalar(select(func.count()).select_from(current)) or 0
            self._check_open(cancelled)
        return completed, len(changed)
