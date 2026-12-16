# SPDX-License-Identifier: GPL-3.0-only
"""Offline, copy-only migration from a known test profile to a clean SR installation."""

import argparse
import json
import shutil
import sqlite3
from contextlib import closing
from dataclasses import asdict
from pathlib import Path
from tempfile import TemporaryDirectory

from tagstudio.core.library.alchemy.constants import DB_VERSION_CURRENT_KEY, SQL_FILENAME
from tagstudio.core.library.alchemy.utils import sqlite_file_uri
from tagstudio.core.library.registry import LibraryRecord, LibraryRegistry
from tagstudio.core.portable_update import (
    CONFIG_FORMAT,
    DB_VERSION,
    INSTALLED_MANIFEST,
    LOCAL_RELEASE_SERIES,
    STABLE_RELEASE_SERIES,
    PortableUpdateError,
    _check_target,
    _encode,
    _installed_manifest,
    _read_bytes,
    _read_manifest,
    _unique_pairs,
    _verify_file,
    _version_number,
)
from tagstudio.core.utils.local_files import hash_file, local_stat, write_local_bytes


def _snapshot(root: Path, destination: Path | None = None) -> dict[Path, str]:
    """Check before descending, including Windows junctions. Fail on unreadable entries."""
    result = {}
    directories = [root]
    while directories:
        directory = directories.pop()
        if local_stat(root, directory, directory=True) is None:
            raise FileNotFoundError(directory)
        for entry in directory.iterdir():
            relative = entry.relative_to(root)
            if entry.is_dir():
                directories.append(entry)
                if destination:
                    (destination / relative).mkdir()
            else:
                info = local_stat(root, entry)
                if info is None or info.st_nlink != 1:
                    raise PortableUpdateError(f"Missing or linked file: {relative}")
                if destination:
                    with entry.open("rb") as source, (destination / relative).open("xb") as target:
                        shutil.copyfileobj(source, target)
                result[relative] = hash_file(entry)
    return result


def _check_libraries(data: Path) -> None:
    registry = LibraryRegistry(data)
    if not registry.directory.exists():
        return
    if any(p.name.startswith(".muse-") for p in registry.directory.iterdir()):
        raise PortableUpdateError("Finish library recovery before migration.")
    records = registry._read_index()
    if {p.name for p in registry.directory.iterdir() if p.is_dir()} != {
        record.name for record in records.values()
    }:
        raise PortableUpdateError("Library folders do not match the index.")
    for record in records.values():
        directory = registry.management_dir(record)
        raw = (directory / "library.json").read_bytes()
        descriptor = LibraryRecord.from_json(json.loads(raw, object_pairs_hook=_unique_pairs))
        if descriptor != record or ".." in record.resource_root.parts:
            raise PortableUpdateError("Mismatched library ID or resource root.")
        if record.connected and not registry.is_accessible(record):
            raise PortableUpdateError("Reconnect or explicitly disconnect the source library.")
        database = directory / SQL_FILENAME
        if any(directory.glob(f"{SQL_FILENAME}-*")):
            raise PortableUpdateError("Close the old application and finish SQLite recovery.")
        registry._validate_database(directory, record)
        with closing(sqlite3.connect(f"{sqlite_file_uri(database)}?mode=ro", uri=True)) as db:
            db.execute("PRAGMA trusted_schema=OFF")
            version = db.execute(
                "SELECT value FROM versions WHERE key=?", (DB_VERSION_CURRENT_KEY,)
            ).fetchone()
            if version != (DB_VERSION,) or db.execute("PRAGMA foreign_key_check").fetchone():
                raise PortableUpdateError("Incompatible database or broken library references.")


def migrate_test_data(source: Path, target: Path) -> None:
    """Copy an offline profile without modifying its source, then publish by rename."""
    for root in (source, target):
        if root.resolve(strict=True) != root.absolute():
            raise PortableUpdateError("Use a direct installation path.")
    source, target = source.resolve(), target.resolve()
    if source.is_relative_to(target) or target.is_relative_to(source):
        raise PortableUpdateError("Source and target must be independent.")
    old, _ = _read_manifest(source)
    new, _ = _read_manifest(target)
    _check_target(new)
    profile = source / "UserData"
    output = target / "UserData"
    receipt = _read_bytes(source, profile / INSTALLED_MANIFEST)
    if (
        old.release_series != LOCAL_RELEASE_SERIES
        or new.release_series != STABLE_RELEASE_SERIES
        or _version_number(old.version) < (1, 7, 4)
        or _version_number(old.version) > (1, 7, 7)
        or old.database_format != DB_VERSION
        or old.config_format != CONFIG_FORMAT
        or not receipt
        or _installed_manifest(receipt) != old
    ):
        raise PortableUpdateError("Unsupported series, source version or unverified profile.")
    if local_stat(target, output, directory=True) is not None:
        raise PortableUpdateError("Extract a clean target without UserData.")
    if (profile / ".portable-update.lock").exists():
        raise PortableUpdateError("Finish the source update before migration.")
    for root, manifest in ((source, old), (target, new)):
        if (root / ".muse-restore-UserData").exists():
            raise PortableUpdateError("Complete pending restores first.")
        for name, entry in manifest.files.items():
            _verify_file(root, name, entry, digest=True)
    with TemporaryDirectory(dir=target, prefix=".muse-migration-") as temp:
        stage = Path(temp) / "UserData"
        stage.mkdir()
        original = _snapshot(profile, stage)
        if original != _snapshot(stage) or (stage / INSTALLED_MANIFEST).read_bytes() != receipt:
            raise PortableUpdateError("The copy does not match its source.")
        _check_libraries(stage)
        if (
            original != _snapshot(profile)
            or _read_manifest(target)[0] != new
            or _read_manifest(source)[0] != old
        ):
            raise PortableUpdateError("The migration inputs changed.")
        backup = stage / "backups" / "series-migration" / old.build_id
        backup.mkdir(parents=True)
        (stage / INSTALLED_MANIFEST).rename(backup / INSTALLED_MANIFEST)
        write_local_bytes(
            stage,
            stage / INSTALLED_MANIFEST,
            _encode(
                {
                    "verified": True,
                    "manifest": asdict(new),
                    "migrated_from": old.build_id,
                }
            ),
        )
        if local_stat(target, output, directory=True) is not None:
            raise PortableUpdateError("Destination changed during migration.")
        stage.rename(output)


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("source", type=Path)
    parser.add_argument("target", type=Path)
    options = parser.parse_args()
    migrate_test_data(options.source, options.target)
