# SPDX-FileCopyrightText: (c) TagStudio Contributors
# SPDX-License-Identifier: GPL-3.0-only


import io
from collections.abc import Callable
from contextlib import suppress
from pathlib import Path
from typing import TYPE_CHECKING, override

import cv2
import rawpy
import structlog
from PIL import Image, UnidentifiedImageError
from PIL.Image import DecompressionBombError
from PySide6.QtCore import QSize, QThreadPool, Signal
from rawpy import LibRawFileUnsupportedError, LibRawIOError  # pyright: ignore
from shiboken6 import isValid

from tagstudio.core.library.alchemy.library import Library
from tagstudio.core.media_formats import MediaKind, media_kind_hint
from tagstudio.core.media_types import MediaTypes
from tagstudio.core.query_lang.file_groups import SEARCH
from tagstudio.previews.media_metadata import read_media_metadata
from tagstudio.previews.renderers.video import video_preview_frame
from tagstudio.previews.windows_media import is_offline_file
from tagstudio.qt.app_settings import GridDoubleClickAction
from tagstudio.qt.mixed.file_attributes import FileAttributeData
from tagstudio.qt.qt_file_renderer import file_version
from tagstudio.qt.utils.custom_runnable import CustomRunnable
from tagstudio.qt.utils.file_opener import open_file, show_file_action_error
from tagstudio.qt.views.preview_thumb_view import PreviewThumbView

if TYPE_CHECKING:
    from tagstudio.qt.qt_driver import QtDriver

logger = structlog.get_logger(__name__)
Image.MAX_IMAGE_PIXELS = None


# TODO: Use newer MVC style guidelines
class PreviewThumb(PreviewThumbView):
    _details_ready = Signal(object, Path, object, object)

    def __init__(self, library: Library, driver: QtDriver):
        super().__init__(library, driver)

        self.__driver: QtDriver = driver
        self._details_request = object()
        self._details_ready.connect(self._apply_preview_details)
        self.media_error.connect(self._on_media_error)

    def __get_image_stats(self, filepath: Path) -> FileAttributeData:
        """Get width and height of an image as dict."""
        stats = FileAttributeData()
        ext = filepath.suffix.lower()

        if filepath.is_dir():
            pass
        elif MediaTypes.contains("image.raster.raw", ext, SEARCH):
            try:
                with rawpy.imread(str(filepath)) as raw:
                    rgb = raw.postprocess()
                    image = Image.new("L", (rgb.shape[1], rgb.shape[0]), color="black")
                    stats.width = image.width
                    stats.height = image.height
            except (
                LibRawIOError,
                LibRawFileUnsupportedError,
                FileNotFoundError,
            ):
                pass
        elif MediaTypes.contains("image.raster", ext, SEARCH):
            try:
                with Image.open(filepath) as image:
                    stats.width = image.width
                    stats.height = image.height
            except (
                DecompressionBombError,
                OSError,
                NotImplementedError,
                UnidentifiedImageError,
            ) as e:
                logger.error("[PreviewThumb] Could not get image stats", filepath=filepath, error=e)
        elif MediaTypes.contains("image.vector", ext, SEARCH):
            pass  # TODO

        return stats

    def __get_gif_data(self, filepath: Path) -> tuple[bytes, tuple[int, int]] | None:
        """Loads an animated image and returns gif data and size, if successful."""
        ext = filepath.suffix.lower()

        try:
            image: Image.Image = Image.open(filepath)

            if ext == ".apng":
                image_bytes_io = io.BytesIO()
                image.save(
                    image_bytes_io,
                    "GIF",
                    lossless=True,
                    save_all=True,
                    loop=0,
                    disposal=2,
                )
                image.close()
                image_bytes_io.seek(0)
                return (image_bytes_io.read(), (image.width, image.height))
            else:
                image.close()
                with open(filepath, "rb") as f:
                    return (f.read(), (image.width, image.height))

        except (UnidentifiedImageError, FileNotFoundError) as e:
            logger.error("[PreviewThumb] Could not load animated image", filepath=filepath, error=e)
            return None

    def display_file(self, filepath: Path, cover_filename: str | None = None) -> FileAttributeData:
        """Render a single file preview."""
        self._set_disconnected(disconnected=False)
        self._current_file = filepath
        self._cover_filename = cover_filename
        request = self._details_request = object()
        initial = self._display_image(filepath, schedule=False)
        initial_stats = FileAttributeData()
        if initial.cover_dimensions is not None:
            initial_stats = FileAttributeData(
                width=initial.cover_dimensions[0], height=initial.cover_dimensions[1]
            )
        settings = self._driver.file_icon_settings
        automatic = settings.automatic_thumbnails
        can_preview = automatic and initial.cover_dimensions is None
        hint = media_kind_hint(filepath)
        self._autoplay_on_selection = self._driver.settings.autoplay if hint is not None else None
        if not can_preview and hint is None:
            return initial_stats

        if can_preview:
            self._schedule_static_preview(filepath)
        version = file_version(filepath)
        library = self._driver.lib.engine
        if version is None:
            return initial_stats

        def current() -> bool:
            return (
                isValid(self)
                and request is self._details_request
                and self._current_file == filepath
                and self._driver.file_icon_settings is settings
                and settings.automatic_thumbnails == automatic
                and self._driver.lib.engine is library
                and file_version(filepath) == version
            )

        def prepare() -> None:
            if not current() or is_offline_file(filepath):
                return
            suffix = filepath.suffix.lower()
            try:
                if hint is not None:
                    metadata = read_media_metadata(filepath, version)
                    dimensions = initial.cover_dimensions or metadata.video_size
                    media_kind = metadata.kind
                    if (
                        can_preview
                        and dimensions is None
                        and hint is MediaKind.VIDEO
                        and (
                            frame := video_preview_frame(
                                filepath,
                                version,
                                acceleration=self._driver.settings.video_thumbnail_acceleration,
                            )
                        )
                    ):
                        dimensions = frame.source_size
                        media_kind = MediaKind.VIDEO
                    mode = "stats"
                    if media_kind is not None:
                        mode = media_kind.value if can_preview else "static_media"
                    result = (
                        mode,
                        FileAttributeData(
                            width=dimensions[0] if dimensions is not None else None,
                            height=dimensions[1] if dimensions is not None else None,
                            duration=metadata.duration,
                            media=metadata,
                        ),
                    )
                elif MediaTypes.contains("image.animated", suffix, SEARCH):
                    result = ("animated", self.__get_gif_data(filepath))
                else:
                    result = ("stats", self.__get_image_stats(filepath))
            except (OSError, ValueError, cv2.error) as error:
                logger.debug("Could not prepare media preview", filepath=filepath, error=error)
                return
            if current():
                # The inspector can be destroyed between the check and the queued signal.
                with suppress(RuntimeError):
                    self._details_ready.emit(current, filepath, *result)

        QThreadPool.globalInstance().start(CustomRunnable(prepare))
        return initial_stats

    def display_disconnected(
        self, entry_id: int, filepath: Path, cover: str | None
    ) -> FileAttributeData:
        self.stop_media()
        self._autoplay_on_selection = None
        self._details_request = object()
        self._set_disconnected(disconnected=True)
        self._current_file = filepath
        self._cover_filename = cover
        visual = self._display_image(filepath, schedule=False)
        if visual.cover_dimensions:
            width, height = visual.cover_dimensions
            return FileAttributeData(width=width, height=height)
        self._schedule_disconnected_cache(entry_id, filepath)
        return FileAttributeData()

    def _apply_preview_details(
        self,
        current: Callable[[], bool],
        filepath: Path,
        kind: str,
        payload: tuple[bytes, tuple[int, int]] | FileAttributeData | None,
    ) -> None:
        if not current():
            return
        if isinstance(payload, tuple):
            data, (width, height) = payload
            stats = self._display_gif(data, (width, height)) or FileAttributeData(
                width=width, height=height
            )
        elif isinstance(payload, FileAttributeData):
            stats = payload
            if kind == "audio":
                self._display_audio(filepath)
            elif kind == "video":
                size = QSize(stats.width, stats.height) if stats.width and stats.height else None
                self._display_video(filepath, size)
            elif kind == "static_media":
                self._display_static_media(filepath, stats.duration)
        else:
            return
        self.stats_updated.emit(filepath, stats)

    def _on_media_error(self) -> None:
        filepath = self.media_player.filepath
        if filepath is not None and filepath == self._current_file:
            self._show_static_preview()

    @override
    def _open_file_action_callback(self):
        if self._current_file and not self._disconnected:
            open_file(
                self._current_file,
                windows_start_command=self.__driver.settings.windows_start_command,
            )

    @override
    def _open_explorer_action_callback(self):
        if self._current_file and not self._disconnected:
            open_file(self._current_file, file_manager=True)

    @override
    def _delete_action_callback(self):
        if self._current_file and not self._disconnected:
            self.__driver.delete_files_callback(self._current_file)

    @override
    def _button_wrapper_callback(self):
        if self._current_file and not self._disconnected:
            open_file(self._current_file, file_manager=True, require_file=True)

    @override
    def _preview_right_double_click(self) -> None:
        if self._current_file is None or self._disconnected:
            return
        if self.__driver.settings.preview_right_double_click_action is GridDoubleClickAction.REVEAL:
            opened = open_file(self._current_file, file_manager=True, require_file=True)
        else:
            opened = open_file(
                self._current_file,
                windows_start_command=self.__driver.settings.windows_start_command,
                require_file=True,
            )
        if opened is False:
            show_file_action_error(self)
