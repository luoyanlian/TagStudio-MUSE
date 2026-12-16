# SPDX-FileCopyrightText: (c) TagStudio Contributors
# SPDX-License-Identifier: GPL-3.0-only

import os
import stat
from collections.abc import Callable, Iterator
from functools import lru_cache
from ntpath import isreserved
from os import name as operating_system
from pathlib import Path, PureWindowsPath

from tagstudio.core.constants import TS_FOLDER_NAME

_INTERNAL_NAME_PREFIXES = (
    ".muse-stage-",
    ".muse-export-",
    ".muse-import-",
    ".muse-transfer-",
    ".muse-backup-",
    ".muse-restore-",
    ".muse-validate-",
    ".muse-rename-",
    ".tagstudio.muse-",
    "userdata.restore-backup-",
)


def directory_identity(path: Path) -> tuple[int, int]:
    info = path.stat()
    if not stat.S_ISDIR(info.st_mode):
        raise NotADirectoryError(path)
    return info.st_dev, info.st_ino


def walk_library_files(
    root: Path,
    excluded: Callable[[Path], bool],
    *,
    start: Path = Path(),
    on_incomplete: Callable[[Path, OSError], None] | None = None,
    on_directory: Callable[[Path], None] | None = None,
) -> Iterator[Path]:
    """Stream ordinary root-relative files using the filesystem's directory records."""
    directories = [start]
    while directories:
        relative = directories.pop()
        folder = root / relative
        try:
            # A directory may have become a redirect after its parent's enumeration.
            if folder.resolve(strict=True) != folder:
                if on_incomplete is not None:
                    on_incomplete(relative, OSError(f"Directory redirected during scan: {folder}"))
                continue
            if on_directory is not None:
                on_directory(folder)
            with os.scandir(folder) as entries:
                for entry in entries:
                    path = relative / entry.name
                    if excluded(path) or entry.is_symlink() or entry.is_junction():
                        continue
                    if entry.is_dir(follow_symlinks=False):
                        directories.append(path)
                    elif entry.is_file(follow_symlinks=False):
                        yield path
        except OSError as error:
            if on_incomplete is not None:
                on_incomplete(relative, error)
            elif not isinstance(error, FileNotFoundError) or relative == Path():
                raise


def indexed_path_stat(root: Path, relative: Path) -> tuple[Path, os.stat_result] | None:
    """Recheck a library path and read current metadata before indexing it."""
    candidate = root / relative
    try:
        resolved = candidate.resolve(strict=True)
        if resolved == candidate:
            return resolved.relative_to(root), resolved.lstat()
    except OSError, RuntimeError, ValueError:
        pass
    return None


def management_path(resource_root: Path, management_dir: Path | None = None) -> Path:
    """Resolve the explicitly supplied storage location or the legacy default."""
    if management_dir is None:
        return resource_root.resolve() / TS_FOLDER_NAME
    return management_dir.expanduser().absolute()


def internal_path_checker(
    resource_root: Path, management_dir: Path | None = None
) -> Callable[[Path | str], bool]:
    """Identify paths excluded from indexing regardless of library filters."""
    directory = management_path(resource_root, management_dir)
    root = resource_root.resolve()
    protected = [directory]
    if (
        directory.parent.name.casefold() == "libraries"
        and directory.parent.parent.name.casefold() == "userdata"
    ):
        user_data = directory.parent.parent
        program = user_data.parent
        protected.extend(
            (
                user_data,
                program / "_internal",
                program / "TagStudio-MUSE.exe",
                program / "release_manifest.json",
            )
        )
    prefixes = [
        tuple(part.casefold() for part in path.relative_to(root).parts)
        for path in protected
        if path.is_relative_to(root)
    ]

    @lru_cache(maxsize=32768)
    def internal(path: Path | str) -> bool:
        relative = PureWindowsPath(path)
        parts = tuple(part.casefold() for part in relative.parts)
        return (
            not parts
            or bool(relative.anchor)
            or any(
                part in {"..", TS_FOLDER_NAME.casefold()}
                or ":" in part
                or (operating_system == "nt" and isreserved(part))
                or part.startswith(_INTERNAL_NAME_PREFIXES)
                for part in parts
            )
            or any(parts[: len(prefix)] == prefix for prefix in prefixes)
        )

    return internal
