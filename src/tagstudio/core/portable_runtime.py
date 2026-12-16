# SPDX-FileCopyrightText: (c) TagStudio Contributors
# SPDX-License-Identifier: GPL-3.0-only

"""Set process-local paths before loading Qt, codecs or the Windows media worker."""

import os
import sys
import tempfile
from pathlib import Path

from tagstudio.core.utils.local_files import ensure_local_directory


def portable_root() -> Path | None:
    # The multi-file MUSE build remains portable even if renamed or missing its marker.
    if not getattr(sys, "frozen", False):
        return None
    executable = Path(sys.executable).resolve()
    if (
        sys.platform == "win32"
        or executable.suffix.casefold() == ".exe"
        or (executable.parent / "portable.flag").exists()
    ):
        return executable.parent
    return None


def prepare_portable_runtime() -> None:
    root = portable_root()
    if root is None:
        return
    temporary = root / "UserData" / "Temp"
    ensure_local_directory(root, temporary)
    # Probe real write access. Python's default temp discovery can silently fall back
    # to another directory if the requested location is inaccessible.
    with tempfile.NamedTemporaryFile(dir=temporary):
        pass
    tempfile.tempdir = str(temporary)
    for key in ("TEMP", "TMP", "TMPDIR", "SQLITE_TMPDIR", "OPENCV_TEMP_PATH", "XDG_CACHE_HOME"):
        os.environ[key] = str(temporary)
    os.environ["QML_DISABLE_DISK_CACHE"] = "1"
    os.environ["QT_DISABLE_SHADER_DISK_CACHE"] = "1"
    os.environ["OPENCV_OPENCL_CACHE_ENABLE"] = "0"
    # FFmpeg enables report files when this variable is inherited, even without -report.
    os.environ.pop("FFREPORT", None)
