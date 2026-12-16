# SPDX-FileCopyrightText: (c) TagStudio Contributors
# SPDX-License-Identifier: GPL-3.0-only


import os
import shutil
import stat
import sys
from collections.abc import Callable, Iterable, Iterator
from dataclasses import dataclass, field
from datetime import datetime as dt
from itertools import batched, chain
from os import fsdecode
from pathlib import Path
from time import time

import structlog

from tagstudio.core.constants import TS_FOLDER_NAME
from tagstudio.core.library.alchemy.library import Library
from tagstudio.core.library.ignore import build_ignore_matcher, is_globally_ignored
from tagstudio.core.library.paths import (
    directory_identity,
    indexed_path_stat,
    internal_path_checker,
    walk_library_files,
)
from tagstudio.core.utils.silent_subprocess import silent_run  # pyright: ignore
from tagstudio.core.utils.types import unwrap

logger = structlog.get_logger(__name__)


@dataclass
class RefreshTracker:
    library: Library
    files_not_in_library: list[Path] = field(default_factory=list)
    tracked_files: list[Path] = field(default_factory=list)
    changed: bool = field(default=False, init=False)
    _scanned_root: tuple[int, int] | None = field(default=None, init=False)

    @property
    def files_count(self) -> int:
        return len(self.files_not_in_library)

    def save_new_files(self, added_ids: list[int] | None = None) -> Iterator[int]:
        """Refresh file identities and index files newly observed by the scan."""
        batch_size = 200
        root = unwrap(self.library.library_dir).resolve()
        # Check new paths for stored file identities before updating tracked paths. A newly
        # created file may occupy the old path of a file that was moved while closed.
        batches = chain(
            batched(self.files_not_in_library, batch_size, strict=False),
            batched(self.tracked_files, batch_size, strict=False),
        )
        completed = 0
        for paths in batches:
            yield completed
            expected_root = self._scanned_root or self.library.resource_root_identity
            if expected_root is not None and directory_identity(root) != expected_root:
                raise OSError(f"Library resource directory changed during refresh: {root}")
            is_ignored = build_ignore_matcher(
                root, management_dir=self.library.management_dir, paths_checked=True
            )
            files: dict[Path, tuple[dt, bool]] = {}
            observations: dict[Path, os.stat_result] = {}
            for path in paths:
                if is_ignored(path):
                    continue
                observed = indexed_path_stat(root, path)
                if observed is None:
                    self.changed = True
                    continue
                path, info = observed
                if stat.S_ISREG(info.st_mode):
                    observations[path] = info
                    files[path] = (dt.fromtimestamp(info.st_mtime), True)
                else:
                    self.changed = True
            if expected_root is not None and directory_identity(root) != expected_root:
                raise OSError(f"Library resource directory changed during refresh: {root}")
            self.changed |= self.library.update_watched_files(
                files, added_ids=added_ids, observations=observations
            )
            completed += len(paths)
        self.files_not_in_library = []
        self.tracked_files = []
        if self.library.engine is not None:
            from tagstudio.core.library.alchemy.collections_new import finish_initial

            finish_initial(self.library.engine)

    def refresh_dir(self, library_dir: Path, force_internal_tools: bool = False) -> Iterator[int]:
        """Collect tracked and new file paths using the shared library ignore rules."""
        if self.library.library_dir is None:
            raise ValueError("No library directory set.")

        library_dir = library_dir.resolve()
        observed_root = directory_identity(library_dir)
        expected_root = self.library.resource_root_identity
        if expected_root is not None and observed_root != expected_root:
            raise OSError(f"Library resource directory changed since it was opened: {library_dir}")
        self._scanned_root = observed_root
        directory = self.library.management_dir
        if not force_internal_tools and sys.platform != "win32":
            paths = self.__ripgrep_paths(library_dir)
            if paths is not None:
                is_ignored = build_ignore_matcher(library_dir, management_dir=directory)
                return self.__scan_files(
                    library_dir, paths, is_ignored, "ripgrep (system)", check_file=True
                )

        internal = internal_path_checker(library_dir, directory)

        def excluded(path: Path) -> bool:
            return internal(path) or is_globally_ignored(path)

        is_ignored = build_ignore_matcher(library_dir, management_dir=directory, paths_checked=True)
        return self.__scan_files(
            library_dir,
            walk_library_files(library_dir, excluded),
            is_ignored,
            "os.scandir",
        )

    @staticmethod
    def __ripgrep_paths(library_dir: Path) -> Iterator[Path] | None:
        rg_path = shutil.which("rg")
        if rg_path is None:
            return None

        try:
            result = silent_run(
                [
                    rg_path,
                    "--files",
                    "--null",
                    "--hidden",
                    "--no-ignore",
                    "--no-config",
                    "--glob",
                    f"!{TS_FOLDER_NAME}",
                ],
                cwd=library_dir,
                capture_output=True,
                shell=False,
            )
        except OSError as error:
            logger.warning("Could not run ripgrep for library refresh.", error=error)
            return None

        if result.returncode not in (0, 1):
            logger.warning("Ripgrep library scan failed.", stderr=result.stderr)
            return None

        files = fsdecode(result.stdout).split("\0")
        return (Path(filename) for filename in files if filename)

    def __scan_files(
        self,
        library_dir: Path,
        paths: Iterable[Path],
        is_ignored: Callable[[Path], bool],
        backend: str,
        *,
        check_file: bool = False,
    ) -> Iterator[int]:
        start = time()
        last_update = start
        dir_file_count = 0
        self.files_not_in_library = []
        self.tracked_files = []
        self.changed = False
        known = {Path(path) for path in self.library.get_paths()}
        seen: set[Path] = set()

        for path in paths:
            now = time()
            if now - last_update > 0.034:
                yield dir_file_count
                last_update = now

            if is_ignored(path) or (check_file and not (library_dir / path).is_file()):
                continue
            dir_file_count += 1

            if path in seen:
                continue
            seen.add(path)

            if path in known:
                self.tracked_files.append(path)
            else:
                self.files_not_in_library.append(path)

        if directory_identity(library_dir) != self._scanned_root:
            raise OSError(f"Library resource directory changed during refresh: {library_dir}")

        # Missing entries retain their metadata so the user can repair or remove them.
        # Refresh the page so that vanished files are displayed with their current status.
        self.changed = any(not is_ignored(path) for path in known - seen)
        yield dir_file_count
        logger.info(
            "[Refresh]: Directory scan time",
            path=library_dir,
            duration=time() - start,
            files_scanned=dir_file_count,
            tool_used=backend,
        )
