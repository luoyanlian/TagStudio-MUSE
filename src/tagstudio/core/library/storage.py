# SPDX-FileCopyrightText: (c) TagStudio Contributors
# SPDX-License-Identifier: GPL-3.0-only

"""Storage owned by a registered MUSE library."""

import os
import re
import stat
from collections.abc import Callable
from dataclasses import dataclass, field
from enum import StrEnum
from pathlib import Path

from tagstudio.core.constants import BACKUP_FOLDER_NAME, IGNORE_NAME, THUMB_CACHE_NAME
from tagstudio.core.library.alchemy.constants import SQL_FILENAME
from tagstudio.core.library.management import MANAGEMENT_FILENAME
from tagstudio.core.utils.local_files import local_stat

_THUMBNAIL = re.compile(
    r"(?:entry-[0-9]+-)?(?:[a-f0-9]{16}|[a-f0-9]{24})\.webp"
    r"|entry-[0-9]+-v2-[a-f0-9]{24}\.webp"
)
_DATABASE_FILES = {SQL_FILENAME, *(SQL_FILENAME + s for s in ("-wal", "-shm", "-journal"))}
_CONFIG_FILES = {"library.json", MANAGEMENT_FILENAME, IGNORE_NAME}


class StorageKind(StrEnum):
    THUMBNAILS = "thumbnails"
    COVERS = "covers"
    DATABASE = "database"
    CONFIGURATION = "configuration"
    BACKUPS = "backups"
    OTHER = "other"


@dataclass
class StorageUsage:
    sizes: dict[StorageKind, int] = field(default_factory=dict)
    unreadable: int = 0
    hidden_thumbnails: int = 0
    hidden_covers: int = 0

    @property
    def total(self) -> int:
        return sum(self.sizes.values())


def generated_thumbnail_name(name: str) -> bool:
    return _THUMBNAIL.fullmatch(name.casefold()) is not None


def thumbnail_matches(name: str, entry_ids: set[int], legacy_names: set[Path]) -> bool:
    if not generated_thumbnail_name(name):
        return False
    parts = name.split("-", 2)
    return (
        len(parts) == 3 and parts[0].casefold() == "entry"
        and parts[1].isdigit() and int(parts[1]) in entry_ids
    ) or Path(name) in legacy_names


def read_storage_usage(
    directory: Path, *, cancelled: Callable[[], bool] | None = None,
    hidden_ids: set[int] | None = None, legacy_names: set[Path] | None = None,
    cover_names: set[str] | None = None,
) -> StorageUsage:
    """Count logical bytes of ordinary files without following links or mounts."""
    if local_stat(directory, directory, directory=True) is None:
        raise FileNotFoundError(directory)

    result = StorageUsage()
    pending: list[tuple[Path, tuple[str, ...]]] = [(directory, ())]
    hidden_ids = hidden_ids or set()
    legacy_names = legacy_names or set()
    cover_names = cover_names or set()
    while pending:
        current, relative = pending.pop()
        if cancelled is not None and cancelled():
            break
        try:
            if local_stat(directory, current, directory=True) is None:
                continue
            with os.scandir(current) as entries:
                for entry in entries:
                    if cancelled is not None and cancelled():
                        return result
                    try:
                        info = entry.stat(follow_symlinks=False)
                    except FileNotFoundError:
                        continue
                    except OSError:
                        result.unreadable += 1
                        continue
                    name = entry.name.casefold()
                    parts = (*relative, name)
                    if getattr(info, "st_file_attributes", 0) & stat.FILE_ATTRIBUTE_REPARSE_POINT:
                        result.unreadable += 1
                    elif stat.S_ISDIR(info.st_mode):
                        pending.append((Path(entry.path), parts))
                    elif stat.S_ISREG(info.st_mode):
                        kind = _storage_kind(parts)
                        result.sizes[kind] = result.sizes.get(kind, 0) + info.st_size
                        if kind is StorageKind.THUMBNAILS and thumbnail_matches(
                            entry.name, hidden_ids, legacy_names
                        ):
                            result.hidden_thumbnails += info.st_size
                        if kind is StorageKind.COVERS and name in cover_names:
                            result.hidden_covers += info.st_size
                    else:
                        result.unreadable += 1
        except OSError:
            result.unreadable += 1
    return result


def _storage_kind(parts: tuple[str, ...]) -> StorageKind:
    name = parts[-1]
    if parts[0] == BACKUP_FOLDER_NAME:
        return StorageKind.BACKUPS
    if len(parts) == 1:
        if name in _DATABASE_FILES:
            return StorageKind.DATABASE
        if name in _CONFIG_FILES:
            return StorageKind.CONFIGURATION
    if len(parts) == 2 and parts[0] == "custom_covers":
        return StorageKind.COVERS
    if (
        len(parts) == 3 and parts[0] == THUMB_CACHE_NAME
        and parts[1].isdecimal() and generated_thumbnail_name(name)
    ):
        return StorageKind.THUMBNAILS
    return StorageKind.OTHER
