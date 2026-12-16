# SPDX-FileCopyrightText: (c) TagStudio Contributors
# SPDX-License-Identifier: GPL-3.0-only

"""Persist verified absences separately from notification acknowledgment."""

from __future__ import annotations

import json
import os
import stat
from collections.abc import Callable, Iterable
from dataclasses import dataclass
from datetime import UTC, datetime
from itertools import batched, chain
from pathlib import Path
from typing import TYPE_CHECKING
from uuid import uuid4

from sqlalchemy import (
    Column,
    Engine,
    Integer,
    MetaData,
    String,
    Table,
    delete,
    or_,
    select,
    text,
    update,
)
from sqlalchemy.dialects.sqlite import insert
from sqlalchemy.orm import Session, load_only

from tagstudio.core.library.alchemy.models import Entry
from tagstudio.core.library.ignore import build_ignore_matcher, is_globally_ignored
from tagstudio.core.library.paths import (
    directory_identity,
    internal_path_checker,
    walk_library_files,
)

if TYPE_CHECKING:
    from tagstudio.core.library.alchemy.library import Library


STATE = Table(
    "muse_disconnected",
    MetaData(),
    Column("entry_id", Integer, primary_key=True),
    Column("token", String, nullable=False),
    Column("acknowledged", Integer, nullable=False),
)

_DETACH = """CREATE TRIGGER IF NOT EXISTS muse_disconnected_detach AFTER DELETE ON entries
BEGIN DELETE FROM muse_disconnected WHERE entry_id=OLD.id; END"""
# Offline, recall-on-open, recall-on-data-access. A placeholder can report a path
# without the underlying resource being available; do not open or hydrate it.
_OFFLINE_ATTRIBUTES = 0x1000 | 0x40000 | 0x400000
_RECONCILE_BATCH_SIZE = 128


def ensure_schema(engine: Engine) -> None:
    """Install the compatible format-500 extension as a single transaction."""
    objects = (
        "SELECT count(*) FROM sqlite_master WHERE name IN "
        "('muse_disconnected', 'muse_disconnected_detach')"
    )
    with engine.begin() as conn:
        if conn.exec_driver_sql(objects).scalar_one() == 2:
            return
        conn.exec_driver_sql("""CREATE TABLE IF NOT EXISTS muse_disconnected (
            entry_id INTEGER PRIMARY KEY, token TEXT NOT NULL, acknowledged INTEGER NOT NULL
        )""")
        conn.exec_driver_sql(_DETACH)


@dataclass(frozen=True)
class MissingRecord:
    entry_id: int
    token: str
    path: Path
    custom_cover: str | None


@dataclass(frozen=True)
class ScanResult:
    complete: bool = False
    changed: bool = False
    total: int = 0
    added_ids: tuple[int, ...] = ()
    missing_ids: tuple[int, ...] = ()
    restored_ids: tuple[int, ...] = ()
    error: str | None = None


@dataclass(frozen=True)
class ClearResult:
    removed_ids: tuple[int, ...] = ()
    restored_ids: tuple[int, ...] = ()
    complete: bool = False
    error: str | None = None
    needs_reindex: bool = False


def scope_ids(entry_ids: Iterable[int]):
    return text("SELECT value FROM json_each(:management_scope)").bindparams(
        management_scope=json.dumps(list(entry_ids))
    )


def records(
    library: Library, *, pending: bool = False, entry_ids: Iterable[int] | None = None
) -> list[MissingRecord]:
    if library.engine is None:
        return []
    statement = select(Entry.id, STATE.c.token, Entry.path, Entry.custom_cover).join(
        STATE, STATE.c.entry_id == Entry.id
    )
    if pending:
        statement = statement.where(STATE.c.acknowledged == 0)
    if entry_ids is not None:
        statement = statement.where(Entry.id.in_(scope_ids(entry_ids)))
    with Session(library.engine) as session:
        return [MissingRecord(*row) for row in session.execute(statement.order_by(Entry.id))]


def acknowledge(library: Library, displayed: Iterable[MissingRecord]) -> None:
    params = [{"record_id": record.entry_id, "record_token": record.token} for record in displayed]
    if library.engine is None or not params:
        return
    with Session(library.engine) as session, session.begin():
        session.execute(
            text("""
            UPDATE muse_disconnected SET acknowledged=1
            WHERE entry_id=:record_id AND token=:record_token
        """),
            params,
        )


def _not_found(error: OSError) -> bool:
    # Windows may map several network errors to a Python not-found exception.
    return isinstance(error, FileNotFoundError) and getattr(error, "winerror", None) in (None, 2, 3)


def _unavailable(info: os.stat_result) -> bool:
    return bool(getattr(info, "st_file_attributes", 0) & _OFFLINE_ATTRIBUTES)


@dataclass(frozen=True)
class _Resource:
    library: Library
    engine: Engine
    location: Path
    root: Path
    identity: tuple[int, int]

    @classmethod
    def open(cls, library: Library) -> _Resource:
        engine, location = library.engine, library.library_dir
        if engine is None or location is None:
            raise OSError("No library is open")
        root = location.resolve(strict=True)
        identity = directory_identity(root)
        expected = library.resource_root_identity
        if identity == (0, 0) or (expected is not None and identity != expected):
            raise OSError(f"Library resource root changed: {location}")
        resource = cls(library, engine, location, root, identity)
        resource.check()
        return resource

    def check(self, *, verify_listing: bool = True) -> None:
        if (
            self.library.engine is not self.engine
            or self.library.library_dir != self.location
            or self.location.resolve(strict=True) != self.root
            or directory_identity(self.root) != self.identity
        ):
            raise OSError(f"Library resource root changed: {self.location}")
        if verify_listing:
            _open_directory(self.root)


def _open_directory(folder: Path) -> None:
    if _unavailable(folder.stat()):
        raise OSError(f"Library directory is unavailable: {folder}")
    with os.scandir(folder) as children:
        next(children, None)


class _Probe:
    """Check a tracked path without treating broken redirects or I/O errors as absence."""

    def __init__(self, root: Path, *, cache_parents: bool = False):
        self.root = root
        self.cache_parents = cache_parents
        self._canonical_parents: set[Path] = set()
        self._listed: dict[Path, set[str]] = {}

    def observe(self, path: Path) -> os.stat_result | None:
        candidate = self.root / path
        try:
            info = candidate.lstat()
        except OSError as error:
            if not _not_found(error) or not self._listed_absence(candidate):
                raise
            return None
        if _unavailable(info) or stat.S_ISLNK(info.st_mode) or not self._canonical(candidate, info):
            raise OSError(f"Library file is unavailable or redirected: {candidate}")
        return info if stat.S_ISREG(info.st_mode) else None

    def _canonical(self, candidate: Path, info: os.stat_result) -> bool:
        reparse = getattr(info, "st_file_attributes", 0) & stat.FILE_ATTRIBUTE_REPARSE_POINT
        if not self.cache_parents or reparse:
            return candidate.resolve(strict=True) == candidate
        parent = candidate.parent
        if parent not in self._canonical_parents:
            if parent.resolve(strict=True) != parent or _unavailable(parent.stat()):
                return False
            self._canonical_parents.add(parent)
        return True

    def _listed_absence(self, candidate: Path) -> bool:
        folder = candidate.parent
        while folder.is_relative_to(self.root):
            known = self._listed.get(folder)
            if known is not None:
                return os.path.normcase(candidate.name) not in known
            try:
                resolved = folder.resolve(strict=True)
            except OSError as error:
                if not _not_found(error) or folder == self.root:
                    return False
                # A dangling link also looks absent to resolve(). Its own
                # directory entry disqualifies it from authoritative absence.
                try:
                    folder.lstat()
                except OSError as own_error:
                    if not _not_found(own_error):
                        return False
                else:
                    return False
                candidate = folder
                folder = folder.parent
                continue
            if resolved != folder or _unavailable(folder.stat()):
                return False
            with os.scandir(folder) as children:
                known = {os.path.normcase(child.name) for child in children}
            self._listed[folder] = known
            return os.path.normcase(candidate.name) not in known
        return False


def matches_recorded_file(
    library: Library, entry: Entry, info: os.stat_result, *, allow_different_volume: bool = False
) -> bool:
    """Use identity when available, or same path and recorded size/modification metadata."""
    identity = library._file_identity(info, require_single_link=False)
    if entry.file_identity and identity:
        if entry.file_identity == identity:
            return True
        same_volume = entry.file_identity.partition(":")[0] == identity.partition(":")[0]
        if not allow_different_volume or same_volume:
            return False
    observed = datetime.fromtimestamp(info.st_mtime, UTC).replace(tzinfo=None)
    return entry.file_size == info.st_size and (
        entry.filesystem_modified == observed
        or (
            entry.filesystem_modified is None
            and entry.date_modified == datetime.fromtimestamp(info.st_mtime)
        )
    )


def _is_different_file(library: Library, entry: Entry, info: os.stat_result) -> bool:
    identity = library._file_identity(info, require_single_link=False)
    return bool(entry.file_identity and identity and identity != entry.file_identity)


def confirmed_absent(root: Path, path: Path) -> bool:
    try:
        return _Probe(root).observe(path) is None
    except OSError:
        return False


def lock_writes(session: Session) -> None:
    # Acquire SQLite's write lock before reading snapshots which will be changed.
    session.execute(text("UPDATE muse_disconnected SET acknowledged=acknowledged WHERE 0"))


def _selected_entries(
    session: Session, affected_paths: Iterable[Path] | None, *, paths_only: bool = False
) -> Iterable[Entry]:
    query = select(Entry)
    if paths_only:
        query = query.options(load_only(Entry.id, Entry.path))
    if affected_paths is None:
        yield from session.scalars(query.execution_options(yield_per=512))
        return
    seen: set[int] = set()
    for group in batched(set(affected_paths), 128, strict=False):
        conditions = []
        for path in group:
            if path == Path():
                yield from session.scalars(query.where(Entry.id.not_in(scope_ids(seen))))
                return
            conditions.extend(
                (
                    Entry.path == path,
                    Entry.path.startswith(path.as_posix() + "/", autoescape=True),
                )
            )
        for entry in session.scalars(query.where(or_(*conditions))):
            if entry.id not in seen:
                seen.add(entry.id)
                yield entry


def _observe_presence(
    resource: _Resource,
    entries: Iterable[Entry],
    excluded: Callable[[Path], bool],
    current: set[int],
    *,
    strict: bool,
) -> tuple[list[int], list[int], bool]:
    missing: list[int] = []
    restored: list[int] = []
    observed: list[tuple[int, Path]] = []
    probe = _Probe(resource.root)
    complete = True
    for entry in entries:
        if excluded(entry.path):
            continue
        try:
            info = probe.observe(entry.path)
        except OSError:
            if strict:
                raise
            complete = False
            continue
        if info is None:
            if strict:
                observed.append((entry.id, entry.path))
            else:
                missing.append(entry.id)
        elif entry.id in current and matches_recorded_file(
            resource.library, entry, info, allow_different_volume=strict
        ):
            restored.append(entry.id)
        elif entry.id in current and strict:
            # One indexed path cannot simultaneously describe two different
            # files. Preserve the prior record and decline to publish a count.
            raise OSError(f"Cannot confirm the identity of {entry.path}")

    # Check absences again with an independent directory access cache before writing.
    probe = _Probe(resource.root)
    for entry_id, path in observed:
        if probe.observe(path) is not None:
            raise OSError(f"Library changed during import: {path}")
        missing.append(entry_id)
    return missing, restored, complete


def _save_presence(
    session: Session,
    missing: list[int],
    restored: list[int],
    current: set[int],
    *,
    notify: bool,
) -> bool:
    if restored:
        session.execute(delete(STATE).where(STATE.c.entry_id.in_(scope_ids(restored))))
    new = [entry_id for entry_id in missing if entry_id not in current]
    if new:
        session.execute(
            insert(STATE),
            [
                {"entry_id": entry_id, "token": uuid4().hex, "acknowledged": int(not notify)}
                for entry_id in new
            ],
        )
    if missing and not notify:
        session.execute(
            update(STATE).where(STATE.c.entry_id.in_(scope_ids(missing))).values(acknowledged=1)
        )
    return bool(new or restored)


def _occurrences(session: Session, ids: tuple[int, ...]) -> dict[int, str]:
    return dict(
        session.execute(select(STATE.c.entry_id, STATE.c.token).where(STATE.c.entry_id.in_(ids)))
        .tuples()
        .all()
    )


def reconcile(
    library: Library, affected_paths: Iterable[Path] | None = None, *, notify: bool = True
) -> ScanResult:
    """Recheck tracked entries after the canonical indexer has processed arrivals and moves."""
    missing: list[int] = []
    restored: list[int] = []
    changed = False
    total = 0
    try:
        resource = _Resource.open(library)
        excluded = internal_path_checker(resource.root, library.management_dir)
        with Session(resource.engine) as session:
            current = set(session.scalars(select(STATE.c.entry_id)))
            snapshot = [
                (entry.id, entry.path)
                for entry in _selected_entries(session, affected_paths, paths_only=True)
                if not excluded(entry.path)
            ]
        total = len(snapshot)
        probe = _Probe(resource.root, cache_parents=True)
        candidates = {}
        complete = True
        for entry_id, path in snapshot:
            try:
                if probe.observe(path) is None or entry_id in current:
                    candidates[entry_id] = path
            except OSError:
                complete = False
        resource.check()
        # Ordinary detection can commit in bounded groups. Clear uses one
        # transaction and separately revalidates the user's selection.
        for batch in batched(candidates, _RECONCILE_BATCH_SIZE, strict=False):
            with Session(resource.engine) as session:
                before = {
                    entry.id: entry
                    for entry in session.scalars(select(Entry).where(Entry.id.in_(batch)))
                    if entry.path == candidates[entry.id]
                }
                tokens = _occurrences(session, batch)
            absent, recovered, checked = _observe_presence(
                resource, before.values(), excluded, set(tokens), strict=False
            )
            if notify:
                missing.extend(entry_id for entry_id in absent if entry_id in tokens)
                absent = [entry_id for entry_id in absent if entry_id not in tokens]
            checked_ids = tuple(set(absent) | set(recovered))
            complete &= checked
            if not checked_ids:
                continue
            resource.check()
            with Session(resource.engine) as session, session.begin():
                lock_writes(session)
                current = _occurrences(session, checked_ids)
                unchanged = {
                    entry.id
                    for entry in session.scalars(select(Entry).where(Entry.id.in_(checked_ids)))
                    if entry.path == before[entry.id].path
                    and entry.file_identity == before[entry.id].file_identity
                    and current.get(entry.id) == tokens.get(entry.id)
                }
                absent = [entry_id for entry_id in absent if entry_id in unchanged]
                recovered = [entry_id for entry_id in recovered if entry_id in unchanged]
                updated = _save_presence(
                    session,
                    absent,
                    recovered,
                    set(current),
                    notify=notify,
                )
                resource.check(verify_listing=False)
            changed |= updated
            missing.extend(absent)
            restored.extend(recovered)
    except OSError as error:
        return ScanResult(
            changed=changed,
            total=total,
            missing_ids=tuple(missing),
            restored_ids=tuple(restored),
            error=str(error),
        )
    return ScanResult(
        complete=complete,
        changed=changed,
        total=total,
        missing_ids=tuple(missing),
        restored_ids=tuple(restored),
    )


class _DirectorySnapshot:
    def __init__(self) -> None:
        self._directories: dict[Path, os.stat_result] = {}

    def record(self, folder: Path) -> None:
        info = folder.stat()
        if not stat.S_ISDIR(info.st_mode) or _unavailable(info):
            raise OSError(f"Library directory is unavailable: {folder}")
        self._directories[folder] = info

    def verify(self) -> None:
        for folder, previous in self._directories.items():
            info = folder.stat()
            if (
                not os.path.samestat(info, previous)
                or info.st_mtime_ns != previous.st_mtime_ns
                or _unavailable(info)
                or folder.resolve(strict=True) != folder
            ):
                raise OSError(f"Library directory changed during scan: {folder}")


def _scan_files(
    resource: _Resource,
    excluded: Callable[[Path], bool],
    directories: _DirectorySnapshot,
    progress: Callable[[int], None] | None = None,
) -> Iterable[tuple[Path, os.stat_result]]:
    def failed(path: Path, error: OSError) -> None:
        raise OSError(f"Could not finish scanning {path}") from error

    probe = _Probe(resource.root)
    for count, path in enumerate(
        walk_library_files(
            resource.root, excluded, on_incomplete=failed, on_directory=directories.record
        ),
        start=1,
    ):
        info = probe.observe(path)
        if info is None:
            raise OSError(f"Library changed during scan: {path}")
        if progress is not None and count % 256 == 0:
            progress(count)
        yield path, info
    resource.check()
    directories.verify()


def reconcile_import(
    library: Library,
    *,
    persist: Callable[[Session, ScanResult], None] | None = None,
    excluded_management_dir: Path | None = None,
    progress: Callable[[int], None] | None = None,
) -> ScanResult:
    """Apply a complete, read-only filesystem scan to the staged library in one transaction."""
    try:
        resource = _Resource.open(library)
        staged = internal_path_checker(resource.root, library.management_dir)
        published = internal_path_checker(resource.root, excluded_management_dir)

        def excluded(path: Path) -> bool:
            return staged(path) or published(path) or is_globally_ignored(path)

        ignored = build_ignore_matcher(
            resource.root, management_dir=library.management_dir, paths_checked=True
        )
        directories = _DirectorySnapshot()
        observed = dict(_scan_files(resource, excluded, directories, progress))
        if progress is not None:
            progress(len(observed))
        with Session(resource.engine) as session, session.begin():
            lock_writes(session)
            before = set(session.scalars(select(STATE.c.entry_id)))
            known = set(session.scalars(select(Entry.path)))
            added: list[int] = []
            changed = False
            total = 0
            probe = _Probe(resource.root)
            batches = chain(
                batched((path for path in observed if path not in known), 200, strict=False),
                batched((path for path in observed if path in known), 200, strict=False),
            )
            for paths in batches:
                files: dict[Path, tuple[datetime, bool]] = {}
                observations: dict[Path, os.stat_result] = {}
                for path in paths:
                    info = probe.observe(path)
                    previous = observed[path]
                    if info is None or not os.path.samestat(previous, info):
                        raise OSError(f"Library changed during import: {path}")
                    admit = not ignored(path)
                    total += admit
                    files[path] = (datetime.fromtimestamp(info.st_mtime), admit)
                    observations[path] = info
                updated, ids = library._apply_watched_files(
                    session, files, observations, importing=True
                )
                changed |= updated
                added.extend(ids)
            unresolved = set(session.scalars(select(STATE.c.entry_id)))
            entries = (
                entry
                for entry in _selected_entries(session, None)
                if entry.path not in observed or entry.id in unresolved
            )
            missing, recovered, _ = _observe_presence(
                resource, entries, excluded, unresolved, strict=True
            )
            changed |= _save_presence(session, missing, recovered, unresolved, notify=False)
            restored = before - set(session.scalars(select(STATE.c.entry_id)))
            result = ScanResult(
                complete=True,
                changed=changed,
                total=total,
                added_ids=tuple(added),
                missing_ids=tuple(missing),
                restored_ids=tuple(sorted(restored)),
            )
            if persist is not None:
                persist(session, result)
            resource.check()
            directories.verify()
    except OSError as error:
        return ScanResult(error=str(error))
    return result


def clear(library: Library, displayed: Iterable[MissingRecord]) -> ClearResult:
    return _resolve_records(library, displayed, remove=True)


def repair(library: Library, displayed: Iterable[MissingRecord]) -> ClearResult:
    return _resolve_records(library, displayed, remove=False)


def _resolve_records(
    library: Library, displayed: Iterable[MissingRecord], *, remove: bool
) -> ClearResult:
    """Revalidate the displayed occurrences against current paths and file identities."""
    snapshot = {record.entry_id: record for record in displayed}
    if not snapshot:
        return ClearResult(complete=True)
    try:
        resource = _Resource.open(library)
        internal = internal_path_checker(resource.root, library.management_dir)

        def excluded(path: Path) -> bool:
            return internal(path) or is_globally_ignored(path)

        def candidates(session: Session) -> list[Entry]:
            entries = session.execute(
                select(Entry, STATE.c.token)
                .join(STATE, STATE.c.entry_id == Entry.id)
                .where(Entry.id.in_(scope_ids(snapshot)))
            )
            return [
                entry
                for entry, token in entries
                if snapshot[entry.id].token == token
                and snapshot[entry.id].path == entry.path
                and snapshot[entry.id].custom_cover == entry.custom_cover
                and not excluded(entry.path)
            ]

        with Session(resource.engine) as session:
            entries = candidates(session)
        probe = _Probe(resource.root)
        absent = {}
        for entry in entries:
            info = probe.observe(entry.path)
            if info is None or _is_different_file(library, entry, info):
                absent[entry.id] = entry.file_identity
        wanted = {identity for identity in absent.values() if identity}
        destinations: dict[str, list[Path]] = {}
        directories = _DirectorySnapshot()
        if wanted:
            for path, info in _scan_files(resource, excluded, directories):
                identity = library._file_identity(info, require_single_link=False)
                if identity and identity in wanted:
                    destinations.setdefault(identity, []).append(path)

        with Session(resource.engine) as session, session.begin():
            lock_writes(session)
            resource.check()
            probe = _Probe(resource.root)
            removable: list[int] = []
            restored: list[int] = []
            needs_reindex = False
            for entry in candidates(session):
                info = probe.observe(entry.path)
                if info is not None and not _is_different_file(library, entry, info):
                    if matches_recorded_file(library, entry, info):
                        restored.append(entry.id)
                    continue
                if entry.id not in absent or entry.file_identity != absent[entry.id]:
                    continue
                identity = entry.file_identity
                replacement = info is not None
                target = destinations.get(identity or "", [])
                if not target:
                    if remove:
                        removable.append(entry.id)
                        needs_reindex |= replacement
                    continue
                # A recovered identity, including an ambiguous hard link, is
                # enough to protect the record even when it cannot be moved.
                if len(target) != 1 or session.scalar(
                    select(Entry.id).where(Entry.path == target[0])
                ):
                    continue
                info = probe.observe(target[0])
                if (
                    identity
                    and library._file_identity(info) == identity
                    and library._recover_file_identity(session, identity, target[0])
                ):
                    restored.append(entry.id)
                    needs_reindex |= replacement
            if restored:
                session.execute(delete(STATE).where(STATE.c.entry_id.in_(scope_ids(restored))))
            library._remove_entries(session, removable)
            resource.check()
            directories.verify()
    except OSError as error:
        return ClearResult(error=str(error))
    return ClearResult(
        tuple(removable), tuple(restored), complete=True, needs_reindex=needs_reindex
    )
