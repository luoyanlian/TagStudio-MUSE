# SPDX-FileCopyrightText: (c) TagStudio Contributors
# SPDX-License-Identifier: GPL-3.0-only

from dataclasses import dataclass

from PySide6.QtCore import Qt, QTimer
from PySide6.QtWidgets import QLabel, QProgressBar, QVBoxLayout, QWidget


@dataclass(frozen=True)
class LoadingStep:
    label: str
    completed: int = 0
    total: int = 0


class LoadingProgress(QWidget):
    """Show the most recent active operation inside the main window."""

    def __init__(self, parent: QWidget) -> None:
        super().__init__(parent)
        self.setObjectName("loadingProgress")
        self._tasks: dict[object, LoadingStep] = {}
        self.bar = QProgressBar(self)
        self.label = QLabel(self)
        self.label.setTextFormat(Qt.TextFormat.PlainText)
        self.label.setWordWrap(True)
        layout = QVBoxLayout(self)
        layout.setContentsMargins(0, 0, 0, 0)
        layout.setSpacing(2)
        layout.addWidget(self.bar)
        layout.addWidget(self.label)
        self.hide()

        self._delay = QTimer(self)
        self._delay.setSingleShot(True)
        self._delay.setInterval(150)
        self._delay.timeout.connect(self.show)

    def begin(self, token: object, step: LoadingStep) -> None:
        self._tasks[token] = step
        self._display_current()
        if self.isHidden() and not self._delay.isActive():
            self._delay.start()

    def report(self, token: object, step: LoadingStep) -> None:
        if token in self._tasks:
            self._tasks[token] = step
            self._display_current()

    def finish(self, token: object) -> None:
        self._tasks.pop(token, None)
        if not self._tasks:
            self._delay.stop()
            self.hide()
        else:
            self._display_current()

    def _display_current(self) -> None:
        step = self._tasks[next(reversed(self._tasks))]
        self.label.setText(step.label)
        self.bar.setAccessibleName(step.label)
        self.bar.setRange(0, step.total)
        self.bar.setTextVisible(step.total > 0)
        if step.total > 0:
            self.bar.setValue(step.completed)
