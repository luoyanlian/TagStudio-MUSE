# SPDX-FileCopyrightText: (c) TagStudio Contributors
# SPDX-License-Identifier: GPL-3.0-only


import math
import time
from collections.abc import Callable
from contextlib import suppress
from enum import Enum, auto
from pathlib import Path
from typing import TYPE_CHECKING, override

import structlog
from PIL import ImageQt
from PySide6.QtCore import (
    QBuffer,
    QByteArray,
    QEvent,
    QObject,
    QPoint,
    QSize,
    Qt,
    QThreadPool,
    QTimer,
    Signal,
)
from PySide6.QtGui import (
    QAction,
    QCloseEvent,
    QContextMenuEvent,
    QImage,
    QMouseEvent,
    QMovie,
    QPixmap,
    QResizeEvent,
)
from PySide6.QtWidgets import QApplication, QHBoxLayout, QLabel, QMenu, QStackedLayout, QWidget
from shiboken6 import isValid

from tagstudio.core.library.alchemy.library import Library
from tagstudio.i18n.platform_strings import open_file_str, trash_term
from tagstudio.i18n.translations import Translations
from tagstudio.qt.app_settings import PreviewClickAction
from tagstudio.qt.mixed.file_attributes import FileAttributeData
from tagstudio.qt.mixed.media_player import MediaPlayer
from tagstudio.qt.qt_file_renderer import FileVisual, QtFileRenderer, file_version
from tagstudio.qt.utils.custom_runnable import CustomRunnable
from tagstudio.qt.views.styles.rounded_pixmap_style import RoundedPixmapStyle
from tagstudio.qt.views.thumb_button import StaticPreviewButton

if TYPE_CHECKING:
    from tagstudio.qt.qt_driver import QtDriver

logger = structlog.get_logger(__name__)


THUMB_SIZE_FACTOR = 2
PREFERRED_PREVIEW_SIZE = QSize(266, 266)
MINIMUM_PREVIEW_HEIGHT = 160


class PreviewType(Enum):
    """Enum for which of the Inspector's stacked pages should be shown for a file."""

    ANIMATED = auto()
    AUDIO = auto()
    STATIC_MEDIA = auto()
    IMAGE = auto()
    TEXT = auto()
    VIDEO = auto()


# TODO: Use newer MVC style guidelines
class PreviewThumbView(QWidget):
    """The Preview Panel Widget."""

    check_ffmpeg = Signal(bool)
    stats_updated = Signal(Path, FileAttributeData)
    media_error = Signal()

    __img_button_size: tuple[int, int]
    __image_ratio: float

    _current_file: Path | None
    __should_render_on_resize: bool
    __rendered_res: tuple[int, int]
    __rendered_ratio: float

    def __init__(self, library: Library, driver: QtDriver) -> None:
        super().__init__()
        self._driver = driver

        self.__img_button_size = (PREFERRED_PREVIEW_SIZE.width(), PREFERRED_PREVIEW_SIZE.height())
        self.__image_ratio = 1.0

        self.__should_render_on_resize = False
        self.__render_request = 0.0
        self.__accept_render: Callable[[], bool] | None = None
        self.__resolved_preview = False
        self._disconnected = False
        self._cover_filename: str | None = None

        self.__image_layout = QStackedLayout(self)
        self.__image_layout.setAlignment(Qt.AlignmentFlag.AlignCenter)
        self.__image_layout.setStackingMode(QStackedLayout.StackingMode.StackAll)
        self.__image_layout.setContentsMargins(0, 0, 0, 0)

        open_file_action = QAction(Translations["file.open_file"], self)
        open_file_action.triggered.connect(self._open_file_action_callback)
        open_explorer_action = QAction(open_file_str(), self)
        open_explorer_action.triggered.connect(self._open_explorer_action_callback)
        delete_action = QAction(
            Translations.format("trash.context.singular", trash_term=trash_term()),
            self,
        )
        delete_action.triggered.connect(self._delete_action_callback)

        self.__button_wrapper = StaticPreviewButton(driver.settings)
        self.__button_wrapper.setObjectName("file_static_preview")
        self.__button_wrapper.setMinimumSize(*self.__img_button_size)
        self.__button_wrapper.setFlat(True)
        self.__button_wrapper.setContextMenuPolicy(Qt.ContextMenuPolicy.ActionsContextMenu)
        self.__button_wrapper.addAction(open_file_action)
        self.__button_wrapper.addAction(open_explorer_action)
        self.__button_wrapper.addAction(delete_action)
        self.__button_wrapper.clicked.connect(self.__static_preview_clicked)

        # In testing, it didn't seem possible to center the widgets directly
        # on the QStackedLayout. Adding sublayouts allows us to center the widgets.
        self.__preview_img_page = QWidget()
        self.__stacked_page_setup(self.__preview_img_page, self.__button_wrapper)

        self.__preview_gif = QLabel()
        gif_style = RoundedPixmapStyle(radius=8)
        gif_style.setParent(self.__preview_gif)
        self.__preview_gif.setStyle(gif_style)
        self.__preview_gif.setMinimumSize(*self.__img_button_size)
        self.__preview_gif.setContextMenuPolicy(Qt.ContextMenuPolicy.ActionsContextMenu)
        self.__preview_gif.setCursor(Qt.CursorShape.ArrowCursor)
        self.__preview_gif.addAction(open_file_action)
        self.__preview_gif.addAction(open_explorer_action)
        self.__preview_gif.addAction(delete_action)
        self.__gif_buffer: QBuffer = QBuffer()

        self.__preview_gif_page = QWidget()
        self.__stacked_page_setup(self.__preview_gif_page, self.__preview_gif)

        self.__media_player: MediaPlayer | None = None
        self._autoplay_on_selection: bool | None = None
        self.__media_actions = (open_file_action, open_explorer_action, delete_action)
        self.__media_player_page = QWidget()
        self._context_timer = QTimer(self)
        self._context_timer.setSingleShot(True)
        self._context_timer.timeout.connect(self._show_preview_context_menu)
        self._pending_context: tuple[QWidget, QPoint, Path] | None = None
        self._context_press: QWidget | None = None
        self.__button_wrapper.installEventFilter(self)
        self.__preview_gif.installEventFilter(self)

        self.__thumb_renderer = QtFileRenderer(driver.lib, driver.settings, driver.file_icons)
        self.__thumb_renderer.updated.connect(self.__thumb_renderer_updated_callback)
        driver.file_icons.associations.ready.connect(self.__association_ready)

        self.__image_layout.addWidget(self.__preview_img_page)
        self.__image_layout.addWidget(self.__preview_gif_page)
        self.__image_layout.addWidget(self.__media_player_page)

        self.setMinimumSize(PREFERRED_PREVIEW_SIZE.width(), MINIMUM_PREVIEW_HEIGHT)

        self.hide_preview()

    @override
    def sizeHint(self) -> QSize:
        return super().sizeHint().expandedTo(PREFERRED_PREVIEW_SIZE)

    def _open_file_action_callback(self):
        raise NotImplementedError

    def _open_explorer_action_callback(self):
        raise NotImplementedError

    def _delete_action_callback(self):
        raise NotImplementedError

    def _button_wrapper_callback(self):
        raise NotImplementedError

    def _preview_right_double_click(self):
        raise NotImplementedError

    @override
    def eventFilter(self, watched: QObject, event: QEvent) -> bool:
        player = self.__media_player
        if watched is self.__button_wrapper:
            target: QWidget = self.__button_wrapper
        elif watched is self.__preview_gif:
            target = self.__preview_gif
        elif player is not None and watched in (player, player.viewport()):
            target = player
        else:
            return super().eventFilter(watched, event)
        if isinstance(event, QContextMenuEvent):
            return event.reason() == QContextMenuEvent.Reason.Mouse
        if not isinstance(event, QMouseEvent) or event.button() != Qt.MouseButton.RightButton:
            return super().eventFilter(watched, event)
        kind = event.type()
        if kind == QEvent.Type.MouseButtonPress:
            self._context_press = target
        elif kind == QEvent.Type.MouseButtonDblClick:
            self._context_press = None
            self._context_timer.stop()
            self._pending_context = None
            in_media_controls = (
                player is not None
                and target is player
                and player.controls.isVisible()
                and event.position().y() >= player.height() - player.controls.height()
            )
            if self._current_file is not None and not in_media_controls:
                self._preview_right_double_click()
        elif kind == QEvent.Type.MouseButtonRelease:
            if self._context_press is target and self._current_file is not None:
                self._pending_context = (
                    target,
                    event.globalPosition().toPoint(),
                    self._current_file,
                )
                self._context_timer.start(QApplication.styleHints().mouseDoubleClickInterval())
            self._context_press = None
        else:
            return super().eventFilter(watched, event)
        return True

    def _show_preview_context_menu(self) -> None:
        pending, self._pending_context = self._pending_context, None
        if pending is None:
            return
        target, position, path = pending
        if path == self._current_file and target.isVisible():
            menu = QMenu(target)
            menu.addActions(target.actions())
            menu.aboutToHide.connect(menu.deleteLater)
            menu.popup(position)

    def __static_preview_clicked(self) -> None:
        if (
            self.__image_layout.currentWidget() == self.__preview_img_page
            and self._driver.settings.preview_click_action == PreviewClickAction.REVEAL
        ):
            self._button_wrapper_callback()

    def __media_player_video_changed_callback(self, video: bool) -> None:
        self.__update_image_size((self.size().width(), self.size().height()))

    def __thumb_renderer_updated_callback(
        self, timestamp: float, image: QImage, path: Path
    ) -> None:
        if (
            timestamp != self.__render_request
            or path != self._current_file
            or self.__accept_render is None
            or not self.__accept_render()
        ):
            return
        pixmap = QPixmap.fromImage(image)
        self.__resolved_preview = True
        self.__apply_static_image(pixmap)
        if self.__media_player is not None:
            self.__media_player.set_video_poster(pixmap)

    def __apply_static_image(self, image: QPixmap) -> None:
        self.__button_wrapper.setIcon(image)
        self.__image_ratio = image.width() / image.height() if image.height() else 1.0
        self.__update_image_size((self.size().width(), self.size().height()))

    def __stacked_page_setup(self, page: QWidget, widget: QWidget) -> None:
        layout = QHBoxLayout(page)
        layout.addWidget(widget)
        layout.setAlignment(widget, Qt.AlignmentFlag.AlignCenter)
        layout.setContentsMargins(0, 0, 0, 0)
        widget.setCursor(Qt.CursorShape.PointingHandCursor)
        page.setLayout(layout)

    def __update_image_size(self, size: tuple[int, int]) -> None:
        adj_width: float = size[0]
        adj_height: float = size[1]
        # Landscape
        if self.__image_ratio > 1:
            adj_height = size[0] * (1 / self.__image_ratio)
        # Portrait
        elif self.__image_ratio <= 1:
            adj_width = size[1] * self.__image_ratio

        if adj_width > size[0]:
            adj_height = adj_height * (size[0] / adj_width)
            adj_width = size[0]
        elif adj_height > size[1]:
            adj_width = adj_width * (size[1] / adj_height)
            adj_height = size[1]

        adj_size = QSize(int(adj_width), int(adj_height))

        self.__img_button_size = (int(adj_width), int(adj_height))
        self.__button_wrapper.setFixedSize(adj_size)
        self.__button_wrapper.setIconSize(adj_size)
        self.__preview_gif.setMaximumSize(adj_size)
        self.__preview_gif.setMinimumSize(adj_size)

        if self.__media_player is not None:
            self.__media_player.setFixedSize(adj_size)
        m = self.__preview_gif.movie()
        if m:
            m.setScaledSize(adj_size)

    def __switch_preview(self, preview: PreviewType | None) -> None:
        if preview in [PreviewType.AUDIO, PreviewType.VIDEO, PreviewType.STATIC_MEDIA]:
            self.media_player.show()
            self.__image_layout.setCurrentWidget(self.__media_player_page)
            self.check_ffmpeg.emit(preview == PreviewType.AUDIO)
        else:
            if self.__media_player is not None:
                self.__media_player.stop()
                self.__media_player.set_video_poster(None)
                self.__media_player.hide()
            self.check_ffmpeg.emit(False)  # noqa: FBT003

        if preview in [PreviewType.IMAGE, PreviewType.AUDIO, PreviewType.STATIC_MEDIA]:
            self.__button_wrapper.show()
            self.__image_layout.setCurrentWidget(
                self.__preview_img_page
                if preview == PreviewType.IMAGE
                else self.__media_player_page
            )
        else:
            self.__button_wrapper.hide()

        if preview == PreviewType.ANIMATED:
            self.__preview_gif.show()
            self.__image_layout.setCurrentWidget(self.__preview_gif_page)
        else:
            if self.__preview_gif.movie():
                self.__preview_gif.movie().stop()
                self.__gif_buffer.close()
            self.__preview_gif.hide()

    def __render_thumb(self, filepath: Path, *, schedule: bool = True) -> FileVisual:
        self.__should_render_on_resize = True
        self.__rendered_res = (
            math.ceil(self.__img_button_size[0] * THUMB_SIZE_FACTOR),
            math.ceil(self.__img_button_size[1] * THUMB_SIZE_FACTOR),
        )
        self.__render_request = time.monotonic()
        self.__accept_render = None
        self.__rendered_ratio = self.devicePixelRatioF()
        visual = self.__thumb_renderer.fallback(
            filepath,
            self.__rendered_res,
            self.__rendered_ratio,
            self._driver.file_icon_settings,
            cover_filename=self._cover_filename,
            defer_association=True,
            sample=self._disconnected,
        )
        self.__resolved_preview = visual.cover_dimensions is not None
        self.__apply_static_image(visual.pixmap)
        if schedule and not self._disconnected and visual.cover_dimensions is None:
            self._schedule_static_preview(filepath)
        return visual

    def _set_disconnected(self, *, disconnected: bool) -> None:
        self._disconnected = disconnected
        for action in self.__media_actions:
            action.setEnabled(not disconnected)

    def _schedule_disconnected_cache(self, entry_id: int, filepath: Path) -> None:
        cache = self._driver.cache_manager
        if cache is None or not self._driver.file_icon_settings.automatic_thumbnails:
            return
        request = self.__render_request
        ratio = self.__rendered_ratio

        def current() -> bool:
            return (
                isValid(self)
                and self._disconnected
                and self.__render_request == request
                and self._current_file == filepath
                and self._driver.cache_manager is cache
                and self._driver.file_icon_settings.automatic_thumbnails
            )

        self.__accept_render = current

        def read() -> None:
            if not current():
                return
            cached = self.__thumb_renderer.renderer.read_historical_thumbnail(cache, entry_id)
            if cached is not None and current():
                image = ImageQt.ImageQt(cached)
                image.setDevicePixelRatio(ratio)
                with suppress(RuntimeError):
                    self.__thumb_renderer.updated.emit(request, image, filepath)

        QThreadPool.globalInstance().start(CustomRunnable(read))

    def __association_ready(self, suffix: str) -> None:
        filepath = self._current_file
        if (
            filepath is not None
            and filepath.suffix[1:].lower() == suffix
            and self._driver.file_icon_settings.style == "windows_association"
        ):
            self.refresh_interface_theme()

    def refresh_interface_theme(self) -> None:
        filepath = getattr(self, "_current_file", None)
        if filepath is None or self.__resolved_preview:
            return
        visual = self.__thumb_renderer.fallback(
            filepath,
            self.__rendered_res,
            self.__rendered_ratio,
            self._driver.file_icon_settings,
            defer_association=True,
            sample=self._disconnected,
        )
        self.__apply_static_image(visual.pixmap)

    def _schedule_static_preview(self, filepath: Path) -> None:
        self.__thumb_renderer.renderer.lib = self._driver.lib
        settings = self._driver.file_icon_settings
        if not self.__thumb_renderer.can_auto_thumbnail(filepath, settings, is_thumb=False):
            return
        version = file_version(filepath)
        if version is None:
            return
        library = self._driver.lib.engine
        request = self.__render_request

        def current() -> bool:
            return (
                isValid(self)
                and self.__render_request == request
                and self._current_file == filepath
                and self._driver.file_icon_settings is settings
                and self._driver.lib.engine is library
                and file_version(filepath) == version
                and self.__thumb_renderer.can_auto_thumbnail(filepath, settings, is_thumb=False)
            )

        self.__accept_render = current
        size, ratio = self.__rendered_res, self.__rendered_ratio
        theme = self.__thumb_renderer.current_theme()

        def render() -> None:
            self.__thumb_renderer.automatic_preview(
                current,
                None,
                request,
                filepath,
                size,
                ratio,
                settings,
                is_thumb=False,
                original_version=version,
                theme=theme,
            )

        QThreadPool.globalInstance().start(CustomRunnable(render))

    def __update_media_player(self, filepath: Path) -> None:
        """Display either audio or video."""
        if not self.media_player.play(filepath, autoplay=self._autoplay_on_selection):
            self._show_static_preview()

    def _display_video(self, filepath: Path, size: QSize | None) -> FileAttributeData:
        self.__should_render_on_resize = False

        self.__switch_preview(PreviewType.VIDEO)
        self.__update_media_player(filepath)
        stats = FileAttributeData()

        if size is not None:
            stats.width = size.width()
            stats.height = size.height()

            self.__image_ratio = stats.width / stats.height
            self.resizeEvent(
                QResizeEvent(
                    QSize(stats.width, stats.height),
                    QSize(stats.width, stats.height),
                )
            )

        return stats

    def _display_static_media(self, filepath: Path, duration: float | None) -> None:
        self.__switch_preview(PreviewType.STATIC_MEDIA)
        if not self.media_player.play(
            filepath, static_preview=True, duration=duration, autoplay=self._autoplay_on_selection
        ):
            self._show_static_preview()

    def _display_audio(self, filepath: Path) -> FileAttributeData:
        self.__switch_preview(PreviewType.AUDIO)
        self.__update_media_player(filepath)
        return FileAttributeData()

    def _display_gif(self, gif_data: bytes, size: tuple[int, int]) -> FileAttributeData | None:
        """Update the animated preview when the image has multiple frames."""
        # Ensure that any movie and buffer from previous animations are cleared.
        if self.__preview_gif.movie():
            self.__preview_gif.movie().stop()
            self.__gif_buffer.close()

        self.__gif_buffer.setData(gif_data)
        movie = QMovie(self.__gif_buffer, QByteArray())
        if movie.frameCount() <= 1:
            return None

        self.__preview_gif.setMovie(movie)
        self.__should_render_on_resize = False
        width, height = size
        self.__image_ratio = width / height
        self.__switch_preview(PreviewType.ANIMATED)
        self.resizeEvent(
            QResizeEvent(
                QSize(width, height),
                QSize(width, height),
            )
        )
        movie.start()

        return FileAttributeData(width=width, height=height, duration=movie.frameCount() // 60)

    def _display_image(self, filepath: Path, *, schedule: bool = True) -> FileVisual:
        self._show_static_preview()
        return self.__render_thumb(filepath, schedule=schedule)

    def _show_static_preview(self) -> None:
        self.__switch_preview(PreviewType.IMAGE)

    def hide_preview(self) -> None:
        """Completely hide the file preview."""
        self.__switch_preview(None)
        self._current_file = None
        self._autoplay_on_selection = None
        self._cover_filename = None
        self.__render_request = 0.0
        self.__accept_render = None
        self.__should_render_on_resize = False
        self.__resolved_preview = False
        self._set_disconnected(disconnected=False)

    @override
    def closeEvent(self, event: QCloseEvent) -> None:
        self.hide_preview()
        super().closeEvent(event)

    @override
    def resizeEvent(self, event: QResizeEvent) -> None:
        self.__update_image_size((self.size().width(), self.size().height()))

        if (
            self._current_file is not None
            and not self._disconnected
            and self.__should_render_on_resize
            and (
                self.__rendered_res < self.__img_button_size
                or self.__rendered_ratio != self.devicePixelRatioF()
            )
        ):
            self.__render_thumb(self._current_file)

        return super().resizeEvent(event)

    @property
    def media_player(self) -> MediaPlayer:
        if self.__media_player is None:
            player = MediaPlayer(self._driver)
            self.__media_player = player
            player.installEventFilter(self)
            player.viewport().installEventFilter(self)
            player.addActions(self.__media_actions)
            player.player.hasVideoChanged.connect(self.__media_player_video_changed_callback)
            player.player.errorOccurred.connect(lambda *_: self.media_error.emit())
            player.unsupported_media.connect(self.media_error)
            player_style = RoundedPixmapStyle(radius=8)
            player_style.setParent(player)
            player.setStyle(player_style)
            player.setFixedSize(*self.__img_button_size)
            self.__stacked_page_setup(self.__media_player_page, player)
        return self.__media_player

    def has_media_selection(self) -> bool:
        """Include media whose metadata or source is still loading."""
        return self._autoplay_on_selection is not None

    def sync_autoplay_action(self) -> None:
        """Reflect a settings change without constructing the lazy player."""
        if self.__media_player is not None:
            self.__media_player.autoplay.setChecked(self._driver.settings.autoplay)

    def stop_media(self) -> None:
        if self.__media_player is not None:
            self.__media_player.stop()

    @property
    def current_file(self) -> Path | None:
        return self._current_file
