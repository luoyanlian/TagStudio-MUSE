# SPDX-FileCopyrightText: (c) TagStudio Contributors
# SPDX-License-Identifier: GPL-3.0-only


from pathlib import Path
from typing import override

from PySide6.QtCore import QPoint, Qt, Signal
from PySide6.QtGui import QMouseEvent
from PySide6.QtWidgets import QApplication, QLabel, QWidget


class FileOpenerLabel(QLabel):
    path_clicked = Signal(Path)

    def __init__(self, parent: QWidget | None = None) -> None:
        """Initialize the FileOpenerLabel.

        Args:
            parent (QWidget, optional): The parent widget. Defaults to None.
        """
        self.filepath: Path | None = None
        self._press_position: QPoint | None = None

        super().__init__(parent)

    def set_file_path(self, filepath: Path | None) -> None:
        """Set the filepath to open.

        Args:
            filepath (Path): The path to the file to open.
        """
        self.filepath = filepath
        self._press_position = None

    @override
    def mousePressEvent(self, ev: QMouseEvent) -> None:
        if ev.button() == Qt.MouseButton.LeftButton and self.filepath is not None:
            self._press_position = ev.position().toPoint()
        super().mousePressEvent(ev)

    @override
    def mouseReleaseEvent(self, ev: QMouseEvent) -> None:
        super().mouseReleaseEvent(ev)
        position, self._press_position = self._press_position, None
        cursor = ev.position().toPoint()
        if (
            ev.button() == Qt.MouseButton.LeftButton
            and self.filepath is not None
            and position is not None
            and self.rect().contains(cursor)
            and (cursor - position).manhattanLength() < QApplication.startDragDistance()
        ):
            self.path_clicked.emit(self.filepath)
