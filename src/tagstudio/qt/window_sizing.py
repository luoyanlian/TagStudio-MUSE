# SPDX-FileCopyrightText: (c) TagStudio Contributors
# SPDX-License-Identifier: GPL-3.0-only

"""Size application windows after the style and any title ribbon have been applied."""

from PySide6.QtCore import QSize, Qt
from PySide6.QtWidgets import QDialog, QHeaderView, QMainWindow, QWidget


def fit_window_content(window: QWidget) -> None:
    if (
        window.windowType() not in (Qt.WindowType.Window, Qt.WindowType.Dialog)
        or not (
            type(window).__module__.startswith("tagstudio.qt.")
            or (type(window) is QDialog and window.property("tagstudioWindow"))
        )
        or window.isMaximized()
        or window.isFullScreen()
        or not (layout := window.layout())
    ):
        return

    # Qt uses logical pixels. Leave space for non-client borders before the
    # Windows backend has reported the final native frame margins.
    frame = window.frameGeometry().size() - window.size()
    available = window.screen().availableGeometry().size() - frame.expandedTo(QSize(16, 44))
    layout.activate()
    minimum = layout.totalMinimumSize().expandedTo(window.minimumSize())
    available = available.boundedTo(window.maximumSize())
    target = window.size().expandedTo(minimum).boundedTo(available)
    if isinstance(window, QMainWindow):
        # Keep splitter restoration intact. If the display cannot fit even
        # the minimum width, leave sizing to the native window manager.
        if minimum.width() <= available.width():
            window.resize(window.size().boundedTo(available))
        return
    if layout.hasHeightForWidth():
        # Count wrapped labels but do not force lists to their preferred
        # height. They have their own scroll bars.
        height = layout.totalMinimumHeightForWidth(target.width())
        if height > available.height():
            for width in range(target.width() + 48, available.width() + 48, 48):
                width = min(width, available.width())
                candidate = layout.totalMinimumHeightForWidth(width)
                if candidate < height:
                    height = candidate
                    target.setWidth(width)
                if height <= available.height():
                    break
        target.setHeight(max(target.height(), height))
        minimum.setWidth(max(minimum.width(), min(target.width(), layout.sizeHint().width())))
        minimum.setHeight(max(minimum.height(), height))
        window.setMinimumSize(minimum.boundedTo(available))
    window.resize(target.boundedTo(available))


def fit_header_text(header: QHeaderView) -> None:
    """Keep the user's wider columns and allow the view to scroll when needed."""
    for index in range(header.count()):
        if header.sectionSize(index) < header.sectionSizeHint(index):
            header.resizeSection(index, header.sectionSizeHint(index))
