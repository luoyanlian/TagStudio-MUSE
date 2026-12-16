# SPDX-FileCopyrightText: (c) TagStudio Contributors
# SPDX-License-Identifier: GPL-3.0-only

from math import ceil
from typing import override

from PIL import ImageQt
from PySide6.QtCore import QEvent, Qt
from PySide6.QtGui import QPixmap

from tagstudio.qt.controllers.clickable_label import ClickableLabel
from tagstudio.qt.resource_manager import ResourceManager


class WordmarkLabel(ClickableLabel):
    """Display the full, transparent MUSE wordmark at the screen's device pixel ratio."""

    def __init__(self, width: int, *, pixel_ratio: float | None = None) -> None:
        super().__init__()
        self._source = QPixmap.fromImage(ImageQt.ImageQt(ResourceManager().muse_wordmark))
        self._rendered_ratio = 0.0
        self.setFixedSize(width, ceil(width * self._source.height() / self._source.width()))
        self.setAlignment(Qt.AlignmentFlag.AlignCenter)
        self._render(pixel_ratio or self.devicePixelRatioF())

    def _render(self, ratio: float) -> None:
        wordmark = self._source.scaledToWidth(
            round(self.width() * ratio), Qt.TransformationMode.SmoothTransformation
        )
        wordmark.setDevicePixelRatio(ratio)
        self._rendered_ratio = ratio
        self.setPixmap(wordmark)

    @override
    def event(self, event: QEvent) -> bool:
        handled = super().event(event)
        if event.type() in (QEvent.Type.Show, QEvent.Type.DevicePixelRatioChange):
            ratio = self.devicePixelRatioF()
            if self._rendered_ratio != ratio:
                self._render(ratio)
        return handled
