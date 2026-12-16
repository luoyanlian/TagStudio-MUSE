# SPDX-FileCopyrightText: (c) TagStudio Contributors
# SPDX-License-Identifier: GPL-3.0-only
"""Application-local intake prompt and collection browser."""

from typing import override

from PySide6.QtCore import QEvent, QLocale, Qt, Signal
from PySide6.QtGui import QColor, QPainter
from PySide6.QtWidgets import (
    QAbstractItemView,
    QApplication,
    QDialog,
    QFrame,
    QHBoxLayout,
    QHeaderView,
    QLabel,
    QMenu,
    QPushButton,
    QTableWidget,
    QTableWidgetItem,
    QVBoxLayout,
    QWidget,
)

from tagstudio.core.library.alchemy.collections_new import Batch, local_date
from tagstudio.i18n.translations import Translations


def size_text(size: int | None) -> str:
    if size is None:
        return Translations["intake.unknown"]
    return QLocale(Translations.current_language).formattedDataSize(size, 2)


class Reminder(QWidget):
    def __init__(self, parent):
        super().__init__(parent)
        row = QHBoxLayout(self)
        row.setContentsMargins(0, 0, 0, 0)
        self.dismiss = QPushButton("×")
        self.dismiss.setAccessibleName(Translations["intake.dismiss"])
        self.dismiss.setToolTip(Translations["intake.dismiss"])
        self.dismiss.setFixedWidth(self.fontMetrics().height() + 10)
        self.alert = QPushButton(Translations["intake.alert"])
        for button in (self.dismiss, self.alert):
            row.addWidget(button)
            button.setCursor(Qt.CursorShape.PointingHandCursor)
        self._color = ""
        self.update_color()
        self.hide()

    def update_color(self):
        dark = self.window().palette().window().color().lightness() < 130
        color = "#ff747b" if dark else "#bc1727"
        if color != self._color:
            self._color = color
            for button in (self.dismiss, self.alert):
                button.setStyleSheet(
                    "QPushButton { background:transparent; color:"
                    + color
                    + "; border:none; padding:2px; font-weight:bold; }"
                    "QPushButton:hover, QPushButton:focus {text-decoration:underline;}"
                )

    @override
    def changeEvent(self, event):
        super().changeEvent(event)
        if hasattr(self, "_color") and event.type() == QEvent.Type.PaletteChange:
            self.update_color()

    @override
    def showEvent(self, event):
        self.update_color()
        super().showEvent(event)


class IntakePrompt(QWidget):
    chosen = Signal(str)

    def __init__(self, parent, name):
        super().__init__(parent)
        self.name = name
        self.setObjectName("intake_overlay")
        self.setGeometry(parent.rect())
        outer = QVBoxLayout(self)
        box = QFrame(self)
        box.setObjectName("intake_prompt")
        box.setStyleSheet(
            "QFrame#intake_prompt { background:palette(window); border:1px solid palette(mid); "
            "border-radius:10px; }"
        )
        outer.addWidget(box, 0, Qt.AlignmentFlag.AlignCenter)
        panel = QVBoxLayout(box)
        panel.setContentsMargins(22, 18, 22, 18)
        panel.setSpacing(14)
        title = QLabel(Translations["intake.title"])
        font = title.font()
        font.setBold(True)
        title.setFont(font)
        panel.addWidget(title)
        self.info = QLabel()
        self.info.setTextFormat(Qt.TextFormat.PlainText)
        self.info.setWordWrap(True)
        panel.addWidget(self.info)
        row = QHBoxLayout()
        panel.addLayout(row)
        for name, key in (
            ("manage", "intake.manage"),
            ("save", "intake.save"),
            ("cancel", "management.cancel"),
        ):
            button = QPushButton(Translations[key])
            button.setObjectName("intake_" + name)
            button.setProperty("themePrimary", "true" if name == "manage" else "false")
            button.clicked.connect(lambda checked=False, n=name: self.chosen.emit(n))
            row.addWidget(button)
        self.error = QLabel()
        self.error.hide()
        panel.addWidget(self.error)
        self.setFocusPolicy(Qt.FocusPolicy.StrongFocus)
        self._previous = QApplication.focusWidget()
        QApplication.instance().installEventFilter(self)

    def display(self, batch: Batch):
        self.batch = batch
        self.info.setText(
            Translations.format(
                "intake.info", name=self.name, count=batch.count, size=size_text(batch.size)
            )
        )
        if not self.isVisible():
            self.show()
            self.setFocus()
        self.raise_()

    def release(self):
        QApplication.instance().removeEventFilter(self)
        self.hide()
        self.deleteLater()
        from shiboken6 import isValid

        if self._previous is not None and isValid(self._previous):
            self._previous.setFocus()

    @override
    def paintEvent(self, event):
        with QPainter(self) as painter:
            painter.fillRect(self.rect(), QColor(0, 0, 0, 142))

    @override
    def eventFilter(self, obj, event):
        kind = event.type()
        window = self.parentWidget()
        if obj is window:
            if kind == QEvent.Type.Resize:
                self.setGeometry(window.rect())
            if kind == QEvent.Type.Close and not QApplication.instance().isSavingSession():
                event.ignore()
                return True
        if kind == QEvent.Type.Shortcut and (
            obj is window or window.isAncestorOf(obj)
            if isinstance(obj, QWidget)
            else QApplication.activeWindow() is window
        ):
            return True
        if (
            isinstance(obj, QWidget)
            and obj.window() is window
            and obj is not self
            and not self.isAncestorOf(obj)
        ):
            if kind in (
                QEvent.Type.KeyPress,
                QEvent.Type.KeyRelease,
                QEvent.Type.MouseButtonPress,
                QEvent.Type.MouseButtonRelease,
                QEvent.Type.Wheel,
                QEvent.Type.ContextMenu,
                QEvent.Type.DragEnter,
                QEvent.Type.Drop,
                QEvent.Type.MouseButtonDblClick,
            ):
                return True
            if kind == QEvent.Type.FocusIn:
                self.setFocus()
        return False


class Cell(QTableWidgetItem):
    def __lt__(self, other):
        return self.data(Qt.ItemDataRole.UserRole) < other.data(Qt.ItemDataRole.UserRole)


class Manager(QDialog):
    chosen = Signal(str, object)

    def __init__(self, parent):
        super().__init__(parent)
        self.setWindowTitle(Translations["intake.manager"])
        self.resize(max(720, self.fontMetrics().horizontalAdvance("0" * 72)), 400)
        layout = QVBoxLayout(self)
        table = self.table = QTableWidget(0, 4)
        table.setHorizontalHeaderLabels(
            [Translations["intake." + k] for k in ("date", "last", "count", "size")]
        )
        table.verticalHeader().hide()
        table.setSelectionMode(QAbstractItemView.SelectionMode.SingleSelection)
        table.setSelectionBehavior(QAbstractItemView.SelectionBehavior.SelectRows)
        table.setEditTriggers(QAbstractItemView.EditTrigger.NoEditTriggers)
        table.setContextMenuPolicy(Qt.ContextMenuPolicy.CustomContextMenu)
        table.customContextMenuRequested.connect(self.menu)
        table.itemDoubleClicked.connect(lambda _: self.invoke("open"))
        table.horizontalHeader().setSectionResizeMode(QHeaderView.ResizeMode.ResizeToContents)
        table.horizontalHeader().setStretchLastSection(True)
        table.sortItems(0, Qt.SortOrder.DescendingOrder)
        layout.addWidget(table)
        row = QHBoxLayout()
        layout.addLayout(row)
        self.actions = {}
        for name in ("all", "exit", "clear", "open"):
            if name == "clear":
                row.addStretch()
            button = QPushButton(Translations["intake." + name])
            button.setAutoDefault(False)
            button.clicked.connect(lambda checked=False, n=name: self.invoke(n))
            self.actions[name] = button
            row.addWidget(button)
        table.itemSelectionChanged.connect(self.selection)
        self.selection()

    def selection(self):
        for name in ("clear", "open"):
            self.actions[name].setEnabled(bool(self.table.selectedItems()))

    def populate(self, records):
        table = self.table
        table.setSortingEnabled(False)
        table.clearContents()
        table.setRowCount(len(records))
        for index, batch in enumerate(records):
            values = (batch.recorded, batch.managed, batch.count, batch.size)
            labels = (
                local_date(batch.recorded)
                if batch.recorded is not None
                else Translations["intake.legacy"],
                local_date(batch.managed)
                if batch.managed is not None
                else Translations["intake.never"],
                str(batch.count),
                size_text(batch.size),
            )
            for col, (value, label) in enumerate(zip(values, labels, strict=True)):
                cell = Cell(label)
                cell.setData(
                    Qt.ItemDataRole.UserRole, value if value is not None else float("-inf")
                )
                cell.batch = batch
                if col >= 2:
                    cell.setTextAlignment(
                        Qt.AlignmentFlag.AlignRight | Qt.AlignmentFlag.AlignVCenter
                    )
                table.setItem(index, col, cell)
        table.setSortingEnabled(True)
        self.selection()

    def invoke(self, action):
        items = self.table.selectedItems()
        if items or action in ("all", "exit"):
            self.chosen.emit(action, items[0].batch if items else None)

    def menu(self, pos):
        item = self.table.itemAt(pos)
        if not item:
            return
        self.table.selectRow(item.row())
        menu = QMenu(self)
        for name in ("open", "clear"):
            menu.addAction(
                Translations["intake." + name], lambda checked=False, n=name: self.invoke(n)
            )
        menu.exec(self.table.viewport().mapToGlobal(pos))
        menu.deleteLater()
