# SPDX-FileCopyrightText: (c) TagStudio Contributors
# SPDX-License-Identifier: GPL-3.0-only

from collections.abc import Callable
from dataclasses import dataclass
from math import ceil
from pathlib import Path

from PIL import Image, ImageDraw, ImageQt
from PySide6.QtCore import QObject, Signal
from PySide6.QtGui import QGuiApplication, QImage, QPixmap, Qt

from tagstudio.core.library.alchemy.library import Library
from tagstudio.previews.file_renderer import FileRenderer, ThumbnailStage, load_cover_image
from tagstudio.previews.file_version import FileVersion
from tagstudio.previews.file_version import file_version as file_version
from tagstudio.previews.media_metadata import display_media_kind
from tagstudio.qt.app_settings import AppSettings, Theme
from tagstudio.qt.cache_manager import CacheManager
from tagstudio.qt.file_icon_renderer import FileIconRenderer
from tagstudio.qt.file_icon_settings import FileIconSettings


@dataclass(frozen=True)
class FileVisual:
    pixmap: QPixmap
    suppress_badge: bool = False
    cover_dimensions: tuple[int, int] | None = None


def _qimage(image: Image.Image, ratio: float) -> QImage:
    converted = ImageQt.ImageQt(image.convert("RGBA"))
    converted.setDevicePixelRatio(ratio)
    return converted


def _generic_icon(side: int) -> Image.Image:
    image = Image.new("RGBA", (side, side))
    draw = ImageDraw.Draw(image)
    draw.rounded_rectangle(
        (side * 0.22, side * 0.14, side * 0.78, side * 0.86),
        radius=side * 0.08,
        fill="#b4b5bf",
    )
    for y in (0.38, 0.49, 0.60):
        draw.line((side * 0.36, side * y, side * 0.64, side * y), "#ffffff", max(1, side // 31))
    return image


class QtFileRenderer(QObject):
    """Resolve a shared fallback and, when eligible, deliver generated content from a worker."""

    updated = Signal(float, QImage, Path)

    def __init__(
        self, library: Library, settings: AppSettings, file_icons: FileIconRenderer
    ) -> None:
        super().__init__()
        self.renderer = FileRenderer(library, settings)
        self.file_icons = file_icons

    @staticmethod
    def current_theme() -> Theme:
        return (
            Theme.DARK
            if QGuiApplication.styleHints().colorScheme() is Qt.ColorScheme.Dark
            else Theme.LIGHT
        )

    def fallback(
        self,
        filepath: Path,
        size: tuple[int, int],
        ratio: float,
        settings: FileIconSettings,
        *,
        cover_filename: str | None = None,
        pending: dict[str, bytes] | None = None,
        sample: bool = False,
        is_thumb: bool = False,
        defer_association: bool = False,
    ) -> FileVisual:
        logical_size = max(size)
        side = max(1, min(1024, ceil(logical_size * ratio)))
        cover = load_cover_image(
            self.renderer.lib.library_dir,
            cover_filename,
            management_dir=self.renderer.lib.management_dir,
        )
        if cover is not None:
            scaled = cover.resize((side, side), Image.Resampling.LANCZOS)
            return FileVisual(
                QPixmap.fromImage(_qimage(scaled, ratio)), cover_dimensions=cover.size
            )
        pixmap = self.file_icons.icon(
            filepath.name,
            round(side / ratio),
            ratio,
            settings,
            pending,
            media_kind=display_media_kind(filepath),
            defer_association=defer_association,
        )
        hidden = is_thumb and self.renderer.lib.is_ignored_entry(filepath)
        if not pixmap.isNull():
            if hidden:
                pil = self.renderer.ignored_overlay(ImageQt.fromqimage(pixmap.toImage()))
                pixmap = QPixmap.fromImage(_qimage(pil, ratio))
            return FileVisual(pixmap, suppress_badge=True)
        try:
            icon = self.renderer.default_icon(
                filepath, side, self.current_theme(), check_file=not sample
            )
        except OSError, AttributeError, AssertionError:
            icon = _generic_icon(side)
        if hidden:
            icon = self.renderer.ignored_overlay(icon)
        return FileVisual(QPixmap.fromImage(_qimage(icon, ratio)))

    def can_auto_thumbnail(
        self, path: Path, settings: FileIconSettings, *, is_thumb: bool = True
    ) -> bool:
        return settings.automatic_thumbnails and self.renderer.can_auto_thumbnail(
            path, is_thumb=is_thumb
        )

    def automatic_preview(
        self,
        current: Callable[[], bool],
        cache: CacheManager | None,
        timestamp: float,
        filepath: Path,
        size: tuple[int, int],
        pixel_ratio: float,
        settings: FileIconSettings,
        is_thumb: bool,
        entry_id: int | None = None,
        original_version: FileVersion | None = None,
        theme: Theme | None = None,
        stage: ThumbnailStage = "all",
    ) -> bool:
        if not current() or not self.can_auto_thumbnail(filepath, settings, is_thumb=is_thumb):
            return False
        version = original_version if original_version is not None else file_version(filepath)
        if version is None:
            return False

        image = self.renderer.render_automatic_thumbnail(
            cache,
            timestamp,
            filepath,
            size,
            pixel_ratio,
            theme or Theme.DARK,
            is_thumb=is_thumb,
            entry_id=entry_id,
            current=current,
            source_version=version,
            stage=stage,
        )
        if image is None or not current() or version != file_version(filepath):
            return False
        if is_thumb and self.renderer.lib.is_ignored_entry(filepath):
            image = self.renderer.ignored_overlay(image)
        self.updated.emit(timestamp, _qimage(image, pixel_ratio), filepath)
        return True
