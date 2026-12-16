# SPDX-FileCopyrightText: (c) TagStudio Contributors
# SPDX-License-Identifier: GPL-3.0-only

from collections.abc import Callable
from functools import lru_cache
from math import ceil
from pathlib import Path

import structlog
from PIL import Image, ImageQt
from PySide6.QtCore import QRectF, Qt
from PySide6.QtGui import QColor, QFont, QFontMetricsF, QImage, QPainter, QPixmap
from PySide6.QtSvg import QSvgRenderer

from tagstudio.core.constants import FILE_ICON_SCALE
from tagstudio.core.file_icon_rules import IconCategory, classify, match_custom_suffix
from tagstudio.core.media_formats import MediaKind
from tagstudio.qt.file_icon_settings import (
    MAX_FILE_ICON_BYTES,
    FileIconSettings,
    FileIconStore,
    decode_file_icon,
)
from tagstudio.qt.themes import bundled_font_family
from tagstudio.qt.windows_file_icons import DeferredAssociationIcons, association_icon

_ASSETS = Path(__file__).resolve().parents[1] / "resources" / "file_icons" / "shoujo_manga"
logger = structlog.get_logger(__name__)


def _surface(side: int) -> QImage:
    image = QImage(side, side, QImage.Format.Format_ARGB32_Premultiplied)
    image.fill(Qt.GlobalColor.transparent)
    return image


def _pixmap(image: QImage, ratio: float) -> QPixmap:
    pixmap = QPixmap.fromImage(image)
    pixmap.setDevicePixelRatio(ratio)
    return pixmap


@lru_cache(maxsize=24)
def _template(category: IconCategory, side: int) -> QImage:
    svg = QSvgRenderer(str(_ASSETS / f"{category.value}.svg"))
    if not svg.isValid():
        logger.warning("Could not load the file icon template", category=category.value)
        return QImage()
    image = _surface(side)
    painter = QPainter(image)
    painter.setRenderHint(QPainter.RenderHint.Antialiasing)
    width = side * 320 / 340
    svg.render(painter, QRectF((side - width) / 2, 0, width, side))
    painter.end()
    return image


def _labelled_icon(category: IconCategory, label: str, side: int, family: str) -> QImage:
    template = _template(category, side)
    if not label or template.isNull():
        return template
    image = template.copy()
    painter = QPainter(image)
    painter.setRenderHint(QPainter.RenderHint.TextAntialiasing)
    scale = side / 340
    bounds = QRectF(71 * scale, 229 * scale, 198 * scale, 66 * scale)
    font = QFont()
    if family:
        font.setFamilies([family, font.family()])
    font.setWeight(QFont.Weight.Normal)
    maximum = max(1, round(46 * scale))
    minimum = max(1, round(23 * scale))
    font.setPixelSize(maximum)
    measured = QFontMetricsF(font).horizontalAdvance(label)
    if measured > bounds.width():
        font.setPixelSize(max(minimum, int(maximum * bounds.width() / measured)))
    metrics = QFontMetricsF(font)
    text = metrics.elidedText(label, Qt.TextElideMode.ElideRight, bounds.width())
    painter.setClipRect(bounds)
    painter.setFont(font)
    painter.setPen(QColor("#634f5e"))
    painter.drawText(bounds, Qt.AlignmentFlag.AlignCenter, text)
    painter.end()
    return image


def _manga_icon(category: IconCategory, suffix: str, side: int) -> QImage:
    return _labelled_icon(category, suffix, side, bundled_font_family())


def _windows_icon(_category: IconCategory, suffix: str, _side: int) -> QImage:
    return association_icon(suffix)


DrawIcon = Callable[[IconCategory, str, int], QImage]
_STYLES: dict[str, tuple[str, DrawIcon | None]] = {
    "default": ("appearance.default", None),
    "shoujo_manga": ("file_icons.style_manga", _manga_icon),
    "windows_association": ("file_icons.style_windows_association", _windows_icon),
}
FILE_ICON_STYLES = {identifier: label for identifier, (label, _) in _STYLES.items()}


@lru_cache(maxsize=96)
def _read_icon(path: Path, mtime_ns: int, size: int) -> QImage:
    # Metadata is part of the cache key so an image repaired in place is reloaded.
    try:
        with path.open("rb") as stream:
            return ImageQt.ImageQt(decode_file_icon(stream.read(MAX_FILE_ICON_BYTES + 1)))
    except OSError, ValueError:
        return QImage()


def _fit(image: QImage, side: int) -> QImage:
    if image.isNull():
        return image
    if image.hasAlphaChannel():
        alpha = image.convertToFormat(QImage.Format.Format_Alpha8)
        mask = Image.frombytes(
            "L",
            (alpha.width(), alpha.height()),
            bytes(alpha.constBits()),
            "raw",
            "L",
            alpha.bytesPerLine(),
            1,
        )
        if (bounds := mask.getbbox()) is None:
            return QImage()
        left, top, right, bottom = bounds
        image = image.copy(left, top, right - left, bottom - top)
    edge = max(1, int(side // FILE_ICON_SCALE))
    scaled = image.scaled(
        edge, edge, Qt.AspectRatioMode.KeepAspectRatio, Qt.TransformationMode.SmoothTransformation
    )
    canvas = _surface(side)
    painter = QPainter(canvas)
    painter.drawImage((side - scaled.width()) // 2, (side - scaled.height()) // 2, scaled)
    painter.end()
    return canvas


@lru_cache(maxsize=80)
def _style_icon(draw: DrawIcon, category: IconCategory, suffix: str, side: int) -> QImage:
    # Normalize all registered styles after rendering, including assets with transparent padding.
    return _fit(draw(category, suffix, side), side)


class FileIconRenderer:
    """Draw extension icons on the GUI thread independently of the interface theme."""

    def __init__(self, store: FileIconStore) -> None:
        self.store = store
        self.associations = DeferredAssociationIcons()

    def icon(
        self,
        filename: str,
        size: int,
        ratio: float,
        settings: FileIconSettings,
        pending: dict[str, bytes] | None = None,
        *,
        media_kind: MediaKind | None = None,
        defer_association: bool = False,
    ) -> QPixmap:
        side = max(1, ceil(size * ratio))
        category, suffix = classify(filename, settings.overrides, media_kind=media_kind)
        incoming = pending or {}
        mappings = settings.custom_icons | incoming if incoming else settings.custom_icons
        rule = match_custom_suffix(filename, suffix, mappings)
        if rule is not None:
            image = _fit(
                self._custom_image(settings.custom_icons.get(rule), incoming.get(rule)), side
            )
            if not image.isNull():
                return _pixmap(image, ratio)
        _, draw = _STYLES.get(settings.style, _STYLES["default"])
        if draw is not None:
            if defer_association and draw is _windows_icon:
                image = _fit(self.associations.image(suffix), side)
            else:
                image = _style_icon(draw, category, suffix, side)
            if not image.isNull():
                return _pixmap(image, ratio)
        return QPixmap()

    def _custom_image(self, resource: str | None, payload: bytes | None) -> QImage:
        if payload is not None:
            try:
                return ImageQt.ImageQt(decode_file_icon(payload))
            except OSError, ValueError:
                return QImage()
        if resource is not None and (path := self.store.resolve_icon(resource)) is not None:
            try:
                status = path.stat()
                return _read_icon(path, status.st_mtime_ns, status.st_size)
            except OSError:
                pass
        return QImage()
