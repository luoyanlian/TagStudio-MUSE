# SPDX-FileCopyrightText: (c) TagStudio Contributors
# SPDX-License-Identifier: GPL-3.0-only


import math
from collections.abc import Iterable, Iterator
from contextlib import suppress
from datetime import datetime as dt
from pathlib import Path
from tempfile import NamedTemporaryFile
from threading import RLock
from time import time

import structlog
from PIL import Image

from tagstudio.core.constants import THUMB_CACHE_NAME
from tagstudio.core.library.paths import management_path
from tagstudio.core.library.storage import generated_thumbnail_name
from tagstudio.qt.app_settings import DEFAULT_CACHED_THUMB_QUALITY, DEFAULT_THUMB_CACHE_SIZE

logger = structlog.get_logger(__name__)


def _direct_path(path: Path) -> bool:
    """Reject links and junctions anywhere below the resolved library folder."""
    try:
        return path.resolve() == path
    except OSError, RuntimeError:
        return False


class CacheFolder:
    def __init__(self, path: Path, size: int):
        self.path: Path = path
        self.size: int = size


class CacheManager:
    MAX_FOLDER_SIZE = 10  # Absolute maximum size of a folder, number in MiB
    STAT_MULTIPLIER = 1_000_000  # Multiplier to apply to file stats (bytes) to get user units (MiB)

    def __init__(
        self,
        library_dir: Path,
        max_size: int | float = DEFAULT_THUMB_CACHE_SIZE,
        img_quality: int = DEFAULT_CACHED_THUMB_QUALITY,
        *,
        management_dir: Path | None = None,
    ):
        """A class for managing frontend caches, such as for file thumbnails.

        Args:
            library_dir(Path): The library's resource root.
            max_size: (int | float) The maximum size of the cache, in MiB.
            img_quality: (int) The image quality value to save PIL images (0-100, default=80)
            management_dir: The centralized directory, when the library uses one.
        """
        self._lock = RLock()
        self._retired = False
        self._purged_at: dict[int, float] = {}
        self._cleared_at: float | None = None
        self.cache_path = management_path(library_dir, management_dir) / THUMB_CACHE_NAME
        self.managed_library = management_dir is not None
        self.max_size: int = max(
            math.floor(max_size * CacheManager.STAT_MULTIPLIER),
            math.floor(CacheManager.MAX_FOLDER_SIZE * CacheManager.STAT_MULTIPLIER),
        )
        self.img_quality = (
            img_quality if img_quality >= 0 and img_quality <= 100 else DEFAULT_CACHED_THUMB_QUALITY
        )

        self.folders: list[CacheFolder] = []
        self.current_size = 0
        if not _direct_path(self.cache_path) or not self.cache_path.is_dir():
            return
        try:
            for folder in self.cache_path.iterdir():
                if not folder.name.isdecimal() or not _direct_path(folder) or not folder.is_dir():
                    continue
                try:
                    size = sum(file.stat().st_size for file in self._cache_files(folder))
                except OSError:
                    logger.warning("[CacheManager] Could not inspect cache folder", folder=folder)
                    continue
                self.folders.append(CacheFolder(folder, size))
                self.current_size += size
        except OSError:
            logger.warning("[CacheManager] Could not read cache directory", path=self.cache_path)

    def _set_most_recent_folder(self, index: int):
        """Move CacheFolder at index so it's considered the most recently used folder."""
        with self._lock as _lock:
            if index == (len(self.folders) - 1):
                return
            cache_folder = self.folders.pop(index)
            self.folders.append(cache_folder)

    def _get_most_recent_folder(self) -> Iterable[int]:
        """Get each folders index sorted most recently used first."""
        with self._lock as _lock:
            return reversed(range(len(self.folders)))

    def _least_recent_folder(self) -> Iterable[int]:
        """Get each folder's index sorted least recently used first."""
        with self._lock as _lock:
            return range(len(self.folders))

    def clear_cache(self) -> int:
        """Clear all files and folders within the cached folder."""
        with self._lock as _lock:
            self._cleared_at = time()
            folders = []
            for folder in self.folders:
                if not self._remove_folder(folder):
                    folders.append(folder)
                    logger.warning("[CacheManager] Failed to remove folder", folder=folder.path)
            self.folders = folders
        logger.info("[CacheManager] Cleared cache!")
        return len(folders)

    def clear_for_entries(self, entry_ids: set[int], legacy_names: set[Path]) -> int:
        """Remove only files whose cached image can be tied to a selected entry."""
        failures = 0
        with self._lock:
            now = time()
            self._purged_at.update(dict.fromkeys(entry_ids, now))
            if not _direct_path(self.cache_path):
                return 1
            for folder in self.folders:
                if not _direct_path(folder.path):
                    failures += 1
                    continue
                try:
                    for path in folder.path.iterdir():
                        name = path.name.split("-", 2)
                        owned = (
                            len(name) == 3
                            and name[0] == "entry"
                            and name[1].isdigit()
                            and int(name[1]) in entry_ids
                        )
                        if not self._valid_key(Path(path.name)) or not (
                            owned or Path(path.name) in legacy_names
                        ):
                            continue
                        try:
                            if path.is_symlink() or not path.is_file():
                                failures += 1
                                continue
                            size = path.stat().st_size
                            path.unlink()
                            folder.size -= size
                            self.current_size -= size
                        except OSError:
                            failures += 1
                except FileNotFoundError:
                    continue
                except OSError:
                    failures += 1
        return failures

    def _remove_folder(self, cache_folder: CacheFolder) -> bool:
        folder = cache_folder.path
        if not _direct_path(folder) or not folder.is_dir():
            self.current_size -= cache_folder.size
            return True
        try:
            files = list(self._cache_files(folder))
        except OSError:
            return False
        remaining_size = 0
        failed = False
        for file in files:
            try:
                file.unlink(missing_ok=True)
            except OSError as error:
                failed = True
                with suppress(OSError):
                    remaining_size += file.stat().st_size
                logger.warning("[CacheManager] Failed to remove thumbnail", file=file, error=error)
        self.current_size += remaining_size - cache_folder.size
        cache_folder.size = remaining_size
        if not failed:
            # Unrelated files can remain in the directory.
            with suppress(OSError):
                folder.rmdir()
        return not failed

    def _cache_files(self, folder: Path) -> Iterator[Path]:
        for path in folder.iterdir():
            if self._valid_key(Path(path.name)) and path.is_file(follow_symlinks=False):
                yield path

    def _valid_key(self, file_name: Path) -> bool:
        return (
            file_name.parent == Path()
            and file_name.suffix == ".webp"
            and (not self.managed_library or generated_thumbnail_name(file_name.name))
        )

    def retire(self) -> None:
        """Prevent new cache access while already running writes finish."""
        self._retired = True

    def wait_until_idle(self, timeout: float) -> bool:
        if not self._lock.acquire(timeout=timeout):
            return False
        self._lock.release()
        return True

    def get_file_path(self, file_name: Path) -> Path | None:
        if self._retired or not self._valid_key(file_name):
            return None
        with self._lock as _lock:
            if self._retired:
                return None
            for i in self._get_most_recent_folder():
                cache_folder = self.folders[i]
                file_path = cache_folder.path / file_name
                if file_path.is_file(follow_symlinks=False) and _direct_path(cache_folder.path):
                    self._set_most_recent_folder(i)
                    return file_path
        return None

    def recent_entry_thumbnails(self, entry_id: int) -> list[Path]:
        """Find cache images named for a still-existing entry without using its source path."""
        if self._retired:
            return []
        with self._lock:
            folders = tuple(folder.path for folder in self.folders)
        found: list[tuple[int, Path]] = []
        for folder in folders:
            if self._retired or not _direct_path(folder):
                continue
            with suppress(OSError):
                for path in folder.glob(f"entry-{entry_id}-*.webp"):
                    if not generated_thumbnail_name(path.name):
                        continue
                    info = path.stat(follow_symlinks=False)
                    if path.is_file(follow_symlinks=False):
                        found.append((info.st_mtime_ns, path))
        return [path for _, path in sorted(found, reverse=True)]

    def discard_image(self, path: Path) -> bool:
        """Remove one unreadable thumbnail from a managed cache folder."""
        if self._retired or not self._valid_key(Path(path.name)):
            return False
        with self._lock:
            if self._retired:
                return False
            folder = next((item for item in self.folders if item.path == path.parent), None)
            if folder is None or not _direct_path(path) or not path.is_file(follow_symlinks=False):
                return False
            try:
                size = path.stat().st_size
                path.unlink()
            except OSError:
                return False
            # A corrupt file may have been truncated or changed outside the app.
            remaining = max(0, folder.size - size)
            with suppress(OSError):
                remaining = sum(file.stat().st_size for file in self._cache_files(folder.path))
            self.current_size += remaining - folder.size
            folder.size = remaining
            return True

    def save_image(
        self,
        image: Image.Image,
        file_name: Path,
        mode: str = "RGBA",
        *,
        rendered_for: float | None = None,
    ):
        """Save an image to the cache."""
        if self._retired or not self._valid_key(file_name) or not _direct_path(self.cache_path):
            return
        with self._lock as _lock:
            if self._retired:
                return
            if (
                rendered_for is not None
                and self._cleared_at is not None
                and rendered_for <= self._cleared_at
            ):
                return
            name = file_name.name.split("-", 2)
            if len(name) == 3 and name[0] == "entry" and name[1].isdigit():
                purged_at = self._purged_at.get(int(name[1]))
                if purged_at is not None and (rendered_for is None or rendered_for <= purged_at):
                    return
            staged: Path | None = None
            try:
                cache_folder = self._get_current_folder()
                file_path = cache_folder.path / file_name
                if not _direct_path(file_path):
                    return
                previous = file_path.stat().st_size if file_path.is_file() else 0
                with NamedTemporaryFile(dir=cache_folder.path, suffix=".tmp", delete=False) as out:
                    staged = Path(out.name)
                    image.save(out, format="WEBP", mode=mode, quality=self.img_quality)
                size_change = staged.stat().st_size - previous
                staged.replace(file_path)
                cache_folder.size += size_change
                self.current_size += size_change
                self._cull_folders()
            except OSError as error:
                logger.warning(
                    "[CacheManager] Could not save thumbnail", key=file_name, error=error
                )
            finally:
                if staged is not None:
                    with suppress(OSError):
                        staged.unlink(missing_ok=True)

    def _create_folder(self) -> CacheFolder:
        with self._lock as _lock:
            folder = self.cache_path / Path(str(math.floor(dt.timestamp(dt.now()))))
            if not _direct_path(folder):
                raise OSError("Thumbnail cache directory is redirected")
            try:
                folder.mkdir(parents=True)
            except FileExistsError:
                for cache_folder in self.folders:
                    if cache_folder.path == folder:
                        return cache_folder
            cache_folder = CacheFolder(folder, 0)
            self.folders.append(cache_folder)
            return cache_folder

    def _get_current_folder(self) -> CacheFolder:
        with self._lock as _lock:
            if len(self.folders) == 0:
                return self._create_folder()

            for i in self._get_most_recent_folder():
                cache_folder: CacheFolder = self.folders[i]
                if (
                    cache_folder.size < CacheManager.MAX_FOLDER_SIZE * CacheManager.STAT_MULTIPLIER
                    and _direct_path(cache_folder.path)
                    and cache_folder.path.is_dir()
                ):
                    self._set_most_recent_folder(i)
                    return cache_folder

            return self._create_folder()

    def _cull_folders(self):
        """Remove folders and their cached context based on size or age limits."""
        with self._lock as _lock:
            if self.current_size < self.max_size:
                return

            removed: list[int] = []
            for i in self._least_recent_folder():
                cache_folder: CacheFolder = self.folders[i]
                logger.info(
                    "[CacheManager] Removing folder due to size limit", folder=cache_folder.path
                )
                if self._remove_folder(cache_folder):
                    removed.append(i)
                if self.current_size < self.max_size:
                    break

            for index in sorted(removed, reverse=True):
                self.folders.pop(index)
