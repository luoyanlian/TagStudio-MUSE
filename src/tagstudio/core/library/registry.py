# SPDX-FileCopyrightText: (c) TagStudio Contributors
# SPDX-License-Identifier: GPL-3.0-only

"""Registry for separately stored MUSE library metadata and original resources."""

import json
import os
import re
import shutil
import sqlite3
import stat
from collections.abc import Callable, Iterator
from contextlib import closing, contextmanager
from dataclasses import dataclass, replace
from datetime import datetime
from pathlib import Path
from tempfile import NamedTemporaryFile, TemporaryDirectory
from threading import RLock
from uuid import UUID, uuid4

import structlog

from tagstudio.core.constants import BACKUP_FOLDER_NAME, IGNORE_NAME, THUMB_CACHE_NAME
from tagstudio.core.library.alchemy.constants import (
    DB_VERSION,
    DB_VERSION_CURRENT_KEY,
    SQL_FILENAME,
)
from tagstudio.core.library.alchemy.library import Library
from tagstudio.core.library.alchemy.utils import sqlite_file_uri
from tagstudio.core.library.management import MANAGEMENT_FILENAME
from tagstudio.core.library.paths import directory_identity, internal_path_checker
from tagstudio.core.library.storage import generated_thumbnail_name
from tagstudio.core.utils.local_files import local_stat

_INDEX = "index.json"
_DESCRIPTOR = "library.json"
_JOURNAL = ".registry-transaction.json"
_LOCK_FILE = ".registry.lock"
_LOCK = RLock()
_STAGING_PREFIXES = (".muse-stage-", ".muse-import-", ".muse-transfer-", ".muse-restore-")
_WINDOWS_DEVICE = re.compile(r"(?:CON|PRN|AUX|NUL|CONIN\$|CONOUT\$|(?:COM|LPT)[1-9¹²³])", re.I)
_DELETE_PREFIX = ".muse-delete-"
_DELETE_JOURNAL_NAME = re.compile(r"\.muse-delete-[a-f0-9]{32}\.json")
_ACTIVE_METADATA_FILES = {
    _DESCRIPTOR,
    IGNORE_NAME,
    MANAGEMENT_FILENAME,
    SQL_FILENAME,
    *(f"{SQL_FILENAME}{ending}" for ending in ("-wal", "-shm", "-journal")),
}
_COVER = re.compile(r"[a-f0-9]{32}\.webp")
_IMAGE_TEMP = re.compile(r"tmp[a-z0-9_]{8}\.tmp")
logger = structlog.get_logger(__name__)


class LibraryRegistryError(ValueError):
    def __init__(self, key: str, message: str, **details: object) -> None:
        super().__init__(message)
        self.key = key
        self.details = details


class ResourceOverlapError(LibraryRegistryError):
    def __init__(self, names: list[str]) -> None:
        super().__init__(
            "overlap_detail",
            f"The resource directory overlaps libraries: {', '.join(names)}.",
            libraries="\n".join(names),
        )


class LibraryRecoveryError(LibraryRegistryError):
    def __init__(self) -> None:
        super().__init__("error_recovery", "The library transaction still requires recovery.")


class LibraryCleanupPendingError(LibraryRegistryError):
    def __init__(self, names: tuple[str, ...]) -> None:
        super().__init__(
            "delete_cleanup_pending",
            "The library was removed from the index and cleanup is pending.",
            libraries="\n".join(names),
        )


def validate_library_name(name: str) -> None:
    if not name.strip():
        raise LibraryRegistryError("name_empty", "The library name is empty.")
    if name.endswith((" ", ".")) or any(char in '<>:"/\\|?*' or ord(char) < 32 for char in name):
        raise LibraryRegistryError(
            "name_invalid", "The library name contains characters Windows does not allow."
        )
    if _WINDOWS_DEVICE.fullmatch(name.split(".", 1)[0].rstrip()):
        raise LibraryRegistryError("name_reserved", "The library name is reserved by Windows.")
    if len(name.encode("utf-16-le")) > 510:
        raise LibraryRegistryError(
            "name_too_long", "The library name exceeds the Windows folder name limit."
        )
    if name.casefold() in {_INDEX, _JOURNAL, _LOCK_FILE, _DESCRIPTOR} or name.casefold().startswith(
        (".muse-", ".tagstudio")
    ):
        raise LibraryRegistryError(
            "name_internal", "The library name is reserved for internal management data."
        )


def _direct(path: Path) -> bool:
    return path.resolve() == path and not path.is_symlink() and not path.is_junction()


def _root_identity(path: Path) -> tuple[int, int] | None:
    identity = directory_identity(path)
    with os.scandir(path) as files:
        next(files, None)
    return identity if all(identity) else None


def _safe_resource_path(
    root: Path, stored_path: object, is_internal: Callable[[Path | str], bool]
) -> Path | None:
    if not isinstance(stored_path, str) or is_internal(stored_path):
        return None
    resolved = (root / Path(stored_path)).resolve()
    if not resolved.is_relative_to(root) or is_internal(resolved.relative_to(root)):
        return None
    return resolved


def _atomic_json(path: Path, data: object) -> None:
    temporary = None
    try:
        with NamedTemporaryFile(dir=path.parent, mode="w", encoding="utf-8", delete=False) as out:
            temporary = Path(out.name)
            json.dump(data, out, ensure_ascii=False, indent=2)
            out.write("\n")
            out.flush()
            os.fsync(out.fileno())
        temporary.replace(path)
    finally:
        if temporary is not None:
            temporary.unlink(missing_ok=True)


@dataclass(frozen=True)
class LibraryRecord:
    id: str
    name: str
    resource_root: Path
    connected: bool = True
    root_identity: tuple[int, int] | None = None

    def as_json(self) -> dict[str, object]:
        return {
            "id": self.id,
            "name": self.name,
            "resource_root": str(self.resource_root),
            "connected": self.connected,
            "root_identity": self.root_identity,
        }

    @classmethod
    def from_json(cls, data: dict) -> LibraryRecord:
        library_id = str(UUID(data["id"]))
        name = data["name"]
        validate_library_name(name)
        root = Path(data["resource_root"])
        connected = data["connected"]
        identity = data.get("root_identity")
        if not root.is_absolute() or not isinstance(connected, bool):
            raise ValueError("Invalid registry record.")
        if identity is not None and (
            not isinstance(identity, list)
            or len(identity) != 2
            or not all(isinstance(n, int) for n in identity)
        ):
            raise ValueError("Invalid resource directory identity.")
        return cls(
            library_id,
            name,
            root,
            connected,
            None if identity is None else (identity[0], identity[1]),
        )


@dataclass(frozen=True)
class RelocationCheck:
    total: int
    matched: int
    missing: int
    unsafe: int
    attribute_matches: int = 0


@dataclass(frozen=True)
class _Deletion:
    journal: Path
    record: LibraryRecord
    identity: tuple[int, int]
    kept: tuple[Path, ...]
    committed: bool = False

    @property
    def staging(self) -> Path:
        return self.journal.with_suffix("")

    def save(self) -> None:
        _check_delete_path(self.journal)
        _atomic_json(
            self.journal,
            {
                "version": 1,
                "before": self.record.as_json(),
                "identity": self.identity,
                "kept": [path.as_posix() for path in self.kept],
                "committed": self.committed,
            },
        )

    @classmethod
    def load(cls, journal: Path) -> _Deletion:
        _check_delete_path(journal)
        data = json.loads(journal.read_text(encoding="utf-8"))
        identity = data["identity"]
        kept = data["kept"]
        if (
            data["version"] != 1
            or not isinstance(data["committed"], bool)
            or not isinstance(identity, list)
            or len(identity) != 2
            or not all(type(value) is int and value > 0 for value in identity)
            or not isinstance(kept, list)
        ):
            raise ValueError("Invalid library deletion transaction.")
        paths = tuple(Path(value) for value in kept)
        if any(
            path.anchor
            or not path.parts
            or ".." in path.parts
            or (os.name == "nt" and ":" in str(path))
            for path in paths
        ) or len(set(paths)) != len(paths):
            raise ValueError("Invalid preserved paths in the library deletion transaction.")
        return cls(
            journal,
            LibraryRecord.from_json(data["before"]),
            (identity[0], identity[1]),
            paths,
            data["committed"],
        )


class LibraryRegistry:
    def __init__(self, user_data: Path) -> None:
        base = user_data.expanduser().absolute()
        # Normalize the trusted application directory (including Windows 8.3 aliases),
        # while preserving the UserData component so its own links are still rejected.
        self.user_data = base.parent.resolve() / base.name
        self.directory = self.user_data / "Libraries"

    def management_dir(self, record: LibraryRecord) -> Path:
        validate_library_name(record.name)
        directory = self.directory / record.name
        if not _direct(directory):
            raise ValueError("The management directory is linked outside its expected location.")
        return directory

    def records(self, *, include_disconnected: bool = True) -> list[LibraryRecord]:
        with self._session() as index:
            return sorted(
                (record for record in index.values() if include_disconnected or record.connected),
                key=lambda record: record.name.casefold(),
            )

    @contextmanager
    def locked_storage(self, record: LibraryRecord) -> Iterator[Path]:
        """Keep a confirmed management directory bound to its registered library."""
        with self._session() as index:
            if index.get(record.id) != record:
                raise LibraryRegistryError("storage_changed", "The library association changed.")
            directory = self.management_dir(record)
            if local_stat(self.directory, directory, directory=True) is None:
                raise FileNotFoundError(directory)
            yield directory

    def get(self, library_id: str) -> LibraryRecord | None:
        with self._session() as index:
            return index.get(library_id)

    def find_by_root(
        self, root: Path, *, include_disconnected: bool = False
    ) -> LibraryRecord | None:
        canonical = root.expanduser().resolve()
        try:
            identity = directory_identity(canonical)
        except OSError:
            identity = None
        for record in self.records(include_disconnected=include_disconnected):
            if record.resource_root == canonical or (
                identity is not None and all(identity) and identity == record.root_identity
            ):
                return record
        return None

    @staticmethod
    def is_accessible(record: LibraryRecord) -> bool:
        try:
            if record.resource_root.resolve(strict=True) != record.resource_root:
                return False
            identity = _root_identity(record.resource_root)
        except OSError, RuntimeError:
            return False
        return record.root_identity is None or record.root_identity == identity

    def create(self, name: str, root: Path, *, allow_overlap: bool = False) -> LibraryRecord:
        with self._session() as index:
            record = self._new_record(name, root, index, allow_overlap=allow_overlap)
            with TemporaryDirectory(dir=self.user_data, prefix=".muse-stage-") as temporary:
                stage = Path(temporary) / "library"
                library = Library()
                try:
                    status = library.open_library(record.resource_root, management_dir=stage)
                    if not status.success:
                        raise ValueError(
                            status.error_description or "Could not create the database."
                        )
                finally:
                    library.close()
                self._apply(index, None, record, stage, self.management_dir(record))
            return record

    def register(
        self,
        name: str,
        root: Path,
        staged_management_dir: Path,
        *,
        library_id: str | None = None,
        allow_overlap: bool = False,
        expected_root: tuple[Path, tuple[int, int]] | None = None,
    ) -> LibraryRecord:
        with self._session() as index:
            record = self._new_record(name, root, index, library_id, allow_overlap=allow_overlap)
            stage = staged_management_dir.absolute()
            if not self._owned_stage(stage):
                raise ValueError("Expected an owned staging directory under UserData.")
            for parent, directories, files in stage.walk(on_error=_raise_read_error):
                if any(not _direct(parent / item) for item in (*directories, *files)):
                    raise ValueError("Staged library contains a linked file or directory.")
            self._validate_database(stage, record)
            if expected_root is not None and (
                record.resource_root != expected_root[0]
                or directory_identity(record.resource_root) != expected_root[1]
                or not self.is_accessible(record)
            ):
                raise LibraryRegistryError(
                    "import_scan_incomplete", "The resource directory changed during import.",
                    folder=record.resource_root,
                )
            self._apply(index, None, record, stage, self.management_dir(record))
            return record

    def validate_registration(self, name: str, root: Path, *, allow_overlap: bool = False) -> None:
        with self._session() as index:
            self._check_name(name, index)
            self._check_root(root, index, allow_overlap=allow_overlap)

    def rename(self, library_id: str, name: str) -> LibraryRecord:
        with self._session() as index:
            record = index[library_id]
            if record.name == name:
                return record
            self._check_name(name, index, current=record.name)
            renamed = replace(record, name=name)
            self._apply(
                index, record, renamed, self.management_dir(record), self.management_dir(renamed)
            )
            return renamed

    def disconnect(self, library_id: str) -> LibraryRecord:
        return self._set_connected(library_id, connected=False)

    def relink(self, library_id: str) -> LibraryRecord:
        return self._set_connected(library_id, connected=True)

    def _set_connected(self, library_id: str, *, connected: bool) -> LibraryRecord:
        with self._session() as index:
            record = index[library_id]
            if connected and not self.is_accessible(record):
                raise ValueError(
                    "The resource directory is unavailable. Verify it or select a new location."
                )
            changed = replace(record, connected=connected)
            if changed != record:
                self._apply(index, record, changed)
            return changed

    def validate_relocation(self, library_id: str, root: Path) -> RelocationCheck:
        with self._session() as index:
            record = index[library_id]
            destination, _ = self._check_root(root, index, editing=library_id, allow_overlap=True)
            return self._match_relocation(record, destination)

    def relocate(self, library_id: str, root: Path, *, confirmed: bool) -> LibraryRecord:
        if not confirmed:
            raise ValueError("Relocation must be confirmed.")
        with self._session() as index:
            record = index[library_id]
            destination, root_identity = self._check_root(
                root, index, editing=library_id, allow_overlap=True
            )
            check = self._match_relocation(record, destination)
            if check.unsafe or (check.total and not check.matched):
                raise ValueError("The selected directory does not safely match this library.")
            if root_identity != _root_identity(destination):
                raise OSError("The selected resource directory changed during verification.")
            changed = replace(record, resource_root=destination, root_identity=root_identity)
            if changed != record:
                self._apply(index, record, changed)
            return changed

    def preserved_files_dir(self, record: LibraryRecord) -> Path:
        validate_library_name(record.name)
        return self.user_data / BACKUP_FOLDER_NAME / "preserved-library-files" / record.name

    def has_pending_deletions(self) -> bool:
        return _direct(self.user_data) and any(self._deletion_journals())

    def retry_pending_deletions(self) -> tuple[str, ...]:
        with self._session() as index:
            return self._recover_deletions(index, cleanup=True)

    def remove(
        self, library_id: str, *, confirmed: bool, expected: LibraryRecord | None = None
    ) -> None:
        if not confirmed:
            raise ValueError("Removal must be confirmed.")
        with self._session() as index:
            if expected is not None and index.get(library_id) != expected:
                raise LibraryRegistryError(
                    "delete_changed", "The selected library changed after confirmation."
                )
            record = index[library_id]
            source = self.management_dir(record)
            identity = directory_identity(source)
            if not all(identity):
                raise LibraryRegistryError("delete_unsafe", "Could not identify the directory.")
            kept = tuple(_preserved_metadata(source))
            transaction = _Deletion(
                self.user_data / f"{_DELETE_PREFIX}{uuid4().hex}.json", record, identity, kept
            )
            staging = transaction.staging
            data = staging / "data"
            if kept:
                retained = self._retained_files(transaction)
                try:
                    local_stat(self.user_data, retained.parent, directory=True)
                except OSError as error:
                    raise LibraryRegistryError(
                        "delete_unsafe", "The existing backup files need a safe destination."
                    ) from error
                if _check_delete_path(retained) is not None:
                    raise FileExistsError(retained)
            transaction.save()
            try:
                staging.mkdir()
                _check_deletion_identity(source, identity)
                _move(source, data)
                _check_deletion_identity(data, identity)
                for relative in kept:
                    _move_preserved(data / relative, staging / "existing" / relative)
                self._write_index({key: row for key, row in index.items() if key != library_id})
            except Exception as error:
                try:
                    current = self._read_index()
                    if library_id in current:
                        if current[library_id] != record:
                            raise ValueError("The deletion record changed during rollback.")
                        self._rollback_deletion(transaction)
                except (OSError, ValueError, RuntimeError, KeyError, TypeError) as recovery_error:
                    logger.exception("Library deletion rollback is pending", operation_error=error)
                    raise LibraryRecoveryError() from recovery_error
                if library_id in current:
                    raise
                logger.warning(
                    "Library deletion committed before an error was returned", error=error
                )
            try:
                self._finish_deletion(self._mark_deletion_committed(transaction))
            except (OSError, ValueError, RuntimeError) as error:
                raise LibraryCleanupPendingError((record.name,)) from error

    def _deletion_journals(self) -> Iterator[Path]:
        for journal in self.user_data.glob(f"{_DELETE_PREFIX}*.json"):
            if _DELETE_JOURNAL_NAME.fullmatch(journal.name):
                yield journal

    def _retained_files(self, transaction: _Deletion) -> Path:
        return self.preserved_files_dir(transaction.record) / transaction.staging.name.removeprefix(
            _DELETE_PREFIX
        )

    @staticmethod
    def _mark_deletion_committed(transaction: _Deletion) -> _Deletion:
        if not transaction.committed:
            transaction = replace(transaction, committed=True)
            transaction.save()
        return transaction

    def _recover_deletions(
        self, index: dict[str, LibraryRecord], *, cleanup: bool
    ) -> tuple[str, ...]:
        pending: list[str] = []
        for journal in self._deletion_journals():
            transaction = _Deletion.load(journal)
            current = index.get(transaction.record.id)
            if not transaction.committed and current is not None:
                if current != transaction.record:
                    raise ValueError("The deletion record changed during recovery.")
                self._rollback_deletion(transaction)
                continue
            # Persist this before any later import can reuse the permanent library ID.
            transaction = self._mark_deletion_committed(transaction)
            if cleanup:
                try:
                    self._finish_deletion(transaction)
                except (OSError, ValueError, RuntimeError) as error:
                    logger.warning(
                        "Library deletion cleanup is pending", journal=journal, exc_info=error
                    )
                else:
                    continue
            pending.append(transaction.record.name)
        return tuple(pending)

    def _rollback_deletion(self, transaction: _Deletion) -> None:
        source = self.management_dir(transaction.record)
        staging = transaction.staging
        data, existing = staging / "data", staging / "existing"
        if _check_delete_path(data) is not None:
            _check_deletion_identity(data, transaction.identity)
            if _check_delete_path(source) is not None:
                raise FileExistsError(source)
            for relative in transaction.kept:
                held = existing / relative
                original = data / relative
                if _check_delete_path(held) is not None:
                    _move_preserved(held, original)
                elif _check_delete_path(original) is None:
                    raise FileNotFoundError(original)
            _move(data, source)
        else:
            _check_deletion_identity(source, transaction.identity)
        # Remove only empty scaffolding after returning every existing item.
        parents = {
            existing / parent for relative in transaction.kept for parent in relative.parents
        }
        for directory in (*sorted(parents, key=lambda path: -len(path.parts)), staging):
            if _check_delete_path(directory) is not None:
                directory.rmdir()
        transaction.journal.unlink(missing_ok=True)

    def _finish_deletion(self, transaction: _Deletion) -> None:
        staging = transaction.staging
        data, existing = staging / "data", staging / "existing"
        if _check_delete_path(data) is not None:
            _check_deletion_identity(data, transaction.identity)
        if transaction.kept:
            retained = self._retained_files(transaction)
            if _check_delete_path(existing) is not None:
                _move_preserved(existing, retained)
            for relative in transaction.kept:
                if _check_delete_path(retained / relative) is None:
                    raise FileNotFoundError(retained / relative)
        if _check_delete_path(data) is not None:
            if next(_preserved_metadata(data), None) is not None:
                raise ValueError("Unexpected independent data remains in the deletion directory.")
            _check_deletion_identity(data, transaction.identity)
            shutil.rmtree(data)
        if _check_delete_path(staging) is not None:
            staging.rmdir()
        transaction.journal.unlink(missing_ok=True)

    def _check_name(
        self, name: str, index: dict[str, LibraryRecord], *, current: str | None = None
    ) -> None:
        validate_library_name(name)
        names = {item.name for item in self.directory.iterdir()}
        names.update(record.name for record in index.values())
        if any(
            existing != current and existing.casefold() == name.casefold() for existing in names
        ):
            raise LibraryRegistryError("name_duplicate", "This library name is already in use.")

    def _owned_stage(self, stage: Path) -> bool:
        if not stage.is_relative_to(self.user_data) or not _direct(stage):
            return False
        parts = stage.relative_to(self.user_data).parts
        return bool(parts and parts[0].startswith(_STAGING_PREFIXES))

    def _check_root(
        self,
        root: Path,
        index: dict[str, LibraryRecord],
        *,
        editing: str | None = None,
        allow_overlap: bool = False,
    ) -> tuple[Path, tuple[int, int] | None]:
        root = root.expanduser().resolve(strict=True)
        identity = _root_identity(root)
        if root.is_relative_to(self.user_data) or root.is_relative_to(
            self.user_data.parent / "_internal"
        ):
            raise LibraryRegistryError(
                "root_internal", "A resource directory cannot be inside UserData or program files."
            )
        overlaps: list[str] = []
        for other in index.values():
            if other.id == editing:
                continue
            existing = other.resource_root
            if root == existing or (identity is not None and identity == other.root_identity):
                raise LibraryRegistryError(
                    "root_duplicate",
                    f"The resource directory is already registered as '{other.name}'.",
                    name=other.name,
                )
            if not allow_overlap and (
                root.is_relative_to(existing) or existing.is_relative_to(root)
            ):
                overlaps.append(other.name)
        if overlaps:
            raise ResourceOverlapError(overlaps)
        return root, identity

    def _new_record(
        self,
        name: str,
        root: Path,
        index: dict[str, LibraryRecord],
        library_id: str | None = None,
        *,
        allow_overlap: bool,
    ) -> LibraryRecord:
        self._check_name(name, index)
        resolved, root_identity = self._check_root(root, index, allow_overlap=allow_overlap)
        identifier = str(UUID(library_id)) if library_id else str(uuid4())
        if identifier in index:
            raise ValueError("This library ID is already registered.")
        return LibraryRecord(identifier, name, resolved, root_identity=root_identity)

    def _validate_database(self, directory: Path, record: LibraryRecord) -> None:
        database = directory / SQL_FILENAME
        if not _direct(database) or not database.is_file():
            raise ValueError("The staged library database is missing or linked.")
        root = record.resource_root
        internal = internal_path_checker(root, self.management_dir(record))
        with closing(
            sqlite3.connect(f"{sqlite_file_uri(database)}?mode=ro", uri=True)
        ) as connection:
            connection.execute("PRAGMA trusted_schema=OFF")
            if connection.execute("PRAGMA quick_check").fetchone() != ("ok",):
                raise ValueError("The staged library database failed its integrity check.")
            tables = {
                name
                for (name,) in connection.execute(
                    "SELECT name FROM sqlite_schema WHERE type = 'table'"
                )
            }
            if not {"entries", "versions", "tags", "tag_entries"}.issubset(tables):
                raise ValueError("The staged database is missing required TagStudio tables.")
            version = connection.execute(
                "SELECT value FROM versions WHERE key = ?", (DB_VERSION_CURRENT_KEY,)
            ).fetchone()
            if (
                version is None
                or not isinstance(version[0], int)
                or not 6 <= version[0] < (DB_VERSION // 100 + 1) * 100
            ):
                raise ValueError("The staged database has an unsupported TagStudio version.")
            for (path,) in connection.execute("SELECT path FROM entries"):
                if _safe_resource_path(root, path, internal) is None:
                    raise ValueError(f"Unsafe resource path in the staged library: {path!r}")

    def _match_relocation(self, record: LibraryRecord, root: Path) -> RelocationCheck:
        directory = self.management_dir(record)
        database = directory / SQL_FILENAME
        if not _direct(database):
            raise ValueError("Unexpected library database location.")
        internal = internal_path_checker(root, directory)
        total = matched = unsafe = attribute_matches = 0
        with closing(
            sqlite3.connect(f"{sqlite_file_uri(database)}?mode=ro", uri=True)
        ) as connection:
            for name, modified in connection.execute("SELECT path, date_modified FROM entries"):
                total += 1
                try:
                    candidate = _safe_resource_path(root, name, internal)
                    if candidate is None:
                        unsafe += 1
                    elif candidate.is_file():
                        matched += 1
                        if modified and datetime.fromtimestamp(
                            candidate.stat().st_mtime
                        ) == datetime.fromisoformat(modified):
                            attribute_matches += 1
                except FileNotFoundError, PermissionError:
                    continue
        return RelocationCheck(total, matched, total - matched - unsafe, unsafe, attribute_matches)

    @contextmanager
    def _session(self) -> Iterator[dict[str, LibraryRecord]]:
        with _LOCK:
            if not _direct(self.directory):
                raise ValueError("The library index is linked outside UserData.")
            self.directory.mkdir(parents=True, exist_ok=True)
            with _filesystem_lock(self.directory / _LOCK_FILE):
                try:
                    self._recover()
                except (OSError, ValueError, RuntimeError, KeyError, TypeError) as error:
                    raise LibraryRecoveryError() from error
                index = self._read_index()
                try:
                    self._recover_deletions(index, cleanup=False)
                except (OSError, ValueError, RuntimeError, KeyError, TypeError) as error:
                    raise LibraryRecoveryError() from error
                yield index

    def _read_index(self) -> dict[str, LibraryRecord]:
        path = self.directory / _INDEX
        if not _direct(path):
            raise ValueError("Unexpected library index location.")
        if not path.exists():
            return {}
        data = json.loads(path.read_text(encoding="utf-8"))
        if data["version"] != 1:
            raise ValueError("Unsupported library index version.")
        values = [LibraryRecord.from_json(item) for item in data["libraries"]]
        if len({item.id for item in values}) != len(values) or len(
            {item.name.casefold() for item in values}
        ) != len(values):
            raise ValueError("The library index contains duplicate records.")
        return {record.id: record for record in values}

    def _write_index(self, index: dict[str, LibraryRecord]) -> None:
        _atomic_json(
            self.directory / _INDEX,
            {"version": 1, "libraries": [row.as_json() for row in index.values()]},
        )

    def _apply(
        self,
        index: dict[str, LibraryRecord],
        before: LibraryRecord | None,
        after: LibraryRecord | None,
        source: Path | None = None,
        target: Path | None = None,
    ) -> None:
        journal = self.directory / _JOURNAL
        identity = after or before
        assert identity is not None
        if source is not None and (not _direct(source) or not source.is_dir()):
            raise ValueError("The existing management directory is missing or linked.")
        intermediate = (
            self.directory / f".muse-rename-{uuid4().hex}" if before and after and source else None
        )
        _atomic_json(
            journal,
            {
                "before": before.as_json() if before else None,
                "after": after.as_json() if after else None,
                "source": source.relative_to(self.user_data).as_posix() if source else None,
                "target": target.relative_to(self.user_data).as_posix() if target else None,
                "intermediate": intermediate.relative_to(self.user_data).as_posix()
                if intermediate
                else None,
            },
        )
        try:
            if source is not None and target is not None:
                if intermediate is not None:
                    _move(source, intermediate)
                    source = intermediate
                _move(source, target)
            if after is not None:
                _atomic_json(self.management_dir(after) / _DESCRIPTOR, after.as_json())
                index[identity.id] = after
            else:
                index.pop(identity.id)
            self._write_index(index)
        except Exception as error:
            try:
                committed = self._recover()
            except (OSError, ValueError, KeyError, TypeError) as recovery_error:
                logger.exception("Library transaction recovery is pending", operation_error=error)
                raise LibraryRecoveryError() from recovery_error
            if not committed:
                raise
            logger.warning(
                "Library transaction committed before an error was returned", error=error
            )
            return
        self._clear_journal(journal)

    def _recover(self) -> bool:
        journal = self.directory / _JOURNAL
        if not _direct(journal):
            raise ValueError("Unexpected library transaction log location.")
        if not journal.exists():
            return False
        data = json.loads(journal.read_text(encoding="utf-8"))
        before = LibraryRecord.from_json(data["before"]) if data["before"] else None
        after = LibraryRecord.from_json(data["after"]) if data["after"] else None
        record = after or before
        assert record is not None
        committed = self._read_index().get(record.id) == after
        if not committed:
            source, target, intermediate = (
                self._journal_path(data[key]) for key in ("source", "target", "intermediate")
            )
            if source is not None:
                if before is None:
                    if not self._owned_stage(source):
                        raise ValueError("Invalid staging directory in the library transaction.")
                elif source != self.management_dir(before):
                    raise ValueError("Invalid original directory in the library transaction.")
            if target is not None:
                if after is None:
                    if (
                        target.parent != self.user_data / "backups" / "removed-libraries"
                        or not target.name.startswith(f"{record.id}-")
                    ):
                        raise ValueError("Invalid backup directory in the library transaction.")
                elif target != self.management_dir(after):
                    raise ValueError("Invalid destination directory in the library transaction.")
            if intermediate is not None and (
                intermediate.parent != self.directory
                or not intermediate.name.startswith(".muse-rename-")
            ):
                raise ValueError("Invalid intermediate directory in the library transaction.")
            if source is not None and not _exists_with_spelling(source):
                for candidate in (intermediate, target):
                    if candidate is not None and _exists_with_spelling(candidate):
                        _move(candidate, source)
                        break
                else:
                    if before is not None:
                        raise ValueError(
                            "Could not find the management directory for transaction recovery."
                        )
            if before is not None:
                _atomic_json(self.management_dir(before) / _DESCRIPTOR, before.as_json())
        self._clear_journal(journal)
        return committed

    @staticmethod
    def _clear_journal(journal: Path) -> None:
        try:
            journal.unlink(missing_ok=True)
        except OSError as error:
            logger.warning("Could not remove a completed library transaction log", error=error)

    def _journal_path(self, value: str | None) -> Path | None:
        if value is None:
            return None
        relative = Path(value)
        path = self.user_data / relative
        if relative.anchor or ".." in relative.parts or not relative.parts or not _direct(path):
            raise ValueError("Unsafe path in the library transaction log.")
        return path


def _exists_with_spelling(path: Path) -> bool:
    return path.parent.is_dir() and any(item.name == path.name for item in path.parent.iterdir())


def _check_delete_path(path: Path) -> os.stat_result | None:
    if not _direct(path):
        raise LibraryRegistryError("delete_unsafe", "A deletion path is redirected.")
    try:
        info = path.lstat()
    except FileNotFoundError:
        return None
    if not _is_local_metadata(info):
        raise LibraryRegistryError("delete_unsafe", "A deletion path is redirected.")
    return info


def _is_local_metadata(info: os.stat_result) -> bool:
    return (stat.S_ISDIR(info.st_mode) or stat.S_ISREG(info.st_mode)) and not (
        getattr(info, "st_file_attributes", 0) & stat.FILE_ATTRIBUTE_REPARSE_POINT
    )


def _check_deletion_identity(path: Path, expected: tuple[int, int]) -> None:
    info = _check_delete_path(path)
    if info is None or not stat.S_ISDIR(info.st_mode) or (info.st_dev, info.st_ino) != expected:
        raise ValueError("The directory for the deletion transaction changed.")


def _move_preserved(source: Path, target: Path) -> None:
    if _check_delete_path(source) is None:
        raise FileNotFoundError(source)
    if _check_delete_path(target) is not None:
        raise FileExistsError(target)
    target.parent.mkdir(parents=True, exist_ok=True)
    source.rename(target)


def _preserved_metadata(root: Path, relative: Path = Path()) -> Iterator[Path]:
    """Keep independent files, including backups placed inside generated-image folders."""
    parts = tuple(part.casefold() for part in relative.parts)
    with os.scandir(root / relative) as entries:
        for entry in entries:
            info = entry.stat(follow_symlinks=False)
            if not _is_local_metadata(info):
                raise LibraryRegistryError(
                    "delete_unsafe", "The management directory contains a link."
                )
            directory = stat.S_ISDIR(info.st_mode)
            name = entry.name.casefold()
            child = relative / entry.name
            if not parts:
                if directory and name in {THUMB_CACHE_NAME, "custom_covers"}:
                    yield from _preserved_metadata(root, child)
                    continue
                if not directory and name in _ACTIVE_METADATA_FILES:
                    continue
            elif parts == (THUMB_CACHE_NAME,) and directory and name.isdecimal():
                yield from _preserved_metadata(root, child)
                continue
            elif not directory:
                if parts == ("custom_covers",) and (
                    _COVER.fullmatch(name) or _IMAGE_TEMP.fullmatch(name)
                ):
                    continue
                if (
                    len(parts) == 2
                    and parts[0] == THUMB_CACHE_NAME
                    and (generated_thumbnail_name(name) or _IMAGE_TEMP.fullmatch(name))
                ):
                    continue
            yield child


def _move(source: Path, target: Path) -> None:
    if not _direct(source) or not source.is_dir() or target.exists() or not _direct(target):
        raise ValueError("Could not move the library safely to the requested management directory.")
    source.rename(target)


def _raise_read_error(error: OSError) -> None:
    raise error


@contextmanager
def _filesystem_lock(path: Path) -> Iterator[None]:
    """Serialize changes from multiple instances and release on process exit."""
    if not _direct(path):
        raise ValueError("Unexpected library lock file location.")
    with path.open("a+b") as stream:
        stream.seek(0)
        if os.name == "nt":
            import msvcrt

            msvcrt.locking(stream.fileno(), msvcrt.LK_LOCK, 1)
        else:
            import fcntl

            fcntl.flock(stream.fileno(), fcntl.LOCK_EX)
        yield
