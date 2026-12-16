# SPDX-FileCopyrightText: (c) TagStudio Contributors
# SPDX-License-Identifier: GPL-3.0-only

from pathlib import Path

type FileVersion = tuple[int, int, int, int]


def file_version(path: Path) -> FileVersion | None:
    try:
        stat = path.stat()
        return stat.st_mtime_ns, stat.st_size, stat.st_ino, stat.st_dev
    except OSError:
        return None
