# SPDX-FileCopyrightText: (c) TagStudio Contributors
# SPDX-License-Identifier: GPL-3.0-only

from PySide6.QtCore import Qt
from PySide6.QtWidgets import (
    QDialog,
    QDialogButtonBox,
    QLabel,
    QLineEdit,
    QListWidget,
    QListWidgetItem,
    QVBoxLayout,
    QWidget,
)

from tagstudio.i18n.translations import Translations


class RemoveTagsDialog(QDialog):
    """Select existing associations to remove from the active selection."""

    def __init__(self, labels: dict[int, str], parent: QWidget):
        super().__init__(parent)
        self.setWindowTitle(Translations["tags.remove_from_selection"])
        self.resize(440, 400)
        layout = QVBoxLayout(self)
        description = QLabel(Translations["tags.remove_description"])
        description.setWordWrap(True)
        layout.addWidget(description)
        search = QLineEdit()
        search.setPlaceholderText(Translations["home.search_tags"])
        layout.addWidget(search)
        self._items = QListWidget()
        layout.addWidget(self._items)
        for tag_id, name in sorted(labels.items(), key=lambda pair: pair[1].casefold()):
            item = QListWidgetItem(name, self._items)
            item.setData(Qt.ItemDataRole.UserRole, tag_id)
            item.setCheckState(Qt.CheckState.Unchecked)

        buttons = QDialogButtonBox()
        remove = buttons.addButton(
            Translations["tags.remove_confirm"], QDialogButtonBox.ButtonRole.AcceptRole
        )
        buttons.addButton(Translations["generic.cancel"], QDialogButtonBox.ButtonRole.RejectRole)
        remove.setEnabled(False)
        buttons.accepted.connect(self.accept)
        buttons.rejected.connect(self.reject)
        self._items.itemChanged.connect(lambda: remove.setEnabled(bool(self.checked_ids())))
        search.textChanged.connect(self._filter)
        search.setFocus()
        layout.addWidget(buttons)

    def _filter(self, text: str) -> None:
        for index in range(self._items.count()):
            item = self._items.item(index)
            item.setHidden(text.strip().casefold() not in item.text().casefold())

    def checked_ids(self) -> list[int]:
        return [
            item.data(Qt.ItemDataRole.UserRole)
            for index in range(self._items.count())
            if (item := self._items.item(index)).checkState() == Qt.CheckState.Checked
        ]
