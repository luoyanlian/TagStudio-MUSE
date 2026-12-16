# SPDX-FileCopyrightText: (c) TagStudio Contributors
# SPDX-License-Identifier: GPL-3.0-only


import typing
from pathlib import Path
from time import gmtime
from typing import override

import structlog
from PIL import Image, ImageDraw, ImageQt
from PySide6.QtCore import (
    QEvent,
    QFile,
    QIODevice,
    QObject,
    QPointF,
    QRectF,
    QSize,
    Qt,
    QUrl,
    QVariantAnimation,
    Signal,
)
from PySide6.QtGui import (
    QAction,
    QBitmap,
    QBrush,
    QColor,
    QLinearGradient,
    QMouseEvent,
    QPainter,
    QPen,
    QPixmap,
    QRegion,
    QResizeEvent,
)
from PySide6.QtMultimedia import (
    QAudioOutput,
    QMediaDevices,
    QMediaFormat,
    QMediaMetaData,
    QMediaPlayer,
)
from PySide6.QtMultimediaWidgets import QGraphicsVideoItem
from PySide6.QtWidgets import (
    QGraphicsScene,
    QGraphicsView,
    QHBoxLayout,
    QLabel,
    QSizePolicy,
    QSlider,
    QStyleOptionGraphicsItem,
    QToolButton,
    QVBoxLayout,
    QWidget,
)

from tagstudio.i18n.translations import Translations
from tagstudio.previews.media_metadata import cached_media_metadata
from tagstudio.previews.renderers.video import set_playback_active
from tagstudio.qt.controllers.clickable_slider import ClickableSlider
from tagstudio.qt.views.styles.color_overlay import light_overlay

if typing.TYPE_CHECKING:
    from tagstudio.qt.qt_driver import QtDriver

logger = structlog.get_logger(__name__)


# TODO: Split to use MVC guidelines.
class MediaPlayer(QGraphicsView):
    """A basic media player widget.

    Gives a basic control set to manage media playback.
    """

    video_preview: VideoPreview | None = None
    unsupported_media = Signal()

    def __init__(self, driver: QtDriver) -> None:
        super().__init__()
        self.driver = driver
        self.play_icon = QPixmap.fromImage(
            ImageQt.ImageQt(light_overlay(self.driver.rm.bxs_right_arrow, use_alpha=False))
        )
        self.pause_icon = QPixmap.fromImage(
            ImageQt.ImageQt(light_overlay(self.driver.rm.pause_icon, use_alpha=False))
        )
        self.mute_icon = QPixmap.fromImage(
            ImageQt.ImageQt(light_overlay(self.driver.rm.mute_icon, use_alpha=False))
        )
        self.volume_icon = QPixmap.fromImage(
            ImageQt.ImageQt(light_overlay(self.driver.rm.volume_icon, use_alpha=False))
        )

        slider_style = """
            QSlider {
                background: transparent;
                margin-right: 6px;
            }

            QSlider::add-page:horizontal {
                background: #65000000;
                border-radius: 3px;
                border-style: solid;
                border-width: 1px;
                border-color: #65444444;
            }

            QSlider::sub-page:horizontal {
                background: #88FFFFFF;
                border-radius: 3px;
            }

            QSlider::groove:horizontal {
                background: transparent;
                height: 6px;
            }

            QSlider::handle:horizontal {
                background: #FFFFFF;
                width: 12px;
                margin: -3px 0;
                border-radius: 6px;
            }
        """

        fixed_policy = QSizePolicy(QSizePolicy.Policy.Fixed, QSizePolicy.Policy.Fixed)
        retain_policy = QSizePolicy()
        retain_policy.setRetainSizeWhenHidden(True)
        self.filepath: Path | None = None
        self._source: QFile | None = None
        self._play_when_loaded = False
        self._discard_loading = False
        self._pending_source: Path | None = None

        # Graphics Scene
        self.installEventFilter(self)
        self.setScene(QGraphicsScene(self))
        self.setVerticalScrollBarPolicy(Qt.ScrollBarPolicy.ScrollBarAlwaysOff)
        self.setHorizontalScrollBarPolicy(Qt.ScrollBarPolicy.ScrollBarAlwaysOff)
        self.setCursor(Qt.CursorShape.PointingHandCursor)
        self.setStyleSheet("""
            QGraphicsView {
               background: transparent;
               border: none;
            }
        """)
        self.setObjectName("mediaPlayer")
        self.setAlignment(Qt.AlignmentFlag.AlignCenter)

        self.video_preview = VideoPreview()
        self.video_preview.setAcceptHoverEvents(True)
        self.video_preview.setAcceptedMouseButtons(Qt.MouseButton.RightButton)
        self.video_preview.setAcceptedMouseButtons(Qt.MouseButton.LeftButton)
        self.video_preview.installEventFilter(self)

        self.animation = QVariantAnimation(self)
        self.animation.valueChanged.connect(lambda value: self.set_tint_opacity(value))
        self.tint = self.scene().addRect(
            0,
            0,
            self.size().width(),
            12,
            QPen(QColor(0, 0, 0, 0)),
            QBrush(QColor(0, 0, 0, 0)),
        )

        # Player
        self.player = QMediaPlayer(self)
        self.player.setVideoOutput(self.video_preview)
        self.player.setAudioOutput(QAudioOutput(QMediaDevices().defaultAudioOutput(), self.player))

        self.player.positionChanged.connect(self.player_position_changed)
        self.player.mediaStatusChanged.connect(self.media_status_changed)
        self.player.playingChanged.connect(self.playing_changed)
        self.player.hasVideoChanged.connect(self.has_video_changed)
        self.player.audioOutput().mutedChanged.connect(self.muted_changed)

        # Media Controls
        self.controls = QWidget()
        self.controls.setObjectName("controls")
        root_layout = QVBoxLayout(self.controls)
        root_layout.setContentsMargins(6, 0, 6, 0)
        root_layout.setSpacing(6)
        self.controls.setStyleSheet("background: transparent;")
        self.controls.setMinimumHeight(48)

        self.timeline_slider = ClickableSlider()
        self.timeline_slider.setFocusPolicy(Qt.FocusPolicy.StrongFocus)
        self.timeline_slider.setTickPosition(QSlider.TickPosition.NoTicks)
        self.timeline_slider.setSingleStep(1)
        self.timeline_slider.setOrientation(Qt.Orientation.Horizontal)
        self.timeline_slider.setStyleSheet(slider_style)
        self.timeline_slider.sliderReleased.connect(self.slider_released)
        self.timeline_slider.valueChanged.connect(self.slider_value_changed)
        self.timeline_slider.hide()
        self.timeline_slider.setFixedHeight(12)

        root_layout.addWidget(self.timeline_slider)
        root_layout.setAlignment(self.timeline_slider, Qt.AlignmentFlag.AlignBottom)

        self.sub_controls = QWidget()
        self.sub_controls.setMouseTracking(True)
        self.sub_controls.installEventFilter(self)
        sub_layout = QHBoxLayout(self.sub_controls)
        sub_layout.setContentsMargins(0, 0, 0, 6)
        self.sub_controls.setStyleSheet("background: transparent;")
        self.sub_controls.setMinimumHeight(16)

        self.play_pause = QToolButton()
        self.play_pause.setStyleSheet("QToolButton { border: none; background: transparent; }")
        self.play_pause.setCursor(Qt.CursorShape.PointingHandCursor)
        self.play_pause.clicked.connect(self.toggle_play)
        self.load_toggle_play_icon(playing=False)
        self.play_pause.setIconSize(QSize(20, 20))
        self.play_pause.resize(20, 20)
        self.play_pause.setSizePolicy(fixed_policy)
        self.play_pause.hide()

        sub_layout.addWidget(self.play_pause)
        sub_layout.setAlignment(self.play_pause, Qt.AlignmentFlag.AlignLeft)

        self.mute_unmute = QToolButton()
        self.mute_unmute.setStyleSheet("QToolButton { border: none; background: transparent; }")
        self.mute_unmute.setCursor(Qt.CursorShape.PointingHandCursor)
        self.mute_unmute.clicked.connect(self.toggle_mute)
        self.mute_unmute.installEventFilter(self)
        self.load_mute_unmute_icon(muted=False)
        self.mute_unmute.setIconSize(QSize(20, 20))
        self.mute_unmute.resize(20, 20)
        self.mute_unmute.setSizePolicy(fixed_policy)
        self.mute_unmute.hide()

        sub_layout.addWidget(self.mute_unmute)
        sub_layout.setAlignment(self.mute_unmute, Qt.AlignmentFlag.AlignLeft)

        self.volume_slider = ClickableSlider()
        self.volume_slider.setOrientation(Qt.Orientation.Horizontal)
        self.volume_slider.setValue(int(self.player.audioOutput().volume() * 100))
        self.volume_slider.valueChanged.connect(self.volume_slider_changed)
        self.volume_slider.setStyleSheet(slider_style)
        self.volume_slider.setSizePolicy(retain_policy)
        self.volume_slider.hide()
        self.volume_slider.setMinimumWidth(32)

        sub_layout.addWidget(self.volume_slider)
        sub_layout.setAlignment(self.volume_slider, Qt.AlignmentFlag.AlignLeft)
        sub_layout.addStretch()

        self.position_label = QLabel("0:00")
        self.position_label.setStyleSheet("color: white; font-family: Oxanium; font-weight:bold;")
        sub_layout.addWidget(self.position_label)
        root_layout.setAlignment(self.position_label, Qt.AlignmentFlag.AlignRight)
        self.position_label.hide()

        root_layout.addWidget(self.sub_controls)
        self.controls.hide()
        self.scene().addWidget(self.controls)

        self.setContextMenuPolicy(Qt.ContextMenuPolicy.ActionsContextMenu)
        autoplay_action = QAction(Translations["media_player.autoplay"], self)
        autoplay_action.setCheckable(True)
        self.addAction(autoplay_action)
        autoplay_action.setChecked(self.driver.settings.autoplay)
        autoplay_action.triggered.connect(lambda: self.toggle_autoplay())
        self.autoplay = autoplay_action

        loop_action = QAction(Translations["media_player.loop"], self)
        loop_action.setCheckable(True)
        self.addAction(loop_action)
        loop_action.setChecked(self.driver.settings.loop)
        loop_action.triggered.connect(lambda: self.toggle_loop())
        self.loop = loop_action
        self.player.setLoops(-1 if self.driver.settings.loop else 1)

        self.player.audioOutput().setMuted(True)

    def set_video_output(self, video: QGraphicsVideoItem):
        self.player.setVideoOutput(video)

    def set_video_poster(self, pixmap: QPixmap | None) -> None:
        if self.video_preview is not None:
            self.video_preview.set_poster(pixmap)

    def toggle_autoplay(self) -> None:
        """Toggle the autoplay state of the video."""
        self.driver.settings.autoplay = self.autoplay.isChecked()
        self.driver.settings.save()

    def toggle_loop(self) -> None:
        self.driver.settings.loop = self.loop.isChecked()
        self.driver.settings.save()
        self.player.setLoops(-1 if self.driver.settings.loop else 1)

    def apply_rounded_corners(self) -> None:
        """Apply a rounded corner effect to the video player."""
        width: int = int(max(self.contentsRect().size().width(), 0))
        height: int = int(max(self.contentsRect().size().height(), 0))
        mask = Image.new("RGBA", (width, height), (0, 0, 0, 255))
        draw = ImageDraw.Draw(mask)
        draw.rounded_rectangle((0, 0) + (width, height), radius=8, fill=(0, 0, 0, 0))
        final_mask: QPixmap = mask.getchannel("A").toqpixmap()  # pyright: ignore[reportUnknownVariableType]
        self.setMask(QRegion(QBitmap(final_mask)))

    def set_tint_opacity(self, opacity: int) -> None:
        """Set the opacity of the video player's tint.

        Args:
            opacity(int): The opacity value, from 0-255.
        """
        gradient = QLinearGradient(0, 0, 0, self.height())
        gradient.setColorAt(0.8, QColor(0, 0, 0, 0))
        gradient.setColorAt(1, QColor(0, 0, 0, opacity))
        self.tint.setBrush(QBrush(gradient))

    @override
    def underMouse(self) -> bool:  # noqa: N802
        self.animation.setStartValue(0)
        self.animation.setEndValue(160)
        self.animation.setDuration(125)
        self.animation.start()
        self.timeline_slider.show()
        self.play_pause.show()
        self.mute_unmute.show()
        self.position_label.show()

        return super().underMouse()

    @override
    def releaseMouse(self) -> None:  # noqa: N802
        self.animation.setStartValue(160)
        self.animation.setEndValue(0)
        self.animation.setDuration(125)
        self.animation.start()
        self.timeline_slider.hide()
        self.play_pause.hide()
        self.mute_unmute.hide()
        self.volume_slider.hide()
        self.position_label.hide()

        return super().releaseMouse()

    @override
    def mousePressEvent(self, event: QMouseEvent) -> None:
        # Pause media if background is clicked, with buffer around controls
        buffer: int = 6
        if (
            event.y() < (self.height() - self.controls.height() - buffer)
            and event.button() == Qt.MouseButton.LeftButton
            and (self.player.isPlaying() or self.driver.settings.autoplay)
        ):
            self.toggle_play()
        return super().mousePressEvent(event)

    @override
    def eventFilter(self, arg__1: QObject, arg__2: QEvent) -> bool:
        """Manage events for the media player."""
        if arg__2.type() is QEvent.Type.Enter:
            if arg__1 == self or arg__1 == self.video_preview:
                self.underMouse()
            elif arg__1 == self.mute_unmute:
                self.volume_slider.show()
        elif arg__2.type() == QEvent.Type.Leave:
            if arg__1 == self or arg__1 == self.video_preview:
                self.releaseMouse()
            elif arg__1 == self.sub_controls:
                self.volume_slider.hide()

        return super().eventFilter(arg__1, arg__2)

    def format_time(self, ms: int) -> str:
        """Format the given time.

        Formats the given time in ms to a nicer format.

        Args:
            ms: Time in ms

        Returns:
            A formatted time: "1:43"

            The formatted time will only include the hour if
            the provided time is at least 60 minutes.
        """
        time = gmtime(ms / 1000)
        return (
            f"{time.tm_hour}:{time.tm_min}:{time.tm_sec:02}"
            if time.tm_hour > 0
            else f"{time.tm_min}:{time.tm_sec:02}"
        )

    def toggle_play(self) -> None:
        """Toggle the playing state of the media."""
        if self.filepath is None:
            return
        if self.player.isPlaying():
            self.player.pause()
        elif self._discard_loading or self._source is None:
            self._play_when_loaded = True
            self._open_source(self.filepath)
        elif self.player.mediaStatus() == QMediaPlayer.MediaStatus.LoadingMedia:
            self._play_when_loaded = True
        else:
            self.player.play()

    def toggle_mute(self) -> None:
        """Toggle the mute state of the media."""
        if self.player.audioOutput().isMuted():
            self.player.audioOutput().setMuted(False)
        else:
            self.player.audioOutput().setMuted(True)

    def playing_changed(self, playing: bool) -> None:
        set_playback_active(playing)
        self.load_toggle_play_icon(playing)

    def muted_changed(self, muted: bool) -> None:
        self.load_mute_unmute_icon(muted)

    def has_video_changed(self, video_available: bool) -> None:
        if not self.video_preview:
            return
        if video_available:
            self.scene().addItem(self.video_preview)
            self.video_preview.setZValue(-1)
        else:
            self.scene().removeItem(self.video_preview)

    def stop(self) -> None:
        """Clear the filepath, stop the player and release the source."""
        self.filepath = None
        self._pending_source = None
        self._play_when_loaded = False
        self.controls.hide()
        # Qt's asynchronous demuxer still borrows the QFile while loading. Finish that
        # read silently before releasing the device, keeping only the latest request.
        if self.player.mediaStatus() == QMediaPlayer.MediaStatus.LoadingMedia:
            self._discard_loading = True
            return
        self._release_source()

    def _release_source(self) -> None:
        self._discard_loading = False
        self.player.stop()
        self.player.setSource(QUrl())
        if self._source is not None:
            self._source.close()
            self._source.deleteLater()
            self._source = None

    def play(
        self,
        filepath: Path,
        *,
        static_preview: bool = False,
        duration: float | None = None,
        autoplay: bool | None = None,
    ) -> bool:
        """Prepare the existing player from an open local file device."""
        self.stop()
        # Preferences can change while this lazily created player is still alive.
        self.autoplay.setChecked(self.driver.settings.autoplay)
        # The selection may predate both metadata probing and asynchronous source loading.
        self._play_when_loaded = self.driver.settings.autoplay if autoplay is None else autoplay
        self.filepath = filepath
        self.controls.show()
        if static_preview and not self._play_when_loaded:
            # Keep the custom cover or file icon until playback is explicitly requested.
            self.timeline_slider.setRange(0, 0)
            total = self.format_time(round(duration * 1000)) if duration is not None else "-:--"
            self.position_label.setText(f"0:00 / {total}")
            return True
        if not self._open_source(filepath):
            self.stop()
            return False
        return True

    def _open_source(self, filepath: Path) -> bool:
        if self._discard_loading:
            self._pending_source = filepath
            return True
        source = QFile(str(filepath), self.player)
        if not source.open(QIODevice.OpenModeFlag.ReadOnly):
            source.deleteLater()
            return False
        self._source = source
        self.player.setSourceDevice(source, QUrl())
        return True

    def load_toggle_play_icon(self, playing: bool) -> None:
        self.play_pause.setIcon(self.pause_icon if playing else self.play_icon)

    def load_mute_unmute_icon(self, muted: bool) -> None:
        self.mute_unmute.setIcon(self.mute_icon if muted else self.volume_icon)

    def slider_value_changed(self, value: int) -> None:
        if self.timeline_slider.isSliderDown():
            self.player.setPosition(value)
            self.player.setPlaybackRate(0.0001)

        current = self.format_time(value)
        duration = self.format_time(self.player.duration())
        self.position_label.setText(f"{current} / {duration}")

    def slider_released(self) -> None:
        was_playing = self.player.isPlaying()
        self.player.setPosition(self.timeline_slider.value())
        self.player.setPlaybackRate(1)  # Restore from slider_value_changed()

        # Setting position causes the player to start playing again
        if not was_playing:
            self.player.pause()

    def player_position_changed(self, position: int) -> None:
        if not self.timeline_slider.isSliderDown():
            # User isn't using the slider, so update position in widgets
            self.timeline_slider.setValue(position)
            current = self.format_time(self.player.position())
            duration = self.format_time(self.player.duration())
            self.position_label.setText(f"{current} / {duration}")

    def _select_playable_tracks(self, filepath: Path) -> bool:
        # Qt FFmpeg may select an unknown video stream and crash in native play()/pause().
        # Only skip it when both Qt and the probe cannot identify this single video track.
        if self.player.activeVideoTrack() != 0:
            return True
        tracks = self.player.videoTracks()
        unknown = QMediaFormat.VideoCodec.Unspecified
        if len(tracks) != 1 or tracks[0].value(QMediaMetaData.Key.VideoCodec) != unknown:
            return True
        info = cached_media_metadata(filepath)
        if info is None or info.video_stream is None or info.video_codec:
            return True
        self.player.setActiveVideoTrack(-1)
        return self.player.activeVideoTrack() == -1 and self.player.activeAudioTrack() >= 0

    def media_status_changed(self, status: QMediaPlayer.MediaStatus) -> None:
        if self._discard_loading and status != QMediaPlayer.MediaStatus.LoadingMedia:
            pending, self._pending_source = self._pending_source, None
            self._release_source()
            if pending is not None and not self._open_source(pending):
                self.stop()
            return
        # We can only set the slider duration once we know the size of the media
        if status == QMediaPlayer.MediaStatus.LoadedMedia and self.filepath is not None:
            if not self._select_playable_tracks(self.filepath):
                self.unsupported_media.emit()
                return
            self.timeline_slider.setMinimum(0)
            self.timeline_slider.setMaximum(self.player.duration())

            current = self.format_time(self.player.position())
            duration = self.format_time(self.player.duration())
            self.position_label.setText(f"{current} / {duration}")

            if self._play_when_loaded:
                self._play_when_loaded = False
                self.player.play()
            elif self.player.playbackState() == QMediaPlayer.PlaybackState.StoppedState:
                # Load the first frame without starting playback.
                self.player.pause()

    def _update_controls(self, size: QSize) -> None:
        self.scene().setSceneRect(0, 0, size.width(), size.height())

        # Occupy entire scene width
        self.controls.setMinimumWidth(size.width())
        self.controls.setMaximumWidth(size.width())

        self.controls.move(0, int(self.scene().height() - self.controls.height()))

        ps_w = self.controls.width() - 5
        self.timeline_slider.setMinimumWidth(ps_w)
        self.timeline_slider.setMaximumWidth(ps_w)

        if self.video_preview:
            self.video_preview.setSize(self.size())
            if self.player.hasVideo():
                self.centerOn(self.video_preview)

        self.tint.setRect(0, 0, self.size().width(), self.size().height())
        self.apply_rounded_corners()

    @override
    def resizeEvent(self, event: QResizeEvent) -> None:
        self._update_controls(event.size())

    def volume_slider_changed(self, position: int) -> None:
        self.player.audioOutput().setVolume(position / 100)


class VideoPreview(QGraphicsVideoItem):
    def __init__(self) -> None:
        super().__init__()
        self._poster: QPixmap | None = None

    def set_poster(self, pixmap: QPixmap | None) -> None:
        self._poster = pixmap
        self.update()

    @override
    def boundingRect(self):
        return QRectF(0, 0, self.size().width(), self.size().height())

    @override
    def paint(
        self, painter: QPainter, option: QStyleOptionGraphicsItem, widget: QWidget | None = None
    ) -> None:
        if self._poster is None or self.videoSink().videoFrame().isValid():
            super().paint(painter, option, widget)
            return

        bounds = self.boundingRect()
        source = QRectF(self._poster.rect())
        target = QRectF(
            QPointF(), source.size().scaled(bounds.size(), Qt.AspectRatioMode.KeepAspectRatio)
        )
        target.moveCenter(bounds.center())
        painter.drawPixmap(target, self._poster, source)
