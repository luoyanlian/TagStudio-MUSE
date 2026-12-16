# SPDX-FileCopyrightText: (c) TagStudio Contributors
# SPDX-License-Identifier: GPL-3.0-only

"""File operations for private data and portable installation directories."""

import os
import stat
from hashlib import file_digest
from pathlib import Path
from tempfile import NamedTemporaryFile


def local_stat(root: Path, path: Path, *, directory: bool = False) -> os.stat_result | None:
    """Inspect a file or directory beneath a trusted root without following reparse points."""
    relative = path.relative_to(root)
    if ".." in relative.parts:
        raise OSError(f"Path escapes the expected directory: {path}")
    parents = (root / parent for parent in reversed(relative.parents[:-1]))
    metadata = None
    for component in (root, *parents, path):
        try:
            metadata = component.lstat()
        except FileNotFoundError:
            return None
        reparse = getattr(metadata, "st_file_attributes", 0) & stat.FILE_ATTRIBUTE_REPARSE_POINT
        expect_directory = component != path or directory
        valid_type = (
            stat.S_ISDIR(metadata.st_mode) if expect_directory else stat.S_ISREG(metadata.st_mode)
        )
        if reparse or not valid_type:
            raise OSError(f"Expected an ordinary local file or directory: {component}")
    return metadata


def ensure_local_directory(root: Path, path: Path) -> None:
    if local_stat(root, path, directory=True) is None:
        path.mkdir(parents=True, exist_ok=True)
        local_stat(root, path, directory=True)


def hash_file(path: Path) -> str:
    with path.open("rb") as file:
        return file_digest(file, "sha256").hexdigest()


def write_local_bytes(root: Path, destination: Path, content: bytes) -> None:
    """Write and publish supporting metadata atomically."""
    ensure_local_directory(root, destination.parent)
    local_stat(root, destination)
    staged_path = None
    try:
        with NamedTemporaryFile(dir=destination.parent, delete=False) as staged:
            staged_path = Path(staged.name)
            staged.write(content)
            staged.flush()
            os.fsync(staged.fileno())
        local_stat(root, destination)
        staged_path.replace(destination)
    finally:
        if staged_path is not None:
            staged_path.unlink(missing_ok=True)
