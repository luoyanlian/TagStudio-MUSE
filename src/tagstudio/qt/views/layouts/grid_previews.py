# SPDX-FileCopyrightText: (c) TagStudio Contributors
# SPDX-License-Identifier: GPL-3.0-only

from collections import OrderedDict
from collections.abc import Iterable
from contextlib import suppress
from dataclasses import dataclass
from math import ceil
from pathlib import Path
from time import monotonic, time
from typing import TYPE_CHECKING

from PIL import Image, ImageQt
from PySide6.QtCore import QObject, Signal
from PySide6.QtGui import QImage, QPixmap

from tagstudio.previews.file_renderer import ThumbnailStage, load_cover_image
from tagstudio.previews.file_version import FileVersion, file_version
from tagstudio.qt.qt_file_renderer import FileVisual, QtFileRenderer
from tagstudio.qt.utils.thumbnail_queue import discard_thumbnail_jobs

if TYPE_CHECKING:
    from tagstudio.qt.qt_driver import QtDriver


@dataclass(frozen=True)
class CardPreview:
    path: Path
    entry_id: int
    cover: str | None
    version: FileVersion | None
    size: tuple[int, int]
    ratio: float
    ignored: bool
    disconnected: bool = False


class GridPreviews(QObject):
    """Manage preview requests for the viewport and retain recently decoded results."""

    updated = Signal(object, object)
    _finished = Signal(object, float, str, bool)
    _cover_ready = Signal(object, float, QImage, object)

    MAX_JOBS = 8
    MAX_BYTES = 48 * 1024 * 1024
    MAX_IMAGES = 256
    RETRY_AFTER = 15.0

    def __init__(self, driver: QtDriver, parent: QObject) -> None:
        super().__init__(parent)
        self.driver = driver
        self.renderer = QtFileRenderer(driver.lib, driver.settings, driver.file_icons)
        self.renderer.updated.connect(self._rendered)
        self.renderer.file_icons.associations.ready.connect(self._association_ready)
        self._finished.connect(self._complete)
        self._cover_ready.connect(self._cover_rendered)
        self._engine = driver.lib.engine
        self._visible: dict[Path, CardPreview] = {}
        self.images: dict[Path, FileVisual] = {}
        self._remembered: OrderedDict[CardPreview, tuple[FileVisual, int]] = OrderedDict()
        self._memory_bytes = 0
        self.memory_hits = 0
        self._active: dict[CardPreview, float] = {}
        self._stages: dict[CardPreview, ThumbnailStage] = {}
        self._pending: dict[CardPreview, ThumbnailStage] = {}
        self._retry_at: OrderedDict[CardPreview, float] = OrderedDict()

    def clear(self) -> None:
        self._engine = self.driver.lib.engine
        self._active.clear()
        self._stages.clear()
        self._visible.clear()
        self.images.clear()
        self._pending.clear()
        self._remembered.clear()
        self._retry_at.clear()
        self.renderer.renderer.clear_failed_previews()
        self._memory_bytes = 0
        for queue in (
            self.driver.thumb_cache_queue, self.driver.thumb_shell_queue,
            self.driver.thumb_job_queue,
        ):
            discard_thumbnail_jobs(queue, keep=lambda job: (
                not isinstance(job, tuple) or job[0] != self._render
            ))

    def show(
        self, files: Iterable[tuple[Path, int, str | None]],
        size: tuple[int, int], ratio: float, *, recheck: bool,
        disconnected_ids: set[int] | frozenset[int] = frozenset(),
    ) -> None:
        if self._engine is not self.driver.lib.engine:
            self.clear()
        previous, self._visible = self._visible, {}
        settings = self.driver.file_icon_settings
        pending, self._pending = self._pending, {}
        now = monotonic()
        for path, entry_id, cover in files:
            old = previous.get(path)
            missing = entry_id in disconnected_ids
            if (
                not recheck and old is not None and old.entry_id == entry_id
                and old.cover == cover and old.size == size and old.ratio == ratio
                and old.disconnected == missing
            ):
                key = old
            else:
                key = CardPreview(
                    path, entry_id, cover, None if missing else file_version(path), size, ratio,
                    self.driver.lib.is_ignored_entry(path), missing,
                )
            self._visible[path] = key

            remembered = self._remembered.get(key)
            if remembered is not None and self._can_show_preview(key):
                self._remembered.move_to_end(key)
                if old != key:
                    self.memory_hits += 1
                self.images[path] = remembered[0]
                continue
            if old != key or path not in self.images:
                self.images[path] = self.renderer.fallback(
                    path, size, ratio, settings,
                    is_thumb=True, defer_association=True, sample=missing,
                )

            if key in self._active or now < self._retry_at.get(key, 0):
                continue
            if missing and (cover or (settings.automatic_thumbnails and self.driver.cache_manager)):
                self._pending[key] = "disk" if self.driver.thumb_threads else "all"
            elif cover or (
                key.version is not None and self.renderer.can_auto_thumbnail(path, settings)
            ):
                self._pending[key] = pending.get(
                    key, "disk" if self.driver.thumb_threads else "all"
                )
        for path in self.images.keys() - self._visible.keys():
            self.images.pop(path)
        self._schedule()

    def update_fallback(self, path: Path) -> None:
        key = self._visible.get(path)
        if key is None:
            return
        remembered = self._remembered.get(key)
        if remembered is not None and self._can_show_preview(key):
            visual = remembered[0]
        else:
            visual = self.renderer.fallback(
                path, key.size, key.ratio, self.driver.file_icon_settings,
                is_thumb=True, defer_association=True, sample=key.disconnected,
            )
        if self.images.get(path) is visual:
            return
        self.images[path] = visual
        self.updated.emit(path, visual)

    def refresh_fallbacks(self) -> None:
        for path in self._visible:
            self.update_fallback(path)

    def _association_ready(self, suffix: str) -> None:
        if self.driver.file_icon_settings.style != "windows_association":
            return
        for path in self._visible:
            if path.suffix[1:].lower() == suffix:
                self.update_fallback(path)

    def _can_show_preview(self, key: CardPreview) -> bool:
        if key.disconnected:
            return bool(key.cover) or self.driver.file_icon_settings.automatic_thumbnails
        return bool(key.cover) or self.renderer.can_auto_thumbnail(
            key.path, self.driver.file_icon_settings
        )

    def _schedule(self) -> None:
        if self.driver.preview_cache_maintenance_active:
            return
        if self._engine is not self.driver.lib.engine:
            self._pending.clear()
            return
        # Each stage admits work independently. A full generation queue cannot delay
        # newly visible disk hits. Queued misses stay in viewport order between passes.
        for stage, queue, limit in (
            ("disk", self.driver.thumb_cache_queue, self.MAX_JOBS),
            ("shell", self.driver.thumb_shell_queue, 3),
            ("generate", self.driver.thumb_job_queue, 3),
            ("all", self.driver.thumb_job_queue, self.MAX_JOBS),
        ):
            slots = limit - sum(value == stage for value in self._stages.values())
            if slots <= 0:
                continue
            for key in list(self._pending):
                if self._pending[key] != stage:
                    continue
                self._stages[key] = self._pending.pop(key)
                stamp = time()
                self._active[key] = stamp
                library = self.driver.lib
                queue.put((
                    self._render, (
                        key, stamp, library.library_dir, library.management_dir,
                        self.driver.cache_manager, self.driver.file_icon_settings,
                        self.renderer.current_theme(), stage,
                    ),
                ))
                slots -= 1
                if not slots:
                    break

    def _render(self, key, stamp, root, management, cache, settings, theme, stage) -> bool:
        def current() -> bool:
            return (
                self._active.get(key) == stamp
                and self._engine is self.driver.lib.engine
                and settings is self.driver.file_icon_settings
            )

        success = False
        try:
            if not current() or self._visible.get(key.path) != key:
                return False
            if key.cover and stage in {"all", "disk"}:
                cover = load_cover_image(root, key.cover, management_dir=management)
                if cover is not None and current():
                    side = max(1, min(1024, ceil(max(key.size) * key.ratio)))
                    image = ImageQt.ImageQt(cover.resize((side, side), Image.Resampling.LANCZOS))
                    image.setDevicePixelRatio(key.ratio)
                    self._cover_ready.emit(key, stamp, image, cover.size)
                    success = True
                    return True
            if key.disconnected:
                if cache and settings.automatic_thumbnails:
                    historical = self.renderer.renderer.read_historical_thumbnail(
                        cache, key.entry_id
                    )
                    if historical is not None and current():
                        side = max(1, min(1024, ceil(max(key.size) * key.ratio)))
                        image = ImageQt.ImageQt(
                            historical.resize((side, side), Image.Resampling.LANCZOS)
                        )
                        image.setDevicePixelRatio(key.ratio)
                        self._cover_ready.emit(key, stamp, image, None)
                        success = True
                return success
            if key.version is not None:
                success = self.renderer.automatic_preview(
                    current, cache, stamp, key.path, key.size, key.ratio, settings,
                    is_thumb=True, entry_id=key.entry_id, original_version=key.version, theme=theme,
                    stage=stage,
                )
            return success
        finally:
            with suppress(RuntimeError):
                self._finished.emit(key, stamp, stage, success)

    def _store(self, key: CardPreview, visual: FileVisual) -> None:
        pixmap = visual.pixmap
        pixels = pixmap.width() * pixmap.height()
        size = pixels * ceil(pixmap.depth() / 8)
        if key in self._remembered:
            self._memory_bytes -= self._remembered.pop(key)[1]
        self._remembered[key] = visual, size
        self._memory_bytes += size
        while (
            self._memory_bytes > self.MAX_BYTES or len(self._remembered) > self.MAX_IMAGES
        ):
            self._memory_bytes -= self._remembered.popitem(last=False)[1][1]
        if self._visible.get(key.path) == key and self._can_show_preview(key):
            self.images[key.path] = visual
            self.updated.emit(key.path, visual)

    def _rendered(self, stamp: float, image: QImage, path: Path) -> None:
        for key, active in self._active.items():
            if active == stamp and key.path == path:
                self._store(key, FileVisual(QPixmap.fromImage(image)))
                return

    def _cover_rendered(self, key, stamp, image, dimensions) -> None:
        if self._active.get(key) == stamp:
            self._store(key, FileVisual(QPixmap.fromImage(image), cover_dimensions=dimensions))

    def _complete(self, key, stamp, stage, success) -> None:
        if self._active.get(key) != stamp:
            return
        del self._active[key]
        del self._stages[key]
        if (
            not success and not key.disconnected and self._visible.get(key.path) == key
            and stage in {"disk", "shell"}
        ):
            self._pending[key] = "shell" if stage == "disk" else "generate"
        elif not success and self._visible.get(key.path) == key:
            self._retry_at[key] = monotonic() + self.RETRY_AFTER
            self._retry_at.move_to_end(key)
            if len(self._retry_at) > self.MAX_IMAGES:
                self._retry_at.popitem(last=False)
        self._schedule()
