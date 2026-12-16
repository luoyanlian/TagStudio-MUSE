# SPDX-FileCopyrightText: (c) TagStudio Contributors
# SPDX-License-Identifier: GPL-3.0-only


import re
from io import BytesIO
from os import fsync
from pathlib import Path
from tempfile import NamedTemporaryFile
from uuid import uuid4

from PIL import Image

from tagstudio.core.library.paths import management_path

_COVER_FILENAME = re.compile(r"[0-9a-f]{32}\.webp")
_COVER_SIZE = (512, 512)


def _cover_directory(library_dir: Path, management_dir: Path | None) -> Path:
    directory = management_path(library_dir, management_dir) / "custom_covers"
    if directory.resolve() != directory:
        raise ValueError("Custom cover directory points outside its expected location.")
    return directory


def resolve_custom_cover(
    library_dir: Path | None, filename: str | None, *, management_dir: Path | None = None
) -> Path | None:
    """Return an existing cover path for a valid custom cover basename."""
    if (
        library_dir is None
        or not isinstance(filename, str)
        or not _COVER_FILENAME.fullmatch(filename)
    ):
        return None

    try:
        path = _cover_directory(library_dir, management_dir) / filename
        if path.resolve() == path and not path.is_symlink() and path.is_file():
            return path
    except OSError, ValueError:
        return None
    return None


def write_custom_cover(
    library_dir: Path, payload: bytes, *, management_dir: Path | None = None
) -> Path:
    """Validate and atomically publish a new cover revision."""
    try:
        with Image.open(BytesIO(payload), formats=["WEBP"]) as image:
            if image.size != _COVER_SIZE:
                raise ValueError("Custom covers must be 512 by 512 pixels.")
            image.load()
    except (OSError, Image.DecompressionBombError) as e:
        raise ValueError("Custom covers must contain valid WebP image data.") from e

    directory = _cover_directory(library_dir, management_dir)
    directory.mkdir(parents=True, exist_ok=True)
    path = directory / f"{uuid4().hex}.webp"
    while path.exists() or path.is_symlink():
        path = directory / f"{uuid4().hex}.webp"

    temporary_path: Path | None = None
    try:
        with NamedTemporaryFile(dir=directory, suffix=".tmp", delete=False) as temporary:
            temporary_path = Path(temporary.name)
            temporary.write(payload)
            temporary.flush()
            fsync(temporary.fileno())
        temporary_path.replace(path)
    finally:
        if temporary_path is not None:
            temporary_path.unlink(missing_ok=True)

    return path
