# SPDX-FileCopyrightText: (c) TagStudio Contributors
# SPDX-License-Identifier: GPL-3.0-only

"""Copy and validate library data before making it available to the application."""

import json
import ntpath
import os
import shutil
import sqlite3
import stat
from collections.abc import Callable, Iterator
from contextlib import closing
from dataclasses import dataclass
from enum import StrEnum
from hashlib import file_digest, sha256
from pathlib import Path, PureWindowsPath
from tempfile import TemporaryDirectory
from time import monotonic
from typing import TYPE_CHECKING
from uuid import UUID, uuid4
from zipfile import ZIP_DEFLATED, BadZipFile, ZipFile, ZipInfo

from sqlalchemy.exc import SQLAlchemyError

from tagstudio.core.constants import IGNORE_NAME, TS_FOLDER_NAME
from tagstudio.core.enums import OpenStatus
from tagstudio.core.library.alchemy import disconnected
from tagstudio.core.library.alchemy.constants import DB_VERSION, JSON_FILENAME, SQL_FILENAME
from tagstudio.core.library.alchemy.import_delta import persist_import_delta
from tagstudio.core.library.alchemy.library import Library
from tagstudio.core.library.json.library import Library as JsonLibrary
from tagstudio.core.library.paths import directory_identity
from tagstudio.core.utils.local_files import local_stat

if TYPE_CHECKING:
    from tagstudio.core.library.registry import LibraryRecord, LibraryRegistry

UPSTREAM_VERSION = 400
_PACKAGE_MANIFEST = "manifest.json"
_PACKAGE_FORMAT = "tagstudio-muse-library"
_ROOT_FILES = {SQL_FILENAME, IGNORE_NAME, "management.json"}
_FOLDERS = {"custom_covers", "thumbs"}
_MAX_METADATA_BYTES = 4 * 1024**2
_MAX_EXPANDED_BYTES = 64 * 1024**3
_MAX_PACKAGE_MEMBERS = 100_000
_USER_DATA_FORMAT = "tagstudio-muse-user-data"
_RESTORE_MARKER = ".muse-restore.json"
_USER_FILES = {
    "settings.toml",
    "ui.ini",
    "file-icons.json",
    "file-icons.backup.json",
    ".global-config-migration.json",
}
_USER_FOLDERS = {"appearance", "file-icon-images", "backgrounds", "custom_icons"}


class TransferError(ValueError):
    """The source does not satisfy the format or integrity contract."""


@dataclass(frozen=True)
class MusePackageInfo:
    library_id: str
    name: str
    resource_root: Path | None
    root_identity: tuple[int, int] | None
    manifest_digest: str

    def accessible_resource_root(self, registry: LibraryRegistry) -> Path | None:
        from tagstudio.core.library.registry import LibraryRecord

        root = self.resource_root
        if root is None or root.is_relative_to(registry.user_data) or root.is_relative_to(
            registry.user_data.parent / "_internal"
        ):
            return None
        if not _is_local_resource_hint(root):
            return None
        hint = LibraryRecord(self.library_id, self.name, root, root_identity=self.root_identity)
        if registry.is_accessible(hint) and registry.find_by_root(
            root, include_disconnected=True
        ) is None:
            return root
        return None


def _is_local_resource_hint(root: Path) -> bool:
    """Only probe ordinary local paths taken from an untrusted ZIP manifest."""
    if os.name == "nt":
        from ctypes import windll

        if len(root.drive) != 2 or root.drive[1] != ":":
            return False
        # Removable, fixed, optical or RAM disk. UNC and mapped network drives
        # stay in the explicit directory selection flow.
        if windll.kernel32.GetDriveTypeW(str(root.anchor)) not in {2, 3, 5, 6}:
            return False
    try:
        return local_stat(Path(root.anchor), root, directory=True) is not None
    except (OSError, ValueError):
        return False


class LegacySource(StrEnum):
    NONE = "none"
    TAGSTUDIO = "tagstudio"
    MUSE = "muse"
    JSON = "json"
    INVALID = "invalid"


def _redirected(path: Path) -> bool:
    return path.is_symlink() or path.is_junction()


def _file_digest(path: Path) -> str:
    with path.open("rb") as stream:
        return file_digest(stream, "sha256").hexdigest()


def _read_db(path: Path) -> sqlite3.Connection:
    if _redirected(path) or not path.is_file():
        raise TransferError(f"Missing or redirected SQLite file: {path.name}")
    connection = sqlite3.connect(path.absolute().as_uri() + "?mode=ro", uri=True)
    connection.execute("PRAGMA trusted_schema=OFF")
    return connection


def _version(connection: sqlite3.Connection) -> int:
    if connection.execute(
        "SELECT 1 FROM sqlite_schema WHERE type='table' AND name='versions'"
    ).fetchone():
        version = connection.execute("SELECT value FROM versions WHERE key='CURRENT'").fetchone()
    else:
        version = connection.execute(
            "SELECT value FROM preferences WHERE key='DB_VERSION'"
        ).fetchone()
    value = str(version[0]) if version else ""
    if not value.isascii() or not value.isdecimal() or len(value) > 4:
        raise TransferError(f"Unsupported database version: {value!r}")
    number = int(value)
    if not 6 <= number <= DB_VERSION:
        raise TransferError(f"Unsupported library database version: {number}")
    return number


def _safe_relative_path(value: str) -> Path:
    windows = PureWindowsPath(value)
    normalized = value.replace("\\", "/").split("/")
    if windows.anchor or any(
        part in {"", ".", ".."} or ntpath.isreserved(part) for part in normalized
    ):
        raise TransferError(f"Invalid relative path: {value!r}")
    return Path(*normalized)


def _check_database(path: Path) -> int:
    with closing(_read_db(path)) as connection:
        number = _version(connection)
        if connection.execute("PRAGMA quick_check").fetchall() != [("ok",)]:
            raise TransferError("SQLite integrity check failed")
        for (value,) in connection.execute("SELECT path FROM entries"):
            if not isinstance(value, str):
                raise TransferError("Invalid library entry path")
            _safe_relative_path(value)
        return number


def inspect_legacy(root: Path) -> LegacySource:
    folder = root / TS_FOLDER_NAME
    if _redirected(folder):
        return LegacySource.INVALID
    database, legacy_json = folder / SQL_FILENAME, folder / JSON_FILENAME
    if database.exists():
        try:
            with closing(_read_db(database)) as connection:
                number = _version(connection)
                columns = {row[1] for row in connection.execute("PRAGMA table_info(entries)")}
            if not {"id", "path"} <= columns:
                return LegacySource.INVALID
            if (
                number > UPSTREAM_VERSION
                or columns & {
                    "custom_cover", "is_new", "file_identity", "file_size", "filesystem_created",
                    "filesystem_modified",
                }
                or (folder / "management.json").exists()
                or (folder / "custom_covers").exists()
            ):
                return LegacySource.MUSE
            return LegacySource.TAGSTUDIO
        except sqlite3.Error, TransferError, OSError:
            return LegacySource.INVALID
    if legacy_json.is_file() and not _redirected(legacy_json):
        return LegacySource.JSON
    return LegacySource.INVALID if folder.exists() else LegacySource.NONE


def _snapshot_database(source: Path, destination: Path) -> None:
    idle_until = monotonic() + 10

    def check(status: int, _remaining: int, _total: int) -> None:
        nonlocal idle_until
        if status == sqlite3.SQLITE_OK:
            idle_until = monotonic() + 10
        elif status in {sqlite3.SQLITE_BUSY, sqlite3.SQLITE_LOCKED} and monotonic() > idle_until:
            raise TransferError("The source SQLite database is busy. Close the other application.")

    with closing(_read_db(source)) as old, closing(sqlite3.connect(destination)) as new:
        old.backup(new, pages=512, progress=check, sleep=0.05)
    _check_database(destination)


def _iter_files(folder: Path) -> Iterator[Path]:
    def report_unreadable(error: OSError) -> None:
        raise error

    for anchor, directories, files in folder.walk(
        follow_symlinks=False, on_error=report_unreadable
    ):
        for name in directories:
            if _redirected(anchor / name):
                raise TransferError(f"Redirected directory: {(anchor / name).relative_to(folder)}")
        for name in files:
            path = anchor / name
            if _redirected(path) or not path.is_file():
                raise TransferError(f"Non-ordinary management file: {path.relative_to(folder)}")
            yield path


def _copy_metadata(source: Path, destination: Path, *, keep_history: bool) -> None:
    if _redirected(source) or not source.is_dir():
        raise TransferError("Missing or redirected management directory")
    for path in _iter_files(source):
        relative = path.relative_to(source)
        if relative.as_posix() in {SQL_FILENAME, "library.json"} or path.name in {
            SQL_FILENAME + suffix for suffix in ("-wal", "-shm", "-journal")
        }:
            continue
        if not keep_history and relative.parts[0] not in (_ROOT_FILES | _FOLDERS):
            continue
        target = destination / relative
        target.parent.mkdir(parents=True, exist_ok=True)
        shutil.copy2(path, target)
    database = source / SQL_FILENAME
    if database.exists() or database.is_symlink():
        _snapshot_database(database, destination / SQL_FILENAME)


def _stage_root(registry: LibraryRegistry) -> Path:
    root = registry.user_data
    if _redirected(root) or root.resolve() != root:
        raise TransferError("Cannot stage a library under a redirected UserData directory")
    root.mkdir(parents=True, exist_ok=True)
    return root


def _management_columns(connection: sqlite3.Connection) -> dict[str, tuple[str, ...]]:
    tables = connection.execute(
        "SELECT name FROM sqlite_schema WHERE type='table' AND name NOT GLOB 'sqlite_*'"
    )
    return {
        table: tuple(
            row[0] for row in connection.execute("SELECT name FROM pragma_table_info(?)", (table,))
        )
        for (table,) in tables
        if table != "versions"
    }


def _content_signature(
    connection: sqlite3.Connection, tables: dict[str, tuple[str, ...]]
) -> dict[str, str]:
    def quoted(name: str) -> str:
        return '"' + name.replace('"', '""') + '"'

    signature = {}
    for table, columns in tables.items():
        selection = ", ".join(map(quoted, columns))
        order = ", ".join(map(str, range(1, len(columns) + 1)))
        query = f"SELECT {selection} FROM {quoted(table)} ORDER BY {order}"
        digest = sha256()
        for row in connection.execute(query):
            digest.update(repr(row).encode("utf-8") + b"\n")
        signature[table] = digest.hexdigest()
    return signature


def _migrate_sqlite(stage: Path, resource_root: Path) -> None:
    database = stage / SQL_FILENAME
    _check_database(database)
    with closing(_read_db(database)) as before:
        expected = before.execute("SELECT id, path FROM entries ORDER BY id").fetchall()
        earlier_version = _version(before)
        columns = _management_columns(before) if earlier_version >= UPSTREAM_VERSION else {}
        contents = _content_signature(before, columns)
        conflicts = before.execute(
            "SELECT entry_id FROM tag_entries WHERE tag_id IN (0,1) "
            "GROUP BY entry_id HAVING COUNT(DISTINCT tag_id)=2 LIMIT 1"
        ).fetchone()
    if conflicts and earlier_version <= UPSTREAM_VERSION:
        raise TransferError("Conflicting upstream archive and favorite states")
    library = Library()
    try:
        status = library.open_library(resource_root, allow_creation=False, management_dir=stage)
        if not status.success:
            raise TransferError(status.error_description or "Library migration failed")
    finally:
        library.close()
    _check_database(database)
    with closing(_read_db(database)) as after:
        if after.execute("SELECT id, path FROM entries ORDER BY id").fetchall() != expected:
            raise TransferError("File records changed during migration")
        if _content_signature(after, columns) != contents:
            raise TransferError("Existing library management data changed during migration")


def import_legacy(
    registry: LibraryRegistry, root: Path, name: str, *, allow_overlap: bool = False
) -> LibraryRecord:
    registry.validate_registration(name, root, allow_overlap=allow_overlap)
    source = inspect_legacy(root)
    if source not in {LegacySource.TAGSTUDIO, LegacySource.MUSE, LegacySource.JSON}:
        raise TransferError("Unsupported or damaged legacy library")
    with TemporaryDirectory(prefix=".muse-import-", dir=_stage_root(registry)) as staging:
        # The JSON reader and converter require the historical .TagStudio layout.
        workspace = Path(staging)
        stage = workspace / TS_FOLDER_NAME
        stage.mkdir()
        _copy_metadata(root / TS_FOLDER_NAME, stage, keep_history=True)
        if source is LegacySource.JSON:
            legacy = JsonLibrary()
            status = legacy.open_library(workspace)
            if status != OpenStatus.SUCCESS:
                raise TransferError("Cannot load the legacy JSON library")
            library = Library()
            try:
                library.create_sqlite_library(workspace, in_memory=False)
                library.migrate_json_to_sqlite(legacy)
                if library.entries_count != len(legacy.entries):
                    raise TransferError("Legacy JSON file count differs after conversion")
            finally:
                library.close()
        _migrate_sqlite(stage, root)
        return registry.register(name, root, stage, allow_overlap=allow_overlap)


def retire_legacy(registry: LibraryRegistry, record: LibraryRecord) -> Path:
    if not registry.is_accessible(record):
        raise TransferError("Verify the original resource disk or relocate the library first")
    root = record.resource_root.resolve(strict=True)
    folder = root / TS_FOLDER_NAME
    if inspect_legacy(root) is not LegacySource.TAGSTUDIO:
        raise TransferError("Only a verified original TagStudio SQLite library can be retired")
    source = folder / SQL_FILENAME
    managed = registry.management_dir(record) / SQL_FILENAME
    if any(source.with_name(source.name + ext).exists() for ext in ("-wal", "-shm", "-journal")):
        raise TransferError("The original software may still be using this library")
    known = {SQL_FILENAME, IGNORE_NAME}
    if any(path.relative_to(folder).as_posix() not in known for path in _iter_files(folder)):
        raise TransferError("Original data contains additional files. Keep the original directory.")
    with closing(_read_db(source)) as before, closing(_read_db(managed)) as migrated:
        if _version(before) != UPSTREAM_VERSION:
            raise TransferError("Keep the original of older library formats")
        columns = _management_columns(before)
        if _content_signature(before, columns) != _content_signature(migrated, columns):
            raise TransferError("Original and imported management data do not match")
    backup = root / f"{TS_FOLDER_NAME}.MUSE-backup-{uuid4().hex}"
    if not registry.is_accessible(record):
        raise TransferError("The resource directory changed during the operation")
    folder.rename(backup)
    return backup


def _valid_archive_member(info: ZipInfo) -> Path:
    value = info.filename
    if (
        "\\" in value
        or info.is_dir()
        or stat.S_IFMT(info.external_attr >> 16)
        not in {
            0,
            stat.S_IFREG,
        }
    ):
        raise TransferError(f"Unsupported archive member: {value!r}")
    path = _safe_relative_path(value)
    if any(ntpath.isreserved(part) for part in path.parts):
        raise TransferError(f"Unsupported archive name: {value!r}")
    return path


def _is_package_data(path: Path) -> bool:
    return (
        (len(path.parts) == 1 and path.name in _ROOT_FILES)
        or (len(path.parts) == 2 and path.parts[0] == "custom_covers")
        or (len(path.parts) == 3 and path.parts[0] == "thumbs")
    )


def _publish_zip(destination: Path, operation) -> None:
    if destination.exists() or destination.is_symlink():
        raise FileExistsError(destination)
    with TemporaryDirectory(prefix=".muse-export-", dir=destination.parent) as staging:
        temporary = Path(staging) / "archive.zip"
        with ZipFile(temporary, "x", compression=ZIP_DEFLATED, compresslevel=4) as archive:
            operation(archive)
        with ZipFile(temporary) as archive:
            if archive.testzip() is not None:
                raise TransferError("ZIP integrity check failed")
        # Exclusive creation prevents racing a newly created destination.
        if os.name == "nt":
            temporary.rename(destination)
        else:
            destination.hardlink_to(temporary)


def export_muse(
    registry: LibraryRegistry,
    record: LibraryRecord,
    destination: Path,
    *,
    include_thumbnails: bool = False,
) -> None:
    source = registry.management_dir(record)
    if destination.resolve().is_relative_to(source.resolve()):
        raise TransferError("Destination cannot be inside the library being exported")
    with TemporaryDirectory(prefix=".snapshot-", dir=_stage_root(registry)) as temporary:
        stage = Path(temporary)
        _copy_metadata(source, stage, keep_history=False)
        files = [
            path
            for path in _iter_files(stage)
            if _is_package_data(path.relative_to(stage))
            and (include_thumbnails or path.relative_to(stage).parts[0] != "thumbs")
        ]
        manifest = {
            "format": _PACKAGE_FORMAT,
            "version": 1,
            "id": record.id,
            "name": record.name,
            "resource_root": str(record.resource_root),
            "resource_root_identity": record.root_identity,
            "files": {p.relative_to(stage).as_posix(): _file_digest(p) for p in files},
        }

        def write(archive: ZipFile) -> None:
            archive.writestr(_PACKAGE_MANIFEST, json.dumps(manifest, ensure_ascii=False))
            for path in files:
                archive.write(path, path.relative_to(stage).as_posix())

        _publish_zip(destination, write)


def _saved_root(value: object) -> Path | None:
    if not isinstance(value, str) or not value or "\x00" in value:
        return None
    spelling = value.replace("/", "\\")
    if spelling.startswith("\\\\.\\"):
        return None
    if spelling.startswith("\\\\?\\"):
        # Accept long ordinary drive/UNC paths while excluding the device namespace.
        spelling = spelling[4:]
        if spelling.upper().startswith("UNC\\"):
            spelling = "\\\\" + spelling[4:]
        elif not (len(spelling) >= 3 and spelling[1:3] == ":\\"):
            return None
        value = spelling
    path = Path(value)
    if not path.is_absolute() or ".." in path.parts:
        return None
    if os.name == "nt" and any(ntpath.isreserved(part) for part in path.parts[1:]):
        return None
    return path


def _read_muse_manifest(archive: ZipFile, info: ZipInfo) -> tuple[MusePackageInfo, dict]:
    if info.file_size > _MAX_METADATA_BYTES:
        raise TransferError("MUSE library manifest is too large")
    try:
        raw = archive.read(info)
        manifest = json.loads(raw)
        identifier, name = manifest["id"], manifest["name"]
        if (
            manifest["format"] != _PACKAGE_FORMAT
            or manifest["version"] != 1
            or not isinstance(identifier, str)
            or not isinstance(name, str)
        ):
            raise TransferError("Invalid MUSE library identity")
        identifier = str(UUID(identifier))
    except (KeyError, TypeError, ValueError) as error:
        raise TransferError("Invalid MUSE library manifest") from error
    root = _saved_root(manifest.get("resource_root"))
    identity = manifest.get("resource_root_identity")
    root_identity = (
        (identity[0], identity[1])
        if isinstance(identity, list)
        and len(identity) == 2
        and all(type(value) is int and value > 0 for value in identity)
        else None
    )
    return MusePackageInfo(identifier, name, root, root_identity, sha256(raw).hexdigest()), manifest


def _read_package(archive: ZipFile, stage: Path) -> MusePackageInfo:
    files: dict[str, ZipInfo] = {}
    expanded = 0
    members = archive.infolist()
    if len(members) > _MAX_PACKAGE_MEMBERS:
        raise TransferError("Too many files in the MUSE library ZIP")
    for info in members:
        path = _valid_archive_member(info)
        key = path.as_posix().casefold()
        if key in files or (key != _PACKAGE_MANIFEST and not _is_package_data(path)):
            raise TransferError(f"Unexpected or duplicate ZIP path: {info.filename}")
        files[key] = info
        expanded += info.file_size
    manifest_info = files.pop(_PACKAGE_MANIFEST, None)
    if manifest_info is None:
        raise TransferError("Missing or invalid MUSE library manifest")
    if expanded > min(_MAX_EXPANDED_BYTES, shutil.disk_usage(stage).free):
        raise TransferError("Not enough space for the expanded MUSE library")
    identity, manifest = _read_muse_manifest(archive, manifest_info)
    file_hashes = manifest.get("files")
    if (
        not isinstance(file_hashes, dict)
        or file_hashes.keys() != {info.filename for info in files.values()}
        or SQL_FILENAME not in file_hashes
    ):
        raise TransferError("Unsupported or inconsistent MUSE library manifest")
    for info in files.values():
        target = stage / _valid_archive_member(info)
        target.parent.mkdir(parents=True, exist_ok=True)
        with archive.open(info) as source, target.open("xb") as output:
            shutil.copyfileobj(source, output)
        if file_hashes[info.filename] != _file_digest(target):
            raise TransferError(f"File checksum mismatch: {info.filename}")
    return identity


def read_muse_package_info(package: Path) -> MusePackageInfo:
    try:
        with ZipFile(package) as archive:
            if len(archive.infolist()) > _MAX_PACKAGE_MEMBERS:
                raise TransferError("Too many files in the MUSE library ZIP")
            identity, _ = _read_muse_manifest(archive, archive.getinfo(_PACKAGE_MANIFEST))
            return identity
    except (BadZipFile, KeyError, RuntimeError) as error:
        raise TransferError("Unreadable MUSE library manifest") from error


def read_muse_identity(package: Path) -> tuple[str, str]:
    identity = read_muse_package_info(package)
    return identity.library_id, identity.name


def import_muse(
    registry: LibraryRegistry,
    package: Path,
    name: str,
    root: Path,
    *,
    independent_copy: bool = False,
    confirm_unmatched: bool = False,
    allow_overlap: bool = False,
    expected_info: MusePackageInfo | None = None,
    expected_root_identity: tuple[int, int] | None = None,
    progress: Callable[[int], None] | None = None,
) -> LibraryRecord:
    try:
        root = root.expanduser().resolve(strict=True)
        root_identity = directory_identity(root)
    except (OSError, RuntimeError) as error:
        raise ResourceScanError("Cannot access the resource directory") from error
    registry.validate_registration(name, root, allow_overlap=allow_overlap)
    if expected_root_identity is not None and root_identity != expected_root_identity:
        raise ResourceScanError("The saved resource directory changed during import")
    with TemporaryDirectory(prefix=".muse-import-", dir=_stage_root(registry)) as temporary:
        stage = Path(temporary)
        try:
            with ZipFile(package) as archive:
                info = _read_package(archive, stage)
        except (BadZipFile, RuntimeError) as error:
            raise TransferError("Unreadable MUSE library ZIP") from error
        if expected_info is not None and expected_info != info:
            raise TransferError("The selected library ZIP changed before import")
        _migrate_sqlite(stage, root)
        same_root = root == info.resource_root and root_identity == info.root_identity
        _compare_stage(
            stage, root, root_identity, registry.directory / name,
            confirm_unmatched=confirm_unmatched or same_root,
            progress=progress,
        )
        return registry.register(
            name,
            root,
            stage,
            library_id=None if independent_copy else info.library_id,
            allow_overlap=allow_overlap,
            expected_root=(root, root_identity),
        )


class ResourceMismatchError(TransferError):
    def __init__(self, missing: int):
        self.missing = missing
        super().__init__(f"{missing} library files not found")


class ResourceScanError(TransferError):
    """The original resources could not be reliably compared."""


def _compare_stage(
    stage: Path,
    root: Path,
    root_identity: tuple[int, int],
    final_management_dir: Path,
    *,
    confirm_unmatched: bool,
    progress: Callable[[int], None] | None,
) -> None:
    old_total = 0
    if not confirm_unmatched:
        with closing(_read_db(stage / SQL_FILENAME)) as connection:
            old_total = connection.execute("SELECT count(*) FROM entries").fetchone()[0]

    library = Library()
    try:
        status = library.open_library(root, allow_creation=False, management_dir=stage)
        if not status.success:
            raise TransferError(status.error_description or "Cannot open library for comparison")
        if library.resource_root_identity != root_identity:
            raise ResourceScanError("The resource directory was changed during import")
        result = disconnected.reconcile_import(
            library,
            persist=persist_import_delta,
            excluded_management_dir=final_management_dir,
            progress=progress,
        )
        if not result.complete:
            raise ResourceScanError(result.error or "Could not read the resource directory")
        if old_total >= 2 and result.total and len(result.missing_ids) == old_total:
            raise ResourceMismatchError(old_total)
    except SQLAlchemyError as error:
        raise sqlite3.DatabaseError("The staged library could not be compared") from error
    finally:
        library.close()


def export_legacy(
    registry: LibraryRegistry, record: LibraryRecord, *, replace_existing: bool = False
) -> Path | None:
    if not registry.is_accessible(record):
        raise TransferError("Verify the original resource disk or relocate the library first")
    root = record.resource_root.resolve(strict=True)
    target = root / TS_FOLDER_NAME
    if (target.exists() or _redirected(target)) and not replace_existing:
        raise FileExistsError(target)
    if _redirected(target) or (target.exists() and not target.is_dir()):
        raise TransferError("Cannot replace redirected or non-directory legacy data")
    management = registry.management_dir(record)
    prefix = f"{TS_FOLDER_NAME}.MUSE-"
    with TemporaryDirectory(prefix=prefix, dir=root) as temporary:
        stage = Path(temporary)
        destination = stage / SQL_FILENAME
        _snapshot_database(management / SQL_FILENAME, destination)
        with closing(sqlite3.connect(destination)) as connection:
            columns = {row[1] for row in connection.execute("PRAGMA table_info(entries)")}
            for trigger in (
                "muse_clear", "muse_resize", "muse_detach", "muse_empty",
                "muse_disconnected_detach",
            ):
                connection.execute(f"DROP TRIGGER IF EXISTS {trigger}")
            connection.execute("DROP TABLE IF EXISTS muse_import_delta")
            connection.execute("DROP TABLE IF EXISTS muse_disconnected")
            connection.execute("DROP TABLE IF EXISTS muse_members")
            connection.execute("DROP TABLE IF EXISTS muse_batches")
            connection.execute("DELETE FROM versions WHERE key='MUSE_INITIAL_SCAN'")
            connection.execute("DROP INDEX IF EXISTS ix_entries_file_identity")
            for column in (
                "custom_cover", "file_identity", "is_new", "file_size", "filesystem_created",
                "filesystem_modified",
            ):
                if column in columns:
                    connection.execute(f"ALTER TABLE entries DROP COLUMN {column}")
            connection.execute(
                "UPDATE versions SET value=? WHERE key='CURRENT'", (UPSTREAM_VERSION,)
            )
            connection.execute(
                "UPDATE versions SET value=? WHERE key='INITIAL' AND value>?",
                (UPSTREAM_VERSION, UPSTREAM_VERSION),
            )
            connection.commit()
        _check_database(destination)
        ignore = management / IGNORE_NAME
        if ignore.is_file() and not _redirected(ignore):
            shutil.copy2(ignore, stage / IGNORE_NAME)
        if not registry.is_accessible(record):
            raise TransferError("The resource directory changed during export")
        original = root / (prefix + "backup-" + uuid4().hex) if target.exists() else None
        if original is not None:
            # A complete directory rename keeps unknown content, backup history and exact bytes.
            target.rename(original)
        try:
            stage.rename(target)
        except OSError:
            if original is not None:
                original.rename(target)
            raise
        return original


def _user_data_path(path: Path) -> bool:
    parts = path.parts
    if len(parts) == 1:
        return path.name in _USER_FILES
    if parts[0] in _USER_FOLDERS:
        return True
    if parts[0] != "Libraries":
        return False
    if parts[1:] == ("index.json",):
        return True
    if len(parts) == 3 and parts[2] == "library.json":
        return True
    return len(parts) >= 3 and _is_package_data(Path(*parts[2:]))


def backup_user_data(user_data: Path, destination: Path) -> None:
    if destination.resolve().is_relative_to(user_data.resolve()):
        raise TransferError("Backup destination cannot be inside UserData")
    if _redirected(user_data) or not user_data.is_dir():
        raise TransferError("Missing or redirected UserData")
    with TemporaryDirectory(prefix=".muse-backup-", dir=destination.parent) as temporary:
        stage = Path(temporary)
        selected: list[tuple[Path, Path]] = []
        roots = (
            p for p in user_data.iterdir() if p.name in _USER_FILES | _USER_FOLDERS | {"Libraries"}
        )
        for source in roots:
            if _redirected(source):
                raise TransferError(f"Redirected UserData path: {source.name}")
            items = _iter_files(source) if source.is_dir() else iter((source,))
            for path in items:
                relative = path.relative_to(user_data)
                if not _user_data_path(relative) or "thumbs" in relative.parts[2:3]:
                    continue
                output = stage / relative
                output.parent.mkdir(parents=True, exist_ok=True)
                if relative.parts[0] == "Libraries" and path.name == SQL_FILENAME:
                    _snapshot_database(path, output)
                else:
                    shutil.copy2(path, output)
                selected.append((relative, output))
        hashes = {relative.as_posix(): _file_digest(path) for relative, path in selected}

        def write(archive: ZipFile) -> None:
            archive.writestr(
                _PACKAGE_MANIFEST,
                json.dumps(
                    {
                        "format": _USER_DATA_FORMAT,
                        "version": 1,
                        "files": hashes,
                    },
                    ensure_ascii=False,
                ),
            )
            for relative, path in selected:
                archive.write(path, relative.as_posix())

        _publish_zip(destination, write)


def _restore_location(user_data: Path) -> Path:
    return user_data.with_name(f".muse-restore-{user_data.name}")


def prepare_user_data_restore(user_data: Path, archive_path: Path) -> None:
    """Validate a full backup into a sibling folder for installation before the next open."""
    pending = _restore_location(user_data)
    if pending.exists() or _redirected(pending):
        raise TransferError("A full restore is already queued")
    with (
        ZipFile(archive_path) as archive,
        TemporaryDirectory(prefix=".muse-validate-", dir=user_data.parent) as temporary,
    ):
        stage = Path(temporary)
        members: dict[str, ZipInfo] = {}
        expanded = 0
        for info in archive.infolist():
            path = _valid_archive_member(info)
            key = path.as_posix().casefold()
            if key in members or (key != _PACKAGE_MANIFEST and not _user_data_path(path)):
                raise TransferError(f"Unexpected or duplicate backup member: {info.filename}")
            members[key] = info
            expanded += info.file_size
        meta = members.pop(_PACKAGE_MANIFEST, None)
        if meta is None or meta.file_size > _MAX_METADATA_BYTES:
            raise TransferError("Missing UserData backup manifest")
        if expanded > min(shutil.disk_usage(user_data.parent).free, _MAX_EXPANDED_BYTES):
            raise TransferError("Not enough space for the expanded UserData backup")
        payload = json.loads(archive.read(meta))
        hashes = payload.get("files") if isinstance(payload, dict) else None
        if (
            not isinstance(hashes, dict)
            or payload.get("version") != 1
            or payload.get("format") != _USER_DATA_FORMAT
            or hashes.keys() != {info.filename for info in members.values()}
        ):
            raise TransferError("Unsupported or inconsistent UserData backup format")
        for info in members.values():
            relative = _valid_archive_member(info)
            destination = stage / relative
            destination.parent.mkdir(parents=True, exist_ok=True)
            with archive.open(info) as source, destination.open("xb") as result:
                shutil.copyfileobj(source, result)
            if hashes[info.filename] != _file_digest(destination):
                raise TransferError(f"UserData backup checksum mismatch: {info.filename}")
            if relative.parts[0] == "Libraries" and relative.name == SQL_FILENAME:
                _check_database(destination)
        # Validate the index and cross-check database folders using the normal reader.
        from tagstudio.core.library.registry import LibraryRegistry

        store = LibraryRegistry(stage)
        for record in store.records():
            _check_database(store.management_dir(record) / SQL_FILENAME)
        (stage / _RESTORE_MARKER).write_text(json.dumps(hashes), encoding="utf-8")
        stage.rename(pending)


def apply_pending_user_data_restore(user_data: Path) -> Path | None:
    """Install a verified full backup before the application acquires user-data handles."""
    pending = _restore_location(user_data)
    if _redirected(pending) or _redirected(user_data):
        raise TransferError("Cannot restore through a redirected UserData path")
    if not pending.exists():
        return None
    manifest = pending / _RESTORE_MARKER
    if (
        _redirected(manifest)
        or not manifest.is_file()
        or manifest.stat().st_size > _MAX_METADATA_BYTES
    ):
        raise TransferError("Missing UserData restore verification record")
    hashes = json.loads(manifest.read_text(encoding="utf-8"))
    payload = {
        path.relative_to(pending).as_posix(): path
        for path in _iter_files(pending)
        if path != manifest and path.relative_to(pending).as_posix() != "Libraries/.registry.lock"
    }
    if not isinstance(hashes, dict) or payload.keys() != hashes.keys():
        raise TransferError("UserData restore files changed after verification")
    if any(
        not _user_data_path(path.relative_to(pending)) or _file_digest(path) != hashes[name]
        for name, path in payload.items()
    ):
        raise TransferError("UserData restore checksum changed after verification")
    original = user_data.with_name(f"{user_data.name}.restore-backup-{uuid4().hex}")
    receipt = user_data / "installed_manifest.json"
    if user_data.exists():
        if not user_data.is_dir() or _redirected(receipt):
            raise TransferError("Invalid UserData or installation receipt location")
        user_data.rename(original)
    try:
        pending.rename(user_data)
    except OSError:
        if original.exists():
            original.rename(user_data)
        raise
    old_receipt = original / receipt.name
    if old_receipt.is_file():
        shutil.copy2(old_receipt, receipt)
    return original if original.exists() else None
