# SPDX-FileCopyrightText: (c) TagStudio Contributors
# SPDX-License-Identifier: GPL-3.0-only

from typing import override

from PySide6.QtCore import QEvent, QSignalBlocker, QSize, Qt, Signal
from PySide6.QtWidgets import (
    QBoxLayout,
    QComboBox,
    QHBoxLayout,
    QLabel,
    QPushButton,
    QSizePolicy,
    QSpinBox,
    QWidget,
)

from tagstudio.i18n.translations import Translations
from tagstudio.qt.app_settings import DEFAULT_SEARCH_PAGE_SIZE, SEARCH_PAGE_SIZES, SearchPageSize


class Pagination(QWidget):
    """Navigation and display preferences for the current result set."""

    index = Signal(int)
    page_size_changed = Signal(object)

    def __init__(
        self, parent: QWidget | None = None, *, page_size: SearchPageSize = DEFAULT_SEARCH_PAGE_SIZE
    ):
        super().__init__(parent)
        self.current_page_index = 0
        self.page_count = 0
        self._total_count = 0
        self.setHidden(True)
        # When the controls wrap, the horizontal status stretch becomes vertical.
        # Keep spare vertical space in the grid, even for a two-row footer.
        self.setSizePolicy(QSizePolicy.Policy.Preferred, QSizePolicy.Policy.Maximum)
        self._rows = QBoxLayout(QBoxLayout.Direction.LeftToRight, self)
        self._rows.setContentsMargins(0, 6, 0, 0)
        self._status = QWidget(self)
        self._status_layout = QHBoxLayout(self._status)
        self._status_layout.setContentsMargins(0, 0, 0, 0)
        self._navigation = QWidget(self)
        navigation = QHBoxLayout(self._navigation)
        navigation.setContentsMargins(0, 0, 0, 0)

        self.summary = QLabel(self)
        self.summary.setWordWrap(True)
        self.prev_button = QPushButton(Translations["home.search_page_previous"], self)
        self.current_page_field = QSpinBox(self)
        self.current_page_field.setButtonSymbols(QSpinBox.ButtonSymbols.NoButtons)
        self._fit_page_number()
        self.current_page_field.setKeyboardTracking(False)
        self.current_page_field.setAccessibleName(Translations["home.search_page_current"])
        self.next_button = QPushButton(Translations["home.search_page_next"], self)

        self.page_size_field = QComboBox(self)
        for size in SEARCH_PAGE_SIZES:
            self.page_size_field.addItem(str(size), size)
        self.page_size_field.addItem(Translations["pagination.unlimited"], "unlimited")
        self.set_page_size(page_size)
        self.page_size_field.setAccessibleName(Translations["settings.page_size"])
        size_label = QLabel(Translations["settings.page_size"], self)
        size_label.setBuddy(self.page_size_field)

        self._status_layout.addWidget(self.summary)
        self._status_layout.addStretch(1)
        for widget in (
            self.prev_button,
            self.current_page_field,
            self.next_button,
            size_label,
            self.page_size_field,
        ):
            navigation.addWidget(widget)
        self._rows.addWidget(self._status, 1)
        self._rows.addWidget(self._navigation, 0, Qt.AlignmentFlag.AlignRight)
        self.prev_button.clicked.connect(lambda: self._goto_page(self.current_page_index - 1))
        self.next_button.clicked.connect(lambda: self._goto_page(self.current_page_index + 1))
        self.current_page_field.valueChanged.connect(lambda value: self._goto_page(value - 1))
        self.page_size_field.currentIndexChanged.connect(
            lambda: self.page_size_changed.emit(self.page_size_field.currentData())
        )

    def add_center_widget(self, widget: QWidget) -> None:
        self._status_layout.addWidget(widget, 0, Qt.AlignmentFlag.AlignCenter)
        self._status_layout.addStretch(1)

    def add_result_action(self, button: QPushButton) -> None:
        self._status_layout.insertWidget(1, button)

    def _fit_page_number(self) -> None:
        # QSpinBox.sizeHint() otherwise shrinks when its range changes to 1..1.
        # Include room for the padding in the minimal black theme.
        field = self.current_page_field
        field.setFixedWidth(field.fontMetrics().horizontalAdvance("000000") + 32)
        # Reserve the same summary width in every mode for a given result set.
        maximum = (self._total_count + SEARCH_PAGE_SIZES[0] - 1) // SEARCH_PAGE_SIZES[0]
        summary = Translations.format(
            "home.search_page_summary",
            page=f"{maximum:,}",
            pages=f"{maximum:,}",
            count=f"{self._total_count:,}",
        )
        measure = self.summary.fontMetrics().horizontalAdvance
        self.summary.setMinimumWidth(max(measure(line) for line in summary.splitlines()) + 2)

    @override
    def minimumSizeHint(self) -> QSize:
        hint = super().minimumSizeHint()
        # The result controls can use two rows. Their combined one-row width
        # must not become the file grid's minimum width when the first page loads.
        hint.setWidth(
            max(self._status.minimumSizeHint().width(), self._navigation.minimumSizeHint().width())
            + self._rows.contentsMargins().left()
            + self._rows.contentsMargins().right()
        )
        return hint

    @override
    def event(self, event: QEvent) -> bool:
        handled = super().event(event)
        if event.type() == QEvent.Type.FontChange and hasattr(self, "current_page_field"):
            self._fit_page_number()
        if hasattr(self, "_navigation") and event.type() in (
            QEvent.Type.Resize,
            QEvent.Type.LayoutRequest,
            QEvent.Type.Show,
        ):
            self._fit_rows()
        return handled

    def _fit_rows(self) -> None:
        margins = self._rows.contentsMargins()
        available = self.width() - margins.left() - margins.right()
        combined = (
            self._status.sizeHint().width()
            + self._navigation.sizeHint().width()
            + self._rows.spacing()
        )
        direction = (
            QBoxLayout.Direction.TopToBottom
            if combined > available
            else QBoxLayout.Direction.LeftToRight
        )
        if self._rows.direction() != direction:
            self._rows.setDirection(direction)

    def update_buttons(
        self,
        page_count: int,
        index: int,
        *,
        emit: bool = True,
        total_count: int = 0,
    ) -> None:
        self.page_count = page_count
        self._total_count = total_count
        self._fit_page_number()
        self.current_page_index = min(max(0, index), max(0, page_count - 1))
        page = self.current_page_index + 1 if page_count else 0
        with QSignalBlocker(self.current_page_field):
            self.current_page_field.setRange(int(bool(page_count)), page_count)
            self.current_page_field.setValue(page)
        self.current_page_field.setEnabled(page_count > 1)
        self.prev_button.setEnabled(self.current_page_index > 0)
        self.next_button.setEnabled(self.current_page_index + 1 < page_count)
        self.summary.setText(
            Translations.format(
                "home.search_page_summary",
                page=f"{page:,}",
                pages=f"{page_count:,}",
                count=f"{total_count:,}",
            )
        )
        self.show()
        if emit and page_count:
            self.index.emit(self.current_page_index)

    def set_page_size(self, page_size: SearchPageSize) -> None:
        with QSignalBlocker(self.page_size_field):
            index = self.page_size_field.findData(page_size)
            if index < 0:
                index = self.page_size_field.findData(DEFAULT_SEARCH_PAGE_SIZE)
            self.page_size_field.setCurrentIndex(index)

    def _goto_page(self, index: int) -> None:
        if 0 <= index < self.page_count and index != self.current_page_index:
            self.index.emit(index)
