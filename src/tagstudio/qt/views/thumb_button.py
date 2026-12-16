# SPDX-FileCopyrightText: (c) TagStudio Contributors
# SPDX-License-Identifier: GPL-3.0-only


from typing import override

from PySide6 import QtCore
from PySide6.QtCore import QEvent, QSize, Qt, Signal
from PySide6.QtGui import (
    QColor,
    QEnterEvent,
    QIcon,
    QMouseEvent,
    QPainter,
    QPainterPath,
    QPaintEvent,
    QPen,
)
from PySide6.QtWidgets import QPushButton, QStyle, QStyleOptionButton, QStylePainter, QWidget

from tagstudio.qt.app_settings import (
    DEFAULT_PREVIEW_BORDER_COLOR,
    DEFAULT_PREVIEW_BORDER_WIDTH,
    AppSettings,
)
from tagstudio.qt.themes import blend, minimal_black_enabled, sakura_style, shoujo_enabled
from tagstudio.qt.views.styles.palette import Palette
from tagstudio.qt.views.styles.rounded_pixmap_style import rounded_pixmap


class StaticPreviewButton(QPushButton):
    """A preview button that decorates its source icon at the displayed size."""

    def __init__(self, settings: AppSettings, parent: QWidget | None = None) -> None:
        super().__init__(parent)
        self.setProperty("themePreview", "true")
        self._settings = settings
        self._painted_icon = QIcon()
        self._painted_icon_key: tuple[int, QSize, float, str, int, int] | None = None

    @override
    def paintEvent(self, event: QPaintEvent) -> None:
        option = QStyleOptionButton()
        self.initStyleOption(option)
        icon = option.icon
        size = option.iconSize.boundedTo(self.size())
        ratio = self.devicePixelRatioF()
        appearance = self._settings.appearance
        color = appearance.preview_border_color
        width = appearance.preview_border_width
        radius = 12 if shoujo_enabled() else 6
        if color == DEFAULT_PREVIEW_BORDER_COLOR:
            if minimal_black_enabled():
                color = "#d4d4d4"
                if width == DEFAULT_PREVIEW_BORDER_WIDTH:
                    width = 1
            elif shoujo_enabled():
                style = sakura_style()
                color = blend(style.accent, "#a34a6c", 0.30) if style else "#e49ab3"
        key = icon.cacheKey(), size, ratio, color, width, radius
        if key != self._painted_icon_key:
            self._painted_icon_key = key
            border_color = QColor(color)
            if not border_color.isValid():
                border_color = QColor(DEFAULT_PREVIEW_BORDER_COLOR)
            pixmap = icon.pixmap(size, ratio)
            if not pixmap.isNull() and pixmap.devicePixelRatio() != ratio:
                # A low-resolution source still needs a border in display pixels.
                display_size = (pixmap.deviceIndependentSize() * ratio).toSize()
                pixmap = pixmap.scaled(
                    display_size,
                    Qt.AspectRatioMode.IgnoreAspectRatio,
                    Qt.TransformationMode.SmoothTransformation,
                )
                pixmap.setDevicePixelRatio(ratio)
            self._painted_icon = QIcon(
                rounded_pixmap(pixmap, radius, border_width=width, border_color=border_color)
            )
        option.icon = self._painted_icon
        option.iconSize = size
        painter = QStylePainter(self)
        painter.drawControl(QStyle.ControlElement.CE_PushButton, option)


# TODO: Use newer MVC style guidelines
class ThumbButton(StaticPreviewButton):
    double_clicked = Signal()
    context_opening = Signal()

    @override
    def event(self, event: QEvent) -> bool:
        if event.type() == QEvent.Type.ContextMenu:
            self.context_opening.emit()
        return super().event(event)

    def __init__(self, parent: QWidget, thumb_size: tuple[int, int], settings: AppSettings) -> None:
        super().__init__(settings, parent)
        self.thumb_size: tuple[int, int] = thumb_size
        self.hovered = False
        self.selected = False
        self.select_color = Palette.accent()

        self.select_color_faded = Palette.accent()
        self.select_color_faded.setHsl(
            self.select_color_faded.hslHue(),
            self.select_color_faded.hslSaturation(),
            max(self.select_color_faded.lightness(), 127),
            127,
        )

        self.hover_color = Palette.accent()
        self.hover_color.setHsl(
            self.hover_color.hslHue(),
            self.hover_color.hslSaturation(),
            min(self.hover_color.lightness() + 80, 255),
            self.hover_color.alpha(),
        )

    @override
    def mouseDoubleClickEvent(self, event: QMouseEvent) -> None:
        if event.button() == Qt.MouseButton.LeftButton:
            event.accept()
            if event.modifiers() == Qt.KeyboardModifier.NoModifier:
                self.double_clicked.emit()
        else:
            super().mouseDoubleClickEvent(event)

    @override
    def paintEvent(self, arg__1: QPaintEvent) -> None:
        super().paintEvent(arg__1)
        if self.hovered or self.selected:
            painter = QPainter()
            painter.begin(self)
            painter.setRenderHint(QPainter.RenderHint.Antialiasing)
            path = QPainterPath()
            minimal = minimal_black_enabled()
            width = (2 if self.selected else 1) if minimal else 3
            radius = 12 if shoujo_enabled() else 6
            path.addRoundedRect(
                QtCore.QRectF(
                    width / 2,
                    width / 2,
                    self.thumb_size[0] - width,
                    self.thumb_size[1] - width,
                ),
                radius,
                radius,
            )

            if minimal:
                painter.setPen(QPen(QColor("#151515" if self.selected else "#888888"), width))
                painter.drawPath(path)
            elif shoujo_enabled():
                style = sakura_style()
                color = "#aa76ca" if self.selected else "#d58ca7"
                if style:
                    hue = style.lavender if self.selected else style.accent
                    color = blend(hue, style.ink, 0.38)
                painter.setPen(QPen(QColor(color), width))
                painter.drawPath(path)
            elif self.selected:
                painter.setCompositionMode(QPainter.CompositionMode.CompositionMode_HardLight)
                pen = QPen(self.select_color_faded, width)
                painter.setPen(pen)
                painter.fillPath(path, self.select_color_faded)
                painter.drawPath(path)

                painter.setCompositionMode(QPainter.CompositionMode.CompositionMode_Source)
                color: QColor = self.select_color if not self.hovered else self.hover_color
                pen = QPen(color, width)
                painter.setPen(pen)
                painter.drawPath(path)
            elif self.hovered:
                painter.setCompositionMode(QPainter.CompositionMode.CompositionMode_Source)
                pen = QPen(self.hover_color, width)
                painter.setPen(pen)
                painter.drawPath(path)

            painter.end()

    @override
    def enterEvent(self, event: QEnterEvent) -> None:
        self.hovered = True
        self.repaint()
        return super().enterEvent(event)

    @override
    def leaveEvent(self, event: QEvent) -> None:
        self.hovered = False
        self.repaint()
        return super().leaveEvent(event)

    def set_selected(self, value: bool) -> None:
        if value != self.selected:
            self.selected = value
            self.repaint()
