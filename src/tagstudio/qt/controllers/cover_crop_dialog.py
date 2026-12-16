# SPDX-FileCopyrightText: (c) TagStudio Contributors
# SPDX-License-Identifier: GPL-3.0-only

from collections.abc import Callable
from concurrent.futures import Future
from contextlib import suppress
from math import isfinite
from pathlib import Path
from typing import override

import structlog
from PIL import Image, ImageQt
from PySide6.QtCore import QEvent, QPointF, QRectF, Qt, QThreadPool, Signal, Slot
from PySide6.QtGui import (
    QColor,
    QImage,
    QKeyEvent,
    QMouseEvent,
    QPainter,
    QPainterPath,
    QPaintEvent,
    QPen,
    QPixmap,
    QShowEvent,
    QWheelEvent,
)
from PySide6.QtWidgets import (
    QComboBox,
    QDialog,
    QDialogButtonBox,
    QHBoxLayout,
    QLabel,
    QLineEdit,
    QSlider,
    QVBoxLayout,
    QWidget,
)

from tagstudio.i18n.translations import Translations
from tagstudio.previews.cover_crop import (
    MAX_ZOOM,
    CoverCrop,
    CoverImageError,
    IconCrop,
    encode_background,
    encode_cover,
    encode_suffix_icon,
    load_cover_image,
    suffix_icon_size,
)
from tagstudio.qt.utils.custom_runnable import CustomRunnable

logger = structlog.get_logger(__name__)
_PREVIEW_SIZE = 160
_MAX_PROXY_SIZE = 2048
_ICON_RATIOS = ((1, 1), (3, 4), (4, 3), (2, 3), (3, 2), (9, 16), (16, 9))
_CORNERS = ((-1, -1), (1, -1), (-1, 1), (1, 1))


def _run_background[T](job: Callable[[], T], completed: Callable[[], None]) -> Future[T]:
    result: Future[T] = Future()

    def run() -> None:
        try:
            result.set_result(job())
        except Exception as error:
            result.set_exception(error)

    runnable = CustomRunnable(run)
    runnable.done.connect(completed, Qt.ConnectionType.QueuedConnection)
    QThreadPool.globalInstance().start(runnable)
    return result


def _load_preview(path: Path) -> tuple[Image.Image, QImage]:
    source = load_cover_image(path)
    longest = max(source.size)
    proxy = source
    if longest > _MAX_PROXY_SIZE:
        size = (
            max(1, round(source.width * _MAX_PROXY_SIZE / longest)),
            max(1, round(source.height * _MAX_PROXY_SIZE / longest)),
        )
        proxy = source.resize(size, Image.Resampling.LANCZOS, reducing_gap=3.0)
    return source, ImageQt.ImageQt(proxy).copy()


def _make_checkerboard() -> QPixmap:
    checkerboard = QPixmap(16, 16)
    checkerboard.fill(QColor("#d2d5da"))
    painter = QPainter(checkerboard)
    for position in (0, 8):
        painter.fillRect(position, position, 8, 8, QColor("#aab0b9"))
    painter.end()
    return checkerboard


class _CropCanvas(QWidget):
    selection_changed = Signal()
    wheel_zoom = Signal(int, QPointF)

    def __init__(self, *, suffix_icon: bool = False, background: bool = False) -> None:
        super().__init__()
        self.setObjectName("coverCropCanvas")
        self.setMinimumSize(400, 300)
        self.crop: CoverCrop | None = None
        self._image = QPixmap()
        self._checkerboard = _make_checkerboard()
        self._drag_position: QPointF | None = None
        self._drag_corner: tuple[int, int] | None = None
        self._wheel_zoom_enabled = background
        self._wheel_remainder = 0.0
        if suffix_icon:
            self.setFocusPolicy(Qt.FocusPolicy.StrongFocus)
            self.setAccessibleName(Translations["icon_crop.canvas"])
            self.setToolTip(Translations["icon_crop.canvas"])

    def set_source(self, crop: CoverCrop, image: QPixmap) -> None:
        self.crop = crop
        self._image = image
        self.setCursor(Qt.CursorShape.OpenHandCursor)
        self.refresh()

    def refresh(self) -> None:
        self.update()
        self.selection_changed.emit()

    def _frame(self, crop: CoverCrop) -> QRectF:
        available = QRectF(self.rect()).adjusted(16, 16, -16, -16)
        fit = min(available.width() / crop.width, available.height() / crop.height)
        width, height = crop.frame_size
        width, height = max(1.0, width * fit), max(1.0, height * fit)
        center = available.center()
        return QRectF(center.x() - width / 2, center.y() - height / 2, width, height)

    def _placement(self, crop: CoverCrop) -> tuple[QRectF, QRectF, float]:
        left, top, right, bottom = crop.box
        if isinstance(crop, IconCrop):
            available = QRectF(self.rect()).adjusted(16, 16, -16, -16)
            scale = min(available.width() / crop.width, available.height() / crop.height)
            center = available.center()
            target = QRectF(
                center.x() - crop.width * scale / 2,
                center.y() - crop.height * scale / 2,
                crop.width * scale,
                crop.height * scale,
            )
            frame = QRectF(
                target.left() + left * scale,
                target.top() + top * scale,
                (right - left) * scale,
                (bottom - top) * scale,
            )
        else:
            frame = self._frame(crop)
            scale = frame.width() / (right - left)
            target = QRectF(
                frame.x() - left * scale,
                frame.y() - top * scale,
                crop.width * scale,
                crop.height * scale,
            )
        return frame, target, scale

    @staticmethod
    def _corner_area(frame: QRectF, horizontal: int, vertical: int) -> QRectF:
        x = frame.left() if horizontal < 0 else frame.right()
        y = frame.top() if vertical < 0 else frame.bottom()
        return QRectF(x - 4, y - 4, 8, 8)

    @override
    def paintEvent(self, event: QPaintEvent) -> None:
        painter = QPainter(self)
        painter.fillRect(self.rect(), self.palette().base())
        if self.crop is not None:
            frame, target, _ = self._placement(self.crop)
            painter.setRenderHint(QPainter.RenderHint.SmoothPixmapTransform)
            visible = target.intersected(QRectF(self.rect()))
            painter.drawTiledPixmap(visible, self._checkerboard)
            painter.drawPixmap(target, self._image, QRectF(self._image.rect()))

            shaded = QPainterPath()
            shaded.addRect(QRectF(self.rect()))
            shaded.addRect(frame)
            painter.fillPath(shaded, QColor(0, 0, 0, 128))
            painter.setPen(QPen(QColor("#ffffff"), 1.5))
            painter.drawRect(frame)
            if isinstance(self.crop, IconCrop) and self.crop.is_free:
                for h, v in _CORNERS:
                    painter.fillRect(self._corner_area(frame, h, v), QColor("#ffffff"))
        painter.end()

    def preview(self) -> QPixmap:
        dpr = self.devicePixelRatioF() if isinstance(self.crop, IconCrop) else 1.0
        physical_size = round(_PREVIEW_SIZE * dpr)
        pixmap = QPixmap(physical_size, physical_size)
        pixmap.setDevicePixelRatio(dpr)
        painter = QPainter(pixmap)
        target = QRectF(0, 0, _PREVIEW_SIZE, _PREVIEW_SIZE)
        painter.drawTiledPixmap(target, self._checkerboard)
        if self.crop is not None:
            left, top, right, bottom = self.crop.box
            x_scale = self._image.width() / self.crop.width
            y_scale = self._image.height() / self.crop.height
            source_rect = QRectF(
                left * x_scale, top * y_scale, (right - left) * x_scale, (bottom - top) * y_scale
            )
            width, height = source_rect.width(), source_rect.height()
            if isinstance(self.crop, IconCrop):
                # Keep showing the selection while the dialog explains an invalid ratio.
                with suppress(CoverImageError):
                    width, height = suffix_icon_size(self.crop.box)
            scale = min(target.width() / width, target.height() / height)
            width, height = width * scale, height * scale
            center = target.center()
            display_rect = QRectF(center.x() - width / 2, center.y() - height / 2, width, height)
            painter.setRenderHint(QPainter.RenderHint.SmoothPixmapTransform)
            painter.drawPixmap(display_rect, self._image, source_rect)
        painter.end()
        return pixmap

    @override
    def event(self, event: QEvent) -> bool:
        handled = super().event(event)
        if event.type() == QEvent.Type.DevicePixelRatioChange and isinstance(self.crop, IconCrop):
            self.refresh()
        return handled

    @override
    def mousePressEvent(self, event: QMouseEvent) -> None:
        if self.crop is not None and event.button() == Qt.MouseButton.LeftButton:
            if isinstance(self.crop, IconCrop):
                frame, _, _ = self._placement(self.crop)
                if self.crop.is_free:
                    for h, v in _CORNERS:
                        hit = self._corner_area(frame, h, v).adjusted(-3, -3, 3, 3)
                        if hit.contains(event.position()):
                            self._drag_corner = (h, v)
                            break
                if self._drag_corner is None and not frame.contains(event.position()):
                    super().mousePressEvent(event)
                    return
            self._drag_position = event.position()
            self.setCursor(Qt.CursorShape.ClosedHandCursor)
            event.accept()
            return
        super().mousePressEvent(event)

    @override
    def mouseMoveEvent(self, event: QMouseEvent) -> None:
        if self.crop is not None and self._drag_position is not None:
            delta = event.position() - self._drag_position
            self._drag_position = event.position()
            _, _, scale = self._placement(self.crop)
            if isinstance(self.crop, IconCrop):
                if self._drag_corner is None:
                    self.crop.move(delta.x() / scale, delta.y() / scale)
                else:
                    self.crop.resize_corner(
                        *self._drag_corner, delta.x() / scale, delta.y() / scale
                    )
            else:
                self.crop.move(-delta.x() / scale, -delta.y() / scale)
            self.refresh()
            event.accept()
            return
        super().mouseMoveEvent(event)

    @override
    def mouseReleaseEvent(self, event: QMouseEvent) -> None:
        if event.button() == Qt.MouseButton.LeftButton and self._drag_position is not None:
            self._drag_position = None
            self._drag_corner = None
            self.setCursor(Qt.CursorShape.OpenHandCursor)
            event.accept()
            return
        super().mouseReleaseEvent(event)

    @override
    def wheelEvent(self, event: QWheelEvent) -> None:
        if not self._wheel_zoom_enabled or self.crop is None or not self.isEnabled():
            super().wheelEvent(event)
            return
        delta = event.angleDelta().y() / 120 or event.pixelDelta().y() / 40
        if not delta:
            super().wheelEvent(event)
            return
        # One detent changes the same percentage-point value shown by the slider.
        self._wheel_remainder += delta * 25
        steps = int(self._wheel_remainder)
        self._wheel_remainder -= steps
        if steps:
            frame = self._frame(self.crop)
            position = event.position()
            x = (position.x() - frame.left()) / frame.width()
            y = (position.y() - frame.top()) / frame.height()
            anchor = QPointF(x, y) if frame.contains(position) else QPointF(0.5, 0.5)
            self.wheel_zoom.emit(steps, anchor)
        event.accept()

    @override
    def keyPressEvent(self, event: QKeyEvent) -> None:
        directions = {
            Qt.Key.Key_Left.value: (-1, 0),
            Qt.Key.Key_Right.value: (1, 0),
            Qt.Key.Key_Up.value: (0, -1),
            Qt.Key.Key_Down.value: (0, 1),
        }
        delta = directions.get(event.key())
        if isinstance(self.crop, IconCrop) and delta is not None:
            if self.crop.is_free and event.modifiers() & Qt.KeyboardModifier.ShiftModifier:
                self.crop.resize_corner(1, 1, *delta)
            else:
                self.crop.move(*delta)
            self.refresh()
            event.accept()
            return
        super().keyPressEvent(event)


class CoverCropDialog(QDialog):
    """Crop a cover, a window background, or a suffix icon from a local image."""

    def __init__(
        self,
        source: Path,
        parent: QWidget,
        *,
        reediting: bool = False,
        background_aspect: float | None = None,
        suffix_icon: bool = False,
    ) -> None:
        super().__init__(parent)
        self._background_aspect = background_aspect
        self._suffix_icon = suffix_icon
        self._ready = False
        self._ratio_valid = True
        self._zoom_anchor: tuple[float, float] | None = None
        if suffix_icon:
            key = "icon_crop.title"
        else:
            key = "appearance.crop_title" if background_aspect is not None else "cover.crop.title"
        self.setWindowTitle(Translations[key])
        self.resize(720, 460)
        self.payload: bytes | None = None
        self._source = source
        self._image: Image.Image | None = None
        self._load_job: Future[tuple[Image.Image, QImage]] | None = None
        self._export_job: Future[bytes] | None = None

        layout = QVBoxLayout(self)
        if reediting:
            note = QLabel(Translations["cover.crop.reediting"])
            note.setWordWrap(True)
            layout.addWidget(note)
        self._status = QLabel(Translations["cover.crop.loading"])
        self._status.setWordWrap(True)
        layout.addWidget(self._status)

        panels = QHBoxLayout()
        layout.addLayout(panels, 1)
        self._canvas = _CropCanvas(
            suffix_icon=suffix_icon, background=background_aspect is not None
        )
        panels.addWidget(self._canvas, 1)
        side = QVBoxLayout()
        panels.addLayout(side)
        preview_label = QLabel(Translations["cover.crop.preview"])
        side.addWidget(preview_label)
        self._preview = QLabel()
        self._preview.setObjectName("coverCropPreview")
        self._preview.setFixedSize(_PREVIEW_SIZE, _PREVIEW_SIZE)
        self._preview.setAlignment(Qt.AlignmentFlag.AlignCenter)
        side.addWidget(self._preview)
        self._canvas.selection_changed.connect(self._refresh_preview)
        self._refresh_preview()

        self._aspect_choice: QComboBox | None = None
        self._custom_ratio: QLineEdit | None = None
        if suffix_icon:
            aspect_label = QLabel(Translations["icon_crop.aspect"])
            self._aspect_choice = QComboBox()
            self._aspect_choice.setObjectName("suffixIconCropAspect")
            self._aspect_choice.setAccessibleName(aspect_label.text())
            aspect_label.setBuddy(self._aspect_choice)
            for width, height in _ICON_RATIOS:
                self._aspect_choice.addItem(f"{width}:{height}", width / height)
            custom_label = Translations["icon_crop.custom_ratio"]
            self._aspect_choice.addItem(custom_label, "custom")
            self._aspect_choice.addItem(Translations["icon_crop.free"], "free")
            self._custom_ratio = QLineEdit("1:1")
            self._custom_ratio.setObjectName("suffixIconCropCustomRatio")
            self._custom_ratio.setAccessibleName(custom_label)
            self._custom_ratio.setPlaceholderText("5:7")
            self._custom_ratio.setMaxLength(48)
            self._custom_ratio.hide()
            side.addWidget(aspect_label)
            side.addWidget(self._aspect_choice)
            side.addWidget(self._custom_ratio)
            self._aspect_choice.currentIndexChanged.connect(self._change_icon_ratio)
            self._custom_ratio.textChanged.connect(self._change_icon_ratio)

        zoom_label = QLabel(Translations["cover.crop.zoom"])
        side.addWidget(zoom_label)
        self._zoom = QSlider(Qt.Orientation.Horizontal)
        self._zoom.setRange(100, MAX_ZOOM * 100)
        self._zoom.setSingleStep(5)
        self._zoom.setPageStep(25)
        self._zoom.setAccessibleName(zoom_label.text())
        zoom_label.setBuddy(self._zoom)
        self._zoom.valueChanged.connect(self._change_zoom)
        self._canvas.wheel_zoom.connect(self._change_zoom_from_wheel)
        side.addWidget(self._zoom)
        side.addStretch(1)

        buttons = QDialogButtonBox()
        self._reset = buttons.addButton(
            Translations["generic.reset"], QDialogButtonBox.ButtonRole.ResetRole
        )
        self._reset.clicked.connect(self._reset_crop)
        buttons.addButton(Translations["generic.cancel"], QDialogButtonBox.ButtonRole.RejectRole)
        confirm_key = "icon_crop.confirm" if suffix_icon else "cover.crop.confirm"
        self._confirm = buttons.addButton(
            Translations[confirm_key], QDialogButtonBox.ButtonRole.AcceptRole
        )
        self._confirm.setDefault(True)
        buttons.accepted.connect(self.accept)
        buttons.rejected.connect(self.reject)
        layout.addWidget(buttons)
        self.finished.connect(self._release_source)
        self._set_ready(ready=False)

    @override
    def showEvent(self, event: QShowEvent) -> None:
        super().showEvent(event)
        if self._load_job is None and self._image is None:
            source = self._source
            self._load_job = _run_background(lambda: _load_preview(source), self._source_loaded)

    def _set_ready(self, *, ready: bool) -> None:
        self._ready = ready
        self._canvas.setEnabled(ready)
        self._zoom.setEnabled(ready)
        self._reset.setEnabled(ready)
        self._confirm.setEnabled(ready and self._ratio_valid)
        if self._aspect_choice is not None and self._custom_ratio is not None:
            self._aspect_choice.setEnabled(ready)
            self._custom_ratio.setEnabled(ready)

    @Slot()
    def _source_loaded(self) -> None:
        job = self._load_job
        self._load_job = None
        if job is None or not self.isVisible():
            return
        try:
            self._image, preview = job.result()
        except Exception as error:
            logger.warning("Could not load custom cover source", error=str(error))
            if self._suffix_icon:
                key = "icon_crop.load_failed"
            else:
                key = (
                    "cover.crop.failed"
                    if self._background_aspect is None
                    else "appearance.crop_failed"
                )
            self._status.setText(Translations[key])
            return
        crop = (
            IconCrop(self._image.size)
            if self._suffix_icon
            else CoverCrop(self._image.size, aspect=self._background_aspect or 1.0)
        )
        self._canvas.set_source(crop, QPixmap.fromImage(preview))
        self._status.hide()
        self._set_ready(ready=True)

    @Slot()
    def _refresh_preview(self) -> None:
        self._preview.setPixmap(self._canvas.preview())
        crop = self._canvas.crop
        if self._ready and isinstance(crop, IconCrop):
            valid = self._ratio_valid
            try:
                suffix_icon_size(crop.box)
            except CoverImageError:
                valid = False
            self._confirm.setEnabled(valid)
            if not valid:
                self._status.setText(Translations["icon_crop.invalid_ratio"])
            self._status.setVisible(not valid)

    @Slot()
    def _change_icon_ratio(self) -> None:
        crop = self._canvas.crop
        if (
            not isinstance(crop, IconCrop)
            or self._aspect_choice is None
            or self._custom_ratio is None
        ):
            return
        choice = self._aspect_choice.currentData()
        self._custom_ratio.setVisible(choice == "custom")
        try:
            if choice == "custom":
                text = self._custom_ratio.text().replace("：", ":")
                width, height = (float(component) for component in text.split(":"))
                if not (isfinite(width) and isfinite(height) and width > 0 and height > 0):
                    raise ValueError("Invalid crop ratio components.")
                crop.set_aspect(width / height)
            elif choice == "free":
                crop.set_aspect(None)
            else:
                crop.set_aspect(float(choice))
        except OverflowError, ValueError:
            self._ratio_valid = False
        else:
            self._ratio_valid = True
        self._canvas.refresh()

    @Slot(int)
    def _change_zoom(self, value: int) -> None:
        if self._canvas.crop is not None:
            self._canvas.crop.set_zoom(value / 100, anchor=self._zoom_anchor)
            self._canvas.refresh()

    @Slot(int, QPointF)
    def _change_zoom_from_wheel(self, steps: int, anchor: QPointF) -> None:
        self._zoom_anchor = anchor.x(), anchor.y()
        try:
            self._zoom.setValue(self._zoom.value() + steps)
        finally:
            self._zoom_anchor = None

    @Slot()
    def _reset_crop(self) -> None:
        if self._canvas.crop is not None:
            self._canvas.crop.reset()
            self._zoom.setValue(100)
            self._canvas.refresh()

    @override
    @Slot()
    def accept(self) -> None:
        image = self._image
        if (
            image is None
            or self._canvas.crop is None
            or self._export_job is not None
            or not self._confirm.isEnabled()
        ):
            return
        box = self._canvas.crop.box
        self._status.hide()
        self._set_ready(ready=False)
        if self._suffix_icon:
            encode = encode_suffix_icon
        else:
            encode = encode_cover if self._background_aspect is None else encode_background
        self._export_job = _run_background(lambda: encode(image, box), self._cover_exported)

    @Slot()
    def _cover_exported(self) -> None:
        job = self._export_job
        self._export_job = None
        if job is None or not self.isVisible():
            return
        try:
            self.payload = job.result()
        except Exception as error:
            logger.warning("Could not encode custom cover", error=str(error))
            if self._suffix_icon:
                key = "icon_crop.export_failed"
            else:
                key = (
                    "cover.crop.export_failed"
                    if self._background_aspect is None
                    else "appearance.crop_failed"
                )
            self._status.setText(Translations[key])
            self._status.show()
            self._set_ready(ready=True)
            return
        super().accept()

    @Slot(int)
    def _release_source(self, _result: int) -> None:
        self._image = None
