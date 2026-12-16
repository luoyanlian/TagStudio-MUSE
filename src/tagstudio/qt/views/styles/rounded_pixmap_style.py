# SPDX-FileCopyrightText: (c) 2019 Edwin Yllanes
# SPDX-License-Identifier: CC-BY-SA-4.0
# See: https://stackoverflow.com/questions/54230005/qmovie-with-border-radius/54231484#54231484


from typing import override

from PySide6.QtCore import QRect, QRectF
from PySide6.QtGui import QColor, QImage, QPainter, QPainterPath, QPixmap
from PySide6.QtWidgets import QProxyStyle


def rounded_pixmap(
    pixmap: QPixmap, radius: int = 6, *, border_width: int = 0, border_color: QColor | None = None
) -> QPixmap:
    """Round the corners and draw an optional inset border in logical pixels."""
    if pixmap.isNull():
        return pixmap
    result = QPixmap(pixmap.size())
    ratio = pixmap.devicePixelRatio()
    result.setDevicePixelRatio(ratio)
    result.fill(QColor("transparent"))
    painter = QPainter(result)
    painter.setRenderHint(QPainter.RenderHint.Antialiasing)
    bounds = QRectF(0, 0, pixmap.width() / ratio, pixmap.height() / ratio)
    path = QPainterPath()
    path.addRoundedRect(bounds, radius, radius)
    painter.fillPath(path, QColor("white"))
    painter.setCompositionMode(QPainter.CompositionMode.CompositionMode_SourceIn)
    painter.drawPixmap(0, 0, pixmap)
    if border_width > 0 and border_color is not None:
        inner = bounds.adjusted(border_width, border_width, -border_width, -border_width)
        if inner.isValid():
            inner_radius = max(0, radius - border_width)
            path.addRoundedRect(inner, inner_radius, inner_radius)
        painter.setCompositionMode(QPainter.CompositionMode.CompositionMode_SourceOver)
        painter.fillPath(path, border_color)
    painter.end()
    return result


class RoundedPixmapStyle(QProxyStyle):
    def __init__(self, radius: int = 8):
        super().__init__()
        self._radius = radius

    @override
    def drawItemPixmap(
        self, painter: QPainter, rect: QRect, alignment: int, pixmap: QPixmap | QImage
    ):
        source = QPixmap.fromImage(pixmap) if isinstance(pixmap, QImage) else pixmap
        super().drawItemPixmap(painter, rect, alignment, rounded_pixmap(source, self._radius))
