# SPDX-FileCopyrightText: (c) TagStudio Contributors
# SPDX-License-Identifier: GPL-3.0-only

from collections.abc import Iterable
from functools import partial
from html import escape
from typing import override

from PySide6.QtCore import Qt, Signal
from PySide6.QtGui import QResizeEvent
from PySide6.QtWidgets import QFrame, QPushButton, QScrollArea, QSizePolicy, QVBoxLayout, QWidget

from tagstudio.qt.views.layouts.flow_layout import FlowLayout

_MAX_PICKER_HEIGHT = 116
_MAX_BUTTON_TEXT_WIDTH = 200

_TAG_BUTTON_STYLE = """
    QPushButton#tagSearchButton {
        background: palette(button);
        color: palette(button-text);
        border: 1px solid palette(mid);
        border-radius: 3px;
        padding: 2px 8px;
    }
    QPushButton#tagSearchButton:hover {
        border-color: palette(highlight);
    }
    QPushButton#tagSearchButton:checked {
        background: palette(highlight);
        color: palette(highlighted-text);
        border-color: palette(highlight);
    }
    QPushButton#tagSearchButton:focus {
        border: 1px dashed palette(button-text);
    }
    QPushButton#tagSearchButton:checked:focus {
        border-color: palette(highlighted-text);
    }
"""


def _tag_sort_key(tag: str) -> tuple[str, str, str]:
    folded = tag.casefold()
    if tag.isascii():
        return folded, folded, tag

    from pypinyin import lazy_pinyin

    return "".join(lazy_pinyin(tag)).casefold(), folded, tag


class TagSearchPicker(QWidget):
    tag_toggled = Signal(str, bool)

    def __init__(self, parent: QWidget | None = None) -> None:
        super().__init__(parent)
        self._buttons: dict[str, QPushButton] = {}
        self._selected: set[str] = set()

        self._contents = QWidget()
        self._contents.setStyleSheet(_TAG_BUTTON_STYLE)
        self._flow = FlowLayout(self._contents)
        self._flow.setSpacing(5)

        self._scroll_area = QScrollArea(self)
        self._scroll_area.setFrameShape(QFrame.Shape.NoFrame)
        self._scroll_area.setHorizontalScrollBarPolicy(Qt.ScrollBarPolicy.ScrollBarAlwaysOff)
        self._scroll_area.setWidgetResizable(True)
        self._scroll_area.setWidget(self._contents)

        layout = QVBoxLayout(self)
        layout.setContentsMargins(0, 0, 0, 0)
        layout.addWidget(self._scroll_area)
        self.setSizePolicy(QSizePolicy.Policy.Preferred, QSizePolicy.Policy.Fixed)
        self._update_height()
        self.hide()

    def set_tags(self, tags: Iterable[str]) -> None:
        names = set(tags)
        if names == self._buttons.keys():
            return

        for button in self._buttons.values():
            self._flow.removeWidget(button)
            button.setParent(None)
            button.deleteLater()
        self._buttons.clear()

        for name in sorted(names, key=_tag_sort_key):
            button = QPushButton(self._contents)
            button.setObjectName("tagSearchButton")
            button.setAccessibleName(name)
            label = button.fontMetrics().elidedText(
                name, Qt.TextElideMode.ElideRight, _MAX_BUTTON_TEXT_WIDTH
            )
            button.setText(label.replace("&", "&&"))
            button.setToolTip(f"<span>{escape(name)}</span>")
            button.setCheckable(True)
            button.setChecked(name.casefold() in self._selected)
            button.clicked.connect(partial(self._on_tag_clicked, name))
            self._flow.addWidget(button)
            # Measure the chip before Qt processes the layout's deferred show event.
            button.show()
            self._buttons[name] = button

        self._flow.invalidate()
        self._contents.updateGeometry()
        self._update_height()

    def set_selected(self, tags: Iterable[str]) -> None:
        self._selected = {name.casefold() for name in tags}
        for name, button in self._buttons.items():
            button.setChecked(name.casefold() in self._selected)

    @override
    def resizeEvent(self, event: QResizeEvent) -> None:
        super().resizeEvent(event)
        if event.oldSize().width() != event.size().width():
            self._update_height()

    def _update_height(self) -> None:
        height = self._flow.heightForWidth(self.contentsRect().width())
        self._scroll_area.setFixedHeight(min(height, _MAX_PICKER_HEIGHT))

    def _on_tag_clicked(self, name: str) -> None:
        checked = self._buttons[name].isChecked()
        folded = name.casefold()
        if checked:
            self._selected.add(folded)
        else:
            self._selected.discard(folded)
        self.set_selected(self._selected)
        self.tag_toggled.emit(name, checked)
