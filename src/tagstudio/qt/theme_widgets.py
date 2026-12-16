# SPDX-FileCopyrightText: (c) TagStudio Contributors
# SPDX-License-Identifier: GPL-3.0-only

"""Draw the reusable ribbon headings and stationery details at Qt's logical size."""

import sys
from functools import lru_cache
from pathlib import Path
from typing import override
from weakref import WeakKeyDictionary

from PySide6.QtCore import QPointF, QRectF, Qt, Signal
from PySide6.QtGui import (
    QColor,
    QLinearGradient,
    QPainter,
    QPainterPath,
    QPen,
    QPixmap,
    QPolygonF,
    QRegion,
)
from PySide6.QtSvg import QSvgRenderer
from PySide6.QtWidgets import QApplication, QFrame, QLabel, QMenu, QWidget

from tagstudio.qt.appearance import background_surface
from tagstudio.qt.themes import (
    MINIMAL_BLACK_ASSETS,
    SAKURA_ASSETS,
    SHOUJO_ASSETS,
    SakuraStyle,
    blend,
    minimal_black_enabled,
    sakura_style,
    shoujo_enabled,
)

PAPER = "#fff5f7"
_svg_renderers: WeakKeyDictionary[QApplication, dict[Path, QSvgRenderer]] = WeakKeyDictionary()


def _theme_svg(path: Path) -> QSvgRenderer:
    app = QApplication.instance()
    assert isinstance(app, QApplication)
    # PySide destroys these QObjects when Qt shuts down, even if Python still has a wrapper.
    renderers = _svg_renderers.setdefault(app, {})
    if path not in renderers:
        renderers[path] = QSvgRenderer(str(path), app)
    return renderers[path]


def _asset(name: str) -> QSvgRenderer:
    return _theme_svg(SHOUJO_ASSETS / f"{name}.svg")


@lru_cache(maxsize=4)
def _paper_tile(ratio: float, *, dots: str = "pink") -> QPixmap:
    tile = QPixmap(round(8 * ratio), round(8 * ratio))
    tile.setDevicePixelRatio(ratio)
    tile.fill(Qt.GlobalColor.transparent)
    painter = QPainter(tile)
    painter.setRenderHint(QPainter.RenderHint.Antialiasing)
    painter.setPen(Qt.PenStyle.NoPen)
    painter.setBrush(QColor(255, 255, 255, 180) if dots == "white" else QColor(218, 130, 158, 32))
    painter.drawEllipse(QPointF(2, 2), 0.65, 0.65)
    painter.drawEllipse(QPointF(6, 6), 0.65, 0.65)
    painter.end()
    return tile


def draw_screentone(
    painter: QPainter, owner: QWidget, bounds: QRectF, *, surface_opacity: int = 100
) -> None:
    if style := sakura_style():
        base = QColor(blend(style.accent, "#ffffff", 0.61))
        painter.fillRect(bounds, background_surface(base, surface_opacity))
        painter.drawTiledPixmap(
            bounds, _sakura_tile(owner.devicePixelRatioF(), style.accent, style.lavender)
        )
    else:
        painter.drawTiledPixmap(bounds, _paper_tile(owner.devicePixelRatioF()))


def _painted_surface(owner: QWidget, value: str) -> QColor:
    opacity = owner.window().property("backgroundSurfaceOpacity")
    if not isinstance(opacity, int):
        return QColor(value)
    # Draw only a small decorative fill over its existing parent surface.
    return background_surface(QColor(value), 18)


def _sakura_asset(name: str) -> QSvgRenderer:
    return _theme_svg(SAKURA_ASSETS / f"{name}.svg")


def draw_motif(painter: QPainter, name: str, bounds: QRectF) -> None:
    renderer = _sakura_asset(name)
    natural = renderer.viewBoxF().size()
    if natural.isEmpty() or bounds.isEmpty():
        return
    fitted = natural.scaled(bounds.size(), Qt.AspectRatioMode.KeepAspectRatio)
    target = QRectF(0, 0, fitted.width(), fitted.height())
    target.moveCenter(bounds.center())
    renderer.render(painter, target)


def _heart(painter: QPainter, x: float, y: float, radius: float, fill: QColor) -> None:
    path = QPainterPath(QPointF(x, y + radius * 0.87))
    path.cubicTo(
        x - radius * 2.0,
        y - radius * 0.3,
        x - radius * 0.65,
        y - radius * 1.4,
        x,
        y - radius * 0.65,
    )
    path.cubicTo(
        x + radius * 0.65,
        y - radius * 1.4,
        x + radius * 2.0,
        y - radius * 0.3,
        x,
        y + radius * 0.87,
    )
    painter.setBrush(fill)
    painter.drawPath(path)


@lru_cache(maxsize=8)
def _sakura_tile(ratio: float, accent: str, lavender: str) -> QPixmap:
    tile = QPixmap(round(490 * ratio), round(332 * ratio))
    tile.setDevicePixelRatio(ratio)
    tile.fill(Qt.GlobalColor.transparent)
    painter = QPainter(tile)
    painter.setRenderHint(QPainter.RenderHint.Antialiasing)
    painter.setPen(Qt.PenStyle.NoPen)
    painter.setBrush(QColor(255, 255, 255, 220))
    for row, y in enumerate(range(8, 332, 20)):
        for x in range(8 + (row % 2) * 12, 490, 24):
            painter.drawEllipse(QPointF(x, y), 1.6, 1.6)
    painter.setPen(QPen(QColor(blend(accent, "#a54a6e", 0.32)), 1.1))
    for x, y, color in [
        (121, 61, "#fff8f9"),
        (286, 172, lavender),
        (37, 240, lavender),
        (209, 262, "#fff8f9"),
        (451, 291, "#fff8f9"),
        (381, 96, "#fff8f9"),
    ]:
        _heart(painter, x, y, 8, QColor(color))
    for x, y in [(33, 40), (249, 105), (103, 277), (353, 222), (457, 27)]:
        draw_motif(painter, "flower", QRectF(x, y, 18, 18))
    for x, y in [(208, 32), (98, 151), (396, 147), (292, 288)]:
        draw_motif(painter, "bow", QRectF(x, y, 25, 17))
    painter.end()
    return tile


def _wave(painter: QPainter, bounds: QRectF, color: str, *, waves: int = 3) -> None:
    if bounds.width() <= 0:
        return
    painter.setPen(QPen(QColor(color), 1.6))
    painter.setBrush(Qt.BrushStyle.NoBrush)
    size = bounds.width() / waves
    x, y = bounds.left(), bounds.center().y()
    path = QPainterPath(QPointF(x, y))
    for _ in range(waves):
        path.cubicTo(
            x + size * 0.18, y - bounds.height(), x + size * 0.32, y + bounds.height(), x + size, y
        )
        x += size
    painter.drawPath(path)


def _lace(painter: QPainter, bounds: QRectF, accent: str, *, inverted: bool = False) -> None:
    if bounds.width() < 11:
        return
    painter.save()
    painter.translate(bounds.left(), bounds.bottom() if inverted else bounds.top())
    if inverted:
        painter.scale(1, -1)
    count = max(1, round(bounds.width() / 12))
    step = bounds.width() / count
    edge = QPainterPath(QPointF(0, 0))
    edge.lineTo(0, 3)
    for index in range(count):
        x = index * step
        edge.cubicTo(x + step * 0.22, 10, x + step * 0.78, 10, x + step, 3)
    edge.lineTo(bounds.width(), 0)
    edge.closeSubpath()
    line = QColor(blend(accent, "#ba6988", 0.26))
    painter.setPen(QPen(line, 0.65))
    painter.setBrush(QColor("#fff9fb"))
    painter.drawPath(edge)
    painter.setPen(Qt.PenStyle.NoPen)
    painter.setBrush(QColor(accent))
    for index in range(count):
        painter.drawEllipse(QPointF(step * (index + 0.5), 4.6), 1.1, 0.75)
    painter.restore()


def _sparkle(painter: QPainter, x: float, y: float, radius: float) -> None:
    path = QPainterPath()
    path.moveTo(x, y - radius)
    path.quadTo(x + 1, y - 1, x + radius, y)
    path.quadTo(x + 1, y + 1, x, y + radius)
    path.quadTo(x - 1, y + 1, x - radius, y)
    path.quadTo(x - 1, y - 1, x, y - radius)
    painter.fillPath(path, QColor("#f6da92"))


def _scallops(painter: QPainter, width: int, y: float, offset: int = 4) -> None:
    painter.setPen(QPen(QColor("#ecb9ca"), 0.85))
    for x in range(offset, width - offset - 10, 10):
        painter.drawArc(QRectF(x, y - 3.5, 10, 7), 180 * 16, 180 * 16)


def paint_menu_decoration(owner: QWidget) -> None:
    if not shoujo_enabled() or owner.width() < 730:
        return
    painter = QPainter(owner)
    painter.setRenderHint(QPainter.RenderHint.Antialiasing)
    if style := sakura_style():
        left = max(
            (owner.actionGeometry(action).right() for action in owner.actions()), default=590
        )
        span = owner.width() - left - 12
        if span > 98:
            center = max(left + (112 if span > 196 else 49), owner.width() * 0.51)
            _wave(
                painter,
                QRectF(left + 4, owner.height() / 2 - 4, span - 4, 8),
                blend(style.accent, "#c45283", 0.35),
                waves=max(3, round(span / 49)),
            )
            if span > 196:
                for x in (center - 77, center + 60):
                    draw_motif(painter, "flower", QRectF(x, owner.height() / 2 - 8, 17, 17))
            draw_motif(painter, "bow-header", QRectF(center - 32, 0, 64, owner.height()))
        return
    origin = max(610, owner.width() * 0.68)
    y = owner.height() / 2
    _sparkle(painter, origin - 20, y, 5)
    painter.setPen(Qt.PenStyle.NoPen)
    painter.setBrush(QColor("#efb6ca"))
    painter.save()
    painter.translate(origin, y)
    painter.rotate(-32)
    painter.drawEllipse(QRectF(-5, -2, 10, 4))
    painter.drawEllipse(QRectF(12, 3, 8, 3))
    painter.restore()
    _asset("sakura").render(painter, QRectF(origin + 24, y - 6, 12, 12))


class RibbonHeading(QLabel):
    """The blush heading with the ivory bow used throughout the manga skin."""

    theme_visibility_changed = Signal(bool)

    def __init__(
        self,
        text: str,
        parent: QWidget | None = None,
        *,
        lavender: bool = False,
        details: bool = False,
    ):
        super().__init__(text, parent)
        self.lavender = lavender
        self.details = details
        self.setObjectName("shoujoRibbon")
        self.setIndent(12)
        self.setMinimumHeight(35)
        self.setAlignment(Qt.AlignmentFlag.AlignLeft | Qt.AlignmentFlag.AlignVCenter)
        self.setWordWrap(True)
        self.refresh_interface_theme()

    def refresh_interface_theme(self) -> None:
        self.setMinimumHeight(38 if sakura_style() and self.details else 35)
        active = shoujo_enabled()
        if self.parentWidget() is not None or not active:
            self.setVisible(active)
        self.theme_visibility_changed.emit(active)
        self.update()

    @override
    def paintEvent(self, event) -> None:
        painter = QPainter(self)
        painter.setRenderHint(QPainter.RenderHint.Antialiasing)
        box = QRectF(self.rect()).adjusted(0.7, 2, -1, -4)
        style = sakura_style()
        base = (style.lavender if self.lavender else style.accent) if style else None
        gradient = QLinearGradient(box.topLeft(), box.bottomLeft())
        top = blend(base, "#ffffff", 0.53) if base else "#fcf1ff" if self.lavender else "#fff2f6"
        bottom = base or ("#ead6f6" if self.lavender else "#f6d5e2")
        gradient.setColorAt(0, _painted_surface(self, top))
        gradient.setColorAt(1, _painted_surface(self, bottom))
        painter.setBrush(gradient)
        painter.setPen(
            QPen(
                QColor(
                    blend(base, "#a65073", 0.23)
                    if base
                    else "#dbbae7"
                    if self.lavender
                    else "#e9b7ca"
                ),
                1,
            )
        )
        painter.drawRoundedRect(box, 7, 7)
        text_width = self.fontMetrics().horizontalAdvance(self.text())
        adorn = box.width() > text_width + 76
        if style and adorn and self.details:
            draw_motif(painter, "bow-detail", QRectF(box.right() - 55, 0, 52, self.height()))
        elif style and adorn:
            start = box.left() + text_width + 29
            length = box.right() - start - 53
            _wave(painter, QRectF(start, box.center().y() - 5, length, 10), "#ffffff", waves=2)
            if length > 56:
                painter.setPen(QPen(QColor("#ffffff"), 1.3))
                _heart(
                    painter, start + 17, box.center().y() - 3, 5, QColor(Qt.GlobalColor.transparent)
                )
                draw_motif(
                    painter, "flower", QRectF(box.right() - 76, box.center().y() - 8, 15, 15)
                )
            draw_motif(painter, "bow", QRectF(box.right() - 52, 1, 49, self.height() - 1))
        elif adorn:
            painter.setPen(QPen(QColor("#fefafd"), 1.6))
            painter.drawLine(
                QPointF(box.right() - 111, box.center().y()),
                QPointF(box.right() - 25, box.center().y()),
            )
            _asset("bow").render(painter, QRectF(box.right() - 51, 0, 50, self.height()))
        painter.setPen(self.palette().windowText().color())
        font = self.font()
        font.setBold(True)
        painter.setFont(font)
        painter.drawText(
            box.adjusted(13, 0, -54 if (adorn or not style) and box.width() > 130 else -10, 0),
            Qt.AlignmentFlag.AlignVCenter | Qt.AlignmentFlag.AlignLeft,
            self.text(),
        )
        painter.end()


class LaceTrim(QWidget):
    def __init__(self, parent: QWidget | None = None, *, footer: bool = False):
        super().__init__(parent)
        self.footer = footer
        self.refresh_interface_theme()

    def refresh_interface_theme(self) -> None:
        style = sakura_style()
        self.setFixedHeight(33 if self.footer else 9 if style else 6)
        active = bool(style) if self.footer else shoujo_enabled()
        if self.parentWidget() is not None or not active:
            self.setVisible(active)
        self.update()

    @override
    def paintEvent(self, event) -> None:
        painter = QPainter(self)
        style = sakura_style()
        surface = blend(style.accent, "#fff", 0.66) if style else PAPER
        painter.fillRect(self.rect(), _painted_surface(self, surface))
        painter.setRenderHint(QPainter.RenderHint.Antialiasing)
        if style:
            bounds = QRectF(self.rect()).adjusted(1, 0.5, -1, 0)
            _lace(painter, bounds, style.accent)
            if self.footer:
                lower = bounds.adjusted(0, 0, 0, -17)
                _lace(painter, lower, style.accent, inverted=True)
                draw_motif(painter, "bow-footer", QRectF(self.width() - 102, 1, 54, 32))
        else:
            _scallops(painter, self.width(), 0.8, offset=0)


class EmptyDecoration(QWidget):
    def __init__(self):
        super().__init__()
        self._folder = QSvgRenderer(str(MINIMAL_BLACK_ASSETS / "empty-folder.svg"), self)
        self.refresh_interface_theme()

    def refresh_interface_theme(self) -> None:
        height = 104 if minimal_black_enabled() else 74 if sakura_style() else 31
        self.setFixedHeight(height)
        self.update()

    @override
    def paintEvent(self, event) -> None:
        painter = QPainter(self)
        painter.setRenderHint(QPainter.RenderHint.Antialiasing)
        center = self.width() / 2
        if minimal_black_enabled():
            self._folder.render(painter, QRectF(center - 60, 0, 120, self.height()))
            return
        if sakura_style():
            draw_motif(painter, "bow-empty", QRectF(center - 82, 0, 164, 74))
            return
        _sparkle(painter, center, 13, 10)
        _sparkle(painter, center + 26, 9, 4)
        _asset("sakura").render(painter, QRectF(center - 41, 10, 16, 16))
        painter.setBrush(QColor("#f6c9d8"))
        painter.setPen(Qt.PenStyle.NoPen)
        painter.drawPolygon(
            QPolygonF(
                [
                    QPointF(center + 17, 24),
                    QPointF(center + 23, 19),
                    QPointF(center + 27, 20),
                    QPointF(center + 22, 25),
                ]
            )
        )


class StationeryPanel(QFrame):
    """Paper frame that adds fine lace and a small flower to spare corners."""

    def __init__(self, parent: QWidget | None = None, *, corner_flower: bool = True) -> None:
        super().__init__(parent)
        self._corner_flower = corner_flower

    @override
    def paintEvent(self, event) -> None:
        super().paintEvent(event)
        if not shoujo_enabled():
            return
        painter = QPainter(self)
        painter.setRenderHint(QPainter.RenderHint.Antialiasing)
        show_flower = self._corner_flower and self.width() > 170
        if sakura_style():
            if show_flower:
                draw_motif(painter, "flower", QRectF(self.width() - 32, self.height() - 31, 20, 20))
            return
        _scallops(painter, self.width(), self.height() - 5, offset=14)
        if show_flower:
            _asset("sakura").render(painter, QRectF(self.width() - 27, self.height() - 26, 17, 17))


class SakuraTrim(QWidget):
    def __init__(self):
        super().__init__()
        self.setMinimumHeight(29)
        self.refresh_interface_theme()

    def refresh_interface_theme(self) -> None:
        active = sakura_style() is not None
        if self.parentWidget() is not None or not active:
            self.setVisible(active)
        self.update()

    @override
    def paintEvent(self, event) -> None:
        painter = QPainter(self)
        painter.setRenderHint(QPainter.RenderHint.Antialiasing)
        painter.fillRect(self.rect(), _painted_surface(self, "#fbe0e9"))
        _wave(painter, QRectF(self.rect()).adjusted(2, 5, -2, -5), "#ffffff", waves=3)
        for x in (22, self.width() - 34):
            draw_motif(painter, "flower", QRectF(x, 5, 17, 17))
        painter.setPen(QPen(QColor("#ffffff"), 1.7))
        _heart(painter, self.width() * 0.37, 14, 4, QColor(Qt.GlobalColor.transparent))
        _heart(painter, self.width() * 0.68, 14, 7, QColor(Qt.GlobalColor.transparent))


class SakuraEmptyPanel(QWidget):
    @override
    def paintEvent(self, event) -> None:
        if not (style := sakura_style()):
            return
        painter = QPainter(self)
        painter.setRenderHint(QPainter.RenderHint.Antialiasing)
        width, height = self.width(), self.height()
        panel = QPainterPath()
        panel.addRoundedRect(QRectF(self.rect()), 9, 9)
        painter.setClipPath(panel)
        painter.fillRect(self.rect(), _painted_surface(self, blend(style.accent, "#ffffff", 0.68)))
        painter.setOpacity(0.57)
        painter.drawTiledPixmap(
            QRectF(self.rect()), _paper_tile(self.devicePixelRatioF(), dots="white")
        )
        painter.setOpacity(1)
        outline = QPainterPath(QPointF(0, 34))
        outline.cubicTo(width * 0.08, 19, width * 0.15, 12, width * 0.25, 31)
        outline.cubicTo(width * 0.41, -4, width * 0.52, 14, width * 0.64, 14)
        outline.cubicTo(width * 0.77, 13, width * 0.84, -3, width, 5)
        painter.setPen(QPen(QColor("#fffdfd"), 1.6))
        painter.drawPath(outline)
        trail = QPainterPath(QPointF(0, height - 13))
        trail.cubicTo(width * 0.29, height - 78, width * 0.55, height - 9, width * 0.72, height - 5)
        trail.cubicTo(width * 0.85, height, width * 0.97, height - 23, width, height - 36)
        trail.moveTo(0, height - 32)
        trail.cubicTo(
            width * 0.29, height + 18, width * 0.52, height - 56, width * 0.73, height - 39
        )
        trail.cubicTo(
            width * 1.10, height - 29, width * 0.91, height - 128, width * 0.86, height - 80
        )
        trail.cubicTo(width * 0.81, height - 53, width * 0.97, height - 53, width, height - 104)
        painter.drawPath(trail)
        _heart(painter, width * 0.76, height - 57, 6, QColor("#fffdfd"))
        draw_motif(painter, "flower", QRectF(width - 41, 36, 21, 21))
        draw_motif(painter, "flower", QRectF(22, height - 65, 17, 17))
        draw_motif(painter, "flower", QRectF(39, height - 52, 13, 13))


class PopupDecoration(QWidget):
    def __init__(self, menu: QMenu):
        super().__init__(menu)
        self.setAttribute(Qt.WidgetAttribute.WA_TransparentForMouseEvents)
        self.setFocusPolicy(Qt.FocusPolicy.NoFocus)

    @override
    def paintEvent(self, event) -> None:
        style = sakura_style()
        menu = self.parentWidget()
        if style is None or not isinstance(menu, QMenu):
            return
        painter = QPainter(self)
        painter.setRenderHint(QPainter.RenderHint.Antialiasing)
        _lace(painter, QRectF(8, 3, self.width() - 16, 8), style.accent)
        _lace(
            painter,
            QRectF(8, self.height() - 11, self.width() - 16, 8),
            style.accent,
            inverted=True,
        )
        painter.setPen(QPen(QColor(blend(style.accent, "#ab4e74", 0.3)), 0.9))
        for action in menu.actions():
            if not action.isSeparator() or not action.isVisible():
                continue
            box = menu.actionGeometry(action)
            if not box.isValid():
                continue
            y = box.center().y()
            painter.drawLine(14, y, self.width() - 14, y)
            draw_motif(painter, "bow-footer", QRectF(self.width() / 2 - 15, y - 9, 30, 19))
        actions = menu.actions()
        if (
            actions
            and actions[-1].menu() is None
            and (last := menu.actionGeometry(actions[-1])).isValid()
        ):
            draw_motif(painter, "flower", QRectF(self.width() - 22, last.bottom() - 15, 14, 14))


def style_theme_popup(popup: QWidget, *, decorate: bool = True) -> None:
    if not isinstance(popup, QMenu) and popup.windowType() != Qt.WindowType.Popup:
        return
    overlay = popup.findChild(PopupDecoration)
    use_sakura = sakura_style() is not None
    if not use_sakura and overlay is not None:
        overlay.hide()
    radius = 12 if use_sakura else 5 if minimal_black_enabled() else 0
    if not radius:
        if popup.property("tagstudioRoundedPopup"):
            popup.setProperty("tagstudioRoundedPopup", None)
            original = popup.property("tagstudioOriginalMask")
            popup.setMask(original if isinstance(original, QRegion) else QRegion())
            popup.setProperty("tagstudioOriginalMask", None)
        return
    if not popup.property("tagstudioRoundedPopup"):
        popup.setProperty("tagstudioOriginalMask", popup.mask())
        popup.setProperty("tagstudioRoundedPopup", "true")
    path = QPainterPath()
    path.addRoundedRect(QRectF(popup.rect()), radius, radius)
    region = QRegion(path.toFillPolygon().toPolygon())
    if not region.isEmpty() and region != popup.mask():
        popup.setMask(region)
    if not use_sakura or not isinstance(popup, QMenu) or not popup.isVisible():
        return
    if overlay is None:
        if not decorate:
            return
        overlay = PopupDecoration(popup)
    overlay.setGeometry(popup.rect())
    overlay.show()
    overlay.raise_()


def set_window_caption(
    widget: QWidget, style: SakuraStyle | None, *, minimal_black: bool = False
) -> bool:
    from PySide6.QtGui import QGuiApplication

    if sys.platform != "win32" or QGuiApplication.platformName() != "windows":
        return False
    import ctypes

    if not widget.windowTitle() or widget.windowFlags() & Qt.WindowType.FramelessWindowHint:
        return False
    hwnd = ctypes.c_void_p(int(widget.winId()))
    border, caption, text = 34, 35, 36  # DWMWINDOWATTRIBUTE
    colors: tuple[str | None, str | None, str | None] = (None, None, None)
    if style:
        colors = (
            blend(style.accent, "#a65073", 0.23),
            blend(style.accent, "#fff", 0.60),
            style.ink,
        )
    elif minimal_black:
        colors = ("#d4d4d4", "#fafafa", "#151515")
    caption_applied = False
    for attribute, color in zip((border, caption, text), colors, strict=True):
        pixel = QColor(color) if color else None
        value = ctypes.c_uint32(
            0xFFFFFFFF if pixel is None else pixel.red() | pixel.green() << 8 | pixel.blue() << 16
        )
        result = ctypes.windll.dwmapi.DwmSetWindowAttribute(
            hwnd, attribute, ctypes.byref(value), ctypes.sizeof(value)
        )
        if attribute == caption:
            caption_applied = result == 0
    return caption_applied
